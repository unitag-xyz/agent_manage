"""Generation-bound private Unix transport. The Host never starts tenant code."""

import asyncio
import base64
import json
import os
import stat
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from ...core.attachment_uploads import CHUNK_BYTES, disk_io
from ...core.errors import APIError
from .version import implementation

LIMIT = 8 * 1024 * 1024
REQUEST_LIMIT = 24 * 1024 * 1024 + 4096


def encode(frame, limit=LIMIT):
    data = (
        json.dumps(
            frame, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
        + b"\n"
    )
    if len(data) > limit:
        raise APIError("REQUEST_TOO_LARGE", "DSH relay frame exceeds its limit")
    return data


def public_agents(config):
    return {
        k: {f: v[f] for f in ("name", "templateIdentify") if f in v}
        for k, v in config["agents"].items()
    }


def public_model(model, providers={}):
    """The selectable models and their catalog provider, without the provider route."""

    def describe(model):
        return {
            "id": model["id"],
            "vision": model.get("vision") is True,
            "reasoningEfforts": dict.fromkeys(
                model.get("reasoningEfforts") or {}, None
            ),
            **({"provider": providers[model["id"]]} if model["id"] in providers else {}),
        }

    return {**describe(model), "alternatives": [describe(o) for o in model.get("alternatives", [])]}


def checked_model(model):
    """Validate a list reported by the container before the shared Manager uses it."""

    rows = model.get("alternatives") if isinstance(model, dict) else None
    rows = [model, *rows] if isinstance(rows, list) and len(rows) < 512 else []
    if not rows or not all(
        isinstance(row, dict)
        and isinstance(row.get("id"), str) and 0 < len(row["id"]) <= 200
        and type(row.get("vision")) is bool
        and isinstance(row.get("reasoningEfforts"), dict)
        and ("provider" not in row or isinstance(row["provider"], str) and 0 < len(row["provider"]) <= 100)
        for row in rows
    ) or len({row["id"] for row in rows}) != len(rows):
        raise APIError("RUNTIME_MISMATCH", "Invalid DSH model list")
    return model


def public_manifest(config, version):
    return {
        "version": version,
        **({"installedRoster": True} if config.get("installedRoster") is True else {}),
        "model": public_model(config["model"]),
        "agents": public_agents(config),
    }


def compatible_manifest(previous, current):
    """Installed instances may add Agents and refresh models; anything else needs a new generation."""

    if previous == current:
        return True
    return (previous.get("installedRoster") is True and current.get("installedRoster") is True
            and previous["version"] == current["version"]
            and all(name in current["agents"] and (
                data == current["agents"][name] or
                "templateIdentify" not in data and data.get("name") == current["agents"][name].get("name")
            ) for name, data in previous["agents"].items()))


async def open_bound(sock, runtime, generation, mode):
    info = sock.parent.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or info.st_mode & 0o022
        or not stat.S_ISSOCK(sock.lstat().st_mode)
    ):
        raise APIError("RUNTIME_MISMATCH", "Untrusted native relay location")
    r, w = await asyncio.wait_for(asyncio.open_unix_connection(sock, limit=LIMIT), 5)
    try:
        w.write(encode({"mode": mode, "runtime": runtime, "generation": generation}))
        await w.drain()
        reply = json.loads(await asyncio.wait_for(r.readline(), 15))
        if reply.get("runtime") != runtime or reply.get("generation") != generation:
            raise APIError(
                "RUNTIME_MISMATCH", "DSH relay is not the expected container"
            )
        m = reply.get("manifest")
        if (
            not isinstance(m, dict)
            or implementation(m.get("version"), "relay") is None
            or set(m) - {"installedRoster"} != {"version", "model", "agents"}
            or ("installedRoster" in m and m["installedRoster"] is not True)
        ):
            raise APIError("UNSUPPORTED_VERSION", "Unsupported DSH relay")
        return r, w, m
    except BaseException:
        w.close()
        raise


