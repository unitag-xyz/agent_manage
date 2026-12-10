"""Host-owned Chat session for an installation, independent of browser connections."""

import asyncio
from contextlib import asynccontextmanager
from functools import partial

from .adapters.openclaw.platform_host import installation_runtime_hint
from .core.errors import APIError
from .core.installation_dispatch import InstallationDispatcher
from .platform_exchange import PlatformChatGrant


_ACTIONS = ("threads.create", "threads.get", "operations.lookup", "runs.create", "runs.lookup", "runs.get")


@asynccontextmanager
async def host_installation_session(pools, installations, *, instance, generation, native_agent_id, agent_binding,
                                    installation=None):
    """The caller supplies a trusted package binding and holds this across scheduling ticks."""
    pool = pools.select(instance, generation)
    setup_key = None
    if pool.engine == "dsh" and installation:
        from .adapters.dsh.setup_job import installation_tools, job_key
        row = await asyncio.to_thread(installations.get_dispatch, instance, installation)
        await pool.host.verify_setup_target(row, native_agent_id, agent_binding)
        setup_key = job_key(instance, generation, installation, native_agent_id, row["package_sha256"])
    elif pool.engine != "openclaw":
        raise APIError("UNSUPPORTED", "No Host installation adapter for this runtime")
    await pool.acquire()
    try:
        # The instance Chat ledger, not an Agent-specific ledger, is what Chat2 watches.
        service = await pool.runtime_service()
        adapter = service.adapter(instance)
        if setup_key:
            agent_id = adapter.store.object_id("agent", instance, native_agent_id)
            workspace = None
        else:
            target = PlatformChatGrant("host-installer", "host-installer", instance, instance, generation,
                                       agent_binding, native_agent_id, agent_binding, _ACTIONS, 0, instance_chat=True)
            workspace = await pool.host.verify_grant(target)
            agent_id = await pool.host.resolve_grant_agent(adapter, service.read_workers, target)
        await pool.host.connect(adapter)
        if not pools.admits(instance, generation):
            raise APIError("RUNTIME_MISMATCH", "Installation runtime binding is no longer current")
        ticket = service.auth.issue_ticket(
            issuer="host-installer", subject="host-installer", tenant_id=instance,
            runtime_ids=[instance], agent_ids=[agent_id], actions=_ACTIONS,
            **({"setup_job": setup_key} if setup_key else {}))
        lease = service.auth.redeem(ticket)
        try:
            yield InstallationDispatcher(installations, service, lease, instance, agent_id, agent_binding,
                                         native_agent_id, hook_hint=installation_tools if setup_key else None,
                                         runtime_hint=None if setup_key else partial(installation_runtime_hint, workspace=workspace),
                                         dsh_setup=bool(setup_key))
        finally:
            service.auth.revoke(lease.context["leaseId"])
    finally:
        await pool.release()
