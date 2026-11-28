"""Normalize only the read-side Agent roster; never write this view to disk."""

import re

import json5


def read_config(raw):
    config = json5.loads(raw, allow_duplicate_keys=False)
    if not isinstance(config, dict) or "$include" in config:
        raise ValueError("Expected a single-file OpenClaw configuration")
    agents = config.get("agents", {})
    if not isinstance(agents, dict) or "list" in agents or "$include" in agents:
        raise ValueError("Expected the native agents.entries configuration")
    entries = agents.get("entries", {})
    if not isinstance(entries, dict):
        raise ValueError("Expected an Agent map")
    rows = []
    for identifier, entry in entries.items():
        if (not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,119}", identifier)
                or not isinstance(entry, dict) or "id" in entry or "$include" in entry):
            raise ValueError("Invalid native Agent entry")
        rows.append({**entry, "id": identifier})
    defaults = agents.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ValueError("Expected Agent defaults to be an object")
    system = defaults.get("systemAgent", {})
    if not isinstance(system, dict):
        raise ValueError("Expected a system Agent object")
    owner = system.get("agentId")
    if isinstance(owner, str) and owner in entries:
        for row in rows:
            row["default"] = row["id"] == owner
    return {**config, "agents": {**agents, "list": rows}}
