import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import asyncio
from pathlib import Path
import tempfile
from email.message import Message
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from contextlib import asynccontextmanager

from agent_manage.core.agent_installations import InstallationStore
from agent_manage.core.instance_profiles import InstanceProfileStore
from agent_manage.host_website_probe import serve_probe

try:
    from aiohttp import web
    from agent_manage.host_installation_worker import run_installation_batch
    from agent_manage.installation_website import HostWebsiteProbe, verify_installation_website, website_baseline, website_url
except ModuleNotFoundError:
    web = None


@asynccontextmanager
async def unix_probe(root):
    async def handle(reader, writer):
        try:
            line = await reader.readline()
            destination = io.BytesIO()
            await asyncio.to_thread(serve_probe, io.BytesIO(line), destination)
            writer.write(destination.getvalue())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    sock = str(root / "website.sock")
    async with await asyncio.start_unix_server(handle, path=sock):
        yield HostWebsiteProbe(sock)


def mock_response(*, status=200, body=b"", mime="text/html", encoding="identity"):
    response = Mock(status=status)
    response.headers = Message()
    response.headers["Content-Encoding"] = encoding
    response.headers["Content-Type"] = mime
    response.getheader.side_effect = response.headers.get
    response.read.side_effect = lambda limit: body[:limit]
    return response


