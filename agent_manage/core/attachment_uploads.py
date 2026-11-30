"""Short-lived, principal-scoped binary uploads for a Chat run."""
import asyncio
import base64
import hashlib
import hmac
import os
import re
import secrets
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import BinaryIO, Callable

from .errors import APIError
from .store import now_ms

MAX_COUNT = 50
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 128 * 1024 * 1024
TTL_SECONDS = 900
CHUNK_BYTES = 256 * 1024
UPLOAD_ID = re.compile(r"[A-Za-z0-9_-]{32}")

CAPABILITY = {
    "maxCount": MAX_COUNT, "maxFileBytes": MAX_FILE_BYTES, "maxTotalBytes": MAX_TOTAL_BYTES,
    "supportsRelativePaths": True, "ttlSeconds": TTL_SECONDS,
}


def relative_path(value):
    if not isinstance(value, str) or not value or not value.isprintable() or any(c in value for c in "\\:\x00"):
        raise APIError("INVALID_ARGUMENT", "Invalid attachment relativePath")
    parts = tuple(value.split("/"))
    try:
        sizes = [len(part.encode("utf-8")) for part in parts]
    except UnicodeError as exc:
        raise APIError("INVALID_ARGUMENT", "Invalid attachment relativePath") from exc
    if (len(parts) > 16 or sum(sizes) + len(parts) - 1 > 1024
            or any(not 1 <= size <= 255 or part in (".", "..") for part, size in zip(parts, sizes))):
        raise APIError("INVALID_ARGUMENT", "Invalid attachment relativePath")
    return parts


def check_paths(paths):
    unique = set(paths)
    if len(unique) != len(paths) or any(parts[:length] in unique for parts in unique for length in range(1, len(parts))):
        raise APIError("INVALID_ARGUMENT", "Attachment paths collide")


def principal(lease):
    return tuple(lease.context.get(key) for key in ("issuer", "subject", "tenantId", "audience"))


async def disk_io(function, *args):
    # Keep the caller's descriptors alive until a cancelled disk operation has stopped.
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


@dataclass(frozen=True)
class AttachmentSource:
    parts: tuple[str, ...]
    size: int
    descriptor: int

    def write_to(self, output):
        offset = 0
        while offset < self.size:
            chunk = os.pread(self.descriptor, min(CHUNK_BYTES, self.size - offset), offset)
            if not chunk:
                raise OSError("Staged attachment ended early")
            output.write(chunk)
            offset += len(chunk)


@dataclass(frozen=True)
class InlineFileSource:
    parts: tuple[str, ...]
    content: str = field(repr=False)

    @property
    def size(self):
        padding = 2 if self.content.endswith("==") else int(self.content.endswith("="))
        return len(self.content) // 4 * 3 - padding

    def write_to(self, output):
        for offset in range(0, len(self.content), CHUNK_BYTES):
            output.write(base64.b64decode(self.content[offset:offset + CHUNK_BYTES], validate=True))


@dataclass
class Upload:
    owner: tuple
    runtime: str
    binding: str
    thread: str
    agent: str
    parts: tuple[str, ...]
    size: int
    expires: int
    token_hash: bytes = field(repr=False)
    authorize: Callable[[], None] = field(repr=False)
    stream: BinaryIO | None = field(default=None, repr=False)
    writing: bool = False


