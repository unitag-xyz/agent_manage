"""OpenClaw installation identity and compatibility by capability."""

import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from ..versions import VersionFamily


_JULY = re.compile(r"2026\.7\.[1-9][0-9]*(?:-[1-9][0-9]*)?")
_STABLE = re.compile(r"([1-9][0-9]{3})\.([1-9]|1[0-2])\.([1-9][0-9]{0,5})(?:-[1-9][0-9]*)?")


def _release_key(version: str) -> tuple[int, ...]:
    match = _STABLE.fullmatch(version)
    return tuple(map(int, match.groups())) if match else ()


@dataclass(frozen=True)
class RuntimeBoundary:
    name: str
    since: tuple[int, int, int]
    native_chat_tested: frozenset[str] = frozenset()


RUNTIME_BOUNDARIES = (
    RuntimeBoundary("v2026_7", (2026, 7, 1), frozenset({"2026.7.1", "2026.7.1-2", "2026.7.35"})),
    RuntimeBoundary("v2026_11", (2026, 8, 1),
                    frozenset({"2026.8.1", "2026.8.35", "2026.9.1", "2026.9.2", "2026.9.37",
                               "2026.10.1", "2026.10.5", "2026.10.34", "2026.11.1", "2026.11.11"})),
)


# Legacy CLI/SDK rules stay exact or bounded; the runtime floor does not grant them.
FAMILIES = (
    VersionFamily("v2026_7", lambda version: _JULY.fullmatch(version) is not None,
                  frozenset({"history", "codex_auth"})),
    VersionFamily("v2026_7", lambda version: version == "2026.7.1", frozenset({"host_reload"})),
    VersionFamily("v2026_7", lambda version: version in {"2026.7.1", "2026.7.1-1", "2026.7.1-2"},
                  frozenset({"native_inline_files"})),
)

RUNTIME_CAPABILITIES = (
    ("v2026_7", (2026, 7, 33), ("revision_pin",)),
    ("v2026_11", (2026, 8, 1), ("config", "revision_pin", "history_rpc")),
    ("v2026_11", (2026, 9, 2), ("history_rpc_bytes",)),
    ("v2026_11", (2026, 10, 5), ("history_rpc_segment_lookup",)),
)


@dataclass(frozen=True)
class OpenClawCompatibility:
    version: str
    implementations: Mapping[str, str]
    native_chat_tested: bool

    @property
    def adapter_folder(self) -> str | None:
        return self.implementations.get("runtime")

    def config_reader(self):
        family = self.implementations.get("config")
        return load_implementation(family, "config").read_config if family else json.loads


def resolve_compatibility(version: str) -> OpenClawCompatibility:
    implementations = {}
    for family in FAMILIES:
        if not family.matches(version):
            continue
        for capability in family.capabilities:
            if capability in implementations:
                raise ValueError(f"Ambiguous implementations for {capability} at {version}")
            implementations[capability] = family.name
    release = _release_key(version)
    runtime = max((boundary for boundary in RUNTIME_BOUNDARIES if boundary.since <= release),
                  key=lambda boundary: boundary.since, default=None)
    native_chat_tested = False
    if runtime:
        if sum(boundary.since == runtime.since for boundary in RUNTIME_BOUNDARIES) != 1:
            raise ValueError(f"Ambiguous OpenClaw runtime boundary at {runtime.since}")
        implementations["runtime"] = runtime.name
        native_chat_tested = version in runtime.native_chat_tested
        for family, since, capabilities in RUNTIME_CAPABILITIES:
            if family == runtime.name and since <= release:
                implementations.update(dict.fromkeys(capabilities, family))
    return OpenClawCompatibility(version, MappingProxyType(implementations), native_chat_tested)


def implementation(version: str, capability: str) -> str | None:
    return resolve_compatibility(version).implementations.get(capability)


def load_implementation(family: str, module: str):
    from importlib import import_module

    return import_module(f".{family}.{module}", __package__)


def history_reader(version: str):
    family = implementation(version, "history")
    return load_implementation(family, "segment_reader") if family else None


def config_reader(version: str | None):
    return resolve_compatibility(version).config_reader() if version else json.loads


def executable_path(executable: str, *, path: str | None = None, cwd: Path | None = None) -> Path | None:
    if cwd is not None:
        if os.path.dirname(executable):
            executable = str(cwd / executable)
        else:
            search = path if path is not None else os.environ.get("PATH", os.defpath)
            path = os.pathsep.join(str(cwd / entry) for entry in search.split(os.pathsep))
    binary = shutil.which(executable, path=path)
    return Path(binary).resolve() if binary else None


def package_directory(executable: str, *, path: str | None = None, cwd: Path | None = None) -> Path | None:
    binary = executable_path(executable, path=path, cwd=cwd)
    return binary.parent if binary else None


def package_metadata(package: Path) -> dict:
    metadata = json.loads((package / "package.json").read_text())
    return metadata if isinstance(metadata, dict) else {}


def package_version(package: Path, *, metadata: dict | None = None) -> str:
    if metadata is None:
        metadata = package_metadata(package)
    version = metadata.get("version") if metadata.get("name") == "openclaw" else None
    return version if isinstance(version, str) and version else "unknown"


def detect_version(executable: str, *, path: str | None = None) -> str:
    try:
        package = package_directory(executable, path=path)
        return package_version(package) if package else "unknown"
    except (OSError, ValueError):
        return "unknown"
