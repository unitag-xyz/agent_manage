"""Request Host probes without giving the shared Manager network access."""

import asyncio
import json
import re

from .core.agent_installations import website_url


HOST_WEBSITE_SOCKET = "/run/unitag-chat/website-probe.sock"
_DIGEST = re.compile(r"[0-9a-f]{64}")


class HostWebsiteProbe:
    def __init__(self, socket_path=HOST_WEBSITE_SOCKET):
        self.socket_path = socket_path

    async def fingerprint(self, instance, path, *, baseline):
        try:
            async with asyncio.timeout(8):
                reader, writer = await asyncio.open_unix_connection(self.socket_path, limit=128)
                try:
                    writer.write(json.dumps({"instance": instance, "path": path, "baseline": baseline})
                                 .encode("ascii") + b"\n")
                    await writer.drain()
                    line = await reader.readline()
                finally:
                    writer.close()
                    await writer.wait_closed()
            if not line.endswith(b"\n"):
                return None
            result = json.loads(line)
            digest = result.get("fingerprint") if isinstance(result, dict) else None
            if isinstance(digest, str) and (_DIGEST.fullmatch(digest) or (baseline and digest == "absent")):
                return digest
        except (OSError, ValueError, TimeoutError):
            return None


async def website_baseline(probe, instance, path):
    return await probe.fingerprint(instance, path, baseline=True)


async def verify_installation_website(probe, instance, path, source, baseline):
    if not source or not baseline:
        return False
    digest = await probe.fingerprint(instance, path, baseline=False)
    return bool(digest and (source == "current-managed-proxy" or
                            digest != baseline and (source == "managed-proxy" or source == digest)))
