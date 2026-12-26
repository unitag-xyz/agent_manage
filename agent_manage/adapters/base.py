"""Contract shared by the service and each runtime implementation."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable, Protocol, runtime_checkable

from ..core.contracts import FUTURE_METHODS, METHODS
from ..core.errors import APIError
from ..core.runtime import RuntimeContext

if TYPE_CHECKING:
    from ..core.service import Service, Workers
    from ..platform_exchange import PlatformChatGrant


@runtime_checkable
class ObservedNativeRuns(Protocol):
    """Optional: recognize stored Runs discovered without a Manager operation."""

    def is_observed_native_run(self, data: dict) -> bool: ...


@dataclass(frozen=True)
class HostIsolation:
    binding_id: str
    local_roots: tuple[Path, ...]
    # Namespaced opaque identities for native resources that tenants may not share.
    exclusive_resources: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True)
class InlineAttachments:
    image_types: tuple[str, ...]
    file_types: tuple[str, ...]
    max_image_bytes: int
    image_limit_message: str


@dataclass(frozen=True)
class NativeInlineFiles:
    file_types: tuple[str, ...]
    max_file_bytes: int
    max_image_count: int


@dataclass(frozen=True)
class ResolvedAgentBinding:
    agent_id: str
    installation_id: str


class UploadDelivery(Protocol):
    def available(self) -> bool: ...


class HostBoundRuntime(Protocol):
    @property
    def host_isolation(self) -> HostIsolation | None: ...
    @property
    def instance_chat(self) -> bool: ...
    def resolve_agent_binding(self, identify: str) -> ResolvedAgentBinding: ...
    def resolve_installed_agents(self, targets: dict[str, str]) -> dict[str, str]: ...


class InlineAttachmentRuntime(Protocol):
    inline_attachments: InlineAttachments


@runtime_checkable
class ThreadWatchRuntime(Protocol):
    def watch_thread(self, thread_id: str) -> Callable[[], None]: ...


class RuntimeAdapter(Protocol):
    runtime_id: str
    engine: str
    version: str
    supported: bool
    context: RuntimeContext
    registration: dict
    control_workers: Workers
    media_workers: Workers

    def capabilities(self) -> dict: ...
    def resolve_scope(self, method: str, params: dict) -> str | None: ...
    async def invoke(self, method: str, params: dict) -> dict: ...
    async def resource_chunk(
        self, identifier: str, cursor: str | None = None, *,
        offset: int | None = None, length: int | None = None,
    ) -> dict: ...
    async def close(self) -> None: ...

    # Optional features. Shared code may probe only names declared here, so an engine that
    # leaves one out gets this documented default rather than a silently missing attribute.
    host_isolation: HostIsolation | None = None
    instance_chat: bool = False
    inline_attachments: InlineAttachments | None = None
    local_inline_images: bool = False
    inline_attachment_files: bool = False
    native_inline_files: Callable[[], NativeInlineFiles | None] | None = None
    upload_delivery: UploadDelivery | None = None
    http_attachment_uploads: bool = False
    resolve_agent_binding: Callable[[str], ResolvedAgentBinding] | None = None
    resolve_installed_agents: Callable[[dict[str, str]], dict[str, str]] | None = None
    resolve_sidebar_installations: Callable[[list], dict[str, str]] | None = None


@dataclass(frozen=True)
class InstallationTarget:
    """A package binding recorded by the Host, never a browser claim."""

    instance: str
    generation: str
    installation: str | None
    native_agent_id: str
    agent_binding: str
    dispatch: dict | None
    actions: tuple[str, ...]


@dataclass(frozen=True)
class InstallationSession:
    # Resolved once by `bind`, so the lease and the Agent belong to the same Chat ledger.
    service: Service
    agent_id: str
    runtime_hint: Callable[..., str] | None = None
    hook_hint: Callable[..., str] | None = None
    requires_receipt: bool = False
    # Opaque engine value delivered with this session's runs as `_installationRun`.
    run_context: str | None = None


class HostInstallation(Protocol):
    """Engine half of one scheduled installation; `job` is the scheduler's InstallationJob."""

    # Optional: an engine without separately supervised tasks sets this to None.
    task_record: Callable[[], Awaitable[dict | None]] | None

    def __init__(self, job): ...
    @staticmethod
    async def bind(pool, target: InstallationTarget) -> InstallationSession:
        """Verify the target against native state before returning its Agent."""
        ...
    async def verify(self) -> bool:
        """Record a verifying step's outcome; False means there is no evidence to wait for."""
        ...
    async def not_started(self) -> bool:
        """True only with positive evidence that the installation never began."""
        ...


