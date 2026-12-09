"""One prebound installation in its own disposable DSH sandbox, never the Manager container."""

import argparse
import asyncio
import contextlib
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import sys
from dsh_setup_workspace import initial_sources

def unpack(archive, staging):
    # The pinned image and current release both provide an agent_manage package.
    # Do not import one into the other's interpreter.
    command = ("import sys;sys.path.insert(0,'/opt/unitag-dsh');from pathlib import Path;"
               "from agent_manage.dsh_installation import DshInstallation as D;"
               "print(D._unpack(Path(sys.argv[1]),Path(sys.argv[2])))")
    result = subprocess.run([sys.executable, "-I", "-c", command, str(archive), str(staging)],
                            check=True, capture_output=True, text=True)
    source = Path(result.stdout.strip())
    if source != source.resolve() or not source.is_relative_to(staging) or not source.is_dir():
        raise ValueError("Invalid unpacked root")
    return source


async def serve(a):
    if os.geteuid() or a.uid < 1 or a.peer_uid < 0 or not re.fullmatch("[0-9a-f]{32}", a.job):
        raise ValueError("Invalid isolated installer identity")
    if not re.fullmatch("[0-9a-f]{64}", a.sha256):
        raise ValueError("Expected the verified package digest")
    with a.archive.open("rb") as stream:
        if os.fstat(stream.fileno()).st_size > 128 << 20 or hashlib.file_digest(stream, "sha256").hexdigest() != a.sha256:
            raise ValueError("Archive mismatch")
    # Operator-owned parents must survive runner restarts. No other Agent or
    # Manager state belongs in this container. Only socket dir is exported.
    for folder in (a.state, a.sockets):
        folder.mkdir(mode=0o755, parents=True, exist_ok=True)
        info = folder.stat()
        if folder.resolve() != folder or info.st_uid or info.st_mode & 0o022:
            raise ValueError("Unsafe control directory")
    journal = a.state / a.job
    import fcntl
    lock = (a.state / (a.job + ".lock")).open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    previous = journal.read_text() if journal.exists() else "ready"
    record = json.loads(previous) if previous.startswith("{") else {"status": previous, "attempt": 0}
    status = record["status"]
    if status not in {"ready", "running", "complete", "failed", "repairable"}:
        raise ValueError("Invalid journal")
    site = None
    if a.public_path:
        from dsh_site import JobSite
        site = JobSite(a)
    source = Path(record["workspace"]) if "workspace" in record else None
    if source is None and status == "ready":
        # Only the validated private copy becomes writable by the package UID.
        from tempfile import mkdtemp
        staging = Path(mkdtemp(dir="/tmp"))
        source = unpack(a.archive, staging)
        if not any((source / n).is_file() for n in ("install.sh", "install.md")):
            raise ValueError("No setup inputs in this job")
        private_env = {}
        if site:
            if site.policy.get("packageNginx") and "--local" in a.arg:
                raise ValueError("Private package ingress is required to retain authentication")
            site.prepare(source, private_env)
            record["siteConfig"] = str(site.config)
        record.update(workspace=str(source), sources=initial_sources(source), siteEnv=private_env,
                      hasGuide=(source / "install.md").is_file(), hasHook=(source / "install.sh").is_file())
        for f in staging.rglob("*"):
            if f.is_symlink():
                raise ValueError("Unexpected link")
            os.chown(f, a.uid, a.uid)
        os.chown(staging, a.uid, a.uid)
    elif site and record.get("siteConfig"):
        site.config = Path(record["siteConfig"])
    def persist(value):
        record["status"] = value
        tmp = journal.with_suffix(".tmp")
        with tmp.open("w") as f:
            json.dump(record, f)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(journal)
        fd = os.open(a.state, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    async def execute():
        nonlocal status
        child = None
        log_r, log_w = os.pipe()
        os.set_blocking(log_r, False)
        loop = asyncio.get_running_loop()
        tail = b""
        diagnostic = {"category": "script_exit"}
        def observe():
            nonlocal tail
            try:
                chunk = os.read(log_r, 8192)
            except BlockingIOError:
                return
            if not chunk:
                loop.remove_reader(log_r)
                return
            block = tail + chunk.lower()
            tail = block[-128:]
            for token, name in ((b"command not found", "missing_command"), (b"no such file", "missing_file"),
                                (b"permission denied", "permission_denied"), (b"syntax error", "syntax_error"),
                                (b"cannot find module", "missing_dependency"), (b"address already in use", "port_in_use")):
                if token in block:
                    diagnostic["category"] = name
            match = re.search(rb"(?:^|[ /])install\.sh: line ([1-9][0-9]{0,5}):", block)
            if match:
                diagnostic["hookLine"] = int(match[1])
        loop.add_reader(log_r, observe)
        try:
            env = {"PATH": "/usr/local/bin:/usr/bin:/usr/sbin:/bin", "HOME": str(source), "LANG":"C.UTF-8"}
            # Only explicitly provisioned application settings, not the ambient
            # environment or Chat credentials, enter this isolated installation.
            for name in a.env:
                env[name] = os.environ[name]
            env.update(record.get("siteEnv", {}))
            child = await asyncio.create_subprocess_exec("/bin/bash", "./install.sh", *a.arg, cwd=source,
                env=env, user=a.uid, group=a.uid, extra_groups=[], start_new_session=True,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=log_w)
            code = await asyncio.wait_for(child.wait(), timeout=a.timeout)
            observe()
            # A known nonzero exit is not an unknown dispatch. Only the former
            # can authorize an edited retry in this workspace.
            outcome = "complete" if code == 0 else "repairable" if code > 0 else "failed"
            record["exitCode"] = code
            if code:
                record["diagnostic"] = diagnostic
            if code == 0 and site:
                await asyncio.to_thread(site.start_proxy)
        except (OSError, KeyError, ValueError, TimeoutError, subprocess.SubprocessError):
            if child and child.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                await child.wait()
            outcome = "failed"
        finally:
            loop.remove_reader(log_r)
            os.close(log_r)
            os.close(log_w)
        persist(outcome)
        status = outcome
    def fingerprint():
        if site:
            return site.publish_verified()
        if not a.port:
            return None
        c = http.client.HTTPConnection("127.0.0.1", a.port, timeout=2)
        try:
            c.request("GET", a.source_path, headers={"Accept-Encoding":"identity"})
            r = c.getresponse()
            body = r.read(1048577)
            if r.status == 200 and 0 < len(body) <= 1048576:
                return hashlib.sha256(body).hexdigest()
        except (OSError, http.client.HTTPException):
            pass
        finally:
            c.close()
    tasks = set()
    dispatch_lock = asyncio.Lock()
    async def request_action(req):
        nonlocal status
        op = req["op"]
        if op in ("read", "edit"):
            if status not in ("ready", "repairable") or not source:
                raise ValueError("Job is not editable")
            path = req["path"]
            expected = record["sources"].get(path)
            if path == "install.sh" and not expected and record["hasGuide"] and op == "edit":
                expected = "absent"
            if not expected:
                raise ValueError("Not a package source")
            if op == "edit" and record["hasGuide"] and not record.get("guideRead"):
                raise ValueError("Read install.md first")
            proc = await asyncio.to_thread(subprocess.run,
                [sys.executable, "-IB", str(Path(__file__).with_name("dsh_setup_workspace.py"))],
                input=json.dumps([str(source), req, expected]).encode(), capture_output=True, timeout=5,
                user=a.uid, group=a.uid, extra_groups=[], env={"LANG":"C.UTF-8"})
            if proc.returncode:
                raise ValueError("Package source mismatch or invalid edit")
            result = json.loads(proc.stdout)
            if op == "edit":
                record["sources"][path] = result["sha256"]
                record["editedAt"] = record["attempt"]
                persist(status)
            elif path == "install.md" and not req.get("offset") and not record.get("guideRead"):
                record["guideRead"] = True
                persist(status)
            return result
        if op == "start":
            after = req.get("after", 0)
            if type(after) is not int or after < 0:
                raise ValueError("Invalid attempt")
            if status in ("ready", "repairable"):
                if (record.get("hasGuide") and not record.get("guideRead") or after != record["attempt"] or
                        status == "repairable" and record.get("editedAt") != after):
                    raise ValueError("Read the guide or repair the exact failed attempt first")
                if not record.get("hasHook") and "install.sh" not in record["sources"]:
                    if site or not record["hasGuide"]:
                        raise ValueError("No website installer")
                    # Document-only work with no executable deliverable.
                    persist("complete")
                    status = "complete"
                else:
                    record.update(attempt=after + 1)
                    record.pop("exitCode", None)
                    record.pop("diagnostic", None)
                    persist("running")
                    status = "running"
                    task = asyncio.create_task(execute())
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
        elif op != "status":
            raise ValueError("Unknown action")
        receipt = {"status": status, "attempt": record["attempt"]}
        if "exitCode" in record:
            receipt["exitCode"] = record["exitCode"]
        if "diagnostic" in record:
            receipt["diagnostic"] = record["diagnostic"]
        if op == "status" and status == "complete":
            receipt["siteDigest"] = await asyncio.to_thread(fingerprint)
            if site:
                receipt["sitePrefix"] = site.prefix
        if op == "status":
            receipt["appPort"] = a.port
            receipt["appModelInputs"] = all(n in a.env and os.environ.get(n)
                                             for n in ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME"))
        return receipt
    async def handle(reader, writer):
        try:
            sock = writer.get_extra_info("socket")
            _, peer, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if peer != a.peer_uid and peer != 0:
                return
            command = await asyncio.wait_for(reader.readline(), 2)
            req = {"op":command.decode().strip()} if command in (b"status\n", b"start\n") else json.loads(command)
            async with dispatch_lock:
                try:
                    receipt = await request_action(req)
                except (ValueError, KeyError, TypeError, subprocess.SubprocessError):
                    receipt = {"error": "Setup request rejected; check the source, attempt and guide"}
            writer.write(json.dumps(receipt).encode() + b"\n")
            await writer.drain()
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            writer.close()
    with lock:
        persist(status)
        endpoint = a.sockets / (a.job + ".sock")
        endpoint.unlink(missing_ok=True)
        async with await asyncio.start_unix_server(handle, endpoint, limit=65536) as server:
            endpoint.chmod(0o600)
            os.chown(endpoint, a.peer_uid, 0)
            await server.serve_forever()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--job", required=True)
    p.add_argument("--sha256", required=True)
    p.add_argument("--archive", required=True, type=Path)
    p.add_argument("--sockets", type=Path, default=Path("/run/unitag-setup"))
    p.add_argument("--state", type=Path, default=Path("/var/lib/setup-receipts"))
    p.add_argument("--uid", type=int, default=65534)
    p.add_argument("--peer-uid", type=int, default=1000)
    p.add_argument("--port", type=int)
    p.add_argument("--public-path", help="Host-assigned website prefix; requires a dedicated job site volume")
    p.add_argument("--source-path", default="/")
    p.add_argument("--arg", action="append", default=[])
    p.add_argument("--env", action="append", default=[])
    p.add_argument("--timeout", type=int, default=1800)
    args = p.parse_args()
    if args.uid == args.peer_uid:
        p.error("package UID must not be a socket caller")
    asyncio.run(serve(args))
