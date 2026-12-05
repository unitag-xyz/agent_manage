"""Install one bounded, root-native HTTP service in the existing container server."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from typing import NamedTuple

from ...core.agent_installations import normalize_public_path
from ...file_io import atomic_write_bytes, sync_directory
from ...path_io import local_path, open_without_links, read_without_links
from .container_runtime import NGINX_CONFIG_PATH, PUBLIC_ROOT, resolve_nginx_port, validate_nginx_config, _nginx_directives
from .install_checks import _TOKEN, route_stamp, workspace_file


class MountError(ValueError):
    """A fixed diagnostic code safe to return to an installation session."""

    def __init__(self, code, message=None):
        self.code = code
        super().__init__(message or code)


def _assignment(config, agent):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", agent):
        raise ValueError("invalid agent")
    return local_path(config.parent / "agent-manage" / "site-assignments" / (agent + ".json"))


def _mount_receipt(config, agent):
    return local_path(_assignment(config, agent).with_suffix(".mount.json"))


def _mount_options(config, agent):
    return local_path(_assignment(config, agent).with_suffix(".mount-options.json"))


def _release_path(config, agent):
    return local_path(_assignment(config, agent).with_suffix(".release.json"))


@contextmanager
def _mount_lock(directory):
    import fcntl
    fd = os.open(directory / ".site-mount.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def clear_site_release(config, agent):
    path = _release_path(config, agent)
    if path.exists():
        with _mount_lock(local_path(config.parent / "nginx")):
            path.unlink(missing_ok=True)


def assign(config, agent, workspace, prefix, *, package_digest=None, reinstall=False):
    if os.geteuid() == 0 and config.parent.stat().st_uid != 0:
        raise ValueError("website assignment must run as the instance owner")
    path = _assignment(config, agent)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    scope = [str(workspace.resolve()), normalize_public_path(prefix)]
    if package_digest and not re.fullmatch("[0-9a-f]{64}", package_digest):
        raise ValueError("Invalid website release digest")
    directory = local_path(config.parent / "nginx")
    if not package_digest and not directory.exists():
        # Legacy reservations do not provision ingress or enable automatic reuse.
        _release_path(config, agent).unlink(missing_ok=True)
        atomic_write_bytes(path, json.dumps(scope).encode())
        return
    directory.mkdir(exist_ok=True)
    with _mount_lock(directory):
        _release_path(config, agent).unlink(missing_ok=True)
        atomic_write_bytes(path, json.dumps(scope).encode())
        if not package_digest:
            return
        previous = None
        if reinstall:
            try:
                old = json.loads(read_without_links(_mount_receipt(config, agent), 4096))
            except (FileNotFoundError, ValueError):
                old = None
            if isinstance(old, list) and len(old) == 3 and old[:2] == scope and isinstance(old[2], str):
                previous = old[2]
        atomic_write_bytes(_release_path(config, agent), json.dumps({
            "scope": scope, "digest": package_digest, "previous": previous}).encode())


def site_source(config, workspace_root, agent, prefix, installation=None, expected_workspace=None, *, include_origin=False):
    """Match the assigned proxy block or the actual static index, never an agent-written marker."""
    try:
        workspace, assigned = json.loads(read_without_links(_assignment(config, agent), 4096))
        if assigned != normalize_public_path(prefix) or not isinstance(workspace, str):
            return None
        if expected_workspace is not None and workspace != expected_workspace:
            return None
        owner = hashlib.sha256(json.dumps([workspace, agent, assigned]).encode()).hexdigest()
        nginx = read_without_links(config.parent / "nginx/nginx.conf", 256 << 10).decode()
        block = (f"# unitag-site {owner}\n    location = {assigned.rstrip('/')} "
                 f"{{ return 308 {assigned}$is_args$args; }}\n    location {assigned} {{\n"
                 "        proxy_pass http://127.0.0.1:")
        if block in nginx:
            if installation is not None:
                seal = json.loads(read_without_links(_mount_receipt(config, agent), 4096))
                if seal != [workspace, assigned, installation]:
                    return None
                # Validate the entire generated block, not just its marker/first directives.
                if remove_managed_mount(nginx, assigned, owner) == nginx:
                    return None
                if include_origin:
                    try:
                        options = json.loads(read_without_links(_mount_options(config, agent), 4096))
                    except FileNotFoundError:
                        options = {}  # Previously published explicit mounts have no options file.
                    renewal = options.get("renewal")
                    if renewal and renewal[1] == installation:
                        return "renewed:" + renewal[0]
                return "current-managed-proxy"
            return "managed-proxy"
        index = read_without_links(workspace_root / "public" / assigned.strip("/") / "index.html", 4 << 20)
        return hashlib.sha256(index).hexdigest() if index else None
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
        return None


def _mount_block(prefix, port, owner, *, header=None, token=None, websocket=True):
    prefix = normalize_public_path(prefix)
    if (not 1024 <= port <= 65535 or not re.fullmatch("[0-9a-f]{64}", owner)
            or prefix.count("/") != 2):
        raise ValueError("expected one assigned prefix and an unprivileged port")
    secret = ""
    if header is not None or token is not None:
        if (not re.fullmatch(r"X-[A-Za-z0-9-]{1,40}-Proxy-Token", header or "", re.I)
                or not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", token or "")):
            raise MountError("PROXY_CREDENTIAL_FORMAT_INVALID", "unsupported proxy authentication")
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
             + (_WS_HEADERS if websocket else "") + "    }\n    ")


# Keep this in the owned location: installing a site must not change http/server scope.
_WS_HEADERS = (
    '        set $unitag_site_upgrade "";\n'
    "        set $unitag_site_connection close;\n"
    '        set $unitag_site_handshake "$http_upgrade:$http_connection";\n'
    "        if ($unitag_site_handshake ~* ^websocket:(?:[^,]*,)*[[:blank:]]*upgrade[[:blank:]]*(?:,|$)) {\n"
    "            set $unitag_site_upgrade websocket;\n"
    "            set $unitag_site_connection upgrade;\n"
    "        }\n"
    "        proxy_set_header Upgrade $unitag_site_upgrade;\n"
    "        proxy_set_header Connection $unitag_site_connection;\n"
)


def _recognized_blocks(prefix, port, owner, header, token):
    # Match exact bytes, including credentials, for current and pre-WebSocket receipts.
    return (_mount_block(prefix, port, owner, header=header, token=token, websocket=enabled)
            for enabled in (True, False))


def render_mount(config, prefix, port, owner, *, header=None, token=None):
    prefix = normalize_public_path(prefix)
    block = _mount_block(prefix, port, owner, header=header, token=token)
    before = route_stamp(config, prefix)
    repeat = block in config
    variants = _recognized_blocks(prefix, port, owner, header, token)
    removable = next((b for b in variants if b in config), None)
    if removable is None and header:
        removable = next((b for b in _recognized_blocks(prefix, port, owner, None, None) if b in config), None)
    original = config.replace(removable, "", 1) if removable else config
    root = _mount_insertion_point(original, prefix)
    if repeat:
        return config
    result = original[:root] + block + original[root:]
    if route_stamp(result, prefix) != before:
        raise MountError("OUTSIDE_ROUTES_CHANGED", "unrelated routes changed")
    return result


def _replace_legacy_routes(config, prefix, port, header, token, expected):
    # Exact-snapshot CAS plus proof the legacy proxy points to this workspace's
    # already verified listener and uses this workspace's private credential.
    spans = []
    before = route_stamp(config, prefix, owned_spans=spans)
    if len(spans) != 2 or not header or not token:
        raise MountError("LEGACY_ROUTE_OWNERSHIP_UNVERIFIED")
    (start, redirect_end), (proxy_start, end) = spans
    if config[redirect_end:proxy_start].strip():
        raise MountError("LEGACY_ROUTE_OWNERSHIP_UNVERIFIED")
    redirect = config[start:redirect_end]
    proxy = config[proxy_start:end]
    if (not re.fullmatch(r"location\s+=\s+" + re.escape(prefix.rstrip("/")) +
                         r"\s*\{\s*(?:absolute_redirect\s+off;\s*)?return\s+308\s+" +
                         re.escape(prefix + "$is_args$args") + r";\s*\}", redirect)
            or not re.match(r"location\s+(?:\^~\s+)?" + re.escape(prefix) + r"\s*\{", proxy)
            or proxy.count("{") != 1 or proxy.count("}") != 1):
        raise MountError("LEGACY_ROUTE_OWNERSHIP_UNVERIFIED")
    directives = _nginx_directives(proxy)
    targets = [args for key, args in directives if key == "proxy_pass"]
    tokens = [args[1:] for key, args in directives
              if key == "proxy_set_header" and args and args[0].lower() == header.lower()]
    if (targets != [(f"http://127.0.0.1:{port}/",)] or tokens != [(token,)]
            or hashlib.sha256(config[start:end].encode()).hexdigest() != expected):
        raise MountError("LEGACY_ROUTE_OWNERSHIP_UNVERIFIED")
    remaining = config[:start] + config[end:]
    if route_stamp(remaining, prefix) != before:
        raise MountError("OUTSIDE_ROUTES_CHANGED")
    return remaining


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
                        raise MountError("DEFAULT_ROUTE_AMBIGUOUS", "ambiguous default route")
                    root = statement[0][0]
                elif words == ["location", "~", r"/\."]:
                    pass  # Standard container hidden-file protection.
                else:
                    path = words[-1]
                    if (words[1:-1] not in ([], ["="], ["^~"])
                            or not re.fullmatch(r"/[A-Za-z0-9_./-]+", path)
                            or path.startswith(prefix) or prefix.startswith(path)):
                        raise MountError("ROUTE_CONFLICT", "conflicting or unsupported existing route")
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
        raise MountError("DEFAULT_ROUTE_MISSING", "no default route")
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
        block = next((b for b in _recognized_blocks(prefix, int(port[1]), owner, header, value)
                      if tail.startswith(b)), None)
        if block:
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
    with _mount_lock(live.parent):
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
        _mount_options(config_path, agent).unlink(missing_ok=True)
        _release_path(config_path, agent).unlink(missing_ok=True)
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


def _proxy_token(workspace, name):
    if name is None:
        return None
    with os.fdopen(open_without_links(workspace_file(workspace, name)), "rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("proxy credential file must be private")
        value = stream.read(513)
        if len(value) > 512:
            raise ValueError("proxy credential file exceeds the read budget")
        return value.decode("ascii").strip()


def _nginx_command(*parts):
    subprocess.run(["/usr/sbin/nginx", "-p", "/tmp/nginx/", *parts], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, check=True, timeout=5)


def recheck_mount(cfg, agent, ws, installation):
    """After the current hook, attest an existing release's unchanged proxy, never rewrite it."""
    def blocked(code):
        return {"state": "unconfirmed", "code": "INSTALL_MOUNT_" + code}

    try:
        try:
            intent = json.loads(read_without_links(_release_path(cfg, agent), 4096))
        except FileNotFoundError:
            return None
        previous, digest = intent["previous"], intent["digest"]
        if not previous or previous == installation:
            return None
        if (os.geteuid() == 0 or cfg != Path.home() / ".openclaw/openclaw.json"
                or not re.fullmatch("[A-Za-z0-9_-]{1,120}", previous)
                or not re.fullmatch("[0-9a-f]{64}", digest)):
            return blocked("SCOPE_MISMATCH")
        live = local_path(NGINX_CONFIG_PATH)
        with _mount_lock(live.parent):
            release = json.loads(read_without_links(cfg.parent / "agent-manage/agents" / (agent + ".json"), 16 << 20))
            if not isinstance(release, dict) or any(release.get(key) != value for key, value in (
                    ("agent_name", agent), ("config_path", str(cfg)), ("workspace", str(ws)), ("archive_sha256", digest))):
                return blocked("RELEASE_MISMATCH")
            bound, prefix = json.loads(read_without_links(_assignment(cfg, agent), 4096))
            if bound != str(ws) or normalize_public_path(prefix) != prefix or intent["scope"] != [bound, prefix]:
                return blocked("SCOPE_MISMATCH")
            seal = _mount_receipt(cfg, agent)
            old = json.loads(read_without_links(seal, 4096))
            if old not in ([bound, prefix, previous], [bound, prefix, installation]):
                return blocked("SCOPE_MISMATCH")
            try:
                options = json.loads(read_without_links(_mount_options(cfg, agent), 4096))
            except FileNotFoundError:
                return blocked("OPTIONS_UNKNOWN")
            owner = hashlib.sha256(json.dumps([bound, agent, prefix]).encode()).hexdigest()
            ws_stat = ws.stat()
            if options["owner"] != owner or options.get("workspaceIdentity") != [ws_stat.st_dev, ws_stat.st_ino]:
                return blocked("SCOPE_MISMATCH")
            if options.get("package") != digest:
                return blocked("RELEASE_MISMATCH")
            port, header, file = options["port"], options["header"], options["file"]
            if type(port) is not int or not 1024 <= port <= 65535 or bool(header) != bool(file):
                return blocked("CONFIG_MISMATCH")
            def checked_ingress():
                cfg_text = read_without_links(live, 256 << 10).decode()
                blocks = _recognized_blocks(prefix, port, owner, header, _proxy_token(ws, file))
                if (not any(b in cfg_text and hashlib.sha256(b.encode()).hexdigest() == options["blockHash"]
                            for b in blocks)
                        or remove_managed_mount(cfg_text, prefix, owner) == cfg_text):
                    raise ValueError("different route")
                validate_nginx_config(cfg_text, resolve_nginx_port(os.environ.get("UNITAG_NGINX_PORT")))
                return cfg_text
            config = checked_ingress()
            if not _owned_listener(ws, port):
                return blocked("LISTENER_MISMATCH")
            if not _active_nginx(live):
                return blocked("INGRESS_UNAVAILABLE")
            if old[-1] == installation:
                # An explicit mount may have settled, or we may have crashed after sealing it.
                return ({"state": "confirmed", "previousInstallation": previous}
                        if options.get("renewal") == [previous, installation] else {"state": "confirmed"})
            _nginx_command("-t", "-c", str(live))
            _nginx_command("-s", "reload", "-c", str(live))
            if (config != checked_ingress() or not _owned_listener(ws, port)
                    or json.loads(read_without_links(_release_path(cfg, agent), 4096)) != intent
                    or json.loads(read_without_links(_assignment(cfg, agent), 4096)) != [bound, prefix]
                    or json.loads(read_without_links(seal, 4096)) != old):
                return blocked("CONFIG_MISMATCH")
            options["renewal"] = [previous, installation]
            atomic_write_bytes(_mount_options(cfg, agent), json.dumps(options).encode())
            atomic_write_bytes(seal, json.dumps([bound, prefix, installation]).encode())
            return {"state": "confirmed", "previousInstallation": previous}
    except subprocess.SubprocessError:
        return blocked("INGRESS_UNAVAILABLE")
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        return blocked("CONFIG_MISMATCH")


