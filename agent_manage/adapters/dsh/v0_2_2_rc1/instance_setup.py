"""Durable setup receipt in the tenant instance. This program opens no listeners."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

SCRIPTS = Path(__file__).resolve().parents[4] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from dsh_setup_workspace import access, allowed

ROOT = Path("/var/lib/unitag-dsh")


def tenant():
    if not (os.getuid() == os.geteuid() == os.getgid() == os.getegid() == 1000):
        raise ValueError("Expected the ordinary instance user")


def identity(instance, generation, command, agent, digest):
    if not all(isinstance(value, str) and re.fullmatch(pattern, value) for value, pattern in (
        (instance, r"[a-z0-9][a-z0-9-]{1,46}[a-z0-9]"), (generation, r"[0-9a-f]{64}"),
        (command, r"[A-Za-z0-9_-]{1,128}"), (agent, r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}"),
        (digest, r"[0-9a-f]{64}"))):
        raise ValueError("Invalid installation binding")
    fields = [instance, generation, command, agent, digest]
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()[:32], fields


def folder(key, root=None):
    if not re.fullmatch(r"[a-f0-9]{32}", key):
        raise ValueError("Invalid setup key")
    path = (root if root is not None else ROOT) / ".manager-setups" / key
    if path != path.resolve():
        raise ValueError("Invalid setup location")
    return path


@contextlib.contextmanager
def lock(path):
    import fcntl
    fd = os.open(path / "lock", os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "rb") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load(path):
    with os.fdopen(os.open(path / "receipt", os.O_RDONLY | os.O_NOFOLLOW), "r") as f:
        return json.load(f)


def save(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path, delete=False) as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path / "receipt")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prepare(fields, record, item, root):
    key, fields = identity(*fields)
    path = folder(key,root)
    ws = root / "agents" / fields[3] / "workspace"
    if root / record["workspace"] != ws or ws != ws.resolve() or record["sourceSha256"] != fields[-1]:
        raise ValueError("Installation source mismatch")
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    with lock(path):
        if (path / "receipt").exists():
            previous = load(path)
            if previous["binding"] != fields:
                raise ValueError("Installation conflict")
            if previous["status"] == "ready":
                for name in ("install.md", "install.sh", "start.sh"):
                    f = ws / name
                    if f != f.resolve() or (hashlib.sha256(f.read_bytes()).hexdigest() if f.exists() else None) != previous["sources"].get(name):
                        raise ValueError("Installation source changed")
            return
        for name in ("install.md", "install.sh", "start.sh"):
            f = ws / name
            if f != f.resolve() or (hashlib.sha256(f.read_bytes()).hexdigest() if f.exists() else None) != record["baseline"].get(name):
                raise ValueError("Installation source changed")
        save(path, dict(binding=fields, status="ready", attempt=0, edited=False,
                        sources={k:v for k,v in record["baseline"].items() if allowed(k)},
                        prefix=item.get("publicPath")))


def public(r):
    return {k:r[k] for k in ("status","attempt","exitCode","diagnostic","siteDigest","sitePrefix") if k in r}


def request(key, q):
    tenant()
    path = folder(key)
    with lock(path):
        r = load(path)
        ws = ROOT / "agents" / r["binding"][3] / "workspace"
        if ws != ws.resolve():
            raise ValueError("Workspace moved")
        op = q["op"]
        if op == "status":
            return public(r)
        if op in ("read", "edit"):
            if op == "edit" and r["status"] not in ("ready", "repairable"):
                raise ValueError("Attempt not editable")
            name = q["path"]
            expected = r["sources"].get(name)
            if expected is None and not (name == "install.sh" and op == "edit"):
                raise ValueError("Not a package source")
            value = access(ws, q, expected or "absent")
            if op == "edit":
                r["sources"][name] = value["sha256"]
                r["edited"] = True
                save(path, r)
            return value
        if op != "start":
            raise ValueError("Unknown action")
        if r["status"] in ("running", "complete", "failed"):
            return public(r)
        if r["status"] == "repairable" and not (type(q.get("after")) is int and q["after"] == r["attempt"] and r["edited"]):
            return public(r)
        if r["status"] == "ready" and q.get("after") not in (0, None):
            raise ValueError("Unknown attempt")
        r.update(status="running", attempt=r["attempt"] + 1, edited=False)
        save(path, r)
        # Claim before spawn. Never repeat an ambiguous attempt if the instance dies.
        try:
            subprocess.Popen([sys.executable,"-IB",str(Path(__file__).resolve()),key,"run",str(r["attempt"])],
                             start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True)
        except OSError:
            r.update(status="failed", diagnostic="INSTALL_WORKER_UNAVAILABLE")
            save(path, r)
        return public(r)


def run(key, attempt):
    tenant()
    path = folder(key)
    with lock(path):
        r = load(path)
        if r["attempt"] != attempt or r["status"] != "running" or r.get("claimed") == attempt:
            return
        r["claimed"] = attempt
        save(path,r)
    ws = ROOT / "agents" / r["binding"][3] / "workspace"
    code, status, diagnostic, site = 1, "repairable", "INSTALL_HOOK_FAILED", {}
    try:
        if ws != ws.resolve():
            raise ValueError("Unexpected workspace")
        env = {k:v for k,v in os.environ.items() if k in {"PATH","HOME","LANG","NODE_EXTRA_CA_CERTS",
               "NODE_USE_ENV_PROXY","PLAYWRIGHT_BROWSERS_PATH","SSL_CERT_FILE","npm_config_cache","npm_config_offline"}
               or k.lower() in {"no_proxy","http_proxy","https_proxy","all_proxy"}}
        if r["prefix"]:
            from instance_site import prepare_site
            env.update(prepare_site(path,ws,r))
        script = ws / "install.sh"
        if script.exists() and ("install.sh" not in r["sources"] or script != script.resolve()
                                or hashlib.sha256(script.read_bytes()).hexdigest() != r["sources"]["install.sh"]):
            raise ValueError("Unverified hook")
        if not script.exists() and "install.sh" in r["sources"]:
            raise ValueError("Missing hook")
        code = subprocess.run(["/bin/bash", str(script)], cwd=ws, env=env, timeout=1800).returncode if script.exists() else 0
        if code == 0:
            status, diagnostic = "complete", None
            if r["prefix"]:
                from instance_site import verify_and_mount
                try:
                    site = verify_and_mount(path,ws,r)
                except (OSError, ValueError, subprocess.SubprocessError):
                    # The hook completed. A failed route check must not authorize running it twice.
                    diagnostic = "INSTALL_WEBSITE_UNVERIFIED"
    except subprocess.TimeoutExpired:
        code, status, diagnostic = None, "failed", "INSTALL_HOOK_OUTCOME_UNKNOWN"
    except (ValueError, KeyError, OSError, subprocess.SubprocessError, ImportError):
        if code == 0:
            status, diagnostic = "complete", "INSTALL_WEBSITE_UNVERIFIED"
    with lock(path):
        current = load(path)
        if current["attempt"] == attempt and current["status"] == "running":
            current.update(status=status, exitCode=code, diagnostic=diagnostic, **site)
            save(path,current)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        key = sys.argv[1]
        if sys.argv[2:] and sys.argv[2] == "run":
            run(key,int(sys.argv[3]))
        else:
            msg = sys.stdin.buffer.read(65537)
            if len(msg) > 65536:
                raise ValueError("Request too large")
            print(json.dumps(request(key,json.loads(msg))))
    except (ValueError, KeyError, TypeError, OSError):
        sys.exit(1)
