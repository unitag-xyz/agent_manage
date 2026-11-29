from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agent_manage.core.instance_profiles import BATCH_LIMIT, InstanceProfileStore


class InstanceProfileStoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = InstanceProfileStore(self.root)

    def test_one_host_file_and_missing_values(self):
        self.assertIsNone(self.store.get("alpha"))
        a = self.store.update("alpha", {"friendlyName": "Studio"})
        b = self.store.update("bravo", {
            "iconUrl": "https://example.com/avatar", "description": "Line one\nLine two",
        })
        self.assertEqual(
            self.store.get_many(["alpha", "bravo", "missing", "alpha"]),
            {"alpha": a, "bravo": b, "missing": None},
        )
        self.assertEqual(list(self.root.glob("*.sqlite3")), [self.store.path])
        self.assertEqual(InstanceProfileStore(self.root).get("alpha"), a)

    def test_patch_clear_and_identical_retry(self):
        original = self.store.update("alpha", {"friendlyName": " Studio ", "description": "About"})
        self.assertEqual(original, self.store.update("alpha", {"friendlyName": "Studio"}))
        amended = self.store.update("alpha", {"description": None})
        self.assertEqual(amended["friendlyName"], "Studio")
        self.assertIsNone(amended["description"])
        self.assertEqual(self.store.get("alpha"), amended)

    def test_concurrent_patch_preserves_fields(self):
        with ThreadPoolExecutor(max_workers=2) as workers:
            one = workers.submit(self.store.update, "alpha", {"friendlyName": "Studio"})
            two = workers.submit(self.store.update, "alpha", {"description": "About"})
            one.result()
            two.result()
        result = self.store.get("alpha")
        self.assertEqual((result["friendlyName"], result["description"]), ("Studio", "About"))

    def test_rejects_invalid_input_without_writing(self):
        for patch in ({}, {"instanceIdentify": "bravo"}, {"friendlyName": "not\nvalid"},
                      {"friendlyName": "a" * 129}, {"friendlyName": 22}, {"iconUrl": "file:///etc/passwd"},
                      {"iconUrl": "https://name:pass@example.com/avatar"},
                      {"iconUrl": "https://example.com:invalid/avatar"}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                self.store.update("alpha", patch)
        for ids in ([], ["../bravo"], ["alpha"] * (BATCH_LIMIT + 1), "alpha"):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.store.get_many(ids)
        self.assertIsNone(self.store.get("alpha"))

    def test_platform_seeds_once_without_event_then_ack_does_not_hide_newer_write(self):
        baseline = {"friendlyName": "Platform", "iconUrl": "https://example.com/icon", "description": "Original"}
        self.store.update("alpha", {"friendlyName": "Pre-initialization trial"})
        self.assertEqual(self.store.seed("alpha", baseline)["friendlyName"], "Platform")
        self.assertEqual(self.store.pending(), [])
        self.store.update("alpha", {"friendlyName": "Agent"}, require_seed=True)
        first = self.store.pending()[0]
        self.store.update("alpha", {"description": None}, require_seed=True)
        self.store.acknowledge("alpha", first["revision"])
        current = InstanceProfileStore(self.root).pending()[0]
        self.assertGreater(current["revision"], first["revision"])
        self.assertEqual(self.store.seed("alpha", baseline), current["profile"])
        self.assertEqual(current["profile"]["friendlyName"], "Agent")
        self.assertEqual(current["profile"]["iconUrl"], baseline["iconUrl"])
        self.assertIsNone(current["profile"]["description"])
        self.store.acknowledge("alpha", current["revision"])
        self.assertEqual(self.store.pending(), [])
