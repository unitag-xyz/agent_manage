"""Trusted engine routing. CLI-only installations do not need the server extra."""

from dataclasses import dataclass
from typing import Callable

from .base import PlatformHost
from .execution import LocalExecution, LocalOptions
from .openclaw.factory import create_adapter as create_openclaw_adapter, create_local as open_local, validate_cli
from .openclaw.platform_host import OpenClawPlatformHost
from .dsh.factory import create_adapter as create_dsh_adapter, create_local as open_dsh_local
from .dsh.platform_host import DshPlatformHost


@dataclass(frozen=True)
class EngineDriver:
    open_local: Callable[[LocalOptions], LocalExecution] | None
    create_runtime: Callable | None
    platform_host: type[PlatformHost] | None = None
    validate_cli: Callable | None = None


DEFAULT_ENGINE = "openclaw"
ENGINES = {DEFAULT_ENGINE: EngineDriver(open_local, create_openclaw_adapter, OpenClawPlatformHost, validate_cli)}
ENGINES["dsh"] = EngineDriver(open_dsh_local, create_dsh_adapter, DshPlatformHost)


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


def create_runtime_adapter(registration, store, workers, publish):
    factory = resolve_engine(registration.get("engine", DEFAULT_ENGINE)).create_runtime
    if factory is None:
        raise ValueError("Runtime engine does not support the unified service")
    return factory(registration, store, workers, publish)
