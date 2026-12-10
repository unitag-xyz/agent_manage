"""A dedicated native process, independent of individual browser connections."""

import asyncio
import json
import os
import re
from pathlib import Path

from ....core.errors import APIError
from ....settings import MODEL_GATEWAY_CONFIGS
from urllib.parse import quote, unquote


def image_policy(config):
    selected = config.get("model", {}).get("baseUrl")
    if not isinstance(selected, str):
        return None
    for gateway in MODEL_GATEWAY_CONFIGS.values():
        match = re.fullmatch(re.escape(gateway.origin) + r"/aigateway/([^/]+)/v1", selected)
        if not match:
            continue
        shop = unquote(match[1])
        if not shop or shop in (".", "..") or not all(c >= " " and c not in "/\\\x7f" for c in shop):
            return None
        if quote(shop, safe="") != match[1]:
            return None
        return {"catalog":gateway.model_catalog_url(shop), "shop":selected, "default":gateway.base_url,
                "quality":config.get("imageQuality", "low")}
    return None


class Native:
    def __init__(self, context, config, event, lost, *, instance_shell=False):
        self.ctx, self.config, self.event, self.lost = context, config, event, lost
        self.proc = self.reader = self.lockfile = None
        self.start_lock = asyncio.Lock()
        self.roster_lock = asyncio.Lock()
        self.roster_stamp = None
        self.pending = {}
        self.serial = 0
        self.instance_shell = instance_shell

    async def start(self):
        async with self.start_lock:
            if self.proc is not None:
                if self.reader.done():
                    raise APIError("NOT_READY", "Restart the failed DSH runtime")
                return
            import fcntl

            root = self.ctx.state_dir
            lock = (root / ".manager.lock").open("a")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # A previous Manager crash may have left an unconsumed private transfer.
                for old in root.glob(".unitag-upload-*"):
                    if re.fullmatch(r"\.unitag-upload-[a-f0-9]{32}", old.name):
                        old.unlink(missing_ok=True)
                env = {
                    k: os.environ[k]
                    for k in ("PATH", "LANG", "SYSTEMROOT")
                    if k in os.environ
                }
                # Managed Host networks reach remote model APIs only through the injected
                # egress proxy. Do not inherit unrelated process credentials or NODE_OPTIONS.
                if os.environ.get("NODE_USE_ENV_PROXY") == "1":
                    env.update({k: os.environ[k] for k in ("NODE_USE_ENV_PROXY", "HTTP_PROXY",
                                "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy") if k in os.environ})
                if self.instance_shell:
                    env["UNITAG_DSH_INSTANCE_SHELL"] = "1"
                    env.update({k: os.environ[k] for k in ("HTTP_PROXY","HTTPS_PROXY","ALL_PROXY","NO_PROXY",
                        "http_proxy","https_proxy","all_proxy","no_proxy","PLAYWRIGHT_BROWSERS_PATH","CHROMIUM_PATH",
                        "NODE_EXTRA_CA_CERTS","SSL_CERT_FILE","REQUESTS_CA_BUNDLE") if k in os.environ})
                env.update(
                    HOME=str(root),
                    DSH_HOME=str(root / ".dsh"),
                    DSH_AGENTS_HOME=str(root / "isolated-agents"),
                    NARB_DISABLE_NATIVE_CACHE="1",
                )
                self.proc = await asyncio.create_subprocess_exec(
                    self.ctx.executable,
                    str(Path(__file__).with_name("worker.mjs")),
                    self.config["dependencies"],
                    str(root),
                    cwd=root,
                    env=env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    limit=8 * 1024 * 1024,
                )
                self.lockfile = lock
            except BaseException:
                lock.close()
                raise
            self.reader = asyncio.create_task(self.read())
            try:
                await self.exchange(
                    "boot", {**{k: self.config[k] for k in ("agents", "model", "key")},
                             "installedRoster": self.config.get("installedRoster") is True,
                             "publicBaseUrl": self.config.get("publicBaseUrl"), "imagePolicy":image_policy(self.config)}
                )
            except BaseException:
                await self.close()
                raise

    async def installed_catalog(self):
        from .roster import installed_agents
        from ..relay_link import FAMILY, public_manifest
        await self.start()
        async with self.roster_lock:
            root = self.ctx.state_dir
            st = (root / "installation.json").lstat()
            stamp = (st.st_ino, st.st_mtime_ns)
            if stamp != self.roster_stamp:
                agents = await asyncio.to_thread(installed_agents, root)
                changed = {k: v for k, v in agents.items() if self.config["agents"].get(k) != v}
                if self.config["agents"].keys() - agents.keys():
                    raise APIError("RUNTIME_MISMATCH", "Installed DSH agent disappeared")
                if changed:
                    await self.exchange("roster.update", {"agents": changed})
                self.config["agents"] = agents
                self.roster_stamp = stamp
            return public_manifest(self.config, FAMILY)["agents"]

    async def read(self):
        try:
            while line := await self.proc.stdout.readline():
                frame = json.loads(line)
                if "event" in frame:
                    await self.event(frame)
                elif (
                    future := self.pending.get(frame.get("id"))
                ) and not future.done():
                    if "error" in frame:
                        future.set_exception(
                            APIError(frame["error"], "DSH rejected the request")
                        )
                    else:
                        future.set_result(frame["result"])
        finally:
            for future in list(self.pending.values()):
                if not future.done():
                    future.set_exception(
                        APIError("DISPATCH_UNKNOWN", "Lost native DSH connection")
                    )
            self.lost()

    async def exchange(self, method, params):
        self.serial += 1
        seq = self.serial
        f = self.pending[seq] = asyncio.get_running_loop().create_future()
        try:
            self.proc.stdin.write(
                (
                    json.dumps({"id": seq, "method": method, "params": params}) + "\n"
                ).encode()
            )
            await self.proc.stdin.drain()
            return await asyncio.wait_for(f, 30)
        except (asyncio.TimeoutError, ConnectionError, BrokenPipeError) as exc:
            raise APIError("DISPATCH_UNKNOWN", "No native DSH acknowledgement") from exc
        finally:
            self.pending.pop(seq, None)

    async def close(self):
        if self.proc is not None:
            self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), 3)
            except asyncio.TimeoutError:
                self.proc.kill()
                await self.proc.wait()
            await asyncio.gather(self.reader, return_exceptions=True)
            self.lockfile.close()
            self.proc = self.reader = None
