import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import installation_env as facts


class InstallationRuntimeFactsTests(unittest.TestCase):
    def test_browser_returns_executable_path_or_no_match_never_claims_it_launched(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(facts.shutil, "which", return_value=None):
            root = Path(tmp)
            self.assertIsNone(facts.browser_path([], [root]))
            binary = root / "chromium-1200/chrome-linux64/chrome"
            binary.parent.mkdir(parents=True)
            binary.touch(mode=0o600)
            self.assertIsNone(facts.browser_path([], [root]))
            binary.chmod(0o755)
            self.assertEqual(facts.browser_path([], [root]), str(binary))

    def test_nginx_discloses_only_managed_config_and_observed_listening_ports(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            self.assertIsNone(facts.nginx_master(proc))
            master = proc / "42"
            master.mkdir()
            (master / "comm").write_text("nginx\n")
            (master / "cmdline").write_bytes(b"nginx: master process nginx -c /tmp/nginx/fallback-nginx.conf -g secret-fixture\0")
            (master / "fd").mkdir()
            (master / "fd/3").symlink_to("socket:[111]")
            (master / "net").mkdir()
            (master / "net/tcp").write_text("header\n0: 00000000:1F90 remote 0A x x x x x 111\n"
                                            "1: 00000000:0050 remote 0A x x x x x 222\n")
            (master / "net/tcp6").write_text("header\n")
            self.assertEqual(facts.nginx_master(proc), {"config": facts.FALLBACK, "listenPorts": [8080]})
            (master / "cmdline").write_bytes(b"nginx: master process nginx -c /other/private-secret.conf\0")
            self.assertNotIn("secret", json.dumps(facts.nginx_master(proc)))
