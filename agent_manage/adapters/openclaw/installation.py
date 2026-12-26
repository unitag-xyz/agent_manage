"""OpenClaw's half of a Host-accepted installation: managed hook receipts in the instance state."""

import asyncio
import json
import re
import shlex
from functools import partial

from ...core.errors import APIError
from ...installation_task import read_task
from ...path_io import read_without_links
from ...platform_exchange import PlatformChatGrant
from ..base import InstallationSession

_MOUNT_FAILURES = ("INSTALL_MOUNT_SCOPE_MISMATCH", "INSTALL_MOUNT_OPTIONS_UNKNOWN",
                   "INSTALL_MOUNT_RELEASE_MISMATCH", "INSTALL_MOUNT_CONFIG_MISMATCH",
                   "INSTALL_MOUNT_LISTENER_MISMATCH", "INSTALL_MOUNT_INGRESS_UNAVAILABLE")


def installation_runtime_hint(*, workspace, instance, installation, agent, prefix, repair):
    bound = (f"Bound container workspace (path, not a command): {json.dumps(workspace)}. "
             if workspace else "No workspace path was supplied; confirm the registered Agent workspace before writing. ")
    scope = ["--instance", instance, "--installation", installation, "--agent", agent]
    if prefix:
        scope += ["--prefix", prefix]
    def command(name, *extra):
        return shlex.join(["python3", "-IB", "/opt/unitag-agent-manager/current/scripts/installation_tools.py",
                           name, *scope, *extra])
    inspect = command("inspect", *(["--existing-only"] if repair else []))
    hint = (bound + "Use only the bound workspace as the container user. No sudo, systemctl, Docker socket, "
            "host mounts or global installs.")
    launcher = shlex.join(["python3", "-IB", "/opt/unitag-agent-manager/current/scripts/installation_task.py",
                          "--agent", agent, "--installation", installation, "--attempt", str(max(0, repair)), "--"])
    hint += ("\nLaunch the whole documented final setup command (including post-hook steps) in this workspace:\n" +
             launcher + " COMMAND [ARGS...]\nNo secrets in argv. On running: report installation in progress "
             "and end the turn. Do not poll or claim success. Host waits for completion.")
    if prefix:
        hint += ("\nBefore the hook, capture the scoped route baseline once (reuse it on repair):\n" + inspect +
                 "\nThe host owns the public route. If the package also configures nginx, use its supported "
                 "local-service mode where available: when install.sh supports --local, append --local-service "
                 "to the managed agent-install command only if it preserves the package's access controls. "
                 "Never replace the default route or another site's route. "
                 "Static sites: publish beneath the assigned prefix and verify without --managed-proxy. "
                 "For an HTTP service, skip mount only for mountRecheck.state=confirmed; otherwise bind this "
                 "installation to the actual private listener:\n" + command("mount") +
                 " --port PORT --token-header NAME --token-file FILE\n"
                 "For an app without proxy authentication use --port PORT --no-proxy-token instead. "
                 "FILE is a workspace-relative private token file; never print its value. "
                 "Verify website delivery once (assigned page and its static assets):\n" + command("verify") +
                 " --managed-proxy\nAn old URL returning 200 is not a receipt for this installation.")
    return hint


def _repair_attempt(data):
    number = data.get("setup_attempt")
    signature = data.get("repair_signature")
    if (data.get("setup_status") == "repairable" and type(number) is int and 1 <= number < 2**31
            and isinstance(signature, str) and re.fullmatch(r"[0-9a-f]{64}", signature)):
        return number, signature
    return None


