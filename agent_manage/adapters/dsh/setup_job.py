"""Private capability for one Host-accepted DSH installation, never a Chat2 parameter."""

import hashlib
import json


def installation_tools(inputs, repair):
    docs = ("First call setup_read on install.md. " if "install.md" in inputs else "")
    return (docs + "Use setup_read and setup_edit on relevant package source in the bound DSH installer workspace. "
            "Use the returned sha256 to replace a file. For a document-only package you may create install.sh "
            "with sha256=absent if its documented steps need commands. Never read runtime credentials. "
            "Run the hook as the ordinary user of this instance in the installed Agent workspace. "
            "For a website hook PORT and UNITAG_PUBLIC_PATH are assigned by the installer; configured model "
            "inputs use MODEL_BASE_URL, MODEL_API_KEY and MODEL_NAME. "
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


async def status(pool, row):
    instance = row["instance_id"]
    await pool.acquire()
    try:
        service = await pool.runtime_service()
        adapter = service.adapter(instance)
        await pool.host.connect(adapter)
        return await adapter.client.exchange("setup.status", {
            "installation":row["installation_id"], "agent":row["native_agent_id"], "sha256":row["package_sha256"]})
    finally:
        await pool.release()