@unittest.skipUnless(web, "Requires the Manager server extra")
class InstallationWebsiteTests(unittest.IsolatedAsyncioTestCase):
    def _redirect_probe(self, locations, *, final_status=200, mime="text/html", baseline=False):
        from agent_manage.host_website_probe import probe_website
        responses = []
        for status, location in locations:
            response = mock_response(status=status)
            for value in location if isinstance(location, tuple) else (location,):
                response.headers["Location"] = value
            responses.append(response)
        responses.append(mock_response(status=final_status, body=b"login", mime=mime))
        conn = Mock()
        conn.getresponse.side_effect = responses
        with patch("agent_manage.host_website_probe.http.client.HTTPSConnection", return_value=conn) as https:
            digest = probe_website({"instance": "alpha", "path": "/game/", "baseline": baseline})
        self.assertTrue(all(c.args == ("alpha.dola.site",) for c in https.call_args_list))
        for call in conn.request.call_args_list:
            self.assertEqual(call.args[0], "GET")
            self.assertEqual(set(call.kwargs["headers"]), {"Cache-Control", "Accept-Encoding"})
        return digest, [c.args[1] for c in conn.request.call_args_list]

    def test_scoped_redirect_chain_and_query(self):
        digest, paths = self._redirect_probe([(302, "login/start"), (307, "../auth?lang=en"),
                                              (308, "https://ALPHA.dola.site:443/game/done#form")])
        self.assertEqual(paths, ["/game/", "/game/login/start", "/game/auth?lang=en", "/game/done"])
        self.assertEqual(digest, hashlib.sha256(b"login").hexdigest())
        for code in (301, 302, 303, 307, 308):
            self.assertEqual(self._redirect_probe([(code, "/game/login")], baseline=True)[0], digest)
        self.assertIsNone(self._redirect_probe([(302, "login")], mime="text/plain")[0])
        self.assertIsNone(self._redirect_probe([(302, "login")], final_status=404, baseline=True)[0])

    def test_redirect_scope_checked_before_each_request(self):
        for location in ("https://other.dola.site/game/", "//other.dola.site/game/", "/games/login", "../login",
                         "/game/%2e%2e/login", "/game/%252e%252e/login", "/game/a%2fb", "/game/a\\b",
                         "https://user@alpha.dola.site/game/login", "http://alpha.dola.site/game/login",
                         "https://alpha.dola.site:8443/game/login", "///alpha.dola.site/game/login",
                         "/game/a\rb", ("/game/a", "/game/b"), "#same"):
            with self.subTest(location=location):
                self.assertEqual(self._redirect_probe([(302, location)]), (None, ["/game/"]))
        self.assertEqual(self._redirect_probe([(302, "first"), (302, "/outside/")]),
                         (None, ["/game/", "/game/first"]))
        self.assertEqual(self._redirect_probe([(302, x) for x in ("1", "2", "3", "4")]),
                         (None, ["/game/", "/game/1", "/game/2", "/game/3"]))
        self.assertEqual(self._redirect_probe([(302, "one"), (302, "/game/")]),
                         (None, ["/game/", "/game/one"]))

    async def test_same_release_needs_current_mount_and_valid_html(self):
        digest = "a" * 64
        probe = SimpleNamespace(fingerprint=AsyncMock(return_value=digest))
        for source, accepted in (("current-managed-proxy", True), ("managed-proxy", False),
                                 (digest, False), (None, False)):
            self.assertEqual(await verify_installation_website(probe, "alpha", "/game/", source, digest), accepted)
        probe.fingerprint.return_value = None
        self.assertFalse(await verify_installation_website(probe, "alpha", "/game/", "current-managed-proxy", digest))

    async def test_installation_lifecycle_through_scheduler_and_independent_poll_reader(self):
        await self._scheduler_delivery(unchanged_reinstall=False)

    async def test_failed_chat_can_deliver_unchanged_site_only_after_the_current_mount(self):
        await self._scheduler_delivery(unchanged_reinstall=True)

    async def _scheduler_delivery(self, *, unchanged_reinstall):
        from tests.test_installation_dispatch import NativeFixture
        from agent_manage.core.service import Service

        class ObservedNative(NativeFixture):
            async def invoke(self, method, params):
                result = await super().invoke(method, params)
                if unchanged_reinstall and method == "runs.get":
                    return {**result, "status": "failed"}
                return result

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = InstallationStore(InstanceProfileStore(root))
            generation = "c" * 64
            store.accept("alpha", "setup-1", "binding-1", "a" * 64, "/game/",
                         dispatch=(generation, "native-1", ("install.md", "install.sh")))
            service = Service(root / "chat")
            native = ObservedNative()
            service.adapters["alpha"] = native
            host = SimpleNamespace(verify_grant=AsyncMock(return_value=None), connect=AsyncMock(), config_path=lambda: root / "openclaw.json",
                                   resolve_grant_agent=AsyncMock(return_value="agent-1"))
            pool = SimpleNamespace(engine="openclaw", host=host, acquire=AsyncMock(),
                                   release=AsyncMock(), runtime_service=AsyncMock(return_value=service))
            pools = SimpleNamespace(select=Mock(return_value=pool),
                                    admits=lambda instance, gen: (instance, gen) == ("alpha", generation))
            site = root / "web"
            site.mkdir()
            page = b"ball game ready"
            if unchanged_reinstall:
                (site / "index.html").write_bytes(page)
            connection = Mock()
            def getresponse():
                page = site / "index.html"
                return mock_response(body=page.read_bytes()) if page.exists() else mock_response(status=404)
            connection.getresponse.side_effect = getresponse
            def poll():
                return InstallationStore(InstanceProfileStore(root)).get("alpha", "setup-1")
            try:
                async with unix_probe(root) as client:
                    host.installation_site_source = Mock(return_value=None)
                    phases = [poll()["phase"]]
                    await run_installation_batch(store, pools, HostWebsiteProbe(str(root / "missing.sock")))
                    self.assertEqual(poll()["phase"], "waitingForRuntime")
                    with patch("agent_manage.host_website_probe.http.client.HTTPSConnection", return_value=connection):
                        for _ in range(10):
                            await run_installation_batch(store, pools, client)
                            phases.append(poll()["phase"])
                            if phases[-1] == "verifying":
                                break
                        self.assertIn("running", phases)
                        self.assertEqual(phases[-1], "verifying")
                        self.assertEqual((poll()["thread_id"], poll()["run_id"]), ("thread-1", "run-1"))
                        receipt = root / "agent-manage/hooks/native-1.json"
                        receipt.parent.mkdir(parents=True)
                        receipt.write_text('{"installation_id":"setup-1","setup_status":"complete"}')
                        (site / "index.html").write_bytes(page)
                        await run_installation_batch(store, pools, client)
                        self.assertEqual(poll()["phase"], "verifying")
                        self.assertFalse(store.websites("alpha"))
                        if unchanged_reinstall:
                            host.installation_site_source.return_value = "renewed:unrelated-installation"
                            await run_installation_batch(store, pools, client)
                            self.assertEqual(poll()["phase"], "verifying")
                            self.assertFalse(store.websites("alpha"))
                        host.installation_site_source.return_value = (
                            "current-managed-proxy" if unchanged_reinstall else hashlib.sha256(page).hexdigest())
                        with patch("agent_manage.adapters.openclaw.installation.read_task", return_value={"status": "running"}):
                            await run_installation_batch(store, pools, client)
                        self.assertEqual(poll()["phase"], "verifying")
                        self.assertFalse(store.websites("alpha"))
                        await run_installation_batch(store, pools, client)
                        await run_installation_batch(store, pools, client)
                        self.assertEqual(poll()["phase"], "installed")
                        self.assertEqual([s["installation_id"] for s in store.websites("alpha")], ["setup-1"])
                        self.assertEqual(native.native_submissions, 1)
                        host.installation_site_source.assert_called_with("native-1", "/game/", "setup-1")
                        self.assertEqual({call.args[:2] for call in connection.request.call_args_list}, {("GET", "/game/")})
            finally:
                await service.close()

    @unittest.skipUnless(os.environ.get("INSTALL_TEST_NATIVE_NGINX") and shutil.which("nginx") and shutil.which("openssl"),
                         "Requires the local native nginx acceptance image")
    async def test_native_nginx_requires_a_live_verified_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "logs").mkdir()
            site = root / "html/game"
            site.mkdir(parents=True)
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=alpha.dola.site", "-addext", "subjectAltName=DNS:alpha.dola.site",
                            "-keyout", str(root / "key"), "-out", str(root / "cert")],
                           check=True, capture_output=True, timeout=10)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            temps = " ".join(f"{name}_temp_path {root}/{name};" for name in
                             ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"))
            (root / "nginx.conf").write_text(f"pid {root}/pid; error_log stderr; daemon off; events {{}} "
                f"http {{ access_log off; {temps} default_type text/html; server {{ listen 127.0.0.1:{port} ssl; "
                f"ssl_certificate {root}/cert; ssl_certificate_key {root}/key; root {root}/html; "
                "absolute_redirect off; location = /game/ { return 302 /game/index.html; } } }")
            proc = subprocess.Popen(["nginx", "-p", directory, "-c", str(root / "nginx.conf")],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                ctx = ssl.create_default_context(cafile=str(root / "cert"))
                transport = SimpleNamespace(client=SimpleNamespace(HTTPException=http.client.HTTPException,
                    HTTPSConnection=lambda hostname, **kw: http.client.HTTPSConnection(hostname, context=ctx, **kw)))
                def local_endpoint(address, timeout, source_address=None):
                    self.assertEqual(address, ("alpha.dola.site", 443))
                    return socket.create_connection(("127.0.0.1", port), timeout, source_address)
                with patch("agent_manage.host_website_probe.http", transport), patch(
                           "agent_manage.host_website_probe._connect_public", local_endpoint):
                    async with unix_probe(root) as client:
                        (site / "index.html").write_bytes(b"old")
                        for _ in range(100):
                            baseline = await website_baseline(client, "alpha", "/game/")
                            if baseline is not None: break
                            await asyncio.sleep(.05)
                        self.assertEqual(baseline, hashlib.sha256(b"old").hexdigest())
                        (site / "index.html").write_bytes(b"new")
                        self.assertFalse(await verify_installation_website(client, "alpha", "/game/", None, baseline))
                        self.assertTrue(await verify_installation_website(client, "alpha", "/game/", hashlib.sha256(b"new").hexdigest(), baseline))
            finally:
                proc.terminate()
                proc.wait(timeout=10)

    async def test_bound_route_needs_changed_html_without_redirect(self):
        self.assertEqual(website_url("alpha", "/ball-game"), "https://alpha.dola.site/ball-game/")
        state = [200, b"old", "text/html"]
        connection = Mock()
        connection.getresponse.side_effect = lambda: mock_response(status=state[0], body=state[1], mime=state[2])
        with tempfile.TemporaryDirectory() as directory, patch(
                "agent_manage.host_website_probe.http.client.HTTPSConnection", return_value=connection) as https:
            async with unix_probe(Path(directory)) as client:
                baseline = await website_baseline(client, "alpha", "/game/")
                for status, body, mime, source, wanted in (
                    (200, b"old", "text/html", "managed-proxy", False),
                    (200, b"new", "text/html", None, False),
                    (200, b"new", "text/html", hashlib.sha256(b"other").hexdigest(), False),
                    (302, b"new", "text/html", "managed-proxy", False),
                    (200, b"new", "text/plain", "managed-proxy", False),
                    (200, b"", "text/html", "managed-proxy", False),
                    (200, b"new", "text/html", "managed-proxy", True)):
                    state[:] = status, body, mime
                    self.assertEqual(await verify_installation_website(client, "alpha", "/game/", source, baseline), wanted)
                self.assertIsNone(await website_baseline(client, "evil.example", "/game/"))
                self.assertIsNone(await website_baseline(client, "alpha", "/../"))
                self.assertEqual({call.args for call in https.call_args_list}, {("alpha.dola.site",)})
                self.assertEqual({call.args[:2] for call in connection.request.call_args_list}, {("GET", "/game/")})
                self.assertEqual(connection.request.call_count, 7)

    def test_probe_rejects_oversized_requests_and_private_addresses(self):
        from agent_manage.host_website_probe import _connect_public
        output = io.BytesIO()
        with patch("agent_manage.host_website_probe.http.client.HTTPSConnection") as https:
            serve_probe(io.BytesIO(b"x" * 1024 + b"\n"), output)
            https.assert_not_called()
        self.assertEqual(json.loads(output.getvalue()), {"fingerprint": None})
        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "",
                                                        ("127.0.0.1", 443))]), patch("socket.socket") as connect:
            with self.assertRaisesRegex(OSError, "no reachable public address"):
                _connect_public(("alpha.dola.site", 443), 4)
            connect.assert_not_called()

    async def test_worker_does_not_register_failed_proof_and_rechecks_container_generation(self):
        with tempfile.TemporaryDirectory() as temp:
            store = InstallationStore(InstanceProfileStore(Path(temp)))
            generation = "a" * 64
            store.accept("alpha", "setup-1", "agent-1", "b" * 64, "/ball-game",
                         dispatch=(generation, "main", ("install.md",)))
            store.record_website_baseline("alpha", "setup-1", "absent")
            store.advance("alpha", "setup-1", "waitingForRuntime", "dispatching", thread_id="thread-1")
            store.advance("alpha", "setup-1", "dispatching", "running", run_id="run-1")
            store.advance("alpha", "setup-1", "running", "verifying")
            current = generation
            pools = SimpleNamespace(select=Mock(), admits=lambda instance, token: instance == "alpha" and token == current,
                                    replaced=lambda instance, token: token != current)
            pools.select.return_value.engine = "openclaw"
            pools.select.return_value.host.config_path.return_value = Path(temp) / "openclaw.json"

            async def replace_container(*_):
                nonlocal current
                current = "c" * 64
                return True

            target = "agent_manage.host_installation_worker.verify_installation_website"
            with patch(target, new=AsyncMock(return_value=False)):
                await run_installation_batch(store, pools, None)
            with patch(target, new=AsyncMock(side_effect=replace_container)):
                await run_installation_batch(store, pools, None)
            self.assertEqual(store.websites("alpha"), [])
            # A brief replacement, such as a rolled back rebuild, does not end the installation.
            await run_installation_batch(store, pools, None)
            self.assertEqual(store.get("alpha", "setup-1")["phase"], "verifying")
            current = generation
            with patch(target, new=AsyncMock(return_value=True)):
                await run_installation_batch(store, pools, None)
            self.assertEqual(store.get("alpha", "setup-1")["phase"], "installed")
            self.assertEqual(store.websites("alpha")[0]["installation_id"], "setup-1")

    async def test_replaced_container_ends_the_installation_and_frees_its_agent(self):
        from agent_manage.platform_runtime import SharedPlatformRuntimePool

        old, new = "a" * 64, "c" * 64
        for phase in ("waitingForRuntime", "dispatching", "running", "verifying", "needsReconciliation", "repairPending"):
            with self.subTest(phase), tempfile.TemporaryDirectory() as temp:
                store = InstallationStore(InstanceProfileStore(Path(temp)))
                accept = lambda key, generation: store.accept("alpha", key, "agent-1", "b" * 64, "/ball-game",
                                                              dispatch=(generation, "main", ("install.md",)))
                accept("setup-1", old)
                with store.database._connect() as db:
                    db.execute("UPDATE agent_installations SET phase=?, thread_id='t', run_id='r'", (phase,))

                def age():
                    with store.database._connect() as db:
                        db.execute("UPDATE agent_installations SET verify_wait_since=verify_wait_since-121")

                pools = object.__new__(SharedPlatformRuntimePool)
                pools.pools = {}
                state = lambda: (lambda row: (row["phase"], row["error_code"]))(store.get("alpha", "setup-1"))
                # A missing binding is not evidence of a replacement, however long it lasts.
                with patch.object(pools, "profile", return_value=None, create=True):
                    for _ in range(2):
                        await run_installation_batch(store, pools, None)
                        age()
                self.assertEqual(state(), (phase, None))
                with patch.object(pools, "profile", return_value={"bindingId": new}, create=True):
                    await run_installation_batch(store, pools, None)
                    self.assertEqual(state(), (phase, None))
                    with self.assertRaisesRegex(ValueError, "active installation"):
                        accept("setup-2", new)
                    age()
                    await run_installation_batch(store, pools, None)
                self.assertEqual(state(), ("failed", "INSTALL_RUNTIME_REPLACED"))
                # The original receipt can still be read, and the new container can be set up.
                self.assertEqual(accept("setup-1", old)["phase"], "failed")
                self.assertEqual(accept("setup-2", new)["phase"], "waitingForRuntime")
