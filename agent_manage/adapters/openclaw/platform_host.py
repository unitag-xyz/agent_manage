"""OpenClaw-specific profile and connection handling for platform Chat."""

import asyncio
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit

from .host_binding import native_path
from .upload_delivery import OpenClawUploadDelivery
from .version import config_reader, implementation
from ...core.errors import APIError
from ...path_io import read_without_links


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
        config = self.read_config()
        agents = config.get("agents", {})
        candidates = [agent for agent in agents.get("list", []) if agent.get("id") == grant.native_agent_id]
        if len(candidates) != 1:
            raise APIError("RUNTIME_MISMATCH", "Authorized native Agent is missing or ambiguous")
        workspace = candidates[0].get("workspace") or agents.get("defaults", {}).get("workspace")
        if not native_path(workspace).is_relative_to(native_path("/home/node/.openclaw")):
            raise APIError("RUNTIME_MISMATCH", "Agent workspace is outside the trusted state mount")
        return workspace

    def config_path(self):
        return self.mount / "config/openclaw.json"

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
            await asyncio.to_thread(self.granted_workspace, grant)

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
