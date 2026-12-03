from pathlib import Path
import os
import json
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
from agent_manage.platform_runtime import SharedPlatformRuntimePool
from agent_manage.adapters.openclaw.deletion import deletion_receipt_path


@unittest.skipUnless(web and hasattr(socket, "SO_PEERCRED") and getattr(os, "geteuid", lambda: -1)() == 0,
                     "Requires the server extra and a Linux root Unix peer")
class HostInstallationTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_completed_deletion_releases_only_its_website_on_next_list_or_accept(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mount = root / "alpha"
            (mount / "workspace/public").mkdir(parents=True)
            config = mount / "config/openclaw.json"
            config.parent.mkdir(parents=True)
            store = InstallationStore(InstanceProfileStore(root / "db"))
            pools = object.__new__(SharedPlatformRuntimePool)
            pools.bindings = root / "bindings"
            pools.bindings.mkdir()
            profile = {"instanceIdentify": "alpha", "bindingId": "a" * 64, "mountRoot": str(mount),
                       "gatewayOriginDomain": "test.invalid", "nativeVersion": "2026.7.1"}
            (pools.bindings / "alpha.json").write_text(json.dumps(profile))
            pools.pools = {}
            def publish(instance, installation, agent):
                store.accept(instance, installation, agent, "b" * 64, "/game",
                             dispatch=("a" * 64, agent, ["install.sh"]))
                store.advance(instance, installation, "waitingForRuntime", "dispatching", thread_id="t")
                store.advance(instance, installation, "dispatching", "running", run_id="r")
                store.advance(instance, installation, "running", "verifying")
                store.advance(instance, installation, "verifying", "installed", website_verified=True)
            publish("alpha", "old", "original")
            publish("bravo", "old", "original")
            def complete(agent, installation):
                path = deletion_receipt_path(config, agent, installation)
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps({"installation_id": installation, "agent": agent, "phase": "complete", "public_path": "/game/",
                                            "workspace": f"/home/node/.openclaw/data/{agent}"}))
            ingress = config.parent / "nginx/nginx.conf"
            ingress.parent.mkdir()
            ingress.write_text((Path(__file__).resolve().parents[1] / "container-image/nginx.conf").read_text()
                               .replace("__UNITAG_NGINX_PORT__", "80"))
            app = web.Application()
            add_host_installation_routes(app, lambda: store, pools)
            runner = web.AppRunner(app)
            await runner.setup()
            sock = str(root / "manager.sock")
            await web.UnixSite(runner, sock).start()
            try:
                async with ClientSession(connector=UnixConnector(path=sock)) as client:
                    sites = "http://manager/v1/internal/instance-websites/alpha"
                    async with client.get(sites) as reply:
                        self.assertEqual((await reply.json())["result"][0]["installationId"], "old")
                    complete("original", "old")
                    static = mount / "workspace/public/game"
                    static.mkdir()
                    async with client.get(sites) as reply:
                        self.assertEqual((await reply.json())["result"][0]["installationId"], "old")
                    static.rmdir()
                    payload = {"instanceIdentify": "alpha", "installationId": "new", "agentBinding": "next",
                               "nativeAgentId": "next", "generation": "a" * 64, "inputs": ["install.sh"],
                               "packageSha256": "b" * 64, "publicPath": "/game"}
                    async with client.post("http://manager/v1/internal/agent-installations", json=payload) as reply:
                        self.assertEqual(reply.status, 200)
                    publish("alpha", "new", "next")
                    async with client.get(sites) as reply:
                        self.assertEqual([s["installationId"] for s in (await reply.json())["result"]], ["new"])
                    complete("next", "new")
                    async with client.get(sites) as reply:
                        self.assertEqual((await reply.json())["result"], [])
                    self.assertEqual(store.websites("bravo")[0]["installation_id"], "old")
                    self.assertEqual(store.get("alpha", "old")["phase"], "installed")
            finally:
                await runner.cleanup()

    async def test_host_submission_and_batch_read_are_generation_scoped_and_idempotent(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = InstallationStore(InstanceProfileStore(root))
            app = web.Application()
            generations = {"a" * 64}
            add_host_installation_routes(app, lambda: store,
                                         SimpleNamespace(admits=lambda i, g: i == "alpha" and g in generations,
                                                         website_retired=lambda site: False))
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
