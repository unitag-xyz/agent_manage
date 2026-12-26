"""Deliver uploaded bytes through a deployment-owned, runtime-specific volume."""
import fcntl
import os
import re
import secrets
import shutil
import stat
import time

from ...core.attachment_uploads import check_paths
from ...core.errors import APIError
from .upload_message import BATCH_NAME, NATIVE_ROOT

RETENTION_SECONDS = 24 * 60 * 60
MAX_DELIVERY_BYTES = 512 * 1024 * 1024
MAX_BATCHES = 128
BATCH = re.compile(r"(?:\.pending-)?" + BATCH_NAME)


class OpenClawUploadDelivery:
    def __init__(self, directory, mountpoint):
        self.directory, self.mountpoint = directory, mountpoint

    def open_root(self):
        # Docker creates this directory in the runtime's state when it starts a container
        # with the volume. Without it the Agent could never read a delivered file.
        if not stat.S_ISDIR(self.mountpoint.lstat().st_mode):
            raise OSError("The runtime does not mount the attachment volume")
        # Only deployment-owned ancestors may name this directory. The runtime
        # receives this volume read-only and cannot create links here.
        for parent in reversed(self.directory.parents):
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
                raise OSError("Untrusted attachment volume ancestor")
        descriptor = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o711
                    or os.fstatvfs(descriptor).f_flag & os.ST_RDONLY):
                raise OSError("The attachment volume must be writable, Manager-owned and mode 0711")
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor

    def available(self):
        try:
            os.close(self.open_root())
            return True
        except OSError:
            return False

    def deliver(self, sources):
        check_paths([source.parts for source in sources])
        try:
            root = self.open_root()
            try:
                fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self.write_batch(sources)
            finally:
                os.close(root)
        except BlockingIOError as exc:
            raise APIError("BUSY", "Attachment delivery is busy", retryable=True) from exc
        except OSError as exc:
            raise APIError("ATTACHMENT_DELIVERY_FAILED", "Runtime attachment volume is unavailable") from exc

    def write_batch(self, sources):
        size = sum(source.size for source in sources)
        now = int(time.time())
        used_bytes = used_batches = 0
        for path in self.directory.iterdir():
            match = BATCH.fullmatch(path.name)
            if not match:
                continue
            expires, stored_size = map(int, match.group(1, 2))
            if path.name.startswith(".pending-") or expires <= now:
                shutil.rmtree(path)
            else:
                used_bytes += stored_size
                used_batches += 1
        if used_batches >= MAX_BATCHES or used_bytes + size > MAX_DELIVERY_BYTES:
            raise APIError("BUSY", "Runtime attachment storage is full", retryable=True)

        name = f"{now + RETENTION_SECONDS}-{size}-{secrets.token_hex(16)}"
        pending = self.directory / (".pending-" + name)
        pending.mkdir(mode=0o700)
        try:
            for source in sources:
                destination = pending.joinpath(*source.parts)
                destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                # Intermediate directories created by pathlib may inherit a strict umask.
                for parent in destination.relative_to(pending).parents:
                    if parent.parts:
                        pending.joinpath(parent).chmod(0o755)
                with destination.open("xb") as output:
                    source.write_to(output)
                    os.fchmod(output.fileno(), 0o644)
            pending.chmod(0o755)
            pending.rename(self.directory / name)
        except BaseException:
            shutil.rmtree(pending)
            raise

        return {"directory": f"{NATIVE_ROOT}/{name}", "files": ["/".join(source.parts) for source in sources]}
