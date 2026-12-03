import json
import http.client
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from agent_manage.adapters.openclaw.orchestrator import InstanceManagerV2
from agent_manage.adapters.openclaw.local import LocalRunner
from agent_manage.adapters.openclaw.site_mount import assign, remove_managed_mount, render_mount, scoped_unmount
from test_refresh_management import RefreshRunner


class DeletionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = self.root / "data/demo"
        self.workspace.mkdir(parents=True)
        self.sessions = self.root / "agents/demo/sessions"
        self.sessions.mkdir(parents=True)
        (self.sessions / "turn.jsonl").write_text("history")
        self.other = self.root / "agents/other/sessions"
        self.other.mkdir(parents=True)
        (self.other / "turn.jsonl").write_text("other history")
        self.config_path = self.root / "openclaw.json"
        self.entry = {"id": "demo", "workspace": str(self.workspace)}
        self.config = {"agents": {"list": [{"id": "main"}, self.entry]}}
        self.config_path.write_text(json.dumps(self.config))
        self.receipt = self.root / "agent-manage/hooks/demo.json"
        self.receipt.parent.mkdir(parents=True)
        info = self.workspace.stat()
        self.receipt.write_text(json.dumps({"installation_id": "install-1", "setup_status": "complete",
                                           "workspace": str(self.workspace),
                                           "workspace_identity": [info.st_dev, info.st_ino]}))
        self.runner = RefreshRunner()
        self.manager = InstanceManagerV2(self.runner, config_path=str(self.config_path))
        self.addCleanup(patch.stopall)
        patch("agent_manage.adapters.openclaw.deletion.detect_version", return_value="2026.7.1").start()
        self.offline = patch("agent_manage.adapters.openclaw.deletion._offline").start()

    def _native_delete(self, args, **kwargs):
        self.assertEqual(args[1:], ["agents", "delete", "demo", "--force", "--json"])
        self.config["agents"]["list"].remove(self.entry)
        self.config_path.write_text(json.dumps(self.config))
        return {"agentId": "demo"}

    def test_delete_and_repeat_preserves_other_history(self):
        with patch.object(self.runner, "run_json", side_effect=self._native_delete, create=True) as native:
            self.assertEqual(self.manager.delete_agent(agent_name="demo", installation_id="install-1")["state"], "deleted")
            self.assertFalse(self.workspace.exists())
            self.assertFalse(self.sessions.exists())
            self.assertFalse(self.receipt.exists())
            self.assertEqual((self.other / "turn.jsonl").read_text(), "other history")
            self.assertEqual(self.manager.delete_agent(agent_name="demo", installation_id="install-1")["state"], "deleted")
            native.assert_called_once()

    def test_retries_after_native_registration_removed_with_files_remaining(self):
        def interrupted(args, **kwargs):
            self._native_delete(args, **kwargs)
            raise RuntimeError("lost native result")
        with patch.object(self.runner, "run_json", side_effect=interrupted, create=True) as native:
            with self.assertRaisesRegex(RuntimeError, "lost native result"):
                self.manager.delete_agent(agent_name="demo", installation_id="install-1")
            self.assertTrue(self.workspace.exists())
            self.assertEqual(self.manager.delete_agent(agent_name="demo", installation_id="install-1")["state"], "deleted")
            native.assert_called_once()

    def test_active_and_stale_requests_do_not_change_config_or_data(self):
        initial = self.config_path.read_bytes()
        self.offline.side_effect = ValueError("Gateway still active")
        with patch.object(self.runner, "run_json", create=True) as native:
            with self.assertRaisesRegex(ValueError, "does not match"):
                self.manager.delete_agent(agent_name="demo", installation_id="obsolete")
            with self.assertRaisesRegex(ValueError, "still active"):
                self.manager.delete_agent(agent_name="demo", installation_id="install-1")
            native.assert_not_called()
        self.assertEqual(self.config_path.read_bytes(), initial)
        self.assertTrue(self.sessions.exists())

    def test_shared_workspace_or_unowned_site_rejected(self):
        self.config["agents"]["list"][0]["workspace"] = str(self.workspace.parent)
        self.config_path.write_text(json.dumps(self.config))
        with self.assertRaisesRegex(ValueError, "overlap"):
            self.manager.delete_agent(agent_name="demo", installation_id="install-1")
        del self.config["agents"]["list"][0]["workspace"]
        self.config_path.write_text(json.dumps(self.config))
        (self.workspace / "template.yaml").write_text("hasWebsite: true\n")
        with self.assertRaisesRegex(ValueError, "without a verified"):
            self.manager.delete_agent(agent_name="demo", installation_id="install-1")
        self.assertTrue(self.sessions.exists())

    def test_only_exact_owned_proxy_block_is_removed(self):
        config = "events {} http { server { location /other/ { return 200; } location / { return 404; } } }"
        owner = "a" * 64
        mounted = render_mount(config, "/demo/", 4399, owner, header="X-Demo-Proxy-Token", token="b" * 40)
        self.assertEqual(remove_managed_mount(mounted, "/demo/", owner), config)
        self.assertEqual(remove_managed_mount(config, "/demo/", owner), config)
        with self.assertRaisesRegex(ValueError, "ownership"):
            remove_managed_mount(mounted, "/demo/", "c" * 64)
        with self.assertRaisesRegex(ValueError, "modified"):
            remove_managed_mount(mounted.replace("proxy_buffering off", "proxy_buffering on"), "/demo/", owner)

    def test_old_receipt_cannot_delete_replacement_workspace(self):
        self.workspace.rename(self.workspace.with_name("original"))
        self.workspace.mkdir()
        with self.assertRaisesRegex(ValueError, "workspace was replaced"):
            self.manager.delete_agent(agent_name="demo", installation_id="install-1")
        self.assertTrue(self.workspace.exists())

    def test_site_preflight_rejects_other_installation_generation(self):
        assign(self.config_path, "demo", self.workspace, "/demo/")
        seal = self.root / "agent-manage/site-assignments/demo.mount.json"
        seal.write_text(json.dumps([str(self.workspace), "/demo/", "older-install"]))
        with self.assertRaisesRegex(ValueError, "another installation generation"):
            scoped_unmount(self.config_path, "demo", self.workspace, "install-1", apply=False)

    def _assigned_site(self, sealed=False):
        assign(self.config_path, "demo", self.workspace, "/demo/")
        ingress = self.root / "nginx/nginx.conf"
        ingress.parent.mkdir()
        ingress.write_text((Path(__file__).resolve().parents[1] / "container-image/nginx.conf").read_text()
                           .replace("__UNITAG_NGINX_PORT__", "80"))
        if sealed:
            (self.root / "agent-manage/site-assignments/demo.mount.json").write_text(
                json.dumps([str(self.workspace), "/demo/", "install-1"]))
        return ingress

    def test_failed_before_mount_can_delete_and_reuse_agent_without_old_baseline(self):
        ingress = self._assigned_site()
        original = ingress.read_bytes()
        data = json.loads(self.receipt.read_text())
        self.receipt.write_text(json.dumps({**data, "setup_status": "failed"}))
        state = self.root / "agent-manage/agents/demo.json"
        state.parent.mkdir()
        state.write_text(json.dumps({"workspace": str(self.workspace), "agent_name": "demo",
                                    "config_path": str(self.config_path), "version": "3.0.0"}))
        with patch.object(self.runner, "run_json", side_effect=self._native_delete, create=True):
            self.assertEqual(self.manager.delete_agent(agent_name="demo", installation_id="install-1")["state"], "deleted")
        self.assertFalse(state.exists())
        archive = self.root / "agent-manage/deletions/history/demo/install-1"
        self.assertEqual(json.loads((archive / "template-state.json").read_text())["version"], "3.0.0")
        self.assertEqual(json.loads((archive / "deleted.json").read_text())["public_path"], "/demo/")
        self.assertFalse((self.root / "agent-manage/site-assignments/demo.json").exists())
        self.assertEqual(original, ingress.read_bytes())
        self.assertEqual((self.other / "turn.jsonl").read_text(), "other history")

    def test_unsigned_assignment_does_not_unmount_existing_route_or_static_files(self):
        ingress = self._assigned_site()
        original = ingress.read_text()
        for location in ("location /demo/", "location ~ ^/de.o/"):
            ingress.write_text(original.replace("location / {", location + " { return 200; } location / {"))
            with self.assertRaises(ValueError):
                scoped_unmount(self.config_path, "demo", self.workspace, "install-1", apply=False)
        ingress.write_text(original)
        (self.root / "workspace/public/demo").mkdir(parents=True)
        with self.assertRaises(ValueError):
            scoped_unmount(self.config_path, "demo", self.workspace, "install-1", apply=False)

    def test_reassigned_prefix_after_preflight_is_not_removed(self):
        self._assigned_site()
        plan = scoped_unmount(self.config_path, "demo", self.workspace, "install-1", apply=False)
        assign(self.config_path, "demo", self.workspace, "/replacement/")
        with self.assertRaisesRegex(ValueError, "assignment changed"):
            scoped_unmount(self.config_path, "demo", self.workspace, "install-1", apply=True, expected=plan)
        replacement = self.root / "agent-manage/site-assignments/demo.json"
        self.assertEqual(json.loads(replacement.read_text())[1], "/replacement/")

    def test_same_deletion_resumes_after_assignment_released_before_native_command(self):
        self._assigned_site()
        (self.workspace / "template.yaml").write_text("hasWebsite: true\n")
        with patch.object(self.runner, "run_json", side_effect=RuntimeError("offline"), create=True):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                self.manager.delete_agent(agent_name="demo", installation_id="install-1")
        self.assertFalse((self.root / "agent-manage/site-assignments/demo.json").exists())
        with patch.object(self.runner, "run_json", side_effect=self._native_delete, create=True):
            result = self.manager.delete_agent(agent_name="demo", installation_id="install-1")
        self.assertEqual(result["state"], "deleted")
        self.assertFalse(result["website_route_removed"])
        self.assertEqual((self.other / "turn.jsonl").read_text(), "other history")

    def test_unmount_retry_with_already_updated_disk_still_reloads_live_nginx(self):
        ingress = self._assigned_site(sealed=True)
        original = ingress.read_bytes()
        with patch("agent_manage.adapters.openclaw.site_mount._active_nginx", return_value=True), patch(
                "agent_manage.adapters.openclaw.site_mount.subprocess.run") as command:
            self.assertTrue(scoped_unmount(self.config_path, "demo", self.workspace, "install-1", apply=True))
        self.assertTrue(any("reload" in call.args[0] for call in command.call_args_list))
        self.assertEqual(ingress.read_bytes(), original)

    def test_reload_failure_keeps_assignment_until_same_deletion_retries(self):
        self._assigned_site(sealed=True)
        receipt = self.root / "agent-manage/site-assignments/demo.mount.json"
        with patch("agent_manage.adapters.openclaw.site_mount._active_nginx", return_value=True), patch(
                "agent_manage.adapters.openclaw.site_mount.subprocess.run",
                side_effect=[None, subprocess.CalledProcessError(1, "reload"), None, None]):
            with self.assertRaises(subprocess.CalledProcessError):
                scoped_unmount(self.config_path, "demo", self.workspace, "install-1", apply=True)
            self.assertTrue(receipt.exists())
            scoped_unmount(self.config_path, "demo", self.workspace, "install-1", apply=True)
        self.assertFalse(receipt.exists())

    @unittest.skipUnless(os.getenv("INSTALL_TEST_NATIVE_NGINX") and shutil.which("nginx"), "native nginx gate")
    def test_real_nginx_old_worker_route_disappears_after_interrupted_unmount(self):
        live = self._assigned_site(sealed=True)
        with socket.socket() as picker:
            picker.bind(("127.0.0.1", 0))
            port = picker.getsockname()[1]
        runtime = self.root / "run"
        for path in ("log", "client_temp", "proxy_temp", "fastcgi_temp", "uwsgi_temp", "scgi_temp"):
            (runtime / path).mkdir(parents=True)
        public = self.root / "workspace/public"
        public.mkdir(parents=True)
        clean = (live.read_text().replace("listen 80 ", f"listen {port} ").replace("/tmp/nginx", str(runtime))
                 .replace("/home/node/.openclaw/workspace/public", str(public))
                 .replace("try_files $uri $uri/ =404;", "return 404;")
                 .replace("location / {", "location = /neighbour/ { return 201; } location / {"))
        live.write_text(clean.replace("location / {", "location = /demo/ { return 204; } location / {"))
        def expect(path, status):
            end = time.monotonic() + 5
            while time.monotonic() < end:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                try:
                    conn.request("GET", path)
                    if conn.getresponse().status == status:
                        return
                except OSError:
                    pass
                finally:
                    conn.close()
                time.sleep(0.05)
            self.fail(f"{path} did not return {status}")
        with subprocess.Popen(["nginx", "-g", "daemon off;", "-p", str(runtime), "-c", str(live)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            try:
                expect("/demo/", 204)
                live.write_text(clean)
                expect("/demo/", 204)
                with patch.dict(os.environ, {"UNITAG_NGINX_PORT": str(port)}), patch(
                        "agent_manage.adapters.openclaw.container_runtime.NGINX_RUNTIME_ROOT", runtime), patch(
                        "agent_manage.adapters.openclaw.container_runtime.PUBLIC_ROOT", public):
                    scoped_unmount(self.config_path, "demo", self.workspace, "install-1", apply=True)
                expect("/demo/", 404)
                expect("/neighbour/", 201)
            finally:
                proc.terminate()


@unittest.skipUnless(os.getenv("INSTALL_TEST_NATIVE_DELETE") == "1", "requires a fresh OpenClaw 2026.7.1 container")
class NativeDeletionTest(unittest.TestCase):
    def test_removes_only_target_registration_workspace_and_sessions(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"HOME": temp}):
            root = Path(temp) / ".openclaw"
            workspace = root / "data/demo"
            workspace.mkdir(parents=True)
            (workspace / "user.txt").write_text("remove")
            sessions = root / "agents/demo/sessions"
            sessions.mkdir(parents=True)
            (sessions / "turn.jsonl").write_text("remove")
            other = root / "agents/other/sessions"
            other.mkdir(parents=True)
            (other / "turn.jsonl").write_text("preserve")
            config = root / "openclaw.json"
            config.write_text(json.dumps({"gateway": {"mode": "local", "port": 29999},
                                          "agents": {"list": [{"id": "main"},
                                            {"id": "demo", "workspace": str(workspace)}, {"id": "other"}]}}))
            receipt = root / "agent-manage/hooks/demo.json"
            receipt.parent.mkdir(parents=True)
            info = workspace.stat()
            receipt.write_text(json.dumps({"installation_id": "install-1", "setup_status": "complete",
                                           "workspace": str(workspace),
                                           "workspace_identity": [info.st_dev, info.st_ino]}))
            manager = InstanceManagerV2(LocalRunner(), config_path=str(config))
            self.assertEqual(manager.delete_agent(agent_name="demo", installation_id="install-1")["state"], "deleted")
            self.assertEqual([a["id"] for a in json.loads(config.read_text())["agents"]["list"]], ["main", "other"])
            self.assertFalse(workspace.exists())
            self.assertFalse(sessions.exists())
            self.assertEqual((other / "turn.jsonl").read_text(), "preserve")
