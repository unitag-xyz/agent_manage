import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from agent_manage.installation_task import task_key


ROOT = Path(__file__).resolve().parents[1]


class TaskTests(unittest.TestCase):
    def test_keys_scope_agent_installation_and_repair(self):
        keys = [task_key(*args) for args in (("a", "b", 0), ("b", "a", 0), ("a", "b", 1))]
        self.assertEqual(len(set(keys)), 3)
        with self.assertRaises(ValueError):
            task_key("../x", "b", 0)

    def test_orphaned_running_receipt_is_not_success(self):
        from agent_manage.installation_task import read_task, task_path
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "openclaw.json"
            path = task_path(cfg, "shell", "cold", 0)
            path.parent.mkdir(parents=True)
            path.with_suffix(".lock").touch()
            path.write_text(json.dumps({"scope": path.stem, "status": "running"}))
            self.assertEqual(read_task(cfg, "shell", "cold", 0)["status"], "interrupted")
            self.assertIsNone(read_task(cfg, "shell", "other", 0))
            self.assertIsNone(read_task(cfg, "shell", "cold", 1))

    @unittest.skipUnless(os.name == "posix" and os.geteuid() != 0, "requires an unprivileged container user")
    def test_shell_only_detached_single_execution(self):
        from agent_manage.installation_task import read_task
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            workspace.mkdir()
            config = root / "openclaw.json"
            config.write_text(json.dumps({"agents": {"list": [{"id": "shell", "workspace": str(workspace)}]}}))
            (workspace / "apply.sh").write_text("echo launch >> count\nwhile [ ! -f release ]; do sleep .05; done\necho ready > site\n")
            cmd = [sys.executable, "-IB", str(ROOT / "scripts/installation_task.py"), "--agent", "shell",
                   "--installation", "cold", "--", "sh", "apply.sh"]
            def submit():
                return subprocess.run(cmd, cwd=workspace, env={**os.environ, "OPENCLAW_CONFIG_PATH": str(config)},
                                      timeout=5, capture_output=True, text=True, check=True)
            try:
                self.assertEqual(json.loads(submit().stdout)["status"], "running")
                self.assertEqual(json.loads(submit().stdout)["status"], "running")
                conflict = subprocess.run([*cmd[:-2], "false"], cwd=workspace,
                                          env={**os.environ, "OPENCLAW_CONFIG_PATH": str(config)},
                                          timeout=5, capture_output=True)
                self.assertNotEqual(conflict.returncode, 0)
                self.assertFalse((workspace / "site").exists())
            finally:
                (workspace / "release").touch()
            for _ in range(100):
                if read_task(config, "shell", "cold", 0)["status"] == "complete":
                    break
                time.sleep(.05)
            self.assertEqual(read_task(config, "shell", "cold", 0)["status"], "complete")
            self.assertEqual((workspace / "count").read_text().splitlines(), ["launch"])
            self.assertEqual((workspace / "site").read_text().strip(), "ready")
            cmd[cmd.index("cold")] = "cold-failure"
            cmd[-2:] = ["sh", "-c", "exit 23"]
            submit()
            for _ in range(100):
                failure = read_task(config, "shell", "cold-failure", 0)
                if failure["status"] != "running":
                    break
                time.sleep(.05)
            self.assertEqual((failure["status"], failure["exitCode"]), ("failed", 23))
