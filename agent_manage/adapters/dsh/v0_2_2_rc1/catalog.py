"""Discover models without allowing a catalog to replace the tenant's credential route."""

import json
import re
from http.client import HTTPException
from urllib.parse import quote, unquote
from urllib.request import Request, urlopen

from ....settings import MODEL_GATEWAY_CONFIGS


def shop_gateway(endpoint):
    if isinstance(endpoint, str):
        for gateway in MODEL_GATEWAY_CONFIGS.values():
            match = re.fullmatch(re.escape(gateway.origin) + r"/aigateway/([^/]+)/v1", endpoint)
            if match:
                shop = unquote(match[1])
                if (shop and shop not in (".", "..") and all(c >= " " and c not in "/\\\x7f" for c in shop)
                        and quote(shop, safe="") == match[1]):
                    return gateway, shop
    return None


def catalog_policy(primary, payload, *, metadata_routes=(), windows_only=False):
    def mapping(value):
        return value if isinstance(value, dict) else {}

    if not isinstance(payload, dict) or ("typeCode" in payload and payload["typeCode"] != 1):
        return primary
    models_section = mapping(mapping(payload.get("content")).get("models"))
    providers = mapping(models_section.get("providers"))
    found, ambiguous, windows = {}, set(), {}
    for provider in providers.values():
        if not isinstance(provider, dict) or provider.get("api") != primary["api"]:
            continue
        endpoint = provider.get("baseUrl")
        if not isinstance(endpoint, str):
            continue
        exact = endpoint.rstrip("/") == primary["baseUrl"].rstrip("/")
        if not exact and endpoint.rstrip("/") not in metadata_routes:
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
            window = item.get("contextWindow")
            windows.setdefault(key, set()).add(window if type(window) is int and 1024 <= window <= 2**31-1 else None)
            if not exact or windows_only:
                continue
            entry = {"id": key}
            if isinstance(item.get("input"), list):
                entry["vision"] = "image" in item["input"]
            if key in found and entry != found[key]:
                ambiguous.add(key)
            found[key] = entry
    for key in ambiguous:
        found.pop(key, None)
    def enrich(model):
        candidates = windows.get(model["id"], set())
        if "contextWindow" not in model and model["id"] not in ambiguous and len(candidates) == 1 and None not in candidates:
            return {**model, "contextWindow": next(iter(candidates))}
        return model

    policy = enrich({**primary, **found.pop(primary["id"], {})})
    if found:
        policy["alternatives"] = [enrich(found[k]) for k in sorted(found)[:63]]
    elif primary.get("alternatives"):
        policy["alternatives"] = [enrich(m) for m in primary["alternatives"]]
    return policy


def discover_policy(primary, catalog_url, *, windows_only=False):
    routes = set()
    bound = shop_gateway(primary.get("baseUrl"))
    if bound and catalog_url == bound[0].model_catalog_url(bound[1]):
        gateway, _ = bound
        # The shop catalog also publishes definitions under its gateway-wide URL.
        # These rows describe limits, not permission to add models or reroute credentials.
        routes.add(gateway.base_url)
        if gateway == MODEL_GATEWAY_CONFIGS["global"]:
            routes.add("https://api.unitag.xyz/aigateway/v1")
    try:
        with urlopen(Request(catalog_url, headers={"Accept": "application/json"}), timeout=3) as response:
            limit = 2 * 1024 * 1024
            body = response.read(limit + 1)
        if len(body) <= limit:
            return catalog_policy(primary, json.loads(body), metadata_routes=routes, windows_only=windows_only)
    except (OSError, HTTPException, ValueError, RecursionError):
        pass
    return primary
