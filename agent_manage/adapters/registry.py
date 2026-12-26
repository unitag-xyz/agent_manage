"""Trusted engine routing. CLI-only installations do not need the server extra."""

from dataclasses import dataclass
from typing import Callable

from ..core.errors import APIError
from .base import HostInstallation, PlatformHost
from .execution import LocalExecution, LocalOptions
from .openclaw.factory import create_adapter as create_openclaw_adapter, create_local as open_local, validate_cli
from .openclaw.installation import OpenClawInstallation
from .openclaw.platform_host import OpenClawPlatformHost
from .dsh.factory import create_adapter as create_dsh_adapter, create_local as open_dsh_local
from .dsh.installation import DshInstallation
from .dsh.platform_host import DshPlatformHost


@dataclass(frozen=True)
class EngineDriver:
    open_local: Callable[[LocalOptions], LocalExecution] | None
    create_runtime: Callable | None
    platform_host: type[PlatformHost] | None = None
    validate_cli: Callable | None = None
    host_installation: type[HostInstallation] | None = None


DEFAULT_ENGINE = "openclaw"
ENGINES = {DEFAULT_ENGINE: EngineDriver(open_local, create_openclaw_adapter, OpenClawPlatformHost, validate_cli,
                                       OpenClawInstallation)}
ENGINES["dsh"] = EngineDriver(open_dsh_local, create_dsh_adapter, DshPlatformHost,
                              host_installation=DshInstallation)


def resolve_engine(engine):
    driver = ENGINES.get(engine) if isinstance(engine, str) else None
    if driver is None:
        raise ValueError("No adapter registered for runtime engine")
    return driver


def platform_host_factory(engine) -> type[PlatformHost]:
    factory = resolve_engine(engine).platform_host
    if factory is None:
        raise ValueError("Runtime engine does not support platform Host binding")
    return factory


def host_installation(engine) -> type[HostInstallation]:
    driver = ENGINES.get(engine) if isinstance(engine, str) else None
    if driver is None or driver.host_installation is None:
        # An APIError postpones this one installation instead of failing the scheduler's batch.
        raise APIError("UNSUPPORTED", "No Host installation adapter for this runtime")
    return driver.host_installation


def create_runtime_adapter(registration, store, workers, publish):
    factory = resolve_engine(registration.get("engine", DEFAULT_ENGINE)).create_runtime
    if factory is None:
        raise ValueError("Runtime engine does not support the unified service")
    return factory(registration, store, workers, publish)
