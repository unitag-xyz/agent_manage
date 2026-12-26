"""Opt-in private WSS -> real DSH -> loopback SSE provider. No paid inference."""

import asyncio
import json
import os
import tempfile
import unittest
import unittest.mock
import uuid
from pathlib import Path


@unittest.skipUnless(
    os.environ.get("DSH_TEST_DEPENDENCIES"), "requires pinned DSH and server extra"
)
class DshChat2Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from aiohttp import ClientSession, UnixConnector, web
        from aiohttp.test_utils import TestServer

        from agent_manage.server import build_service, create_app

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.calls = 0
        self.release = asyncio.Event()

        async def complete(request):
            self.assertEqual(request.headers["Authorization"], "Bearer fixture")
            self.calls += 1
            self.last_request = await request.json()
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)

            async def chunk(delta, finish=None):
                payload = {
                    "id": "call",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "fixture",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                if finish:
                    prompt_tokens = getattr(self, "reported_input", 11)
                    payload["usage"] = {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": 2,
                        "total_tokens": prompt_tokens + 2,
                    }
                await resp.write(("data: " + json.dumps(payload) + "\n\n").encode())

            if getattr(self, "setup_run", False):
                flow = os.environ.get("DSH_SETUP_FLOW")
                calls = (["setup_read","install_bound_template",None,"setup_status","setup_read","setup_edit","install_bound_template"]
                         if flow == "repair" else ["setup_read","setup_edit","install_bound_template"]
                         if flow == "guide" else ["install_bound_template"])
                name = calls[self.calls-1] if self.calls <= len(calls) else None
            else:
                name = None
            if name:
                self.assertIn(name, json.dumps(self.last_request["tools"]))
                messages = self.last_request["messages"]
                args = {}
                if name == "setup_read":
                    args["path"] = "install.md" if self.calls == 1 else "app.json"
                if name == "setup_edit":
                    import re
                    content = str(messages[-1]["content"])
                    if flow == "repair":
                        args = {"path":"app.json","sha256":re.search(r"[0-9a-f]{64}",content)[0],
                                "before":"pending","replacement":"configured"}
                    else:
                        args = {"path":"install.sh","sha256":"absent","before":"",
                                "replacement":json.loads(content)["text"].split("commands and start the site:\n",1)[1]}
                if flow == "repair" and self.calls == 5:
                    receipt = json.loads(messages[-1]["content"])
                    self.assertEqual((receipt["status"],receipt["attempt"],receipt["exitCode"]),("repairable",1,23))
                if flow == "repair" and self.calls == 7:
                    args["after"] = 1
                await self.release.wait()
                await chunk({"role":"assistant","tool_calls":[{"index":0,"id":f"call_setup_{self.calls}","type":"function",
                             "function":{"name":name,"arguments":json.dumps(args)}}]})
                await chunk({}, "tool_calls")
                await resp.write(b"data: [DONE]\n\n")
                return resp
            if getattr(self, "question", False) and self.calls == 1:
                self.assertIn(
                    "ask_user_question", json.dumps(self.last_request["tools"])
                )
                args = {
                    "questions": [
                        {
                            "id": "colour",
                            "question": "Choose a colour",
                            "options": [{"label": "Red"}, {"label": "Green"}],
                        }
                    ]
                }
                await chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_question",
                                "type": "function",
                                "function": {
                                    "name": "ask_user_question",
                                    "arguments": json.dumps(args),
                                },
                            }
                        ],
                    }
                )
                await chunk({}, "tool_calls")
                await resp.write(b"data: [DONE]\n\n")
                return resp
            if getattr(self, "png_tool", None) and self.calls <= (2 if self.image_failure else 1):
                self.assertIn(self.png_tool, json.dumps(self.last_request["tools"]))
                params = {"prompt": "fixture"} if self.png_tool == "image_generate" else {"path": "projects/output.png"}
                await chunk({"role": "assistant", "tool_calls": [{
                    "index": 0, "id": f"call_png_{self.calls}", "type": "function",
                    "function": {"name": self.png_tool, "arguments": json.dumps(params)},
                }]})
                await chunk({}, "tool_calls")
                await resp.write(b"data: [DONE]\n\n")
                return resp
            if getattr(self, "delivery", False) and self.calls == 1:
                self.assertIn(
                    "deliver_text_file", json.dumps(self.last_request["tools"])
                )
                self.assertIn(
                    "source-marker", json.dumps(self.last_request["messages"])
                )
                await chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_test",
                                "type": "function",
                                "function": {
                                    "name": "deliver_text_file",
                                    "arguments": json.dumps(
                                        {"name": "result.md", "text": "result-marker"}
                                    ),
                                },
                            }
                        ],
                    }
                )
                await chunk({}, "tool_calls")
                await resp.write(b"data: [DONE]\n\n")
                return resp
            if getattr(self, "burst", False):
                await chunk({"role": "assistant", "reasoning_content": "plan"})
                for _ in range(1500):
                    await chunk({"content": "x"})
            else:
                await chunk({"role": "assistant", "content": "hello"})
            await self.release.wait()
            try:
                await chunk({"content": " world"})
                await chunk({}, "stop")
                await resp.write(b"data: [DONE]\n\n")
            except ConnectionError:
                pass
            return resp

        mock = web.Application()
        mock.router.add_post("/v1/chat/completions", complete)
        self.image_failure = self._testMethodName == "test_no_image_retry_after_unknown_outcome"
        if self.image_failure or self._testMethodName == "test_large_generated_image_delivery":
            import base64

            self.submissions = []

            async def catalog(request):
                return web.json_response({"content": {"models": {"providers": {
                    "openai": {"models": [{"id": "gpt-image-2"}]}}}}})

            async def generate(request):
                self.assertEqual(request.headers["Authorization"], "Bearer fixture")
                self.submissions.append(await request.json())
                if self.image_failure:
                    return web.Response(status=503)
                return web.json_response({"data": [{"b64_json": base64.b64encode(self.png).decode()}]})

            mock.router.add_get("/catalog", catalog)
            mock.router.add_post("/v1/images/generations", generate)
        self.external = (
            os.environ.get("DSH_CHAT2_CONTAINER_GATE") == "1"
            and self._testMethodName == "test_shared_generation_relays"
        )
        self.provider = (
            TestServer(mock, host="0.0.0.0", port=18080)
            if self.external
            else TestServer(mock)
        )
        await self.provider.start_server()
        self.addAsyncCleanup(self.provider.close)
        home = self.root / "native"
        in_instance = self._testMethodName == "test_bound_setup_wss" and os.environ.get("DSH_SETUP_ARCHIVE")
        if in_instance:
            home = Path("/var/lib/unitag-dsh")
        home.mkdir(mode=0o700,exist_ok=bool(in_instance))
        cfg = home / ("chat2.json" if in_instance else "policy.json")
        cfg.write_text(
            json.dumps(
                {
                    "dependencies": os.environ["DSH_TEST_DEPENDENCIES"],
                    "key": "fixture",
                    "model": {
                        "api": "openai-completions",
                        "id": "fixture",
                        "vision": True,
                        "contextWindow": 1000000,
                        "baseUrl": str(self.provider.make_url("/v1")),
                        "alternatives": [
                            {
                                "id": "fixture-2",
                                "contextWindow": 400000,
                                "reasoningEfforts": {"low": "low", "high": "high"},
                            }
                        ],
                    },
                    "agents": {"alpha": {"instructions": "fixture only"}, "beta": {}},
                }
            )
        )
        cfg.chmod(0o600)
        if self._testMethodName == "test_bound_setup_wss" and os.environ.get("DSH_SETUP_ARCHIVE"):
            import hashlib, subprocess, sys
            from agent_manage.adapters.dsh.v0_2_2_rc1 import execution
            source = Path(os.environ["DSH_SETUP_ARCHIVE"])
            self.digest = hashlib.sha256(source.read_bytes()).hexdigest()
            self.agent = os.environ["DSH_SETUP_AGENT"]
            helper = Path(execution.__file__).with_name("install_host.py")
            cli = json.loads(subprocess.check_output([sys.executable, "-I", str(helper), str(home),
                "create-instance", self.agent, self.agent, str(source), self.digest, "local-setup"],
                env={**os.environ, "UNITAG_HOST_INSTALL_HANDOFF":"1","UNITAG_DSH_INSTALL_INSTANCE":"one",
                     "UNITAG_DSH_INSTALL_GENERATION":"a"*64}))
            [self.handoff] = cli["result"]["installationHandoff"]
            config = json.loads(cfg.read_text())
            del config["agents"]
            cfg.write_text(json.dumps({**config, "installedRoster":True}))
        if self._testMethodName in ("test_installed_agent_appears_while_another_run_streams",
                                    "test_large_workspace_image_delivery",
                                    "test_large_generated_image_delivery",
                                    "test_no_image_retry_after_unknown_outcome",
                                    "test_initial_open_survives_lost_ack",
                                    "test_model_refresh_waits_for_work_and_keeps_history"):
            if not Path("/opt/unitag-dsh/agent_manage/dsh_installation.py").is_file():
                self.skipTest("requires the pinned DSH Host package converter")
            config = json.loads(cfg.read_text())
            del config["agents"]
            cfg.write_text(json.dumps({**config, "installedRoster": True}))
            self.install_fixture(home, "alpha", "create-instance")
        self.service = build_service(
            {
                "stateDirectory": str(self.root / "manager"),
                "runtimes": [
                    {
                        "id": "one",
                        "environmentId": "test",
                        "configPath": str(cfg),
                        "engine": "dsh",
                    }
                ],
            }
        )
        from agent_manage.platform_runtime import PlatformRuntimePool

        self.binding = "a" * 64
        pool = PlatformRuntimePool(
            self.root / "platform",
            self.service.auth.audience,
            {
                "instanceIdentify": "one",
                "bindingId": self.binding,
                "mountRoot": str(home),
                "engine": "dsh",
                "entryBindings": [
                    {
                        "nativeAgentId": "alpha",
                        "platformAgentIdentify": "installed-alpha",
                        "installationId": "install-1",
                    }
                ],
            },
        )
        self.platform_pool = pool
        runner = web.AppRunner(create_app(self.service, pool))
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        socket = str(self.root / "manager.sock")
        await web.UnixSite(runner, socket).start()
        self.client = ClientSession(
            base_url="http://manager", connector=UnixConnector(path=socket)
        )
        self.addAsyncCleanup(self.client.close)
        self.addCleanup(self.release.set)

    async def ws(self, agents=None):
        ticket = self.service.auth.issue_ticket(
            issuer="test",
            subject="owner",
            runtime_ids=["one"],
            actions=["*"],
            agent_ids=agents or ["*"],
        )
        ws = await self.client.ws_connect("/v1/ws")
        self.addAsyncCleanup(ws.close)
        await ws.send_json({"type": "auth", "ticket": ticket})
        self.assertEqual("hello", (await ws.receive_json(timeout=5))["type"])
        return ws

    @unittest.skipUnless(os.environ.get("DSH_SETUP_ARCHIVE"), "requires isolated setup gate")
    async def test_bound_setup_wss(self):
        import hashlib, http.client
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from unittest.mock import patch
        from agent_manage.adapters.dsh.platform_host import DshPlatformHost
        from agent_manage.adapters.dsh.setup_job import job_key
        from agent_manage.adapters.dsh.v0_2_2_rc1.instance_setup import request
        from agent_manage.core.agent_installations import InstallationStore
        from agent_manage.core.instance_profiles import InstanceProfileStore
        from agent_manage.host_installation_worker import run_installation_batch
        self.setup_run = True
        key = job_key("one",self.binding,"local-setup",self.agent,self.digest)
        # This native-runtime unit gate has no Host relay. The DockerManager order gate tests the real wire.
        async def local_receipt(pool,row):
            self.assertEqual(row["package_sha256"],self.digest)
            return await asyncio.to_thread(request,key,{"op":"status"})
        mock = patch("agent_manage.adapters.dsh.setup_job.status",local_receipt)
        mock.start()
        self.addCleanup(mock.stop)
        ws = await self.ws()
        store = InstallationStore(InstanceProfileStore(self.root / "profiles"))
        host = DshPlatformHost({"instanceIdentify":"one","bindingId":self.binding,"entryBindings":[
            {"nativeAgentId":self.agent,"platformAgentIdentify":self.agent,"installationId":"install-1"}]},
            self.root / "native", None)
        pool = SimpleNamespace(engine="dsh", host=host, acquire=AsyncMock(), release=AsyncMock(),
                               runtime_service=AsyncMock(return_value=self.service))
        pools = SimpleNamespace(select=lambda *_: pool, admits=lambda *_: True)
        def http(path, method="GET", data=None, headers=None):
            from http.client import HTTPConnection
            c = HTTPConnection("site", 80, timeout=3)
            try:
                c.request(method, path, body=data, headers={"Host":"one.dola.site", **(headers or {})})
                r = c.getresponse()
                return r.status, r.read(1048577), dict(r.getheaders())
            finally:
                c.close()
        before = http("/")[0:2]
        self.assertEqual(http("/neighbour/")[0:2], (200,b"neighbour"))
        class Probe:
            async def fingerprint(_, instance, path, *, baseline):
                def fetch():
                    try:
                        status, body, _ = http(path)
                        if status == 200 and len(body) <= 1048576:
                            return hashlib.sha256(body).hexdigest()
                        if baseline and status == 404:
                            return "absent"
                    except OSError:
                        pass
                return await asyncio.to_thread(fetch)
        probe = Probe()
        store.accept("one","local-setup",self.agent,self.digest,self.handoff.get("publicPath"),
                     dispatch=(self.binding,self.agent,self.handoff["inputs"]))
        seen = set()
        threads, runs = set(), set()
        for _ in range(400):
            await run_installation_batch(store,pools,probe)
            row = store.get("one","local-setup")
            if row["thread_id"]:
                threads.add(row["thread_id"])
            if row["run_id"]:
                runs.add(row["run_id"])
            if row["thread_id"] and not self.release.is_set():
                await self.rpc(ws,"events.subscribe",threadId=row["thread_id"])
                self.release.set()
            if row["phase"] in ("installed","failed"):
                break
            if row["phase"] == "verifying" and os.environ["DSH_SETUP_EXPECT"] == "verifying":
                if request(key,{"op":"status"}).get("status") == "complete":
                    break
            await asyncio.sleep(.05)
        self.assertEqual(row["phase"],os.environ["DSH_SETUP_EXPECT"],row)
        self.assertEqual(bool(store.websites("one")), row["phase"] == "installed")
        if row["phase"] != "installed":
            self.assertEqual(http(self.handoff["publicPath"])[0],404)
        self.assertEqual(http("/")[0:2], before)
        self.assertEqual(http("/neighbour/")[0:2], (200,b"neighbour"))
        if os.environ.get("DSH_SETUP_ZIWEI") == "1" and row["phase"] == "installed":
            from html.parser import HTMLParser
            prefix = self.handoff["publicPath"]
            class Assets(HTMLParser):
                urls = []
                def handle_starttag(self, tag, attrs):
                    attrs = dict(attrs)
                    if tag == "script" or (tag == "link" and attrs.get("rel") == "stylesheet"):
                        self.urls.append(attrs.get("src") or attrs["href"])
            p = Assets()
            p.feed(http(prefix)[1].decode())
            self.assertEqual(set(p.urls),{prefix+"style.css",prefix+"app.js"})
            for url in p.urls:
                self.assertEqual(http(url)[0],200)
            js = http(prefix+"app.js")[1]
            self.assertNotIn(b"'/api/",js)
            self.assertIn(("'"+prefix+"api/auth/status").encode(),js)
            self.assertEqual(http(prefix+"api/health")[0],200)
            self.assertTrue(json.loads(http(prefix+"api/auth/status")[1])["required"])
            self.assertEqual(http(prefix+"api/charts")[0],401)
            self.assertEqual(http("/api/health")[0],404)
            for origin, expected in (("https://unrelated.invalid",403),("https://one.dola.site",200)):
                status, _, headers = http(prefix+"api/auth/login","POST",
                    json.dumps({"username":"ziwei","password":"ziwei123"}),
                    {"Origin":origin,"Content-Type":"application/json"})
                self.assertEqual(status,expected)
                if status == 200:
                    cookie = headers["Set-Cookie"]
                    self.assertIn("Path="+prefix+";",cookie)
                    self.assertEqual(http(prefix+"api/charts",headers={"Cookie":cookie.split(";")[0]})[0],200)
        repair = os.environ.get("DSH_SETUP_FLOW") == "repair"
        self.assertEqual(len(threads),1)
        self.assertEqual(len(runs),2 if repair else 1)
        calls = 8 if repair else 4 if os.environ.get("DSH_SETUP_FLOW") == "guide" else 2
        self.assertEqual(self.calls,calls)
        for _ in range(100):
            frame = await ws.receive_json(timeout=3)
            seen.add(frame.get("type"))
            if "run.activity" in seen and "message.snapshot" in seen:
                break
        self.assertIn("run.activity",seen)
        self.assertIn("message.snapshot",seen)
        self.setup_run = False
        thread = await self.rpc(ws,"threads.get",threadId=row["thread_id"])
        await self.op(ws,"runs.create",threadId=row["thread_id"],expectedCurrentSegmentId=thread["currentSegmentId"],
                      message="install_bound_template")
        for _ in range(100):
            if self.calls > calls:
                break
            await asyncio.sleep(.03)
        self.assertNotIn("install_bound_template",json.dumps(self.last_request["tools"]))
        self.assertNotIn("setup_edit",json.dumps(self.last_request["tools"]))

    def install_fixture(self, root, name, mode):
        import subprocess
        import sys
        import zipfile
        from agent_manage.adapters.dsh.v0_2_2_rc1 import execution

        source = root / (name + ".zip")
        with zipfile.ZipFile(source, "w") as out:
            out.writestr("template.yaml", '{"version":"1"}')
            out.writestr("SOUL.md", "Role: " + name)
        helper = Path(execution.__file__).with_name("install_host.py")
        answer = subprocess.check_output([sys.executable, "-I", str(helper), str(root),
                                          mode, name, name, str(source), "", "cmd-" + name])
        self.assertIn("result", json.loads(answer))

    async def test_installed_agent_appears_while_another_run_streams(self):
        ws = await self.ws()
        [first] = (await self.rpc(ws, "agents.list"))["items"]
        peer = await self.ws()
        left, right = await asyncio.gather(self.rpc(ws, "chat.sidebar"),
                                           self.rpc(peer, "threads.list", agentId=first["agentId"]))
        [t] = left["items"][0]["items"]
        self.assertEqual(right["items"], [t])
        self.assertTrue(t["isMain"])
        self.assertFalse(t["canDelete"])
        tid = t["threadId"]
        detail, history = await asyncio.gather(self.rpc(ws, "threads.get", threadId=tid),
            self.rpc(peer, "messages.list", threadId=tid, segmentId=t["currentSegmentId"]))
        self.assertEqual(detail["currentSegmentId"], t["currentSegmentId"])
        self.assertEqual(history["items"], [])
        models = await self.rpc(ws, "threads.models.list", threadId=tid)
        self.assertEqual(models["modelId"], "unipay-fun/fixture")
        self.assertEqual(self.calls, 0)
        await self.rpc(ws, "events.subscribe", threadId=t["threadId"])
        run = await self.op(ws, "runs.create", threadId=t["threadId"],
                            expectedCurrentSegmentId=t["currentSegmentId"], message="stay active")
        while (await ws.receive_json(timeout=12)).get("type") != "message.snapshot":
            pass
        await asyncio.to_thread(self.install_fixture, self.root / "native", "beta", "add-agent")
        rows = (await self.rpc(ws, "chat.sidebar"))["items"]
        [second] = [r for r in rows if r["agentId"] != first["agentId"]]
        self.assertEqual(second["templateIdentify"], "beta")
        [other] = second["items"]
        self.assertTrue(other["isMain"])
        extra = await self.op(ws, "threads.create", agentId=second["agentId"])
        self.assertFalse(extra["isMain"])
        self.assertNotEqual(other["threadId"], t["threadId"])
        self.assertEqual((await self.rpc(ws, "threads.get", threadId=t["threadId"]))["runActivity"]["activeRunId"], run["runId"])
        self.release.set()
        await self.op(ws, "runs.create", threadId=other["threadId"],
                      expectedCurrentSegmentId=other["currentSegmentId"], message="hello beta")
        for _ in range(100):
            if all([(await self.rpc(ws, "threads.get", threadId=x))["runActivity"]["activeRunId"] is None
                    for x in (t["threadId"], other["threadId"])]):
                break
            await asyncio.sleep(.05)
        for thread in (t, other):
            messages = (await self.rpc(ws, "messages.list", threadId=thread["threadId"],
                                       segmentId=thread["currentSegmentId"]))["items"]
            self.assertEqual(messages[-1]["content"][0]["text"], "hello world")

    def store_models(self, policy, default, *others):
        config = json.loads(policy.read_text())
        config["model"] = {**{k: config["model"][k] for k in ("api", "baseUrl")}, "id": default,
                           "contextWindow": 400000,
                           "alternatives": [{"id": o, "contextWindow": 400000} for o in others]}
        policy.write_text(json.dumps(config))

    async def finished(self, ws, run, **p):
        for _ in range(150):
            value = await self.rpc(ws, "runs.get", runId=run["runId"], **p)
            if value["status"] not in ("running", "cancel_requested"):
                return value["status"]
            await asyncio.sleep(.03)
        self.fail("run did not finish")

    async def test_model_refresh_waits_for_work_and_keeps_history(self):
        from agent_manage.adapters.dsh.v0_2_2_rc1 import client

        policy = self.root / "native" / "policy.json"
        ws = await self.ws()
        [t] = (await self.rpc(ws, "chat.sidebar"))["items"][0]["items"]
        tid = t["threadId"]
        await self.op(ws, "threads.models.update", threadId=tid, modelId="fixture-2")
        await self.op(ws, "threads.thinking.update", threadId=tid, thinkingLevel="high")
        run = await self.op(ws, "runs.create", threadId=tid, message="stay active",
                            expectedCurrentSegmentId=t["currentSegmentId"])
        native = self.service.adapter("one").client
        first = native.proc
        self.assertEqual(await native.refresh_model(), "current")
        self.store_models(policy, "fixture-3", "fixture")
        with unittest.mock.patch.object(client, "REFRESH_POLL", .05):
            self.assertEqual(await native.refresh_model(), "busy")
            await asyncio.sleep(.3)
            self.assertIs(native.proc, first)
            self.assertEqual((await self.rpc(ws, "runs.get", runId=run["runId"]))["status"], "running")
            self.release.set()
            self.assertEqual(await self.finished(ws, run), "completed")
            await asyncio.wait_for(native.refresh_task, 20)
        self.assertIsNot(native.proc, first)
        # The withdrawn choice falls back to the new default instead of failing every message.
        models = await self.rpc(ws, "threads.models.list", threadId=tid)
        self.assertEqual((models["modelId"], models["usesDefault"]), ("unipay-fun/fixture-3", True))
        self.assertEqual([m["modelId"] for m in models["items"]], ["unipay-fun/fixture-3", "unipay-fun/fixture"])
        self.assertIsNone((await self.rpc(ws, "threads.thinking.get", threadId=tid))["thinkingLevel"])
        # Requests racing a replacement wait for the new worker.
        self.store_models(policy, "fixture-4", "fixture")
        state, page = await asyncio.gather(native.refresh_model(), self.rpc(
            ws, "messages.list", threadId=tid, segmentId=t["currentSegmentId"]))
        self.assertEqual((state, len(page["items"])), ("applied", 2))
        run = await self.op(ws, "runs.create", threadId=tid, message="after refresh",
                            expectedCurrentSegmentId=t["currentSegmentId"])
        self.assertEqual(await self.finished(ws, run), "completed")
        self.assertEqual(self.last_request["model"], "fixture-4")
        self.assertIn("stay active", json.dumps(self.last_request["messages"]))
        # A list the worker rejects leaves the previous one in service.
        self.store_models(policy, "fixture", "bad", "bad")
        self.assertEqual(await native.refresh_model(), "failed")
        kept = native.proc
        await native.start()
        self.assertTrue(native.refresh_task.done())
        self.assertIs(native.proc, kept)
        self.assertEqual(await native.refresh_model(), "failed")
        models = await self.rpc(ws, "threads.models.list", threadId=tid)
        self.assertEqual(models["modelId"], "unipay-fun/fixture-4")
        run = await self.op(ws, "runs.create", threadId=tid, message="still here",
                            expectedCurrentSegmentId=t["currentSegmentId"])
        self.assertEqual(await self.finished(ws, run), "completed")

    async def refresh_through_relay(self, ws, relay, root, tid):
        """The command, the running relay and the shared Manager agree within one generation."""
        from agent_manage.adapters.dsh.v0_2_2_rc1 import client, execution

        sockets = root / "chat"
        sockets.mkdir(mode=0o700)
        (sockets / (self.binding + ".sock")).symlink_to(root / "r" / self.binding / "dsh.sock")
        cli = execution.Local(False, root / "private-one")
        cli.policy, cli.relays = root / "private-one/policy.json", sockets
        route = json.loads(cli.policy.read_text())["model"]["baseUrl"]
        payload = {"content": {"models": {"providers": {"p": {"api": "openai-completions", "baseUrl": route,
                   "models": [{"id": "fixture"}, {"id": "fixture-9", "contextWindow": 400000}]}}}}}
        pid = relay.native.proc.pid
        with (unittest.mock.patch.object(execution, "shop_gateway", return_value=(unittest.mock.Mock(), "shop")),
              unittest.mock.patch.object(execution, "fetch_catalog", return_value=payload)):
            result = await asyncio.to_thread(cli.update_model_catalog)
        self.assertEqual((result["applied"], result["added"], result["removed"]),
                         ("now", ["p/fixture-9"], ["unipay-fun/fixture-2"]))
        self.assertNotEqual(relay.native.proc.pid, pid)
        ids = ["unipay-fun/fixture", "unipay-fun/fixture-9"]
        self.assertEqual([m["modelId"] for m in (await self.rpc(ws, "threads.models.list", threadId=tid))["items"]], ids)
        await self.op(ws, "threads.models.update", threadId=tid, modelId="unipay-fun/fixture-9")
        # A new connection passes the generation check with the refreshed list.
        await ws.close()
        ws = await self.platform_ws()
        self.assertEqual("hello", (await ws.receive_json(timeout=10))["type"])
        self.assertEqual((await self.rpc(ws, "threads.models.list", threadId=tid))["modelId"], "unipay-fun/fixture-9")
        thread = await self.rpc(ws, "threads.get", threadId=tid)
        run = await self.op(ws, "runs.create", threadId=tid, message="new model",
                            expectedCurrentSegmentId=thread["currentSegmentId"])
        self.assertEqual(await self.finished(ws, run), "completed")
        self.assertEqual(self.last_request["model"], "fixture-9")
        # Providers read in the container reach the Manager with the first list that needs them.
        native = relay.native
        labels = {"fixture-9": "Fixture Nine"}, {"fixture": "deepseek", "fixture-9": "google"}
        native.names, native.names_task, native.names_expiry = {}, None, 0
        with (unittest.mock.patch.object(client, "shop_gateway", return_value=True),
              unittest.mock.patch.object(client, "discover_labels", return_value=labels)):
            models = await self.rpc(ws, "threads.models.list", threadId=tid)
        self.assertEqual((models["modelId"], [(m["modelId"], m["name"]) for m in models["items"]]),
                         ("google/fixture-9", [("deepseek/fixture", "fixture"), ("google/fixture-9", "Fixture Nine")]))
        self.assertEqual((await self.rpc(ws, "threads.thinking.get", threadId=tid))["modelId"], "google/fixture-9")
        # A page opened earlier may still send the reference it was shown.
        for sent, model in (("deepseek/fixture", "deepseek/fixture"), ("unipay-fun/fixture-9", "google/fixture-9")):
            await self.op(ws, "threads.models.update", threadId=tid, modelId=sent)
            self.assertEqual((await self.rpc(ws, "threads.models.list", threadId=tid))["modelId"], model)
        await ws.close()
        ws = await self.platform_ws()
        self.assertEqual("hello", (await ws.receive_json(timeout=10))["type"])
        self.assertEqual((await self.rpc(ws, "threads.models.list", threadId=tid))["modelId"], "google/fixture-9")
        run = await self.op(ws, "runs.create", threadId=tid, message="native id",
                            expectedCurrentSegmentId=thread["currentSegmentId"])
        self.assertEqual(await self.finished(ws, run), "completed")
        self.assertEqual(self.last_request["model"], "fixture-9")

    async def test_initial_open_survives_lost_ack(self):
        from unittest.mock import patch
        from agent_manage.adapters.dsh.v0_2_2_rc1 import adapter

        ws = await self.ws()
        [group] = (await self.rpc(ws, "chat.sidebar"))["items"]
        [t] = group["items"]
        args = {"threadId": t["threadId"]}
        native = self.service.adapters["one"]
        with patch.object(adapter, "mark_initial_open", side_effect=OSError("lost ack")):
            with self.assertRaisesRegex(OSError, "lost ack"):
                await native.invoke("threads.get", args)
        await native.client.close()
        exchange = native.client.exchange
        async def old_worker(method, params):
            return await exchange(method, {k: v for k, v in params.items() if k != "initial"})
        with patch.object(native.client, "exchange", old_worker):
            detail = await self.rpc(ws, "threads.get", **args)
        self.assertEqual(detail["currentSegmentId"], t["currentSegmentId"])
        again = await self.ws()
        self.assertEqual((await self.rpc(again, "threads.list", agentId=group["agentId"]))["items"], [t])
        self.assertEqual(self.calls, 0)

    async def rpc(self, ws, m, **p):
        key = uuid.uuid4().hex
        await ws.send_json(
            {
                "type": "request",
                "requestId": key,
                "method": m,
                "params": {"runtimeId": "one", **p},
            }
        )
        while True:
            msg = await ws.receive_json(timeout=12)
            if msg.get("requestId") == key:
                self.assertTrue(msg["ok"], msg)
                return msg["result"]

    async def op(self, ws, m, **p):
        p.setdefault("clientRequestId", uuid.uuid4().hex)
        ack = await self.rpc(ws, m, **p)
        for _ in range(300):
            value = await self.rpc(
                ws,
                "operations.get",
                operationId=ack["operationId"],
                runtimeId=p.get("runtimeId", "one"),
            )
            if value["status"] == "completed":
                return value["result"]
            self.assertIn(value["status"], ("accepted", "queued", "running"), value)
            await asyncio.sleep(0.02)
        self.fail("operation did not complete")

    async def test_burst_snapshots_reach_subscriber_before_and_at_end(self):
        self.burst = True
        a, b = await self.ws(), await self.ws()
        agent = (await self.rpc(a, "agents.list"))["items"][0]["agentId"]
        t = await self.op(a, "threads.create", agentId=agent)
        await self.rpc(b, "events.subscribe", threadId=t["threadId"])
        run = await self.op(a, "runs.create", threadId=t["threadId"],
                            expectedCurrentSegmentId=t["currentSegmentId"], message="burst")
        lengths = []
        while True:
            event = await b.receive_json(timeout=8)
            self.assertNotEqual(event["type"], "resync_required")
            if event["type"] == "run.updated" and event["run"]["status"] == "completed":
                break
            if event["type"] != "message.snapshot":
                continue
            self.assertEqual(event["runId"], run["runId"])
            blocks = event["message"]["content"]
            body = "".join(q["text"] for q in blocks if q["type"] == "text")
            lengths.append(len(body))
            if len(body) == 1500:
                self.release.set()
        self.assertTrue(self.release.is_set())
        self.assertEqual(body, "x" * 1500 + " world")
        self.assertEqual(lengths, sorted(set(lengths)))
        self.assertLess(len(lengths), 100)

    async def test_queue_overflow_notifies_runtime_and_allows_resubscribe(self):
        ws = await self.platform_ws()
        agent = (await ws.receive_json(timeout=12))["platformAgentId"]
        t = await self.op(ws, "threads.create", agentId=agent)
        tid = t["threadId"]
        await self.rpc(ws, "events.subscribe", threadId=tid)
        await self.rpc(ws, "sessions.subscribe")
        service, = self.platform_pool.services.values()
        # publish() is synchronous up to the next event-loop turn, so the pump
        # cannot consume the burst until it has exceeded the queue limit.
        for size, count in [(1, 65), (600000, 2)]:
            for _ in range(count):
                await service.publish("one", tid, {"type": "message.snapshot", "message": "x" * size})
            notice = await ws.receive_json(timeout=3)
            self.assertEqual((notice["type"], notice["reason"], notice.get("runtimeId")),
                             ("resync_required", "slow_consumer", "one"))
            self.assertIsNone(notice.get("threadId"))
            await self.rpc(ws, "sessions.subscribe")
            await self.rpc(ws, "events.subscribe", threadId=tid)
            await service.publish("one", tid, {"type": "message.snapshot", "message": "after"})
            self.assertEqual((await ws.receive_json(timeout=3))["message"], "after")

    async def test_stream_reconnect_replay_cancel_and_archive(self):
        a, b = await self.ws(), await self.ws()
        agents = (await self.rpc(a, "agents.list"))["items"]
        alpha = agents[0]["agentId"]
        scoped = await self.ws([alpha])
        sidebar = await self.rpc(scoped, "chat.sidebar")
        self.assertEqual([alpha], [r["agentId"] for r in sidebar["items"]])
        thread = await self.op(a, "threads.create", agentId=alpha, title="first")
        t, s = thread["threadId"], thread["currentSegmentId"]
        other = await self.op(a, "threads.create", agentId=alpha)
        selected = await self.op(
            a, "threads.models.update", threadId=t, modelId="fixture-2"
        )
        self.assertFalse(selected["usesDefault"])
        self.assertEqual(
            (await self.rpc(a, "threads.models.list", threadId=other["threadId"]))[
                "modelId"
            ],
            "unipay-fun/fixture",
        )
        await self.op(a, "threads.thinking.update", threadId=t, thinkingLevel="low")
        self.assertEqual(
            (await self.rpc(a, "threads.thinking.get", threadId=t))["thinkingLevel"],
            "low",
        )
        self.assertTrue(
            (await self.op(a, "threads.models.update", threadId=t, modelId=None))[
                "usesDefault"
            ]
        )
        await self.rpc(b, "events.subscribe", threadId=t)
        p = {
            "threadId": t,
            "expectedCurrentSegmentId": s,
            "message": "test one",
            "clientRequestId": "one",
        }
        r = await self.op(a, "runs.create", **p)
        while True:
            frame = await b.receive_json(timeout=8)
            if frame.get("type") == "message.snapshot":
                self.assertEqual(frame["message"]["content"][0]["text"], "hello")
                break
        await a.close()
        await b.close()
        c = await self.ws()
        self.assertEqual(
            (await self.rpc(c, "threads.get", threadId=t))["runActivity"][
                "activeRunId"
            ],
            r["runId"],
        )
        await self.rpc(c, "events.subscribe", threadId=t)
        self.assertEqual((await self.op(c, "runs.create", **p))["runId"], r["runId"])
        self.assertEqual(self.calls, 1)
        self.release.set()
        while True:
            f = await c.receive_json(timeout=10)
            if f.get("run", {}).get("status") == "completed":
                break
        h = await self.rpc(c, "messages.list", threadId=t, segmentId=s)
        self.assertEqual([m["role"] for m in h["items"]], ["user", "assistant"])
        self.assertEqual("hello world", h["items"][-1]["content"][0]["text"])
        terminal = await self.rpc(c, "runs.get", runId=r["runId"])
        self.assertEqual(terminal["triggerMessageId"], h["items"][0]["id"])
        self.assertEqual(terminal["resultSync"], "ready")
        logs = await self.rpc(c, "sessions.usage.logs", threadId=t, segmentId=s)
        self.assertEqual(logs["logs"][-1]["messageId"], h["items"][-1]["id"])
        self.assertEqual(logs["logs"][-1]["usage"]["input"], 11)
        totals = (await self.rpc(c, "sessions.usage", threadId=t))["totals"]
        self.assertEqual(totals["input"], 11)
        self.assertEqual(totals["output"], 2)
        self.assertEqual(
            (await self.rpc(c, "sessions.usage.timeseries", threadId=t))["points"][0][
                "input"
            ],
            11,
        )
        self.release.clear()
        two = await self.op(c, "runs.create", **{**p, "clientRequestId": "two"})
        await self.op(c, "runs.cancel", runId=r["runId"])
        self.assertEqual(
            (await self.rpc(c, "runs.get", runId=two["runId"]))["status"], "running"
        )
        await self.op(c, "runs.cancel", runId=two["runId"])
        self.release.set()
        for _ in range(100):
            if (await self.rpc(c, "runs.get", runId=two["runId"]))[
                "status"
            ] == "cancelled":
                break
            await asyncio.sleep(0.03)
        else:
            self.fail("native cancellation was not confirmed")
        fresh = await self.op(c, "threads.reset", threadId=t)
        self.assertNotEqual(fresh["currentSegmentId"], s)
        old = await self.rpc(
            c, "messages.get", threadId=t, segmentId=s, messageId=h["items"][-1]["id"]
        )
        self.assertEqual(old["message"], h["items"][-1])

    async def platform_ws(
        self, installation="install-1", runtime="one", generation=None
    ):
        import time

        ws = await self.client.ws_connect("/v1/platform/ws")
        self.addAsyncCleanup(ws.close)
        await ws.send_json(
            {
                "type": "platform.bind",
                "runtimeId": runtime,
                "bindingId": generation or self.binding,
            }
        )
        await ws.send_json({"type": "auth", "ticket": "b" * 64})
        self.assertEqual("platform.redeem", (await ws.receive_json(timeout=6))["type"])
        await ws.send_json(
            {
                "type": "platform.grant",
                "runtimeId": runtime,
                "bindingId": generation or self.binding,
                "issuer": "test",
                "subject": "owner",
                "tenantId": "local",
                "agentIdentify": "installed-alpha",
                "nativeAgentId": "alpha",
                "installationId": installation,
                "actions": ["chat.instance"],
                "expiresAt": int(time.time() * 1000) + 120000,
            }
        )
        return ws

    async def test_platform_exchange_on_dedicated_runtime(self):
        bad = await self.platform_ws("another-install")
        self.assertEqual(
            "FORBIDDEN", (await bad.receive_json(timeout=6))["error"]["code"]
        )
        ws = await self.platform_ws()
        hello = await ws.receive_json(timeout=12)
        self.assertEqual(hello["type"], "hello")
        agent = hello["platformAgentId"]
        threads = await self.op(ws, "threads.create", agentId=agent)
        cap = await self.rpc(ws, "capabilities.get")
        self.assertIn("attachmentUploads", cap)
        data = b"test file" * 131073
        prepared = await self.rpc(
            ws,
            "attachments.prepare",
            threadId=threads["threadId"],
            relativePath="notes/test.bin",
            sizeBytes=len(data),
        )
        url = "/v1/platform/ws/attachments/" + prepared["attachmentId"]
        headers = {
            "Authorization": "Bearer " + prepared["uploadToken"],
            "X-Chat-Runtime-Id": "one",
            "X-Chat-Binding-Id": "f" * 64,
            "Content-Type": "application/octet-stream",
        }
        async with self.client.put(url, data=b"bad", headers=headers) as resp:
            self.assertEqual(resp.status, 401)
        headers["X-Chat-Binding-Id"] = self.binding
        from io import BytesIO

        async with self.client.put(url, data=BytesIO(data), headers=headers) as resp:
            self.assertEqual(resp.status, 204)
        self.release.set()
        run = await self.op(
            ws,
            "runs.create",
            threadId=threads["threadId"],
            expectedCurrentSegmentId=threads["currentSegmentId"],
            message="platform chat",
            attachmentIds=[prepared["attachmentId"]],
        )
        for _ in range(200):
            if (await self.rpc(ws, "runs.get", runId=run["runId"]))[
                "status"
            ] == "completed":
                break
            await asyncio.sleep(0.035)
        messages = await self.rpc(
            ws,
            "messages.list",
            threadId=threads["threadId"],
            segmentId=threads["currentSegmentId"],
        )
        self.assertEqual(messages["items"][-1]["content"][0]["text"], "hello world")
        ref = next(
            b for b in messages["items"][0]["content"] if b["type"] == "resource"
        )
        import base64
        import hashlib

        part = await self.rpc(
            ws, "resources.get", resourceId=ref["resourceId"], offset=200000, length=100
        )
        self.assertEqual(base64.b64decode(part["data"]), data[200000:200100])
        self.assertEqual(part["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(list((self.root / "native").glob(".unitag-upload-*")), [])
        await ws.close()

    @unittest.skipUnless(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        "needs disposable root-owned binding tree",
    )
    async def test_shared_generation_relays(self):
        import shutil

        from aiohttp import ClientSession, UnixConnector, web

        from agent_manage.adapters.dsh.relay import Relay
        from agent_manage.adapters.dsh.relay_link import LIMIT, open_bound
        from agent_manage.platform_runtime import SharedPlatformRuntimePool
        from agent_manage.server import build_service, create_app

        tmp = tempfile.TemporaryDirectory(dir="/run", prefix="ds")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        bindings, relays = root / "b", root / "r"
        bindings.mkdir()
        if self.external:
            relays = Path("/run/dsh-relays")
        else:
            relays.mkdir()
        servers = {}
        installed = not self.external and Path("/opt/unitag-dsh/agent_manage/dsh_installation.py").is_file()
        for instance, generation in (("one", self.binding), ("two", "c" * 64)):
            fake_mount = root / ("mount-" + instance)
            fake_mount.mkdir()  # No policy, executable or key can be read at the Host mount.
            native = root / ("private-" + instance)
            native.mkdir(mode=0o700)
            shutil.copy2(self.root / "native" / "policy.json", native / "policy.json")
            if installed:
                policy = native / "policy.json"
                config = json.loads(policy.read_text())
                del config["agents"]
                policy.write_text(json.dumps({**config, "installedRoster": True}))
                self.install_fixture(native, "alpha", "create-instance")
            spec = {
                "instanceIdentify": instance,
                "bindingId": generation,
                "mountRoot": str(fake_mount),
                "engine": "dsh",
                "entryBindings": [
                    {
                        "nativeAgentId": "alpha",
                        "platformAgentIdentify": "installed-alpha",
                        "installationId": "install-1",
                    }
                ],
            }
            (bindings / (instance + ".json")).write_text(json.dumps(spec))
            path = relays / generation / "dsh.sock"
            if self.external:
                for _ in range(150):
                    if path.is_socket():
                        break
                    await asyncio.sleep(0.1)
                self.assertTrue(path.is_socket())
                continue
            path.parent.mkdir(mode=0o700)
            relay = Relay(native / "policy.json", instance, generation, os.geteuid())
            self.addAsyncCleanup(relay.native.close)
            srv = await asyncio.start_unix_server(relay.handle, path, limit=LIMIT)
            self.addCleanup(srv.close)
            servers[instance] = relay
        with self.assertRaises((ValueError, ConnectionError)):
            await open_bound(
                relays / self.binding / "dsh.sock", "two", "c" * 64, "probe"
            )
        service = build_service({"stateDirectory": str(root / "manager")})
        pool = SharedPlatformRuntimePool(
            root / "manager",
            service.auth.audience,
            {"bindingDirectory": str(bindings), "relayDirectory": str(relays)},
        )
        runner = web.AppRunner(create_app(service, pool))
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        sock = str(root / "manager.sock")
        await web.UnixSite(runner, sock).start()
        self.client = ClientSession(
            base_url="http://manager", connector=UnixConnector(path=sock)
        )
        self.addAsyncCleanup(self.client.close)
        await self.test_platform_exchange_on_dedicated_runtime()
        a = await self.platform_ws()
        hello = await a.receive_json(timeout=15)
        rows = (await self.rpc(a, "chat.sidebar"))["items"][0]["items"]
        self.assertTrue(rows)
        b = await self.platform_ws(runtime="two", generation="c" * 64)
        beta_hello = await b.receive_json(timeout=15)
        self.assertEqual("hello", beta_hello["type"])
        other = await self.rpc(b, "chat.sidebar", runtimeId="two")
        self.assertTrue(all(row["totalCount"] == int(installed) for row in other["items"]))
        if installed:
            [initial] = other["items"][0]["items"]
            self.assertTrue(initial["isMain"])
            self.assertNotIn(initial["threadId"], {r["threadId"] for r in rows})
        await b.send_json(
            {
                "type": "request",
                "requestId": "wrong-thread",
                "method": "threads.get",
                "params": {"runtimeId": "two", "threadId": rows[0]["threadId"]},
            }
        )
        denied = await b.receive_json(timeout=5)
        self.assertEqual(denied["error"]["code"], "NOT_FOUND")
        tb = initial if installed else await self.op(
            b, "threads.create", runtimeId="two", agentId=beta_hello["platformAgentId"]
        )
        rb = await self.op(
            b,
            "runs.create",
            runtimeId="two",
            threadId=tb["threadId"],
            expectedCurrentSegmentId=tb["currentSegmentId"],
            message="second container",
        )
        for _ in range(150):
            if (await self.rpc(b, "runs.get", runtimeId="two", runId=rb["runId"]))[
                "status"
            ] == "completed":
                break
            await asyncio.sleep(0.03)
        history = await self.rpc(
            b,
            "messages.list",
            runtimeId="two",
            threadId=tb["threadId"],
            segmentId=tb["currentSegmentId"],
        )
        self.assertEqual(
            [m["content"][0]["text"] for m in history["items"]],
            ["second container", "hello world"],
        )
        if not self.external:
            self.assertNotEqual(
                servers["one"].native.proc.pid, servers["two"].native.proc.pid
            )
        self.assertNotIn(
            "baseUrl", json.dumps(pool.select("one", self.binding).host.target.manifest)
        )
        self.release.clear()
        thread = await self.op(a, "threads.create", agentId=hello["platformAgentId"])
        tid = thread["threadId"]
        run = await self.op(
            a,
            "runs.create",
            threadId=tid,
            expectedCurrentSegmentId=thread["currentSegmentId"],
            message="cross connection",
        )
        if installed:
            pid = servers["one"].native.proc.pid
            await asyncio.to_thread(self.install_fixture, root / "private-one", "extra", "add-agent")
            one = (await self.rpc(a, "chat.sidebar"))["items"]
            two = (await self.rpc(b, "chat.sidebar", runtimeId="two"))["items"]
            self.assertEqual({r["name"] for r in one}, {"alpha", "extra"})
            self.assertEqual({r["name"] for r in two}, {"alpha"})
            self.assertEqual(servers["one"].native.proc.pid, pid)
        await a.close()
        c = await self.platform_ws()
        self.assertEqual("hello", (await c.receive_json(timeout=10))["type"])
        self.assertEqual(
            (await self.rpc(c, "threads.get", threadId=tid))["runActivity"][
                "activeRunId"
            ],
            run["runId"],
        )
        self.release.set()
        for _ in range(150):
            if (await self.rpc(c, "runs.get", runId=run["runId"]))[
                "status"
            ] == "completed":
                break
            await asyncio.sleep(0.03)
        self.assertEqual(
            (await self.rpc(c, "runs.get", runId=run["runId"]))["status"], "completed"
        )
        self.assertEqual(self.calls, 3)
        if installed:
            await self.refresh_through_relay(c, servers["one"], root, tid)
        await b.close()
        for _ in range(100):
            if pool.select("two", "c" * 64).sessions == 0 and not any(
                s.adapter("two").client.writer
                for s in pool.select("two", "c" * 64).services.values()
            ):
                break
            await asyncio.sleep(0.02)
        self.assertTrue(
            all(
                s.adapter("two").client.writer is None
                for s in pool.select("two", "c" * 64).services.values()
            )
        )

    async def test_structured_question_roundtrip(self):
        self.question = True
        self.release.set()
        a = await self.ws()
        agent = (await self.rpc(a, "agents.list"))["items"][0]["agentId"]
        thread = await self.op(a, "threads.create", agentId=agent)
        other = await self.op(a, "threads.create", agentId=agent)
        tid = thread["threadId"]
        watcher = await self.ws([agent])
        await self.rpc(watcher, "events.subscribe", threadId=tid)
        run = await self.op(
            a,
            "runs.create",
            threadId=tid,
            expectedCurrentSegmentId=thread["currentSegmentId"],
            message="Ask a question",
        )
        while True:
            event = await watcher.receive_json(timeout=10)
            if event.get("type") == "question.updated":
                break
        q = event["question"]
        self.assertEqual(
            q["questions"][0]["options"], [{"label": "Red"}, {"label": "Green"}]
        )
        await watcher.close()
        b = await self.ws([agent])
        self.assertEqual(
            [q], (await self.rpc(b, "questions.list", threadId=tid))["items"]
        )
        self.assertEqual(
            [],
            (await self.rpc(b, "questions.list", threadId=other["threadId"]))["items"],
        )
        answers = [{"id": "colour", "selected": ["Green"]}]
        for wrong_tid, wrong_answers in [
            (other["threadId"], answers),
            (tid, [{"id": "colour", "selected": ["Blue"]}]),
        ]:
            ack = await self.rpc(
                b,
                "questions.answer",
                threadId=wrong_tid,
                questionId=q["questionId"],
                answers=wrong_answers,
                clientRequestId=uuid.uuid4().hex,
            )
            for _ in range(100):
                op = await self.rpc(b, "operations.get", operationId=ack["operationId"])
                if op["status"] == "failed":
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(op["status"], "failed")
        await self.op(
            b,
            "questions.answer",
            threadId=tid,
            questionId=q["questionId"],
            answers=answers,
        )
        for _ in range(100):
            if (await self.rpc(b, "runs.get", runId=run["runId"]))[
                "status"
            ] == "completed":
                break
            await asyncio.sleep(0.03)
        self.assertEqual(self.calls, 2)
        self.assertIn(
            "Green",
            json.dumps(
                [m for m in self.last_request["messages"] if m["role"] == "tool"]
            ),
        )
        self.assertEqual(
            [], (await self.rpc(b, "questions.list", threadId=tid))["items"]
        )

    async def test_native_approval_scoped_and_one_shot(self):
        # Exercise the native approval service in an open turn. No shell or file
        # tool is granted to the model; this operator fixture is not installed
        # by the adapter.
        home = self.root / "native" / ".dsh"
        home.mkdir(mode=0o700)
        plugin = home / "fixture.mjs"
        outcome = home / "outcome"
        plugin.write_text("""
import fs from 'node:fs';
export const name='fixture-ask';
export const inject=['approval','jobs'];
export function apply(ctx) {
  ctx.jobs.attachController('unitag-fixture');
  const hooks=()=>{let cancel;const done=new Promise(r=>cancel=()=>r({status:'killed'}));return {done,cancel}};
  let asked=false;
  ctx.on('agent/assistant-stream',({agent,frame})=>{
    if(asked || frame.type!=='chunk')return;
    asked=true;
    ctx.jobs.start({owner:agent.session.id,kind:'fixture',label:'private command',run:hooks});
    ctx.jobs.start({kind:'fixture',label:'foreign unowned job',run:hooks});
    void ctx.approval.request({agent,toolName:'fixture/read',reason:'test'}).then(
      outcome=>fs.writeFileSync(new URL('./outcome',import.meta.url),outcome));
  });
}
""")
        (home / "cordis.patch.yml").write_text(
            json.dumps(
                [{"insert": [{"id": "unitag-test-approval", "name": plugin.as_uri()}]}]
            )
        )
        a = await self.ws()
        alpha, beta = (
            v["agentId"] for v in (await self.rpc(a, "agents.list"))["items"]
        )
        thread = await self.op(a, "threads.create", agentId=alpha)
        other = await self.op(a, "threads.create", agentId=beta)
        tid = thread["threadId"]
        watcher = await self.ws([alpha])
        await self.rpc(watcher, "events.subscribe", threadId=tid)
        run = await self.op(
            a,
            "runs.create",
            threadId=tid,
            expectedCurrentSegmentId=thread["currentSegmentId"],
            message="test",
        )
        while True:
            notice = await watcher.receive_json(timeout=10)
            if notice.get("type") == "approval.updated":
                break
        self.assertEqual(notice["approval"]["runId"], run["runId"])
        self.assertEqual(notice["approval"]["status"], "pending")
        await watcher.close()
        watcher = await self.ws([alpha])
        pending = (await self.rpc(watcher, "approvals.list", threadId=tid))["items"]
        self.assertEqual(len(pending), 1)
        request = pending[0]["approvalId"]
        self.assertEqual(
            [],
            (await self.rpc(a, "approvals.list", threadId=other["threadId"]))["items"],
        )

        async def rejected(**params):
            ack = await self.rpc(
                a, "approvals.resolve", clientRequestId=uuid.uuid4().hex, **params
            )
            for _ in range(100):
                op = await self.rpc(a, "operations.get", operationId=ack["operationId"])
                if op["status"] == "failed":
                    return
                await asyncio.sleep(0.03)
            self.fail(op)

        await rejected(
            threadId=other["threadId"], approvalId=request, decision="allowed-once"
        )
        self.assertFalse(outcome.exists())
        result = await self.op(
            watcher,
            "approvals.resolve",
            threadId=tid,
            approvalId=request,
            decision="allowed-once",
        )
        self.assertEqual(result["status"], "allowed-once")
        for _ in range(100):
            if outcome.exists():
                break
            await asyncio.sleep(0.02)
        self.assertEqual(outcome.read_text(), "allowed-once")
        tasks = await self.rpc(
            watcher, "tasks.list", threadId=tid, status=["queued", "running"], limit=1
        )
        self.assertNotIn("nextCursor", tasks)
        self.assertEqual(len(tasks["tasks"]), 1)
        job = tasks["tasks"][0]
        self.assertEqual(job["status"], "running")
        self.assertNotIn("label", job)
        self.assertEqual(
            [], (await self.rpc(a, "tasks.list", threadId=other["threadId"]))["tasks"]
        )
        self.assertEqual(
            (await self.rpc(watcher, "tasks.get", threadId=tid, taskId=job["taskId"]))[
                "task"
            ],
            job,
        )
        stop = await self.op(
            watcher, "tasks.cancel", threadId=tid, taskId=job["taskId"]
        )
        self.assertTrue(stop["cancelRequested"])
        for _ in range(30):
            if (
                await self.rpc(watcher, "tasks.get", threadId=tid, taskId=job["taskId"])
            )["task"]["status"] == "cancelled":
                break
            await asyncio.sleep(0.02)
        else:
            self.fail("DSH job did not settle")
        self.assertEqual(
            [],
            (await self.rpc(watcher, "tasks.list", threadId=tid, status="running"))[
                "tasks"
            ],
        )
        await rejected(threadId=tid, approvalId=request, decision="allowed-once")
        self.assertEqual(
            [], (await self.rpc(watcher, "approvals.list", threadId=tid))["items"]
        )
        self.release.set()

    async def test_long_turn_commits_an_answer_with_the_threads_selected_window(self):
        self.reported_input = 36388
        self.release.set()
        ws = await self.ws()
        aid = (await self.rpc(ws, "agents.list"))["items"][0]["agentId"]
        thread = await self.op(ws, "threads.create", agentId=aid)
        tid, seg = thread["threadId"], thread["currentSegmentId"]
        for index, (selected, expected) in enumerate(((None, 1000000), ("fixture-2", 400000), (None, 1000000))):
            if index:
                await self.op(ws, "threads.models.update", threadId=tid, modelId=selected)
            run = await self.op(ws, "runs.create", threadId=tid, expectedCurrentSegmentId=seg, message="check window")
            for _ in range(100):
                result = await self.rpc(ws, "runs.get", runId=run["runId"])
                if result["status"] in ("completed", "failed"):
                    break
                await asyncio.sleep(.03)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(self.last_request["model"], selected or "fixture")
            self.assertEqual((await self.rpc(ws, "threads.get", threadId=tid))["contextTokens"], expected)
            last = (await self.rpc(ws, "messages.list", threadId=tid, segmentId=seg))["items"][-1]
            self.assertEqual((last["role"], last["content"][0]["text"]), ("assistant", "hello world"))

    async def test_compact_is_native_and_history_is_durable(self):
        ws = await self.ws()
        aid = (await self.rpc(ws, "agents.list"))["items"][0]["agentId"]
        t = await self.op(ws, "threads.create", agentId=aid)
        tid, seg = t["threadId"], t["currentSegmentId"]
        self.assertIn(
            "compact",
            [
                c["name"]
                for c in (await self.rpc(ws, "commands.list", threadId=tid))["commands"]
            ],
        )
        run = await self.op(
            ws,
            "runs.create",
            threadId=tid,
            expectedCurrentSegmentId=seg,
            message="/compact",
        )
        for _ in range(100):
            detail = await self.rpc(ws, "runs.get", runId=run["runId"])
            if detail["status"] == "completed":
                break
            await asyncio.sleep(0.03)
        else:
            self.fail(detail)
        self.assertEqual(self.calls, 0)
        items = (await self.rpc(ws, "messages.list", threadId=tid, segmentId=seg))[
            "items"
        ]
        self.assertEqual(items[0]["id"], detail["triggerMessageId"])
        self.assertEqual(items[0]["content"][0]["text"], "/compact")
        self.assertIn("compact", items[1]["content"][0]["text"].lower())

    async def test_native_document_and_tool_delivery(self):
        import base64

        self.delivery = True
        self.release.set()
        ws = await self.ws()
        aid = (await self.rpc(ws, "agents.list"))["items"][0]["agentId"]
        t = await self.op(ws, "threads.create", agentId=aid)
        tid, s = t["threadId"], t["currentSegmentId"]
        watcher = await self.ws()
        await self.rpc(watcher, "events.subscribe", threadId=tid)
        r = await self.op(
            ws,
            "runs.create",
            threadId=tid,
            expectedCurrentSegmentId=s,
            message="deliver",
            attachments=[
                {
                    "type": "file",
                    "mimeType": "text/plain",
                    "fileName": "input.txt",
                    "content": base64.b64encode(b"source-marker").decode(),
                }
            ],
        )
        for revision, expected in enumerate(("running", "completed"), 1):
            while (frame := await watcher.receive_json(timeout=5))["type"] != "run.activity":
                pass
            self.assertEqual((frame["mode"], frame["revision"], frame["baseRevision"]),
                             ("snapshot", revision, revision - 1))
            self.assertEqual(frame["runId"], r["runId"])
            block = frame["block"]
            self.assertEqual((block["toolCallId"], block["blockId"], block["name"], block["status"]),
                             ("call_test", "call_test", "deliver_text_file", expected))
            self.assertNotIn("result-marker", json.dumps(frame))
        for _ in range(120):
            status = (await self.rpc(ws, "runs.get", runId=r["runId"]))["status"]
            if status != "running":
                break
            await asyncio.sleep(0.04)
        self.assertEqual(status, "completed")
        await ws.close()
        history = (
            await self.rpc(
                ws := await self.ws(), "messages.list", threadId=tid, segmentId=s
            )
        )["items"]
        blocks = [b for m in history for b in m["content"]]
        self.assertEqual(
            [b["type"] for b in blocks if b.get("toolCallId") == "call_test"],
            ["tool_call", "tool_result"],
        )
        files = {b["fileName"]: b for b in blocks if b["type"] == "resource"}
        self.assertEqual(set(files), {"input.txt", "result.md"}, blocks)
        self.assertEqual(files["input.txt"]["purpose"], "user_input")
        self.assertEqual(files["result.md"]["mimeType"], "text/markdown")
        self.assertEqual(files["result.md"]["purpose"], "assistant_output")
        self.assertEqual([m["role"] for m in history if files["result.md"] in m["content"]], ["assistant"])
        self.assertEqual([m["role"] for m in history if any(
            b["type"] == "tool_result" for b in m["content"])], ["tool"])
        for name, expected in [
            ("input.txt", b"source-marker"),
            ("result.md", b"result-marker"),
        ]:
            read = await self.rpc(
                ws,
                "resources.get",
                resourceId=files[name]["resourceId"],
                offset=0,
                length=100,
            )
            self.assertEqual(base64.b64decode(read["data"]), expected)
        self.assertEqual(self.calls, 2)

    async def test_large_workspace_image_delivery(self):
        await self.check_image_delivery("workspace_deliver", "output.png")

    def local_image_route(self):
        from unittest.mock import patch
        from agent_manage.adapters.dsh.v0_2_2_rc1 import client

        policy = {"catalog": str(self.provider.make_url("/catalog")), "shop": str(self.provider.make_url("/v1")),
                  "default": str(self.provider.make_url("/not-allowed")), "quality": "low"}
        return patch.object(client, "image_policy", return_value=policy)

    async def test_no_image_retry_after_unknown_outcome(self):
        self.png_tool = "image_generate"
        self.release.set()
        with self.local_image_route():
            ws = await self.ws()
            aid = (await self.rpc(ws, "agents.list"))["items"][0]["agentId"]
            thread = await self.op(ws, "threads.create", agentId=aid)
            tid, seg = thread["threadId"], thread["currentSegmentId"]
            run = await self.op(ws, "runs.create", threadId=tid, expectedCurrentSegmentId=seg, message="send PNG")
            for _ in range(100):
                detail = await self.rpc(ws, "runs.get", runId=run["runId"])
                if detail["status"] in ("completed", "failed"):
                    break
                await asyncio.sleep(.05)
            self.assertEqual(detail["status"], "completed")
            history = (await self.rpc(ws, "messages.list", threadId=tid, segmentId=seg))["items"]
            blocks = [b for m in history for b in m["content"]]
            self.assertEqual([b["status"] for b in blocks if b["type"] == "tool_result"], ["failed", "failed"])
            self.assertFalse(any(b["type"] == "resource" for b in blocks))
            self.assertEqual(len(self.submissions), 1)

    async def test_large_generated_image_delivery(self):
        with self.local_image_route():
            await self.check_image_delivery("image_generate", "generated.png")
        self.assertEqual(self.submissions, [{"model": "gpt-image-2", "prompt": "fixture", "n": 1,
                                             "quality": "low", "output_format": "png"}])
        self.assertLess(len(json.dumps(self.last_request)), 128 * 1024)

    async def check_image_delivery(self, tool, filename):
        import base64, hashlib, struct, zlib

        def png_chunk(kind, body):
            return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

        self.png_tool = tool
        ws = await self.ws()
        aid = (await self.rpc(ws, "agents.list"))["items"][0]["agentId"]
        thread = await self.op(ws, "threads.create", agentId=aid)
        tid, seg = thread["threadId"], thread["currentSegmentId"]
        scope = dict(threadId=tid, segmentId=seg)
        path = self.root / "native/agents/alpha/workspace/projects/output.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        # A valid PNG larger than the private response budget must travel by reference.
        pixels = (b"\0" + bytes(2048 * 3)) * 1400
        png = (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", struct.pack(">IIBBBBB", 2048, 1400, 8, 2, 0, 0, 0))
               + png_chunk(b"IDAT", zlib.compress(pixels, 0)) + png_chunk(b"IEND", b""))
        if tool == "workspace_deliver":
            path.write_bytes(png)
        else:
            self.png = png
        watcher = await self.ws()
        await self.rpc(watcher, "events.subscribe", threadId=tid)
        self.release.set()
        run = await self.op(ws, "runs.create", threadId=tid, expectedCurrentSegmentId=seg, message="send PNG")
        live = []
        while True:
            frame = await watcher.receive_json(timeout=10)
            self.assertNotEqual(frame["type"], "approval.updated")
            self.assertLess(len(json.dumps(frame)), 16384)
            if frame["type"] == "message.snapshot" and any(b["type"] == "resource" for b in frame["message"]["content"]):
                live.append(frame["message"])
            if frame["type"] == "run.updated" and frame["run"]["status"] in ("completed", "failed"):
                self.assertEqual(frame["run"]["status"], "completed")
                self.assertEqual(frame["run"]["runId"], run["runId"])
                break
        await watcher.close()
        await ws.close()
        ws = await self.ws()
        history = (await self.rpc(ws, "messages.list", **scope))["items"]
        self.assertLess(len(json.dumps(history)), 16384)
        refs = [(m, b) for m in history for b in m["content"] if b["type"] == "resource"]
        self.assertEqual(len(refs), 1)
        message, ref = refs[0]
        self.assertEqual((message["role"], ref["purpose"], ref["mimeType"], ref["fileName"], ref["sizeBytes"]),
                         ("assistant", "assistant_output", "image/png", filename, len(png)))
        self.assertEqual(live, [message])
        self.assertEqual((await self.rpc(ws, "messages.get", **scope, messageId=message["id"]))["message"], message)
        for edge, cursor in [("start", "newerCursor"), ("end", "olderCursor")]:
            ids = []
            query = dict(edge=edge)
            for _ in range(len(history)+1):
                page = await self.rpc(ws, "messages.list", **scope, limit=1, **query)
                self.assertLessEqual(len(page["items"]), 1)
                ids.extend(m["id"] for m in page["items"])
                if not page[cursor]:
                    break
                query = dict(cursor=page[cursor])
            self.assertEqual(ids, [m["id"] for m in history][::1 if edge == "start" else -1])
        if tool == "workspace_deliver":
            path.unlink()
        await self.op(ws, "threads.reset", threadId=tid)
        archived = (await self.rpc(ws, "messages.list", **scope))["items"]
        self.assertEqual([m for m in archived if m["id"] == message["id"]], [message])
        rid = ref["resourceId"]
        metadata = await self.rpc(ws, "resources.get", resourceId=rid)
        self.assertEqual(metadata["contentType"], "image/png")
        for key in ("mimeType", "sizeBytes", "fileName", "purpose"):
            self.assertEqual(metadata[key], ref[key])
        sha = hashlib.sha256(png).hexdigest()
        result = bytearray()
        for pos in range(0, len(png), 131072):
            chunk = await self.rpc(ws, "resources.get", resourceId=rid, offset=pos, length=131072)
            self.assertLess(len(json.dumps(chunk)), 256 * 1024)
            self.assertEqual((chunk["offset"], chunk["totalBytes"], chunk["sha256"], chunk["contentType"]),
                             (pos, len(png), sha, "image/png"))
            result.extend(base64.b64decode(chunk["data"], validate=True))
        self.assertEqual(result, png)

    async def test_large_utf8_history_reference(self):
        ws = await self.ws()
        aid = (await self.rpc(ws, "agents.list"))["items"][0]["agentId"]
        t = await self.op(ws, "threads.create", agentId=aid)
        tid, s = t["threadId"], t["currentSegmentId"]
        self.release.set()
        prompt = "界" * 25000
        run = await self.op(
            ws, "runs.create", threadId=tid, expectedCurrentSegmentId=s, message=prompt
        )
        for _ in range(120):
            if (await self.rpc(ws, "runs.get", runId=run["runId"]))[
                "status"
            ] == "completed":
                break
            await asyncio.sleep(0.04)
        item = (
            await self.rpc(
                ws, "messages.list", threadId=tid, segmentId=s, omitThinking=True
            )
        )["items"][0]
        self.assertEqual(item["completeness"], "reference")
        self.assertLess(len(item["content"][0]["text"]), len(prompt))
        full = await self.rpc(
            ws,
            "messages.get",
            threadId=tid,
            segmentId=s,
            messageId=item["id"],
            ref=item["fullMessageRef"]["params"]["ref"],
        )
        self.assertEqual(full["message"]["content"][0]["text"], prompt)

    async def test_capabilities_follow_the_native_worker(self):
        ws = await self.ws()
        caps = await self.rpc(ws, "capabilities.get")
        self.assertEqual((caps["validation"], caps["maxHistoryLimit"]), ("native-tested", 200))
        self.assertEqual(caps["methods"]["runs.create"]["readiness"], "ready")
        [agent, _] = (await self.rpc(ws, "agents.list"))["items"]
        thread = await self.op(ws, "threads.create", agentId=agent["agentId"])
        self.release.set()
        run = await self.op(ws, "runs.create", threadId=thread["threadId"], message="hello",
                            expectedCurrentSegmentId=thread["currentSegmentId"])
        for _ in range(150):
            if (await self.rpc(ws, "runs.get", runId=run["runId"]))["status"] == "completed":
                break
            await asyncio.sleep(.02)
        native = self.service.adapter("one").client
        native.proc.kill()
        await asyncio.gather(native.reader, return_exceptions=True)
        caps = await self.rpc(ws, "capabilities.get")
        self.assertEqual(caps["methods"]["runs.create"],
                         {"support": "adapted", "readiness": "not_connected", "authorized": True})
        # What is still reported ready must really answer without the worker.
        self.assertEqual(caps["methods"]["runs.get"]["readiness"], "ready")
        self.assertEqual((await self.rpc(ws, "runs.get", runId=run["runId"]))["status"], "completed")
        self.assertEqual(caps["methods"]["threads.list"]["readiness"], "ready")
        self.assertEqual(len((await self.rpc(ws, "threads.list", agentId=agent["agentId"]))["items"]), 1)

    async def test_native_image_input_and_scoped_resource(self):
        import base64
        import hashlib
        import struct
        import zlib

        def chunk(tag, data):
            return (
                struct.pack(">I", len(data))
                + tag
                + data
                + struct.pack(">I", zlib.crc32(tag + data))
            )

        png = b"\x89PNG\r\n\x1a\n" + chunk(
            b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0)
        )
        png += chunk(b"IDAT", zlib.compress((b"\0" + b"\xff\0\0" * 8) * 8)) + chunk(
            b"IEND", b""
        )
        img = base64.b64encode(png).decode()
        a = await self.ws()
        agents = (await self.rpc(a, "agents.list"))["items"]
        caps = await self.rpc(a, "capabilities.get")
        self.assertIn("image/png", caps["attachments"]["mimeTypes"])
        self.assertIn("text/plain", caps["attachments"]["mimeTypes"])
        t = await self.op(a, "threads.create", agentId=agents[0]["agentId"])
        self.release.set()
        r = await self.op(
            a,
            "runs.create",
            threadId=t["threadId"],
            expectedCurrentSegmentId=t["currentSegmentId"],
            message="image",
            attachments=[
                {
                    "type": "image",
                    "mimeType": "image/png",
                    "fileName": "demo.png",
                    "content": img,
                }
            ],
        )
        for _ in range(150):
            v = await self.rpc(a, "runs.get", runId=r["runId"])
            if v["status"] == "completed":
                break
            self.assertNotEqual(v["status"], "failed")
            await asyncio.sleep(0.02)
        else:
            self.fail("image run did not complete")
        self.assertIn("image_url", json.dumps(self.last_request["messages"]))
        page = await self.rpc(
            a, "messages.list", threadId=t["threadId"], segmentId=t["currentSegmentId"]
        )
        rid = next(
            b["resourceId"]
            for m in page["items"]
            for b in m["content"]
            if b["type"] == "resource"
        )
        data = await self.rpc(
            a, "resources.get", resourceId=rid, offset=0, length=131072
        )
        self.assertEqual(
            hashlib.sha256(base64.b64decode(data["data"])).hexdigest(), data["sha256"]
        )
        b = await self.ws([agents[1]["agentId"]])
        await b.send_json(
            {
                "type": "request",
                "requestId": "deny",
                "method": "resources.get",
                "params": {"runtimeId": "one", "resourceId": rid},
            }
        )
        self.assertFalse((await b.receive_json(timeout=5))["ok"])
