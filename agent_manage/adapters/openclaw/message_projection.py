"""OpenClaw content -> v1 display blocks. Opaque reasoning signatures never leave the adapter."""
import hashlib
from ...core.store import canonical
from .message_fields import millis, preview_arguments
from .upload_message import project_upload_message


def message_dto(raw, *, thread_id, segment_id, projection, register_resource, revision=None, upload_attachments=None,
                image_previews=None):
    native_id = raw.get("id") or raw.get("__openclaw", {}).get("id")
    identifier = str(native_id or hashlib.sha256(canonical(raw).encode()).hexdigest())
    revision = revision or hashlib.sha256(canonical(raw).encode()).hexdigest()
    if upload_attachments is None:
        raw, upload_attachments = project_upload_message(raw)
    blocks = raw.get("content") or []
    if isinstance(blocks, str):
        blocks = [{"type": "text", "text": blocks}]
    content = []
    for index, block in enumerate(blocks):
        if isinstance(block, str):
            block = {"type": "text", "text": block}
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        common = {"blockId": f"{identifier}:{index}"}
        if kind in ("text", "thinking", "reasoning"):
            text = block.get("text") if kind == "text" else block.get("thinking", block.get("text", ""))
            if text and (kind == "text" or not projection["omitThinking"]):
                content.append({**common, "type": "text" if kind == "text" else "reasoning", "text": text})
        elif kind in ("toolCall", "tool_call", "tool_use", "functionCall"):
            content.append({**common, "type": "tool_call", "toolCallId": block.get("id"),
                "name": block.get("name"), "summary": block.get("summary") or preview_arguments(block.get("arguments", block.get("input"))),
                "status": block.get("status", "unknown")})
        elif kind in ("image", "image_url", "audio", "video"):
            content.append({**common, "type": "notice", "code": "MEDIA_REFERENCE", "text": "See message resources"})
        else:
            content.append({**common, "type": "notice", "code": "NATIVE_BLOCK", "text": str(kind or "unknown")})
    if raw.get("thinking") and not projection["omitThinking"]:
        content.append({"blockId": identifier + ":thinking", "type": "reasoning", "text": raw["thinking"]})
    if raw.get("role") in ("toolResult", "tool", "function"):
        content = [{"blockId": identifier + ":result", "type": "tool_result", "toolCallId": raw.get("toolCallId"),
                    "name": raw.get("toolName"), "summary": raw.get("toolSummary") or content,
                    "status": "failed" if raw.get("isError") is True else "completed" if raw.get("isError") is False else "unknown"}]
    for index, ref in enumerate(raw.get("mediaRefs", [])):
        resource_id = register_resource(ref)
        if isinstance(resource_id, str):
            block = {"blockId": identifier + ":" + resource_id, "type": "resource", "resourceId": resource_id,
                     **{field: ref[field] for field in ("purpose", "fileName", "mimeType", "sizeBytes") if field in ref}}
            if image_previews and (preview := image_previews.get(str(index))):
                preview_id = register_resource(preview)
                if isinstance(preview_id, str) and preview_id != resource_id:
                    block["previewResourceId"] = preview_id
            content.append(block)
        else:
            content.append({"blockId": identifier + ":media-pending:" + str(len(content)), "type": "notice",
                            "code": "MEDIA_PENDING_HISTORY", "text": "Media requires an authorized history reference"})
    result = {"id": identifier, "threadId": thread_id, "segmentId": segment_id,
              "role": "tool" if raw.get("role") in ("toolResult", "function") else raw.get("role", "system"),
              "timestamp": millis(raw.get("timestamp")), "revision": revision,
              "content": content, "projection": projection, "generationState": "unknown",
              "completeness": "reference" if raw.get("fullMessageRef") else "complete"}
    if raw.get("fullMessageRef"):
        result["fullMessageRef"] = raw["fullMessageRef"]
    if upload_attachments:
        result["attachments"] = upload_attachments
    return result