class AttachmentUploads:
    """Pending files are anonymous and close on expiry, shutdown or process exit."""

    def __init__(self, directory):
        self.directory = directory
        self.pending = {}

    def prune(self):
        now = now_ms()
        for key, entry in tuple(self.pending.items()):
            if entry.expires <= now and not entry.writing:
                self.pending.pop(key)
                if entry.stream is not None:
                    entry.stream.close()

    def close(self):
        for entry in self.pending.values():
            if entry.stream is not None:
                entry.stream.close()
        self.pending.clear()

    def prepare(self, service, lease, adapter, params):
        self.prune()
        owner = principal(lease)
        mine = [entry for entry in self.pending.values() if entry.owner == owner]
        size = params["sizeBytes"]
        if (len(mine) >= 100 or sum(entry.size for entry in mine) + size > 2 * MAX_TOTAL_BYTES
                or len(self.pending) >= 256
                or sum(entry.size for entry in self.pending.values()) + size > 4 * MAX_TOTAL_BYTES):
            raise APIError("BUSY", "Pending attachment capacity reached", retryable=True)
        identifier, token = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
        thread_scope = {"runtimeId": adapter.runtime_id, "threadId": params["threadId"]}
        agent = adapter.resolve_scope("runs.create", thread_scope)

        def authorize():
            service.authorize(lease, "attachments.prepare", thread_scope)
            service.authorize(lease, "runs.create", thread_scope)
            if adapter.resolve_scope("runs.create", thread_scope) != agent:
                raise APIError("FORBIDDEN", "The attachment Agent is no longer current")

        authorize()
        expires = now_ms() + TTL_SECONDS * 1000
        self.pending[identifier] = Upload(
            owner, adapter.runtime_id, adapter.host_isolation.binding_id, params["threadId"], agent,
            relative_path(params["relativePath"]), size, expires, hashlib.sha256(token.encode()).digest(), authorize,
        )
        return {"attachmentId": identifier, "uploadToken": token, "expiresAt": expires}

    def authorize_upload(self, identifier, bearer, runtime, binding):
        entry = self.pending.get(identifier)
        if (entry is None or entry.expires <= now_ms() or not isinstance(bearer, str)
                or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", bearer)
                or (runtime, binding) != (entry.runtime, entry.binding)
                or not hmac.compare_digest(hashlib.sha256(bearer[7:].encode()).digest(), entry.token_hash)):
            raise APIError("UNAUTHENTICATED", "Invalid or expired attachment upload")
        entry.authorize()
        return entry

    async def stage(self, entry, chunks):
        if entry.stream is not None:
            return
        if entry.writing:
            raise APIError("BUSY", "Attachment is already uploading", retryable=True)
        entry.writing = True
        stream = None
        try:
            stream = tempfile.TemporaryFile(dir=self.directory)
            size = 0
            async for chunk in chunks:
                size += len(chunk)
                if size > entry.size:
                    raise APIError("REQUEST_TOO_LARGE", "Attachment exceeds its declared size")
                await disk_io(stream.write, chunk)
            if size != entry.size:
                raise APIError("INVALID_ARGUMENT", "Attachment size differs from the declared size")
            await disk_io(stream.flush)
            if entry.expires <= now_ms():
                raise APIError("UNAUTHENTICATED", "Attachment upload expired")
            entry.authorize()
            entry.stream, stream = stream, None
        finally:
            if stream is not None:
                stream.close()
            entry.writing = False

    @contextmanager
    def sources(self, lease, adapter, params, agent):
        self.prune()
        scope = (principal(lease), adapter.runtime_id, adapter.host_isolation.binding_id, params["threadId"], agent)
        entries = []
        for key in params["attachmentIds"]:
            entry = self.pending.get(key)
            if entry is None or entry.stream is None or (entry.owner, entry.runtime, entry.binding, entry.thread, entry.agent) != scope:
                raise APIError("ATTACHMENT_UNAVAILABLE", "An attachment was not uploaded, expired, or is outside this thread")
            entries.append(entry)
        if sum(entry.size for entry in entries) > MAX_TOTAL_BYTES:
            raise APIError("REQUEST_TOO_LARGE", "Attachments exceed the total size budget")
        with ExitStack() as stack:
            sources = []
            for entry in entries:
                descriptor = os.dup(entry.stream.fileno())
                stack.callback(os.close, descriptor)
                sources.append(AttachmentSource(entry.parts, entry.size, descriptor))
            yield sources
