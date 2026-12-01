from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agent_manage.core.agent_installations import InstallationStore
from agent_manage.core.errors import APIError
from agent_manage.core.installation_dispatch import InstallationDispatcher
from agent_manage.core.instance_profiles import InstanceProfileStore
from agent_manage.core.service import Service
from agent_manage.host_installation_session import host_installation_session


class ChatLedger:
    def __init__(self, lose_run_reply=False):
        self.operations = {}
        self.run_submissions = 0
        self.lose_run_reply = lose_run_reply
        self.recovered_runs = []

    async def dispatch(self, lease, request):
        method = request["method"]
        params = request["params"]
        if method == "operations.lookup":
            key = (params["operationMethod"], params["clientRequestId"])
            result = {"items": [self.operations[key]] if key in self.operations else []}
        elif method == "threads.create":
            result = {"status": "completed", "result": {"threadId": "thread-1", "agentId": params["agentId"]}}
            self.operations[method, params["clientRequestId"]] = result
        elif method == "threads.get":
            result = {"currentSegmentId": None}
        elif method == "runs.lookup":
            result = {"items": self.recovered_runs}
        elif method == "runs.create":
            assert params["threadId"] == "thread-1"
            assert params["expectedCurrentSegmentId"] is None
            assert "install.md" in params["message"] and "install.sh" in params["message"]
            self.run_submissions += 1
            result = {"status": "completed", "result": {"threadId": "thread-1", "runId": "run-1"}}
            self.operations[method, params["clientRequestId"]] = result
            if self.lose_run_reply:
                raise ConnectionError("reply lost after acceptance")
        else:
            raise AssertionError(method)
        return {"ok": True, "result": result}


class NativeFixture:
    def __init__(self):
        self.native_submissions = 0

    def resolve_scope(self, method, params):
        return "agent-1"

    async def invoke(self, method, params):
        if method == "threads.create":
            return {"threadId": "thread-1", "agentId": "agent-1"}
        if method == "threads.get":
            return {"currentSegmentId": None}
        if method == "runs.create":
            self.native_submissions += 1
            return {"runId": "run-1", "threadId": params["threadId"]}
        if method == "runs.get":
            return {"runId": "run-1", "threadId": "thread-1", "status": "completed", "observation": "known"}
        raise AssertionError(method)

    async def close(self):
        pass


class InstallationDispatcherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = InstallationStore(InstanceProfileStore(self.root))
        self.store.accept("alpha", "setup-1", "binding-1", "a" * 64, "/ball-game")
        self.lease = SimpleNamespace(context={"agentIds": ["agent-1"]})
        self.inputs = ("install.md", "install.sh")

    def dispatcher(self, chat):
        return InstallationDispatcher(self.store, chat, self.lease, "alpha", "agent-1", "binding-1")

    async def test_post_turn_repair_survives_restart_without_a_second_thread_or_duplicate_run(self):
        from contextlib import asynccontextmanager
        import json
        from agent_manage.host_installation_worker import run_installation_batch
        generation = "e" * 64
        self.store.accept("alpha", "repair", "fixer", "c" * 64, dispatch=(generation, "main", self.inputs))
        for old, new, ids in (("waitingForRuntime", "dispatching", {"thread_id": "thread-1"}),
                              ("dispatching", "running", {"run_id": "original"}), ("running", "verifying", {})):
            self.store.advance("alpha", "repair", old, new, **ids)
        hook = self.root / "agent-manage/hooks/main.json"
        hook.parent.mkdir(parents=True)
        hook.write_text(json.dumps(dict(installation_id="repair", setup_status="repairable", setup_attempt=1,
                                       repair_signature="f" * 64)))
        pools = Mock()
        pools.admits.return_value = True
        pools.select.return_value.host.config_path.return_value = self.root / "openclaw.json"
        chat = ChatLedger(lose_run_reply=True)
        @asynccontextmanager
        async def session(*args, **kwargs):
            yield InstallationDispatcher(self.store, chat, self.lease, "alpha", "agent-1", "fixer", "main")
        with patch("agent_manage.host_installation_worker.host_installation_session", session):
            for _ in range(6):
                await run_installation_batch(self.store, pools, None)
                self.store = InstallationStore(InstanceProfileStore(self.root))
                if self.store.get("alpha", "repair")["phase"] == "running":
                    break
            row = self.store.get("alpha", "repair")
            self.assertEqual((row["phase"], row["thread_id"], row["run_id"]), ("running", "thread-1", "run-1"))
            self.assertEqual(chat.run_submissions, 1)
            self.assertFalse(any(method == "threads.create" for method, _ in chat.operations))
            self.store.advance("alpha", "repair", "running", "verifying")
            await run_installation_batch(self.store, pools, None)
            self.assertEqual(self.store.get("alpha", "repair")["error_code"], "INSTALL_REPAIR_NO_PROGRESS")

    async def test_docs_only_requires_known_completed_matching_run(self):
        self.store.accept("alpha", "docs", "docs-binding", "c" * 64)
        self.store.advance("alpha", "docs", "waitingForRuntime", "dispatching", thread_id="thread-1")
        self.store.advance("alpha", "docs", "dispatching", "running", run_id="run-1")
        dispatcher = InstallationDispatcher(self.store, None, self.lease, "alpha", "agent-1", "docs-binding")
        result = {"status": "completed", "observation": "known", "threadId": "thread-1", "runId": "run-1"}
        for delta, expected in (({"threadId": "other"}, None), ({"runId": "other"}, None),
                                ({"observation": "unknown"}, "running"), ({}, "installed")):
            with patch.object(dispatcher, "_call", AsyncMock(return_value={**result, **delta})):
                if expected is None:
                    with self.assertRaises(APIError):
                        await dispatcher.tick("alpha", "docs", ["install.md"])
                else:
                    row = await dispatcher.tick("alpha", "docs", ["install.md"])
                    self.assertEqual(row["phase"], expected)
        self.assertEqual(self.store.websites("alpha"), [])

    async def test_cancel_unknown_and_failed_runs_require_different_recovery_decisions(self):
        for status, observation, expect in (("cancelled", "known", "failed"), ("timed_out", "known", "failed"),
                                          ("failed", "unknown", "running"),
                                          ("failed", "known", "repairPending")):
            store = InstallationStore(InstanceProfileStore(self.root / (status + observation)))
            store.accept("alpha", "setup", "binding-1", "c" * 64, dispatch=("a" * 64, "main", self.inputs))
            store.advance("alpha", "setup", "waitingForRuntime", "dispatching", thread_id="thread")
            store.advance("alpha", "setup", "dispatching", "running", run_id="first")
            dispatcher = InstallationDispatcher(store, None, self.lease, "alpha", "agent-1", "binding-1")
            repair = AsyncMock(return_value=(1, "f" * 64))
            with patch.object(dispatcher, "_call", AsyncMock(return_value={
                "status": status, "observation": observation, "threadId": "thread", "runId": "first"})):
                row = await dispatcher.tick("alpha", "setup", self.inputs, repair_receipt=repair)
            self.assertEqual(row["phase"], expect)
            self.assertEqual(repair.await_count, int(expect == "repairPending"))
            if expect == "repairPending":
                store.advance("alpha", "setup", "repairPending", "dispatching")
                store.advance("alpha", "setup", "dispatching", "running", run_id="second")
                self.assertFalse(store.advance("alpha", "setup", "running", "failed", expected_repair=0))

    async def test_scheduler_reaches_installed_after_repair_with_real_shell_and_chat_ledger(self):
        import json
        from agent_manage.adapters.openclaw.agent_hooks import HookError, run_hook
        from agent_manage.host_installation_worker import run_installation_batch
        config = self.root / "config/openclaw.json"
        config.parent.mkdir()
        config.write_text("{}")
        workspace = self.root / "workspace"
        workspace.mkdir()
        (workspace / "install.sh").write_text("test -e checkpoint || echo first >> log\ntouch checkpoint\ntest -e dependency\n")
        (workspace / "start.sh").write_text("echo started >> log\n")
        submissions = []
        case = self
        class Native(NativeFixture):
            async def invoke(self, method, params):
                if method == "runs.create":
                    submissions.append(params["threadId"])
                    if len(submissions) == 1:
                        with case.assertRaises(HookError):
                            run_hook(config, "main", workspace, "install", installation_id="repair")
                    else:
                        case.assertIn("last failed hook attempt was 1", params["message"])
                        (workspace / "dependency").touch()  # Deterministic stand-in for the Agent's diagnosis and fix.
                        run_hook(config, "main", workspace, "install", installation_id="repair", resume_after=1)
                    return {"runId": f"run-{len(submissions)}", "threadId": "thread-1"}
                if method == "runs.get":
                    return {"runId": params["runId"], "threadId": "thread-1", "status": "completed", "observation": "known"}
                return await super().invoke(method, params)
        store = self.store
        store.accept("alpha", "repair", "fixer", "c" * 64, dispatch=("e" * 64, "main", self.inputs))
        service = Service(self.root / "work-ledger")
        self.addAsyncCleanup(service.close)
        service.adapters["alpha"] = Native()
        host = SimpleNamespace(verify_grant=AsyncMock(), connect=AsyncMock(), config_path=lambda: config,
                               resolve_grant_agent=AsyncMock(return_value="agent-1"))
        pool = SimpleNamespace(engine="openclaw", host=host, acquire=AsyncMock(), release=AsyncMock(),
                               runtime_service=AsyncMock(return_value=service))
        pools = SimpleNamespace(select=Mock(return_value=pool), admits=Mock(return_value=True))
        phases = []
        for _ in range(15):
            await run_installation_batch(store, pools, None)
            row = store.get("alpha", "repair")
            phases.append(row["phase"])
            if row["phase"] == "installed":
                break
        self.assertIn("repairPending", phases)
        self.assertEqual((row["phase"], row["thread_id"], row["run_id"]), ("installed", "thread-1", "run-2"))
        self.assertEqual(submissions, ["thread-1", "thread-1"])
        self.assertEqual((workspace / "log").read_text(), "first\nstarted\n")
        self.assertEqual(json.loads((config.parent / "agent-manage/hooks/main.json").read_text())["setup_attempt"], 2)

    async def test_website_script_requires_matching_completed_setup_before_probe(self):
        import json
        from agent_manage.host_installation_worker import run_installation_batch
        store = self.store
        store.accept("alpha", "web", "web-binding", "c" * 64, "/web/",
                     dispatch=("d" * 64, "web", ["install.sh"]))
        store.record_website_baseline("alpha", "web", "absent")
        for old, new, ids in (("waitingForRuntime", "dispatching", {"thread_id": "thread-1"}),
                              ("dispatching", "running", {"run_id": "run-1"}), ("running", "verifying", {})):
            store.advance("alpha", "web", old, new, **ids)
        pools = Mock()
        pools.admits.return_value = True
        pools.select.return_value.host.config_path.return_value = self.root / "config.json"
        hook = self.root / "agent-manage/hooks/web.json"
        hook.parent.mkdir(parents=True)
        with patch("agent_manage.host_installation_worker.verify_installation_website", AsyncMock(return_value=True)) as probe:
            for receipt in ({"installation_id": "other", "setup_status": "complete"},
                            {"installation_id": "web", "install_status": "complete"},
                            {"installation_id": "web", "setup_status": "failed"}):
                hook.write_text(json.dumps(receipt))
                await run_installation_batch(store, pools, None)
            probe.assert_not_awaited()
        self.assertEqual(store.get("alpha", "web")["phase"], "failed")
        self.assertEqual(store.websites("alpha"), [])

    async def test_lost_submission_reply_reconciles_to_original_run_after_reopen(self):
        chat = ChatLedger(lose_run_reply=True)
        with self.assertRaises(ConnectionError):
            await self.dispatcher(chat).tick("alpha", "setup-1", self.inputs)
        self.store = InstallationStore(InstanceProfileStore(self.root))
        row = await self.dispatcher(chat).tick("alpha", "setup-1", self.inputs)
        self.assertEqual((row["phase"], row["thread_id"], row["run_id"]), ("running", "thread-1", "run-1"))
        self.assertEqual(chat.run_submissions, 1)

    async def test_ambiguous_dispatch_is_not_retried(self):
        chat = ChatLedger()
        self.store.advance("alpha", "setup-1", "waitingForRuntime", "dispatching", thread_id="thread-1")
        for _ in range(2):
            row = await self.dispatcher(chat).tick("alpha", "setup-1", self.inputs)
            self.assertEqual(row["phase"], "needsReconciliation")
        self.assertEqual(chat.run_submissions, 0)

    async def test_rejects_cross_runtime_and_unscoped_lease(self):
        chat = ChatLedger()
        with self.assertRaises(APIError):
            await self.dispatcher(chat).tick("bravo", "setup-1", self.inputs)
        self.lease.context["agentIds"] = ["*"]
        with self.assertRaises(APIError):
            await self.dispatcher(chat).tick("alpha", "setup-1", self.inputs)
        self.assertEqual(chat.operations, {})

    async def test_unknown_operation_can_adopt_only_a_verified_matching_run(self):
        chat = ChatLedger()
        await self.dispatcher(chat).tick("alpha", "setup-1", self.inputs)
        run_key = next(key for key in chat.operations if key[0] == "runs.create")
        chat.operations[run_key] = {"operationId": "op-1", "status": "unknown"}
        observed = {"threadId": "thread-1", "operationId": "op-1", "runId": "run-1",
                    "status": "running", "observation": "known"}
        chat.recovered_runs = [{**observed, "threadId": "other-thread"}]
        row = await self.dispatcher(chat).tick("alpha", "setup-1", self.inputs)
        self.assertEqual(row["phase"], "needsReconciliation")
        chat.recovered_runs = [observed]
        row = await self.dispatcher(chat).tick("alpha", "setup-1", self.inputs)
        self.assertEqual((row["phase"], row["run_id"]), ("running", "run-1"))
        self.assertEqual(chat.run_submissions, 1)

    async def test_uses_real_chat_operation_ledger_and_scoped_leases(self):
        service = Service(self.root / "chat")
        self.addAsyncCleanup(service.close)
        native = NativeFixture()
        service.adapters["alpha"] = native
        host = SimpleNamespace(verify_grant=AsyncMock(), connect=AsyncMock(),
                               resolve_grant_agent=AsyncMock(return_value="agent-1"))
        pool = SimpleNamespace(engine="openclaw", host=host, acquire=AsyncMock(), release=AsyncMock(),
                               runtime_service=AsyncMock(return_value=service))
        pools = SimpleNamespace(select=Mock(return_value=pool), admits=Mock(return_value=True))
        async with host_installation_session(pools, self.store, instance="alpha", generation="generation",
                                             native_agent_id="native-1", agent_binding="binding-1") as dispatcher:
            for _ in range(3):
                row = await dispatcher.tick("alpha", "setup-1", self.inputs)
                for task in tuple(service.tasks):
                    await task
            self.assertEqual((row["phase"], row["run_id"]), ("running", "run-1"))
            observed = await dispatcher.tick("alpha", "setup-1", self.inputs)
            self.assertEqual(observed["phase"], "verifying")
            self.assertEqual(self.store.websites("alpha"), [])
            lease = dispatcher.lease
        with self.assertRaises(APIError):
            service.auth.authenticate(lease.token)
        pool.runtime_service.assert_awaited_once_with()
        pool.release.assert_awaited_once()
        self.assertEqual(native.native_submissions, 1)
