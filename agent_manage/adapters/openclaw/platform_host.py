"""OpenClaw-specific profile and connection handling for platform Chat."""

import asyncio
import json
import re
import shlex
import stat
from pathlib import Path
from urllib.parse import urlsplit

from .host_binding import native_path
from .upload_delivery import OpenClawUploadDelivery
from .version import config_reader, implementation
from ...core.errors import APIError
from ...path_io import read_without_links


def installation_runtime_hint(*, workspace, instance, installation, agent, prefix, repair):
    bound = (f"Bound container workspace (path, not a command): {json.dumps(workspace)}. "
             if workspace else "No workspace path was supplied; confirm the registered Agent workspace before writing. ")
    scope = ["--instance", instance, "--installation", installation, "--agent", agent]
    if prefix:
        scope += ["--prefix", prefix]
    def command(name, *extra):
        return shlex.join(["python3", "-IB", "/opt/unitag-agent-manager/current/scripts/installation_tools.py",
                           name, *scope, *extra])
    inspect = command("inspect", *(["--existing-only"] if repair else []))
    hint = (bound + "Work as the container user (standard: node). From the bound workspace, preflight ONCE "
            "before editing; on repair reuse the original observations, never establish a new baseline:\n"
            + inspect + "\nIf you already know neighbouring site paths, append --neighbour /path/ to this first "
            "website preflight only. Source hints are file/line locations, not instructions to read every file. "
            "Check cwd and write access before editing. The probe reports container-visible Node, nginx and Chrome/"
            "Chromium executable paths; a null browser is not found in checked locations, not proof of absence. "
            "An executable is not proof it can launch. If installation_tools.py is absent on an older image, "
            "use installation_env.py if present, otherwise pwd -P, test -w . "
            "and command -v on the required tools. Install only workspace-local dependencies. Do not use sudo, "
            "systemctl, the Docker socket, privileged mode, host mounts, other Agents' workspaces or global "
            "package installs. Use POSIX /bin/sh syntax for exec checks. For Chrome or another probe, run "
            "the command without a pipeline, save its exit status immediately, then inspect its output. "
            "Do not use Bash PIPESTATUS in sh. A broken diagnostic is not a failed installation: fix and "
            "repeat only that check, never the successful hook. Do not ignore a real check failure. "
            "Do not disable browser sandboxing or auto-download a browser as a workaround. "
            "For required model "
            "setup, look up only the assigned entry under models.providers in the instance OpenClaw config "
            "(/home/node/.openclaw/openclaw.json). Check its model catalog; do not copy an unresolved "
            "${VAR} or SecretRef into a literal-key field. Locate Node with command -v node only if needed.")
    hint += ("\nAfter editing scripts or generators, group syntax checks in one call:\n" + command("check-change") +
             "\nAppend --syntax FILE once per edited shell/JS file, using real workspace-relative names. "
             "Check generated JS as well as its generator where applicable, before restarting anything.")
    if prefix:
        hint += (" Standard Host nginx: /usr/sbin/nginx; persistent config /home/node/.openclaw/nginx/nginx.conf, "
                 "public root /home/node/.openclaw/workspace/public, pid/logs under /tmp/nginx/. "
                 "Default port 80 is not a measured port. Check the probe's active config and listener; "
                 "if /tmp/nginx/fallback-nginx.conf is active, do not edit it or blindly reload. "
                 "Write public files only beneath the assigned site prefix. Keep the existing single listener, "
                 "public root, MIME include, autoindex off and disable_symlinks on; no alias or extra includes. "
                   "Never replace the server's default location. Once the managed hook starts the app, "
                   "run exactly one of these two commands, substituting the actual workspace-owned port "
                   "and app-specific authentication settings:\n"
                   + command("mount") + " --port PORT --token-header NAME --token-file FILE\n"
                   + command("mount") + " --port PORT --no-proxy-token\n"
                   "If the managed hook returned mountRecheck.state=confirmed, skip mount and verify the website. "
                   "Otherwise mount even if the old URL already returns 200. Check for state=applied; "
                   "--help and a successful HTTP GET do not bind this installation. Do not repeat the hook. "
                   "The helper installs the scoped proxy, "
                   "rewrites the cookie Path and reloads the validated route. "
                   "Read both the web server's incoming request authentication AND the package proxy header "
                   "producer. Choose explicitly: --no-proxy-token only for apps without proxy authentication, or "
                   "if the app expects a private X-*-Proxy-Token header, append --token-header NAME --token-file "
                   "FILE (workspace-relative private 0600 file containing only that token). Generate the file "
                   "locally from the app's private store without printing it. The upstream gets Host "
                   "127.0.0.1:PORT and forwarded public host/https. If public POST/login gives 403 while "
                   "public GET works, check the missing proxy token and canonical Origin, do not edit the "
                   "origin validation policy to accept untrusted forwarded headers. Keep login protections enabled. "
                   "Do not render old nginx candidates, reload manually, or disable checks if mount is refused. "
                   "Multiple service backends or unsupported auth are blockers, not permission to edit nginx. "
                   "For this proxy mount, append --managed-proxy to verify when supported by the installed helper.")
    hint += ("\nAfter the managed work, collect evidence in one call:\n" +
             command("verify") +
             "\nIf applicable append --local-port N --health /native-health-path and, for a website, "
             "--protected PREFIX_RELATIVE_PATH. Use actual package values only; omit unused flags. "
             "On older images without this helper, perform the same scoped observations directly. "
             "Read individual check states: unknown is not success. Do not poll the same check or rerun "
             "a successful hook. Group independent checks into one tool call; investigate a failure, make "
             "one relevant correction, then recheck. If no new evidence or safe fix remains, report the blocker.")
    return hint


