"""Pass only authorized sealed uploads to the co-located native worker."""

import os
import uuid
from contextlib import asynccontextmanager

from ....core.attachment_uploads import disk_io


class LocalUploadDelivery:
    def __init__(self, root):
        self.root = root

    def available(self):
        return True

    @asynccontextmanager
    async def offer(self, sources):
        files = []
        try:
            for source in sources:
                token = uuid.uuid4().hex
                path = self.root / (".unitag-upload-" + token)
                fd = os.open(
                    path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
                )
                files.append(
                    {
                        "token": token,
                        "relativePath": "/".join(source.parts),
                        "size": source.size,
                    }
                )
                with os.fdopen(fd, "wb") as output:
                    await disk_io(source.write_to, output)
            yield files
        finally:
            for file in files:
                (self.root / (".unitag-upload-" + file["token"])).unlink(
                    missing_ok=True
                )
