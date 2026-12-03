"""Install one bounded, root-native HTTP service in the existing container server."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

from ...core.agent_installations import normalize_public_path
from ...file_io import atomic_write_bytes
from ...path_io import local_path, read_without_links
from .container_runtime import NGINX_CONFIG_PATH, PUBLIC_ROOT, resolve_nginx_port, validate_nginx_config
from .install_checks import _TOKEN, route_stamp, workspace_file


def _assignment(config, agent):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", agent):
        raise ValueError("invalid agent")
    return local_path(config.parent / "agent-manage" / "site-assignments" / (agent + ".json"))


def assign(config, agent, workspace, prefix):
    if os.geteuid() == 0 and config.parent.stat().st_uid != 0:
        raise ValueError("website assignment must run as the instance owner")
    path = _assignment(config, agent)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write_bytes(path, json.dumps([str(workspace.resolve()), normalize_public_path(prefix)]).encode())


def site_source(config, workspace_root, agent, prefix):
    """Match the assigned proxy block or the actual static index, never an agent-written marker."""
    try:
        workspace, assigned = json.loads(read_without_links(_assignment(config, agent), 4096))
        if assigned != normalize_public_path(prefix) or not isinstance(workspace, str):
            return None
        owner = hashlib.sha256(json.dumps([workspace, agent, assigned]).encode()).hexdigest()
        nginx = read_without_links(config.parent / "nginx/nginx.conf", 256 << 10).decode()
        block = (f"# unitag-site {owner}\n    location = {assigned.rstrip('/')} "
                 f"{{ return 308 {assigned}$is_args$args; }}\n    location {assigned} {{\n"
                 "        proxy_pass http://127.0.0.1:")
        if block in nginx:
            return "managed-proxy"
        index = read_without_links(workspace_root / "public" / assigned.strip("/") / "index.html", 4 << 20)
        return hashlib.sha256(index).hexdigest() if index else None
    except (OSError, ValueError, TypeError):
        return None


def render_mount(config, prefix, port, owner, *, header=None, token=None):
    prefix = normalize_public_path(prefix)
    if (not 1024 <= port <= 65535 or not re.fullmatch("[0-9a-f]{64}", owner)
            or prefix.count("/") != 2):
        raise ValueError("expected one assigned prefix and an unprivileged port")
    secret = ""
    if header is not None or token is not None:
        if (not re.fullmatch(r"X-[A-Za-z0-9-]{1,40}-Proxy-Token", header or "", re.I)
                or not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", token or "")):
            raise ValueError("unsupported proxy authentication")
        secret = f"        proxy_set_header {header} {token};\n"
    block = (f"# unitag-site {owner}\n"
             f"    location = {prefix.rstrip('/')} {{ return 308 {prefix}$is_args$args; }}\n"
             f"    location {prefix} {{\n"
             f"        proxy_pass http://127.0.0.1:{port}/;\n"
             f"        proxy_set_header Host 127.0.0.1:{port};\n"
             "        proxy_set_header X-Forwarded-Host $host;\n"
             "        proxy_set_header X-Forwarded-Proto https;\n"
             "        proxy_set_header X-Forwarded-For $remote_addr;\n"
             "        proxy_set_header X-Real-IP $remote_addr;\n"
             + secret + f"        proxy_cookie_path ~^/$ {prefix};\n"
             "        proxy_cookie_flags ~ secure;\n"
             "        proxy_http_version 1.1; proxy_buffering off;\n"
             "    }\n    ")
    before = route_stamp(config, prefix)
    repeat = block in config
    removable = block if repeat else block.replace(secret, "", 1) if secret else None
    original = config.replace(removable, "", 1) if removable else config
    stack, statement, root = [], [], None
    for match in _TOKEN.finditer(original):
        token_text = match.group()
        if token_text.isspace() or token_text.startswith("#"):
            continue
        if token_text == "{":
            words = [v for _, v in statement]
            if stack == [("http",), ("server",)] and words[:1] == ["location"]:
                if words == ["location", "/"]:
                    if root is not None:
                        raise ValueError("ambiguous default route")
                    root = statement[0][0]
                elif words == ["location", "~", r"/\."]:
                    pass  # Standard container hidden-file protection.
                else:
                    path = words[-1]
                    if (words[1:-1] not in ([], ["="], ["^~"])
                            or not re.fullmatch(r"/[A-Za-z0-9_./-]+", path)
                            or path.startswith(prefix) or prefix.startswith(path)):
                        raise ValueError("conflicting or unsupported existing route")
            stack.append(tuple(words))
            statement = []
        elif token_text == "}":
            stack.pop()
        elif token_text == ";":
            statement = []
        else:
            statement.append((match.start(), token_text))
    if root is None:
        raise ValueError("no default route")
    if repeat:
        return config
    result = original[:root] + block + original[root:]
    if route_stamp(result, prefix) != before:
        raise ValueError("unrelated routes changed")
    return result


def _owned_listener(workspace, port):
    inodes = set()
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        fields = line.split()
        if fields[3] == "0A" and int(fields[1].split(":")[1], 16) == port:
            if not fields[1].startswith("0100007F:") or int(fields[7]) != os.geteuid():
                return False
            inodes.add(f"socket:[{fields[9]}]")
    if not inodes:
        return False
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            cwd = (proc / "cwd").resolve(strict=True)
            if cwd != workspace and workspace not in cwd.parents:
                continue
            for fd in (proc / "fd").iterdir():
                try:
                    inodes.discard(os.readlink(fd))
                except OSError:
                    continue
        except OSError:
            continue
    return not inodes


def apply_mount(args, before, active_config):
    import fcntl

    ws, live = Path.cwd(), local_path(NGINX_CONFIG_PATH)
    if active_config != str(live) or os.geteuid() == 0:
        raise ValueError("expected an unprivileged active container ingress")
    cfg = Path.home() / ".openclaw/openclaw.json"
    assignment = json.loads(read_without_links(_assignment(cfg, args.agent), 4096))
    if assignment != [str(ws), args.prefix]:
        raise ValueError("not the assigned workspace and prefix")
    if not _owned_listener(ws, args.port):
        raise ValueError("expected this workspace's running IPv4 loopback listener")
    token = None
    if args.token_file:
        file = local_path(workspace_file(ws, args.token_file))
        if file.stat().st_uid != os.geteuid() or stat.S_IMODE(file.stat().st_mode) & 0o077:
            raise ValueError("proxy credential file must be private")
        token = read_without_links(file, 512).decode("ascii").strip()
    owner = hashlib.sha256(json.dumps([str(ws), args.agent, args.prefix]).encode()).hexdigest()
    fd = os.open(live.parent / ".site-mount.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = read_without_links(live, 256 << 10)
        old = data.decode()
        mode = stat.S_IMODE(live.stat().st_mode)
        if route_stamp(old, args.prefix) != before.get("outsideRoutes"):
            raise ValueError("outside routes changed since inspect")
        new = render_mount(old, args.prefix, args.port, owner, header=args.token_header, token=token)
        public = local_path(PUBLIC_ROOT / args.prefix.strip("/"))
        if f"# unitag-site {owner}\n" not in old and public.exists() and any(public.iterdir()):
            raise ValueError("public path already occupied")
        validate_nginx_config(new, resolve_nginx_port(os.environ.get("UNITAG_NGINX_PORT")))
        nginx = ["/usr/sbin/nginx", "-p", "/tmp/nginx/"]
        def invoke(*parts):
            subprocess.run([*nginx, *parts], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=True, timeout=5)
        if new != old:
            with tempfile.NamedTemporaryFile(dir=live.parent) as draft:
                draft.write(new.encode())
                draft.flush()
                invoke("-t", "-c", draft.name)
            if read_without_links(live, 256 << 10) != data:
                raise ValueError("ingress changed before activation")
            atomic_write_bytes(live, new.encode())
        try:
            invoke("-s", "reload", "-c", str(live))
        except (OSError, subprocess.SubprocessError):
            if new != old and read_without_links(live, 256 << 10) == new.encode():
                atomic_write_bytes(live, data, mode=mode)
                invoke("-s", "reload", "-c", str(live))
            raise
    return {"state": "applied", "prefix": args.prefix, "port": args.port}
