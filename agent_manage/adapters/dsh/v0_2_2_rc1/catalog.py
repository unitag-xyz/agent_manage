"""Discover models without allowing a catalog to replace the tenant's credential route."""

import json
import re
from collections import Counter
from http.client import HTTPException
from urllib.parse import quote, unquote
from urllib.request import Request, urlopen

from ....settings import MODEL_GATEWAY_CONFIGS, PREFERRED_PRIMARY_MODEL_IDS

# Same 512-model budget as OpenClaw Chat2, counting the default; model.mjs enforces it.
MAX_ALTERNATIVES = 511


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


def catalog_routes(primary):
    """Return the shop's own published routes and the gateway-wide ones."""

    shop_routes, metadata_routes = {primary["baseUrl"].rstrip("/")}, set()
    if bound := shop_gateway(primary["baseUrl"]):
        gateway, _ = bound
        # The gateway-wide rows describe models, not permission to add them.
        for origin in (gateway.origin, *gateway.aliases):
            shop_routes.add(origin + primary["baseUrl"][len(gateway.origin):])
            metadata_routes.add(origin + gateway.base_url[len(gateway.origin):])
    return shop_routes, metadata_routes


def chat_rows(primary, payload):
    """Yield (provider key, model id, row, whether the row is on the shop's own route)."""

    def mapping(value):
        return value if isinstance(value, dict) else {}

    if not isinstance(payload, dict) or ("typeCode" in payload and payload["typeCode"] != 1):
        return
    shop_routes, metadata_routes = catalog_routes(primary)
    models_section = mapping(mapping(payload.get("content")).get("models"))
    for provider_key, provider in mapping(models_section.get("providers")).items():
        if not isinstance(provider, dict) or provider.get("api") != primary["api"]:
            continue
        endpoint = provider.get("baseUrl")
        if not isinstance(endpoint, str):
            continue
        exact = endpoint.rstrip("/") in shop_routes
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
            yield str(provider_key).strip(), key, item, exact


def catalog_policy(primary, payload, *, windows_only=False):
    found, ambiguous, windows = {}, set(), {}
    for _, key, item, exact in chat_rows(primary, payload):
        window = item.get("contextWindow")
        windows.setdefault(key, set()).add(window if type(window) is int and 1024 <= window <= 2**31-1 else None)
        if not exact or windows_only:
            continue
        # The provider's baseUrl is never copied: requests keep the tenant's own route.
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
        policy["alternatives"] = [enrich(found[k]) for k in sorted(found)[:MAX_ALTERNATIVES]]
    elif primary.get("alternatives"):
        policy["alternatives"] = [enrich(m) for m in primary["alternatives"]]
    return policy


def preferred_model(published):
    """Choose a replacement default in OpenClaw's preference order."""

    ordered = sorted(published)
    for wanted in PREFERRED_PRIMARY_MODEL_IDS:
        if wanted in published:
            return wanted
        for key in ordered:
            if key.rsplit("/", 1)[-1] == wanted:
                return key
    return ordered[0]


def refresh_policy(current, payload):
    """Rebuild an installed policy from the shop's rows; None when it publishes no chat model.

    The route is kept. Details the catalog does not publish stay as configured."""

    published = {key for _, key, _, exact in chat_rows(current, payload) if exact}
    if not published:
        return None
    known = {m["id"]: m for m in (current, *current.get("alternatives", []))}

    def merge(model):
        old = known.get(model["id"], {})
        return {**{k: old[k] for k in ("contextWindow", "reasoningEfforts", "vision") if k in old}, **model}

    default = current["id"] if current["id"] in published else preferred_model(published)
    policy = catalog_policy({**{k: current[k] for k in ("baseUrl", "api", "maxTokens") if k in current},
                             "id": default}, payload)
    alternatives = [merge(m) for m in policy.pop("alternatives", [])]
    return {**merge(policy), **({"alternatives": alternatives} if alternatives else {})}


def catalog_names(primary, payload):
    """Map model ids to their published names; conflicting names stay unknown."""

    shop, shared = {}, {}
    for _, key, item, exact in chat_rows(primary, payload):
        name = item.get("name")
        name = " ".join(name.split())[:160] if isinstance(name, str) else ""
        if name and name.isprintable():
            (shop if exact else shared).setdefault(key, set()).add(name)
    return {key: next(iter(names)) for key, names in {**shared, **shop}.items() if len(names) == 1}


def catalog_providers(primary, payload):
    """Map model ids to the catalog's provider keys, as OpenClaw does; the shop's own rows win."""

    shop, shared = {}, {}
    for provider, key, _, exact in chat_rows(primary, payload):
        if 0 < len(provider) <= 100 and provider.isprintable():
            (shop if exact else shared).setdefault(key, provider)
    return {**shared, **shop}


def display_names(ids, names):
    """Label every model, adding the id only where a published name is not unique."""

    labels = {i: names.get(i) or i for i in ids}
    counts = Counter(labels.values())
    return {i: label if label == i or counts[label] == 1 else f"{label} ({i})" for i, label in labels.items()}


def fetch_catalog(catalog_url):
    try:
        with urlopen(Request(catalog_url, headers={"Accept": "application/json"}), timeout=3) as response:
            limit = 2 * 1024 * 1024
            body = response.read(limit + 1)
        if len(body) <= limit:
            return json.loads(body)
    except (OSError, HTTPException, ValueError, RecursionError):
        pass
    return None


def discover_policy(primary, catalog_url, *, windows_only=False):
    return catalog_policy(primary, fetch_catalog(catalog_url), windows_only=windows_only)


def discover_labels(primary):
    """Read names and providers for a shop route without a credential; empty when unavailable."""

    bound = shop_gateway(primary.get("baseUrl"))
    payload = fetch_catalog(bound[0].model_catalog_url(bound[1])) if bound else None
    return catalog_names(primary, payload), catalog_providers(primary, payload)
