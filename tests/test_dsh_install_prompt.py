import unittest
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_manage.core.installation_prompt import installation_prompt


class DshInstallPromptTests(unittest.TestCase):
    def test_environment_changes_the_tools_not_the_install_contract(self):
        from agent_manage.adapters.dsh.setup_job import installation_tools
        params = dict(repair_after=1, public_path="/demo/")
        args = ("one", "install-1", "demo", ["install.md", "install.sh"])
        claw = installation_prompt(*args, **params)
        dsh = installation_prompt(*args, **params, hook_hint=installation_tools)
        for message in (claw, dsh):
            # Assert the bound inputs and destination, not English prose.
            for goal in ("install-1", "install.md", "deepseek-v4-flash", "https://one.dola.site/demo/"):
                self.assertIn(goal, message)
        self.assertIn("setup_read", dsh)
        self.assertIn("setup_edit", dsh)
        self.assertIn("install_bound_template", dsh)
        self.assertNotIn("agentctl.py", dsh)
        self.assertIn("agentctl.py", claw)
        self.assertNotIn("setup_edit", claw)

    @unittest.skipUnless(os.name == "posix", "requires POSIX file operations")
    def test_edits_cannot_read_runtime_outputs_or_follow_links(self):
        from scripts.dsh_setup_workspace import access, initial_sources
        with TemporaryDirectory() as temp:
            workspace = Path(temp) / "work"
            workspace.mkdir()
            f = workspace / "config.json"
            f.write_text("pending")
            digest = initial_sources(workspace)["config.json"]
            req = {"op":"read", "path":"config.json"}
            self.assertEqual(access(workspace, req, digest)["text"], "pending")
            f.write_text("runtime value not in the verified input")
            with self.assertRaises(ValueError):
                access(workspace, req, digest)
            outside = workspace.parent / "outside.json"
            outside.write_text("pending")
            f.unlink()
            f.symlink_to(outside)
            edit = {**req,"op":"edit","sha256":digest,"before":"pending","replacement":"changed"}
            with self.assertRaises(OSError):
                access(workspace, edit, digest)
            f.unlink()
            os.link(outside, f)
            with self.assertRaises(ValueError):
                access(workspace, edit, digest)
            self.assertEqual(outside.read_text(), "pending")
            for path in ("../outside.json", "/etc/passwd", ".env", "auth-profiles.json"):
                with self.assertRaises(ValueError):
                    access(workspace, {**req,"path":path}, digest)
