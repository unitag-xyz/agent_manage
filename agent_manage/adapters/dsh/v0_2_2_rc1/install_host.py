"""Isolated entry point for the pinned Host image's existing ZIP converter."""

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path

sys.path.insert(0, "/opt/unitag-dsh")
from agent_manage.dsh_installation import DshInstallation, DshInstallError, write_private_json
from agent_manage.provisioning import ProvisioningMixin


def reject(code):
    raise DshInstallError(code, "install", code)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class HostInstallation(DshInstallation):
    """Resolve binary-presence requirements from the image, never from tenant shell snippets."""

    @staticmethod
    def _convert(source, workspace, agent, digest):
        file = source / "template.yaml"
        original = file.read_bytes()
        text = original.decode("utf-8")
        manifest = (json.loads(text) if text.lstrip().startswith("{") else
                    ProvisioningMixin()._parse_template_manifest(text, file))
        if not isinstance(manifest, dict) or not manifest.get("requiredLibraries"):
            return DshInstallation._convert(source, workspace, agent, digest)
        libraries = manifest["requiredLibraries"]
        if not isinstance(libraries, list) or len(libraries) > 64:
            reject("DSH_CAPABILITY_UNSUPPORTED")
        for item in libraries:
            if (not isinstance(item, dict) or set(item) - {"name", "bin", "required", "installCommand"}
                    or type(item.get("required", True)) is not bool):
                reject("DSH_CAPABILITY_UNSUPPORTED")
            binary = item.get("bin")
            if not isinstance(binary, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,79}", binary):
                reject("DSH_CAPABILITY_UNSUPPORTED")
            if not shutil.which(binary, path="/usr/local/bin:/usr/bin:/bin:/usr/sbin"):
                if item.get("required", True) or item.get("installCommand"):
                    reject("DSH_CAPABILITY_UNSUPPORTED")
        # The image converter operates on an extracted scratch tree. Keep the
        # original manifest in both the delivered workspace and repair baseline.
        del manifest["requiredLibraries"]
        file.write_text(json.dumps(manifest), encoding="utf-8")
        try:
            record = DshInstallation._convert(source, workspace, agent, digest)
        finally:
            file.write_bytes(original)
        dest = workspace / "template.yaml"
        dest.write_bytes(original)
        record["baseline"]["template.yaml"] = sha(dest)
        return record


class HandoffInstallation(HostInstallation):
    """Stage lifecycle inputs as data; only the bound setup run may execute them."""

    @staticmethod
    def _convert(source, workspace, agent, digest):
        inputs = [n for n in ("install.md", "install.sh") if (source / n).is_file()]
        if not inputs and (source / "start.sh").exists():
            reject("DSH_CAPABILITY_UNSUPPORTED")
        manifest_file = source / "template.yaml"
        text = manifest_file.read_text(encoding="utf-8")
        manifest = (json.loads(text) if text.lstrip().startswith("{") else
                    ProvisioningMixin()._parse_template_manifest(text, manifest_file))
        item = {"agent_name": agent, "inputs": inputs, "state": "awaitingHost"}
        path = manifest.get("publicPath")
        legacy = source / "runtime-manifest.json"
        if inputs and path is None and "hasWebsite" not in manifest and legacy.is_file() and legacy.stat().st_size <= 65536:
            try:
                meta = json.loads(legacy.read_bytes())
            except ValueError:
                meta = None
            website = (isinstance(meta, dict) and type(meta.get("schemaVersion")) is int
                       and meta["schemaVersion"] == 1 and meta.get("packageType") == "agent-with-website-source")
        else:
            website = manifest.get("hasWebsite") is True
        if website and path is None:
            ident = manifest.get("id")
            if not isinstance(ident, str) or "/" in ident:
                reject("DSH_PUBLIC_PATH_INVALID")
            path = "/" + ident + "/"
        if path is not None:
            if (not isinstance(path, str) or len(path) > 256 or not path.startswith("/")
                    or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p)
                           for p in path.removesuffix("/")[1:].split("/"))
                    or path.split("/")[1] in {"api", "edgegateway", "healthz"}):
                reject("DSH_PUBLIC_PATH_INVALID")
            item["publicPath"] = path.rstrip("/") + "/"
        # Use the pinned converter's safety checks, roster and persona conversion.
        # Move only files handled by this adapter out of its scratch input.
        handled = []
        if "install.sh" in inputs:
            handled.append("install.sh")
        heartbeat = source / "HEARTBEAT.md"
        if heartbeat.is_file() and heartbeat.stat().st_size < 1024:
            lines = [s.strip() for s in heartbeat.read_text(encoding="utf-8").splitlines()
                     if s.strip() and not s.lstrip().startswith("#")]
            if lines == ["No recurring jobs are enabled by this template. Lifecycle execution belongs to the platform; do not create duplicate startup or scheduled tasks."]:
                handled.append("HEARTBEAT.md")
        with tempfile.TemporaryDirectory(dir=source.parent) as scratch:
            for name in handled:
                (source / name).replace(Path(scratch) / name)
            record = HostInstallation._convert(source, workspace, agent, digest)
            for name in handled:
                dest = workspace / name
                (Path(scratch) / name).replace(dest)
                record["baseline"][name] = sha(dest)
        record["installationHandoff"] = [item] if inputs else []
        return record


