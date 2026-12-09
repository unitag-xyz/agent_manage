"""Bounded per-Host scheduler for durable installation dispatch."""

import asyncio
import hashlib
import logging
import json
import re

from .core.errors import APIError
from .host_installation_session import host_installation_session
from .installation_website import HostWebsiteProbe, verify_installation_website, website_baseline
from .path_io import read_without_links
from .installation_task import read_task


LOG = logging.getLogger(__name__)


async def _hook_not_started(pools, row):
    instance, generation = row["instance_id"], row["generation"]
    config = pools.select(instance, generation).host.config_path()
    receipt = config.parent / "agent-manage" / "hooks" / (row["native_agent_id"] + ".json")

    def check():
        try:
            read_without_links(config, 4 << 20)
            if read_task(config, row["native_agent_id"], row["installation_id"], max(0, row["repair_after"])):
                return False
            for path in (receipt, receipt.with_suffix(".lock")):
                try:
                    read_without_links(path, 0)
                except FileNotFoundError:
                    continue
                return False
        except (OSError, ValueError):
            return False
        return True

    return await asyncio.to_thread(check) and pools.admits(instance, generation)


async def _hook_receipt(pools, row):
    instance, generation = row["instance_id"], row["generation"]
    host = pools.select(instance, generation).host
    receipt = host.config_path().parent / "agent-manage" / "hooks" / (row["native_agent_id"] + ".json")
    try:
        data = json.loads(await asyncio.to_thread(read_without_links, receipt, 256 * 1024))
    except (ValueError, OSError):
        data = None
    if not pools.admits(instance, generation):
        raise APIError("RUNTIME_MISMATCH", "Installation runtime changed while reading hook outcome")
    return data if isinstance(data, dict) and data.get("installation_id") == row["installation_id"] else {}


def _repair_attempt(data):
    number = data.get("setup_attempt")
    signature = data.get("repair_signature")
    if (data.get("setup_status") == "repairable" and type(number) is int and 1 <= number < 2**31
            and isinstance(signature, str) and re.fullmatch(r"[0-9a-f]{64}", signature)):
        return number, signature
    return None


