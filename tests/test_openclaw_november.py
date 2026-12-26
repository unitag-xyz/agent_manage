"""Pinned November compatibility tests and opt-in two-Gateway Chat2 fixture."""
import asyncio
import hashlib
import json
import os
import re
import shutil
import socket
import tempfile
import unittest
import uuid
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch

from agent_manage.adapters.openclaw.version import detect_version, implementation


class VersionTest(unittest.TestCase):
    def test_november_runtime_fallback_keeps_legacy_capabilities_off(self):
        self.assertEqual(implementation("2026.11.11", "runtime"), "v2026_11")
        self.assertEqual(implementation("2026.11.10", "runtime"), "v2026_11")
        self.assertEqual(implementation("2026.11.12", "runtime"), "v2026_11")
        self.assertIsNone(implementation("2026.11.11-beta.1", "runtime"))
        for capability in ("history", "codex_auth", "host_reload"):
            self.assertIsNone(implementation("2026.11.11", capability))
        self.assertEqual(implementation("2026.7.1-2", "runtime"), "v2026_7")

    def test_normalization_is_read_only_and_rejects_ambiguity(self):
        from agent_manage.adapters.openclaw.v2026_11.config import read_config

        config = read_config(b"{agents: {entries: {main: {}, attached: {name:'Extra',},},},}")
        self.assertEqual(config["agents"]["list"], [{"id": "main"}, {"id": "attached", "name": "Extra"}])
        for raw in ("{agents:{list:[]}}", "{agents:{entries:{main:{}, main:{}}}}",
                    "{agents:{entries:{main:{id:'other'}}}}", "{agents:{entries:[]}}"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                read_config(raw)

    @unittest.skipUnless(os.name == "posix", "Host bindings require POSIX mounts")
    def test_revision_pin_checks_raw_mount_and_gateway_independently(self):
        from agent_manage.adapters.openclaw.host_binding import HostBinding
        from agent_manage.core.errors import APIError

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "openclaw.json"
            path.write_text('{"gateway":{"auth":{"token":"fixture"}}}')
            raw = path.read_bytes()
            raw_hash = hashlib.sha256(raw).hexdigest()
            revision = "hmac-sha256:v1:" + "a" * 43
            native = "/home/node/.openclaw/openclaw.json"
            binding = {"bindingId": "test", "nativeConfigPath": native,
                "instanceChat": True, "agentBindings": [],
                "pathMappings": [{"native": str(Path(native).parent), "local": str(path.parent)}]}
            registration = {"id": "fixture", "gatewayUrl": "ws://127.0.0.1:12345",
                            "configPath": str(path), "hostBinding": binding}
            with self.assertRaises(APIError):
                HostBinding(registration, path, require_revision_pin=True)
            binding["configRevisionPin"] = {"rawSha256": raw_hash, "gatewayRevision": revision}
            trusted = HostBinding(registration, path, require_revision_pin=True)
            trusted.confirm({"path": native, "hash": revision}, raw)
            for packet in ({"path": native, "hash": raw_hash}, {"path": "/other/openclaw.json", "hash": revision}):
                with self.assertRaises(APIError):
                    trusted.confirm(packet, raw)
            path.write_bytes(raw + b"\n")
            with self.assertRaises(APIError):
                trusted.config_bytes()


@unittest.skipUnless(os.name == "posix" and all(os.environ.get(k) for k in
                     ("AGENT_MANAGE_TEST_OPENCLAW_BIN", "AGENT_MANAGE_TEST_OPENCLAW_NOVEMBER_BIN")),
                     "Requires two pinned OpenClaw executables and a POSIX Unix socket")
class DualGatewayTest(unittest.IsolatedAsyncioTestCase):
    async def test_sidebar_two_clients_exact_cancel_and_reconnect(self):
        from aiohttp import ClientSession, UnixConnector, web
        from aiohttp.test_utils import TestServer
        from agent_manage.core.errors import APIError
        from agent_manage.server import build_service, create_app

        async with AsyncExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
            registrations, models, processes = [], {}, {}
            for runtime, version, variable in (
                ("july", os.environ.get("AGENT_MANAGE_TEST_OPENCLAW_VERSION")
                 or detect_version(os.environ["AGENT_MANAGE_TEST_OPENCLAW_BIN"]),
                 "AGENT_MANAGE_TEST_OPENCLAW_BIN"),
                ("november", os.environ.get("AGENT_MANAGE_TEST_OPENCLAW_NOVEMBER_VERSION", "2026.11.11"),
                 "AGENT_MANAGE_TEST_OPENCLAW_NOVEMBER_BIN"),
            ):
                home = root / runtime
                state = home / "state"
                workspace = home / "workspace"
                state.mkdir(parents=True)
                workspace.mkdir()
                calls, started, stream_ready, finish = [], asyncio.Event(), asyncio.Event(), asyncio.Event()
                models[runtime] = (calls, started, stream_ready, finish)

                async def model(request, calls=calls, started=started, stream_ready=stream_ready, finish=finish):
                    calls.append(await request.json())
                    response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                    await response.prepare(request)
                    started.set()
                    await stream_ready.wait()
                    for delta, reason in (({"role": "assistant", "content": "fixture-stream"}, None),
                                          ({"content": " still working."}, None),
                                          ({}, "stop")):
                        if reason:
                            await finish.wait()
                        payload = {"id": "fixture", "object": "chat.completion.chunk", "created": 1,
                                   "model": "fixture", "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
                        await response.write(("data: " + json.dumps(payload) + "\n\n").encode())
                        await asyncio.sleep(.1)
                    await response.write(b"data: [DONE]\n\n")
                    return response

                model_app = web.Application()
                model_app.router.add_post("/v1/chat/completions", model)
                model_server = await stack.enter_async_context(TestServer(model_app))
                with socket.socket() as reserved:
                    reserved.bind(("127.0.0.1", 0))
                    port = reserved.getsockname()[1]
                address = f"127.0.0.1:{port}"
                config = state / "openclaw.json"
                token = uuid.uuid4().hex
                roster = {name: {"workspace": str(workspace)} for name in ("main", "addon-" + runtime)}
                config.write_text(json.dumps({
                    "gateway": {"mode": "local", "port": port, "bind": "loopback",
                                "auth": {"mode": "token", "token": token},
                                "controlUi": {"allowedOrigins": ["http://" + address]}},
                    "agents": {"defaults": {"workspace": str(workspace), "model": {"primary": "fixture/fixture"},
                                            **({"systemAgent": {"agentId": "main"}} if runtime == "november" else {})},
                               **({"entries": roster, "ownership": "explicit"} if runtime == "november" else {
                                   "list": [{"id": key, **entry} for key, entry in roster.items()]})},
                    "models": {"providers": {"fixture": {"baseUrl": str(model_server.make_url("/v1")),
                        "api": "openai-completions", "apiKey": "fixture-only", "models": [
                            {"id": "fixture", "name": "Fixture", "contextWindow": 32768, "maxTokens": 4096}]}}},
                }), encoding="utf-8")
                env = {"PATH": os.environ["PATH"], "HOME": str(home), "OPENCLAW_STATE_DIR": str(state),
                       "OPENCLAW_CONFIG_PATH": str(config), "OPENCLAW_NO_RESPAWN": "1",
                       "NODE_DISABLE_COMPILE_CACHE": "1", "OPENCLAW_DEBUG": "1"}
                command = [shutil.which("node"), os.environ[variable]]
                log = state / "gateway.log"
                stream = stack.enter_context(log.open("wb"))
                proc = await asyncio.create_subprocess_exec(*command, "gateway", "run", env=env,
                                                            stdout=stream, stderr=stream)

                async def stop(proc=proc, stream_ready=stream_ready, finish=finish):
                    stream_ready.set()
                    finish.set()
                    if proc.returncode is None:
                        proc.terminate()
                        try:
                            await asyncio.wait_for(proc.wait(), 5)
                        except TimeoutError:
                            proc.kill()
                            await proc.wait()

                stack.push_async_callback(stop)
                processes[runtime] = (proc, log, port, command, env, token)
                registrations.append({"id": runtime, "environmentId": runtime, "engine": "openclaw",
                    "home": str(home), "configPath": str(config), "gatewayUrl": "ws://" + address,
                    "externalNativeVersion": version, "hostBinding": {
                        "bindingId": runtime, "nativeConfigPath": str(config), "instanceChat": True,
                        "pathMappings": [{"native": str(p), "local": str(p)} for p in (state, workspace)],
                        "agentBindings": []}})
            for registration in registrations:
                runtime = registration["id"]
                proc, log, port, command, env, token = processes[runtime]
                for _ in range(400):
                    if proc.returncode is not None:
                        self.fail(f"{registration['externalNativeVersion']}: " +
                                  log.read_text(errors="replace").replace(token, "<fixture>")[-4500:])
                    try:
                        _, writer = await asyncio.open_connection("127.0.0.1", port)
                        writer.close()
                        await writer.wait_closed()
                        break
                    except OSError:
                        await asyncio.sleep(.1)
                else:
                    self.fail(f"{runtime}: Gateway did not start")
                if implementation(registration["externalNativeVersion"], "revision_pin"):
                    path = Path(registration["configPath"])
                    before = path.read_bytes()
                    probe = await asyncio.create_subprocess_exec(*command, "gateway", "call", "config.get",
                        "--json", "--url", registration["gatewayUrl"], "--token", token, env=env,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                    result, error = await asyncio.wait_for(probe.communicate(), 30)
                    self.assertEqual(probe.returncode, 0, "The fixture could not attest the native config revision: " +
                                     error.decode(errors="replace").replace(token, "<fixture>")[-3000:])
                    snapshot = json.loads(result)
                    self.assertEqual(snapshot["path"], str(path))
                    self.assertEqual(path.read_bytes(), before)
                    registration["hostBinding"]["configRevisionPin"] = {
                        "rawSha256": hashlib.sha256(before).hexdigest(), "gatewayRevision": snapshot["hash"]}

            from agent_manage.adapters.openclaw.gateway import Gateway
            from agent_manage.core.store import now_ms

            class LegacyJulyGateway(Gateway):
                client_id = "openclaw-control-ui"
                client_mode = "webchat"
                client_version = "control-ui"

                def challenge_device(self, token, payload):
                    return self.device(token, payload["nonce"], stamp=now_ms())

                def device_payload(self, identifier, scopes, stamp, token, nonce):
                    return "|".join(["v2", identifier, self.client_id, self.client_mode, "operator",
                                     ",".join(scopes), str(stamp), token, nonce])

            service = build_service({"stateDirectory": str(root / "manager"), "runtimes": registrations})
            stack.push_async_callback(service.close)
            await service.start()
            runner = web.AppRunner(create_app(service))
            await runner.setup()
            stack.push_async_callback(runner.cleanup)
            path = root / "manager.sock"
            await web.UnixSite(runner, str(path)).start()
            client = await stack.enter_async_context(ClientSession(connector=UnixConnector(path=path)))
            for runtime, (proc, log, port, command, env, token) in processes.items():
                gateway = service.adapter(runtime).gateway

                async def approve(target):
                    process = await asyncio.create_subprocess_exec(*command, "devices", "approve", target,
                        "--url", gateway.url, "--token", token, env=env,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                    output, _ = await asyncio.wait_for(process.communicate(), 30)
                    return process.returncode, output.decode(errors="replace").replace(token, "<fixture>")

                async def connect_with_pairing(candidate):
                    try:
                        await candidate.connect()
                    except APIError as exc:
                        if exc.code != "NATIVE_AUTH_REQUIRED":
                            raise
                        code, output = await approve("--latest")
                        if code and (pending := re.search(r"Selected pending device request ([0-9a-f-]{36})", output)):
                            code, output = await approve(pending[1])
                        self.assertEqual(code, 0, f"{runtime}: {exc.details}\n{output}")
                        await candidate.connect()

                if runtime == "july":
                    legacy = LegacyJulyGateway(gateway.url, gateway.config_path, gateway.device_path,
                        gateway.on_event, origin=gateway.origin, expected_version=gateway.expected_version,
                        host_binding=gateway.host_binding)
                    try:
                        await connect_with_pairing(legacy)
                        paired_key = gateway.device_path.read_bytes()
                    finally:
                        await legacy.close()
                    # Reuse the existing key without running pairing approval again.
                    await gateway.connect()
                    self.assertEqual(gateway.device_path.read_bytes(), paired_key)
                else:
                    await connect_with_pairing(gateway)
                self.assertEqual((gateway.client_id, gateway.client_mode), ("gateway-client", "backend"))
                self.assertTrue({"operator.read", "operator.write", "operator.admin"}.issubset(
                    gateway.hello.get("auth", {}).get("scopes", [])), runtime)

            async def exercise(runtime, wire_calls):
                calls, started, stream_ready, finish = models[runtime]

                async def window():
                    ticket = service.auth.issue_ticket(issuer="fixture", subject="owner", runtime_ids=[runtime],
                                                       actions=["*"], lease_seconds=180)
                    ws = await stack.enter_async_context(client.ws_connect("http://manager/v1/ws"))
                    await ws.send_json({"type": "auth", "ticket": ticket})
                    self.assertEqual((await ws.receive_json(timeout=8))["type"], "hello")
                    return ws

                async def rpc(ws, method, **params):
                    identifier = uuid.uuid4().hex
                    await ws.send_json({"type": "request", "requestId": identifier, "method": method,
                                        "params": {"runtimeId": runtime, **params}})
                    while (response := await ws.receive_json(timeout=12)).get("requestId") != identifier:
                        pass
                    self.assertTrue(response["ok"], (runtime, method, response))
                    return response["result"]

                async def write(ws, method, **params):
                    receipt = await rpc(ws, method, **params)
                    for _ in range(100):
                        value = await rpc(ws, "operations.get", operationId=receipt["operationId"])
                        if value["status"] not in ("accepted", "running"):
                            self.assertEqual(value["status"], "completed", value)
                            return value["result"]
                        await asyncio.sleep(.05)
                    self.fail(f"{runtime}: {method} did not finish")

                async def active(ws, thread, run):
                    for _ in range(60):
                        row = await rpc(ws, "threads.get", threadId=thread)
                        if row.get("runActivity", {}).get("activeRunId") == run:
                            return
                        await asyncio.sleep(.1)
                    self.fail(f"{runtime}: active run not found")

                async def stream(ws, run):
                    seen = []
                    try:
                        async with asyncio.timeout(20):
                            while True:
                                frame = await ws.receive_json()
                                seen.append((frame.get("type"), frame.get("runId") == run,
                                             str(frame.get("message", {}))[:850]))
                                if (frame.get("type") == "message.snapshot" and frame.get("runId") == run
                                        and "fixture-stream" in json.dumps(frame["message"])):
                                    return
                    except TimeoutError:
                        self.fail(f"{runtime}: missing text update, received {seen[-20:]}")

                a = await window()
                sidebar = (await rpc(a, "chat.sidebar"))["items"]
                self.assertEqual({g["name"] for g in sidebar}, {"main", "addon-" + runtime})
                addon = next(g for g in sidebar if g["name"] == "addon-" + runtime)
                created = await write(a, "threads.create", agentId=addon["agentId"], clientRequestId="create")
                thread = created["threadId"]
                adapter = service.adapter(runtime)
                caps = adapter.capabilities()
                expected = ((200, 1024 * 1024) if runtime == "july" else
                            (200 if implementation(adapter.version, "history_rpc_bytes") else 32, 384 * 1024))
                self.assertEqual((caps["maxHistoryLimit"], caps["historyByteBudget"]), expected)
                roster = await rpc(a, "threads.list", agentId=addon["agentId"])
                self.assertIn(thread, [row["threadId"] for row in roster["items"]])
                if runtime == "november":
                    async def paged(method, params):
                        self.assertEqual(method, "sessions.list")
                        start = params.get("offset", 0)
                        stop = min(start + params["limit"], 1003)
                        return {"sessions": [{"key": f"agent:main:{i}"} for i in range(start, stop)],
                                "hasMore": stop < 1003}
                    with patch.object(adapter.gateway, "call", side_effect=paged):
                        self.assertEqual(len(await adapter.complete_index("main")), 1003)
                info = await rpc(a, "threads.get", threadId=thread)
                await rpc(a, "events.subscribe", threadId=thread)
                sent = await write(a, "runs.create", threadId=thread, expectedCurrentSegmentId=info["currentSegmentId"],
                                   message="Send fixture text", clientRequestId="send")
                run = sent["runId"]
                await asyncio.wait_for(started.wait(), 20)
                b = await window()
                await active(b, thread, run)
                await rpc(b, "events.subscribe", threadId=thread)
                stream_ready.set()
                await asyncio.gather(stream(a, run), stream(b, run))
                await a.close()
                a = await window()
                await rpc(a, "events.subscribe", threadId=thread)
                await active(a, thread, run)
                # Independent run observers may probe while the lookup is in flight.
                # Every native call fails; successful reconciliation must come from Manager.
                with patch.object(adapter.gateway, "call", side_effect=APIError("NOT_READY", "offline")):
                    recovered = await rpc(a, "runs.lookup", threadId=thread, clientRequestId="send")
                self.assertEqual([item["runId"] for item in recovered["items"]], [run])
                self.assertGreaterEqual(len(calls), 1)
                self.assertEqual(sum(call.args[0] == "chat.send" for call in wire_calls.call_args_list), 1)
                await write(b, "runs.cancel", runId=run, clientRequestId="cancel")
                finish.set()
                for _ in range(60):
                    status = await rpc(a, "runs.get", runId=run)
                    if status["status"] == "cancelled":
                        break
                    await asyncio.sleep(.1)
                self.assertEqual(status["status"], "cancelled")
                self.assertEqual(sum(call.args[0] == "chat.send" for call in wire_calls.call_args_list), 1)
                next_run = await write(a, "runs.create", threadId=thread,
                    expectedCurrentSegmentId=info["currentSegmentId"],
                    message="Persist this history entry", clientRequestId="history")
                await write(b, "runs.cancel", runId=run, clientRequestId="late-cancel")
                for _ in range(60):
                    history = await rpc(a, "messages.list", threadId=thread, segmentId=info["currentSegmentId"])
                    user = next((item for item in history["items"] if item["role"] == "user"
                                 and "Persist this history entry" in json.dumps(item["content"])), None)
                    status = await rpc(a, "runs.get", runId=next_run["runId"])
                    if user and status["status"] == "completed":
                        break
                    await asyncio.sleep(.1)
                self.assertEqual(status["status"], "completed")
                self.assertIsNotNone(user, history)
                message = await rpc(a, "messages.get", threadId=thread,
                                    segmentId=info["currentSegmentId"], messageId=user["id"])
                self.assertEqual(message["message"]["id"], user["id"])

            for runtime in processes:
                gateway = service.adapter(runtime).gateway
                with patch.object(gateway, "call", wraps=gateway.call) as wire_calls:
                    await exercise(runtime, wire_calls)
