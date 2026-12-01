"""Verify an installation's public output over its canonical website route."""

import hashlib
import re
import secrets

from aiohttp import ClientError

from .core.agent_installations import normalize_public_path
from .core.instance_profiles import _validate_id


_PROOF = re.compile(r"[0-9a-f]{64}")
_MAX_PAGE_BYTES = 4 * 1024 * 1024


def website_urls(instance, path, nonce):
    _validate_id(instance)
    if not isinstance(nonce, str) or not _PROOF.fullmatch(nonce):
        raise ValueError("Invalid website verification identifier")
    page = f"https://{instance}.dola.site{normalize_public_path(path)}"
    return page, f"{page}installation-{nonce}.txt"


async def _read_response(client, url, limit, *, allow_missing=False):
    async with client.get(url, allow_redirects=False, headers={"Cache-Control": "no-cache",
                                                               "Accept-Encoding": "identity"}) as response:
        if allow_missing and response.status == 404:
            return b""
        if response.status != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
            return None
        if response.content_length is not None and response.content_length > limit:
            return None
        data = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            if len(data) + len(chunk) > limit:
                return None
            data.extend(chunk)
        return data


async def website_baseline(client, instance, path, nonce):
    page, _ = website_urls(instance, path, nonce)
    try:
        response = await _read_response(client, page, _MAX_PAGE_BYTES, allow_missing=True)
        if response is None:
            return None
        return hashlib.sha256(response).hexdigest() if response else "absent"
    except (ClientError, TimeoutError):
        return None


async def verify_installation_website(client, instance, path, nonce, baseline):
    page_url, proof_url = website_urls(instance, path, nonce)
    try:
        proof = await _read_response(client, proof_url, 130)
        if not proof:
            return False
        try:
            lines = proof.decode("ascii").splitlines()
        except UnicodeDecodeError:
            return False
        if len(lines) != 2 or lines[0] != nonce or not _PROOF.fullmatch(lines[1]) or lines[1] == baseline:
            return False
        page = await _read_response(client, page_url, _MAX_PAGE_BYTES)
        return bool(page) and secrets.compare_digest(hashlib.sha256(page).hexdigest(), lines[1])
    except (ClientError, TimeoutError):
        return False
