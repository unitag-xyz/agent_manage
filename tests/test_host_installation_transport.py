from pathlib import Path
import os
import socket
import tempfile
from types import SimpleNamespace
import unittest

try:
    from aiohttp import ClientSession, UnixConnector, web
    from agent_manage.host_installation_transport import add_host_installation_routes
except ModuleNotFoundError:
    web = None

from agent_manage.core.agent_installations import InstallationStore
from agent_manage.core.instance_profiles import InstanceProfileStore


@unittest.skipUnless(web and hasattr(socket, "SO_PEERCRED") and getattr(os, "geteuid", lambda: -1)() == 0,
                     "Requires the server extra and a Linux root Unix peer")
class HostInstallationTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_host_submission_and_batch_read_are_generation_scoped_and_idempotent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = InstallationStore(InstanceProfileStore(root))
            app = web.Application()
            generations = {"a" * 64}
            add_host_installation_routes(app, lambda: store,
                                         SimpleNamespace(admits=lambda i, g: i == "alpha" and g in generations))
            runner = web.AppRunner(app)
            await runner.setup()
            path = str(root / "manager.sock")
            await web.UnixSite(runner, path).start()
            try:
                async with ClientSession(connector=UnixConnector(path=path)) as client:
                    url = "http://manager/v1/internal/agent-installations"
                    payload = {"instanceIdentify": "alpha", "installationId": "setup-1",
                               "agentBinding": "binding-1", "packageSha256": "b" * 64,
                               "generation": "a" * 64, "nativeAgentId": "main",
                               "inputs": ["install.sh"], "publicPath": "/ball-game"}
                    async with client.post(url, json=payload, headers={"Origin": "https://alpha.dola.site"}) as reply:
                        self.assertEqual(reply.status, 403)
                    async with client.post(url, json={**payload, "generation": "c" * 64}) as reply:
                        self.assertEqual(reply.status, 409)
                    self.assertEqual(store.dispatchable(), [])
                    for _ in range(2):
                        async with client.post(url, json=payload) as reply:
                            self.assertEqual(reply.status, 200)
                            accepted = (await reply.json())["result"]
                            self.assertEqual(accepted["state"], "installing")
                            self.assertEqual(accepted["expectedUrl"], "https://alpha.dola.site/ball-game/")
                            self.assertIsNone(accepted["websiteUrl"])
                    async with client.post(url, json={**payload, "nativeAgentId": "other"}) as reply:
                        self.assertEqual(reply.status, 409)
                    generations.clear()
                    async with client.post(url, json=payload) as reply:
                        self.assertEqual(reply.status, 200)
                        self.assertEqual((await reply.json())["result"], accepted)
                    for change in ({"installationId": "new"}, {"packageSha256": "d" * 64}):
                        async with client.post(url, json={**payload, **change}) as reply:
                            self.assertEqual(reply.status, 409)
                    generations.add("a" * 64)
                    items = [{"instanceIdentify": i, "installationId": "setup-1"} for i in ("alpha", "bravo")]
                    async with client.post(url + "/batch", json=items) as reply:
                        self.assertEqual((await reply.json())["result"], [accepted, None])
                    reopened = InstallationStore(InstanceProfileStore(root))
                    self.assertEqual(len(reopened.dispatchable()), 1)
                    self.assertEqual(reopened.dispatchable()[0]["native_agent_id"], "main")
                    evidence = {"instanceIdentify": "alpha", "installationId": "setup-1",
                                "generation": "a" * 64, "agentBinding": "binding-1",
                                "threadId": "thread", "runId": "run", "succeeded": True}
                    async with client.post(url + "/completion", json=evidence) as reply:
                        self.assertEqual(reply.status, 409)
                    store.advance("alpha", "setup-1", "waitingForRuntime", "dispatching", thread_id="thread")
                    store.advance("alpha", "setup-1", "dispatching", "running", run_id="run")
                    store.advance("alpha", "setup-1", "running", "verifying")
                    async with client.post(url + "/completion", json=evidence,
                                           headers={"Origin": "https://alpha.dola.site"}) as reply:
                        self.assertEqual(reply.status, 403)
                    async with client.post(url + "/completion", json={**evidence, "generation": "c" * 64}) as reply:
                        self.assertEqual(reply.status, 409)
                    for _ in range(2):
                        async with client.post(url + "/completion", json=evidence) as reply:
                            self.assertEqual(reply.status, 200)
                            self.assertEqual((await reply.json())["result"]["state"], "installing")
                    self.assertEqual(store.websites("alpha"), [])
            finally:
                await runner.cleanup()
