import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent_manage.adapters.dsh.platform_host import DshPlatformHost
from agent_manage.core.errors import APIError


class InstalledGrantTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_roster_requires_both_signed_entry_and_native_installation(self):
        host = DshPlatformHost({"instanceIdentify": "alpha", "bindingId": "a" * 64,
                                "installationSource": "installedRoster"}, Path("/view"), Path("/relay"))
        host.probe_shared_relay = AsyncMock()
        host.target = SimpleNamespace(manifest={"installedRoster": True, "agents": {"trial": {"templateIdentify": "trial"}}})
        grant = dict(instance_chat=True, native_agent_id="trial", agent_identify="trial-alpha", installation_id="installation-41")
        await host.verify_grant(SimpleNamespace(**grant))
        for change in ({"instance_chat": False}, {"agent_identify": "trial-beta"},
                       {"native_agent_id": "other"}, {"installation_id": ""}):
            with self.assertRaises(APIError):
                await host.verify_grant(SimpleNamespace(**(grant | change)))
        host.target.manifest["agents"]["trial"] = {"name": "trial"}
        with self.assertRaises(APIError):
            await host.verify_grant(SimpleNamespace(**grant))

    def test_no_implicit_fallback_from_broken_static_binding(self):
        base = {"instanceIdentify": "alpha", "bindingId": "a" * 64}
        for extra, relay in (({}, Path("/r")), ({"entryBindings": []}, Path("/r")),
                             ({"installationSource": "installedRoster", "entryBindings": []}, Path("/r")),
                             ({"installationSource": "installedRoster"}, None)):
            with self.assertRaises(ValueError):
                DshPlatformHost(base | extra, Path("/view"), relay)
