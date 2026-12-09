import json
import os
import tempfile
import hashlib
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from agent_manage.adapters.execution import LocalOptions
from agent_manage.adapters.registry import resolve_engine
from agent_manage.core.errors import APIError


class DshLocalTests(unittest.TestCase):
    @unittest.skipUnless(Path("/opt/unitag-dsh/agent_manage/dsh_installation.py").exists(), "requires pinned Host installer")
    def test_managed_hooks_stage_but_do_not_execute_and_replay_same_handoff(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1 import execution
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "archive.zip"
            marker = root / "ran"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("pkg/template.yaml", '{"id":"demo","hasWebsite":true}')
                z.writestr("pkg/install.sh", "touch " + str(marker))
                z.writestr("pkg/start.sh", "exit 0")
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            cmd = [sys.executable, "-I", str(Path(execution.__file__).with_name("install_host.py")),
                   tmp, "create-instance", "demo", "demo", str(archive), digest, "order-1"]
            env = {**os.environ, "UNITAG_HOST_INSTALL_HANDOFF":"1"}
            run = lambda: json.loads(subprocess.check_output(cmd, env=env))["result"]
            expected = [{"agent_name":"demo","inputs":["install.sh"],"publicPath":"/demo/","state":"awaitingHost"}]
            self.assertEqual(run()["installationHandoff"], expected)
            self.assertEqual(run()["installationHandoff"], expected)
            self.assertFalse(marker.exists())
            self.assertEqual((root / "agents/demo/workspace/install.sh").read_text(), "touch " + str(marker))
            (root / "agents/demo/workspace/install.sh").write_text("modified")
            self.assertEqual(json.loads(subprocess.check_output(cmd, env=env))["error"], "DSH_WORKSPACE_CONFLICT")

    def test_url_requires_digest_and_broker_cannot_bypass_host_staging(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1.execution import Local
        cli = Local(True)
        with self.assertRaises(ValueError):
            cli._install("add-agent", "x", "x", url="https://example.org/a.zip")
        self.assertTrue(cli._install("add-agent", "x", "x", url="https://example.org/a.zip", digest="a"*64)["dry_run"])
        with patch.dict(os.environ, {"UNITAG_DSH_OPERATION_ID": "order"}), self.assertRaises(ValueError):
            cli._install("add-agent", "x", "x", url="https://example.org/a.zip", digest="a"*64)

    @unittest.skipUnless(Path("/opt/unitag-dsh/agent_manage/dsh_installation.py").exists(), "requires pinned Host installer")
    def test_failed_addon_retry_repair_refresh_and_conflict_preserve_user_data(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1 import execution
        helper = Path(execution.__file__).with_name("install_host.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "source.zip"

            def package(content, invalid=False):
                with zipfile.ZipFile(archive, "w") as z:
                    z.writestr("template.yaml", '{"version":"1"}')
                    z.writestr("SOUL.md", content)
                    if invalid:
                        z.writestr("install.md", "unsupported")

            def install(mode, name, op, digest=None):
                digest = digest or hashlib.sha256(archive.read_bytes()).hexdigest()
                return json.loads(subprocess.check_output([sys.executable, "-I", str(helper), tmp, mode,
                                                           name, name, str(archive), digest, op]))
            package("original")
            self.assertIn("result", install("create-instance", "first", "one"))
            package("reject", True)
            self.assertIn("error", install("add-agent", "second", "two"))
            self.assertFalse((root / "agents/second").exists())
            package("new")
            self.assertIn("result", install("reinstall-agent", "second", "three"))
            self.assertTrue(install("reinstall-agent", "second", "three")["result"]["replayed"])
            ws = root / "agents/second/workspace"
            (ws / "user.txt").write_text("private")
            (ws / "SOUL.md").unlink()
            self.assertIn("result", install("reinstall-agent", "second", "four"))
            self.assertEqual((ws / "SOUL.md").read_text(), "new")
            package("upgrade")
            self.assertEqual(install("refresh-agent", "second", "bad", "1"*64)["error"], "DSH_ARCHIVE_MISMATCH")
            self.assertIn("result", install("refresh-agent", "second", "five"))
            (ws / "SOUL.md").write_text("user-edited")
            package("conflicting")
            self.assertEqual(install("refresh-agent", "second", "six")["error"], "DSH_WORKSPACE_CONFLICT")
            self.assertEqual((ws / "SOUL.md").read_text(), "user-edited")
            self.assertEqual((ws / "user.txt").read_text(), "private")
            self.assertEqual((root / "agents/first/workspace/SOUL.md").read_text(), "original")

    def test_original_names_select_versioned_local_port(self):
        with patch("agent_manage.adapters.dsh.factory.installed_version", return_value="0.2.2-rc.1"):
            cli = resolve_engine("dsh").open_local(LocalOptions("add-agent", None, None, True, None, None))
            for operation in ("create_instance", "configure_instance", "add_agent", "reinstall_agent", "list_agents"):
                self.assertTrue(callable(cli.operation(operation)))
            with self.assertRaises(APIError):
                cli.operation("get_current_gateway_token")
        with patch("agent_manage.adapters.dsh.factory.installed_version", return_value="0.3"):
            with self.assertRaises(APIError):
                resolve_engine("dsh").open_local(LocalOptions("add-agent", None, None, False, None, None))

    def test_model_settings_are_private_and_public_url_is_not_a_provider(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1.execution import Local
        from agent_manage.models import CreateInstanceRequest
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"UNITAG_DSH_MODEL_ID":"flash"}):
            root = Path(folder)
            cli = Local(False, root)
            req = CreateInstanceRequest(template_name="", model_key="test-only", model_env="test",
                                        ai_shop="shop", base_url="https://example.invalid/",
                                        workspace_root=cli.default_workspace())
            self.assertNotIn("test-only", json.dumps(cli.configure_instance(req)))
            policy = json.loads(cli.policy.read_text())
            self.assertEqual(policy["model"]["baseUrl"], "https://unitag.dola.fi/aigateway/shop/v1")
            self.assertEqual(cli.policy.stat().st_mode & 0o077, 0)
            self.assertEqual(cli.get_current_model()["current_model"], "flash")
