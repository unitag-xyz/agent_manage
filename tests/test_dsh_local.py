import json
import os
import tempfile
import hashlib
import socket
import subprocess
import sys
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from agent_manage.adapters.execution import LocalOptions
from agent_manage.adapters.registry import resolve_engine
from agent_manage.core.errors import APIError


class DshLocalTests(unittest.TestCase):
    def test_image_routing_accepts_only_a_known_environment_and_canonical_shop(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1.client import image_policy
        select = lambda s: image_policy({"model":{"baseUrl":s}})
        p=select("https://unitag.dola.fi/aigateway/shop/v1")
        self.assertEqual(p["default"],"https://unitag.dola.fi/aigateway/v1")
        self.assertEqual(p["catalog"],"https://unitag.dola.fi/aigateway/api/frontend/aimodels/byProvider/shop")
        for url in ("https://example.org/aigateway/shop/v1","https://unitag.dola.fi/aigateway/..%2Fother/v1"):
            self.assertIsNone(select(url))

    def test_installed_skill_targets_manifest_workspace_or_shared_directory(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1.execution import Local
        from agent_manage.models import AddSkillRequest
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "sample"
            source.mkdir()
            (source / "SKILL.md").write_text("example")
            ws = root / "agents/demo/workspace"
            ws.mkdir(parents=True)
            state = {"schemaVersion":1, "dshVersion":"0.2.2-rc.1","runtimeFamily":"dsh","agents":{
                "demo":{"agentIdentify":"demo","presetId":"unitag-demo","workspace":"agents/demo/workspace","persona":""}}}
            (root/"installation.json").write_text(json.dumps(state))
            (root/"installation.json").chmod(0o600)
            local = Local(False,root)
            for target, directory in (({"agent_name":"demo"},ws),({"common":True},root)):
                request = AddSkillRequest(skill_dir=str(source),**target)
                self.assertTrue(local.operation("add_skill")(request)["ok"])
                self.assertEqual((directory/"skills/sample/SKILL.md").read_text(),"example")
                with self.assertRaises(FileExistsError):
                    local.add_skill(request)
            with self.assertRaises(APIError):
                local.add_skill(AddSkillRequest(agent_name="unknown",skill_dir=str(source)))

    @unittest.skipUnless(Path("/opt/unitag-dsh/agent_manage/dsh_installation.py").exists(), "requires pinned Host installer")
    def test_preinstalled_libraries_retain_manifest_and_unknown_checks_fail_before_registration(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1 import execution
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "archive.zip"
            for binary, extra, good in (("node", {}, True), ("not-installed-fixture", {}, False),
                                        ("node", {"verifyCommand":"false"}, False)):
                agent = "demo" if good else "reject"
                manifest = json.dumps({"id":agent, "requiredLibraries":[{"bin":binary, **extra}]})
                with zipfile.ZipFile(archive, "w") as z:
                    z.writestr("template.yaml", manifest)
                digest = hashlib.sha256(archive.read_bytes()).hexdigest()
                cmd = [sys.executable, "-I", str(Path(execution.__file__).with_name("install_host.py")),
                       tmp, "create-instance" if good else "add-agent", agent, agent, str(archive), digest, agent]
                result = json.loads(subprocess.check_output(cmd))
                if good:
                    self.assertIn("result",result)
                    self.assertEqual((root/"agents/demo/workspace/template.yaml").read_text(),manifest)
                else:
                    self.assertEqual(result["error"],"DSH_CAPABILITY_UNSUPPORTED")
                    self.assertFalse((root/"agents/reject").exists())

    @unittest.skipUnless(Path("/opt/unitag-dsh/agent_manage/dsh_installation.py").exists(), "requires pinned Host installer")
    def test_managed_hooks_stage_but_do_not_execute_and_replay_same_handoff(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1 import execution
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "archive.zip"
            marker = root / "ran"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("pkg/template.yaml", '{"id":"demo","hasWebsite":true}')
                z.writestr("pkg/install.sh", "touch " + str(marker))
                z.writestr("pkg/start.sh", "exit 0")
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            cmd = [sys.executable, "-I", str(Path(execution.__file__).with_name("install_host.py")),
                   tmp, "create-instance", "demo", "demo", str(archive), digest, "order-1"]
            env = {**os.environ, "UNITAG_HOST_INSTALL_HANDOFF":"1", "UNITAG_DSH_INSTALL_INSTANCE":"one",
                   "UNITAG_DSH_INSTALL_GENERATION":"a"*64}
            run = lambda: json.loads(subprocess.check_output(cmd, env=env))["result"]
            expected = [{"agent_name":"demo","inputs":["install.sh"],"publicPath":"/demo/","state":"awaitingHost"}]
            self.assertEqual(run()["installationHandoff"], expected)
            self.assertEqual(run()["installationHandoff"], expected)
            self.assertFalse(marker.exists())
            self.assertEqual((root / "agents/demo/workspace/install.sh").read_text(), "touch " + str(marker))
            (root / "agents/demo/workspace/install.sh").write_text("modified")
            self.assertEqual(json.loads(subprocess.check_output(cmd, env=env))["error"], "DSH_WORKSPACE_CONFLICT")

    def test_url_requires_digest_and_broker_cannot_bypass_host_staging(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1.execution import Local
        cli = Local(True)
        with self.assertRaises(ValueError):
            cli._install("add-agent", "x", "x", url="https://example.org/a.zip")
        self.assertTrue(cli._install("add-agent", "x", "x", url="https://example.org/a.zip", digest="a"*64)["dry_run"])
        with patch.dict(os.environ, {"UNITAG_DSH_OPERATION_ID": "order"}), self.assertRaises(ValueError):
            cli._install("add-agent", "x", "x", url="https://example.org/a.zip", digest="a"*64)

    @unittest.skipUnless(Path("/opt/unitag-dsh/agent_manage/dsh_installation.py").exists(), "requires pinned Host installer")
    def test_failed_addon_retry_repair_refresh_and_conflict_preserve_user_data(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1 import execution
        helper = Path(execution.__file__).with_name("install_host.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "source.zip"

            def package(content, invalid=False):
                with zipfile.ZipFile(archive, "w") as z:
                    z.writestr("template.yaml", '{"version":"1"}')
                    z.writestr("SOUL.md", content)
                    if invalid:
                        z.writestr("install.md", "unsupported")

            def install(mode, name, op, digest=None):
                digest = digest or hashlib.sha256(archive.read_bytes()).hexdigest()
                return json.loads(subprocess.check_output([sys.executable, "-I", str(helper), tmp, mode,
                                                           name, name, str(archive), digest, op]))
            package("original")
            self.assertIn("result", install("create-instance", "first", "one"))
            package("reject", True)
            self.assertIn("error", install("add-agent", "second", "two"))
            self.assertFalse((root / "agents/second").exists())
            package("new")
            self.assertIn("result", install("reinstall-agent", "second", "three"))
            self.assertTrue(install("reinstall-agent", "second", "three")["result"]["replayed"])
            ws = root / "agents/second/workspace"
            (ws / "user.txt").write_text("private")
            (ws / "SOUL.md").unlink()
            self.assertIn("result", install("reinstall-agent", "second", "four"))
            self.assertEqual((ws / "SOUL.md").read_text(), "new")
            package("upgrade")
            self.assertEqual(install("refresh-agent", "second", "bad", "1"*64)["error"], "DSH_ARCHIVE_MISMATCH")
            self.assertIn("result", install("refresh-agent", "second", "five"))
            (ws / "SOUL.md").write_text("user-edited")
            package("conflicting")
            self.assertEqual(install("refresh-agent", "second", "six")["error"], "DSH_WORKSPACE_CONFLICT")
            self.assertEqual((ws / "SOUL.md").read_text(), "user-edited")
            self.assertEqual((ws / "user.txt").read_text(), "private")
            self.assertEqual((root / "agents/first/workspace/SOUL.md").read_text(), "original")

    def test_original_names_select_versioned_local_port(self):
        with patch("agent_manage.adapters.dsh.factory.installed_version", return_value="0.2.2-rc.1"):
            cli = resolve_engine("dsh").open_local(LocalOptions("add-agent", None, None, True, None, None))
            for operation in ("create_instance", "configure_instance", "add_agent", "reinstall_agent", "list_agents"):
                self.assertTrue(callable(cli.operation(operation)))
            with self.assertRaises(APIError):
                cli.operation("get_current_gateway_token")
        with patch("agent_manage.adapters.dsh.factory.installed_version", return_value="0.3"):
            with self.assertRaises(APIError):
                resolve_engine("dsh").open_local(LocalOptions("add-agent", None, None, False, None, None))

    @unittest.skipUnless(hasattr(socket, "AF_UNIX") and os.name == "posix", "requires Unix sockets")
    def test_update_model_replaces_the_list_and_reports_when_chat_uses_it(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1.execution import Local
        route = "https://api.dola.io/aigateway/shop/v1"
        old = {"id": "gone", "baseUrl": route, "api": "openai-completions", "maxTokens": 1024, "alternatives": [
            {"id": "kept", "contextWindow": 4096, "vision": True, "reasoningEfforts": {"low": "low"}}, {"id": "dropped"}]}

        def catalog(*rows, base=route):
            return {"content": {"models": {"providers": {"p": {
                "api": "openai-completions", "baseUrl": base, "models": list(rows)}}}}}

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cli = Local(False, root)
            cli.relays = root / "relays"
            with self.assertRaises(APIError):
                cli.operation("update_model_catalog")()
            settings = {"key": "test-only", "model": old, "installedRoster": True, "publicBaseUrl": "https://x.invalid"}

            def reset():
                cli.policy.write_text(json.dumps(settings))
                cli.policy.chmod(0o600)

            def update(payload, reply=None, manager=cli):
                """Answer like a running relay; None means there is none, b"" an older release."""
                reset()
                server = None
                if reply is not None:
                    cli.relays.mkdir(mode=0o700, exist_ok=True)
                    path = cli.relays / ("a" * 64 + ".sock")
                    path.unlink(missing_ok=True)
                    server = socket.socket(socket.AF_UNIX)
                    server.bind(str(path))
                    server.listen()
                    asked = []

                    def serve():
                        peer, _ = server.accept()
                        with peer, peer.makefile("rb") as stream:
                            asked.append((json.loads(stream.readline()), json.loads(cli.policy.read_text())))
                            peer.sendall(reply)
                    thread = threading.Thread(target=serve, daemon=True)
                    thread.start()
                with patch("agent_manage.adapters.dsh.v0_2_2_rc1.execution.fetch_catalog", return_value=payload):
                    try:
                        return manager.update_model_catalog()
                    finally:
                        if server:
                            thread.join(5)
                            server.close()
                            [(hello, seen)] = asked
                            self.assertEqual(hello, {"mode": "models.refresh", "generation": "a" * 64})
                            self.assertNotEqual(seen, settings)

            new = catalog({"id": "z-new", "contextWindow": 8192, "input": ["text"]}, {"id": "kept"},
                          {"id": "vendor/deepseek-v4-pro"})
            result = update(new)
            self.assertNotIn("test-only", json.dumps(result))
            self.assertEqual((result["current_model_before"], result["current_model_after"], result["applied"]),
                             ("unipay-fun/gone", "p/vendor/deepseek-v4-pro", "next_use"))
            self.assertEqual(result["supported_model_refs"], ["p/vendor/deepseek-v4-pro", "p/kept", "p/z-new"])
            self.assertEqual((result["added"], result["removed"]),
                             (["p/vendor/deepseek-v4-pro", "p/z-new"], ["unipay-fun/dropped", "unipay-fun/gone"]))
            self.assertFalse(result["restart_required"])
            stored = json.loads(cli.policy.read_text())
            self.assertEqual(cli.policy.stat().st_mode & 0o077, 0)
            self.assertEqual({k: v for k, v in stored.items() if k != "model"},
                             {**{k: v for k, v in settings.items() if k != "model"}, "provisionedModel": "gone"})
            self.assertEqual(stored["model"], {
                "id": "vendor/deepseek-v4-pro", "baseUrl": route, "api": "openai-completions", "maxTokens": 1024,
                "alternatives": [old["alternatives"][0], {"id": "z-new", "contextWindow": 8192, "vision": False}]})
            for reply, applied in ((b'{"state":"applied"}\n', "now"), (b'{"state":"busy"}\n', "when_idle"),
                                   (b'{"state":"exited"}\n', "restart_required"), (b"", "restart_required")):
                result = update(new, reply)
                self.assertEqual((result["applied"], result["restart_required"]),
                                 (applied, applied == "restart_required"))
                self.assertEqual(json.loads(cli.policy.read_text()), stored)
            with self.assertRaises(APIError):
                update(new, b'{"state":"failed"}\n')
            self.assertEqual(json.loads(cli.policy.read_text()), settings)
            # Neither does a relay that cannot be asked at all.
            with patch("agent_manage.adapters.dsh.v0_2_2_rc1.execution.refresh_running_chat",
                       side_effect=PermissionError("denied")), self.assertRaises(PermissionError):
                update(new)
            self.assertEqual(json.loads(cli.policy.read_text()), settings)
            # An unusable catalog, or one with only gateway-wide rows, never empties an instance.
            for payload in (None, catalog(), catalog({"id": "kept"}, base="https://api.dola.io/aigateway/v1")):
                with self.assertRaises(APIError):
                    update(payload)
                self.assertEqual(json.loads(cli.policy.read_text()), settings)
            self.assertTrue(update(new, manager=Local(True, root))["dry_run"])
            self.assertEqual(json.loads(cli.policy.read_text()), settings)

    @unittest.skipUnless(os.name == "posix", "requires POSIX file locks")
    def test_provisioning_can_repeat_after_update_model_replaced_the_default(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1 import execution
        from agent_manage.models import CreateInstanceRequest

        def catalog(*ids):
            return {"content": {"models": {"providers": {"p": {
                "api": "openai-completions", "baseUrl": "https://unitag.dola.fi/aigateway/shop/v1",
                "models": [{"id": i} for i in ids]}}}}}

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"UNITAG_DSH_MODEL_ID": "first"}):
            cli = execution.Local(False, Path(folder))
            cli.relays = Path(folder) / "relays"

            def request(**changes):
                return CreateInstanceRequest(**{**dict(
                    template_name="", model_key="test-only", model_env="test", ai_shop="shop",
                    base_url="https://example.invalid/", workspace_root=cli.default_workspace()), **changes})

            def refresh(*ids):
                with patch.object(execution, "fetch_catalog", return_value=catalog(*ids)):
                    return cli.update_model_catalog()["current_model_after"]

            with patch.object(execution, "discover_policy", side_effect=lambda primary, url: primary):
                cli.configure_instance(request())
            for current in ("second", "third"):
                self.assertEqual(refresh(current), "p/" + current)
                # The Host repeats the id it first provisioned; the refreshed list stays.
                for repeat in (request(), request(model="first"), request(model=current)):
                    cli.configure_instance(repeat)
                    self.assertEqual(json.loads(cli.policy.read_text())["model"]["id"], current)
            for changed in (request(model="other"), request(model_key="another"), request(ai_shop="elsewhere")):
                with self.assertRaises(APIError) as raised:
                    cli.configure_instance(changed)
                self.assertEqual(raised.exception.code, "CONFLICT")
            self.assertEqual(json.loads(cli.policy.read_text())["model"]["id"], "third")

    def test_model_settings_are_private_and_public_url_is_not_a_provider(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1.execution import Local
        from agent_manage.models import CreateInstanceRequest
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"UNITAG_DSH_MODEL_ID":"flash"}):
            root = Path(folder)
            cli = Local(False, root)
            req = CreateInstanceRequest(template_name="", model_key="test-only", model_env="test",
                                        ai_shop="shop", base_url="https://example.invalid/",
                                        workspace_root=cli.default_workspace())
            with patch("agent_manage.adapters.dsh.v0_2_2_rc1.execution.discover_policy",
                       side_effect=lambda primary, url: {**primary, "alternatives":[{"id":"other"}]}) as fetch:
                self.assertNotIn("test-only", json.dumps(cli.configure_instance(req)))
            self.assertEqual(fetch.call_args.args[1], "https://unitag.dola.fi/aigateway/api/frontend/aimodels/byProvider/shop")
            with patch("agent_manage.adapters.dsh.v0_2_2_rc1.execution.discover_labels",
                       return_value=({"flash":"Flash V4"}, {"flash":"deepseek"})):
                listed = cli.get_supported_models()
                self.assertEqual(cli.get_current_model()["current_model"], "deepseek/flash")
            self.assertEqual(listed["current_model"], "deepseek/flash")
            self.assertEqual(listed["supported_model_refs"], ["deepseek/flash","unipay-fun/other"])
            self.assertEqual([(m["id"], m["model_ref"]) for m in listed["models"]],
                             [("flash","deepseek/flash"),("other","unipay-fun/other")])
            self.assertEqual([m["name"] for m in listed["models"]], ["Flash V4","other"])
            policy = json.loads(cli.policy.read_text())
            index = root / "workspace/public/index.html"
            self.assertIn("https://example.invalid/",index.read_text())
            index.write_text("existing portfolio")
            with patch("agent_manage.adapters.dsh.v0_2_2_rc1.execution.discover_policy",side_effect=AssertionError("retry must not reconfigure")):
                cli.configure_instance(req)
            self.assertEqual(index.read_text(),"existing portfolio")
            self.assertEqual(policy["model"]["baseUrl"], "https://unitag.dola.fi/aigateway/shop/v1")
            self.assertEqual(cli.policy.stat().st_mode & 0o077, 0)
            self.assertEqual(json.loads(cli.policy.read_text())["model"]["id"], "flash")
