"""Single-instance platform transport in the Fly layout 3 image."""

import hashlib
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit

from .adapters.openclaw.platform_host import OpenClawPlatformLocal
from .path_io import local_path
from .platform_runtime import PlatformRuntimePool

STATE = Path("/home/.unitag/fly-chat")
SOCKET = Path("/run/unitag-fly-chat/manager.sock")
NATIVE_HOME = Path("/home/node")


def profile(environment, home=NATIVE_HOME):
    instance = environment.get("ContainerGateway__InstanceIdentify", "")
    machine = environment.get("FLY_MACHINE_ID", "")
    origin = environment.get("UNITAG_AGENT_MANAGER_CONTROL_UI_ORIGIN", "")
    authority = urlsplit(origin)
    if (environment.get("UNITAG_FLY_LAYOUT_VERSION") != "3"
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,46}[a-z0-9]", instance)
            or not re.fullmatch(r"[0-9a-f]{14,16}", machine)
            or origin != f"https://{authority.hostname}" or not authority.hostname
            or not authority.hostname.startswith(instance + ".")
            or not re.fullmatch(r"[a-z0-9.-]{1,253}", authority.hostname)
            or authority.hostname.endswith(".")):
        raise ValueError("Fly Chat requires a layout 3 workload with a trusted identity and native Origin")
    generation = hashlib.sha256(f"fly-chat-v1\n{instance}\n{machine}".encode("ascii")).hexdigest()
    return {"instanceIdentify": instance, "bindingId": generation, "mountRoot": str(home), "gatewayOrigin": origin}


def protect_directory(path):
    local_path(str(path))
    for ancestor in path.parents:
        info = ancestor.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("Fly Chat requires root-controlled state and socket parents")
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise ValueError("Fly Chat requires private root-owned state and socket directories")


def run():
    import fcntl

    from aiohttp import web
    from . import __version__
    from .server import build_service, create_app

    if os.geteuid() != 0:
        raise ValueError("Fly Chat must start from the fixed privileged launcher")
    config = profile(os.environ)
    protect_directory(STATE)
    protect_directory(SOCKET.parent)
    os.umask(0o077)
    fd = os.open(STATE / "manager.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Invalid Fly Chat Manager lock file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        service = build_service({"stateDirectory": str(STATE)})
        pool = PlatformRuntimePool(STATE, service.auth.audience, config, host_factory=OpenClawPlatformLocal)
        release = {"version": __version__, "sourceRoot": str(Path(__file__).resolve().parents[1])}
        web.run_app(create_app(service, pool, release, platform_only=True), path=str(SOCKET), access_log=None)
    finally:
        os.close(fd)
