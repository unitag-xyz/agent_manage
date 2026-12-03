"""Verify an installation's public output over its canonical website route."""

import hashlib

from aiohttp import ClientError

from .core.agent_installations import website_url



_MAX_PAGE_BYTES = 4 * 1024 * 1024


async def _read_response(client, url, limit, *, allow_missing=False):
    async with client.get(url, allow_redirects=False, headers={"Cache-Control": "no-cache",
                                                               "Accept-Encoding": "identity"}) as response:
        if allow_missing and response.status == 404:
            return b""
        if response.status != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
            return None
        if not allow_missing and response.content_type != "text/html":
            return None
        if response.content_length is not None and response.content_length > limit:
            return None
        data = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            if len(data) + len(chunk) > limit:
                return None
            data.extend(chunk)
        return data


async def website_baseline(client, instance, path):
    page = website_url(instance, path)
    try:
        response = await _read_response(client, page, _MAX_PAGE_BYTES, allow_missing=True)
        if response is None:
            return None
        return hashlib.sha256(response).hexdigest() if response else "absent"
    except (ClientError, TimeoutError):
        return None


async def verify_installation_website(client, instance, path, source, baseline):
    if not source or not baseline:
        return False
    try:
        page = await _read_response(client, website_url(instance, path), _MAX_PAGE_BYTES)
        if not page:
            return False
        digest = hashlib.sha256(page).hexdigest()
        return digest != baseline and (source == "managed-proxy" or source == digest)
    except (ClientError, TimeoutError):
        return False