class PlatformHostOptions(Protocol):
    """Optional PlatformHost members, probed on the driver with these absent-means-no semantics."""

    shared_optional_profile_fields: set[str]
    @staticmethod
    def allows_profile_refresh(old: dict, new: dict) -> bool: ...
    @staticmethod
    def defers_profile_change(old: dict, new: dict) -> bool:
        """Whether connections made for `old` keep working until a new pool reads `new`."""
        ...
    @staticmethod
    def website_retired(mount: str, site: dict) -> bool: ...


class PlatformHost(Protocol):
    profile_fields: set[str]
    shared_profile_fields: set[str]

    def __init__(self, profile: dict, mount: Path, relay_root: Path | None): ...
    @staticmethod
    def shared_profile(profile: dict, relay_root: Path) -> dict: ...
    @property
    def has_private_relay(self) -> bool: ...
    def registration(self, grant: PlatformChatGrant | None = None) -> dict: ...
    def prepare(self, adapter: RuntimeAdapter, *, idle: bool) -> None: ...
    async def verify_readiness(self) -> None: ...
    async def probe_shared_relay(self) -> None: ...
    async def verify_grant(self, grant: PlatformChatGrant) -> str | None:
        """Reject an invalid grant; optionally return the verified native workspace."""
        ...
    async def resolve_grant_agent(self, adapter: RuntimeAdapter, workers: Workers, grant: PlatformChatGrant) -> str: ...
    async def connect(self, adapter: RuntimeAdapter) -> None: ...
    def resume(self, adapter: RuntimeAdapter) -> None: ...
    def pause(self, adapter: RuntimeAdapter) -> None: ...
    async def disconnect(self, adapter: RuntimeAdapter) -> None: ...


class UnsupportedRuntimeAdapter(RuntimeAdapter):
    """Expose a detected but unmatched runtime without accessing its native data."""

    supported = False

    def __init__(self, registration: dict, context: RuntimeContext, *, engine: str, version: str):
        self.registration = registration
        self.context = context
        self.runtime_id = context.runtime_id
        self.engine = engine
        self.version = version

    def capabilities(self) -> dict:
        return {
            "runtimeId": self.runtime_id,
            "engine": self.engine,
            "engineVersion": self.version,
            "adapter": None,
            "adapterVersion": None,
            "methods": {method: {"support": "unsupported", "readiness": "unavailable"}
                        for method in (*METHODS, *FUTURE_METHODS)},
            "testedVersions": [],
            "validation": "unverified",
            "eventReplay": False,
            "historyWatermark": False,
            "lifecycleOwner": self.context.lifecycle,
        }

    def _unsupported(self) -> APIError:
        return APIError("UNSUPPORTED_VERSION", f"No adapter matches {self.engine} version {self.version}")

    def resolve_scope(self, method: str, params: dict) -> str | None:
        if any(key in params for key in ("agentId", "threadId", "runId", "resourceId")):
            raise self._unsupported()
        return None

    async def invoke(self, method: str, params: dict) -> dict:
        raise self._unsupported()

    async def resource_chunk(self, identifier, cursor=None, *, offset=None, length=None) -> dict:
        raise self._unsupported()

    async def close(self) -> None:
        pass
