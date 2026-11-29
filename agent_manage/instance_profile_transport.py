"""Private HTTP endpoints for Host brokers and instance-scoped socket listeners."""

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import socket
import sqlite3
import stat
import struct

from aiohttp import web
from .core.instance_profiles import ProfileNotInitializedError


_PROFILE_ROOT = Path("/var/lib/unitag-instance-profiles")
_IDENTIFY = re.compile(r"[a-z0-9][a-z0-9-]{1,46}[a-z0-9]")
_log = logging.getLogger(__name__)


class ScopedProfileSockets:
    def __init__(self, store, root=_PROFILE_ROOT):
        self.store = store
        self.root = root
        self.listeners = {}

    def _directories(self):
        try:
            root_stat = self.root.lstat()
        except FileNotFoundError:
            return {}
        if not stat.S_ISDIR(root_stat.st_mode) or root_stat.st_uid != 0 or root_stat.st_mode & 0o027:
            return {}
        directories = {}
        for path in self.root.iterdir():
            if not _IDENTIFY.fullmatch(path.name):
                continue
            try:
                metadata = path.lstat()
            except FileNotFoundError:
                continue
            if (stat.S_ISDIR(metadata.st_mode) and metadata.st_uid == 0
                    and metadata.st_gid == root_stat.st_gid and not metadata.st_mode & 0o006):
                directories[path] = (metadata.st_dev, metadata.st_ino)
        return directories

    async def reconcile(self):
        directories = self._directories()
        for path, (identity, runner) in list(self.listeners.items()):
            if directories.get(path) != identity:
                del self.listeners[path]
                await runner.cleanup()
        for path, identity in directories.items():
            if path in self.listeners:
                continue
            if len(self.listeners) >= 512:
                break
            endpoint = path / "profile.sock"
            app = web.Application()
            add_instance_profile_routes(app, self.store, instance=path.name)
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
            await runner.setup()
            try:
                if os.path.lexists(endpoint):
                    if not stat.S_ISSOCK(endpoint.lstat().st_mode):
                        raise OSError("Expected a profile socket")
                    endpoint.unlink()
                await web.UnixSite(runner, str(endpoint)).start()
                endpoint.chmod(0o666)
            except OSError:
                await runner.cleanup()
                _log.warning("Could not expose an instance profile socket")
                continue
            self.listeners[path] = (identity, runner)

    async def run(self):
        try:
            while True:
                try:
                    await self.reconcile()
                except OSError:
                    _log.warning("Could not reconcile instance profile sockets")
                await asyncio.sleep(3)
        finally:
            for _, runner in self.listeners.values():
                await runner.cleanup()
            self.listeners.clear()


def _is_local(request):
    transport = request.transport
    peer = transport.get_extra_info("socket") if transport else None
    return peer if peer and peer.family == socket.AF_UNIX and "Origin" not in request.headers else None


def _host_peer(request):
    peer = _is_local(request)
    if peer is None or not hasattr(socket, "SO_PEERCRED"):
        return False
    try:
        credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        return struct.unpack("3i", credentials)[1] == 0
    except OSError:
        return False


def add_instance_profile_routes(app, get_store, *, instance=None):
    # The scoped app must be served on the listener provisioned for this instance.
    # Never infer this binding from a request body, header, or environment variable.
    slots = asyncio.Semaphore(4)
    prefix = "/v1/instance-profile" if instance is not None else "/v1/internal/instance-profiles"

    def wrap(operation):
        async def handle(request):
            authorized = _is_local(request) if instance is not None else _host_peer(request)
            if not authorized:
                return web.json_response({"ok": False, "error": "Forbidden"}, status=403)
            if slots.locked():
                return web.json_response({"ok": False, "error": "Profile service busy"}, status=503)
            async with slots:
                try:
                    result = await operation(request)
                except (ValueError, TypeError, asyncio.IncompleteReadError, TimeoutError):
                    return web.json_response({"ok": False, "error": "Invalid profile request"}, status=400)
                except ProfileNotInitializedError:
                    return web.json_response({"ok": False, "error": "Waiting for the platform baseline"}, status=503)
                except (OSError, sqlite3.Error):
                    return web.json_response({"ok": False, "error": "Profile storage unavailable"}, status=503)
            return web.json_response({"ok": True, "result": result}, headers={"Cache-Control": "no-store"})
        return handle

    async def data(request, limit=32768):
        raw = await asyncio.wait_for(request.content.readexactly(request.content_length), 3) if (
            request.content_length is not None and 0 < request.content_length <= limit
        ) else None
        if raw is None:
            raise ValueError("Invalid request size")
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise ValueError("Invalid request")
        return body

    async def single(request):
        target = instance if instance is not None else request.match_info["instance"]
        if request.method == "GET":
            return await asyncio.to_thread(lambda: get_store().get(target))
        patch = await data(request)
        return await asyncio.to_thread(lambda: get_store().update(target, patch, require_seed=instance is not None))

    async def batch(request):
        body = await data(request, 1024 * 1024)
        if "instanceIdentifies" not in body or body.keys() - {"instanceIdentifies", "baselines"}:
            raise ValueError("Invalid batch request")
        ids, baselines = body["instanceIdentifies"], body.get("baselines")

        def read():
            store = get_store()
            if baselines is not None:
                return store.seed_many(ids, baselines)
            return store.get_many(ids)

        return await asyncio.to_thread(read)

    async def pending(request):
        return await asyncio.to_thread(lambda: get_store().pending(request.query.get("after", "")))

    async def acknowledge(request):
        body = await data(request)
        if set(body) != {"instanceIdentify", "revision"}:
            raise ValueError("Invalid acknowledgement")
        await asyncio.to_thread(lambda: get_store().acknowledge(body["instanceIdentify"], body["revision"]))

    async def seed(request):
        body = await data(request)
        if set(body) != {"instanceIdentify", "profile"}:
            raise ValueError("Invalid profile initialization")
        return await asyncio.to_thread(lambda: get_store().seed(body["instanceIdentify"], body["profile"]))

    single_path = prefix if instance is not None else prefix + "/{instance}"
    app.router.add_get(single_path, wrap(single), allow_head=False)
    app.router.add_patch(single_path, wrap(single))
    if instance is None:
        app.router.add_post(prefix + "/batch", wrap(batch))
        app.router.add_get("/v1/internal/profile-sync/pending", wrap(pending), allow_head=False)
        app.router.add_post("/v1/internal/profile-sync/ack", wrap(acknowledge))
        app.router.add_post("/v1/internal/profile-sync/seed", wrap(seed))
