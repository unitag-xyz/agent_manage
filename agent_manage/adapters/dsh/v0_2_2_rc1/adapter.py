"""Local DSH Chat2 runtime. Native session logs, not SQLite, own message text."""

import asyncio
import uuid

from .... import __version__
from ....core.contracts import FUTURE_METHODS, METHODS
from ....core.errors import APIError
from ....core.model_refs import model_references
from ....core.runtime import CURRENT_WRITE_GUARD
from ....core.store import now_ms
from ...base import InlineAttachments, RuntimeAdapter
from ..relay_link import checked_model
from ..version import NATIVE_TESTED
from .catalog import display_names
from .client import Native
from .initial_thread import mark_initial_open, register_initial_threads
from .upload import LocalUploadDelivery

READS = {
    "agents.list",
    "chat.sidebar",
    "threads.list",
    "threads.get",
    "segments.list",
    "messages.list",
    "messages.get",
    "runs.get",
    "runs.lookup",
    "threads.models.list",
    "threads.thinking.get",
    "resources.get",
    "sessions.usage.logs",
    "sessions.usage",
    "sessions.usage.timeseries",
    "commands.list",
    "approvals.list",
    "questions.list",
    "tasks.list",
    "tasks.get",
}
WRITES = {
    "threads.create",
    "threads.update",
    "threads.reset",
    "runs.create",
    "runs.cancel",
    "threads.models.update",
    "threads.thinking.update",
    "approvals.resolve",
    "questions.answer",
    "tasks.cancel",
}
COMMON = {
    "capabilities.get",
    "operations.get",
    "operations.list",
    "operations.lookup",
    "events.subscribe",
    "events.unsubscribe",
    "sessions.subscribe",
    "sessions.unsubscribe",
    "system.info",
    "runtimes.get",
    "runtimes.list",
    "targets.list",
    "environments.list",
}
# Answered from the Manager ledger, so still readable after the native worker has exited.
STORED = {"runs.get", "runs.lookup"}
ROSTER = {"agents.list", "chat.sidebar", "threads.list"}
MAX_HISTORY_LIMIT = 200
HISTORY_BYTE_BUDGET = 512000  # `page` in worker.mjs stops after the row that crosses this.


