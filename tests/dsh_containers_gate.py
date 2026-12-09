"""Opt-in Docker gate. One Manager and two native DSH workers, no published ports."""

import argparse
import json
import os
import subprocess
import sys
import uuid
from contextlib import ExitStack
from pathlib import Path


def guest(instance, generation):
    import asyncio

    from agent_manage.adapters.dsh.relay import main

    root = Path("/run/native")
    root.mkdir(mode=0o700)
    policy = root / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "dependencies": os.environ["DSH_TEST_DEPENDENCIES"],
                "model": {
                    "id": "fixture",
                    "api": "openai-completions",
                    "baseUrl": "http://manager:18080/v1",
                },
                "key": "fixture",
                "agents": {"alpha": {}, "beta": {}},
            }
        )
    )
    policy.chmod(0o600)
    asyncio.run(
        main(
            argparse.Namespace(
                policy=policy,
                instance=instance,
                generation=generation,
                socket="/export/dsh.sock",
                peer_uid=0,
            )
        )
    )


def gate(image, dependencies, native_dependencies="/opt/unitag-dsh-acceptance"):
    repo = Path(__file__).resolve().parents[1]
    label = "dsh-chat2-" + uuid.uuid4().hex[:12]

    def docker(*args, **opts):
        return subprocess.run(["docker", *args], check=True, text=True, **opts)

    def cleanup(*args):
        subprocess.run(["docker", *args], check=False, stdout=subprocess.DEVNULL)

    with ExitStack() as stack:
        docker("network", "create", "--internal", label, stdout=subprocess.DEVNULL)
        stack.callback(cleanup, "network", "rm", label)
        flags = [
            "--network",
            label,
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "0:0",
            "--mount",
            f"type=bind,source={repo},target=/repo,readonly",
            "-w",
            "/repo",
            "--mount",
            f"type=volume,source={dependencies},target=/deps,readonly",
            "-e",
            "PYTHONPATH=/deps:/repo",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            f"DSH_TEST_DEPENDENCIES={native_dependencies}",
            "--entrypoint",
            "python3",
        ]
        exports = []
        for instance, digit in (("one", "a"), ("two", "c")):
            generation = digit * 64
            vol = label + "-" + instance
            docker("volume", "create", vol, stdout=subprocess.DEVNULL)
            stack.callback(cleanup, "volume", "rm", vol)
            container = docker(
                "run",
                "-d",
                *flags,
                "--mount",
                f"type=volume,source={vol},target=/export",
                image,
                "tests/dsh_containers_gate.py",
                "guest",
                instance,
                generation,
                capture_output=True,
            ).stdout.strip()
            stack.callback(cleanup, "rm", "-f", container)
            exports.extend(
                [
                    "--mount",
                    f"type=volume,source={vol},target=/run/dsh-relays/{generation},readonly",
                ]
            )
        docker(
            "run",
            "--rm",
            *flags,
            *exports,
            "--network-alias",
            "manager",
            "-e",
            "DSH_CHAT2_CONTAINER_GATE=1",
            image,
            "-m",
            "unittest",
            "discover",
            "-s",
            "tests",
            "-p",
            "test_dsh_chat2.py",
            "-k",
            "shared_generation",
        )


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "guest":
        guest(sys.argv[2], sys.argv[3])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--image", required=True)
        parser.add_argument("--deps-volume", required=True)
        parser.add_argument("--native-dependencies", default="/opt/unitag-dsh-acceptance")
        args = parser.parse_args()
        gate(args.image, args.deps_volume, args.native_dependencies)
