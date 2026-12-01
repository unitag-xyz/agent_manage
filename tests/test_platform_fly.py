import hashlib
import tempfile
import unittest
from pathlib import Path

from agent_manage.adapters.openclaw.platform_host import OpenClawPlatformLocal
from agent_manage.platform_fly import profile
from agent_manage.server import build_service, create_app


ENV = {
    "ContainerGateway__InstanceIdentify": "fly-test",
    "FLY_MACHINE_ID": "1234567890abcd",
    "UNITAG_AGENT_MANAGER_CONTROL_UI_ORIGIN": "https://fly-test.agent.example",
    "UNITAG_FLY_LAYOUT_VERSION": "3",
}


class FlyPlatformTests(unittest.IsolatedAsyncioTestCase):
    def test_profile_binds_machine_and_instance(self):
        selected = profile(ENV)
        self.assertEqual(selected["bindingId"],
                         hashlib.sha256(b"fly-chat-v1\nfly-test\n1234567890abcd").hexdigest())
        self.assertNotEqual(selected["bindingId"], profile({**ENV, "FLY_MACHINE_ID": "2234567890abcd"})["bindingId"])
        for key, value in (("UNITAG_FLY_LAYOUT_VERSION", "2"),
                           ("FLY_MACHINE_ID", "not-a-machine"),
                           ("UNITAG_AGENT_MANAGER_CONTROL_UI_ORIGIN", "https://fly-other.agent.example"),
                           ("UNITAG_AGENT_MANAGER_CONTROL_UI_ORIGIN", "https://fly-test.agent.example/")):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                profile({**ENV, key: value})

    def test_uses_fixed_loopback_and_local_config_without_host_relay(self):
        selected = profile(ENV)
        host = OpenClawPlatformLocal(selected, Path("/home/node"), None)
        registration = host.registration()
        self.assertEqual(registration["gatewayUrl"], "ws://127.0.0.1:18789")
        self.assertEqual(registration["configPath"], str(Path("/home/node/.openclaw/openclaw.json")))
        self.assertTrue(registration["hostBinding"]["instanceChat"])
        self.assertFalse(host.has_private_relay)

    async def test_only_platform_routes_are_exposed(self):
        with tempfile.TemporaryDirectory() as root:
            service = build_service({"stateDirectory": root})
            try:
                app = create_app(service, object(), {"version": "test"}, platform_only=True)
                self.assertEqual({route.resource.canonical for route in app.router.routes()},
                                 {"/v1/platform/ws", "/v1/platform/readiness", "/v1/platform/release"})
            finally:
                await service.close()
