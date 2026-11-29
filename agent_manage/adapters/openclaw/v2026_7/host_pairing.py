"""First enrollment of a shared Host device. Never relay a browser-supplied identity."""
import asyncio
import json
import re

from ....core.errors import APIError


async def enroll(instance, generation, device, scopes, error):
    details = error.get("details")
    if (error.get("code") != "NOT_PAIRED" or not isinstance(details, dict)
            or details.get("code") != "PAIRING_REQUIRED" or details.get("reason") != "not-paired"
            or details.get("deviceId") != device["id"] or details.get("requestedRole") != "operator"
            or not isinstance(details.get("requestedScopes"), list)
            or not all(isinstance(scope, str) for scope in details["requestedScopes"])
            or sorted(details["requestedScopes"]) != sorted(scopes)
            or details.get("approvedRoles") or details.get("approvedScopes")
            or not isinstance(details.get("requestId"), str)
            or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", details["requestId"])):
        return False
    request = json.dumps([instance, generation, details["requestId"], device["publicKey"]]).encode() + b"\n"
    async def exchange():
        reader, writer = await asyncio.open_unix_connection("/run/unitag-chat/pair.sock", limit=64)
        try:
            writer.write(request)
            await writer.drain()
            return await reader.readline() == b"OK\n"
        finally:
            writer.close()
            await writer.wait_closed()

    try:
        if await asyncio.wait_for(exchange(), 6):
            return True
    except (asyncio.TimeoutError, OSError, ValueError):
        pass
    raise APIError("NOT_READY", "Host native device enrollment is unavailable", retryable=True)
