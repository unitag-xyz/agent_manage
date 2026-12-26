"""DSH's half of a Host-accepted installation: a bound setup job with its own receipt."""

import hashlib
import json
import re

from ...core.errors import APIError
from ..base import InstallationSession
from . import setup_job


class DshInstallation:
    # The bound setup job, not a separately launched task, is the only execution evidence.
    task_record = None

    def __init__(self, job):
        self.job = job

    @staticmethod
    async def bind(pool, target):
        if target.dispatch is None:
            raise APIError("UNSUPPORTED", "DSH installation requires its recorded Host dispatch")
        await pool.host.verify_setup_target(target.dispatch, target.native_agent_id, target.agent_binding)
        service = await pool.runtime_service()
        return InstallationSession(
            service=service,
            agent_id=service.adapter(target.instance).store.object_id("agent", target.instance, target.native_agent_id),
            hook_hint=setup_job.installation_tools, requires_receipt=True,
            run_context=setup_job.job_key(target.instance, target.generation, target.installation,
                                          target.native_agent_id, target.dispatch["package_sha256"]))

    async def _receipt(self):
        try:
            receipt = await setup_job.status(self.job.pool, self.job.row)
        except (APIError, OSError, ValueError, TimeoutError):
            receipt = None
        return receipt if isinstance(receipt, dict) else {}

    async def not_started(self):
        return (await self._receipt()).get("status") == "ready" and self.job.current()

    async def verify(self):
        job, path = self.job, self.job.row["public_path"]
        receipt = await self._receipt()
        state = receipt.get("status")
        digest = receipt.get("siteDigest")
        verified = (not path or state == "complete" and receipt.get("sitePrefix") == path
                    and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
                    and await job.website_verified(digest))
        if not job.current():
            return True
        if state == "complete" and verified:
            await job.advance("installed", website_verified=bool(path))
        elif state == "repairable" and type(receipt.get("attempt")) is int and receipt["attempt"] > 0:
            fingerprint = json.dumps([receipt.get("exitCode"), receipt.get("diagnostic")], sort_keys=True)
            await job.schedule_repair(receipt["attempt"], hashlib.sha256(fingerprint.encode()).hexdigest())
        elif state == "failed":
            await job.advance("failed", error_code="INSTALL_TASK_FAILED")
        else:
            code = ("INSTALL_HOOK_NOT_STARTED" if state == "ready" else "INSTALL_WEBSITE_UNVERIFIED"
                    if state == "complete" and path else "INSTALL_RECEIPT_TIMEOUT")
            await job.wait_for("package", code, 2100 if state == "running" else 120)
        return True
