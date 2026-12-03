"""Install one bounded, root-native HTTP service in the existing container server."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from typing import NamedTuple

from ...core.agent_installations import normalize_public_path
from ...file_io import atomic_write_bytes, sync_directory
from ...path_io import local_path, read_without_links
from .container_runtime import NGINX_CONFIG_PATH, PUBLIC_ROOT, resolve_nginx_port, validate_nginx_config, _nginx_directives
from .install_checks import _TOKEN, route_stamp, workspace_file


def _assignment(config, agent):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", agent):
        raise ValueError("invalid agent")
    return local_path(config.parent / "agent-manage" / "site-assignments" / (agent + ".json"))


def _mount_receipt(config, agent):
    return local_path(_assignment(config, agent).with_suffix(".mount.json"))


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


def _mount_block(prefix, port, owner, *, header=None, token=None):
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
    return (f"# unitag-site {owner}\n"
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


def render_mount(config, prefix, port, owner, *, header=None, token=None):
    prefix = normalize_public_path(prefix)
    block = _mount_block(prefix, port, owner, header=header, token=token)
    secret = f"        proxy_set_header {header} {token};\n" if header else ""
    before = route_stamp(config, prefix)
    repeat = block in config
    removable = block if repeat else block.replace(secret, "", 1) if secret else None
    original = config.replace(removable, "", 1) if removable else config
    root = _mount_insertion_point(original, prefix)
    if repeat:
        return config
    result = original[:root] + block + original[root:]
    if route_stamp(result, prefix) != before:
        raise ValueError("unrelated routes changed")
    return result


def _mount_insertion_point(original, prefix, *, require_static_default=False):
    stack, statement, root = [], [], None
    for match in _TOKEN.finditer(original):
        token_text = match.group()
        if token_text.isspace() or token_text.startswith("#"):
            continue
        if token_text == "{":
            words = [v for _, v in statement]
            if require_static_default and ("location", "/") in stack:
                raise ValueError("Cannot verify the default website route")
            if require_static_default and stack == [("http",), ("server",)] and words[:1] == ["if"]:
                raise ValueError("Cannot verify conditional server routing")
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
            if (require_static_default and stack == [("http",), ("server",)] and statement
                    and statement[0][1] in ("return", "rewrite", "try_files", "error_page")):
                raise ValueError("Cannot verify non-location server routing")
            if require_static_default and ("location", "/") in stack:
                if [v for _, v in statement] not in (["try_files", "$uri", "$uri/", "=404"], ["return", "404"]):
                    raise ValueError("Cannot verify the default website route")
            statement = []
        else:
            statement.append((match.start(), token_text))
    if root is None:
        raise ValueError("no default route")
    return root


def remove_managed_mount(config, prefix, owner):
    """Remove only the exact block produced by this installer; never match a path alone."""
    marker = f"# unitag-site {owner}\n"
    if marker not in config:
        try:
            route_stamp(config, prefix)
            _mount_insertion_point(config, prefix)
        except ValueError as exc:
            raise ValueError("Cannot establish ownership of the existing website route") from exc
        return config
    if config.count(marker) != 1:
        raise ValueError("Ambiguous website route ownership")
    block_start = config.index(marker)
    tail = config[block_start:]
    port = re.search(r"^        proxy_pass http://127\.0\.0\.1:(\d{1,5})/;$", tail, re.M)
    if not port:
        raise ValueError("Unknown managed website route")
    token = re.search(r"^        proxy_set_header (X-[A-Za-z0-9-]+-Proxy-Token) ([A-Za-z0-9_-]+);$", tail,
                      re.M | re.I)
    for header, value in ((None, None), token.groups() if token else (None, None)):
        block = _mount_block(prefix, int(port[1]), owner, header=header, token=value)
        if tail.startswith(block):
            result = config[:block_start] + tail[len(block):]
            if route_stamp(result, prefix) != route_stamp(config, prefix):
                raise ValueError("Unrelated routes would change")
            return remove_managed_mount(result, prefix, owner)
    raise ValueError("Managed website route was modified; refusing to remove it")


def _active_nginx(config):
    masters = []
    for process in Path("/proc").glob("[0-9]*"):
        try:
            if (process / "comm").read_bytes().strip() != b"nginx":
                continue
            args = (process / "cmdline").read_bytes().replace(b"\0", b" ").split()
        except FileNotFoundError:
            continue
        if args[:3] == [b"nginx:", b"master", b"process"]:
            masters.append((b"-c", os.fsencode(config)) in zip(args, args[1:]))
    if masters and masters != [True]:
        raise ValueError("Cannot verify the active Nginx configuration")
    return bool(masters)


def verify_unassigned_prefix(config, prefix, *, expected_port=None):
    if expected_port is None:
        listeners = [args for key, args in _nginx_directives(config) if key == "listen"]
        if len(listeners) != 1 or not listeners[0] or not listeners[0][0].isascii() or not listeners[0][0].isdigit():
            raise ValueError("Cannot verify the website listener")
        expected_port = resolve_nginx_port(listeners[0][0])
    validate_nginx_config(config, expected_port)
    route_stamp(config, prefix)
    _mount_insertion_point(config, prefix, require_static_default=True)


class UnmountPlan(NamedTuple):
    prefix: str
    mounted: bool


def scoped_unmount(config_path, agent, workspace, installation_id, *, apply, expected=None):
    import fcntl

    assignment = _assignment(config_path, agent)
    try:
        bound, prefix = json.loads(read_without_links(assignment, 4096))
    except FileNotFoundError:
        return None
    if bound != str(workspace):
        raise ValueError("Website assignment belongs to another workspace")
    prefix = normalize_public_path(prefix)
    owner = hashlib.sha256(json.dumps([bound, agent, prefix]).encode()).hexdigest()
    live = local_path(config_path.parent / "nginx/nginx.conf")
    seal_path = _mount_receipt(config_path, agent)

    def candidate():
        if json.loads(read_without_links(assignment, 4096)) != [bound, prefix]:
            raise ValueError("Website assignment changed during deletion")
        public = local_path(config_path.parent / "workspace/public" / prefix.strip("/"))
        if public.exists():
            raise ValueError("Static website data requires a verified ownership record")
        try:
            seal = json.loads(read_without_links(seal_path, 4096))
        except FileNotFoundError:
            seal = None
        else:
            if seal != [bound, prefix, installation_id]:
                raise ValueError("Website route belongs to another installation generation")
        before = read_without_links(live, 256 << 10)
        config = before.decode()
        if seal is None:
            # A failed setup may only have reserved the prefix. Never remove a block without a seal.
            verify_unassigned_prefix(config, prefix, expected_port=resolve_nginx_port(os.environ.get("UNITAG_NGINX_PORT")))
            return before, before, UnmountPlan(prefix, False)
        return before, remove_managed_mount(config, prefix, owner).encode(), UnmountPlan(prefix, True)

    if not apply:
        return candidate()[2]
    fd = os.open(live.parent / ".site-mount.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        before, after, plan = candidate()
        if expected is not None and plan != expected:
            raise ValueError("Website assignment changed during deletion")
        validate_nginx_config(after.decode(), resolve_nginx_port(os.environ.get("UNITAG_NGINX_PORT")))
        mode = stat.S_IMODE(live.stat().st_mode)
        master = _active_nginx(live)
        def invoke(*parts):
            subprocess.run(["/usr/sbin/nginx", "-p", "/tmp/nginx/", *parts],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=5)
        if before != after:
            with tempfile.NamedTemporaryFile(dir=live.parent) as draft:
                draft.write(after)
                draft.flush()
                invoke("-t", "-c", draft.name)
        elif master:
            invoke("-t", "-c", str(live))
        if read_without_links(live, 256 << 10) != before:
            raise ValueError("Ingress changed during delete preflight")
        if before != after:
            atomic_write_bytes(live, after, mode=mode)
        if master:
            try:
                invoke("-s", "reload", "-c", str(live))
            except (OSError, subprocess.SubprocessError):
                if before != after and read_without_links(live, 256 << 10) == after:
                    atomic_write_bytes(live, before, mode=mode)
                    invoke("-s", "reload", "-c", str(live))
                raise
        seal_path.unlink(missing_ok=True)
        assignment.unlink()
        sync_directory(assignment.parent)
    return plan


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
        if json.loads(read_without_links(_assignment(cfg, args.agent), 4096)) != [str(ws), args.prefix]:
            raise ValueError("Website assignment changed before mount")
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
        if getattr(args, "installation", None):
            atomic_write_bytes(_mount_receipt(cfg, args.agent),
                               json.dumps([str(ws), args.prefix, args.installation]).encode())
    return {"state": "applied", "prefix": args.prefix, "port": args.port}
