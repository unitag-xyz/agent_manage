import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from agent_manage.adapters.openclaw.host_snapshot import capture


class HostNativeSnapshotTests(unittest.TestCase):
    def test_legacy_and_successor_patch_and_update(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "package.json"
            config = root / "openclaw.json"
            config.write_bytes(b"{}")
            def probe(version):
                package.write_text(json.dumps({"name": "openclaw", "version": version}))
                return capture(package, root)
            self.assertEqual(probe("2026.7.1"), {"nativeVersion": "2026.7.1"})
            before = set(root.iterdir())
            with self.assertRaises((OSError, sqlite3.Error)):
                probe("2026.7.35")
            self.assertEqual(set(root.iterdir()), before)
            (root / "state").mkdir()
            with sqlite3.connect(root / "state/openclaw.sqlite") as db:
                db.execute("CREATE TABLE config_revision_keys(id INTEGER PRIMARY KEY, hmac_key BLOB)")
                db.execute("INSERT INTO config_revision_keys VALUES(1,?)", (bytes(range(32)),))
            first = probe("2026.7.35")["configRevisionPin"]
            self.assertEqual(first["rawSha256"], hashlib.sha256(b"{}").hexdigest())
            self.assertEqual(probe("2026.7.36")["configRevisionPin"], first)
            config.write_bytes(b"{ }")
            second = probe("2026.7.36")["configRevisionPin"]
            self.assertNotEqual(first["gatewayRevision"], second["gatewayRevision"])

    def test_first_config_read_initializes_only_missing_native_key(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "package.json"
            package.write_text('{"name":"openclaw","version":"2026.7.35"}')
            (root / "openclaw.json").write_bytes(b"{}")
            (root / "state").mkdir()
            database = root / "state/openclaw.sqlite"
            with sqlite3.connect(database) as db:
                db.execute("CREATE TABLE config_revision_keys(id INTEGER PRIMARY KEY, hmac_key BLOB)")
            calls = []
            def native_read():
                calls.append(True)
                with sqlite3.connect(database) as db:
                    db.execute("INSERT INTO config_revision_keys VALUES(1,?)", (bytes(range(32)),))
            expected = capture(package, root, initialize=native_read)
            self.assertEqual(capture(package, root, initialize=native_read), expected)
            self.assertEqual(calls, [True])
            with sqlite3.connect(database) as db:
                db.execute("UPDATE config_revision_keys SET hmac_key=x'01'")
            with self.assertRaises(ValueError):
                capture(package, root, initialize=native_read)
            self.assertEqual(calls, [True])

