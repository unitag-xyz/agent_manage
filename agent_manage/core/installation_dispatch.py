"""Dispatch a single installation through the existing Chat operation ledger.

The Host caller must hold a current runtime reference and supply a restricted
server lease for the bound Agent. Browser sessions do not own this work.
"""

import asyncio

from .agent_installations import installation_request_ids
from .errors import APIError


_INSTRUCTIONS = {
    ("install.md",): "Follow install.md in this Agent workspace and complete the installation.",
    ("install.sh",): "Execute install.sh in this Agent workspace and verify its installation result.",
    ("install.md", "install.sh"): "Follow install.md in this Agent workspace to execute install.sh and verify the installation.",
}


class InstallationDispatcher:
    def __init__(self, installations, chat_service, lease, runtime_id, agent_id, agent_binding, native_agent_id=None):
        self.installations = installations
        self.chat = chat_service
        self.lease = lease
        self.runtime_id = runtime_id
        self.agent_id = agent_id
        self.agent_binding = agent_binding
        self.native_agent_id = native_agent_id
        self._writes = set()

    async def _call(self, method, **params):
        response = await self.chat.dispatch(self.lease, {
            "requestId": "installation",
            "method": method,
            "params": {"runtimeId": self.runtime_id, **params},
        })
        if not response["ok"]:
            error = response["error"]
            raise APIError(error["code"], error["message"], retryable=bool(error.get("retryable")))
        return response["result"]

    async def _write(self, method, **params):
        before = set(getattr(self.chat, "tasks", ()))
        result = await self._call(method, **params)
        self._writes.update(set(getattr(self.chat, "tasks", ())) - before)
        return result

    async def settle_submission(self):
        if self._writes:
            await asyncio.gather(*(asyncio.shield(task) for task in self._writes))

    async def _lookup(self, method, request_key, **scope):
        result = await self._call("operations.lookup", operationMethod=method,
                                  clientRequestId=request_key, **scope)
        items = result["items"]
        if len(items) > 1:
            raise APIError("DISPATCH_UNKNOWN", "Installation operation is ambiguous")
        return items[0] if items else None

    async def tick(self, instance, installation, inputs, *, website_nonce=None, repair_receipt=None):
        """One short scheduling step. Never waits for model output."""
        message = _INSTRUCTIONS.get(tuple(inputs))
        if message is None:
            raise ValueError("An installation must have recognized template inputs")
        if instance != self.runtime_id or list(self.lease.context["agentIds"]) != [self.agent_id]:
            raise APIError("FORBIDDEN", "Installation dispatch requires the target Agent scope")
        row = self.installations.get(instance, installation)
        if row is None:
            raise APIError("NOT_FOUND", "Installation not found")
        if row["agent_binding"] != self.agent_binding:
            raise APIError("FORBIDDEN", "Installation belongs to another Agent binding")
        if "install.sh" in inputs:
            message += (f" Use python3 /opt/unitag-agent-manager/current/scripts/agentctl.py agent-install "
                        f"--if-needed --installation-id {installation} --agent {self.native_agent_id or self.agent_binding} "
                        "to execute the script through the lifecycle hook. "
                        "If a hook exits with an error, inspect its redacted stderr, install.md if present, and the "
                        "actual workspace and service state. Explain the diagnosis and repair in this thread. "
                        "Fix the cause within the target workspace; preserve existing data, routes and completed steps. "
                        "Only once it is safe to repeat the failed hook (make partial steps idempotent if needed), "
                        "run the same command with --resume-after N, using resume_after from its latest error. "
                        "This retries only the failed hook. Do not invoke bash directly, force, invent a new ID, "
                        "or blindly repeat unchanged work. If the cause cannot be safely fixed, report the specific "
                        "blocker here and use --blocked-after N instead. Never treat an unknown outcome as a failed attempt.")
        if website_nonce:
            path = row["public_path"]
            message += (f" Publish the delivered site at {path}. Configure the site's base URL and Nginx "
                        f"so its page, assets, and API work under {path}. Preserve the root route and other "
                        "sites; report a conflict instead of overwriting them. Validate the Nginx configuration "
                        "before reloading and verify the mounted site. Once the site is ready, publish "
                        f"{path}installation-{website_nonce}.txt with exactly two ASCII lines: "
                        f"first {website_nonce}, second the lowercase SHA-256 of the public page "
                        "body at that path. Do not include secrets in the output.")
        phase = row["phase"]
        def advance(next_phase, **kwargs):
            return self.installations.advance(instance, installation, phase, next_phase,
                                              expected_repair=row["repair_after"], **kwargs)

        thread_request, run_request = installation_request_ids(instance, installation)
        if row["repair_after"]:
            run_request += f'-repair-{row["repair_after"]}'
        if phase == "repairPending":
            thread = await self._call("threads.get", threadId=row["thread_id"])
            if "currentSegmentId" not in thread:
                raise APIError("NOT_READY", "Installation thread has no verified segment", retryable=True)
            if advance("dispatching"):
                await self._write("runs.create", threadId=row["thread_id"],
                                  message=(f"Continue the existing installation, not a new install. "
                                           f"The last failed hook attempt was {row['repair_after']}. " + message),
                                  expectedCurrentSegmentId=thread["currentSegmentId"], clientRequestId=run_request)
            return self.installations.get(instance, installation)
        if phase == "waitingForRuntime":
            operation = await self._lookup("threads.create", thread_request)
            if operation is None:
                operation = await self._write("threads.create", agentId=self.agent_id,
                                             title="Installation", clientRequestId=thread_request)
            status, result = operation["status"], operation.get("result") or {}
            if result.get("threadId") and status in ("completed", "unknown"):
                if result.get("agentId") != self.agent_id:
                    raise APIError("FORBIDDEN", "Installation thread belongs to another Agent")
                thread = await self._call("threads.get", threadId=result["threadId"])
                if "currentSegmentId" not in thread:
                    raise APIError("NOT_READY", "Installation thread has no verified segment", retryable=True)
                segment_id = thread["currentSegmentId"]
                if advance("dispatching", thread_id=result["threadId"]):
                    await self._write("runs.create", threadId=result["threadId"], message=message,
                                     expectedCurrentSegmentId=segment_id, clientRequestId=run_request)
            elif status in ("failed", "unknown"):
                advance("failed", error_code="INSTALL_THREAD_UNAVAILABLE")
        elif phase in ("dispatching", "needsReconciliation"):
            operation = await self._lookup("runs.create", run_request, threadId=row["thread_id"])
            if operation is None:
                # The process may have died before or after submitting. Do not issue another run here.
                if phase == "dispatching":
                    advance("needsReconciliation", error_code="INSTALL_DISPATCH_UNCONFIRMED")
            else:
                status, result = operation["status"], operation.get("result") or {}
                if status == "completed" and result.get("runId") and result.get("threadId") == row["thread_id"]:
                    advance("running", run_id=result["runId"])
                elif status == "unknown":
                    recovered = await self._call("runs.lookup", threadId=row["thread_id"],
                                                 clientRequestId=run_request)
                    runs = [item for item in recovered["items"] if item.get("threadId") == row["thread_id"]
                            and item.get("operationId") == operation["operationId"]
                            and item.get("runId") and item.get("observation") == "known"
                            and item.get("status") not in (None, "accepted", "unknown")]
                    if len(runs) == 1:
                        advance("running", run_id=runs[0]["runId"])
                    elif phase == "dispatching":
                        advance("needsReconciliation", error_code="INSTALL_DISPATCH_UNCONFIRMED")
                elif status == "failed":
                    advance("failed", error_code="INSTALL_DISPATCH_FAILED")
        elif phase == "running" or (phase == "verifying" and tuple(inputs) == ("install.md",) and not row["public_path"]):
            result = await self._call("runs.get", runId=row["run_id"])
            if result.get("runId") != row["run_id"] or result.get("threadId") != row["thread_id"]:
                raise APIError("RUNTIME_MISMATCH", "Installation run identity does not match")
            if result.get("observation") == "known":
                if result.get("status") == "completed":
                    docs_only = tuple(inputs) == ("install.md",) and not row["public_path"]
                    advance("installed" if docs_only else "verifying")
                elif result.get("status") in ("failed", "cancelled", "timed_out"):
                    attempt = (await repair_receipt() if result["status"] == "failed" and "install.sh" in inputs
                               and repair_receipt is not None else None)
                    if attempt is not None:
                        self.installations.schedule_repair(instance, installation, row["thread_id"], row["run_id"],
                                                           *attempt, expected=phase)
                    else:
                        advance("failed", error_code="INSTALL_RUN_TIMED_OUT" if result["status"] == "timed_out" else "INSTALL_RUN_FAILED")
        return self.installations.get(instance, installation)
