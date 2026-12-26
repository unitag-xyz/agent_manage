import asyncio
import unittest
import io
import json
import os
import socket
import tempfile
from http.client import IncompleteRead
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, patch
from agent_manage.adapters.dsh.platform_host import DshPlatformHost
from agent_manage.core.errors import APIError

from agent_manage.adapters.dsh.v0_2_2_rc1.catalog import (
    catalog_names, catalog_policy, catalog_providers, discover_policy, display_names)


class CatalogPolicyTest(unittest.TestCase):
    def test_shop_directory_supplies_only_windows_for_configured_models(self):
        for origin, provider_origin in (("https://unitag.dola.fi", "https://unitag.dola.fi"),
                                        ("https://api.dola.io", "https://api.unitag.xyz")):
            url = origin + "/aigateway/api/frontend/aimodels/byProvider/shop"
            primary = dict(id="flash", api="openai-completions", baseUrl=origin + "/aigateway/shop/v1")
            rows = [{"id":"flash", "contextWindow":1000000, "maxTokens":128000},
                    {"id":"other", "contextWindow":1050000}, {"id":"not-permitted","contextWindow":4096}]
            provider = dict(api=primary["api"], baseUrl=provider_origin + "/aigateway/v1", models=rows)
            payload = {"content":{"models":{"providers":{"deepseek":provider}}}}
            def lookup(p, **kwargs):
                with patch(discover_policy.__module__ + ".urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
                    return discover_policy(p, url, **kwargs)
            self.assertEqual(lookup(primary), {**primary,"contextWindow":1000000})
            legacy = {**primary, "maxTokens":256, "alternatives":[{"id":"other","vision":True},{"id":"manual","contextWindow":8192}]}
            self.assertEqual(lookup(legacy, windows_only=True), {**legacy,"contextWindow":1000000,"alternatives":[
                {"id":"other","vision":True,"contextWindow":1050000},{"id":"manual","contextWindow":8192}]})
            self.assertNotIn("contextWindow",legacy)
            provider["baseUrl"] = "https://elsewhere.invalid/aigateway/v1"
            self.assertEqual(lookup(primary),primary)

    def test_global_shop_alias_supplies_models_without_changing_the_credential_route(self):
        def catalog(url, ids):
            return {"content":{"models":{"providers":{"p":{"api":"openai-completions","baseUrl":url,
                "models":[{"id":i,"name":i.upper(),"contextWindow":400000} for i in ids]}}}}}
        alias = "https://api.unitag.xyz/aigateway/%s/v1"
        primary = dict(id="flash", api="openai-completions", baseUrl="https://api.dola.io/aigateway/shop/v1")
        policy = catalog_policy(primary, catalog(alias % "shop", ["flash","other"]))
        self.assertEqual(policy, {**primary, "contextWindow":400000, "alternatives":[{"id":"other","contextWindow":400000}]})
        self.assertNotIn("unitag.xyz", json.dumps(policy))
        # Another shop, or the alias seen from another environment, is still a foreign route.
        self.assertEqual(primary, catalog_policy(primary, catalog(alias % "elsewhere", ["flash","other"])))
        test = {**primary, "baseUrl":"https://unitag.dola.fi/aigateway/shop/v1"}
        self.assertEqual(test, catalog_policy(test, catalog(alias % "shop", ["flash","other"])))

    def test_names_come_from_the_shop_and_conflicts_stay_unknown(self):
        base = "https://unitag.dola.fi/aigateway"
        primary = dict(id="flash", api="openai-completions", baseUrl=base + "/shop/v1")
        def provider(url, rows):
            return {"api":primary["api"],"baseUrl":url,"models":[{"id":i,"name":n} for i, n in rows]}
        payload = {"content":{"models":{"providers":{
            "shop":provider(base + "/shop/v1", [("flash"," Flash  V4 "),("amb","A"),("amb","B"),("blank"," "),("bad",7)]),
            "wide":provider(base + "/v1", [("flash","Old Flash"),("wide","Wide")]),
            "foreign":provider("https://elsewhere.invalid/v1", [("foreign","Foreign")])}}}}
        self.assertEqual(catalog_names(primary, payload), {"flash":"Flash V4","wide":"Wide"})
        for broken in (None, [], {"typeCode":1003, **payload}):
            self.assertEqual(catalog_names(primary, broken), {})

    def test_both_engines_publish_the_same_model_references(self):
        """One shop catalog, one contract: provider/model with the catalog's provider key."""
        from agent_manage.adapters.dsh.relay_link import checked_model, public_model
        from agent_manage.adapters.dsh.v0_2_2_rc1.adapter import DshAdapter
        from agent_manage.adapters.openclaw.orchestrator import InstanceManagerV2
        from agent_manage.adapters.openclaw.runtime import OpenClawRuntime

        base = "https://unitag.dola.fi/aigateway/shop/v1"
        payload = {"providers": {name: {"api": "openai-completions", "baseUrl": base, "models": [
            {"id": i, "name": i.upper(), "input": ["text"]} for i in ids]} for name, ids in {
            "deepseek": ["deepseek-v4-flash", "deepseek-v4-pro"], "dolaio": ["dolaio/gpt-5.4"], "google": ["gemini-3"]}.items()}}
        primary = {"id": "deepseek-v4-flash", "api": "openai-completions", "baseUrl": base}
        content = {"content": {"models": payload}}

        manager = InstanceManagerV2(SimpleNamespace(openclaw_bin="openclaw", dry_run=True))
        entries = manager._normalize_provider_catalog_models(models_config=payload, source_url="")["models"]
        gateway = SimpleNamespace(call=AsyncMock(return_value={"models": [
            {"id": e["id"], "provider": e["provider"], "name": e["definition"]["name"]} for e in entries]}))
        openclaw = asyncio.run(OpenClawRuntime.configured_thread_models(SimpleNamespace(
            gateway=gateway, model_reference=OpenClawRuntime.model_reference)))

        dsh = object.__new__(DshAdapter)
        dsh.set_models(checked_model(public_model(catalog_policy(primary, content), catalog_providers(primary, content))))
        dsh.client = SimpleNamespace(model_names=AsyncMock(return_value=catalog_names(primary, content)))
        listed = asyncio.run(dsh.selection({"id": "t", "data": {}}, "threads.models.list"))
        self.assertEqual({i["modelId"]: i["name"] for i in listed["items"]},
                         {k: v["name"] for k, v in openclaw.items()})
        self.assertEqual({e["model_ref"] for e in entries}, set(openclaw))
        self.assertEqual(listed["modelId"], "deepseek/deepseek-v4-flash")
        self.assertIn("dolaio/gpt-5.4", openclaw)
        thinking = asyncio.run(dsh.selection({"id": "t", "data": {}}, "threads.thinking.get"))
        self.assertEqual(thinking["modelId"], listed["modelId"])
        # Every published reference, the catalog id and the reference shown before a provider was known.
        for value, native in (("deepseek/deepseek-v4-pro", "deepseek-v4-pro"), ("deepseek-v4-pro", "deepseek-v4-pro"),
                              ("unipay-fun/deepseek-v4-pro", "deepseek-v4-pro"), ("dolaio/gpt-5.4", "dolaio/gpt-5.4"),
                              (None, None)):
            self.assertEqual(dsh.native_model(value), native)
        for value in ("google/deepseek-v4-pro", "deepseek-v4-pr/deepseek-v4-pro", "", 7):
            with self.assertRaises(APIError):
                dsh.native_model(value)

    def test_providers_prefer_the_shop_rows(self):
        base = "https://unitag.dola.fi/aigateway"
        primary = dict(id="flash", api="openai-completions", baseUrl=base + "/shop/v1")
        def provider(url, *ids):
            return {"api":primary["api"],"baseUrl":url,"models":[{"id":i} for i in ids]}
        payload = {"content":{"models":{"providers":{
            "wide":provider(base + "/v1", "flash", "extra"), " own ":provider(base + "/shop/v1", "flash", "twice"),
            "later":provider(base + "/shop/v1", "twice"), "":provider(base + "/shop/v1", "blank")}}}}
        self.assertEqual(catalog_providers(primary, payload), {"flash":"own","twice":"own","extra":"wide"})
        # Two providers of one id do not remove it from the list.
        self.assertIn("twice", [m["id"] for m in catalog_policy(primary, payload)["alternatives"]])
        self.assertEqual(catalog_providers(primary, None), {})

    def test_only_shared_or_missing_names_expose_the_id(self):
        names = {"gpt":"GPT","dolaio/gpt":"GPT","flash":"Flash"}
        self.assertEqual(display_names(["gpt","dolaio/gpt","flash","raw"], names),
                         {"gpt":"GPT (gpt)","dolaio/gpt":"GPT (dolaio/gpt)","flash":"Flash","raw":"raw"})

    def test_windows_are_validated_per_model_with_conflicts_left_unknown(self):
        primary = dict(id="flash", api="openai-completions", baseUrl="https://example.org/v1")
        rows = [{"id":"flash","contextWindow":1000000},{"id":"alt","contextWindow":400000},
                {"id":"bad","contextWindow":True},{"id":"negative","contextWindow":-1},
                {"id":"amb","contextWindow":1000000},{"id":"amb","contextWindow":400000}]
        result = catalog_policy(primary, {"content":{"models":{"providers":{"p":{**primary,"models":rows}}}}})
        self.assertEqual(result["contextWindow"],1000000)
        alts = {m["id"]:m.get("contextWindow") for m in result["alternatives"]}
        self.assertEqual(alts.get("alt"),400000)
        self.assertTrue(all(alts.get(k) is None for k in ("bad","negative","amb")))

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
                {"id":"gpt-image-2"}] + [{"id":f"z{i:03d}"} for i in range(520)]
        payload = {"content":{"models":{"providers":{"shop":{**primary, "models":rows}}}}}
        self.assertEqual([m["id"] for m in catalog_policy(primary,payload)["alternatives"]],
                         [f"z{i:03d}" for i in range(511)])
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


