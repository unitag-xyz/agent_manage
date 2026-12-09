"""Platform grants for one service-owned DSH container, not a shared-host worker."""

import re

from ...core.errors import APIError
from ..base import HostIsolation
from .relay_link import RelayTarget, compatible_manifest, open_bound


class DshPlatformHost:
    # Only the serialized deployment profile (not the grant or WS) supplies the roster.
    profile_fields = frozenset({"entryBindings"})
    shared_profile_fields = profile_fields
    has_private_relay = False

    def __init__(self, profile, mount, relay_root):
        self.target = None
        self.socket = (
            (relay_root / profile["bindingId"] / "dsh.sock")
            if relay_root is not None
            else None
        )
        self.has_private_relay = self.socket is not None
        self.instance, self.generation, self.mount = (
            profile["instanceIdentify"],
            profile["bindingId"],
            mount,
        )
        rows = profile.get("entryBindings")
        fields = ("nativeAgentId", "platformAgentIdentify", "installationId")
        if (
            not isinstance(rows, list)
            or not 1 <= len(rows) <= 128
            or any(
                not isinstance(row, dict)
                or set(row) != set(fields)
                or any(
                    not isinstance(row[k], str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", row[k])
                    for k in fields
                )
                for row in rows
            )
            or any(len({row[k].lower() for row in rows}) != len(rows) for k in fields)
        ):
            raise ValueError("Invalid or ambiguous DSH installation binding")
        self.bindings = {
            r["nativeAgentId"]: (r["platformAgentIdentify"], r["installationId"])
            for r in rows
        }

    @staticmethod
    def shared_profile(profile, relay_root):
        return profile

    async def probe_shared_relay(self):
        _, w, manifest = await open_bound(
            self.socket, self.instance, self.generation, "probe"
        )
        w.close()
        await w.wait_closed()
        if self.target and not compatible_manifest(self.target.manifest, manifest):
            raise APIError(
                "RUNTIME_MISMATCH", "DSH roster changed within the container generation"
            )
        self.target = RelayTarget(
            self.socket, self.mount, self.instance, self.generation, manifest
        )

    def registration(self, grant=None):
        if self.socket and self.target is None:
            raise APIError("NOT_READY", "No verified DSH relay for this generation")
        return {
            "id": self.instance,
            "environmentId": "host",
            "configPath": str(self.mount / "policy.json"),
            **({"_relay": self.target} if self.socket and self.target else {}),
        }

    async def verify_readiness(self):
        if self.socket:
            await self.probe_shared_relay()

    async def verify_grant(self, grant):
        if not grant.instance_chat or self.bindings.get(grant.native_agent_id) != (
            grant.agent_identify,
            grant.installation_id,
        ):
            raise APIError(
                "FORBIDDEN", "DSH installation is not bound to this instance"
            )
        if self.socket:
            await self.probe_shared_relay()

    def prepare(self, adapter, *, idle):
        if not adapter.supported or any(
            name not in {entry[0] for entry in adapter.agents.values()}
            for name in self.bindings
        ):
            raise APIError(
                "NOT_READY", "DSH version or installation roster does not match"
            )
        adapter.host_isolation = HostIsolation(self.generation, (self.mount,))
        adapter.instance_chat = True
        adapter.http_attachment_uploads = True
        adapter.idle_relay = bool(self.socket and idle)

    @staticmethod
    def pause(adapter):
        adapter.idle_relay = True

    @staticmethod
    def resume(adapter):
        adapter.idle_relay = False

    @staticmethod
    async def disconnect(adapter):
        await adapter.release_relay()

    async def resolve_grant_agent(self, adapter, workers, grant):
        return adapter.store.object_id("agent", self.instance, grant.native_agent_id)

    async def connect(self, adapter):
        await adapter.client.start()