def repair(target, snapshot, agent, template, digest, operation, mode):
    # The native converter validates the entire replacement before touching the
    # live workspace. Never replace the agent directory (sessions may be open).
    with tempfile.TemporaryDirectory(dir=target.root) as scratch:
        stage = type(target)(Path(scratch))
        stage.install(agent, snapshot, "prepare", mode="create-instance")
        new = stage.read_state()["agents"][agent]
        new["templateIdentify"] = template
        with target._lock():
            state = target.read_state()
            old = state["agents"][agent]
            stamp = {"agentIdentify": agent, "sourceSha256": digest, "mode": mode}
            previous = state["operations"].get(operation)
            if previous and previous != stamp:
                reject("DSH_OPERATION_CONFLICT")
            if (old.get("templateIdentify", template) != template
                    or ("templateIdentify" not in old and old["sourceSha256"] != digest)):
                reject("DSH_TEMPLATE_MISMATCH")
            if previous:
                if old["sourceSha256"] != digest:
                    reject("DSH_OPERATION_CONFLICT")
                return {"agentIdentify": agent, "sourceSha256": digest, "replayed": True}
            base = target.root / "agents" / agent / "workspace"
            if base != base.resolve() or not base.is_dir():
                reject("DSH_RECOVERY_REQUIRED")
            pending = []
            for rel in old["baseline"].keys() | new["baseline"].keys():
                dest = base / rel
                if not dest.is_relative_to(base) or dest != dest.resolve() or (dest.exists() and not dest.is_file()):
                    reject("DSH_WORKSPACE_CONFLICT")
                before, after = old["baseline"].get(rel), new["baseline"].get(rel)
                actual = sha(dest) if dest.exists() else None
                if actual == after:
                    continue
                if actual is not None and actual != before:
                    if before == after:
                        continue  # User edit, no upstream change.
                    reject("DSH_WORKSPACE_CONFLICT")
                pending.append((rel, dest, after))
            for rel, dest, after in pending:
                if after is None:
                    dest.unlink(missing_ok=True)
                else:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(stage.root / "agents" / agent / "workspace" / rel, dest)
            state["agents"][agent] = new
            state["operations"][operation] = stamp
            write_private_json(target.manifest, state)
            return {"agentIdentify": agent, "sourceSha256": digest, "replayed": bool(previous)}


def execute(root, mode, agent, template, archive, expected, cmd):
    handoff = os.environ.get("UNITAG_HOST_INSTALL_HANDOFF") == "1"
    if handoff and (not expected or not cmd or mode not in {"create-instance", "add-agent", "reinstall-agent"}):
        reject("DSH_INVALID_HANDOFF")
    target = (HandoffInstallation if handoff else HostInstallation)(Path(root))
    with tempfile.TemporaryDirectory(dir=root) as temp:
        snapshot = Path(temp) / "template.zip"
        with Path(archive).open("rb") as source, snapshot.open("wb") as out:
            if os.fstat(source.fileno()).st_size > 128 * 1024 * 1024:
                reject("DSH_ARCHIVE_INVALID")
            size = 0
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                if size > 128 * 1024 * 1024:
                    reject("DSH_ARCHIVE_INVALID")
                out.write(chunk)
        digest = sha(snapshot)
        if expected and digest != expected:
            reject("DSH_ARCHIVE_MISMATCH")
        with zipfile.ZipFile(snapshot) as z:
            paths = {n for n in z.namelist() if not n.endswith("/") and n.split("/", 1)[0] not in {"__MACOSX", ".DS_Store"}}
            tops = {n.split("/", 1)[0] for n in paths}
            prefix = next(iter(tops)) + "/" if len(tops) == 1 and "template.yaml" not in paths else ""
            if not handoff and any(prefix + name in paths for name in ("install.md", "install.sh", "start.sh")):
                reject("DSH_CAPABILITY_UNSUPPORTED")
        state = target.read_state()
        # A manual repair is a new intent; a queued Host retry retains its operation ID.
        nonce = cmd or (uuid.uuid4().hex if mode in ("refresh-agent", "reinstall-agent") else digest)
        ident = hashlib.sha256(json.dumps([nonce, agent, template, mode]).encode()).hexdigest()
        if mode == "refresh-agent" and agent not in state["agents"]:
            reject("DSH_AGENT_NOT_INSTALLED")
        if mode in ("reinstall-agent", "refresh-agent") and agent in state["agents"] and state["operations"].get(ident, {}).get("mode") != "add-agent":
            result = repair(target, snapshot, agent, template, digest, ident, mode)
        else:
            if agent not in state["agents"] and len(state["agents"]) >= 128:
                reject("DSH_AGENT_LIMIT")
            if ident in state["operations"] and state["agents"].get(agent, {}).get("sourceSha256") != digest:
                reject("DSH_OPERATION_CONFLICT")
            native_mode = "add-agent" if mode == "reinstall-agent" else mode
            result = target.install(agent, snapshot, ident, mode=native_mode)
        with target._lock():
            state = target.read_state()
            record = state["agents"][agent]
            record["templateIdentify"] = template
            if handoff:
                rows = record.get("installationHandoff", [])
                if rows:
                    sys.path.insert(0, str(Path(__file__).resolve().parent))
                    from instance_setup import prepare
                    try:
                        prepare([os.environ.get("UNITAG_DSH_INSTALL_INSTANCE"), os.environ.get("UNITAG_DSH_INSTALL_GENERATION"),
                                 cmd, agent, digest], record, rows[0], target.root)
                    except ValueError:
                        reject("DSH_WORKSPACE_CONFLICT")
                result["installationHandoff"] = rows
            write_private_json(target.manifest, state)
        return result


if __name__ == "__main__":
    try:
        print(json.dumps({"result": execute(*sys.argv[1:])}))
    except DshInstallError as exc:
        print(json.dumps({"error": exc.code}))
    except (OSError, ValueError, zipfile.BadZipFile):
        print(json.dumps({"error": "DSH_ARCHIVE_INVALID"}))
