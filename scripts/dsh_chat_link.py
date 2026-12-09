"""Docker exec stdio endpoint. Run as the container user from the mounted release."""
import asyncio
import fcntl
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace


def main(mode, instance, generation):
    if (os.geteuid() != 1000 or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,46}[a-z0-9]", instance)
            or not re.fullmatch(r"[0-9a-f]{64}", generation)):
        raise ValueError("Invalid DSH relay identity")
    root = Path("/tmp/unitag-chat2")
    root.mkdir(mode=0o700, exist_ok=True)
    if root.resolve() != root or root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077:
        raise ValueError("Expected private container relay directory")
    path = str(root / (generation + ".sock"))
    if mode == "serve":
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from agent_manage.adapters.dsh.relay import main as serve
        asyncio.run(serve(SimpleNamespace(instance=instance, generation=generation, socket=path,
                                          policy="/var/lib/unitag-dsh/chat2.json", peer_uid=os.geteuid())))
        return
    if mode != "link":
        raise ValueError("Unknown relay mode")
    with socket.socket(socket.AF_UNIX) as peer:
        with os.fdopen(os.open(root / "bootstrap.lock", os.O_NOFOLLOW | os.O_CREAT | os.O_WRONLY, 0o600), "wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                peer.connect(path)
            except (FileNotFoundError, ConnectionRefusedError):
                child = subprocess.Popen([sys.executable, "-IB", str(Path(__file__).resolve()), "serve", instance, generation],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         start_new_session=True)
                deadline = time.monotonic() + 5
                while True:
                    try:
                        peer.connect(path)
                        break
                    except (FileNotFoundError, ConnectionRefusedError):
                        if child.poll() is not None or time.monotonic() >= deadline:
                            raise RuntimeError("DSH relay not ready")
                        time.sleep(0.05)

        def upload():
            try:
                while data := os.read(0, 16384):
                    peer.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    peer.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        threading.Thread(target=upload, daemon=True).start()
        while data := peer.recv(16384):
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main(*sys.argv[1:])
