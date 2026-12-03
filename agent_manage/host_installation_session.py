"""Host-owned Chat session for an installation, independent of browser connections."""

from contextlib import asynccontextmanager
from functools import partial

from .adapters.openclaw.platform_host import installation_runtime_hint
from .core.errors import APIError
from .core.installation_dispatch import InstallationDispatcher
from .platform_exchange import PlatformChatGrant


_ACTIONS = ("threads.create", "threads.get", "operations.lookup", "runs.create", "runs.lookup", "runs.get")


@asynccontextmanager
async def host_installation_session(pools, installations, *, instance, generation, native_agent_id, agent_binding):
    """The caller supplies a trusted package binding and holds this across scheduling ticks."""
    pool = pools.select(instance, generation)
    if pool.engine != "openclaw":
        raise APIError("UNSUPPORTED", "Host installation currently requires OpenClaw")
    await pool.acquire()
    try:
        # The instance Chat ledger, not an Agent-specific ledger, is what Chat2 watches.
        service = await pool.runtime_service()
        adapter = service.adapter(instance)
        target = PlatformChatGrant("host-installer", "host-installer", instance, instance, generation,
                                   agent_binding, native_agent_id, agent_binding, _ACTIONS, 0,
                                   instance_chat=True)
        workspace = await pool.host.verify_grant(target)
        agent_id = await pool.host.resolve_grant_agent(adapter, service.read_workers, target)
        await pool.host.connect(adapter)
        if not pools.admits(instance, generation):
            raise APIError("RUNTIME_MISMATCH", "Installation runtime binding is no longer current")
        ticket = service.auth.issue_ticket(
            issuer=target.issuer, subject=target.subject, tenant_id=target.tenant_id,
            runtime_ids=[instance], agent_ids=[agent_id], actions=target.actions)
        lease = service.auth.redeem(ticket)
        try:
            yield InstallationDispatcher(installations, service, lease, instance, agent_id, agent_binding,
                                         native_agent_id, runtime_hint=partial(installation_runtime_hint, workspace=workspace))
        finally:
            service.auth.revoke(lease.context["leaseId"])
    finally:
        await pool.release()
