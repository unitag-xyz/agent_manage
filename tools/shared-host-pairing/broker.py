"""Socket-activated Host enrollment; no shell, browser endpoint or arbitrary Docker command."""
import base64
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys


CATALOG = Path("/run/unitag-chat/b")
RECEIPTS = Path("/var/lib/unitag-chat-pair")
APPROVE = Path(__file__).with_name("approve.mjs")
DOCKER = ("/usr/bin/docker", "--host", "unix:///var/run/docker.sock")
LABELS = '{{.Id}} {{.State.Running}} {{index .Config.Labels "unitag.managed"}} {{index .Config.Labels "unitag.instance-identify"}}'


def refused(reason):
    print(f"Native enrollment refused: {reason}", file=sys.stderr)
    return False


def read_command(argv):
    return subprocess.check_output(argv, timeout=1.5, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL).decode().strip()


def validate(request):
    patterns = (r"[a-z0-9][a-z0-9-]{1,46}[a-z0-9]", r"[a-f0-9]{64}",
                r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", r"[a-zA-Z0-9_-]{43}")
    if (not isinstance(request, list) or len(request) != 4 or
            not all(isinstance(v, str) and re.fullmatch(p, v) for v, p in zip(request, patterns))):
        raise ValueError("Invalid enrollment request")
    instance, generation, request_id, key = request
    if base64.urlsafe_b64encode(base64.urlsafe_b64decode(key + "=")).decode().rstrip("=") != key:
        raise ValueError("Noncanonical device key")
    return instance, generation, request_id, key


def reserve(directory, generation, request_id, key):
    # One enrollment per container lifetime. A re-created request after removal
    # or revocation must not silently re-enroll a device, even after a Host reboot.
    receipt = directory / generation
    data = f"{request_id} {key}\n".encode()
    try:
        fd = os.open(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return receipt.read_bytes() == data
    with os.fdopen(fd, "wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return True


def provision(request):
    instance, generation, request_id, key = validate(request)
    # Catalog and scripts are installed by the Host, never read from tenant mounts.
    def current():
        profile = json.loads((CATALOG / (instance + ".json")).read_bytes())
        version = profile.get("nativeVersion")
        if (profile.get("instanceIdentify") == instance and profile.get("bindingId") == generation
                and isinstance(version, str) and re.fullmatch(r"2026\.7\.[1-9][0-9]{0,5}(?:-[1-9][0-9]{0,5})?", version)
                and read_command([*DOCKER, "inspect", "--type", "container", "--format", LABELS, "unitag-instance-" + instance])
                == f"{generation} true true {instance}"):
            return version

    version = current()
    if not version:
        return refused("stale container binding")
    if not reserve(RECEIPTS, generation, request_id, key):
        return refused("conflicting enrollment receipt")
    result = subprocess.run([*DOCKER, "exec", "-i", "--user", "1000:1000", "--workdir", "/app", generation,
                             "/usr/local/bin/node", "--input-type=module", "-", request_id, key, version],
                            input=APPROVE.read_bytes(), timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode != 0:
        return refused("native approval not confirmed")
    return current() == version or refused("binding changed after approval")


def serve(client):
    pid, uid, _ = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    # The socket group is shared with Gateway. Only the actual systemd Manager
    # main process, not another service with the same UID/GID, can nominate a key.
    if uid != 1000 or str(pid) != read_command(["/usr/bin/systemctl", "show", "-p", "MainPID", "--value",
                                               "unitag-agent-manager.service"]):
        return refused("caller is not the shared Manager")
    client.settimeout(1)
    with client.makefile("rb") as stream:
        line = stream.readline(321)
    return len(line) <= 320 and line.endswith(b"\n") and provision(json.loads(line))


if __name__ == "__main__":
    with socket.socket(fileno=os.dup(0)) as client:
        try:
            ok = serve(client)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            ok = refused(type(exc).__name__)
        client.sendall(b"OK\n" if ok else b"NO\n")