class DshAdapter(RuntimeAdapter):
    engine = "dsh"
    supported = True
    local_inline_images = True
    instance_chat = False
    host_isolation = None

    http_attachment_uploads = False
    live_snapshot_interval = 0.05

    def __init__(
        self, registration, context, version, config, store, publish, *, relay=None
    ):
        self.registration, self.context, self.version = registration, context, version
        self.runtime_id, self.store, self.publish = context.runtime_id, store, publish
        self.installed_roster = config.get("installedRoster") is True
        self.agents = self.roster(config["agents"])
        self.indexed_agents = set()
        self.initial_open_lock = asyncio.Lock()
        self.live = {}
        self.set_models(config["model"])
        self.lock = asyncio.Lock()
        if relay is None:
            self.upload_delivery = LocalUploadDelivery(context.state_dir)
            self.client = Native(context, config, self.event, self.lost)
        else:
            self.client = relay.client(self.event, self.lost)
            self.upload_delivery = self.client
        self.idle_relay = False

    def set_models(self, model):
        self.default = model["id"]
        self.models = {
            o["id"]: list(o.get("reasoningEfforts") or {})
            for o in [model, *model.get("alternatives", [])]
        }
        self.references = model_references(
            self.models, {o["id"]: o.get("provider") for o in [model, *model.get("alternatives", [])]}
        )
        self.vision = {
            o["id"]
            for o in [model, *model.get("alternatives", [])]
            if o.get("vision") is True
        }
        self.inline_attachments = InlineAttachments(
            ("image/png", "image/jpeg", "image/webp", "image/gif")
            if self.vision
            else (),
            (
                "text/plain",
                "text/markdown",
                "text/csv",
                "application/json",
                "application/pdf",
                "application/octet-stream",
                "application/zip",
            ),
            5 * 1024 * 1024,
            "Image exceeds 5 MiB",
        )

    def capabilities(self):
        # A worker that has not started yet is ready: the first request starts it.
        usable = COMMON | STORED | (set() if self.installed_roster else ROSTER)
        methods = {
            m: {"support": "adapted",
                "readiness": "not_connected" if self.client.failed and m not in usable else "ready"}
            if m in READS | WRITES | COMMON
            else {"support": "unsupported", "readiness": "unavailable"}
            for m in (*METHODS, *FUTURE_METHODS)
        }
        return {
            "runtimeId": self.runtime_id,
            "engine": self.engine,
            "engineVersion": self.version,
            "adapter": "dsh",
            "adapterVersion": __version__,
            "testedVersions": sorted(NATIVE_TESTED),
            "validation": "native-tested" if self.version in NATIVE_TESTED else "unverified",
            "eventReplay": False,
            "historyWatermark": False,
            "segmentPrecondition": "manager_serialized",
            "nativeSegmentCAS": False,
            "maxHistoryLimit": MAX_HISTORY_LIMIT,
            "historyByteBudget": HISTORY_BYTE_BUDGET,
            "methods": methods,
            "lifecycleOwner": self.context.lifecycle,
        }

    def obj(self, kind, ident):
        return self.store.get(ident, kind=kind, runtime=self.runtime_id)

    def roster(self, rows):
        return {self.store.object_id("agent", self.runtime_id, name): (name, data)
                for name, data in rows.items()}

    async def open_thread(self, thread_id):
        row = self.obj("thread", thread_id)
        if not row["data"].get("pendingInitialOpen"):
            return row
        async with self.initial_open_lock:
            row = self.obj("thread", row["id"])
            if row["data"].get("pendingInitialOpen"):
                await self.client.start()
                args = {**self.args(row, row["data"]["segments"][0]), "initial": True}
                try:
                    await self.client.exchange("open", {**args, "create": True})
                except APIError as exc:
                    if exc.code not in ("DISPATCH_UNKNOWN", "CONFLICT"):
                        raise
                    # Older workers only understand create. A lost ack can leave the
                    # native session on disk; resume verifies its preset and workspace.
                    await self.client.exchange("open", args)
                mark_initial_open(self.store, self.runtime_id, row["id"])
                row["data"].pop("pendingInitialOpen")
        return row

    def resolve_scope(self, method, p):
        agent = p.get("agentId")
        if "threadId" in p:
            agent = self.obj("thread", p["threadId"])["data"]["agentId"]
        if "runId" in p:
            agent = self.resolve_scope(
                method, {"threadId": self.obj("run", p["runId"])["data"]["threadId"]}
            )
        if "resourceId" in p:
            agent = self.resolve_scope(
                method,
                {"threadId": self.obj("resource", p["resourceId"])["data"]["threadId"]},
            )
        if agent is not None and agent not in self.agents:
            raise APIError("NOT_FOUND", "Unknown DSH agent")
        return agent

    def detail(self, row):
        ident, data = row["id"], row["data"]
        activity = self.store.thread_run_activity(self.runtime_id, [ident]).get(
            ident, {"activeRuns": [], "lastRun": None}
        )
        active = activity["activeRuns"]
        return {
            "threadId": ident,
            "agentId": data["agentId"],
            "title": data["title"],
            "updatedAt": data["updatedAt"],
            **(
                {"derivedTitle": data["derivedTitle"]}
                if data.get("derivedTitle")
                else {}
            ),
            "isMain": data.get("isMain", False),
            "canDelete": False,
            "currentSegmentId": data["segments"][-1],
            "runActivity": {
                **activity,
                "activeRunId": active[0]["runId"] if len(active) == 1 else None,
            },
        }

    async def invoke(self, method, p):
        if method in ("events.subscribe", "sessions.subscribe"):
            self.resolve_scope(method, p)
            return {
                "subscribed": True,
                "replay": False,
                **(
                    {"threadId": p["threadId"], "resyncRequired": True}
                    if "threadId" in p
                    else {}
                ),
            }
        if method not in READS | WRITES:
            raise APIError(
                "UNSUPPORTED", "This native DSH runtime does not implement the method"
            )
        discovering = self.installed_roster and method in ("agents.list", "chat.sidebar", "threads.list")
        if discovering:
            self.agents = self.roster(await self.client.installed_catalog())
        self.resolve_scope(method, p)
        if discovering:
            targets = {p["agentId"]} if method == "threads.list" else self.agents.keys()
            new = targets - self.indexed_agents
            if new:
                register_initial_threads(self.store, self.runtime_id, new)
                self.indexed_agents.update(new)
        if method == "resources.get":
            if "offset" in p:
                return await self.resource_chunk(
                    p["resourceId"], offset=p["offset"], length=p["length"]
                )
            r = self.obj("resource", p["resourceId"])["data"]
            return {
                "resourceId": p["resourceId"],
                "contentType": r["mimeType"],
                "totalBytes": r["sizeBytes"],
                **{k: r[k] for k in ("mimeType", "sizeBytes", "fileName", "purpose") if k in r},
            }
        if method in WRITES:
            async with self.lock:
                await self.client.start()
                if guard := CURRENT_WRITE_GUARD.get():
                    guard()
                return await self.write(method, p)
        if method in ("chat.sidebar", "agents.list", "threads.list"):
            rows = []
            if method != "agents.list":
                rows = sorted(
                    self.store.objects("thread", self.runtime_id),
                    key=lambda r: r["data"]["updatedAt"],
                    reverse=True,
                )
            if method == "threads.list":
                return {
                    "items": [
                        self.detail(r)
                        for r in rows
                        if r["data"]["agentId"] == p["agentId"]
                    ]
                }
            limit = p.get("limit", 5)
            if type(limit) != int or not 1 <= limit <= 20:
                raise APIError("INVALID_ARGUMENT", "Invalid sidebar limit")
            groups = []
            for aid, (name, meta) in self.agents.items():
                group = {
                    "agentId": aid,
                    "name": meta.get("name", name),
                    "isDefault": not groups,
                    "isSystem": False,
                    **(
                        {"templateIdentify": meta["templateIdentify"]}
                        if meta.get("templateIdentify")
                        else {}
                    ),
                }
                if method == "chat.sidebar":
                    matched = [r for r in rows if r["data"]["agentId"] == aid]
                    group.update(
                        status="ready",
                        totalCount=len(matched),
                        hasMore=len(matched) > limit,
                        items=[self.detail(r) for r in matched[:limit]],
                    )
                groups.append(group)
            return {"items": groups}
        if method == "runs.get":
            return self.obj("run", p["runId"])["data"]
        if method == "runs.lookup":
            return {
                "items": [
                    r
                    for _, r in self.store.thread_runs(
                        self.runtime_id, p["threadId"], request_key=p["clientRequestId"]
                    )
                ]
            }
        row = await self.open_thread(p["threadId"])
        if method == "threads.get":
            await self.client.start()
            pressure = await self.client.exchange(
                "pressure", self.args(row, row["data"]["segments"][-1])
            )
            return {**self.detail(row), **pressure}
        if method in ("threads.models.list", "threads.thinking.get"):
            await self.client.start()
            return await self.selection(row, method)
        segments = row["data"]["segments"]
        if method == "segments.list":
            return {
                "threadId": row["id"],
                "items": [
                    {"segmentId": s, "isCurrent": s == segments[-1]} for s in segments
                ],
            }
        seg = p.get("segmentId", segments[-1])
        if seg not in segments:
            raise APIError("NOT_FOUND", "Segment does not belong to this thread")
        await self.client.start()
        args = self.args(row, seg)
        if method == "commands.list":
            return await self.client.exchange("commands", args)
        if method in ("sessions.usage", "sessions.usage.timeseries"):
            days = {"7d": 7, "30d": 30, "90d": 90, "1y": 365}
            since = (
                now_ms() - days[p.get("range", "30d")] * 86400000
                if method == "sessions.usage"
                else 0
            )
            buckets = {}
            for owned in segments:
                native = await self.client.exchange(
                    "usage", {**self.args(row, owned), "since": since}
                )
                for day, counts in native["days"].items():
                    dest = buckets.setdefault(int(day), {})
                    for key, value in counts.items():
                        dest[key] = dest.get(key, 0) + value
            totals = {}
            for counts in buckets.values():
                for key, value in counts.items():
                    totals[key] = totals.get(key, 0) + value
            if method == "sessions.usage":
                return {"threadId": row["id"], "totals": totals, "updatedAt": now_ms()}
            return {
                "threadId": row["id"],
                "points": [
                    {"timestamp": day, **counts, "tokens": counts.get("totalTokens")}
                    for day, counts in sorted(buckets.items())
                ],
            }
        if method == "sessions.usage.logs":
            limit = p.get("limit", 50)
            if type(limit) != int or not 1 <= limit <= 200:
                raise APIError("INVALID_ARGUMENT", "Invalid usage limit")
            result = await self.client.exchange("stats", {**args, "limit": limit})
            for item in result["logs"]:
                item["messageId"] = f"msg:{seg}:{item.pop('seq')}"
            return {"threadId": row["id"], "segmentId": seg, **result}
        if method in ("tasks.get", "tasks.list"):
            return await self.job_request(method, p, row)
        if method == "approvals.list":
            return {
                "threadId": row["id"],
                **await self.client.exchange("approvals", args),
            }
        if method == "questions.list":
            return {"threadId": row["id"], **await self.client.exchange(method, args)}
        omit = p.get("omitThinking", False)
        if method == "messages.get":
            off = self.position(p["messageId"], seg, {"msg", "delivery"})
            delivery = p["messageId"].startswith("delivery:")
            if "ref" in p:
                ref = p["ref"]
                if delivery or ref not in (f"preview:{seg}:{off}:0", f"preview:{seg}:{off}:1"):
                    raise APIError(
                        "INVALID_ARGUMENT", "Reference does not match this message"
                    )
                omit = ref.endswith(":1")
            raw = await self.client.exchange(
                "message", {**args, "offset": off, "omit": omit}
            )
            if delivery:
                raw = raw.get("deliveryRow")
                if not raw:
                    raise APIError("NOT_FOUND", "No delivery at this position")
            return {"message": self.dto(row["id"], seg, raw)}
        limit = p.get("limit", 30)
        if type(limit) != int or not 1 <= limit <= MAX_HISTORY_LIMIT:
            raise APIError("INVALID_ARGUMENT", "Invalid page size")
        back = p.get("edge", "end") == "end"
        offset = None
        prefix = None
        if p.get("cursor"):
            offset = self.position(p["cursor"], seg, {"older", "newer", "olderTool", "newerDelivery"})
            prefix = p["cursor"].split(":", 1)[0]
            back = prefix in ("older", "olderTool")
        page = await self.client.exchange(
            "page",
            {**args, "back": back, "offset": offset, "limit": limit, "omit": omit},
        )
        # A delivery shares a native event with its tool result. A page may split the pair.
        rows = []
        for item in page["rows"]:
            rows.append(item)
            if item.get("deliveryRow"):
                rows.append(item["deliveryRow"])
        if prefix in ("olderTool", "newerDelivery"):
            index = -1 if back else 0
            required = "delivery" if back else "deliveryRow"
            if not rows or rows[index]["seq"] != offset or not rows[index].get(required):
                raise APIError("INVALID_ARGUMENT", "Invalid delivery cursor")
            rows.pop(index)
        more = page["more"] or len(rows) > limit
        rows = rows[-limit:] if back else rows[:limit]
        older = newer = None
        if rows:
            first, last = rows[0]["seq"], rows[-1]["seq"]
            has_older, has_newer = (more, offset is not None) if back else (offset is not None, more)
            if rows[0].get("delivery"):
                older = f"olderTool:{seg}:{first}"
            elif first and has_older:
                older = f"older:{seg}:{first - 1}"
            if rows[-1].get("deliveryRow"):
                newer = f"newerDelivery:{seg}:{last}"
            elif has_newer:
                newer = f"newer:{seg}:{last + 1}"
        return {
            "threadId": row["id"],
            "segmentId": seg,
            "items": [self.dto(row["id"], seg, r, omit) for r in rows],
            "olderCursor": older,
            "newerCursor": newer,
            "segment": {
                "segmentId": seg,
                "isCurrent": seg == segments[-1],
                "readable": True,
            },
        }

    @staticmethod
    def position(value, seg, kinds):
        parts = value.split(":") if isinstance(value, str) else []
        if (
            len(parts) != 3
            or parts[0] not in kinds
            or parts[1] != seg
            or len(parts[2]) > 12
            or not parts[2].isascii()
            or not parts[2].isdigit()
        ):
            raise APIError("INVALID_ARGUMENT", "Invalid DSH reference for this segment")
        return int(parts[2])

    def args(self, row, seg):
        return {"session": seg, "agent": self.agents[row["data"]["agentId"]][0]}

    def chosen(self, data):
        """A thread's own model and effort; the instance default once its model is withdrawn."""
        model = data.get("modelId")
        if model is not None and model not in self.models:
            return None, None
        effort = data.get("effort")
        return model, effort if effort in self.models[model or self.default] else None

    def native_model(self, value):
        """Resolve a public reference; ids shown before a provider was known stay usable."""
        if value is None or value in self.models:
            return value
        for references in (self.references, model_references(self.models, {})):
            for model, reference in references.items():
                if value == reference:
                    return model
        raise APIError("INVALID_ARGUMENT", "Unknown model")

    async def selection(self, row, method):
        # The first read also delivers providers, so every reference below agrees.
        published = await self.client.model_names()
        chosen, effort = self.chosen(row["data"])
        mid = chosen or self.default
        if method == "threads.models.list":
            names = display_names(self.models, published)
            items = {self.references[m]: names[m] for m in self.models}
            return {
                "threadId": row["id"],
                "modelId": self.references[mid],
                "usesDefault": chosen is None,
                "canRestoreDefault": True,
                "items": [
                    {"modelId": reference, "name": name, "available": True}
                    for reference, name in items.items()
                ],
            }
        levels = self.models.get(mid, [])
        return {
            "threadId": row["id"],
            "modelId": self.references[mid],
            "thinkingLevel": effort,
            "thinkingDefault": None,
            "thinkingLevels": [{"id": v} for v in levels],
            "supported": bool(levels),
        }

    def dto(self, thread, seg, r, omit=False):
        native_mid = f"msg:{seg}:{r['seq']}"
        mid = f"delivery:{seg}:{r['seq']}" if r.get("delivery") else native_mid
        content = []
        for i, b in enumerate(r["content"]):
            if b["type"] in ("imageRef", "fileRef"):
                metadata = {
                    "mimeType": b["mimeType"],
                    "sizeBytes": b["sizeBytes"],
                    "fileName": b.get("fileName"),
                    "purpose": {"user": "user_input", "assistant": "assistant_output"}.get(r["role"], "tool_output"),
                }
                ref = self.store.object(
                    "resource",
                    self.runtime_id,
                    f"{native_mid}:{b['index']}",
                    {
                        "threadId": thread,
                        "segmentId": seg,
                        "seq": r["seq"],
                        "index": b["index"],
                        **metadata,
                    },
                )
                b = {
                    "type": "resource",
                    "resourceId": ref,
                    **metadata,
                }
            content.append({**b, "blockId": f"{mid}:{i}"})
        return {
            "id": mid,
            "threadId": thread,
            "segmentId": seg,
            "role": r["role"],
            "timestamp": r["timestamp"],
            "revision": str(r["seq"]),
            "generationState": "final",
            "completeness": "reference" if r.get("truncated") else "complete",
            **(
                {
                    "fullMessageRef": {
                        "method": "messages.get",
                        "params": {
                            "threadId": thread,
                            "runtimeId": self.runtime_id,
                            "messageId": mid,
                            "segmentId": seg,
                            "ref": f"preview:{seg}:{r['seq']}:{int(omit)}",
                        },
                    }
                }
                if r.get("truncated")
                else {}
            ),
            "statistics": r["statistics"],
            "content": content,
        }

    async def job_request(self, method, p, row):
        owned = row["data"]["segments"]
        return await self.client.exchange(
            method,
            {
                **self.args(row, owned[-1]),
                "ownedSegments": owned,
                **{k: p[k] for k in ("taskId", "status", "limit", "cursor") if k in p},
            },
        )

    async def write(self, method, p):
        if method == "questions.answer":
            row = await self.open_thread(p["threadId"])
            return await self.client.exchange(
                method,
                {
                    **self.args(row, row["data"]["segments"][-1]),
                    "id": p["questionId"],
                    "answers": p["answers"],
                },
            )
        if method == "tasks.cancel":
            return await self.job_request(method, p, await self.open_thread(p["threadId"]))
        if method == "approvals.resolve":
            if (
                p["decision"] not in ("allowed-once", "rejected")
                or not isinstance(p["approvalId"], str)
                or len(p["approvalId"]) != 36
            ):
                raise APIError(
                    "INVALID_ARGUMENT",
                    "Expected a pending approval and one explicit decision",
                )
            row = await self.open_thread(p["threadId"])
            return {
                "threadId": row["id"],
                **await self.client.exchange(
                    "decide",
                    {
                        **self.args(row, row["data"]["segments"][-1]),
                        "approvalId": p["approvalId"],
                        "decision": p["decision"],
                    },
                ),
            }
        if method == "threads.create":
            native = uuid.uuid4().hex
            row = {
                "id": self.store.object_id("thread", self.runtime_id, native),
                "native": native,
                "data": {"agentId": p["agentId"], "segments": [], "title": None},
            }
        elif method == "runs.cancel":
            run = self.obj("run", p["runId"])
            data = run["data"]
            if data["status"] in ("cancelled", "failed", "completed"):
                return data
            if run["id"] not in self.live:
                raise APIError("NOT_ACTIVE", "Cannot verify a live native turn")
            row = self.obj("thread", data["threadId"])
            await self.client.exchange(
                "cancel", {**self.args(row, data["segmentId"]), "run": run["id"]}
            )
            return self.store.transition_run(
                self.runtime_id, run["native"], status="cancel_requested"
            )
        else:
            row = await self.open_thread(p["threadId"])
        data = row["data"]
        if method in ("threads.update", "threads.create") and "title" in p:
            title = p["title"]
            if not isinstance(title, str) or not 1 <= len(title.strip()) <= 256:
                raise APIError("INVALID_ARGUMENT", "Invalid title")
            data["title"] = title.strip()
        if method in ("threads.create", "threads.reset"):
            if any(v["threadId"] == row["id"] for v in self.live.values()):
                raise APIError("BUSY", "Thread has an active run")
            seg = self.store.object_id("segment", self.runtime_id, uuid.uuid4().hex)
            await self.client.exchange("open", {**self.args(row, seg), "create": True})
            data["segments"].append(seg)
        seg = data["segments"][-1]
        if method in ("threads.models.update", "threads.thinking.update"):
            model, effort = self.chosen(data)
            if method == "threads.models.update":
                model, effort = self.native_model(p["modelId"]), None
            else:
                effort = p["thinkingLevel"]
                levels = self.models.get(model or self.default, [])
                if not levels:
                    raise APIError(
                        "UNSUPPORTED", "Model does not offer reasoning selection"
                    )
                if effort is not None and effort not in levels:
                    raise APIError("INVALID_ARGUMENT", "Unknown reasoning level")
            await self.client.exchange(
                "select", {**self.args(row, seg), "modelId": model, "effort": effort}
            )
            data.update(modelId=model, effort=effort)
            self.store.object("thread", self.runtime_id, row["native"], data)
            return {
                **await self.selection(
                    row,
                    "threads.models.list"
                    if method == "threads.models.update"
                    else "threads.thinking.get",
                ),
                "applied": True,
            }
        if method == "runs.create":
            model, effort = self.chosen(data)
            if (p.get("attachmentIds") and not p.get("_attachmentSources")) or (
                any(i["type"] == "image" for i in p.get("attachments", []))
                and (model or self.default) not in self.vision
            ):
                raise APIError(
                    "UNSUPPORTED", "Model does not support those attachments"
                )
            if p["expectedCurrentSegmentId"] != seg:
                raise APIError("SEGMENT_CHANGED", "The segment changed")
            if (
                not isinstance(p["message"], str)
                or not 1 <= len(p["message"]) <= 256000
            ):
                raise APIError("INVALID_ARGUMENT", "Invalid message")
            if any(v["threadId"] == row["id"] for v in self.live.values()):
                raise APIError("BUSY", "Thread has an active run")
            native = uuid.uuid4().hex
            rid = self.store.object_id("run", self.runtime_id, native)
            run = {
                "runId": rid,
                "threadId": row["id"],
                "segmentId": seg,
                "clientRequestId": p["clientRequestId"],
                "operationId": p.get("_operationId"),
                "status": "running",
                "createdAt": now_ms(),
                "observation": "known",
                "resultSync": "pending",
            }
            self.store.object("run", self.runtime_id, native, run)
            self.live[rid] = {
                **run, "native": native, "text": "", "reasoning": "",
                "snapshotRevision": 0, "snapshotAt": None, "snapshotTask": None,
            }
            try:
                await self.publish(
                    self.runtime_id, row["id"], {"type": "run.updated", "run": run}
                )
                async with self.upload_delivery.offer(
                    p.get("_attachmentSources", [])
                ) as offered:
                    if guard := CURRENT_WRITE_GUARD.get():
                        guard()
                    await self.client.exchange(
                        "send",
                        {
                            **self.args(row, seg),
                            "run": rid,
                            "message": p["message"],
                            "modelId": model,
                            "effort": effort,
                            "images": p.get("attachments", []),
                            "offered": offered,
                            **({"setupJob": p["_installationRun"]} if "_installationRun" in p else {}),
                        },
                    )
                if not data.get("derivedTitle"):
                    data["derivedTitle"] = " ".join(p["message"].split())[:80]
            except BaseException as exc:
                rejected = isinstance(exc, APIError) and exc.code in {
                    "INVALID_ARGUMENT",
                    "BUSY",
                    "UNSUPPORTED",
                    "FORBIDDEN",
                    "NOT_FOUND",
                }
                if rejected:
                    if live := self.live.pop(rid, None):
                        self.cancel_snapshot(live)
                dto = self.store.transition_run(
                    self.runtime_id,
                    native,
                    **(
                        {
                            "status": "failed",
                            "observation": "known",
                            "completedAt": now_ms(),
                        }
                        if rejected
                        else {"observation": "unknown"}
                    ),
                )
                await self.publish(
                    self.runtime_id, row["id"], {"type": "run.updated", "run": dto}
                )
                raise
        data["updatedAt"] = now_ms()
        self.store.object("thread", self.runtime_id, row["native"], data)
        await self.publish(self.runtime_id, row["id"], {"type": "sessions.changed"})
        return (
            self.obj("run", rid)["data"]
            if method == "runs.create"
            else self.detail(row)
        )

    @staticmethod
    def cancel_snapshot(r):
        if task := r.get("snapshotTask"):
            task.cancel()
            r["snapshotTask"] = None

    async def publish_live_snapshot(self, r):
        t, s, rid = r["threadId"], r["segmentId"], r["runId"]
        revision = len(r["text"]) + len(r["reasoning"])
        if revision == r["snapshotRevision"] or r.get("overflow"):
            return
        dto = self.dto(
            t,
            s,
            {
                "seq": "live-" + rid,
                "role": "assistant",
                "timestamp": r["createdAt"],
                "statistics": None,
                "content": [
                    {"type": k, "text": r[k]} for k in ("reasoning", "text") if r[k]
                ],
            },
        )
        dto.update(generationState="streaming", revision=str(revision))
        await self.publish(
            self.runtime_id, t, {"type": "message.snapshot", "runId": rid, "message": dto}
        )
        r["snapshotRevision"] = revision
        r["snapshotAt"] = asyncio.get_running_loop().time()

    async def delayed_live_snapshot(self, r, delay):
        try:
            await asyncio.sleep(delay)
            if self.live.get(r["runId"]) is r:
                await self.publish_live_snapshot(r)
        finally:
            if r.get("snapshotTask") is asyncio.current_task():
                r["snapshotTask"] = None

    async def event(self, f):
        if f.get("event") == "models.updated":
            self.set_models(checked_model(f["model"]))
            return
        rid = f.get("run")
        if not (r := self.live.get(rid)):
            return
        t, s = r["threadId"], r["segmentId"]
        if f["event"] == "trigger":
            dto = self.store.transition_run(
                self.runtime_id, r["native"], triggerMessageId=f"msg:{s}:{f['seq']}"
            )
            await self.publish(self.runtime_id, t, {"type": "run.updated", "run": dto})
        elif f["event"] == "end":
            self.live.pop(rid)
            self.cancel_snapshot(r)
            await self.publish_live_snapshot(r)
            known = f["status"] in ("completed", "failed", "cancelled")
            changes = (
                {
                    "status": f["status"],
                    "observation": "known",
                    "completedAt": now_ms(),
                    "resultSync": "ready",
                }
                if known
                else {"status": "unknown", "observation": "unknown"}
            )
            seq = f.get("assistantSeq")
            if f["status"] == "completed" and type(seq) is int and seq >= 0:
                changes["resultBoundary"] = {"status": "unverified", "segmentId": s,
                                             "candidateAssistantMessageId": f"msg:{s}:{seq}"}
            dto = self.store.transition_run(self.runtime_id, r["native"], **changes)
            await self.publish(self.runtime_id, t, {"type": "run.updated", "run": dto})
            await self.publish(self.runtime_id, t, {"type": "sessions.changed"})
            if self.idle_relay:
                asyncio.create_task(self.release_relay())
        elif f["event"] in ("text", "reasoning"):
            kind = f["event"]
            if r.get("overflow"):
                return
            r[kind] += f["delta"]
            if len(r["text"]) + len(r["reasoning"]) > 65536:
                r.update(overflow=True, text="", reasoning="")
                self.cancel_snapshot(r)
                await self.publish(
                    self.runtime_id,
                    t,
                    {"type": "resync_required", "reason": "live_message_budget"},
                )
                return
            # One trailing snapshot per run, never postpone it with each token.
            if r["snapshotTask"] is not None:
                return
            last = r["snapshotAt"]
            wait = 0 if last is None else last + self.live_snapshot_interval - asyncio.get_running_loop().time()
            if wait <= 0:
                await self.publish_live_snapshot(r)
            else:
                r["snapshotTask"] = asyncio.create_task(self.delayed_live_snapshot(r, wait))
        elif f["event"] == "question":
            await self.publish(
                self.runtime_id,
                t,
                {"type": "question.updated", "runId": rid, "question": f["question"]},
            )
        elif f["event"] == "approval":
            await self.publish(
                self.runtime_id,
                t,
                {"type": "approval.updated", "runId": rid, "approval": f["approval"]},
            )
        elif f["event"] == "tool":
            call_id, phase = f.get("callId"), f.get("phase")
            if not isinstance(call_id, str) or not 1 <= len(call_id) <= 256 or phase not in ("tool/call", "tool/result"):
                return
            # Native results carry only the call ID. Keep names local to this run.
            tools = r.setdefault("tools", {})
            if phase == "tool/call":
                name = f.get("name")
                if not isinstance(name, str) or not name:
                    name = "tool"
                if len(tools) >= 256:
                    tools.pop(next(iter(tools)))
                tools[call_id] = name[:128]
                status, revision = "running", 1
                name = tools[call_id]
            else:
                name = tools.pop(call_id, "tool")
                failed = f.get("isError")
                status = "failed" if failed is True else "completed" if failed is False else "unknown"
                revision = 2
            await self.publish(
                self.runtime_id,
                t,
                {
                    "type": "run.activity",
                    "runId": rid,
                    "mode": "snapshot",
                    "revision": revision,
                    "baseRevision": revision - 1,
                    "block": {"type": "tool_call", "blockId": call_id, "toolCallId": call_id,
                              "name": name, "status": status},
                    "activity": {"kind": "tool", "name": name, "toolCallId": call_id, "phase": phase},
                },
            )
            if phase == "tool/result" and status == "completed" and f.get("deliveryRow"):
                await self.publish(
                    self.runtime_id,
                    t,
                    {"type": "message.snapshot", "runId": rid, "message": self.dto(t, s, f["deliveryRow"])},
                )

    def lost(self):
        for r in self.live.values():
            self.cancel_snapshot(r)
            self.store.transition_run(
                self.runtime_id, r["native"], status="unknown", observation="unknown"
            )
        self.live.clear()

    async def resource_chunk(
        self, identifier, cursor=None, *, offset=None, length=None
    ):
        if cursor is not None:
            raise APIError("UNSUPPORTED", "Use a byte range")
        self.resolve_scope("resources.get", {"resourceId": identifier})
        r = self.obj("resource", identifier)["data"]
        t = self.obj("thread", r["threadId"])
        start = 0 if offset is None else offset
        size = 131072 if length is None else length
        if (
            type(start) != int
            or start < 0
            or type(size) != int
            or not 1 <= size <= 1024 * 1024
        ):
            raise APIError("INVALID_ARGUMENT", "Invalid range")
        await self.client.start()
        return await self.client.exchange(
            "image",
            {
                **self.args(t, r["segmentId"]),
                "seq": r["seq"],
                "index": r["index"],
                "offset": start,
                "length": size,
            },
        )

    async def release_relay(self):
        async with self.lock:
            if self.idle_relay and not self.live:
                await self.client.close()

    async def close(self):
        for r in self.live.values():
            self.cancel_snapshot(r)
        await self.client.close()
