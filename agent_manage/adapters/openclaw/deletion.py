"""Scoped, resumable disposal of an attached OpenClaw Agent."""

import json
import os
import re
import shutil
from pathlib import Path

from ...file_io import sync_directory, write_private_json
from ...path_io import local_path, read_without_links
from ...template_safety import validate_safe_name
from .site_mount import scoped_unmount
from .version import detect_version


def _read_object(path):
    try:
        value = json.loads(read_without_links(path, 256 << 10))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict):
        raise ValueError("Invalid Agent deletion record")
    return value


def _offline(workspace):
    if not Path("/proc/self/cmdline").is_file() or not shutil.rmtree.avoids_symlink_attacks:
        raise ValueError("Agent deletion requires a Linux runtime")
    for process in Path("/proc").glob("[0-9]*"):
        try:
            args = (process / "cmdline").read_bytes().split(b"\0")
            name = (process / "comm").read_bytes().strip()
        except FileNotFoundError:
            continue
        except PermissionError:
            raise ValueError("Cannot verify the native Gateway is stopped") from None
        if (name.startswith(b"openclaw-gate") or b"openclaw-gateway" in args
            or (b"gateway" in args and any(b"openclaw" in arg for arg in args[:4]))):
            raise ValueError("Stop the native OpenClaw Gateway before deleting an Agent")
        try:
            working_dir = Path(os.readlink(process / "cwd"))
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if working_dir.is_relative_to(workspace):
            raise ValueError("Stop processes running in the Agent workspace before deleting it")


def _delete_tree(path):
    path = local_path(path)
    if path.exists():
        if not shutil.rmtree.avoids_symlink_attacks or not path.is_dir() or path.is_mount():
            raise ValueError("Unsafe Agent directory")
        shutil.rmtree(path)


def _reject_mounts(*targets):
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4]))
        if any(mount.is_relative_to(target) for target in targets):
            raise ValueError("Agent directories contain a mounted filesystem")


def _verify_workspace_identity(workspace, identity):
    if not isinstance(identity, list) or len(identity) != 2 or any(type(n) is not int for n in identity):
        raise ValueError("Installation receipt does not record a workspace identity")
    if local_path(workspace).exists():
        info = workspace.stat()
        if [info.st_dev, info.st_ino] != identity:
            raise ValueError("Agent workspace was replaced after installation")


def deletion_receipt_path(config, agent, installation):
    validate_safe_name(agent, "agent_name")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", installation):
        raise ValueError("Invalid installation ID")
    return local_path(config.parent / "agent-manage/deletions/history" / agent / installation / "deleted.json")


