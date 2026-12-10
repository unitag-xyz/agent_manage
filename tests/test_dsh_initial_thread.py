import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

from agent_manage.adapters.dsh.v0_2_2_rc1.initial_thread import register_initial_threads
from agent_manage.core.store import Store


class InitialThreadIndexTests(unittest.TestCase):
    def test_concurrent_discovery_and_upgrade_preserve_existing_threads(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            legacy = {"agentId": "old", "segments": ["original"], "title": "Keep", "updatedAt": 1}
            store.object("thread", "one", "legacy", legacy)
            with ThreadPoolExecutor(5) as pool:
                list(pool.map(lambda _: register_initial_threads(store, "one", {"old", "new"}), range(5)))
            rows = {r["data"]["agentId"]: r for r in store.objects("thread", "one")}
            self.assertEqual(len(store.objects("thread", "one")), 2)
            self.assertEqual(rows["old"]["data"], legacy)
            initial = rows["new"]
            self.assertTrue(initial["data"]["isMain"])
            reopened = Store(directory)
            register_initial_threads(reopened, "one", {"new"})
            self.assertEqual(reopened.get(initial["id"]), initial)
            register_initial_threads(reopened, "two", {"new"})
            [other] = reopened.objects("thread", "two")
            self.assertNotEqual(initial["id"], other["id"])
            self.assertNotEqual(initial["data"]["segments"], other["data"]["segments"])
