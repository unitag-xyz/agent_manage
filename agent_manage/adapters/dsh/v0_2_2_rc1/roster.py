"""Only the image installer's private, atomically replaced manifest supplies new presets."""
import json
import os
import re
import stat

from ....core.errors import APIError


def installed_agents(root):
    path = root / "installation.json"
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise APIError("FORBIDDEN", "DSH installation manifest must be private")
        data = json.load(source)
    if (data.get("schemaVersion"), data.get("dshVersion"), data.get("runtimeFamily")) != (1, "0.2.2-rc.1", "dsh"):
        raise APIError("UNSUPPORTED_VERSION", "Unknown DSH installation schema")
    agents = {}
    if not isinstance(data["agents"], dict) or len(data["agents"]) > 128:
        raise APIError("INVALID_ARGUMENT", "DSH roster exceeds its limit")
    for name, row in data["agents"].items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", name) or (
            row.get("agentIdentify"), row.get("presetId"), row.get("workspace")
        ) != (name, "unitag-" + name, f"agents/{name}/workspace"):
            raise APIError("RUNTIME_MISMATCH", "DSH installed agent binding does not match")
        template = row.get("templateIdentify")
        if (template is not None and (not isinstance(template, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", template))):
            raise APIError("RUNTIME_MISMATCH", "Invalid installed DSH template binding")
        if not isinstance(row.get("persona"), str):
            raise APIError("RUNTIME_MISMATCH", "Invalid installed DSH persona")
        agents[name] = {"name": name, "instructions": row["persona"],
                        **({"templateIdentify": template} if template else {})}
    return agents
