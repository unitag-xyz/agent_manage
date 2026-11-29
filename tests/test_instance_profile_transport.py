import asyncio
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aiohttp import ClientSession, UnixConnector, web

from agent_manage.cli import main
from agent_manage.core.instance_profiles import InstanceProfileStore
from agent_manage.instance_profile_transport import ScopedProfileSockets, add_instance_profile_routes


@unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "requires Linux Unix sockets")
class InstanceProfileTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = InstanceProfileStore(self.root)

    async def listen(self, name, instance=None):
        path = str(self.root / (name + ".sock"))
        app = web.Application()
        add_instance_profile_routes(app, lambda: self.store, instance=instance)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.UnixSite(runner, path).start()
        return path

    async def test_cli_and_socket_binding_cannot_target_another_instance(self):
        self.store.seed("alpha", {"friendlyName": "Original", "iconUrl": None, "description": None})
        self.store.update("bravo", {"friendlyName": "Other Studio"})
        path = await self.listen("alpha", "alpha")
        with patch("agent_manage.instance_profile_cli._SOCKET", path), patch("agent_manage.cli.print_json") as output:
            self.assertEqual(await asyncio.to_thread(main, ["instance-profile", "update", "--name", "Studio"]), 0)
            self.assertEqual(await asyncio.to_thread(main, ["instance-profile", "get"]), 0)
            self.assertEqual(output.call_args.args[0]["result"]["friendlyName"], "Studio")
            self.assertNotEqual(await asyncio.to_thread(main, [
                "instance-profile", "update", "--name", "Attack", "--instance-identify", "bravo",
            ]), 0)
        async with ClientSession(connector=UnixConnector(path)) as client:
            async with client.patch("http://localhost/v1/instance-profile",
                                    json={"instanceIdentify": "bravo", "friendlyName": "Attack"}) as reply:
                self.assertEqual(reply.status, 400)
            async with client.get("http://localhost/v1/internal/instance-profiles/bravo") as reply:
                self.assertEqual(reply.status, 404)
            async with client.get("http://localhost/v1/instance-profile", headers={"Origin": "https://example.com"}) as reply:
                self.assertEqual(reply.status, 403)
        self.assertEqual(self.store.get("bravo")["friendlyName"], "Other Studio")

    async def test_host_peer_can_batch_only_if_root(self):
        self.store.update("alpha", {"friendlyName": "Studio"})
        path = await self.listen("host")
        async with ClientSession(connector=UnixConnector(path)) as client:
            async with client.post("http://localhost/v1/internal/instance-profiles/batch",
                                   json={"instanceIdentifies": ["alpha", "bravo"]}) as reply:
                self.assertEqual(reply.status, 200 if os.geteuid() == 0 else 403)
                if os.geteuid() == 0:
                    result = (await reply.json())["result"]
                    self.assertEqual(result["alpha"]["friendlyName"], "Studio")
                    self.assertIsNone(result["bravo"])
        if os.geteuid() != 0:
            return
        baseline = {"friendlyName": "From platform", "iconUrl": None, "description": None}
        async with ClientSession(connector=UnixConnector(path)) as client:
            async with client.post("http://localhost/v1/internal/instance-profiles/batch", json={
                "instanceIdentifies": ["alpha", "bravo"],
                "baselines": {"alpha": baseline, "bravo": baseline},
            }) as reply:
                self.assertEqual(reply.status, 200)
                self.assertEqual((await reply.json())["result"]["alpha"]["friendlyName"], "From platform")
            async with client.get("http://localhost/v1/internal/profile-sync/pending") as reply:
                self.assertEqual((await reply.json())["result"], [])

    @unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() == 0, "requires trusted root directories")
    async def test_reconcile_recreates_socket_and_ignores_links(self):
        profiles = self.root / "p"
        profiles.mkdir(mode=0o750)
        alpha = profiles / "alpha"
        alpha.mkdir(mode=0o771)
        (profiles / "bravo").symlink_to(alpha)
        binding = ScopedProfileSockets(lambda: self.store, profiles)
        self.addAsyncCleanup(self.retire, binding, alpha)
        await binding.reconcile()
        endpoint = alpha / "profile.sock"
        self.assertTrue(endpoint.is_socket())
        self.assertEqual(endpoint.stat().st_mode & 0o777, 0o666)
        self.assertNotIn(profiles / "bravo", binding.listeners)
        _, runner = binding.listeners.pop(alpha)
        await runner.cleanup()
        await binding.reconcile()
        with patch("agent_manage.instance_profile_cli._SOCKET", str(endpoint)), patch("agent_manage.cli.print_json"):
            self.assertNotEqual(await asyncio.to_thread(main, ["instance-profile", "update", "--friendly-name", "Studio"]), 0)
            self.store.seed("alpha", {"friendlyName": None, "iconUrl": None, "description": None})
            self.assertEqual(await asyncio.to_thread(main, ["instance-profile", "update", "--name", "Studio"]), 0)
        self.assertEqual(self.store.get("alpha")["friendlyName"], "Studio")
        self.assertIsNone(self.store.get("bravo"))

    @staticmethod
    async def retire(binding, alpha):
        if alpha.exists():
            alpha.rename(alpha.with_name(".retired"))
        await binding.reconcile()
