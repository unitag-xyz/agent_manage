"""Select on installed package metadata, never on a client-supplied version."""

import json
import os
import re
import stat
from pathlib import Path

from ...core.runtime import RuntimeContext
from ..base import UnsupportedRuntimeAdapter
from ...core.errors import APIError


def installed_version():
    package = Path("/opt/dsh/node_modules/@deepseek-ai/dsh/package.json")
    try:
        return json.loads(package.read_text())["version"]
    except (OSError, KeyError, ValueError) as exc:
        raise APIError("UNSUPPORTED_VERSION", "Cannot verify installed DSH version") from exc


def create_local(options):
    if installed_version() != "0.2.2-rc.1":
        raise APIError("UNSUPPORTED_VERSION", "No local adapter for this DSH version")
    if any((options.executable, options.project_dir, options.template_root, options.config_path)):
        raise APIError("UNSUPPORTED", "DSH Host uses its own fixed instance layout")
    from .v0_2_2_rc1.execution import Local
    return Local(options.dry_run)


def create_adapter(registration, store, workers, publish):
    from .relay_link import RelayTarget

    target = registration.get("_relay")
    if isinstance(target, RelayTarget):
        from .v0_2_2_rc1.adapter import DshAdapter

        ctx = RuntimeContext(
            registration["id"],
            registration["environmentId"],
            target.mount / "unused-policy",
            target.mount,
            inherit_process_env=False,
        )
        return DshAdapter(
            registration,
            ctx,
            target.manifest["version"],
            target.manifest,
            store,
            publish,
            relay=target,
        )
    if (
        "hostBinding" in registration
        or registration.get("lifecycle", "external") != "external"
    ):
        raise ValueError("DSH currently requires a dedicated local runtime")
    context, config, version = local_policy(registration)
    if version != "0.2.2-rc.1":
        return UnsupportedRuntimeAdapter(
            registration, context, engine="dsh", version=version
        )
    from .v0_2_2_rc1.adapter import DshAdapter

    return DshAdapter(registration, context, version, config, store, publish)


def local_policy(registration):
    path = Path(registration["configPath"])
    if not path.is_absolute() or path != path.resolve():
        raise ValueError("DSH config must be a canonical private absolute path")
    for item in (path, path.parent):
        info = item.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError(
                "DSH config and directory must be private to the service user"
            )
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("DSH config must be a regular file")
    config = json.loads(path.read_text(encoding="utf-8"))
    deps = Path(config["dependencies"])
    if not deps.is_absolute():
        raise ValueError(
            "DSH dependencies must be an absolute trusted installation path"
        )
    package = deps / "node_modules/@deepseek-ai/dsh/package.json"
    version = json.loads(package.read_text(encoding="utf-8"))["version"]
    context = RuntimeContext(
        registration["id"],
        registration["environmentId"],
        path,
        path.parent,
        executable=registration.get("executable", "node"),
        home=path.parent,
        inherit_process_env=False,
    )
    if version != "0.2.2-rc.1":
        return context, config, version
    if config.get("installedRoster") is True:
        from .v0_2_2_rc1.roster import installed_agents
        config["agents"] = installed_agents(path.parent)
    agents = config["agents"]
    if (
        not isinstance(agents, dict)
        or len(agents) > 128 or (not agents and config.get("installedRoster") is not True)
        or not all(
            re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", k)
            and isinstance(v, dict)
            and isinstance(v.get("name", k), str)
            and isinstance(v.get("instructions", ""), str)
            and (
                "templateIdentify" not in v
                or isinstance(v["templateIdentify"], str)
                and re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", v["templateIdentify"])
            )
            for k, v in agents.items()
        )
    ):
        raise ValueError("DSH requires explicitly registered agent identities")
    if not isinstance(config.get("key"), str) or not config["key"]:
        raise ValueError("Missing private DSH provider credential")
    return context, config, version