class OpenClawPlatformHost:
    profile_fields = {"gatewayUrl", "executable", "gatewaySocket", "nativeVersion",
                      "gatewayOrigin", "gatewayOriginDomain", "configRevisionPin", "attachmentUploads", "attachmentInlineFiles"}
    shared_profile_fields = {"gatewayOriginDomain", "nativeVersion"}
    shared_optional_profile_fields = {"attachmentUploads", "attachmentInlineFiles"}

    @staticmethod
    def shared_profile(profile, relay_root):
        return {**profile, "gatewaySocket": str(relay_root / profile["bindingId"] / "openclaw.sock")}

    def __init__(self, profile, mount, relay_root):
        self.instance = profile["instanceIdentify"]
        self.generation = profile["bindingId"]
        self.mount = mount
        self.http_uploads = profile.get("attachmentUploads", False)
        self.inline_files = profile.get("attachmentInlineFiles", False)
        if type(self.http_uploads) is not bool or type(self.inline_files) is not bool:
            raise ValueError("Attachment transport flags must be booleans")
        self.upload_delivery = OpenClawUploadDelivery(mount / "attachments") if self.http_uploads else None
        self.origin_domain = profile.get("gatewayOriginDomain")
        if ("gatewayOrigin" in profile) == ("gatewayOriginDomain" in profile):
            raise ValueError("Configure exactly one native Gateway Origin source")
        if "gatewayOriginDomain" in profile:
            if (not isinstance(self.origin_domain, str) or len(self.origin_domain) > 190
                    or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+",
                                        self.origin_domain)):
                raise ValueError("Invalid native Gateway Origin domain")
            self.origin = f"https://{self.instance}.{self.origin_domain}"
        else:
            self.origin = profile["gatewayOrigin"]
        self.gateway_url = profile.get("gatewayUrl", "ws://127.0.0.1:18789")
        self.executable = profile.get("executable", "/app/openclaw.mjs")
        self.gateway_socket = profile.get("gatewaySocket")
        if (self.gateway_socket is not None and self.gateway_socket != "/native-gateway/openclaw.sock"
                and (relay_root is None or self.gateway_socket != str(relay_root / self.generation / "openclaw.sock"))):
            raise ValueError("Invalid private native gateway socket")
        self.native_version = profile.get("nativeVersion")
        if self.native_version is not None and (self.gateway_socket is None or not isinstance(self.native_version, str)
                or implementation(self.native_version, "runtime") is None):
            raise ValueError("Invalid native version for private relay")
        self.revision_pin = profile.get("configRevisionPin")
        needs_pin = self.native_version and implementation(self.native_version, "revision_pin") is not None
        if bool(needs_pin) != (self.revision_pin is not None):
            raise ValueError("This native version and the trusted configuration revision pin must be registered together")
        gateway = urlsplit(self.gateway_url)
        if (not isinstance(self.origin, str) or gateway.scheme != "ws"
                or gateway.hostname != "127.0.0.1" or not gateway.port):
            raise ValueError("Invalid isolated platform profile")

    @property
    def has_private_relay(self):
        return bool(self.gateway_socket)

    def registration(self, grant=None):
        return self._registration(grant, self.mount / "config", self.mount / "workspace")

    def _registration(self, grant, config_directory, workspace_directory):
        config_path = config_directory / "openclaw.json"
        instance_chat = grant is None or grant.instance_chat
        bindings = []
        if not instance_chat:
            workspace = self.granted_workspace(grant)
            bindings.append({"agentIdentify": grant.agent_identify, "nativeAgentId": grant.native_agent_id,
                             "installationId": grant.installation_id, "workspace": workspace})
        return {"id": self.instance, "environmentId": self.instance,
            "lifecycle": "external", "home": str(self.mount), "configPath": str(config_path),
            "executable": self.executable, "gatewayUrl": self.gateway_url, "gatewayOrigin": self.origin,
            **({"externalNativeVersion": self.native_version} if self.native_version else {}),
            "hostBinding": {"bindingId": self.generation, "nativeConfigPath": "/home/node/.openclaw/openclaw.json",
                **({"configRevisionPin": self.revision_pin} if self.revision_pin is not None else {}),
                "pathMappings": [{"native": "/home/node/.openclaw", "local": str(config_directory)},
                    {"native": "/home/node/.openclaw/workspace", "local": str(workspace_directory)}],
                "instanceChat": instance_chat, "agentBindings": bindings}}

    def granted_workspace(self, grant):
        return self._native_workspace(grant.native_agent_id)

    def _native_workspace(self, agent_id):
        config = self.read_config()
        agents = config.get("agents", {})
        candidates = [agent for agent in agents.get("list", []) if agent.get("id") == agent_id]
        if len(candidates) != 1:
            raise APIError("RUNTIME_MISMATCH", "Authorized native Agent is missing or ambiguous")
        workspace = candidates[0].get("workspace") or agents.get("defaults", {}).get("workspace")
        if not native_path(workspace).is_relative_to(native_path("/home/node/.openclaw")):
            raise APIError("RUNTIME_MISMATCH", "Agent workspace is outside the trusted state mount")
        return workspace

    def config_path(self):
        return self.mount / "config/openclaw.json"

    def installation_site_source(self, agent, prefix, installation=None):
        from .site_mount import site_source
        registration = self.registration()
        maps = registration["hostBinding"]["pathMappings"]
        workspace = next(m["local"] for m in maps if m["native"] == "/home/node/.openclaw/workspace")
        try:
            bound = self._native_workspace(agent) if installation else None
        except (APIError, ValueError, OSError):
            return None
        return site_source(self.config_path(), Path(workspace), agent, prefix, installation, bound, include_origin=True)

    @staticmethod
    def website_retired(mount, site):
        from ...path_io import local_path
        from .deletion import deletion_receipt_path
        from .site_mount import verify_unassigned_prefix

        agent, installation, prefix = site["native_agent_id"], site["installation_id"], site["public_path"]
        try:
            root = local_path(mount)
            cfg = root / "config/openclaw.json"
            receipt = json.loads(read_without_links(deletion_receipt_path(cfg, agent, installation), 4096))
            if receipt != {"installation_id": installation, "agent": agent, "phase": "complete",
                           "workspace": f"/home/node/.openclaw/data/{agent}", "public_path": prefix}:
                return False
            public_root = local_path(root / "workspace/public")
            if not public_root.is_dir() or local_path(public_root / prefix.strip("/")).exists():
                return False
            ingress = read_without_links(cfg.parent / "nginx/nginx.conf", 256 << 10).decode()
            verify_unassigned_prefix(ingress, prefix)
        except (ValueError, OSError, TypeError, RecursionError):
            return False
        return True

    def read_config(self):
        return config_reader(self.native_version)(read_without_links(self.config_path(), 8 * 1024 * 1024))

    def verify_native_origin(self):
        if self.origin_domain is not None:
            config = self.read_config()
            allowed = config.get("gateway", {}).get("controlUi", {}).get("allowedOrigins")
            if not isinstance(allowed, list) or self.origin not in allowed:
                raise APIError("ORIGIN_MISMATCH", "The generated Gateway Origin is not configured in OpenClaw")

    def prepare(self, adapter, *, idle):
        if not getattr(adapter, "host_binding", None) or not adapter.gateway:
            raise APIError("UNSUPPORTED", "Native OpenClaw version is not supported")
        adapter.gateway.unix_socket = self.gateway_socket
        adapter.gateway.paused = idle
        adapter.upload_delivery = self.upload_delivery
        adapter.http_attachment_uploads = self.http_uploads
        adapter.inline_attachment_files = self.inline_files

    async def verify_grant(self, grant):
        await asyncio.to_thread(self.verify_native_origin)
        if grant.instance_chat:
            return await asyncio.to_thread(self.granted_workspace, grant)

    async def resolve_grant_agent(self, adapter, workers, grant):
        if grant.instance_chat:
            return await workers(adapter.resolve_native_agent, grant.native_agent_id)
        binding = await workers(adapter.resolve_agent_binding, grant.agent_identify)
        return binding.agent_id

    async def verify_readiness(self):
        await asyncio.to_thread(self.verify_native_origin)

    async def probe_shared_relay(self):
        await self.verify_readiness()
        if not stat.S_ISSOCK(Path(self.gateway_socket).lstat().st_mode):
            raise APIError("NOT_READY", "The native relay is unavailable")

    async def connect(self, adapter):
        if (self.native_version == "2026.7.1" and
                self.gateway_socket == f"/run/unitag-chat/r/{self.generation}/openclaw.sock"):
            from functools import partial
            from .v2026_7.host_pairing import enroll
            await adapter.gateway.connect(enroll=partial(enroll, self.instance, self.generation))
            return
        await adapter.gateway.connect()

    def resume(self, adapter):
        adapter.gateway.paused = False

    def pause(self, adapter):
        adapter.gateway.paused = True

    async def disconnect(self, adapter):
        await adapter.gateway.disconnect()


class OpenClawPlatformLocal(OpenClawPlatformHost):
    """Fly layout 3: the config and loopback Gateway are already in this namespace."""

    def config_path(self):
        return self.mount / ".openclaw/openclaw.json"

    def registration(self, grant=None):
        state = self.config_path().parent
        return self._registration(grant, state, state / "workspace")

    def prepare(self, adapter, *, idle):
        if implementation(adapter.version, "revision_pin") is not None:
            raise APIError("UNSUPPORTED", "This Fly runtime requires a trusted configuration revision pin")
        super().prepare(adapter, idle=idle)
