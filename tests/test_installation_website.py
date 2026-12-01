import hashlib
import os
import shutil
import socket
import ssl
import subprocess
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agent_manage.core.agent_installations import InstallationStore
from agent_manage.core.instance_profiles import InstanceProfileStore

try:
    from aiohttp import ClientSession, web
    from aiohttp.test_utils import TestServer
    from agent_manage.host_installation_worker import run_installation_batch
    from agent_manage.installation_website import verify_installation_website, website_baseline, website_urls
except ModuleNotFoundError:
    web = None


@unittest.skipUnless(web, "Requires the Manager server extra")
class InstallationWebsiteTests(unittest.IsolatedAsyncioTestCase):
    async def test_installation_lifecycle_through_scheduler_and_independent_poll_reader(self):
        from tests.test_installation_dispatch import NativeFixture
        from agent_manage.core.service import Service

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = InstallationStore(InstanceProfileStore(root))
            generation = "c" * 64
            store.accept("alpha", "setup-1", "binding-1", "a" * 64, "/game/",
                         dispatch=(generation, "native-1", ("install.md", "install.sh")))
            service = Service(root / "chat")
            native = NativeFixture()
            service.adapters["alpha"] = native
            host = SimpleNamespace(verify_grant=AsyncMock(), connect=AsyncMock(), config_path=lambda: root / "openclaw.json",
                                   resolve_grant_agent=AsyncMock(return_value="agent-1"))
            pool = SimpleNamespace(engine="openclaw", host=host, acquire=AsyncMock(),
                                   release=AsyncMock(), runtime_service=AsyncMock(return_value=service))
            pools = SimpleNamespace(select=Mock(return_value=pool),
                                    admits=lambda instance, gen: (instance, gen) == ("alpha", generation))
            site = root / "web"
            site.mkdir()
            app = web.Application()
            app.router.add_static("/game/", site)
            def poll():
                return InstallationStore(InstanceProfileStore(root)).get("alpha", "setup-1")
            try:
                async with TestServer(app) as server, ClientSession() as client:
                    def urls(instance, path, nonce):
                        return (server.make_url("/game/index.html"),
                                server.make_url("/game/installation-" + nonce + ".txt"))
                    with patch("agent_manage.installation_website.website_urls", side_effect=urls):
                        phases = [poll()["phase"]]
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
                        page = b"ball game ready"
                        (site / "index.html").write_bytes(page)
                        await run_installation_batch(store, pools, client)
                        self.assertEqual(poll()["phase"], "verifying")
                        self.assertFalse(store.websites("alpha"))
                        nonce = store.dispatchable()[0]["website_nonce"]
                        (site / ("installation-" + nonce + ".txt")).write_text(
                            nonce + "\n" + hashlib.sha256(page).hexdigest())
                        await run_installation_batch(store, pools, client)
                        await run_installation_batch(store, pools, client)
                        self.assertEqual(poll()["phase"], "installed")
                        self.assertEqual([s["installation_id"] for s in store.websites("alpha")], ["setup-1"])
                        self.assertEqual(native.native_submissions, 1)
            finally:
                await service.close()

    @unittest.skipUnless(os.environ.get("INSTALL_TEST_NATIVE_NGINX") and shutil.which("nginx") and shutil.which("openssl"),
                         "Requires the local native nginx acceptance image")
    async def test_native_nginx_requires_a_live_verified_delivery(self):
        from aiohttp import TCPConnector
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "logs").mkdir()
            site = root / "html/game"
            site.mkdir(parents=True)
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                            "-keyout", str(root / "key"), "-out", str(root / "cert")],
                           check=True, capture_output=True, timeout=10)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            (root / "nginx.conf").write_text(f"user {__import__('pwd').getpwuid(os.getuid()).pw_name};\n"
                f"daemon off; events {{}} http {{ server {{ listen 127.0.0.1:{port} ssl; "
                f"ssl_certificate {root}/cert; ssl_certificate_key {root}/key; root {root}/html; }} }}")
            proc = subprocess.Popen(["nginx", "-p", directory, "-c", str(root / "nginx.conf")],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                nonce = "a" * 64
                url = f"https://127.0.0.1:{port}/game/"
                proof = f"installation-{nonce}.txt"
                ctx = ssl.create_default_context(cafile=str(root / "cert"))
                async with ClientSession(connector=TCPConnector(ssl=ctx)) as client:
                    with patch("agent_manage.installation_website.website_urls", return_value=(url, url + proof)):
                        (site / "index.html").write_bytes(b"old")
                        for _ in range(100):
                            baseline = await website_baseline(client, "alpha", "/game/", nonce)
                            if baseline is not None: break
                            await asyncio.sleep(.05)
                        self.assertEqual(baseline, hashlib.sha256(b"old").hexdigest())
                        (site / "index.html").write_bytes(b"new")
                        self.assertFalse(await verify_installation_website(client, "alpha", "/game/", nonce, baseline))
                        (site / proof).write_text(nonce + "\n" + hashlib.sha256(b"new").hexdigest())
                        self.assertTrue(await verify_installation_website(client, "alpha", "/game/", nonce, baseline))
            finally:
                proc.terminate()
                proc.wait(timeout=10)

    async def test_new_proof_must_match_a_changed_page_and_no_redirect_is_allowed(self):
        nonce = "a" * 64
        self.assertEqual(website_urls("alpha", "/ball-game", nonce)[0], "https://alpha.dola.site/ball-game/")
        page = b"original page"
        proof = b""
        redirect = False

        async def index(_):
            return web.Response(body=page)

        async def marker(_):
            if redirect:
                raise web.HTTPFound("/elsewhere")
            return web.Response(body=proof)

        async def elsewhere(_):
            self.fail("Verification followed a redirect")

        app = web.Application()
        app.router.add_get("/ball-game/", index)
        app.router.add_get("/proof", marker)
        app.router.add_get("/elsewhere", elsewhere)
        async with TestServer(app) as server, ClientSession(auto_decompress=False) as client:
            with patch("agent_manage.installation_website.website_urls", return_value=(
                server.make_url("/ball-game/"), server.make_url("/proof"),
            )):
                baseline = await website_baseline(client, "alpha", "/ball-game/", nonce)
                self.assertEqual(baseline, hashlib.sha256(page).hexdigest())
                proof = f"{nonce}\n{baseline}\n".encode()
                self.assertFalse(await verify_installation_website(client, "alpha", "/ball-game/", nonce, baseline))
                page = b"new installation output"
                self.assertFalse(await verify_installation_website(client, "alpha", "/ball-game/", nonce, baseline))
                proof = f"{nonce}\n{hashlib.sha256(page).hexdigest()}\n".encode()
                self.assertTrue(await verify_installation_website(client, "alpha", "/ball-game/", nonce, baseline))
                redirect = True
                self.assertFalse(await verify_installation_website(client, "alpha", "/ball-game/", nonce, baseline))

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
            pools = SimpleNamespace(admits=lambda instance, token: instance == "alpha" and token == current)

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
            self.assertEqual(store.get("alpha", "setup-1")["phase"], "verifying")
            current = generation
            with patch(target, new=AsyncMock(return_value=True)):
                await run_installation_batch(store, pools, None)
            self.assertEqual(store.get("alpha", "setup-1")["phase"], "installed")
            self.assertEqual(store.websites("alpha")[0]["installation_id"], "setup-1")
