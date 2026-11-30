"""July JSON configuration, session index and transcript implementation."""
import hashlib
import json
from pathlib import Path

from ....core.errors import APIError
from ....core.store import canonical
from ....path_io import read_without_links
from ....segment_timing import measured_read
from ...base import InlineAttachments, NativeInlineFiles
from ..input_triggers import evidence
from ..local import LocalRunner
from ..message_projection import message_dto
from ..runtime import OpenClawRuntime
from ..version import history_reader, implementation
from .segment_reader import HISTORY_PAGE_BYTES, safe_file


class OpenClawAdapter(OpenClawRuntime):
    max_history_limit = 200
    history_byte_budget = HISTORY_PAGE_BYTES
    parse_config = staticmethod(json.loads)

    def __init__(self, *args, version, **kwargs):
        super().__init__(*args, version=version, **kwargs)
        self.history_reader = history_reader(version)
        self.codex_supported = implementation(version, "codex_auth") is not None

    inline_attachments = InlineAttachments(
        ("image/png", "image/jpeg", "image/webp", "image/gif"),
        ("application/pdf", "text/plain"), 6 * 1024 * 1024, "An image exceeds OpenClaw's 6 MiB limit",
    )

    def native_inline_files(self):
        if implementation(self.version, "native_inline_files") is None:
            return None
        # Sandbox staging also handles image offloads for text-only models.
        # Use its stricter bound without needing to infer the thread's model.
        configured = self.config().get("agents", {}).get("defaults", {}).get("mediaMaxMb")
        max_mib = min(5, configured) if type(configured) in (int, float) and configured > 0 else 5
        max_bytes = int(max_mib * 1024 * 1024)
        if not max_bytes:
            return None
        return NativeInlineFiles((*self.inline_attachments.file_types, "application/zip", "application/octet-stream"),
                                 max_bytes, 10)

    def read_session_index(self, agent, config, max_bytes=64 * 1024 * 1024):
        root = self.context.state_dir
        configured = config.get("session", {}).get("store")
        native = self.native_agent(agent).lower()
        if configured:
            configured = configured.replace("{agentId}", native)
            path = self.host_binding.local_path(configured) if self.host_binding else Path(configured).expanduser()
        else:
            path = root / "agents" / native / "sessions/sessions.json"
        try:
            checked = safe_file(path, [path.parent])
            if self.host_binding:
                data = json.loads(read_without_links(path, max_bytes))
            else:
                with checked.open() as stream:
                    data = json.load(stream)
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict):
            raise APIError("NATIVE_DATA_ERROR", "Invalid native session index")
        return data

    @measured_read
    def history(self, params, action="history"):
        reader = self.require_history_reader()
        thread, _ = self.thread(params["threadId"])
        segment = self.store.get(params["segmentId"], kind="segment", runtime=self.runtime_id)
        if segment["data"]["threadId"] != params["threadId"]:
            raise APIError("FORBIDDEN", "Segment belongs to another thread")
        payload = {"root": str(self.context.state_dir), "config": self.config(), "sessionKey": self.native_key(thread),
                   "sessionId": segment["data"]["sessionId"], "action": action, "includeSnapshot": True,
                   "includeMessageStatistics": action in ("history", "message"),
                   "maxTranscriptBytes": 256 * 1024 * 1024, "maxRecordBytes": 16 * 1024 * 1024, "maxRecords": 20000}
        if self.host_binding:
            payload["_nativePathResolver"] = self.host_binding.local_path
            payload["scopeBinding"] = thread["data"]["agentId"]
            payload["_indexBinding"] = self.host_binding.device_scope
        payload.update({key: params[key] for key in ("cursor", "ref", "messageId", "edge", "limit", "view", "omitThinking", "mediaOffset", "mediaLength") if key in params})
        payload.setdefault("edge", "end")
        payload.setdefault("limit", 50)
        if "cursor" not in payload and "ref" not in payload:
            payload.setdefault("view", "compact")
        with self.context.activate():
            result = reader.read_segment(payload, LocalRunner()._command_env(), manager_read=True)
        return result

    def require_history_reader(self):
        if self.history_reader is None:
            raise APIError("UNSUPPORTED_VERSION", "No compatible transcript reader for this OpenClaw version")
        return self.history_reader

    def project(self, message, params, projection, revision, mappings):
        def register(reference):
            data = {"threadId": params["threadId"], "segmentId": params["segmentId"], "reference": reference,
                    "role": reference.get("purpose", "unknown")}
            source = reference.get("mediaId") or reference.get("locatorId") or reference
            native = canonical([params["threadId"], params["segmentId"], message["id"], source, data["role"]])
            mappings.append(("resource", native, data))
            return self.store.object_id("resource", self.runtime_id, native)
        dto = message_dto(message, thread_id=params["threadId"], segment_id=params["segmentId"], projection=projection,
                          register_resource=register, revision=revision, upload_attachments=message.get("_uploadAttachments"),
                          image_previews=message.get("_imagePreviews"))
        dto["statistics"] = message.get("statistics")
        if message.get("fullMessageRef"):
            dto["fullMessageRef"] = {"method": "messages.get", "params": {"runtimeId": self.runtime_id,
                "threadId": params["threadId"], "segmentId": params["segmentId"], "messageId": message["id"],
                "ref": message["fullMessageRef"]["params"]["ref"]}}
        return dto

    def project_history(self, params, action):
        result = self.history(params, action)
        projection = {"view": result["view"], "omitThinking": result["omitThinking"]}
        projection["projectionId"] = hashlib.sha256(canonical(projection).encode()).hexdigest()[:16]
        messages = [result["message"]] if action == "message" else result["messages"]
        mappings = []
        items = [self.project(msg, params, projection, result["revisions"][msg["id"]], mappings) for msg in messages]
        if mappings:
            self.store.put_objects(self.runtime_id, mappings)
        pairs = [pair for mid, key in result.get("_inputKeys", {}).items() if (pair := evidence(mid, key))]
        self.input_triggers.remember(params["threadId"], params["segmentId"], pairs)
        if action == "message":
            return {"message": items[0]}
        return {"threadId": params["threadId"], "segmentId": params["segmentId"], "items": items,
            "segment": result["segment"], "olderCursor": result["olderCursor"], "newerCursor": result["newerCursor"],
            "snapshotId": result.get("snapshotId"), "projectionId": projection["projectionId"],
            "boundary": {"reachedUser": result["reachedUser"], "turnComplete": None},
            "bytesReturned": len(canonical(items).encode()), "limitReachedReason": "boundary_or_budget",
            "timings": result.get("timings")}

    def thread_usage_logs(self, params):
        thread_id = params["threadId"]
        thread, entry = self.thread(thread_id)
        segment_id = params.get("segmentId") or self.segment_id(thread_id, entry.get("sessionId"))
        if not segment_id:
            return {"threadId": thread_id, "segmentId": None, "logs": []}
        result = self.history({"threadId": thread_id, "segmentId": segment_id,
                               "limit": params.get("limit", 50)}, "usage")
        for row in result["logs"]:
            if native_run := row.pop("runId", None):
                run = self.store.lookup("run", self.runtime_id, native_run)
                if run is None:
                    binding = self.store.lookup("run_binding", self.runtime_id, native_run)
                    if binding:
                        run = self.store.get(binding["data"]["runId"], kind="run", runtime=self.runtime_id)
                if run and run["data"].get("threadId") == thread_id and run["data"].get("segmentId") == segment_id:
                    row["runId"] = run["id"]
                    boundary = run["data"].get("resultBoundary") or {}
                    row["isFinalAssistantMessage"] = (row["role"] == "assistant"
                        and boundary.get("candidateAssistantMessageId") == row["messageId"])
        return {"threadId": thread["id"], "segmentId": segment_id, "logs": result["logs"]}

    async def resource_chunk(self, identifier, cursor=None, *, offset=None, length=None, host_ws=False):
        self.require_history_reader()
        if self.host_binding and not host_ws:
            raise APIError("UNSUPPORTED", "Host-bound media is available only through the Chat resource RPC")
        row = self.store.get(identifier, kind="resource", runtime=self.runtime_id)
        params = {"threadId": row["data"]["threadId"], "segmentId": row["data"]["segmentId"],
                  "ref": row["data"]["reference"]["params"]["ref"]}
        if cursor:
            params["cursor"] = cursor
        if offset is not None:
            params["mediaOffset"] = offset
            params["mediaLength"] = length
        return await getattr(self, "media_workers", self.workers)(self.history, params, "media")

    @property
    def supports_transcripts(self):
        return self.history_reader is not None

    async def invoke_history(self, method, params):
        if method == "sessions.usage.logs":
            return await self.workers(self.thread_usage_logs, params)
        if method in ("messages.list", "messages.get"):
            return await self.workers(self.project_history, params, "history" if method == "messages.list" else "message")
        if method == "resources.get":
            row = self.store.get(params["resourceId"], kind="resource", runtime=self.runtime_id)
            await self.workers(self.thread, row["data"]["threadId"])
            if "offset" in params:
                chunk = await self.resource_chunk(row["id"], offset=params["offset"], length=params["length"], host_ws=True)
                return {key: chunk[key] for key in ("contentType", "totalBytes", "sha256", "offset", "encoding", "data") if key in chunk}
            reference = row["data"]["reference"]
            return {"resourceId": row["id"], "threadId": row["data"]["threadId"], "role": row["data"]["role"],
                "availability": "unknown", "bytes": reference.get("sizeBytes"),
                **{name: reference[name] for name in ("purpose", "fileName", "mimeType", "sizeBytes") if name in reference},
                **({"url": f"/v1/resources/{row['id']}?runtimeId={self.runtime_id}"} if not self.host_binding else {})}
        raise APIError("UNSUPPORTED_VERSION", "Unknown transcript operation")
