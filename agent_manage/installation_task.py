"""Read a scoped container-side task receipt without executing tenant code on the Host."""

import fcntl
import hashlib
import json
import os
import re

from .path_io import open_without_links, read_without_links


def task_key(agent, installation, attempt):
    if (not all(isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", v) for v in (agent, installation))
            or type(attempt) is not int or not 0 <= attempt < 2**31):
        raise ValueError("Invalid installation task scope")
    return hashlib.sha256(f"{agent}:{installation}:{attempt}".encode()).hexdigest()


def task_path(config, agent, installation, attempt):
    return config.parent / "agent-manage" / "install-tasks" / (task_key(agent, installation, attempt) + ".json")


def read_task(config, agent, installation, attempt):
    path = task_path(config, agent, installation, attempt)
    try:
        record = json.loads(read_without_links(path, 4096))
    except FileNotFoundError:
        return None
    if not isinstance(record, dict) or record.get("scope") != path.stem or record.get("status") not in (
            "running", "complete", "failed"):
        raise ValueError("Invalid installation task receipt")
    if record["status"] == "running":
        # The supervisor holds this lock, not the shell or any daemon launched by the package.
        fd = open_without_links(path.with_suffix(".lock"))
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return record
            latest = json.loads(read_without_links(path, 4096))
            if latest == record:
                return {**record, "status": "interrupted"}
            if (not isinstance(latest, dict) or latest.get("scope") != path.stem
                    or latest.get("status") not in ("complete", "failed")):
                raise ValueError("Invalid final installation task receipt")
            return latest
        finally:
            os.close(fd)
    return record
