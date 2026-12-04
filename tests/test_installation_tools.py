import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from agent_manage.adapters.openclaw.install_checks import inspect_package, route_stamp, syntax_check
from agent_manage.install_http_probe import Response, verify_site
from scripts import installation_tools as cli


class InstallationToolsTests(unittest.TestCase):
    def test_default_site_check_fetches_only_the_page_and_its_assets(self):
        page = "https://alpha.dola.site/demo/"
        urls = []

        def fetch(url, limit):
            urls.append(url)
            return {page: Response(200, "text/html", b'<script src="app.js"></script>'),
                    page + "app.js": Response(200, "text/javascript", b"boot()")}[url]

        result = verify_site("alpha", "/demo/", fetch=fetch)
        self.assertEqual(result["page"]["state"], "pass")
        self.assertEqual([asset["state"] for asset in result["assets"]], ["pass"])
        self.assertEqual(urls, [page, page + "app.js"])

    def test_mount_diagnostics_are_categorical_and_never_echo_unknown_errors(self):
        from agent_manage.adapters.openclaw.site_mount import MountError
        args = ["mount", "--agent", "demo", "--instance", "alpha", "--installation", "job-2",
                "--prefix", "/demo/", "--port", "4399", "--no-proxy-token"]
        for error, expected in [(MountError("OUTSIDE_ROUTES_CHANGED"), "OUTSIDE_ROUTES_CHANGED"),
                                (ValueError("private token in a diagnostic"), "INVALID_OR_UNREADABLE_INPUT")]:
            with patch.object(cli, "run", side_effect=error), redirect_stdout(StringIO()) as output:
                self.assertNotEqual(cli.main(args), 0)
                self.assertEqual(json.loads(output.getvalue()), {"error": expected})

    def test_verify_can_require_this_installations_managed_proxy_even_when_http_passes(self):
        args = ["verify", "--agent", "demo", "--instance", "alpha", "--installation", "job-2",
                "--prefix", "/demo/", "--managed-proxy"]
        target = "agent_manage.adapters.openclaw.site_mount.site_source"
        for source, code in [(None, 1), ("managed-proxy", 1), ("a" * 64, 1), ("current-managed-proxy", 0)]:
            with self.subTest(source=source), patch(target, return_value=source) as inspect, \
                 patch.object(cli, "load_before", return_value={"guards": {"/": None}}), \
                 patch.object(cli, "verify_site", return_value={"page": {"state": "pass"}}), \
                 redirect_stdout(StringIO()) as output:
                self.assertEqual(cli.main(args), code)
                self.assertEqual(json.loads(output.getvalue())["managedProxy"]["state"], "fail" if code else "pass")
                self.assertEqual(inspect.call_args.args[-4:], ("demo", "/demo/", "job-2", str(Path.cwd())))

    def test_declared_client_base_is_checked_against_delivered_html(self):
        for content, expected in [(None, "fail"), ("", "fail"), ("/", "fail"), ("/other/", "fail"),
                                  ("/app", "pass"), ("/app/", "pass")]:
            with self.subTest(content=content):
                body = b"<html></html>" if content is None else f'<meta name="mount" content="{content}">'.encode()
                result = verify_site("alpha", "/app/", client_base_meta="mount",
                                     fetch=lambda *_: Response(200, "text/html", body))
                self.assertEqual(result["clientBase"]["state"], expected)
        with self.assertRaises(ValueError):
            verify_site("alpha", "/app/", client_base_meta="../bad")

    def test_inspect_only_reports_source_locations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "install.sh").write_text("touch SHOULD_NOT_RUN")
            (root / "main.js").write_text("const apiKey='do-not-disclose'; fetch('/api/hello')")
            (root / "other.js").symlink_to(root / "main.js")
            (root / ".env").write_text("private")
            report = inspect_package(root)
            self.assertIn("install.sh", report["entrypoints"])
            self.assertIn("main.js", json.dumps(report["hints"]))
            for word in ("do-not-disclose", ".env", "other.js"):
                self.assertNotIn(word, json.dumps(report))
            self.assertFalse((root / "SHOULD_NOT_RUN").exists())

    def test_route_scope_is_only_direct_literal_locations_in_the_server(self):
        cfg = "events {} http { server { location / { try_files $uri =404; } %s } }"
        baseline = route_stamp(cfg % "", "/app/")
        scoped = "location ^~ /app/ { proxy_pass http://127.0.0.1:4000/; }"
        self.assertEqual(route_stamp(cfg % scoped, "/app/"), baseline)
        for change in ("location = / { return 200; }", "location /apple/ { return 200; }",
                       "location ~ /app/ { return 200; }", "set $secret 'private';"):
            self.assertNotEqual(route_stamp(cfg % (scoped + change), "/app/"), baseline)
        self.assertNotEqual(route_stamp((cfg % scoped).replace("=404", "=403"), "/app/"), baseline)
        with self.assertRaises(ValueError):
            route_stamp((cfg % scoped)[:-1], "/app/")

    def test_syntax_does_not_execute_or_print_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "install.sh").write_text("touch SHOULD_NOT_RUN")
            (root / "bad.mjs").write_text("const private_sentinel = ;")
            self.assertEqual(syntax_check(root, "install.sh"), "pass")
            self.assertEqual(syntax_check(root, "bad.mjs"), "fail")
            self.assertFalse((root / "SHOULD_NOT_RUN").exists())
            with self.assertRaises(ValueError):
                syntax_check(root, "../escape.sh")

    def test_batch_http_evidence_does_not_trust_html_as_js_or_expose_bodies(self):
        page = b"<script src='app.js'></script>private-text"
        urls = []
        def fetch(url, limit):
            urls.append(url)
            if url.endswith("/app/"):
                return Response(200, "text/html", page)
            if url.endswith("/app.js"):
                return Response(200, "text/html", b"secret-fallback")
            return Response(401, "", b"secret")
        checks = verify_site("alpha", "/app", fetch=fetch, protected="api/private")
        self.assertNotIn("proof", checks)
        self.assertFalse(any(u.endswith(".txt") for u in urls))
        self.assertEqual(checks["assets"][0]["state"], "fail")
        self.assertEqual(checks["protected"]["state"], "pass")
        self.assertNotIn("secret", json.dumps(checks))
        self.assertNotIn("private-text", json.dumps(checks))
        with self.assertRaises(ValueError):
            verify_site("alpha", "/app", fetch=fetch, protected="//other.test/secret")

    def test_app_asset_escape_and_missing_neighbour_evidence_are_not_success(self):
        html = (b"<script src='/other/app.js'></script><link rel='stylesheet' href='x.css?v=1'>"
                b"<script src='https://other.invalid/private.js'></script>")
        seen = []
        def fetch(url, limit):
            seen.append(url)
            return Response(200, "text/css" if url.endswith("?v=1") else "text/html", html)
        data = verify_site("alpha", "/app/", fetch=fetch, guards=[("/", None)])
        self.assertEqual([x["state"] for x in data["assets"]], ["fail", "pass", "unknown"])
        self.assertEqual(data["guards"][0]["state"], "unknown")
        self.assertFalse(any("/other/" in u or "other.invalid" in u for u in seen))

    def test_repair_preserves_baseline_and_check_change_does_not_apply(self):
        scope = ["--agent", "main", "--instance", "alpha", "--installation", "job-1", "--prefix", "/app/"]
        def invoke(command, *extra):
            output = StringIO()
            with redirect_stdout(output):
                code = cli.main([command, *scope, *extra])
            return code, json.loads(output.getvalue())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live, draft, baseline = root / "live.conf", root / "candidate.conf", root / "snapshot" / "before.json"
            original = "events {} http { server { location / { return 404; } } }"
            live.write_text(original)
            with patch.object(cli, "baseline_path", return_value=baseline), patch.object(cli, "PERSISTENT", str(live)), \
                 patch.object(cli, "runtime_facts", return_value={"nginxMaster": {"config": str(live)}}), \
                 patch.object(cli.Path, "cwd", return_value=root), patch.object(cli, "fetch_url", return_value=Response(404, "", b"")) as fetch:
                _, data = invoke("inspect", "--existing-only")
                self.assertIsNone(data["before"]["outsideRoutes"])
                self.assertFalse(baseline.exists())
                _, data = invoke("inspect")
                self.assertTrue(data["before"]["outsideRoutes"])
                live.write_text(original.replace("404", "403"))
                for extra in ([], ["--existing-only"]):
                    self.assertEqual(invoke("inspect", *extra)[1]["before"], data["before"])
                self.assertEqual(fetch.call_count, 1)
                draft.write_text(original.replace("server {", "server { location /app/ { return 200; }"))
                code, result = invoke("check-change", "--candidate", draft.name)
                self.assertEqual((code, result["liveOutsideRoutes"]["state"]), (1, "fail"))
                live.write_text(original)
                self.assertEqual(invoke("check-change", "--candidate", draft.name)[0], 0)
                draft.write_text(original.replace("404", "403"))
                code, result = invoke("check-change", "--candidate", draft.name)
                self.assertEqual((code, result["outsideRoutes"]["state"]), (1, "fail"))
                self.assertEqual(live.read_text(), original)
