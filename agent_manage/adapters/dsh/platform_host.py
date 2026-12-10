"""Platform grants for one service-owned DSH container, not a shared-host worker."""

import re

from ...core.errors import APIError
from ..base import HostIsolation
from .relay_link import RelayTarget, compatible_manifest, open_bound


class DshPlatformHost:
    profile_fields = frozenset({"entryBindings", "installationSource"})
    shared_profile_fields = frozenset()
    shared_optional_profile_fields = profile_fields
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
        self.live_roster = "installationSource" in profile
        if self.live_roster:
            if (self.socket is None or "entryBindings" in profile
                    or profile["installationSource"] != "installedRoster"):
                raise ValueError("Live installation lookup requires a private Host relay")
            self.bindings = {}
            return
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

    def _matches_installation(self, native, platform, installation, metadata, installed_roster):
        if not self.live_roster:
            return self.bindings.get(native) == (platform, installation)
        return (installed_roster is True and isinstance(metadata, dict)
                and metadata.get("templateIdentify") == native and platform == f"{native}-{self.instance}"
                and bool(re.fullmatch(r"installation-[1-9][0-9]*", installation or "")))

    async def verify_grant(self, grant):
        if not grant.instance_chat:
            raise APIError("FORBIDDEN", "Expected a platform instance grant")
        if self.live_roster:
            await self.probe_shared_relay()
            manifest = self.target.manifest
            row = manifest["agents"].get(grant.native_agent_id)
            # VPSManagement authenticates the installation id. The container proves the exact
            # native/template association; names from the client are never used for resolution.
            if not self._matches_installation(grant.native_agent_id, grant.agent_identify, grant.installation_id,
                                              row, manifest.get("installedRoster")):
                raise APIError("FORBIDDEN", "Installed DSH entry does not match the platform grant")
            return
        if self.bindings.get(grant.native_agent_id) != (grant.agent_identify, grant.installation_id):
            raise APIError(
                "FORBIDDEN", "DSH installation is not bound to this instance"
            )
        if self.socket:
            await self.probe_shared_relay()

    async def verify_setup_target(self, dispatch, native, binding):
        # This is the Host's accepted package job, not a buyer installation ID or a browser ticket.
        if not dispatch or (dispatch["instance_id"], dispatch["generation"], dispatch["native_agent_id"],
                            dispatch["agent_binding"]) != (self.instance, self.generation, native, binding):
            raise APIError("FORBIDDEN", "DSH setup target differs from the recorded Host dispatch")
        if self.socket:
            await self.probe_shared_relay()
        if self.live_roster:
            manifest = self.target.manifest
            row = manifest["agents"].get(native)
            if (manifest.get("installedRoster") is not True or not isinstance(row, dict)
                    or row.get("templateIdentify") != binding or binding != native):
                raise APIError("FORBIDDEN", "DSH setup target is not the installed package")
        elif native not in self.bindings or binding not in (native, *self.bindings[native]):
            raise APIError("FORBIDDEN", "DSH setup target differs from the Host binding")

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

        def resolve_sidebar_installations(signed):
            targets = {native: (platform, key) for native, platform, key in signed}
            return {opaque: target[0] for opaque, (native, meta) in adapter.agents.items()
                    if (target := targets.get(native))
                    and self._matches_installation(native, *target, meta, adapter.installed_roster)}

        adapter.resolve_sidebar_installations = resolve_sidebar_installations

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
