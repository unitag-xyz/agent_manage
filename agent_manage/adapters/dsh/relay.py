"""Run inside a DSH container only; expose no TCP listener or Manager credentials."""

import argparse
import asyncio
import base64
import json
import os
import re
import socket
import stat
import struct
import uuid
from contextlib import contextmanager
from pathlib import Path

from ...core.attachment_uploads import (
    CHUNK_BYTES,
    MAX_COUNT,
    MAX_FILE_BYTES,
    MAX_TOTAL_BYTES,
    relative_path,
)
from ...core.errors import APIError
from .factory import local_policy
from .relay_link import REQUEST_LIMIT, encode, public_manifest
from .version import load_implementation

NATIVE = {
    "commands",
    "usage",
    "stats",
    "open",
    "send",
    "select",
    "image",
    "page",
    "message",
    "cancel",
    "pressure",
    "approvals",
    "decide",
    "questions.answer",
    "questions.list",
    "tasks.get",
    "tasks.list",
    "tasks.cancel",
}


class Relay:
    def __init__(self, policy, runtime, generation, peer_uid):
        if not re.fullmatch(
            r"[a-z0-9][a-z0-9-]{1,46}[a-z0-9]", runtime
        ) or not re.fullmatch(r"[a-f0-9]{64}", generation):
            raise ValueError("Invalid provisioned instance or generation")
        ctx, cfg, version = local_policy(
            {"id": runtime, "environmentId": "container", "configPath": str(policy)}
        )
        client = load_implementation(version, "relay", "client")
        if client is None:
            raise ValueError("Unsupported DSH release")
        self.manifest = public_manifest(cfg, version)
        self.version = version
        self.runtime, self.generation, self.peer_uid = runtime, generation, peer_uid
        self.root = ctx.state_dir
        # link reserves the only connection; writer receives events once its manifest is sent.
        self.link = self.writer = None
        self.native = client.Native(ctx, cfg, self.event, self.lost, instance_shell=(
            Path(policy) == Path("/var/lib/unitag-dsh/chat2.json") and os.geteuid() == os.getuid() == 1000
            and os.getegid() == os.getgid() == 1000 and os.environ.get("UNITAG_AGENT_MANAGER_ENGINE") == "dsh"
            and os.environ.get("UNITAG_AGENT_MANAGER_RUNTIME") == "container" and Path("/.dockerenv").is_file()
        ))

    async def event(self, frame):
        if frame.get("event") == "models.updated":
            self.manifest["model"] = frame["model"]
        w = self.writer
        if w and not w.is_closing():
            try:
                w.write(encode(frame))
                await asyncio.wait_for(w.drain(), 3)
            except (TimeoutError, ConnectionError):
                w.close()

    def lost(self):
        if self.link:
            self.link.close()

    async def handle(self, r, w):
        staged = {}

        def drop(token):
            item = staged.pop(token, None)
            if item:
                stream, path, _ = item
                stream.close()
                path.unlink(missing_ok=True)

        try:
            _, uid, _ = struct.unpack(
                "3i",
                w.get_extra_info("socket").getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, 12
                ),
            )
            if uid != self.peer_uid:
                return
            hello = json.loads(await asyncio.wait_for(r.readline(), 4))
            if hello == {"mode": "models.refresh", "generation": self.generation}:
                w.write(encode({"state": await self.native.refresh_model()}))
                await w.drain()
                return
            if hello not in (
                {"mode": m, "runtime": self.runtime, "generation": self.generation}
                for m in ("probe", "connect")
            ):
                return
            connected = hello["mode"] == "connect"
            if connected:
                if self.link is not None:
                    return
                self.link = w
            await self.native.start()
            if self.manifest.get("installedRoster"):
                self.manifest["agents"] = await self.native.installed_catalog()
            w.write(
                encode(
                    {
                        "runtime": self.runtime,
                        "generation": self.generation,
                        "manifest": self.manifest,
                    }
                )
            )
            if connected:
                self.writer = w
            await w.drain()
            if not connected:
                return
            while line := await r.readline():
                q = json.loads(line)
                ident, m, p = q["id"], q["method"], q["params"]
                try:
                    if m == "stage.begin":
                        size = p["size"]
                        rel = "/".join(relative_path(p["relativePath"]))
                        if (
                            type(size) != int
                            or not 0 <= size <= MAX_FILE_BYTES
                            or len(staged) >= MAX_COUNT
                            or size + sum(i[2]["size"] for i in staged.values())
                            > MAX_TOTAL_BYTES
                        ):
                            raise APIError("REQUEST_TOO_LARGE", "Invalid transfer size")
                        token = uuid.uuid4().hex
                        path = self.root / (".unitag-upload-" + token)
                        stream = os.fdopen(
                            os.open(
                                path,
                                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                0o600,
                            ),
                            "wb",
                            buffering=0,
                        )
                        result = {"token": token, "relativePath": rel, "size": size}
                        staged[token] = stream, path, result
                    elif m == "stage.chunk":
                        stream, _, meta = staged[p["token"]]
                        if (
                            not isinstance(p["data"], str)
                            or len(p["data"]) > ((CHUNK_BYTES + 2) // 3) * 4
                        ):
                            raise ValueError()
                        buf = base64.b64decode(p["data"], validate=True)
                        if (
                            p["offset"] != stream.tell()
                            or not 1 <= len(buf) <= CHUNK_BYTES
                            or stream.tell() + len(buf) > meta["size"]
                        ):
                            raise ValueError()
                        if stream.write(buf) != len(buf):
                            raise OSError()
                        result = {}
                    elif m == "stage.drop":
                        for t in p["tokens"]:
                            drop(t)
                        result = {}
                    elif m == "setup.status":
                        setup = load_implementation(self.version, "relay", "instance_setup")
                        key, _ = setup.identity(self.runtime, self.generation, p["installation"], p["agent"], p["sha256"])
                        try:
                            result = await asyncio.to_thread(setup.request, key, {"op":"status"})
                        except FileNotFoundError:
                            raise APIError("NOT_FOUND", "Installation receipt unavailable")
                    elif m == "installed.catalog" and not p and self.manifest.get("installedRoster"):
                        self.manifest["agents"] = result = await self.native.installed_catalog()
                    elif m == "model.names" and not p:
                        result = await self.native.model_names()
                    elif m in NATIVE:
                        if p.get("agent") not in self.manifest[
                            "agents"
                        ] or not re.fullmatch(
                            r"[A-Za-z0-9_-]{1,120}", p.get("session", "")
                        ):
                            raise APIError(
                                "FORBIDDEN", "Unknown native session or agent"
                            )
                        if m == "send" and any(
                            f != staged[f["token"]][2]
                            or staged[f["token"]][0].tell() != f["size"]
                            for f in p.get("offered", [])
                        ):
                            raise APIError("FORBIDDEN", "Upload not owned by this link")
                        result = await self.native.exchange(m, p)
                    else:
                        raise APIError("UNSUPPORTED", "Unknown native method")
                    out = {"id": ident, "result": result}
                except APIError as exc:
                    out = {"id": ident, "error": exc.code}
                except (ValueError, TypeError, KeyError):
                    out = {"id": ident, "error": "INVALID_ARGUMENT"}
                w.write(encode(out))
                await asyncio.wait_for(w.drain(), 10)
        except (ConnectionError, OSError, TimeoutError, ValueError, KeyError, APIError):
            pass
        finally:
            for t in list(staged):
                drop(t)
            if self.link is w:
                self.link = self.writer = None
            w.close()


@contextmanager
def own_socket(path):
    import fcntl

    if (
        not path.is_absolute()
        or path.parent.resolve() != path.parent
        or path.parent.stat().st_uid not in (0, os.geteuid())
        or path.parent.stat().st_mode & 0o022
    ):
        raise ValueError("Use an operator-provisioned private socket directory")
    lockfile = path.with_suffix(".owner")
    with os.fdopen(
        os.open(lockfile, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "wb"
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
        if info:
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                raise ValueError("Refusing to replace a foreign object")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise ValueError("Relay socket is live")
        yield


async def main(args):
    relay = Relay(args.policy, args.instance, args.generation, args.peer_uid)
    path = Path(args.socket)
    with own_socket(path):
        server = await asyncio.start_unix_server(
            relay.handle, path, limit=REQUEST_LIMIT
        )
        identity = path.lstat()
        os.chmod(path, 0o660)
        try:
            async with server:
                await server.serve_forever()
        finally:
            await relay.native.close()
            if path.exists() and os.path.samestat(identity, path.lstat()):
                path.unlink()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("instance", "generation", "policy", "socket"):
        p.add_argument("--" + key, required=True)
    p.add_argument("--peer-uid", type=int, required=True)
    asyncio.run(main(p.parse_args()))
