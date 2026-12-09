import hashlib
import tempfile
import unittest
from pathlib import Path

from scripts.dsh_site import host_location, prepare_client


class DshSiteTests(unittest.TestCase):
    def test_location_is_narrow_and_root_only_backend_sees_stripped_path(self):
        conf = host_location("/shop/demo/", "a" * 32)
        self.assertIn("location ^~ /shop/demo/", conf)
        self.assertNotIn("location / {", conf)
        self.assertIn("http.sock:/;", conf)
        self.assertIn("proxy_cookie_path / /shop/demo/;", conf)
        for path in ("/", "/api/", "/_ctrl/", "/x/../y/", "/x;return/"):
            with self.assertRaises(ValueError):
                host_location(path, "a" * 32)
        with self.assertRaises(ValueError):
            host_location("/safe/", "other;")

    def test_only_reviewed_client_literals_are_rebased(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "app.js"
            src.write_bytes(b"fetch('/api/profile'); const external='https://other/api/';")
            policy = {"app.js": {"sha256":hashlib.sha256(src.read_bytes()).hexdigest(),
                                 "references":{"'/api/":1}}}
            prepare_client(root, "/custom/", policy)
            self.assertEqual(src.read_bytes(), b"fetch('/custom/api/profile'); const external='https://other/api/';")
            with self.assertRaises(ValueError):
                prepare_client(root, "/another/", policy)