class AgentDeletionMixin:
    def delete_agent(self, *, agent_name, installation_id):
        name = validate_safe_name(agent_name, "agent_name")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name) or name == "main":
            raise ValueError("Only an attached non-main Agent can be deleted")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", installation_id):
            raise ValueError("Invalid installation ID")
        if detect_version(self.bin) != "2026.7.1":
            raise ValueError("Agent deletion is not supported for this OpenClaw version")
        root = local_path(self.config_path.parent)
        workspace = local_path(root / "data" / name)
        native = local_path(root / "agents" / name)
        sessions = local_path(native / "sessions")
        agent_dir = local_path(native / "agent")
        config = self._load_config()
        if config.get("gateway", {}).get("mode", "local") != "local" or any(
            os.environ.get(key) for key in ("OPENCLAW_GATEWAY_URL", "CLAWDBOT_GATEWAY_URL")
        ):
            raise ValueError("Agent deletion requires the local OpenClaw environment")
        agent_config = config.get("agents", {})
        entries = agent_config.get("list", [])
        if not isinstance(entries, list) or any(not isinstance(a, dict) for a in entries):
            raise ValueError("Cannot verify native Agent paths")
        if config.get("session", {}).get("store"):
            raise ValueError("Custom OpenClaw session stores are not supported by Agent deletion")
        matches = [a for a in entries if str(a.get("id", "")).strip().lower() == name]
        default = next((a for a in entries if a.get("default")), entries[0] if entries else {})
        if len(matches) > 1 or (matches and (matches[0] is default or matches[0].get("isDefault"))):
            raise ValueError("Cannot delete a default or ambiguous Agent")
        if matches:
            item = matches[0]
            if (item.get("id") != name or item.get("workspace") != str(workspace)
                or item.get("agentDir") not in (None, str(agent_dir))):
                raise ValueError("Agent does not use the expected dedicated native paths")
        for other in [agent_config.get("defaults", {}), *(a for a in entries if a.get("id") != name)]:
            for field in ("workspace", "agentDir"):
                if value := other.get(field):
                    path = Path(value).expanduser().resolve()
                    if any(target.is_relative_to(path) or path.is_relative_to(target) for target in (workspace, native)):
                        raise ValueError("Agent paths overlap another Agent's data")
        state = root / "agent-manage"
        hook = local_path(state / "hooks" / f"{name}.json")
        journal = local_path(state / "deletions" / f"{name}.json")
        receipt = _read_object(hook)
        record = _read_object(journal)
        binding = {"installation_id": installation_id, "workspace": str(workspace)}
        if record and any(record.get(k) != v for k, v in binding.items()):
            if record.get("phase") != "complete":
                raise ValueError("Another Agent deletion is incomplete")
            record = None
        if receipt is None:
            if (matches or not record or record.get("phase") != "complete" or workspace.exists()
                or sessions.exists() or agent_dir.exists()):
                raise ValueError("No matching managed installation receipt")
            return {"ok": True, "agent_name": name, "state": "deleted"}
        if any(receipt.get(k) != v for k, v in binding.items()):
            raise ValueError("Installation receipt does not match this Agent generation")
        if receipt.get("setup_status") not in ("complete", "failed", "blocked", "repairable"):
            raise ValueError("Agent installation has not reached a safe deletion state")
        workspace_identity = receipt.get("workspace_identity")
        _verify_workspace_identity(workspace, workspace_identity)
        if not matches and not record:
            raise ValueError("Native Agent missing without a matching deletion record")
        if record and record.get("phase") == "complete":
            if matches or workspace.exists() or sessions.exists() or agent_dir.exists():
                raise ValueError("Agent was recreated after deletion")
            hook.unlink(missing_ok=True)
            return {"ok": True, "agent_name": name, "state": "deleted"}
        if self.runner.dry_run:
            return {"ok": True, "agent_name": name, "state": "preview"}
        _offline(workspace)
        _reject_mounts(workspace, native)
        completion = deletion_receipt_path(self.config_path, name, installation_id)
        baseline = local_path(state / "agents" / f"{name}.json")
        if baseline.exists():
            data = json.loads(read_without_links(baseline, 32 << 20))
            if not isinstance(data, dict) or (data.get("agent_name"), data.get("workspace"), data.get("config_path")) != (
                    name, str(workspace), str(self.config_path)):
                raise ValueError("Template baseline belongs to another Agent or workspace")
        site = scoped_unmount(self.config_path, name, workspace, installation_id, apply=False)
        public_path = site.prefix if site else (record or {}).get("public_path")
        mounted = bool((site and site.mounted) or (record or {}).get("mounted"))
        if record and record.get("public_path") and site and record["public_path"] != site.prefix:
            raise ValueError("The pending deletion belongs to another website assignment")
        if not public_path and matches and workspace.exists():
            manifest = self._load_template_manifest(workspace)
            runtime = _read_object(local_path(workspace / "runtime-manifest.json")) or {}
            if (manifest.get("hasWebsite") or manifest.get("publicPath")
                or runtime.get("packageType") == "agent-with-website-source"):
                raise ValueError("Website exists without a verified management assignment")
        journal.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private_json(journal, {**binding, "phase": "deleting", "public_path": public_path, "mounted": mounted})
        if site and scoped_unmount(self.config_path, name, workspace, installation_id, apply=True, expected=site) != site:
            raise ValueError("Website assignment disappeared during deletion")
        _offline(workspace)
        _reject_mounts(workspace, native)
        if matches:
            result = self.runner.run_json([self.bin, "agents", "delete", name, "--force", "--json"],
                                          timeout=self.OPENCLAW_COMMAND_TIMEOUT_SECONDS,
                                          env_overrides={"OPENCLAW_CONFIG_PATH": str(self.config_path),
                                                         "OPENCLAW_STATE_DIR": str(root)})
            if not isinstance(result, dict) or result.get("agentId") != name or result.get("workspaceRetained"):
                raise RuntimeError("Native Agent deletion was not confirmed")
        if any(a.get("id") == name for a in self._load_config().get("agents", {}).get("list", [])):
            raise RuntimeError("Native Agent is still registered")
        _offline(workspace)
        _reject_mounts(workspace, native)
        _verify_workspace_identity(workspace, workspace_identity)
        _delete_tree(workspace)
        _delete_tree(sessions)
        _delete_tree(agent_dir)
        if workspace.exists() or sessions.exists() or agent_dir.exists():
            raise RuntimeError("Agent workspace or sessions remain")
        completion.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if baseline.exists():
            archived = local_path(completion.parent / "template-state.json")
            if archived.exists():
                raise ValueError("Another template baseline was created during deletion")
            baseline.rename(archived)
            sync_directory(archived.parent)
            sync_directory(baseline.parent)
        finished = {**binding, "agent": name, "phase": "complete", "public_path": public_path}
        write_private_json(completion, finished)
        write_private_json(journal, finished)
        hook.unlink(missing_ok=True)
        return {"ok": True, "agent_name": name, "state": "deleted", "website_route_removed": mounted}
