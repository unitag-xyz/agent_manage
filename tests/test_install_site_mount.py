import unittest
import hashlib
import json
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
import os
import shutil
import socket
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from agent_manage.adapters.openclaw.site_mount import render_mount
from agent_manage.adapters.openclaw import site_mount as mount


class SiteMountTests(unittest.TestCase):
    def test_legacy_replacement_requires_exact_scoped_snapshot_and_private_credential(self):
        import hashlib
        prefix = "/demo/"
        token = "private-local-fixture-token"
        block = ("location = /demo { absolute_redirect off; return 308 /demo/$is_args$args; }\n"
                 "    location ^~ /demo/ {\n"
                 "        proxy_pass http://127.0.0.1:4399/;\n"
                 f"        proxy_set_header X-App-Proxy-Token {token};\n"
                 "    }")
        current = self.config.replace("location / {", block + "\nlocation / {")
        digest = hashlib.sha256(block.encode()).hexdigest()
        self.assertEqual(mount._replace_legacy_routes(current, prefix, 4399, "X-App-Proxy-Token", token, digest),
                         self.config.replace("location / {", "\nlocation / {"))
        for changed, port, secret, fingerprint in (
                (current, 4400, token, digest), (current, 4399, token + "x", digest),
                (current, 4399, token, "f" * 64),
                (current.replace("proxy_pass ", "gzip off; proxy_pass "), 4399, token, digest)):
            with self.subTest(port=port, digest=fingerprint), self.assertRaises(mount.MountError):
                mount._replace_legacy_routes(changed, prefix, port, "X-App-Proxy-Token", secret, fingerprint)
    config = "events {} http { server { location = /neighbour/ { return 200; } location / { try_files $uri =404; } } }"
    args = ("/demo/", 4399, "f" * 64)

    def test_scoped_and_repeatable(self):
        candidate = render_mount(self.config, *self.args)
        self.assertIn("location /demo/ {", candidate)
        self.assertIn("proxy_pass http://127.0.0.1:4399/;", candidate)
        self.assertIn("proxy_cookie_path ~^/$ /demo/;", candidate)
        self.assertIn("location / { try_files $uri =404; }", candidate)
        self.assertEqual(render_mount(candidate, *self.args), candidate)

    def test_previous_http_only_block_can_be_verified_removed_and_upgraded_in_isolation(self):
        previous = ("# unitag-site " + "f" * 64 + "\n"
                    "    location = /demo { return 308 /demo/$is_args$args; }\n"
                    "    location /demo/ {\n"
                    "        proxy_pass http://127.0.0.1:4399/;\n"
                    "        proxy_set_header Host 127.0.0.1:4399;\n"
                    "        proxy_set_header X-Forwarded-Host $host;\n"
                    "        proxy_set_header X-Forwarded-Proto https;\n"
                    "        proxy_set_header X-Forwarded-For $remote_addr;\n"
                    "        proxy_set_header X-Real-IP $remote_addr;\n"
                    "        proxy_set_header X-Test-Proxy-Token private-test-token;\n"
                    "        proxy_cookie_path ~^/$ /demo/;\n"
                    "        proxy_cookie_flags ~ secure;\n"
                    "        proxy_http_version 1.1; proxy_buffering off;\n"
                    "    }\n    ")
        config = self.config.replace("location / {", previous + "location / {")
        options = dict(header="X-Test-Proxy-Token", token="private-test-token")
        self.assertEqual(mount.remove_managed_mount(config, "/demo/", self.args[2]), self.config)
        current = render_mount(config, *self.args, **options)
        self.assertIn("proxy_set_header Upgrade ", current)
        self.assertEqual(current, render_mount(self.config, *self.args, **options))
        self.assertEqual(current, render_mount(current, *self.args, **options))
        for unsafe in (config.replace("4399", "4400"), config.replace("private-test-token", "different-secret-token"),
                       config.replace("proxy_buffering off", "proxy_buffering on")):
            with self.assertRaises(ValueError):
                render_mount(unsafe, *self.args, **options)

    @unittest.skipUnless(sys.platform == "linux", "Linux Host mount receipts")
    def test_recheck_authenticates_pre_upgrade_receipt_without_rewriting_nginx(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = home / ".openclaw/openclaw.json"
            ws = home / "demo"
            ws.mkdir()
            cfg.parent.mkdir()
            prefix, agent, digest = "/demo/", "demo", "a" * 64
            scope = [str(ws), prefix]
            owner = hashlib.sha256(json.dumps([str(ws), agent, prefix]).encode()).hexdigest()
            block = mount._mount_block(prefix, 4399, owner, websocket=False)
            live = cfg.parent / "nginx/nginx.conf"
            live.parent.mkdir()
            live.write_text(self.config.replace("location / {", block + "location / {"))
            before = live.read_bytes()
            mount._assignment(cfg, agent).parent.mkdir(parents=True)
            mount._mount_receipt(cfg, agent).write_text(json.dumps([*scope, "old"]))
            mount.assign(cfg, agent, ws, prefix, package_digest=digest, reinstall=True)
            releases = cfg.parent / "agent-manage/agents"
            releases.mkdir()
            (releases / "demo.json").write_text(json.dumps(dict(agent_name=agent, config_path=str(cfg),
                                                                workspace=str(ws), archive_sha256=digest)))
            options = dict(owner=owner, workspaceIdentity=[ws.stat().st_dev, ws.stat().st_ino], package=digest,
                           port=4399, header=None, file=None, blockHash=hashlib.sha256(block.encode()).hexdigest())
            mount._mount_options(cfg, agent).write_text(json.dumps(options))
            with patch.object(Path, "home", return_value=home), patch.object(mount.os, "geteuid", return_value=1000), \
                    patch.object(mount, "NGINX_CONFIG_PATH", live), patch.object(mount, "_owned_listener", return_value=True), \
                    patch.object(mount, "_active_nginx", return_value=True), patch.object(mount, "_nginx_command"), \
                    patch.object(mount, "validate_nginx_config"):
                self.assertEqual(mount.recheck_mount(cfg, agent, ws, "new"),
                                 {"state": "confirmed", "previousInstallation": "old"})
                self.assertEqual(live.read_bytes(), before)
                live.write_text(live.read_text().replace("proxy_buffering off", "proxy_buffering on"))
                self.assertEqual(mount.recheck_mount(cfg, agent, ws, "new")["code"], "INSTALL_MOUNT_CONFIG_MISMATCH")

    @unittest.skipUnless(os.getenv("INSTALL_TEST_NATIVE_NGINX") and shutil.which("nginx") and shutil.which("node"),
                         "native nginx, node and ws integration")
    def test_native_websocket_roundtrip_and_http_isolation(self):
        script = Path(__file__).parent / "fixtures/site_mount_ws.cjs"
        with tempfile.TemporaryDirectory() as tmp, subprocess.Popen(
                ["node", str(script), "server"], stdout=subprocess.PIPE, text=True) as app:
            try:
                upstream = int(app.stdout.readline())
                with socket.socket() as picker:
                    picker.bind(("127.0.0.1", 0))
                    port = picker.getsockname()[1]
                paths = " ".join(f"{k}_temp_path {tmp}/{k};"
                                 for k in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"))
                base = (f"pid {tmp}/pid; error_log stderr; events {{}} http {{ access_log off; {paths} "
                        f"server {{ listen 127.0.0.1:{port}; location /neighbour/ {{ return 200 other-ok; }} "
                        "location / { return 200 root-ok; } } }")
                cfg = Path(tmp) / "nginx.conf"
                cfg.write_text(render_mount(base, "/demo/", upstream, "a" * 64, header="X-Test-Proxy-Token",
                                            token="private-test-token"))
                subprocess.run(["nginx", "-t", "-p", tmp, "-c", str(cfg)], check=True)
                with subprocess.Popen(["nginx", "-p", tmp, "-c", str(cfg), "-g", "daemon off;"]) as nginx:
                    try:
                        for _ in range(100):
                            try:
                                with socket.create_connection(("127.0.0.1", port), timeout=.2):
                                    break
                            except OSError:
                                time.sleep(.025)
                        subprocess.run(["node", str(script), "client", str(port)], check=True, timeout=10)
                    finally:
                        nginx.terminate()
            finally:
                app.terminate()

    def test_source_belongs_to_assigned_workspace_and_prefix(self):
        import hashlib
        import json
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "openclaw.json"
            workspace = root / "native-agent"
            sites = root / "separate-workspace-mount"
            mount.assign(config, "agent", workspace, "/demo/")
            nginx = root / "nginx/nginx.conf"
            nginx.parent.mkdir()
            owner = hashlib.sha256(json.dumps([str(workspace.resolve()), "agent", "/demo/"]).encode()).hexdigest()
            nginx.write_text(render_mount(self.config, "/demo/", 4300, owner))
            self.assertEqual(mount.site_source(config, sites, "agent", "/demo/"), "managed-proxy")
            self.assertIsNone(mount.site_source(config, sites, "agent", "/demo/", "current"))
            seal = mount._mount_receipt(config, "agent")
            seal.write_text(json.dumps([str(workspace.resolve()), "/demo/", "previous"]))
            self.assertIsNone(mount.site_source(config, sites, "agent", "/demo/", "current"))
            seal.write_text(json.dumps([str(workspace.resolve()), "/demo/", "current"]))
            self.assertEqual(mount.site_source(config, sites, "agent", "/demo/", "current"), "current-managed-proxy")
            self.assertIsNone(mount.site_source(config, sites, "agent", "/demo/", "current", "/new/workspace"))
            original = nginx.read_text()
            nginx.write_text(original.replace("proxy_buffering off", "proxy_buffering on"))
            self.assertIsNone(mount.site_source(config, sites, "agent", "/demo/", "current"))
            nginx.write_text(original)
            self.assertIsNone(mount.site_source(config, sites, "agent", "/other/"))
            self.assertIsNone(mount.site_source(config, sites, "other", "/demo/"))
            nginx.write_text(render_mount(self.config, "/demo/", 4300, "f" * 64))
            self.assertIsNone(mount.site_source(config, sites, "agent", "/demo/"))
            nginx.write_text(self.config)
            index = sites / "public/demo/index.html"
            index.parent.mkdir(parents=True)
            index.write_bytes(b"real static page")
            self.assertEqual(mount.site_source(config, sites, "agent", "/demo/"),
                             hashlib.sha256(index.read_bytes()).hexdigest())

    def test_refuses_existing_or_ambiguous_location(self):
        for block in ["location = /demo/x { return 200; }", "location /demo { return 404; }",
                      "location ~ ^/demo { return 204; }", 'location "/demo/" { return 204; }']:
            with self.subTest(block=block), self.assertRaises(ValueError):
                render_mount(self.config.replace("location / {", block+" location / {"), *self.args)
        with self.assertRaises(ValueError):
            render_mount(self.config, "/demo/", 80, "f" * 64)

    def test_optional_proxy_credential_cannot_inject_config_or_override_forwarding(self):
        for header, value in [("Authorization", "x" * 24), ("X-App-Proxy-Token", "broken;\n}"),
                              ("X-Custom-Proxy-Token", None)]:
            with self.assertRaises(ValueError):
                render_mount(self.config, *self.args, header=header, token=value)

    @unittest.skipUnless(os.getenv("INSTALL_TEST_NATIVE_NGINX") and shutil.which("nginx"), "native nginx gate")
    def test_native_nginx_preserves_scoped_cookie_and_only_rewrites_root_cookie(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Set-Cookie", "session=test; Path=" + ("/" if self.path == "/root" else "/demo/")
                                 + "; HttpOnly; SameSite=Strict")
                self.end_headers()

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as app:
            server = threading.Thread(target=app.serve_forever, daemon=True)
            server.start()
            try:
                with socket.socket() as picker:
                    picker.bind(("127.0.0.1", 0))
                    port = picker.getsockname()[1]
                paths = " ".join(f"{k}_temp_path {tmp}/{k};"
                                 for k in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"))
                config = ("pid " + tmp + "/nginx.pid; error_log stderr; events {} http { access_log off; " + paths + " "
                          + f"server {{ listen 127.0.0.1:{port}; location / {{ return 204; }} }} }}")
                cfg = Path(tmp) / "nginx.conf"
                cfg.write_text(render_mount(config, "/demo/", app.server_port, "b" * 64))
                with subprocess.Popen(["nginx", "-p", tmp, "-c", str(cfg), "-g", "daemon off;"],
                                      stderr=subprocess.DEVNULL) as proc:
                    try:
                        for _ in range(100):
                            try:
                                with socket.create_connection(("127.0.0.1", port), timeout=.2):
                                    break
                            except OSError:
                                if proc.poll() is not None:
                                    self.fail("nginx rejected generated config")
                                time.sleep(.025)
                        for path in ("/demo/root", "/demo/already-scoped"):
                            h = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                            try:
                                h.request("GET", path)
                                r = h.getresponse()
                                self.assertEqual(r.status, 200)
                                cookie = SimpleCookie(r.getheader("Set-Cookie"))["session"]
                                self.assertEqual(cookie["path"], "/demo/")
                                self.assertTrue(cookie["secure"] and cookie["httponly"])
                                self.assertEqual(cookie["samesite"], "Strict")
                            finally:
                                h.close()
                    finally:
                        proc.terminate()
            finally:
                app.shutdown()
                server.join(2)

    def test_only_same_generated_mount_can_gain_auth_without_moving_the_listener(self):
        plain = render_mount(self.config, *self.args)
        secured = render_mount(plain, *self.args, header="X-App-Proxy-Token", token="a" * 48)
        self.assertEqual(secured.count("location /demo/ {"), 1)
        self.assertIn("X-App-Proxy-Token", secured)
        with self.assertRaises(ValueError):
            render_mount(secured, *self.args)
        with self.assertRaises(ValueError):
            render_mount(plain.replace("proxy_buffering off", "proxy_buffering on"), *self.args,
                         header="X-App-Proxy-Token", token="a" * 48)

    @unittest.skipUnless(sys.platform == "linux", "Linux socket ownership")
    def test_loopback_listener_must_belong_to_workspace(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as other:
            with subprocess.Popen([sys.executable, "-u", "-c",
                    "import socket,time;s=socket.socket();s.bind(('127.0.0.1',0));s.listen();"
                    "print(s.getsockname()[1]);time.sleep(20)"], cwd=root, stdout=subprocess.PIPE) as proc:
                try:
                    port = int(proc.stdout.readline())
                    self.assertTrue(mount._owned_listener(Path(root), port))
                    self.assertFalse(mount._owned_listener(Path(other), port))
                finally:
                    proc.terminate()

    def test_failed_reload_restores_original_and_outside_drift_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / ".openclaw/openclaw.json"
            cfg.parent.mkdir()
            live = root / "nginx.conf"
            live.write_text(self.config)
            mount.assign(cfg, "demo", root, "/demo/")
            args = SimpleNamespace(prefix="/demo/", agent="demo", installation="setup", port=4399,
                                   token_header=None, token_file=None)
            before = {"outsideRoutes": mount.route_stamp(self.config, "/demo/")}
            with patch.object(Path, "home", return_value=root), patch.object(Path, "cwd", return_value=root), \
                    patch.object(mount.os, "geteuid", return_value=1000), \
                    patch.object(mount, "NGINX_CONFIG_PATH", live), patch.object(mount, "PUBLIC_ROOT", root), \
                    patch.object(mount, "_owned_listener", return_value=True), \
                    patch.object(mount, "validate_nginx_config"), patch.object(mount.subprocess, "run") as run:
                run.side_effect = [None, subprocess.CalledProcessError(1, "nginx"), None]
                with self.assertRaises(subprocess.CalledProcessError):
                    mount.apply_mount(args, before, str(live))
                self.assertEqual(live.read_text(), self.config)
                self.assertEqual(run.call_count, 3)
                run.reset_mock()
                newer = self.config.replace("return 200;", "return 204;")
                live.write_text(newer)
                with self.assertRaises(ValueError):
                    mount.apply_mount(args, before, str(live))
                run.assert_not_called()
                self.assertEqual(live.read_text(), newer)
