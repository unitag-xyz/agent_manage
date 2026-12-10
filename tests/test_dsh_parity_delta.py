import unittest
import io
import json
from http.client import IncompleteRead
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, patch
from agent_manage.adapters.dsh.platform_host import DshPlatformHost
from agent_manage.core.errors import APIError

from agent_manage.adapters.dsh.v0_2_2_rc1.catalog import catalog_policy, discover_policy


class CatalogPolicyTest(unittest.TestCase):
    def test_only_same_route_chat_models_become_available(self):
        base = "https://gateway.example/shop/v1"
        primary = {"id": "flash", "baseUrl": base, "api": "openai-completions"}
        def provider(url, models):
            return {"baseUrl": url, "api": "openai-completions", "models": models}
        providers = {"same": provider(base + "/", [
            {"id": "flash", "input": ["text"]}, {"id": "vision", "input": ["text", "image"]},
            {"id": "embed", "modelCategory": "embedding"}, {"id": "unknown"},
        ]), "elsewhere": provider("https://different.example/v1", [{"id": "foreign"}])}
        policy = catalog_policy(primary, {"content": {"models": {"providers": providers}}})
        self.assertEqual("flash", policy["id"])
        self.assertEqual(base, policy["baseUrl"])
        models = {m["id"]: m for m in policy["alternatives"]}
        self.assertEqual({"vision", "unknown"}, set(models))
        self.assertIs(models["vision"]["vision"], True)
        self.assertNotIn("vision", models["unknown"])
        self.assertNotIn("alternatives", primary)

    def test_empty_malformed_or_ambiguous_data_preserves_default(self):
        p = {"id": "flash", "baseUrl": "https://gateway.example/v1", "api": "openai-completions"}
        for payload in (None, [], {"content": {}}, {"content": {"models": {"providers": []}}}):
            self.assertEqual(p, catalog_policy(p, payload))

    def test_budget_duplicate_and_non_chat_filter(self):
        primary = dict(id="main", baseUrl="https://example.org/v1", api="openai-completions")
        rows = [{"id":"dup", "input":["image"]}, {"id":"dup", "input":["text"]},
                {"id":"gpt-image-2"}] + [{"id":f"z{i:02d}"} for i in range(70)]
        payload = {"content":{"models":{"providers":{"shop":{**primary, "models":rows}}}}}
        self.assertEqual([m["id"] for m in catalog_policy(primary,payload)["alternatives"]],
                         [f"z{i:02d}" for i in range(63)])
        self.assertEqual(primary,catalog_policy(primary,{**payload, "typeCode":1003}))

    def test_public_lookup_requires_no_key_and_fails_soft_on_network_errors(self):
        primary = dict(id="main", baseUrl="https://example.org/v1", api="openai-completions")
        url = "https://example.org/catalog/shop"
        payload = {"content":{"models":{"providers":{"shop":{**primary, "models":[{"id":"secondary"}]}}}}}
        with patch(discover_policy.__module__+".urlopen", return_value=io.BytesIO(json.dumps(payload).encode())) as fetch:
            self.assertEqual(discover_policy(primary,url)["alternatives"],[{"id":"secondary"}])
            request=fetch.call_args.args[0]
            self.assertEqual((request.full_url,dict(request.header_items())), (url,{"Accept":"application/json"}))
        for error in (TimeoutError(), IncompleteRead(b"abc")):
            with patch(discover_policy.__module__+".urlopen",side_effect=error):
                self.assertEqual(discover_policy(primary,url), primary)


class SidebarInstallationTest(unittest.TestCase):
    def resolve(self, live, signed):
        profile = {"instanceIdentify": "demo", "bindingId": "b"}
        if live:
            profile["installationSource"] = "installedRoster"
        else:
            profile["entryBindings"] = [dict(nativeAgentId="one", platformAgentIdentify="one-demo", installationId="installation-5")]
        host = DshPlatformHost(profile, Path("/tmp/m"), Path("/tmp/r"))
        adapter = SimpleNamespace(supported=True, installed_roster=True,
            agents={"opaque": ("one", {"templateIdentify": "one"}), "manual": ("local", {})})
        host.prepare(adapter, idle=False)
        return adapter.resolve_sidebar_installations(signed)

    def test_only_exact_trusted_installs_have_refresh_targets(self):
        valid = ("one", "one-demo", "installation-5")
        for live in (False, True):
            self.assertEqual({"opaque": "one-demo"}, self.resolve(live, [valid, ("local", "local-demo", "installation-2")]))
            for native, platform, key in [("one", "one-other", valid[2]), ("ghost", "ghost-demo", valid[2]), ("one", "one-demo", "bad")]:
                self.assertEqual({}, self.resolve(live, [(native, platform, key)]))
        self.assertEqual({}, self.resolve(False, [("one", "one-demo", "installation-4")]))


class HostDispatchTargetTest(unittest.IsolatedAsyncioTestCase):
    async def test_live_roster_requires_recorded_native_binding_and_generation(self):
        host = DshPlatformHost({"instanceIdentify":"demo","bindingId":"b","installationSource":"installedRoster"},
                               Path("/tmp/m"),Path("/tmp/r"))
        host.probe_shared_relay = AsyncMock()
        host.target = SimpleNamespace(manifest={"installedRoster":True,"agents":{"one":{"templateIdentify":"one"}}})
        row = {"instance_id":"demo","generation":"b","agent_binding":"one","native_agent_id":"one"}
        await host.verify_setup_target(row, "one", "one")
        for field,value in (("instance_id","other"),("generation","replaced"),("agent_binding","two"),("native_agent_id","two")):
            with self.assertRaises(APIError):
                await host.verify_setup_target({**row,field:value}, "one","one")
        host.target.manifest["agents"]["one"]["templateIdentify"]="other"
        with self.assertRaises(APIError):
            await host.verify_setup_target(row,"one","one")