@dataclass(frozen=True)
class RelayTarget:
    path: Path
    mount: Path
    runtime: str
    generation: str
    manifest: dict

    def client(self, event, lost):
        return RelayClient(self, event, lost)


class RelayClient:
    # A dropped relay reconnects on the next request, so it is never permanently failed.
    failed = False

    def __init__(self, target, event, lost):
        self.target, self.event, self.lost = target, event, lost
        self.lock = asyncio.Lock()
        self.pending = {}
        self.seq = 0
        self.writer = self.task = None

    def available(self):
        return True

    async def start(self):
        async with self.lock:
            if self.writer is not None and not self.writer.is_closing():
                return
            t = self.target
            r, w, m = await open_bound(t.path, t.runtime, t.generation, "connect")
            if not compatible_manifest(t.manifest, m):
                w.close()
                raise APIError(
                    "RUNTIME_MISMATCH", "DSH catalog changed within a generation"
                )
            if m.get("installedRoster") is True:
                try:
                    await self.event({"event": "models.updated", "model": m["model"]})
                except BaseException:
                    w.close()
                    raise
            self.writer = w
            self.task = asyncio.create_task(self.read(r, w))

    async def installed_catalog(self):
        await self.start()
        return await self.exchange("installed.catalog", {})

    async def model_names(self):
        try:
            return await self.exchange("model.names", {})
        except APIError:
            # An older instance relay has no such method; model ids remain usable.
            return {}

    async def read(self, r, w):
        try:
            while line := await r.readline():
                frame = json.loads(line)
                if "event" in frame:
                    await self.event(frame)
                elif (f := self.pending.get(frame.get("id"))) and not f.done():
                    if "error" in frame:
                        f.set_exception(
                            APIError(frame["error"], "DSH rejected the relay request")
                        )
                    else:
                        f.set_result(frame["result"])
        except (ConnectionError, ValueError, KeyError, APIError):
            pass
        finally:
            w.close()
            if self.writer is w:
                for f in self.pending.values():
                    if not f.done():
                        f.set_exception(
                            APIError("DISPATCH_UNKNOWN", "Lost native DSH relay")
                        )
                self.writer = None
                self.lost()

    async def exchange(self, method, params):
        if self.writer is None:
            raise APIError("NOT_READY", "No private DSH relay")
        self.seq += 1
        seq = self.seq
        f = self.pending[seq] = asyncio.get_running_loop().create_future()
        try:
            self.writer.write(
                encode(
                    {"id": seq, "method": method, "params": params},
                    REQUEST_LIMIT if method == "send" else LIMIT,
                )
            )
            await self.writer.drain()
            return await asyncio.wait_for(f, 30)
        except (TimeoutError, ConnectionError) as exc:
            raise APIError("DISPATCH_UNKNOWN", "DSH relay did not acknowledge") from exc
        finally:
            self.pending.pop(seq, None)

    @asynccontextmanager
    async def offer(self, sources):
        files = []
        try:
            for source in sources:
                file = await self.exchange(
                    "stage.begin",
                    {"size": source.size, "relativePath": "/".join(source.parts)},
                )
                files.append(file)
                offset = 0
                while offset < source.size:
                    chunk = await disk_io(
                        os.pread,
                        source.descriptor,
                        min(CHUNK_BYTES, source.size - offset),
                        offset,
                    )
                    if not chunk:
                        raise APIError(
                            "ATTACHMENT_UNAVAILABLE", "Staged file ended early"
                        )
                    await self.exchange(
                        "stage.chunk",
                        {
                            "token": file["token"],
                            "offset": offset,
                            "data": base64.b64encode(chunk).decode(),
                        },
                    )
                    offset += len(chunk)
            yield files
        finally:
            if files and self.writer is not None:
                await self.exchange(
                    "stage.drop", {"tokens": [file["token"] for file in files]}
                )

    async def close(self):
        async with self.lock:
            if self.writer:
                self.writer.close()
            if self.task:
                await asyncio.gather(self.task, return_exceptions=True)