async def run_installation_batch(store, pools, probe):
    rows = await asyncio.to_thread(store.dispatchable, 4)

    async def tick(row):
        instance, installation = row["instance_id"], row["installation_id"]
        try:
            async with asyncio.timeout(20):
                path, baseline = row["public_path"], row["baseline_sha256"]
                inputs = row["inputs"].split(",")
                if not pools.admits(instance, row["generation"]):
                    return
                pool = pools.select(instance, row["generation"])
                dsh = getattr(pool, "engine", None) == "dsh"
                if dsh and row["phase"] == "verifying":
                    from .adapters.dsh.setup_job import job_key, status
                    key = job_key(instance, row["generation"], installation, row["native_agent_id"], row["package_sha256"])
                    try:
                        receipt = await status(key)
                    except (OSError, ValueError, TimeoutError):
                        receipt = {}
                    if not isinstance(receipt, dict):
                        receipt = {}
                    state = receipt.get("status")
                    site_digest = receipt.get("siteDigest")
                    verified = (not path or state == "complete" and receipt.get("sitePrefix") == path and
                                isinstance(site_digest, str) and re.fullmatch(r"[0-9a-f]{64}", site_digest)
                                and await verify_installation_website(probe, instance, path, site_digest, baseline))
                    if not pools.admits(instance, row["generation"]):
                        return
                    if state == "complete" and verified:
                        await asyncio.to_thread(store.advance, instance, installation, "verifying", "installed",
                                                website_verified=bool(path), expected_repair=row["repair_after"])
                    elif state == "repairable" and type(receipt.get("attempt")) is int and receipt["attempt"] > 0:
                        fingerprint = json.dumps([receipt.get("exitCode"), receipt.get("diagnostic")], sort_keys=True)
                        await asyncio.to_thread(store.schedule_repair, instance, installation, row["thread_id"],
                                                row["run_id"], receipt["attempt"], hashlib.sha256(fingerprint.encode()).hexdigest())
                    elif state == "failed":
                        await asyncio.to_thread(store.advance, instance, installation, "verifying", "failed",
                                                error_code="INSTALL_TASK_FAILED", expected_repair=row["repair_after"])
                    else:
                        code = ("INSTALL_HOOK_NOT_STARTED" if state == "ready" else "INSTALL_WEBSITE_UNVERIFIED"
                                if state == "complete" and path else "INSTALL_RECEIPT_TIMEOUT")
                        await asyncio.to_thread(store.await_verification, row, "package", code,
                                                2100 if state == "running" else 120)
                    return
                async def task_record():
                    host = pools.select(instance, row["generation"]).host
                    if not callable(getattr(host, "config_path", None)):
                        return None
                    try:
                        record = await asyncio.to_thread(read_task, host.config_path(), row["native_agent_id"],
                                                         installation, max(0, row["repair_after"]))
                    except (ValueError, OSError):
                        record = {"status": "invalid"}
                    if not pools.admits(instance, row["generation"]):
                        raise APIError("RUNTIME_MISMATCH", "Installation binding changed while reading task")
                    return record
                task = await task_record() if row["phase"] == "verifying" else None
                if row["phase"] == "verifying" and (task or path or "install.sh" in inputs):
                    async def wait_for(gate, code, seconds=120):
                        if pools.admits(instance, row["generation"]):
                            await asyncio.to_thread(store.await_verification, row, gate, code, seconds)
                    if task and task["status"] == "running":
                        await wait_for("package", "INSTALL_TASK_TIMEOUT", 3660)
                        return
                    if task and task["status"] != "complete":
                        if task["status"] == "failed" and "install.sh" in inputs:
                            repair = _repair_attempt(await _hook_receipt(pools, row))
                            if repair:
                                await asyncio.to_thread(store.schedule_repair, instance, installation,
                                                        row["thread_id"], row["run_id"], *repair)
                                return
                        code = {"interrupted": "INSTALL_TASK_INTERRUPTED", "invalid": "INSTALL_TASK_INVALID",
                                "failed": "INSTALL_TASK_FAILED"}.get(task["status"], "INSTALL_TASK_INVALID")
                        await asyncio.to_thread(store.advance, instance, installation, "verifying", "failed",
                                                error_code=code, expected_repair=row["repair_after"])
                        return
                    if task and not path and "install.sh" not in inputs:
                        await asyncio.to_thread(store.confirm_execution, instance, installation, generation=row["generation"],
                                                binding=row["agent_binding"], thread=row["thread_id"], run=row["run_id"],
                                                succeeded=True)
                        return
                    if "install.sh" in inputs:
                        data = await _hook_receipt(pools, row)
                        if data.get("setup_status") not in ("complete", "failed", "repairable"):
                            # A live managed hook can take 30 min plus start and cleanup.
                            await wait_for("hook", "INSTALL_RECEIPT_TIMEOUT", 2100 if data.get("setup_status") == "running" else 120)
                            return
                        if data["setup_status"] == "repairable":
                            attempt = _repair_attempt(data)
                            if attempt is not None:
                                await asyncio.to_thread(store.schedule_repair, instance, installation,
                                                        row["thread_id"], row["run_id"], *attempt)
                            else:
                                await wait_for("hook", "INSTALL_RECEIPT_INVALID")
                            return
                        succeeded = data["setup_status"] == "complete"
                        if not succeeded or not path:
                            await asyncio.to_thread(store.confirm_execution, instance, installation, generation=row["generation"],
                                                    binding=row["agent_binding"], thread=row["thread_id"], run=row["run_id"],
                                                    succeeded=succeeded)
                            return
                    host = pools.select(instance, row["generation"]).host
                    source_args = (row["native_agent_id"], path, installation if "install.sh" in inputs else None)
                    source = await asyncio.to_thread(host.installation_site_source, *source_args)
                    proof = source
                    if source and source.startswith("renewed:"):
                        prior = await asyncio.to_thread(store.reusable_mount_from, instance, installation)
                        proof = "current-managed-proxy" if prior and source == "renewed:" + prior else None
                    if (await verify_installation_website(probe, instance, path, proof, baseline)
                            and source == await asyncio.to_thread(host.installation_site_source, *source_args)
                            and pools.admits(instance, row["generation"])):
                        await asyncio.to_thread(store.advance, instance, installation, "verifying",
                                                "installed", website_verified=True, expected_repair=row["repair_after"])
                    else:
                        code = "INSTALL_WEBSITE_UNVERIFIED" if source else "INSTALL_ROUTE_UNVERIFIED"
                        if source and not proof:
                            code = "INSTALL_MOUNT_SCOPE_MISMATCH"
                        if not source and "install.sh" in inputs and isinstance(data.get("mountRecheck"), dict):
                            observed = data["mountRecheck"].get("code")
                            if observed in ("INSTALL_MOUNT_SCOPE_MISMATCH", "INSTALL_MOUNT_OPTIONS_UNKNOWN",
                                            "INSTALL_MOUNT_RELEASE_MISMATCH", "INSTALL_MOUNT_CONFIG_MISMATCH",
                                            "INSTALL_MOUNT_LISTENER_MISMATCH", "INSTALL_MOUNT_INGRESS_UNAVAILABLE"):
                                code = observed
                        await wait_for("website", code)
                    return
                if path and row["phase"] == "waitingForRuntime" and baseline is None:
                    baseline = await website_baseline(probe, instance, path)
                    if baseline is None:
                        return
                    await asyncio.to_thread(store.record_website_baseline, instance, installation, baseline)
                async def not_started():
                    if not dsh:
                        return await _hook_not_started(pools, row)
                    from .adapters.dsh.setup_job import job_key, status
                    key = job_key(instance, row["generation"], installation, row["native_agent_id"], row["package_sha256"])
                    try:
                        receipt = await status(key)
                    except (ValueError, OSError, TimeoutError):
                        return False
                    return (isinstance(receipt, dict) and receipt.get("status") == "ready"
                            and pools.admits(instance, row["generation"]))
                async with host_installation_session(
                    pools, store, instance=instance, generation=row["generation"],
                    native_agent_id=row["native_agent_id"], agent_binding=row["agent_binding"],
                    installation=installation,
                ) as dispatcher:
                    state = await dispatcher.tick(instance, installation, inputs,
                                                  hook_not_started=not_started,
                                                  task_record=None if dsh else task_record)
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
