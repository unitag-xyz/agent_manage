"""Bounded per-Host scheduler for durable installation dispatch."""

import asyncio
import logging

from .adapters.registry import host_installation
from .core.errors import APIError
from .host_installation_session import host_installation_session
from .installation_website import HostWebsiteProbe, verify_installation_website, website_baseline


LOG = logging.getLogger(__name__)


class InstallationJob:
    """One scheduled row. Engines report native evidence; only this class records its outcome."""

    def __init__(self, store, pools, probe, row):
        self.store, self.pools, self.probe, self.row = store, pools, probe, row
        self.key = row["instance_id"], row["installation_id"]

    @property
    def pool(self):
        """Select again on every use, so a replaced container is never read through an old binding."""
        return self.pools.select(self.row["instance_id"], self.row["generation"])

    @property
    def host(self):
        return self.pool.host

    def current(self):
        return self.pools.admits(self.row["instance_id"], self.row["generation"])

    async def advance(self, phase, **outcome):
        await asyncio.to_thread(self.store.advance, *self.key, "verifying", phase,
                                expected_repair=self.row["repair_after"], **outcome)

    async def schedule_repair(self, attempt, signature):
        await asyncio.to_thread(self.store.schedule_repair, *self.key, self.row["thread_id"], self.row["run_id"],
                                attempt, signature)

    async def wait_for(self, gate, code, seconds=120):
        if self.current():
            await asyncio.to_thread(self.store.await_verification, self.row, gate, code, seconds)

    async def confirm_execution(self, succeeded):
        await asyncio.to_thread(self.store.confirm_execution, *self.key, generation=self.row["generation"],
                                binding=self.row["agent_binding"], thread=self.row["thread_id"],
                                run=self.row["run_id"], succeeded=succeeded)

    async def reusable_mount(self):
        return await asyncio.to_thread(self.store.reusable_mount_from, *self.key)

    async def website_verified(self, proof):
        return await verify_installation_website(self.probe, self.row["instance_id"], self.row["public_path"],
                                                 proof, self.row["baseline_sha256"])


async def run_installation_batch(store, pools, probe):
    rows = await asyncio.to_thread(store.dispatchable, 4)

    async def tick(row):
        instance, installation = row["instance_id"], row["installation_id"]
        try:
            async with asyncio.timeout(20):
                job = InstallationJob(store, pools, probe, row)
                if not job.current():
                    if pools.replaced(instance, row["generation"]):
                        await asyncio.to_thread(store.fail_replaced, instance, installation)
                    return
                native = host_installation(job.pool.engine)(job)
                if row["phase"] == "verifying" and await native.verify():
                    return
                path = row["public_path"]
                if path and row["phase"] == "waitingForRuntime" and row["baseline_sha256"] is None:
                    baseline = await website_baseline(probe, instance, path)
                    if baseline is None:
                        return
                    await asyncio.to_thread(store.record_website_baseline, instance, installation, baseline)
                async with host_installation_session(
                    pools, store, instance=instance, generation=row["generation"],
                    native_agent_id=row["native_agent_id"], agent_binding=row["agent_binding"],
                    installation=installation,
                ) as dispatcher:
                    state = await dispatcher.tick(instance, installation, row["inputs"].split(","),
                                                  hook_not_started=native.not_started,
                                                  task_record=native.task_record)
                    # Keep the internal lease alive until any Manager write it just accepted has settled.
                    if state["phase"] in ("waitingForRuntime", "dispatching"):
                        await dispatcher.settle_submission()
        except (APIError, TimeoutError, OSError) as error:
            LOG.debug("Installation tick postponed: %s", getattr(error, "code", type(error).__name__))
        finally:
            await asyncio.to_thread(store.defer_dispatch, instance, installation, row["updated_at_utc"])

    await asyncio.gather(*(tick(row) for row in rows))


async def run_host_installations(store, pools):
    probe = HostWebsiteProbe()
    while True:
        try:
            await run_installation_batch(store(), pools, probe)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOG.warning("Installation scheduler iteration failed: %s", type(error).__name__)
        await asyncio.sleep(2)
