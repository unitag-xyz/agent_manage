"""Private capability for one Host-accepted DSH installation, never a Chat2 parameter."""

import asyncio
import hashlib
import json
from pathlib import Path


DIRECTORY = Path("/run/unitag-setup")


def installation_tools(inputs, repair):
    docs = ("First call setup_read on install.md. " if "install.md" in inputs else "")
    return (docs + "Use setup_read and setup_edit on relevant package source in the bound DSH installer workspace. "
            "Use the returned sha256 to replace a file. For a document-only package you may create install.sh "
            "with sha256=absent if its documented steps need commands. Never read runtime credentials. "
            "Use setup_status if environment details are needed: appPort is the private port; appModelInputs "
            "means MODEL_BASE_URL, MODEL_API_KEY and MODEL_NAME are available privately to the hook. "
            "Reference their environment names rather than reading their values into Chat. "
            "do not invent missing settings, touch chat defaults, or put secrets in tools. The Host owns nginx "
            "and mounts the app at the assigned prefix; use UNITAG_PUBLIC_PATH when adapting client URLs. "
            "Do not use OpenClaw commands, sudo, the Docker socket or host mounts. "
            + (f"Read setup_status for failure category and exitCode. After a specific fix, call "
               f"install_bound_template with after={repair}; do not repeat completed side effects. "
               "If there is no safe fix, report that and stop. " if repair > 0 else
               "Call install_bound_template once after prerequisites. ")
            + "If running, report in progress and end this turn; Host verifies completion and website delivery.")


def job_key(instance, generation, installation, agent, digest):
    fields = [instance, generation, installation, agent, digest]
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()[:32]


async def status(key):
    async with asyncio.timeout(3):
        reader, writer = await asyncio.open_unix_connection(DIRECTORY / (key + ".sock"), limit=512)
        try:
            writer.write(b"status\n")
            await writer.drain()
            return json.loads(await reader.readline())
        finally:
            writer.close()
            await writer.wait_closed()
