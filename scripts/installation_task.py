"""Submit a documented installer argv in the bound workspace as the existing container user."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_manage.file_io import write_private_json
from agent_manage.installation_task import read_task, task_path
from agent_manage.path_io import local_path, read_without_links


def submit(agent, installation, attempt, argv):
    if os.geteuid() == 0 or not argv:
        raise ValueError("Requires an unprivileged container user and a command")
    cfg = local_path(Path(os.environ.get("OPENCLAW_CONFIG_PATH", "/home/node/.openclaw/openclaw.json")))
    agents = json.loads(read_without_links(cfg, 8 << 20))["agents"]
    matches = [a for a in agents["list"] if a.get("id") == agent]
    if len(matches) != 1 or local_path(Path(matches[0].get("workspace") or agents["defaults"]["workspace"])) != Path.cwd():
        raise ValueError("Not in the registered Agent workspace")
    path = task_path(cfg, agent, installation, attempt)
    local_path(path.parent).mkdir(parents=True, mode=0o700, exist_ok=True)
    digest = hashlib.sha256(json.dumps(argv).encode()).hexdigest()
    fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            locked = False
        old = read_task(cfg, agent, installation, attempt) if not locked else None
        if locked and path.exists():
            old = json.loads(read_without_links(path, 4096))
            if old.get("status") == "running":
                old = {**old, "status": "interrupted"}
        if old:
            if old.get("command") != digest or old.get("scope") != path.stem:
                raise ValueError("Installation already owns a different command")
            return old["status"]
        if not locked:
            raise ValueError("Installation is being accepted; do not resubmit")
        record = {"scope": path.stem, "command": digest, "status": "running"}
        write_private_json(path, record)
        # Inherit the same open lock description across fork. Do not return to the model
        # until the supervisor has detached from the OpenClaw exec process group.
        rd, wr = os.pipe()
        pid = os.fork()
        if pid:
            os.close(wr)
            try:
                if os.read(rd, 1) != b"1":
                    raise RuntimeError("Installation supervisor did not start")
            finally:
                os.close(rd)
            return "running"
        os.close(rd)
        try:
            os.setsid()
            with open(os.devnull, "r+b", buffering=0) as null:
                for n in (0, 1, 2):
                    os.dup2(null.fileno(), n)
            os.write(wr, b"1")
            os.close(wr)
            child = subprocess.Popen(argv, start_new_session=True, close_fds=True)
            try:
                code = child.wait(timeout=3600)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
                code = 124
            write_private_json(path, {**record, "status": "failed" if code else "complete", "exitCode": code})
        except BaseException:
            write_private_json(path, {**record, "status": "failed", "exitCode": 125})
        finally:
            os._exit(0)
    finally:
        os.close(fd)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--agent", required=True)
    p.add_argument("--installation", required=True)
    p.add_argument("--attempt", type=int, default=0)
    p.add_argument("argv", nargs=argparse.REMAINDER)
    args = p.parse_args()
    if args.argv[:1] != ["--"]:
        p.error("Expected -- COMMAND [ARGS...]")
    try:
        status = submit(args.agent, args.installation, args.attempt, args.argv[1:])
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        p.exit(1, f"Installer submission rejected: {type(exc).__name__}\n")
    print(json.dumps({"installationId": args.installation, "status": status}))
    return 1 if status in ("failed", "interrupted") else 0


if __name__ == "__main__":
    raise SystemExit(main())
