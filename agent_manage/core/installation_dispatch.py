"""Dispatch a single installation through the existing Chat operation ledger.

The Host caller must hold a current runtime reference and supply a restricted
server lease for the bound Agent. Browser sessions do not own this work.
"""

import asyncio

from .agent_installations import INSTALL_INPUTS, PRE_HOOK_CONTINUATION, installation_request_ids
from .errors import APIError
from .installation_prompt import installation_prompt


class InstallationDispatcher:
    def __init__(self, installations, chat_service, lease, runtime_id, agent_id, agent_binding, native_agent_id=None,
                 *, runtime_hint=None, requires_receipt=False, hook_hint=None):
        self.installations = installations
        self.chat = chat_service
        self.lease = lease
        self.runtime_id = runtime_id
        self.agent_id = agent_id
        self.agent_binding = agent_binding
        self.native_agent_id = native_agent_id
        self.runtime_hint = runtime_hint
        self.hook_hint = hook_hint
        # Every package, even a document-only one, ends with evidence checked by the Host.
        self.requires_receipt = requires_receipt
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

    async def tick(self, instance, installation, inputs, *, hook_not_started=None, task_record=None):
        """One short scheduling step. Never waits for model output."""
        if tuple(inputs) not in INSTALL_INPUTS:
            raise ValueError("An installation must have recognized template inputs")
        if instance != self.runtime_id or list(self.lease.context["agentIds"]) != [self.agent_id]:
            raise APIError("FORBIDDEN", "Installation dispatch requires the target Agent scope")
        row = self.installations.get(instance, installation)
        if row is None:
            raise APIError("NOT_FOUND", "Installation not found")
        if row["agent_binding"] != self.agent_binding:
            raise APIError("FORBIDDEN", "Installation belongs to another Agent binding")
        phase = row["phase"]
        def instructions():
            return installation_prompt(instance, installation, self.native_agent_id or self.agent_binding, inputs,
                                       repair_after=row["repair_after"], public_path=row["public_path"],
                                       runtime_hint=self.runtime_hint, hook_hint=self.hook_hint)

        def advance(next_phase, **kwargs):
            return self.installations.advance(instance, installation, phase, next_phase,
                                              expected_repair=row["repair_after"], **kwargs)

        thread_request, run_request = installation_request_ids(instance, installation)
        if row["repair_after"] == PRE_HOOK_CONTINUATION:
            run_request += "-continue-before-hook"
        elif row["repair_after"]:
            run_request += f'-repair-{row["repair_after"]}'
        if phase == "repairPending":
            thread = await self._call("threads.get", threadId=row["thread_id"])
            if "currentSegmentId" not in thread:
                raise APIError("NOT_READY", "Installation thread has no verified segment", retryable=True)
            message = instructions()
            if advance("dispatching"):
                await self._write("runs.create", threadId=row["thread_id"], message=message,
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
                message = instructions()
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
                    if (phase == "running" and ("install.sh" in inputs or self.requires_receipt) and row["repair_after"] <= 0
                            and hook_not_started and await hook_not_started()):
                        if row["repair_after"] == PRE_HOOK_CONTINUATION:
                            advance("failed", error_code="INSTALL_HOOK_NOT_STARTED")
                        else:
                            self.installations.continue_before_hook(instance, installation, row["thread_id"], row["run_id"])
                    else:
                        supervised = docs_only and task_record and await task_record()
                        advance("installed" if docs_only and not supervised and not self.requires_receipt else "verifying")
                elif result.get("status") in ("failed", "cancelled", "timed_out") and (
                        result["status"] == "failed" and "install.sh" in inputs or task_record and await task_record()):
                    # A Gateway error reply is not the outcome of the managed install/start hook.
                    advance("verifying")
                elif result.get("status") in ("failed", "cancelled", "timed_out"):
                    advance("failed", error_code="INSTALL_RUN_TIMED_OUT" if result["status"] == "timed_out" else "INSTALL_RUN_FAILED")
        return self.installations.get(instance, installation)
