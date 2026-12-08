"""DockerManager invokes this fixed, read-only release helper as the container user."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_manage.adapters.openclaw.host_snapshot import capture, initialize_native_projection

if __name__ == "__main__":
    try:
        entry = Path("/usr/local/bin/openclaw").resolve(strict=True)
        if entry != Path("/app/openclaw.mjs"):
            raise ValueError("Unexpected Host runtime entrypoint")
        print(json.dumps(capture(entry.with_name("package.json"), Path("/home/node/.openclaw"),
                                 initialize=initialize_native_projection)))
    except Exception:
        sys.exit("Native binding snapshot unavailable")
