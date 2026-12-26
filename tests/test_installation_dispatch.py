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
        self.messages = []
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
            self.messages.append(params["message"])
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

    async def test_reinstall_handoff_starts_chat_setup_after_overwriting_legacy_files(self):
        import asyncio
        import hashlib
        import json
        import os
        import zipfile
        from agent_manage.adapters.openclaw.orchestrator import InstanceManagerV2

        workspace = self.root / "legacy-workspace"
        workspace.mkdir()
        (workspace / "install.sh").write_text("#!/bin/sh\nexit 99\n")
        config = self.root / "openclaw.json"
        config.write_text(json.dumps({"agents": {"list": [{"id": "main"},
                                                           {"id": "demo", "workspace": str(workspace)}]}}))
        archive = self.root / "demo.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("template.yaml", "id: demo\nversion: 0.1.4\n")
            bundle.writestr("install.md", "Run the managed install hook.")
            bundle.writestr("install.sh", "#!/bin/sh\nexit 0\n")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        runner = Mock(openclaw_bin="openclaw", dry_run=False)
        runner.run_json.return_value = [{"id": "main", "workspace": str(self.root / "workspace")},
                                        {"id": "demo", "workspace": str(workspace)}]
        manager = InstanceManagerV2(runner, config_path=str(config), template_root=str(self.root))
        with patch.dict(os.environ, {"UNITAG_HOST_INSTALL_HANDOFF": "1", "UNITAG_AGENT_HOOKS_DEFER": "0"}):
            receipt, = manager.reinstall_agent(agent_name="demo", template_name="demo",
                template_zip_sha256=digest)["installationHandoff"]
        self.assertEqual(receipt, {"agent_name": "demo", "inputs": ["install.md", "install.sh"], "state": "awaitingHost"})
        self.assertEqual((workspace / "install.sh").read_text(), "#!/bin/sh\nexit 0\n")
        self.assertEqual(runner.run_json.call_args.args[0], ["openclaw", "agents", "list", "--json"])
        self.assertEqual(runner.run_json.call_args.kwargs["env_overrides"]["OPENCLAW_CONFIG_PATH"], str(config))

        binding = "reinstall-binding"
        self.store.accept("alpha", "reinstall", binding, digest, dispatch=("e" * 64, receipt["agent_name"], receipt["inputs"]))
        chat = Service(self.root / "reinstall-chat")
        self.addAsyncCleanup(chat.close)
        native = NativeFixture()
        chat.adapters["alpha"] = native
        host = SimpleNamespace(verify_grant=AsyncMock(return_value=None), connect=AsyncMock(),
                               resolve_grant_agent=AsyncMock(return_value="agent-1"))
        pool = SimpleNamespace(engine="openclaw", host=host, acquire=AsyncMock(), release=AsyncMock(),
                               runtime_service=AsyncMock(return_value=chat))
        pools = SimpleNamespace(select=Mock(return_value=pool), admits=Mock(return_value=True))
        async with host_installation_session(pools, self.store, instance="alpha", generation="e" * 64,
                                            native_agent_id=receipt["agent_name"], agent_binding=binding) as dispatcher:
            for _ in range(30):
                await dispatcher.tick("alpha", "reinstall", receipt["inputs"])
                row = self.store.get("alpha", "reinstall")
                if row["phase"] == "running":
                    break
                await asyncio.sleep(0.02)
        self.assertEqual((row["phase"], row["thread_id"], row["run_id"]), ("running", "thread-1", "run-1"))
        self.assertEqual(native.native_submissions, 1)

    async def test_first_message_uses_scoped_host_hints_and_canonical_website(self):
        import json
        from agent_manage.adapters.openclaw.platform_host import OpenClawPlatformHost
        chat = ChatLedger()
        chat.adapter = Mock()
        chat.read_workers = Mock()
        chat.auth = Mock()
        chat.auth.redeem.return_value = SimpleNamespace(context={"agentIds": ["agent-1"], "leaseId": "lease"})
        host = OpenClawPlatformHost({"instanceIdentify": "alpha", "bindingId": "generation",
                                     "gatewayOrigin": "https://alpha.example"}, self.root, None)
        host.config_path().parent.mkdir()
        workspace = "/home/node/.openclaw/data/attached agent"
        host.config_path().write_text(json.dumps({"agents": {"list": [
            {"id": "native-1", "workspace": workspace},
            {"id": "another", "workspace": "/home/node/.openclaw/other-workspace"}]}}))
        host.connect = AsyncMock()
        host.resolve_grant_agent = AsyncMock(return_value="agent-1")
        pool = SimpleNamespace(engine="openclaw", host=host, acquire=AsyncMock(), release=AsyncMock(),
                               runtime_service=AsyncMock(return_value=chat))
        pools = SimpleNamespace(select=Mock(return_value=pool), admits=Mock(return_value=True))
        async with host_installation_session(pools, self.store, instance="alpha", generation="generation",
                                            native_agent_id="native-1", agent_binding="binding-1") as dispatcher:
            await dispatcher.tick("alpha", "setup-1", self.inputs)
        message, = chat.messages
        for expected in ("instanceIdentify: alpha", workspace, "Docker socket", "install.md",
                         "agent-install --if-needed --installation-id setup-1 --agent native-1",
                         "installationId: setup-1", "publicPath: /ball-game/", "https://alpha.dola.site/ball-game/",
                         "read only", "fallback steps", "end the turn", "or write memory",
                         "Compatibility fallback only if the package has no app-model setup",
                         "exact model 'deepseek-v4-flash'",
                         "--port PORT --token-header NAME --token-file FILE", "--no-proxy-token",
                         "Static sites:", "without --managed-proxy", "mountRecheck", "Do not fabricate", "host"):
            self.assertIn(expected, message)
        for absent in (str(self.root), "other-workspace", "check-change", "PIPESTATUS", "Chromium",
                       "Set-Cookie", "real reply", "CALL SITES", "--resume-after", "--nonce",
                       "--protected", "real login", "ziwei"):
            self.assertNotIn(absent, message)
        for stage in ("inspect", "mount", "verify"):
            scoped = f"installation_tools.py {stage} --instance alpha --installation setup-1 --agent native-1 --prefix /ball-game/"
            self.assertEqual(message.count(scoped), 1)
        # Include explicit coordinates, stop-on-success, and the legacy model fallback.
        self.assertLess(len(message), 3700)

    def test_site_prompt_without_runtime_hint_does_not_invent_a_mount_tool(self):
        from agent_manage.core.installation_prompt import installation_prompt
        for attempt in (0, 1):
            message = installation_prompt("alpha", "setup-1", "native-1", ["install.sh"],
                                          repair_after=attempt, public_path="/apps/game")
            self.assertIn("https://alpha.dola.site/apps/game/", message)
            self.assertNotIn("installation_tools.py", message)
            self.assertNotIn("install.md", message)
            self.assertNotIn("ziwei", message)
            self.assertEqual("--resume-after 1" in message, attempt == 1)

    async def test_docs_only_and_script_only_instructions_do_not_create_extra_deliverables(self):
        for index, inputs in enumerate((["install.md"], ["install.sh"])):
            job = f"single-{index}"
            self.store.accept("alpha", job, job, "b" * 64)
            chat = ChatLedger()
            dispatcher = InstallationDispatcher(self.store, chat, self.lease, "alpha", "agent-1", job)
            await dispatcher.tick("alpha", job, inputs)
            message, = chat.messages
            for absent in ("nginx", ".dola.site", "OpenClaw", "PROOF=", "Set-Cookie"):
                self.assertNotIn(absent, message)
            self.assertIn("Only if the application requires a model", message)
            self.assertEqual("agent-install --if-needed" in message, inputs == ["install.sh"])
            self.assertNotIn("--resume-after", message)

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
        pools.select.return_value.engine = "openclaw"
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
            message, = chat.messages
            self.assertIn("--resume-after 1", message)
            self.assertIn("--blocked-after 1", message)
            self.assertNotIn("python3 /opt/unitag-agent-manager/current/scripts/agentctl.py agent-install "
                             "--if-needed --installation-id repair --agent main", message.splitlines())
            self.assertFalse(any(method == "threads.create" for method, _ in chat.operations))
            self.store.advance("alpha", "repair", "running", "verifying")
            await run_installation_batch(self.store, pools, None)
            self.assertEqual(self.store.get("alpha", "repair")["error_code"], "INSTALL_REPAIR_NO_PROGRESS")

    async def test_unstarted_hook_continues_once_after_confirmed_run(self):
        from agent_manage.adapters.openclaw.installation import OpenClawInstallation
        from agent_manage.host_installation_worker import InstallationJob
        config = self.root / "openclaw.json"
        config.write_text("{}")
        hook = self.root / "agent-manage/hooks/main.json"
        hook.parent.mkdir(parents=True)
        pools = Mock()
        pools.select.return_value.engine = "openclaw"
        pools.select.return_value.host.config_path.return_value = config
        row = dict(instance_id="alpha", generation="gen", native_agent_id="main", installation_id="missing", repair_after=0)
        async def unstarted():
            return await OpenClawInstallation(InstallationJob(self.store, pools, None, row)).not_started()
        hook.write_text("bad")
        self.assertFalse(await unstarted())
        hook.unlink()
        hook.with_suffix(".lock").touch()
        self.assertFalse(await unstarted())
        hook.with_suffix(".lock").unlink()
        self.assertTrue(await unstarted())
        self.store.accept("alpha", "missing", "fixer", "c"*64)
        self.store.advance("alpha","missing","waitingForRuntime","dispatching",thread_id="thread-1")
        self.store.advance("alpha","missing","dispatching","running",run_id="original")
        chat = ChatLedger()
        dispatcher = InstallationDispatcher(self.store,chat,self.lease,"alpha","agent-1","fixer","main")
        completed = dict(runId="original",threadId="thread-1",status="completed",observation="known")
        with patch.object(dispatcher,"_call",AsyncMock(return_value=completed)):
            result = await dispatcher.tick("alpha","missing",self.inputs,hook_not_started=unstarted)
        self.assertEqual(result["phase"],"repairPending")
        await dispatcher.tick("alpha","missing",self.inputs)
        self.assertEqual(chat.run_submissions,1)
        self.assertIn("No managed hook receipt",chat.messages[0])
        self.assertNotIn("--resume-after -1",chat.messages[0])
        self.store.advance("alpha","missing","dispatching","running",run_id="next")
        with patch.object(dispatcher,"_call",AsyncMock(return_value={**completed,"runId":"next"})):
            result = await dispatcher.tick("alpha","missing",self.inputs,hook_not_started=unstarted)
        self.assertEqual(result["error_code"],"INSTALL_HOOK_NOT_STARTED")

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

    async def test_failed_run_reconciles_late_hook_without_resubmission(self):
        import json
        from agent_manage.host_installation_worker import run_installation_batch
        self.store.accept("alpha", "late", "late-binding", "c" * 64, dispatch=("d"*64, "web", self.inputs))
        self.store.advance("alpha", "late", "waitingForRuntime", "dispatching", thread_id="thread")
        self.store.advance("alpha", "late", "dispatching", "running", run_id="run")
        dispatcher = InstallationDispatcher(self.store, None, self.lease, "alpha", "agent-1", "late-binding")
        with patch.object(dispatcher, "_call", AsyncMock(return_value={
            "status":"failed","observation":"known","threadId":"thread","runId":"run"})) as call:
            state = await dispatcher.tick("alpha", "late", self.inputs)
            call.assert_awaited_once_with("runs.get", runId="run")
        self.assertEqual(state["phase"], "verifying")
        pools = Mock()
        pools.admits.return_value = True
        pools.select.return_value.engine = "openclaw"
        pools.select.return_value.host.config_path.return_value = self.root / "openclaw.json"
        receipt = self.root / "agent-manage/hooks/web.json"
        receipt.parent.mkdir(parents=True)
        for installation, phase in (("other","verifying"),("late","installed")):
            receipt.write_text(json.dumps({"installation_id":installation,"setup_status":"complete"}))
            await run_installation_batch(self.store, pools, None)
            self.assertEqual(self.store.get("alpha","late")["phase"], phase)

    async def test_cancel_unknown_and_failed_runs_require_different_recovery_decisions(self):
        for status, observation, expect in (("cancelled", "known", "failed"), ("timed_out", "known", "failed"),
                                          ("failed", "unknown", "running"),
                                          ("failed", "known", "verifying")):
            store = InstallationStore(InstanceProfileStore(self.root / (status + observation)))
            store.accept("alpha", "setup", "binding-1", "c" * 64, dispatch=("a" * 64, "main", self.inputs))
            store.advance("alpha", "setup", "waitingForRuntime", "dispatching", thread_id="thread")
            store.advance("alpha", "setup", "dispatching", "running", run_id="first")
            dispatcher = InstallationDispatcher(store, None, self.lease, "alpha", "agent-1", "binding-1")
            with patch.object(dispatcher, "_call", AsyncMock(return_value={
                "status": status, "observation": observation, "threadId": "thread", "runId": "first"})):
                row = await dispatcher.tick("alpha", "setup", self.inputs)
            self.assertEqual(row["phase"], expect)
            if expect == "verifying":
                store.schedule_repair("alpha", "setup", "thread", "first", 1, "f" * 64)
                store.advance("alpha", "setup", "repairPending", "dispatching")
                store.advance("alpha", "setup", "dispatching", "running", run_id="second")
                self.assertFalse(store.advance("alpha", "setup", "running", "failed", expected_repair=0))

    async def test_receipt_deadline_survives_restart_and_ignores_stale_run(self):
        self.store.advance("alpha", "setup-1", "waitingForRuntime", "dispatching", thread_id="thread")
        self.store.advance("alpha", "setup-1", "dispatching", "running", run_id="first")
        self.store.advance("alpha", "setup-1", "running", "verifying")
        row = self.store.get("alpha", "setup-1")
        self.store.await_verification(row, "hook", "INSTALL_RECEIPT_TIMEOUT", 120)
        reopened = InstallationStore(InstanceProfileStore(self.root))
        with reopened.database._connect() as db:
            db.execute("UPDATE agent_installations SET verify_wait_since=verify_wait_since-122")
        reopened.await_verification({**row, "run_id":"other"}, "hook", "INSTALL_RECEIPT_TIMEOUT", 120)
        self.assertEqual(reopened.get("alpha", "setup-1")["phase"], "verifying")
        reopened.await_verification(row, "hook", "INSTALL_RECEIPT_TIMEOUT", 120)
        self.assertEqual(reopened.get("alpha", "setup-1")["error_code"], "INSTALL_RECEIPT_TIMEOUT")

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
                        case.assertIn("--resume-after 1", params["message"])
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
        host = SimpleNamespace(verify_grant=AsyncMock(return_value=None), connect=AsyncMock(), config_path=lambda: config,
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
        pools.select.return_value.engine = "openclaw"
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
        host = SimpleNamespace(verify_grant=AsyncMock(return_value=None), connect=AsyncMock(),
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
