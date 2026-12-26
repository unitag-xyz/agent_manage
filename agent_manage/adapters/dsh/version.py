"""DSH compatibility by capability. A new release is added here, never guessed."""

from importlib import import_module

from ..versions import VersionFamily, select_family

FAMILIES = (
    VersionFamily("v0_2_2_rc1", lambda version: version == "0.2.2-rc.1",
                  frozenset({"runtime", "relay", "local"})),
)
NATIVE_TESTED = frozenset({"0.2.2-rc.1"})


def implementation(version, capability):
    return select_family(FAMILIES, version, capability)


def load_implementation(version, capability, module):
    """Import one module of the matching family, or None when nothing matches."""
    family = implementation(version, capability)
    return import_module(f".{family}.{module}", __package__) if family else None
