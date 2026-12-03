"""Root-peer-only ingress for trusted Host provisioning brokers."""

import asyncio

from aiohttp import web

from .core.agent_installations import InstallationConflict
from .instance_profile_transport import _host_peer


def installation_view(row):
    if row is None:
        return None
    phase = row["phase"]
    path = row["public_path"]
    url = f"https://{row['instance_id']}.dola.site{path}" if path else None
    return {
        "instanceIdentify": row["instance_id"],
        "installationId": row["installation_id"],
        "agentBinding": row["agent_binding"],
        "state": phase if phase in ("installed", "failed") else "installing",
        "phase": phase,
        "threadId": row["thread_id"],
        "runId": row["run_id"],
        "publicPath": path,
        "expectedUrl": url,
        "websiteUrl": url if phase == "installed" else None,
        "errorCode": row["error_code"],
    }


def add_host_installation_routes(app, store, pools):
    limit = asyncio.Semaphore(4)
    base = "/v1/internal/agent-installations"

    def wrap(operation):
        async def handle(request):
            if not _host_peer(request):
                return web.json_response({"ok": False, "error": {"code": "FORBIDDEN"}}, status=403)
            if limit.locked():
                return web.json_response({"ok": False, "error": {"code": "BUSY"}}, status=503)
            async with limit:
                try:
                    result = await operation(request)
                except InstallationConflict:
                    return web.json_response({"ok": False, "error": {"code": "INSTALL_CONFLICT"}}, status=409)
                except (ValueError, TypeError, KeyError):
                    return web.json_response({"ok": False, "error": {"code": "INVALID_ARGUMENT"}}, status=400)
                return web.json_response({"ok": True, "result": result})
        return handle

    async def accept(request):
        body = await request.json()
        fields = {"instanceIdentify", "installationId", "agentBinding", "packageSha256",
                  "generation", "nativeAgentId", "inputs"}
        if not isinstance(body, dict) or not fields <= body.keys() or body.keys() - fields - {"publicPath"}:
            raise ValueError("Invalid installation payload")
        if any(not isinstance(body[key], str) for key in fields - {"inputs"}):
            raise ValueError("Invalid installation payload")
        current = await asyncio.to_thread(pools.admits, body["instanceIdentify"], body["generation"])
        def submit():
            ledger = store()
            if current and body.get("publicPath") is not None:
                ledger.reconcile_websites(body["instanceIdentify"], pools.website_retired,
                                          overlap=body["publicPath"])
            return ledger.accept(body["instanceIdentify"], body["installationId"],
                                 body["agentBinding"], body["packageSha256"], body.get("publicPath"),
                                 dispatch=(body["generation"], body["nativeAgentId"], body["inputs"]),
                                 existing_only=not current)
        row = await asyncio.to_thread(submit)
        return installation_view(row)

    async def batch(request):
        body = await request.json()
        if not isinstance(body, list) or not 1 <= len(body) <= 100 or any(
            not isinstance(item, dict) or set(item) != {"instanceIdentify", "installationId"} for item in body
        ):
            raise ValueError("Invalid installation query")
        rows = await asyncio.to_thread(store().get_many,
                                       [(item["instanceIdentify"], item["installationId"]) for item in body])
        return [installation_view(row) for row in rows]

    async def websites(request):
        instance = request.match_info["instance"]
        def read():
            ledger = store()
            ledger.reconcile_websites(instance, pools.website_retired)
            return ledger.websites(instance)
        rows = await asyncio.to_thread(read)
        return [{"publicPath": row["public_path"], "agentBinding": row["agent_binding"],
                 "installationId": row["installation_id"], "verifiedAtUtc": row["verified_at_utc"]}
                for row in rows]

    async def completion(request):
        body = await request.json()
        fields = {"instanceIdentify", "installationId", "generation", "agentBinding", "threadId", "runId", "succeeded"}
        if (not isinstance(body, dict) or set(body) != fields
                or any(not isinstance(body[key], str) or not body[key] for key in fields - {"succeeded"})
                or type(body["succeeded"]) is not bool):
            raise ValueError("Invalid executor evidence")
        if not await asyncio.to_thread(pools.admits, body["instanceIdentify"], body["generation"]):
            raise InstallationConflict("Installation runtime binding is not current")
        row = await asyncio.to_thread(store().confirm_execution, body["instanceIdentify"], body["installationId"],
                                      generation=body["generation"], binding=body["agentBinding"],
                                      thread=body["threadId"], run=body["runId"], succeeded=body["succeeded"])
        return installation_view(row)

    app.router.add_post(base, wrap(accept))
    app.router.add_post(base + "/batch", wrap(batch))
    app.router.add_post(base + "/completion", wrap(completion))
    app.router.add_get("/v1/internal/instance-websites/{instance}", wrap(websites))
