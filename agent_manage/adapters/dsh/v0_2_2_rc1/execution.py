"""The generic agent-manage command surface on the pinned DSH Host runtime."""

import fcntl
import json
import logging
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from ....core.errors import APIError
from ....core.model_refs import model_references
from ....file_io import write_private_json
from ....homepage import initialize_homepage
from ....skill_installation import SkillInstallerMixin
from .roster import installed_agents
from .catalog import (catalog_providers, discover_labels, discover_policy, display_names, fetch_catalog,
                      refresh_policy, shop_gateway)
from ....settings import MODEL_GATEWAY_CONFIGS, normalize_image_quality, normalize_public_base_url

ROOT = Path("/var/lib/unitag-dsh")
RELAYS = Path("/tmp/unitag-chat2")  # scripts/dsh_chat_link.py
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
OPS = frozenset(("create_instance", "configure_instance", "activate_instance", "add_agent",
                 "reinstall_agent", "list_agents", "check_server_status", "get_current_model",
                 "get_supported_models", "update_model_catalog", "add_agents", "refresh_agent", "add_skill"))


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError("Invalid DSH Agent or template identifier")
    return value


def rpc(method):
    ident = uuid.uuid4().hex
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(30)
        client.connect("/tmp/unitag-dsh/bridge.sock")
        client.sendall(json.dumps({"id": ident, "method": method, "params": {}}).encode() + b"\n")
        with client.makefile("rb") as stream:
            reply = json.loads(stream.readline(2 * 1024 * 1024 + 1))
    if reply.get("id") != ident or reply.get("ok") is not True:
        raise APIError("NOT_READY", "DSH bridge did not acknowledge the request")
    return reply["result"]


def refresh_running_chat(directory):
    """Ask this container's Chat relays to use the stored model list."""

    try:
        info = directory.lstat()
    except FileNotFoundError:
        return set()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise APIError("FORBIDDEN", "Expected a private DSH relay directory")
    states = set()
    for path in directory.glob("*.sock"):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(60)
            try:
                client.connect(str(path))
            except (FileNotFoundError, ConnectionRefusedError):
                continue  # Left by an earlier container generation.
            line = b""
            try:
                client.sendall(json.dumps({"mode": "models.refresh", "generation": path.stem}).encode() + b"\n")
                with client.makefile("rb") as stream:
                    line = stream.readline(4096)
            except TimeoutError:
                states.add("busy")
                continue
            except ConnectionError:
                pass
        # A relay started by an older release closes the connection without a reply.
        states.add(json.loads(line)["state"] if line else "exited")
    return states


