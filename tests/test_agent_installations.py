from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from agent_manage.core.agent_installations import (
    InstallationConflict,
    InstallationStore,
    installation_inputs,
    installation_request_ids,
    normalize_public_path,
)
from agent_manage.core.instance_profiles import InstanceProfileStore


class AgentInstallationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = InstallationStore(InstanceProfileStore(self.root))

    def accept(self, installation="install-1", agent="agent-1", instance="alpha", path="/ball-game"):
        return self.store.accept(instance, installation, agent, "a" * 64, path)

    def test_install_inputs_are_top_level_regular_files(self):
        workspace = self.root / "template"
        nested = workspace / "another"
        nested.mkdir(parents=True)
        (nested / "install.sh").touch()
        self.assertEqual(installation_inputs(workspace), ())
        (workspace / "install.sh").touch()
        self.assertEqual(installation_inputs(workspace), ("install.sh",))
        (workspace / "install.md").touch()
        self.assertEqual(installation_inputs(workspace), ("install.md", "install.sh"))
        (workspace / "install.sh").unlink()
        self.assertEqual(installation_inputs(workspace), ("install.md",))
        (workspace / "install.sh").mkdir()
        with self.assertRaises(ValueError):
            installation_inputs(workspace)

    def test_public_paths_reject_ambiguous_and_reserved_paths(self):
        self.assertEqual(normalize_public_path("/ball-game/demo"), "/ball-game/demo/")
        for path in ("/", "/api/test", "/_agent", "/_ctrl", "/ball//game", "/a/../b", "/%2e",
                     "/a?query=1", "//host", "/a\\b"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                normalize_public_path(path)

    def test_idempotent_accept_and_isolated_path_reservations(self):
        first = self.accept()
        self.assertEqual(self.accept(path="/ball-game/"), first)
        self.assertIsNone(self.store.get("bravo", "install-1"))
        self.accept(instance="bravo")
        with self.assertRaises(InstallationConflict):
            self.accept(installation="install-2", agent="agent-2")
        with self.assertRaises(InstallationConflict):
            self.accept(installation="install-2", agent="agent-2", path="/ball-game/sub")
        with self.assertRaises(InstallationConflict):
            self.accept(path="/other")

    def test_only_one_dispatch_owner_and_resume_does_not_reset_state(self):
        self.accept()
        with ThreadPoolExecutor(max_workers=2) as pool:
            def claim(_):
                return self.store.advance("alpha", "install-1", "waitingForRuntime", "dispatching",
                                          thread_id="thread-1")
            self.assertEqual(sorted(pool.map(claim, range(2))), [False, True])
        self.store = InstallationStore(InstanceProfileStore(self.root))
        self.assertEqual(self.accept()["phase"], "dispatching")
        self.assertEqual(self.store.get("alpha", "install-1")["thread_id"], "thread-1")
        self.assertTrue(self.store.advance("alpha", "install-1", "dispatching", "needsReconciliation"))
        with self.assertRaises(ValueError):
            self.store.advance("alpha", "install-1", "needsReconciliation", "dispatching")
        self.assertTrue(self.store.advance("alpha", "install-1", "needsReconciliation", "running", run_id="run-1"))

    def test_request_ids_survive_restart_without_cross_instance_or_generation_collisions(self):
        request_ids = installation_request_ids("alpha", "install-1")
        self.store = InstallationStore(InstanceProfileStore(self.root))
        self.assertEqual(request_ids, installation_request_ids("alpha", "install-1"))
        self.assertEqual(len(set(request_ids + installation_request_ids("alpha", "install-2")
                                 + installation_request_ids("bravo", "install-1"))), 6)

    def test_executor_confirmation_is_scoped_durable_and_idempotent(self):
        self.store.accept("alpha", "setup", "binding", "b" * 64,
                          dispatch=("a" * 64, "main", ["install.md"]))
        evidence = dict(generation="a" * 64, binding="binding", thread="thread", run="run", succeeded=True)
        with self.assertRaises(InstallationConflict):
            self.store.confirm_execution("alpha", "setup", **evidence)
        self.store.advance("alpha", "setup", "waitingForRuntime", "dispatching", thread_id="thread")
        self.store.advance("alpha", "setup", "dispatching", "running", run_id="run")
        with self.assertRaises(InstallationConflict):
            self.store.confirm_execution("alpha", "setup", **evidence)
        self.store.advance("alpha", "setup", "running", "verifying")
        for field in ("generation", "binding", "thread", "run"):
            with self.subTest(field=field), self.assertRaises(InstallationConflict):
                self.store.confirm_execution("alpha", "setup", **{**evidence, field: "other"})
        first = self.store.confirm_execution("alpha", "setup", **evidence)
        self.assertEqual(first["phase"], "installed")
        self.store = InstallationStore(InstanceProfileStore(self.root))
        self.assertEqual(self.store.confirm_execution("alpha", "setup", **evidence), first)
        self.assertEqual(self.store.websites("alpha"), [])
        with self.assertRaises(InstallationConflict):
            self.store.confirm_execution("alpha", "setup", **{**evidence, "succeeded": False})

    def test_distinct_failures_can_continue_but_a_recurring_failure_needs_attention(self):
        self.store.accept("alpha", "setup", "binding", "b" * 64, dispatch=("a" * 64, "main", ["install.sh"]))
        self.store.advance("alpha", "setup", "waitingForRuntime", "dispatching", thread_id="thread")
        for attempt, symptom in enumerate("abcda", 1):
            run = f"run-{attempt}"
            self.store.advance("alpha", "setup", "dispatching", "running", run_id=run)
            self.store.advance("alpha", "setup", "running", "verifying")
            self.store.schedule_repair("alpha", "setup", "thread", run, attempt, symptom * 64)
            row = self.store.get("alpha", "setup")
            if attempt == 5:
                self.assertEqual((row["phase"], row["error_code"]), ("failed", "INSTALL_REPAIR_NO_PROGRESS"))
            else:
                self.assertEqual(row["phase"], "repairPending")
                self.store.advance("alpha", "setup", "repairPending", "dispatching")

    def test_executor_confirmation_does_not_bypass_website_verification(self):
        self.store.accept("alpha", "setup", "binding", "b" * 64, "/game",
                          dispatch=("a" * 64, "main", ["install.sh"]))
        self.store.advance("alpha", "setup", "waitingForRuntime", "dispatching", thread_id="thread")
        self.store.advance("alpha", "setup", "dispatching", "running", run_id="run")
        self.store.advance("alpha", "setup", "running", "verifying")
        result = self.store.confirm_execution("alpha", "setup", generation="a" * 64, binding="binding",
                                              thread="thread", run="run", succeeded=True)
        self.assertEqual(result["phase"], "verifying")
        self.assertEqual(self.store.websites("alpha"), [])

    def test_late_deletion_proof_cannot_retire_a_newer_installation_of_the_same_agent(self):
        for install in ("old", "new"):
            self.store.accept("alpha", install, "binding", "b" * 64, "/game",
                              dispatch=("a" * 64, "demo", ["install.sh"]))
            self.store.advance("alpha", install, "waitingForRuntime", "dispatching", thread_id="thread")
            self.store.advance("alpha", install, "dispatching", "running", run_id="run")
            self.store.advance("alpha", install, "running", "verifying")
            if install == "old":
                self.store.advance("alpha", install, "verifying", "installed", website_verified=True)

        def late_proof(site):
            self.assertEqual(site["installation_id"], "old")
            self.assertTrue(self.store.advance("alpha", "new", "verifying", "installed", website_verified=True))
            return True
        self.store.reconcile_websites("alpha", late_proof)
        self.assertEqual([s["installation_id"] for s in self.store.websites("alpha")], ["new"])

    def test_website_and_success_commit_together_only_after_verification(self):
        self.accept()
        self.store.advance("alpha", "install-1", "waitingForRuntime", "dispatching", thread_id="thread-1")
        self.store.advance("alpha", "install-1", "dispatching", "running", run_id="run-1")
        self.store.advance("alpha", "install-1", "running", "verifying")
        with self.assertRaises(ValueError):
            self.store.advance("alpha", "install-1", "verifying", "installed")
        self.assertEqual(self.store.websites("alpha"), [])
        self.assertTrue(self.store.advance("alpha", "install-1", "verifying", "installed", website_verified=True))
        self.assertFalse(self.store.advance("alpha", "install-1", "verifying", "failed"))
        self.assertEqual(self.store.get("alpha", "install-1")["phase"], "installed")
        self.assertEqual(self.store.websites("alpha")[0]["installation_id"], "install-1")
        self.assertEqual(self.store.websites("bravo"), [])
        with self.assertRaises(InstallationConflict):
            self.accept(installation="install-2", agent="agent-2")
        with self.assertRaises(InstallationConflict):
            self.accept(installation="install-2", path="/ball-game/sub")
        self.assertEqual(self.accept(installation="install-2")["phase"], "waitingForRuntime")