class LegacyBootWindowTest(unittest.IsolatedAsyncioTestCase):
    async def test_boot_enriches_only_installed_shop_profiles_with_missing_windows(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1.client import boot_model, image_policy

        p = dict(id="flash", api="openai-completions", baseUrl="https://unitag.dola.fi/aigateway/shop/v1")
        cfg = {"installedRoster":True,"model":p,"key":"not-for-catalog"}
        expected = {**p, "contextWindow":1000000}
        with patch(boot_model.__module__ + ".discover_policy", return_value=expected) as discover:
            route = image_policy(cfg)
            self.assertEqual(await boot_model(cfg, route), expected)
            discover.assert_called_once_with(p, route["catalog"], windows_only=True)
            self.assertIs(await boot_model(cfg, None), p)
            self.assertIs(await boot_model({**cfg,"installedRoster":False}, route), p)
            self.assertIs(await boot_model({**cfg,"model":expected}, route), expected)
            self.assertEqual(discover.call_count, 1)
        self.assertNotIn("contextWindow", cfg["model"])


class ModelNamesTest(unittest.IsolatedAsyncioTestCase):
    def native(self, base="https://unitag.dola.fi/aigateway/shop/v1"):
        from agent_manage.adapters.dsh.v0_2_2_rc1.client import Native

        return Native(None, {"model":{"id":"flash","api":"openai-completions","baseUrl":base}}, None, None)

    async def test_names_are_cached_and_survive_a_failed_refresh(self):
        native = self.native()
        with patch("agent_manage.adapters.dsh.v0_2_2_rc1.client.discover_labels",
                   side_effect=[({}, {}), ({"flash":"Flash"}, {}), ({}, {})]) as fetch:
            self.assertEqual(await native.model_names(), {})
            self.assertEqual(await native.model_names(), {})
            self.assertEqual(fetch.call_count, 1)
            native.names_expiry = 0
            self.assertEqual(await native.model_names(), {"flash":"Flash"})
            native.names_expiry = 0
            self.assertEqual(await native.model_names(), {"flash":"Flash"})
            await native.names_task
            self.assertEqual((fetch.call_count, native.names), (3, {"flash":"Flash"}))
            await native.close()

    async def test_providers_are_published_before_the_names_and_survive_a_failed_refresh(self):
        events = []
        async def event(frame):
            events.append(frame["model"].get("provider"))
        native = self.native()
        native.event, native.config = event, {**native.config, "installedRoster": True}
        with patch("agent_manage.adapters.dsh.v0_2_2_rc1.client.discover_labels",
                   side_effect=[({"flash":"Flash"}, {"flash":"deepseek"}), ({}, {}), ({"flash":"Flash"}, {"flash":"deepseek"})]):
            await native.model_names()
            self.assertEqual(events, ["deepseek"])
            for _ in range(2):
                native.names_expiry = 0
                await native.model_names()
                await native.names_task
        self.assertEqual((events, native.providers), (["deepseek"], {"flash":"deepseek"}))
        self.assertNotIn("provider", native.config["model"])
        await native.close()

    async def test_manual_provider_never_queries_a_catalog(self):
        with patch("agent_manage.adapters.dsh.v0_2_2_rc1.client.discover_labels") as fetch:
            self.assertEqual(await self.native("https://provider.example/v1").model_names(), {})
            fetch.assert_not_called()

    async def test_older_relay_falls_back_to_ids(self):
        from agent_manage.adapters.dsh.relay_link import RelayClient

        client = RelayClient(None, None, None)
        client.exchange = AsyncMock(side_effect=APIError("UNSUPPORTED", "Unknown native method"))
        self.assertEqual(await client.model_names(), {})

    async def test_thread_model_list_uses_names_but_selects_by_id(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1.adapter import DshAdapter

        adapter = SimpleNamespace(default="flash", models={"flash":[],"raw":[]},
                                  references={"flash":"deepseek/flash","raw":"unipay-fun/raw"},
                                  client=SimpleNamespace(model_names=AsyncMock(return_value={"flash":"Flash V4"})))
        adapter.chosen = lambda data: DshAdapter.chosen(adapter, data)
        result = await DshAdapter.selection(adapter, {"id":"t","data":{}}, "threads.models.list")
        self.assertEqual(result["modelId"], "deepseek/flash")
        self.assertEqual([(i["modelId"], i["name"]) for i in result["items"]], [("deepseek/flash","Flash V4"),("unipay-fun/raw","raw")])


class ModelReplacementTest(unittest.IsolatedAsyncioTestCase):
    """The worker process is faked; the replacement decisions are real."""

    async def asyncSetUp(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1 import client

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.policy = Path(temp.name) / "chat2.json"
        self.rejected, self.launches, self.events, self.busy = {"bad"}, [], [], False
        test = self

        class Native(client.Native):
            async def launch(self, *, recover=True):
                if self.proc is None:
                    test.launches.append(self.config["model"]["id"])
                    if test.launches[-1] in test.rejected:
                        raise APIError("NOT_READY", "rejected")
                    self.proc = object()

            async def stop(self):
                self.proc = None

            async def idle(self):
                return not test.busy

        async def event(frame):
            self.events.append(frame["model"]["id"])

        self.store("old")
        self.native = Native(SimpleNamespace(config_path=self.policy), json.loads(self.policy.read_text()), event, None)
        await self.native.start()
        self.addAsyncCleanup(self.native.close)

    def store(self, model):
        fresh = self.policy.with_suffix(".new")
        fresh.write_text(json.dumps({"key": "k", "installedRoster": True, "model": {
            "id": model, "baseUrl": "https://provider.example/v1", "api": "openai-completions"}}))
        fresh.replace(self.policy)

    async def test_a_rejected_list_is_never_reported_as_current(self):
        self.store("bad")
        for _ in range(2):
            self.assertEqual(await self.native.refresh_model(), "failed")
            self.assertEqual(self.native.config["model"]["id"], "old")
        self.assertEqual((self.launches, self.events), (["old"] + ["bad", "old"] * 2, []))
        # New connections do not restart the worker for the same list again.
        await self.native.start()
        self.assertIsNone(self.native.refresh_task)
        # It can be applied once whatever made it fail is gone.
        self.rejected.clear()
        self.assertEqual(await self.native.refresh_model(), "applied")
        self.assertEqual(await self.native.refresh_model(), "current")
        self.assertEqual(self.events, ["bad"])

    async def test_a_deferred_failure_is_reported_to_the_next_request(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1 import client

        self.busy = True
        self.store("bad")
        with patch.object(client, "REFRESH_POLL", .01), self.assertLogs(client.LOG, "WARNING"):
            self.assertEqual(await self.native.refresh_model(), "busy")
            self.busy = False
            await asyncio.wait_for(self.native.refresh_task, 5)
        self.assertEqual(self.native.config["model"]["id"], "old")
        self.assertEqual(await self.native.refresh_model(), "failed")
        # Asking again while busy schedules another attempt.
        self.busy = True
        self.rejected.clear()
        with patch.object(client, "REFRESH_POLL", .01):
            self.assertEqual(await self.native.refresh_model(), "busy")
            self.busy = False
            await asyncio.wait_for(self.native.refresh_task, 5)
        self.assertEqual((self.native.config["model"]["id"], self.events), ("bad", ["bad"]))


@unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "requires Unix peer credentials")
class RelayHandshakeTest(unittest.IsolatedAsyncioTestCase):
    async def test_manifest_is_the_first_frame_during_a_model_refresh(self):
        from agent_manage.adapters.dsh.relay import Relay

        starting, proceed = asyncio.Event(), asyncio.Event()

        async def start():
            starting.set()
            await proceed.wait()

        relay = object.__new__(Relay)
        relay.runtime, relay.generation, relay.peer_uid = "one", "a" * 64, os.getuid()
        relay.manifest = {"version": "0", "model": {"id": "old"}, "agents": {}}
        relay.link = relay.writer = None
        relay.native = SimpleNamespace(start=start)
        with tempfile.TemporaryDirectory() as folder:
            path = folder + "/dsh.sock"
            server = await asyncio.start_unix_server(relay.handle, path)

            async def connect():
                reader, writer = await asyncio.open_unix_connection(path)
                self.addCleanup(writer.close)
                writer.write(json.dumps({"mode": "connect", "runtime": "one", "generation": "a" * 64}).encode() + b"\n")
                return reader, writer

            async def frame(reader):
                return json.loads(await asyncio.wait_for(reader.readline(), 5))

            try:
                first, first_writer = await connect()
                await asyncio.wait_for(starting.wait(), 5)
                await relay.event({"event": "models.updated", "model": {"id": "new"}})
                # The connection is already reserved while its worker starts.
                second, _ = await connect()
                self.assertEqual(await asyncio.wait_for(second.readline(), 5), b"")
                proceed.set()
                self.assertEqual((await frame(first))["manifest"]["model"], {"id": "new"})
                await relay.event({"event": "models.updated", "model": {"id": "newer"}})
                self.assertEqual((await frame(first))["model"], {"id": "newer"})
                # The place is free again after a disconnect.
                first_writer.close()
                for _ in range(100):
                    if relay.link is None:
                        break
                    await asyncio.sleep(.02)
                third, _ = await connect()
                self.assertEqual((await frame(third))["manifest"]["model"], {"id": "newer"})
                # A worker lost during a later handshake still closes the link.
                relay.lost()
                self.assertEqual(await asyncio.wait_for(third.readline(), 5), b"")
            finally:
                server.close()


class CapabilityTest(unittest.TestCase):
    def capabilities(self, *, failed=False, roster=True):
        from agent_manage.adapters.dsh.v0_2_2_rc1.adapter import DshAdapter

        adapter = object.__new__(DshAdapter)
        adapter.runtime_id, adapter.version, adapter.installed_roster = "one", "0.2.2-rc.1", roster
        adapter.client = SimpleNamespace(failed=failed)
        adapter.context = SimpleNamespace(lifecycle="external")
        return adapter.capabilities()

    def test_report_matches_the_common_contract(self):
        from agent_manage import __version__

        result = self.capabilities()
        self.assertEqual((result["engineVersion"], result["adapterVersion"]), ("0.2.2-rc.1", __version__))
        self.assertEqual((result["validation"], result["testedVersions"]), ("native-tested", ["0.2.2-rc.1"]))
        self.assertEqual((result["maxHistoryLimit"], result["historyByteBudget"]), (200, 512000))
        self.assertEqual((result["segmentPrecondition"], result["nativeSegmentCAS"]), ("manager_serialized", False))
        self.assertEqual(result["methods"]["questions.answer"], {"support":"adapted","readiness":"ready"})
        for absent in ("models.list", "threads.delete", "usage.cost", "channels.list"):
            self.assertEqual(result["methods"][absent], {"support":"unsupported","readiness":"unavailable"})

    def test_byte_budget_is_the_native_worker_limit(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1 import adapter

        worker = Path(adapter.__file__).with_name("worker.mjs").read_text(encoding="utf-8")
        self.assertIn(f"bytes > {adapter.HISTORY_BYTE_BUDGET}", worker)

    def test_exited_worker_is_not_reported_ready(self):
        for roster, sidebar in ((True, "not_connected"), (False, "ready")):
            methods = self.capabilities(failed=True, roster=roster)["methods"]
            for name in ("runs.create", "messages.list", "threads.models.list"):
                self.assertEqual(methods[name], {"support":"adapted","readiness":"not_connected"})
            self.assertEqual(methods["chat.sidebar"]["readiness"], sidebar)
            for name in ("runs.get", "operations.lookup", "capabilities.get"):
                self.assertEqual(methods[name]["readiness"], "ready")
            self.assertEqual(methods["threads.delete"]["readiness"], "unavailable")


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
