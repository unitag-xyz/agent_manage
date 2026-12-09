"""Bound template source operations. File I/O after the hook runs as the package UID."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys


MAX_BYTES = 256 * 1024
SUFFIXES = {".md", ".sh", ".js", ".mjs", ".ts", ".html", ".css", ".py", ".json", ".yaml", ".yml", ".toml"}


def allowed(name):
    return (isinstance(name, str) and len(name) <= 240 and
            all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", p) for p in name.split("/")) and
            Path(name).suffix.lower() in SUFFIXES and
            not re.search(r"node_modules|user-data|secrets?|credentials?|password|auth-profiles|private.key", name, re.I))


def initial_sources(root):
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if allowed(p.relative_to(root).as_posix())
            and p.is_file() and not p.is_symlink() and p.stat().st_size <= MAX_BYTES}


def access(root, request, expected):
    name = request["path"]
    if not allowed(name):
        raise ValueError("Invalid source name")
    parts = name.split("/")
    directory = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    with contextlib.ExitStack() as stack:
        base = Path(root)
        if not base.is_absolute() or ".." in base.parts:
            raise ValueError("Invalid workspace")
        parent = os.open("/", directory)
        stack.callback(os.close, parent)
        for part in (*base.parts[1:], *parts[:-1]):
            parent = os.open(part, directory, dir_fd=parent)
            stack.callback(os.close, parent)
        leaf = parts[-1]
        try:
            fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            if name != "install.sh" or expected != "absent" or request["op"] != "edit":
                raise
            data, mode = b"", 0o600
        else:
            with os.fdopen(fd, "rb") as f:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
                    raise ValueError("Not a package source")
                mode = info.st_mode & 0o777
                data = f.read(MAX_BYTES + 1)
            if hashlib.sha256(data).hexdigest() != expected:
                raise ValueError("Source changed outside setup tools")
        source = data.decode("utf-8")
        if request["op"] == "read":
            pos = request.get("offset", 0)
            if type(pos) is not int or not 0 <= pos <= len(source):
                raise ValueError("Invalid offset")
            end = min(pos + 4096, len(source))
            return {"text": source[pos:end], "sha256": expected, "nextOffset": end if end < len(source) else None}
        old, new = request["before"], request["replacement"]
        if (request["op"] != "edit" or not isinstance(old, str) or not isinstance(new, str) or
                old == new or max(len(old), len(new)) > 8192 or request["sha256"] != expected or
                (source.count(old) != 1 if old else bool(source))):
            raise ValueError("Edit must match one exact source span")
        edited = (source.replace(old, new, 1) if old else new).encode()
        if len(edited) > MAX_BYTES:
            raise ValueError("Source too large")
        tmp = ".dsh-edit-" + secrets.token_hex(12)
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(edited)
            os.replace(tmp, leaf, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=parent)
        return {"sha256": hashlib.sha256(edited).hexdigest()}


if __name__ == "__main__":
    try:
        root, request, expected = json.load(sys.stdin)
        print(json.dumps(access(root, request, expected)))
    except (KeyError, TypeError, ValueError, OSError):
        sys.exit(1)