class Local(SkillInstallerMixin):
    restart_required = False

    def __init__(self, dry_run, root=ROOT):
        self.dry_run, self.root, self.relays = dry_run, root, RELAYS
        self.policy = root / "chat2.json"
        self.config_path = self.policy
        self.runner = SimpleNamespace(dry_run=dry_run, log=logging.getLogger(__name__).debug)

    def _skill_agent_workspace(self, name):
        if name not in installed_agents(self.root):
            raise APIError("NOT_FOUND", "Agent is not installed")
        ws = self.root / "agents" / name / "workspace"
        if ws != ws.resolve() or not ws.is_dir():
            raise APIError("FORBIDDEN", "Invalid DSH workspace")
        return ws

    def add_skill(self, request):
        with self._locked():
            return super().add_skill(request)

    def default_workspace(self, **_):
        return str(self.root / "agents")

    def register_secret(self, value):
        pass  # The CLI owns redaction. Native installer never receives the credential.

    def operation(self, name):
        if name not in OPS:
            raise APIError("UNSUPPORTED", "This DSH version does not implement this CLI operation")
        return getattr(self, name)

    @contextmanager
    def _locked(self):
        if self.dry_run:
            yield
            return
        with (self.root / ".manager-provision.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _settings(self, req):
        if req.workspace_root != self.default_workspace() or req.local or not req.rollback_on_fail:
            raise APIError("UNSUPPORTED", "Unsupported DSH workspace or installation options")
        site = normalize_public_base_url(req.base_url)
        old = json.loads(self.policy.read_text()) if self.policy.exists() else {}
        if old and not req.model_key and not req.model:
            return old
        key = req.model_key or old.get("key")
        model = req.model or os.environ.get("UNITAG_DSH_MODEL_ID") or old.get("model", {}).get("id")
        if not key and not model:
            return None
        if not key or not isinstance(model, str) or not 0 < len(model) <= 200:
            raise ValueError("Both an instance credential and a configured DSH model are required")
        model_policy = {"id": model, "baseUrl": MODEL_GATEWAY_CONFIGS[req.model_env].model_base_url(req.ai_shop),
                        "api": "openai-completions"}
        # Provisioning repeats its original model id, which update-model may have replaced since.
        known = {old.get("model", {}).get("id"), old.get("provisionedModel")}
        if old and (old.get("key") != key or model not in known
                    or any(old.get("model", {}).get(k) != model_policy[k] for k in ("baseUrl", "api"))):
            raise APIError("CONFLICT", "Replacing a provisioned DSH model policy needs coordinated runtime reload")
        if not old and not self.dry_run:
            model_policy = discover_policy(model_policy, MODEL_GATEWAY_CONFIGS[req.model_env].model_catalog_url(req.ai_shop))
        return {**old, "dependencies": "/opt/dsh", "installedRoster": True, "key": key,
                "model": old.get("model", model_policy), "publicBaseUrl": site,
                "imageQuality": normalize_image_quality(req.image_quality)}

    def configure_instance(self, req):
        if req.template_name or req.agent_zip:
            return self.create_instance(req)
        with self._locked():
            settings = self._settings(req)
            if settings is None:
                raise ValueError("Missing DSH model configuration")
            if not self.dry_run:
                write_private_json(self.policy, settings)
                self._ensure_homepage(settings)
        return {"ok": True, "configured": not self.dry_run}

    activate_instance = configure_instance

    def create_instance(self, req):
        template = identifier(req.template_name)
        with self._locked():
            settings = self._settings(req)
            result = self._install("create-instance", template, template, archive=req.agent_zip)
            if settings and not self.dry_run:
                write_private_json(self.policy, settings)
                self._ensure_homepage(settings)
        return result

    def _install(self, mode, agent, template, *, archive=None, digest=None, url=None):
        agent, template = identifier(agent), identifier(template)
        staged_template = os.environ.get("UNITAG_DSH_TEMPLATE")
        if staged_template and template != staged_template:
            raise APIError("DSH_TEMPLATE_MISMATCH", "Template name does not match the staged archive")
        digest = digest or os.environ.get("UNITAG_DSH_ARCHIVE_SHA256", "")
        if os.environ.get("UNITAG_DSH_OPERATION_ID") and not digest:
            raise APIError("DSH_ARCHIVE_MISMATCH", "Host installation requires a verified template digest")
        if (digest or url or mode in ("refresh-agent", "reinstall-agent")) and not re.fullmatch("[0-9a-fA-F]{64}", digest):
            raise ValueError("Invalid or missing DSH template SHA-256")
        if url:
            from ....template_download import download_template_archive, validate_template_url
            if archive or os.environ.get("UNITAG_DSH_OPERATION_ID"):
                raise ValueError("Host commands accept only the broker-staged archive")
            validate_template_url(url)
            if not self.dry_run:
                with tempfile.TemporaryDirectory() as temp:
                    try:
                        source = download_template_archive(url, Path(temp) / "template.zip",
                                                           expected_sha256=digest, max_bytes=128 * 1024 * 1024)
                    except (OSError, ValueError) as exc:
                        raise APIError("DSH_ARCHIVE_INVALID", "Could not download or verify DSH template") from exc
                    return self._install(mode, agent, template, archive=source, digest=digest)
        source = Path(archive) if archive else self.root / "templates" / (template + ".zip")
        if self.dry_run:
            return {"ok": True, "dry_run": True, "agent_name": agent}
        op = os.environ.get("UNITAG_DSH_OPERATION_ID", "")
        result = subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("install_host.py")),
                                 str(self.root), mode, agent, template, str(source), digest.lower(), op],
                                capture_output=True, check=False)
        if result.returncode:
            raise APIError("DSH_INSTALL_FAILED", "DSH installer did not return a receipt")
        reply = json.loads(result.stdout)
        if "error" in reply:
            raise APIError(reply["error"], "The DSH installer rejected the package or installation state")
        if agent not in rpc("agent.reload")["agents"]:
            raise APIError("NOT_READY", "Installed DSH agent has not been registered")
        if mode != "create-instance" and self.policy.is_file():
            settings = json.loads(self.policy.read_text())
            self._ensure_homepage(settings)
        return {"ok": True, "agent_name": agent, **reply["result"]}

    def _ensure_homepage(self, settings):
        initialize_homepage(self.root / "workspace/public", settings.get("publicBaseUrl"), dry_run=False)

    def add_agent(self, *, template_name, agent_name=None, workspace_root=None, model=None, base_url=None,
                  template_zip_url=None, template_zip_sha256=None):
        if workspace_root not in (None, self.default_workspace()) or model:
            raise APIError("UNSUPPORTED", "A DSH add-on cannot override the workspace or instance model")
        normalize_public_base_url(base_url)
        with self._locked():
            return self._install("add-agent", agent_name or template_name, template_name,
                                 digest=template_zip_sha256, url=template_zip_url)

    def add_agents(self, req):
        if req.workspace_root != self.default_workspace() or any(
            item.workspace or item.model or item.template_zip_url for item in req.agents
        ):
            raise APIError("UNSUPPORTED", "Batch requires staged templates and the instance workspace")
        names = [identifier(item.agent_name) for item in req.agents]
        if len(set(names)) != len(names):
            raise ValueError("Duplicate batch Agent")
        normalize_public_base_url(req.base_url)
        with self._locked():
            plan = []
            installed = None
            for item in req.agents:
                template = identifier(item.template_name or item.agent_name)
                digest = item.template_zip_sha256
                if not digest:
                    # The order batch format names templates, not URLs. Only reuse a ZIP
                    # whose digest is attested by an existing successful installation.
                    if installed is None:
                        installed = json.loads((self.root / "installation.json").read_text())["agents"]
                    hashes = {r["sourceSha256"] for r in installed.values() if r.get("templateIdentify") == template}
                    if len(hashes) != 1:
                        raise ValueError("Batch needs one previously verified template or an explicit digest")
                    digest = hashes.pop()
                if not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
                    raise ValueError("Invalid batch template digest")
                plan.append((item.agent_name, template, digest))
            return {"agents": [self._install("add-agent", agent, template, digest=digest)
                               for agent, template, digest in plan]}

    def reinstall_agent(self, *, template_name, agent_name, template_zip_sha256, template_zip_url=None, **_):
        with self._locked():
            return self._install("reinstall-agent", agent_name, template_name, digest=template_zip_sha256, url=template_zip_url)

    def refresh_agent(self, req):
        if req.template_dir or req.models_only or req.restart or req.replace_modified or req.template_version:
            raise APIError("UNSUPPORTED", "DSH supports only safe staged template refresh")
        template = req.template_name or (Path(req.agent_zip).stem if req.agent_zip else req.agent_name)
        with self._locked():
            return self._install("refresh-agent", req.agent_name, template, archive=req.agent_zip,
                                 digest=req.template_zip_sha256, url=req.template_zip_url)

    def list_agents(self):
        agents = [{"id": name} for name in rpc("agent.list")["agents"]]
        return {"ok": True, "agent_count": len(agents), "agents": agents}

    def check_server_status(self):
        return {"ok": True, "runtime": "dsh", "version": rpc("agent.list")["dshVersion"]}

    def _model(self):
        if not self.policy.is_file():
            raise APIError("NOT_READY", "DSH instance model is not configured")
        return json.loads(self.policy.read_text())["model"]

    def get_current_model(self):
        model = self._model()
        reference = model_references([model["id"]], discover_labels(model)[1])[model["id"]]
        return {"ok": True, "current_model": reference, "configured_default_model": reference}

    def update_model_catalog(self):
        with self._locked():
            before = self._model()["id"]
            settings = json.loads(self.policy.read_text())
            old = settings["model"]
            bound = shop_gateway(old["baseUrl"])
            if bound is None:
                raise APIError("UNSUPPORTED", "The configured DSH model route has no shop catalog")
            catalog = fetch_catalog(bound[0].model_catalog_url(bound[1]))
            model = refresh_policy(old, catalog)
            if model is None:
                raise APIError("NOT_READY", "The shop model catalog is unavailable or empty; models are unchanged")
            previous, ids = ([m["id"] for m in (x, *x.get("alternatives", []))] for x in (old, model))
            refs = model_references([*previous, *ids], catalog_providers(old, catalog))
            result = {"ok": True, "current_model_before": refs[before], "current_model_after": refs[model["id"]],
                      "supported_model_refs": [refs[i] for i in ids],
                      "added": sorted(refs[i] for i in set(ids) - set(previous)),
                      "removed": sorted(refs[i] for i in set(previous) - set(ids)), "changed": model != old}
            if self.dry_run:
                return {**result, "dry_run": True}
            if model != old:
                origin = {} if model["id"] == before else {"provisionedModel": settings.get("provisionedModel", before)}
                write_private_json(self.policy, {**settings, **origin, "model": model})
            try:
                states = refresh_running_chat(self.relays)
                if "failed" in states:
                    raise APIError("DSH_MODEL_REFRESH_FAILED",
                                   "Chat could not load the new models; it keeps serving the previous list")
            except Exception:
                if model != old:
                    write_private_json(self.policy, settings)
                raise
            applied = ("restart_required" if "exited" in states else "when_idle" if "busy" in states
                       else "now" if states else "next_use")
            return {**result, "applied": applied, "restart_required": applied == "restart_required"}

    def get_supported_models(self):
        model = self._model()
        ids = [x["id"] for x in (model, *model.get("alternatives", []))]
        names, providers = discover_labels(model)
        refs = model_references(ids, providers)
        return {"ok": True, "current_model": refs[model["id"]], "configured_default_model": refs[model["id"]],
                "supported_model_refs": [refs[i] for i in ids], "models": [
                    {"id": i, "model_ref": refs[i], "name": name}
                    for i, name in display_names(ids, names).items()]}
