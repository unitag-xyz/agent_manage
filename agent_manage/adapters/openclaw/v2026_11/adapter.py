"""SQLite-era Gateway Chat compatibility without legacy config writes."""

import asyncio
import hashlib
from contextvars import ContextVar

from ....core.errors import APIError
from ....core.store import canonical
from ..message_projection import message_dto
from ..runtime import HOST_CORE_METHODS, NATIVE, OpenClawRuntime
from ..version import implementation
from .config import read_config

CURRENT_HISTORY = {"messages.list": "chat.history", "messages.get": "chat.message.get"}
CHAT_PILOT_METHODS = frozenset({
    "agents.list", "chat.sidebar", "threads.list", "threads.get", "threads.create",
    "segments.list", "messages.list", "messages.get", "runs.create", "runs.get", "runs.lookup",
    "runs.cancel", "events.subscribe", "events.unsubscribe", "sessions.subscribe", "sessions.unsubscribe",
})


class OpenClawAdapter(OpenClawRuntime):
    parse_config = staticmethod(read_config)
    history_byte_budget = 384 * 1024

    @property
    def max_history_limit(self):
        return 200 if self.native_history_bytes else 32

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.native_history_bytes = implementation(self.version, "history_rpc_bytes") is not None
        self.native_indexes = {}
        self.request_indexes = ContextVar("november_request_indexes", default=None)

    def read_session_index(self, agent, config, max_bytes=64 * 1024 * 1024):
        native = self.native_agent(agent)
        indexes = self.request_indexes.get()
        return (indexes if indexes is not None else self.native_indexes).get(native, {})

    async def refresh_index(self, native, limit, offset=0):
        result = await self.gateway.call("sessions.list", {"agentId": native, "limit": limit,
                                                          **({"offset": offset} if offset else {}),
                                                          "includeDerivedTitles": True})
        items = result.get("sessions")
        if not isinstance(items, list):
            raise APIError("NATIVE_PROTOCOL_ERROR", "Gateway did not return a session roster")
        rows = {
            row["key"]: row for row in items
            if isinstance(row, dict) and isinstance(row.get("key"), str)
            and row["key"].startswith(f"agent:{native}:")
        }
        return native, rows, result.get("hasMore"), len(items)

    async def complete_index(self, native):
        rows = {}
        offset = 0
        for _ in range(64):
            _, page, more, count = await self.refresh_index(native, 200, offset)
            if rows.keys() & page.keys() or (not count and more):
                raise APIError("NATIVE_PROTOCOL_ERROR", "Gateway session pagination did not advance")
            rows.update(page)
            if more is False or not count:
                return rows
            offset += count
        raise APIError("RESULT_TOO_LARGE", "Gateway session roster exceeds the Manager page budget")

    async def refresh_thread(self, identifier):
        thread = self.store.get(identifier, kind="thread", runtime=self.runtime_id)
        agent = self.store.get(thread["data"]["agentId"], kind="agent", runtime=self.runtime_id)
        native, key = self.native_agent(agent), self.native_key(thread)
        if not key.startswith(f"agent:{native}:"):
            raise APIError("RUNTIME_MISMATCH", "Gateway thread is outside its registered Agent")
        result = await self.gateway.call("sessions.describe", {"key": key, "includeDerivedTitles": True})
        row = result.get("session")
        index = dict(self.native_indexes.get(native, {}))
        if not isinstance(row, dict) or row.get("key") != key:
            index.pop(key, None)
            self.native_indexes[native] = index
            raise APIError("NOT_FOUND", "Gateway did not return the requested thread")
        if len(index) >= 1000 and key not in index:
            del index[next(iter(index))]
        index[key] = row
        self.native_indexes[native] = index
        return {native: {key: row}}

    async def prepare_thread(self, params):
        thread = params.get("threadId")
        if not thread and params.get("runId"):
            run = self.store.get(params["runId"], kind="run", runtime=self.runtime_id)
            thread = run["data"]["threadId"]
        if thread:
            return await self.refresh_thread(thread)
        return None

    async def invoke(self, method, params):
        self.require_version_method(method)
        if method == "runs.lookup":
            self.resolve_scope(method, params)
            return await super().invoke(method, params)
        self.resolve_scope(method, params)
        if not self.gateway:
            raise APIError("NOT_READY", "Native Gateway endpoint has not been configured")
        indexes = None
        truncated = set()
        if method == "chat.sidebar":
            roster = await self.workers(lambda: self.agents(persist=False))
            indexes = {}
            limit = min(params.get("limit", 5), 20) + 1
            for start in range(0, len(roster), 4):
                for native, rows, has_more, count in await asyncio.gather(*(
                        self.refresh_index(r["extensions"]["openclaw"]["agentId"], limit)
                        for r in roster[start:start + 4])):
                    indexes[native] = rows
                    if has_more or (has_more is None and count >= limit):
                        truncated.add(native)
        elif method == "threads.list":
            agent = self.store.get(params["agentId"], kind="agent", runtime=self.runtime_id)
            native = self.native_agent(agent)
            indexes = {native: await self.complete_index(native)}
        elif method not in NATIVE:
            indexes = await self.prepare_thread(params)
        mark = self.request_indexes.set(indexes)
        try:
            if method in CURRENT_HISTORY:
                return await self.current_history(method, params)
            result = await super().invoke(method, params)
            if method == "chat.sidebar" and truncated:
                identifiers = {r["agentId"] for r in roster if r["extensions"]["openclaw"]["agentId"] in truncated}
                for group in result["items"]:
                    if group["agentId"] in identifiers:
                        group.update(totalCount=None, hasMore=True)
            return result
        finally:
            self.request_indexes.reset(mark)

    async def _native_call(self, method, params):
        mark = self.request_indexes.set(await self.prepare_thread(params))
        try:
            return await super()._native_call(method, params)
        finally:
            self.request_indexes.reset(mark)

    async def current_history(self, method, params):
        thread, entry = await self.workers(self.thread, params["threadId"])
        segment = self.store.get(params["segmentId"], kind="segment", runtime=self.runtime_id)
        session_id = segment["data"]["sessionId"]
        if segment["data"]["threadId"] != thread["id"]:
            raise APIError("FORBIDDEN", "Segment belongs to another thread")
        if session_id != entry.get("sessionId") or "cursor" in params or params.get("edge", "end") != "end":
            raise APIError("UNSUPPORTED_VERSION", "Only the current segment tail is available in this adapter")
        key = self.native_key(thread)
        request = {"sessionKey": key, "sessionId": session_id}
        projection = {"view": params.get("view", "compact"), "omitThinking": params.get("omitThinking", False)}
        projection["projectionId"] = hashlib.sha256(canonical(projection).encode()).hexdigest()[:16]

        def project(raw):
            if not isinstance(raw, dict):
                raise APIError("NATIVE_PROTOCOL_ERROR", "Invalid Gateway history message")
            meta = raw.get("__openclaw")
            native_id = meta.get("id") if isinstance(meta, dict) else None
            if not isinstance(native_id, str) or not native_id:
                raise APIError("NATIVE_PROTOCOL_ERROR", "Gateway history message has no stable ID")
            message = {**raw, "id": native_id, "__openclaw": {}, "mediaRefs": [], "fullMessageRef": None}
            dto = message_dto(message, thread_id=thread["id"], segment_id=segment["id"],
                              projection=projection, register_resource=lambda _: None)
            dto["statistics"] = None
            return dto

        if method == "messages.get" and self.supports_segment_lookup():
            result = await self.gateway.call(CURRENT_HISTORY[method],
                {**request, "messageId": params["messageId"], "maxChars": 32768})
            if result.get("ok") is not True:
                raise APIError("NOT_FOUND", "Message unavailable in the current segment")
            message = project(result.get("message"))
            if message["id"] != params["messageId"]:
                raise APIError("NATIVE_PROTOCOL_ERROR", "Gateway returned another message")
            return {"message": message}
        budget = self.history_byte_budget
        limit = min(params.get("limit", 50), self.max_history_limit)
        bounds = ({"limit": limit, "maxBytes": budget}
                  if self.native_history_bytes else {"limit": limit, "maxChars": 2048})
        if method == "messages.get":
            bounds = {**request, "messageId": params["messageId"], "limit": 1, "maxChars": 32768}
        result = await self.gateway.call("chat.history", {"sessionKey": key, **bounds})
        if (result.get("sessionKey") != key or result.get("sessionId") != session_id
                or not isinstance(result.get("messages"), list)):
            raise APIError("SEGMENT_CHANGED", "Gateway did not confirm the current transcript")
        items = [project(raw) for raw in result["messages"]]
        size = len(canonical(items).encode())
        if size > budget:
            raise APIError("RESULT_TOO_LARGE", "Gateway history exceeds the Manager page budget")
        if method == "messages.get":
            for item in items:
                if item["id"] == params["messageId"]:
                    return {"message": item}
            raise APIError("NOT_FOUND", "Message unavailable in the current segment")
        return {"threadId": thread["id"], "segmentId": segment["id"], "items": items,
                "segment": {"segmentId": segment["id"], "isCurrent": True},
                "olderCursor": None, "newerCursor": None, "snapshotId": None,
                "projectionId": projection["projectionId"], "boundary": {"reachedUser": False, "turnComplete": None},
                "bytesReturned": size,
                "limitReachedReason": "boundary_or_budget" if result.get("hasMore") else None}

    def capabilities(self):
        result = super().capabilities()
        result.update(adapter="openclaw-november", testedVersions=[], validation="unverified")
        for name in result["methods"].keys() - (CHAT_PILOT_METHODS | HOST_CORE_METHODS):
            result["methods"][name] = {"support": "unsupported", "readiness": "unavailable"}
        for name, native in CURRENT_HISTORY.items():
            if name == "messages.get" and not self.supports_segment_lookup():
                native = "chat.history"
            hello = self.gateway.hello if self.gateway else None
            available = self.supports_history_rpc() and (
                not hello or native in hello.get("features", {}).get("methods", []))
            result["methods"][name] = {"support": "adapted" if available else "unsupported",
                "readiness": ("ready" if hello else "not_connected") if available else "unavailable"}
        return result

    def require_version_method(self, method):
        if method in CURRENT_HISTORY:
            if self.supports_history_rpc():
                return
            raise APIError("UNSUPPORTED_VERSION", "No compatible Gateway history implementation")
        if method not in CHAT_PILOT_METHODS | HOST_CORE_METHODS:
            raise APIError("UNSUPPORTED_VERSION", "This operation is not enabled for the November Chat pilot")
        super().require_version_method(method)

    def supports_history_rpc(self):
        return implementation(self.version, "history_rpc") == "v2026_11"

    def supports_segment_lookup(self):
        return implementation(self.version, "history_rpc_segment_lookup") == "v2026_11"
