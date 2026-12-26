"""Host-owned Chat session for an installation, independent of browser connections."""

import asyncio
from contextlib import asynccontextmanager

from .adapters.base import InstallationTarget
from .adapters.registry import host_installation
from .core.errors import APIError
from .core.installation_dispatch import InstallationDispatcher


_ACTIONS = ("threads.create", "threads.get", "operations.lookup", "runs.create", "runs.lookup", "runs.get")


@asynccontextmanager
async def host_installation_session(pools, installations, *, instance, generation, native_agent_id, agent_binding,
                                    installation=None):
    """The caller supplies a trusted package binding and holds this across scheduling ticks."""
    pool = pools.select(instance, generation)
    native = host_installation(pool.engine)
    dispatch = await asyncio.to_thread(installations.get_dispatch, instance, installation) if installation else None
    await pool.acquire()
    try:
        # The instance Chat ledger, not an Agent-specific ledger, is what Chat2 watches.
        bound = await native.bind(pool, InstallationTarget(
            instance, generation, installation, native_agent_id, agent_binding, dispatch, _ACTIONS))
        service = bound.service
        await pool.host.connect(service.adapter(instance))
        if not pools.admits(instance, generation):
            raise APIError("RUNTIME_MISMATCH", "Installation runtime binding is no longer current")
        ticket = service.auth.issue_ticket(
            issuer="host-installer", subject="host-installer", tenant_id=instance,
            runtime_ids=[instance], agent_ids=[bound.agent_id], actions=_ACTIONS,
            **({"installation_run": bound.run_context} if bound.run_context else {}))
        lease = service.auth.redeem(ticket)
        try:
            yield InstallationDispatcher(installations, service, lease, instance, bound.agent_id, agent_binding,
                                         native_agent_id, hook_hint=bound.hook_hint, runtime_hint=bound.runtime_hint,
                                         requires_receipt=bound.requires_receipt)
        finally:
            service.auth.revoke(lease.context["leaseId"])
    finally:
        await pool.release()
