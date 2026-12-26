"""A dedicated native process, independent of individual browser connections."""

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path

from ....core.errors import APIError
from .catalog import discover_labels, discover_policy, shop_gateway

NAMES_TTL, NAMES_RETRY, NAMES_WAIT = 3600, 60, 3
REFRESH_POLL, REFRESH_DRAIN = 2, 5
LOG = logging.getLogger(__name__)


def image_policy(config):
    selected = config.get("model", {}).get("baseUrl")
    if bound := shop_gateway(selected):
        gateway, shop = bound
        return {"catalog":gateway.model_catalog_url(shop), "shop":selected, "default":gateway.base_url,
                "quality":config.get("imageQuality", "low")}
    return None


async def boot_model(config, route):
    model = config["model"]
    if (config.get("installedRoster") is True and route and
            any("contextWindow" not in m for m in [model, *model.get("alternatives", [])])):
        # Older installations persisted IDs but not limits. Do not rewrite the profile
        # or change its model roster; resolve missing metadata once per worker start.
        return await asyncio.to_thread(discover_policy, model, route["catalog"], windows_only=True)
    return model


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
        self.names, self.names_task, self.names_expiry = {}, None, 0
        self.providers = {}
        self.open_gate = asyncio.Event()
        self.open_gate.set()
        self.refresh_lock = asyncio.Lock()
        self.refresh_task = self.policy_stamp = self.rejected_stamp = None
        self.replacing = False

    @property
    def failed(self):
        """The worker exited; it is never restarted implicitly because a run's outcome may be unknown."""
        return (not self.replacing and self.proc is not None
                and self.reader is not None and self.reader.done())

    async def start(self):
        await self.open_gate.wait()
        await self.launch()
        self.watch_model()

    def changed_model(self):
        """Return (stamp, model) when update-model has stored a different list for the same route."""
        if self.config.get("installedRoster") is not True:
            return None
        try:
            info = self.ctx.config_path.lstat()
            stamp = info.st_ino, info.st_mtime_ns
            if stamp == self.policy_stamp:
                return None
            stored = json.loads(self.ctx.config_path.read_text(encoding="utf-8"))
            model, current = stored["model"], self.config["model"]
            if (model != current and stored["key"] == self.config["key"]
                    and all(model[k] == current[k] for k in ("baseUrl", "api"))):
                return stamp, model
        except (OSError, ValueError, KeyError, TypeError):
            return None
        self.policy_stamp = stamp
        return None

    def watch_model(self):
        if self.refresh_task is not None and not self.refresh_task.done():
            return
        # A list this worker already rejected is retried only when update-model asks again.
        if (found := self.changed_model()) and found[0] != self.rejected_stamp:
            self.refresh_task = asyncio.create_task(self.refresh_when_idle())

    async def refresh_when_idle(self):
        while await self.replace_model() == "busy":
            await asyncio.sleep(REFRESH_POLL)

    async def refresh_model(self):
        """Apply a stored model list now, or as soon as the worker is idle."""
        state = await self.replace_model()
        if state == "busy":
            self.rejected_stamp = None
            self.watch_model()
        return state

    async def replace_model(self):
        async with self.refresh_lock:
            found = self.changed_model()
            if found is None:
                return "current"
            stamp, model = found
            previous = self.config["model"]
            try:
                if self.failed:
                    return "exited"
                if self.proc is not None and not await self.idle():
                    return "busy"
                # Hold new requests, let accepted ones finish, then look again.
                self.open_gate.clear()
                deadline = time.monotonic() + REFRESH_DRAIN
                while self.pending or self.start_lock.locked():
                    if time.monotonic() > deadline:
                        return "busy"
                    await asyncio.sleep(0.02)
                if self.proc is not None and not await self.idle():
                    return "busy"
                self.config["model"] = model
                if self.proc is not None:
                    self.replacing = True
                    try:
                        await self.stop()
                    finally:
                        self.replacing = False
                    try:
                        await self.launch(recover=False)
                    except (APIError, OSError):
                        self.reject_model(stamp, previous)
                        await self.launch(recover=False)
                        return "failed"
            except (APIError, OSError):
                if self.config["model"] is not previous:
                    self.reject_model(stamp, previous)
                return "failed"
            finally:
                self.open_gate.set()
            self.policy_stamp, self.rejected_stamp = stamp, None
            self.names_expiry = 0
            self.refresh_names()
            await self.publish_models()
            return "applied"

    async def publish_models(self):
        from ..relay_link import public_model

        await self.event({"event": "models.updated", "model": public_model(self.config["model"], self.providers)})

    def reject_model(self, stamp, previous):
        """Keep serving the previous list. The stored one stays different, so it is never called current."""
        if self.rejected_stamp != stamp:
            LOG.warning("DSH could not load the stored model list; Chat keeps the previous one")
        self.config["model"], self.rejected_stamp = previous, stamp

    async def idle(self):
        return (await self.request("idle", {}))["idle"] is True

    async def launch(self, *, recover=True):
        async with self.start_lock:
            if self.proc is not None:
                if self.failed:
                    raise APIError("NOT_READY", "Restart the failed DSH runtime")
                return
            import fcntl

            root = self.ctx.state_dir
            lock = (root / ".manager.lock").open("a")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # A previous Manager crash may have left an unconsumed private transfer.
                # A planned replacement keeps transfers that are still being received.
                for old in root.glob(".unitag-upload-*") if recover else ():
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
                route = image_policy(self.config)
                await self.request(
                    "boot", {"agents": self.config["agents"], "model": await boot_model(self.config, route),
                             "key": self.config["key"],
                             "installedRoster": self.config.get("installedRoster") is True,
                             "publicBaseUrl": self.config.get("publicBaseUrl"), "imagePolicy":route}
                )
            except BaseException:
                await self.stop()
                raise
            self.refresh_names()

    def refresh_names(self):
        if self.names_task and (not self.names_task.done() or time.monotonic() < self.names_expiry):
            return
        if shop_gateway(self.config["model"].get("baseUrl")):
            self.names_task = asyncio.create_task(self.load_names())

    async def load_names(self):
        found, providers = await asyncio.to_thread(discover_labels, self.config["model"])
        self.names = found or self.names
        # Kept in memory: the worker rejects unknown model fields, also after a rollback.
        if providers and providers != self.providers and self.config.get("installedRoster") is True:
            self.providers = providers
            await self.publish_models()
        self.names_expiry = time.monotonic() + (NAMES_TTL if found else NAMES_RETRY)

    async def model_names(self):
        """Published names are presentation only: never persisted, and stale or absent is fine.

        Providers read from the same catalog are published before this returns."""
        self.refresh_names()
        if self.names_task and not self.names:
            await asyncio.wait({self.names_task}, timeout=NAMES_WAIT)
        return self.names

    async def installed_catalog(self):
        from .roster import installed_agents
        from ..relay_link import public_agents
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
            return public_agents(self.config)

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
            if not self.replacing:
                self.lost()

    async def exchange(self, method, params):
        await self.open_gate.wait()
        return await self.request(method, params)

    async def request(self, method, params):
        if self.proc is None:
            raise APIError("NOT_READY", "The DSH runtime is not running")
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
        if self.refresh_task:
            self.refresh_task.cancel()
            await asyncio.gather(self.refresh_task, return_exceptions=True)
            self.refresh_task = None
        await self.stop()

    async def stop(self):
        if self.names_task:
            self.names_task.cancel()
            await asyncio.gather(self.names_task, return_exceptions=True)
            self.names_task = None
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