class OpenClawInstallation:
    def __init__(self, job):
        self.job = job

    @staticmethod
    async def bind(pool, target):
        grant = PlatformChatGrant("host-installer", "host-installer", target.instance, target.instance,
                                  target.generation, target.agent_binding, target.native_agent_id,
                                  target.agent_binding, target.actions, 0, instance_chat=True)
        service = await pool.runtime_service()
        workspace = await pool.host.verify_grant(grant)
        agent_id = await pool.host.resolve_grant_agent(service.adapter(target.instance), service.read_workers, grant)
        return InstallationSession(service, agent_id, runtime_hint=partial(installation_runtime_hint, workspace=workspace))

    def _receipt_path(self):
        return (self.job.host.config_path().parent / "agent-manage" / "hooks"
                / (self.job.row["native_agent_id"] + ".json"))

    async def not_started(self):
        row, config, receipt = self.job.row, self.job.host.config_path(), self._receipt_path()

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

        return await asyncio.to_thread(check) and self.job.current()

    async def _hook_receipt(self):
        try:
            data = json.loads(await asyncio.to_thread(read_without_links, self._receipt_path(), 256 * 1024))
        except (ValueError, OSError):
            data = None
        if not self.job.current():
            raise APIError("RUNTIME_MISMATCH", "Installation runtime changed while reading hook outcome")
        return data if isinstance(data, dict) and data.get("installation_id") == self.job.row["installation_id"] else {}

    async def task_record(self):
        row, host = self.job.row, self.job.host
        if not callable(getattr(host, "config_path", None)):
            return None
        try:
            record = await asyncio.to_thread(read_task, host.config_path(), row["native_agent_id"],
                                             row["installation_id"], max(0, row["repair_after"]))
        except (ValueError, OSError):
            record = {"status": "invalid"}
        if not self.job.current():
            raise APIError("RUNTIME_MISMATCH", "Installation binding changed while reading task")
        return record

    async def verify(self):
        job, row = self.job, self.job.row
        path, hooked = row["public_path"], "install.sh" in row["inputs"].split(",")
        task = await self.task_record()
        if not (task or path or hooked):
            return False
        if task and task["status"] == "running":
            await job.wait_for("package", "INSTALL_TASK_TIMEOUT", 3660)
            return True
        if task and task["status"] != "complete":
            if task["status"] == "failed" and hooked:
                repair = _repair_attempt(await self._hook_receipt())
                if repair:
                    await job.schedule_repair(*repair)
                    return True
            code = {"interrupted": "INSTALL_TASK_INTERRUPTED", "invalid": "INSTALL_TASK_INVALID",
                    "failed": "INSTALL_TASK_FAILED"}.get(task["status"], "INSTALL_TASK_INVALID")
            await job.advance("failed", error_code=code)
            return True
        if task and not path and not hooked:
            await job.confirm_execution(True)
            return True
        receipt = {}
        if hooked:
            receipt = await self._hook_receipt()
            state = receipt.get("setup_status")
            if state not in ("complete", "failed", "repairable"):
                # A live managed hook can take 30 min plus start and cleanup.
                await job.wait_for("hook", "INSTALL_RECEIPT_TIMEOUT", 2100 if state == "running" else 120)
                return True
            if state == "repairable":
                attempt = _repair_attempt(receipt)
                if attempt is not None:
                    await job.schedule_repair(*attempt)
                else:
                    await job.wait_for("hook", "INSTALL_RECEIPT_INVALID")
                return True
            if state != "complete" or not path:
                await job.confirm_execution(state == "complete")
                return True
        await self._verify_website(receipt, hooked)
        return True

    async def _verify_website(self, receipt, hooked):
        job, row = self.job, self.job.row
        host = job.host
        source_args = (row["native_agent_id"], row["public_path"], row["installation_id"] if hooked else None)
        source = await asyncio.to_thread(host.installation_site_source, *source_args)
        proof = source
        if source and source.startswith("renewed:"):
            prior = await job.reusable_mount()
            proof = "current-managed-proxy" if prior and source == "renewed:" + prior else None
        if (await job.website_verified(proof)
                and source == await asyncio.to_thread(host.installation_site_source, *source_args)
                and job.current()):
            await job.advance("installed", website_verified=True)
            return
        code = "INSTALL_WEBSITE_UNVERIFIED" if source else "INSTALL_ROUTE_UNVERIFIED"
        if source and not proof:
            code = "INSTALL_MOUNT_SCOPE_MISMATCH"
        if not source and isinstance(receipt.get("mountRecheck"), dict):
            observed = receipt["mountRecheck"].get("code")
            if observed in _MOUNT_FAILURES:
                code = observed
        await job.wait_for("website", code)
