from pathlib import Path
import stat
import tempfile
import unittest

from agent_manage.adapters.openclaw.homepage import initialize_homepage


class HomepageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.public = Path(directory.name).resolve() / "public"

    def test_installs_empty_portfolio_and_preserves_existing_index(self):
        self.public.mkdir()
        other = self.public / "other.html"
        other.write_text("unrelated")
        result = initialize_homepage(self.public, "https://instance.dola.site/", dry_run=False)

        self.assertEqual(result["status"], "installed")
        index = self.public / "index.html"
        content = index.read_text()
        self.assertIn('href="https://instance.dola.site/"', content)
        self.assertIn('content="https://instance.dola.site/_homepage/assets/share.jpg"', content)
        self.assertIn("暂无公开作品", content)
        self.assertNotIn("<article", content)
        static = self.public / "_homepage"
        self.assertIn("/api/instance-publicinfo", (static / "config.js").read_text())
        self.assertIn("<article", (static / "demo.html").read_text())
        self.assertEqual(stat.S_IMODE(index.stat().st_mode), 0o644)
        self.assertFalse((static / "tools").exists())

        index.write_text("user homepage")
        self.assertEqual(initialize_homepage(self.public, None, dry_run=False)["reason"], "existing_index")
        self.assertEqual(index.read_text(), "user homepage")
        self.assertEqual(other.read_text(), "unrelated")

    def test_dry_run_and_asset_conflict_do_not_publish_an_index(self):
        self.assertEqual(initialize_homepage(self.public, None, dry_run=True)["status"], "planned")
        self.assertFalse(self.public.exists())

        config = self.public / "_homepage" / "config.js"
        config.parent.mkdir(parents=True)
        config.write_text("user config")
        result = initialize_homepage(self.public, None, dry_run=False)
        self.assertEqual(result["reason"], "asset_conflict")
        self.assertEqual(config.read_text(), "user config")
        self.assertFalse((self.public / "index.html").exists())

    def test_does_not_follow_a_linked_assets_directory(self):
        self.public.mkdir()
        elsewhere = self.public.parent / "outside"
        elsewhere.mkdir()
        (self.public / "_homepage").symlink_to(elsewhere, target_is_directory=True)

        result = initialize_homepage(self.public, None, dry_run=False)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertFalse((self.public / "index.html").exists())