def apply_mount(args, before, active_config):
    ws, live = Path.cwd(), local_path(NGINX_CONFIG_PATH)
    if active_config != str(live) or os.geteuid() == 0:
        raise MountError("ACTIVE_INGRESS_REQUIRED", "expected an unprivileged active container ingress")
    cfg = Path.home() / ".openclaw/openclaw.json"
    try:
        assignment = json.loads(read_without_links(_assignment(cfg, args.agent), 4096))
    except FileNotFoundError as exc:
        raise MountError("ASSIGNMENT_MISSING") from exc
    if assignment != [str(ws), args.prefix]:
        raise MountError("ASSIGNMENT_MISMATCH", "not the assigned workspace and prefix")
    if not _owned_listener(ws, args.port):
        raise MountError("WORKSPACE_LISTENER_MISMATCH", "expected this workspace's running IPv4 loopback listener")
    try:
        token = _proxy_token(ws, args.token_file)
    except (OSError, ValueError) as exc:
        raise MountError("PRIVATE_TOKEN_FILE_INVALID") from exc
    owner = hashlib.sha256(json.dumps([str(ws), args.agent, args.prefix]).encode()).hexdigest()
    with _mount_lock(live.parent):
        if json.loads(read_without_links(_assignment(cfg, args.agent), 4096)) != [str(ws), args.prefix]:
            raise MountError("ASSIGNMENT_CHANGED", "Website assignment changed before mount")
        data = read_without_links(live, 256 << 10)
        old = data.decode()
        mode = stat.S_IMODE(live.stat().st_mode)
        if not before.get("outsideRoutes"):
            raise MountError("ROUTE_BASELINE_MISSING")
        if route_stamp(old, args.prefix) != before["outsideRoutes"]:
            raise MountError("OUTSIDE_ROUTES_CHANGED", "outside routes changed since inspect")
        source = old
        previous_hash = getattr(args, "replace_route_sha256", None)
        if previous_hash and f"# unitag-site {owner}\n" not in old:
            source = _replace_legacy_routes(old, args.prefix, args.port, args.token_header, token, previous_hash)
        new = render_mount(source, args.prefix, args.port, owner, header=args.token_header, token=token)
        public = local_path(PUBLIC_ROOT / args.prefix.strip("/"))
        if f"# unitag-site {owner}\n" not in old and public.exists() and any(public.iterdir()):
            raise MountError("PUBLIC_PATH_OCCUPIED", "public path already occupied")
        validate_nginx_config(new, resolve_nginx_port(os.environ.get("UNITAG_NGINX_PORT")))
        if new != old:
            with tempfile.NamedTemporaryFile(dir=live.parent) as draft:
                draft.write(new.encode())
                draft.flush()
                try:
                    _nginx_command("-t", "-c", draft.name)
                except (OSError, subprocess.SubprocessError) as exc:
                    raise MountError("NGINX_CONFIG_TEST_FAILED") from exc
            if read_without_links(live, 256 << 10) != data:
                raise MountError("INGRESS_CHANGED", "ingress changed before activation")
            atomic_write_bytes(live, new.encode())
        try:
            _nginx_command("-s", "reload", "-c", str(live))
        except (OSError, subprocess.SubprocessError):
            if new != old and read_without_links(live, 256 << 10) == new.encode():
                atomic_write_bytes(live, data, mode=mode)
                _nginx_command("-s", "reload", "-c", str(live))
            raise
        if getattr(args, "installation", None):
            block = _mount_block(args.prefix, args.port, owner, header=args.token_header, token=token)
            try:
                release = json.loads(read_without_links(_release_path(cfg, args.agent), 4096))
            except FileNotFoundError:
                release = {}
            package = release.get("digest") if release.get("scope") == assignment else None
            ws_stat = ws.stat()
            options = {"owner": owner, "package": package, "workspaceIdentity": [ws_stat.st_dev, ws_stat.st_ino],
                       "port": args.port, "header": args.token_header, "file": args.token_file,
                       "blockHash": hashlib.sha256(block.encode()).hexdigest()}
            atomic_write_bytes(_mount_options(cfg, args.agent), json.dumps(options).encode())
            atomic_write_bytes(_mount_receipt(cfg, args.agent),
                               json.dumps([str(ws), args.prefix, args.installation]).encode())
    return {"state": "applied", "prefix": args.prefix, "port": args.port}
