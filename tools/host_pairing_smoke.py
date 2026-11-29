"""Isolated July Gateway interop. No published ports, model calls or production state."""
import argparse
import asyncio
import base64
import hashlib
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
INSTANCE = "enroll-smoke"
ORIGIN = "https://enroll-smoke.example.test"


async def manager(generation):
    from agent_manage.adapters.openclaw.gateway import Gateway
    from agent_manage.adapters.openclaw.host_binding import HostBinding
    from agent_manage.adapters.openclaw.platform_host import OpenClawPlatformHost
    from types import SimpleNamespace

    raw = base64.b64decode(input())
    count = 0

    async def pair(reader, writer):
        nonlocal count
        count += 1
        print((await reader.readline()).decode().strip(), flush=True)
        reply = (await asyncio.to_thread(input)).rstrip("\r")
        writer.write(reply.encode() + b"\n")
        await writer.drain()
        writer.close()

    async def relay(reader, writer):
        upstream, outgoing = await asyncio.open_connection("127.0.0.1", 18789)

        async def pipe(src, dst):
            while data := await src.read(65536):
                dst.write(data)
                await dst.drain()
            dst.close()

        await asyncio.gather(pipe(reader, outgoing), pipe(upstream, writer), return_exceptions=True)

    async def ignore(frame):
        pass

    root = Path("/run/unitag-chat")
    directory = root / "r" / generation
    directory.mkdir(parents=True)
    async with await asyncio.start_unix_server(pair, root / "pair.sock"), await asyncio.start_unix_server(relay, directory / "openclaw.sock"):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "openclaw.json"
            path.write_bytes(raw)
            reg = {"id": INSTANCE, "configPath": str(path), "gatewayUrl": "ws://127.0.0.1:18789",
                   "gatewayOrigin": ORIGIN, "hostBinding": {"bindingId": generation, "instanceChat": True,
                       "nativeConfigPath": "/home/node/.openclaw/openclaw.json", "agentBindings": [],
                       "pathMappings": [{"native": "/home/node/.openclaw", "local": td}]}}
            binding = HostBinding(reg, path)
            gateway = Gateway(reg["gatewayUrl"], path, Path(td) / "device.key", ignore, origin=ORIGIN,
                              expected_version="2026.7.1", host_binding=binding)
            host = OpenClawPlatformHost({"instanceIdentify": INSTANCE, "bindingId": generation, "gatewayOrigin": ORIGIN,
                                        "nativeVersion": "2026.7.1", "gatewaySocket": str(directory / "openclaw.sock")},
                                       Path(td), root / "r")
            adapter = SimpleNamespace(gateway=gateway, host_binding=binding)
            host.prepare(adapter, idle=False)
            try:
                for _ in range(2):
                    await host.connect(adapter)
                    assert isinstance((await gateway.call("agents.list", {}))["agents"], list)
                    await gateway.disconnect()
                assert count == 1
            finally:
                await gateway.close()
            print("PASS: signed first handshake, scoped config check, agents.list, paired reconnect", flush=True)


def run(native, python_image):
    name = "unitag-enroll-test-" + secrets.token_hex(6)
    config = {"gateway": {"mode": "local", "controlUi": {"allowedOrigins": [ORIGIN], "dangerouslyDisableDeviceAuth": False},
                          "auth": {"mode": "token", "token": secrets.token_hex(24)}}}
    def docker(*args, **kwargs):
        return subprocess.run(["docker", *args], check=True, **kwargs)
    setup = "import sys,pathlib; p=pathlib.Path('/home/node/.openclaw'); p.mkdir(exist_ok=True); (p/'openclaw.json').write_text(sys.argv[1])"
    generation = docker("run", "-d", "--network", "none", "--name", name,
                        "--tmpfs", "/home/node/.openclaw:mode=0700,uid=1000,gid=1000",
                        "-e", "OPENCLAW_STATE_DIR=/home/node/.openclaw",
                        "-e", "OPENCLAW_CONFIG_PATH=/home/node/.openclaw/openclaw.json",
                        "--entrypoint", "sh", native, "-c",
                        'python3 -c "$1" "$2" && exec node /app/openclaw.mjs gateway run --bind loopback', "sh", setup,
                        json.dumps(config), capture_output=True, text=True).stdout.strip()
    try:
        start = time.monotonic()
        while subprocess.run(["docker", "exec", name, "python3", "-c",
                              "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18789/healthz',timeout=1)"],
                             capture_output=True).returncode:
            if time.monotonic() - start > 60:
                raise RuntimeError("Fixture Gateway did not start")
            time.sleep(0.3)
        raw = docker("exec", name, "cat", "/home/node/.openclaw/openclaw.json", capture_output=True).stdout
        with subprocess.Popen(["docker", "run", "--rm", "-i", "--network", "container:" + name, "-v", f"{ROOT}:/src:ro",
                               "-w", "/src", "-e", "PYTHONPATH=/src", "-e", "PYTHONDONTWRITEBYTECODE=1",
                               "--entrypoint", "python3", python_image, "tools/host_pairing_smoke.py", "--manager", generation],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            child.stdin.write(base64.b64encode(raw).decode() + "\n")
            child.stdin.flush()
            try:
                line = child.stdout.readline()
                if not line:
                    raise RuntimeError("Manager did not request enrollment")
                instance, container, request_id, key = json.loads(line)
                assert (instance, container) == (INSTANCE, generation)
                def approve(public):
                    return subprocess.run(["docker", "exec", "-i", "--user", "1000:1000", "--workdir", "/app", container,
                                           "/usr/local/bin/node", "--input-type=module", "-", request_id, public],
                                          input=(ROOT / "tools/shared-host-pairing/approve.mjs").read_bytes(), timeout=6).returncode
                began = time.monotonic()
                wrong = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
                assert approve(wrong) != 0, "Foreign device was accepted"
                assert approve(key) == 0, "Native Gateway declined exact device"
                print(f"Foreign-key rejection and exact-device approval: {time.monotonic() - began:.2f}s", flush=True)
                child.stdin.write("OK\n")
                child.stdin.flush()
                assert child.wait(timeout=25) == 0
                print(child.stdout.read().strip())
                paired = json.loads(docker("exec", name, "cat", "/home/node/.openclaw/devices/paired.json", capture_output=True).stdout)
                assert paired[hashlib.sha256(base64.urlsafe_b64decode(key+"=")).hexdigest()]["publicKey"] == key
            finally:
                child.stdin.close()
    finally:
        docker("rm", "-fv", generation, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--manager")
    args.add_argument("--native", default="unitag-local/openclaw-host-trial:2026.7.1-1-node-env-proxy")
    args.add_argument("--python-image", default="unitag-am-boundary-test:local")
    a = args.parse_args()
    asyncio.run(manager(a.manager)) if a.manager else run(a.native, a.python_image)
