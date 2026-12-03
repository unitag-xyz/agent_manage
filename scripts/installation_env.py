"""Read-only facts for an install conversation. Run inside the target container."""

import json
import os
import re
import shutil
from pathlib import Path


PERSISTENT = "/home/node/.openclaw/nginx/nginx.conf"
FALLBACK = "/tmp/nginx/fallback-nginx.conf"
BROWSERS = ("google-chrome", "google-chrome-stable", "chrome", "chromium", "chromium-browser",
            "chrome-headless-shell", "headless_shell")


def browser_path(fixed, caches):
    for name in BROWSERS:
        if path := shutil.which(name):
            return path
    for binary in fixed:
        if binary.is_file() and os.access(binary, os.X_OK):
            return str(binary)
    for cache in caches:
        for pattern in ("chromium-*/chrome-linux*/chrome", "chromium_headless_shell-*/chrome-linux/headless_shell",
                        "chromium_headless_shell-*/chrome-headless-shell-linux*/chrome-headless-shell"):
            for binary in sorted(cache.glob(pattern)):
                if binary.is_file() and os.access(binary, os.X_OK):
                    return str(binary)
    return None


def _listen_ports(process):
    try:
        sockets = set()
        for fd in (process / "fd").iterdir():
            try:
                match = re.fullmatch(r"socket:\[(\d+)\]", os.readlink(fd))
            except OSError:
                continue
            if match:
                sockets.add(match[1])
        if not sockets:
            return None
        ports = set()
        for family in ("tcp", "tcp6"):
            table = process / "net" / family
            if not table.exists():
                continue
            for row in table.read_text().splitlines()[1:]:
                fields = row.split()
                if len(fields) >= 10 and fields[3] == "0A" and fields[9] in sockets:
                    ports.add(int(fields[1].rsplit(":", 1)[1], 16))
        return sorted(ports) or None
    except (OSError, ValueError, IndexError):
        return None


def nginx_master(proc):
    masters = []
    for process in proc.glob("[0-9]*"):
        try:
            if (process / "comm").read_text().strip() != "nginx":
                continue
            cmd = (process / "cmdline").read_bytes().replace(b"\0", b" ").split()
            if cmd[:3] != [b"nginx:", b"master", b"process"]:
                continue
            # The command line can contain inline config/credentials. Return only known path labels.
            config = next((p for p in (PERSISTENT, FALLBACK)
                           if (b"-c", p.encode()) in zip(cmd, cmd[1:])), None)
            masters.append({"config": config, "listenPorts": _listen_ports(process)})
        except OSError:
            continue
    known = [m for m in masters if m["config"]]
    if len(known) == 1:
        return known[0]
    return masters[0] if len(masters) == 1 else None


def runtime_facts():
    caches = [Path.home() / ".cache/ms-playwright", Path("/ms-playwright")]
    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")
    if os.path.isabs(override):
        caches.insert(0, Path(override))
    return {"cwd": os.getcwd(), "cwdWritable": os.access(".", os.W_OK | os.X_OK),
                      "uid": os.geteuid(), "node": shutil.which("node"), "nginx": shutil.which("nginx"),
                      "nginxMaster": nginx_master(Path("/proc")),
                      "chromeExecutable": browser_path([Path("/opt/google/chrome/chrome"),
                                                        Path("/usr/lib/chromium/chromium")], caches)}


if __name__ == "__main__":
    print(json.dumps(runtime_facts()))
