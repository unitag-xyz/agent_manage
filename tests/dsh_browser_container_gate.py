"""Offline Manager tool -> isolated pinned renderer smoke. Requires both images already local."""
import subprocess
import time
import uuid
from pathlib import Path


def docker(*args):
    return subprocess.check_output(["docker", *map(str, args)], text=True, timeout=60).strip()


def main():
    name = "dsh-preview-test-" + uuid.uuid4().hex
    volume = docker("volume", "create", name)
    container = None
    isolation = ["--pull=never", "--read-only", "--network=none", "--cap-drop=ALL",
                 "--security-opt=no-new-privileges", "--user=1000:1000", "--pids-limit=128",
                 "--memory=512m", "--memory-swap=512m", "--tmpfs=/tmp:rw,nosuid,nodev,size=128m"]
    try:
        container = docker("run", "-d", *isolation, "--cpus=1",
                           "--mount", f"type=volume,src={volume},dst=/run/preview",
                           "unitag-local/dsh-preview:volume-recovery-candidate")
        for _ in range(50):
            if subprocess.run(["docker", "exec", container, "test", "-S", "/run/preview/preview.sock"]).returncode == 0:
                break
            time.sleep(.1)
        else:
            raise RuntimeError("Renderer did not become ready")
        repo = Path(__file__).resolve().parents[1]
        print(docker("run", "--rm", *isolation,
                     "--mount", f"type=volume,src={volume},dst=/run/preview,readonly",
                     "--mount", f"type=bind,src={repo},dst=/repo,readonly",
                     "--entrypoint", "node", "unitag-local/dsh-host:diagnostics-candidate",
                     "/repo/tests/dsh_browser_result_gate.mjs"))
    finally:
        if container:
            docker("rm", "-f", container)
        docker("volume", "rm", volume)


if __name__ == "__main__":
    main()
