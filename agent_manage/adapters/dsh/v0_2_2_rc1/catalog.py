"""Discover models without allowing a catalog to replace the tenant's credential route."""

import json
from http.client import HTTPException
from urllib.request import Request, urlopen


def catalog_policy(primary, payload):
    def mapping(value):
        return value if isinstance(value, dict) else {}

    if not isinstance(payload, dict) or ("typeCode" in payload and payload["typeCode"] != 1):
        return primary
    models_section = mapping(mapping(payload.get("content")).get("models"))
    providers = mapping(models_section.get("providers"))
    found, ambiguous = {}, set()
    for provider in providers.values():
        if not isinstance(provider, dict) or provider.get("api") != primary["api"]:
            continue
        endpoint = provider.get("baseUrl")
        if not isinstance(endpoint, str) or endpoint.rstrip("/") != primary["baseUrl"].rstrip("/"):
            continue
        models = provider.get("models")
        if not isinstance(models, list):
            continue
        for item in models:
            item = mapping(item)
            key = item.get("id")
            if (not isinstance(key, str) or not 0 < len(key) <= 200 or key.strip() != key
                    or not key.isprintable() or (item.get("modelCategory") or "chat") != "chat"
                    or key.removeprefix("openai/") == "gpt-image-2"):
                continue
            entry = {"id": key}
            if isinstance(item.get("input"), list):
                entry["vision"] = "image" in item["input"]
            if key in found and entry != found[key]:
                ambiguous.add(key)
            found[key] = entry
    for key in ambiguous:
        found.pop(key, None)
    policy = {**primary, **found.pop(primary["id"], {})}
    if found:
        policy["alternatives"] = [found[k] for k in sorted(found)[:63]]
    return policy


def discover_policy(primary, catalog_url):
    try:
        with urlopen(Request(catalog_url, headers={"Accept": "application/json"}), timeout=3) as response:
            limit = 2 * 1024 * 1024
            body = response.read(limit + 1)
        if len(body) <= limit:
            return catalog_policy(primary, json.loads(body))
    except (OSError, HTTPException, ValueError, RecursionError):
        pass
    return primary
