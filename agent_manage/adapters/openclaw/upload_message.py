"""Keep the native upload instructions out of display messages."""
import json
import re

from ...core.attachment_uploads import MAX_COUNT, relative_path
from ...core.errors import APIError
from ...core.store import canonical

NATIVE_ROOT = "/home/node/.openclaw/chat2-attachments"
BATCH_NAME = r"(\d{1,12})-(\d{1,10})-([a-f0-9]{32})"
HEADER = "[Chat2 user-uploaded files. Read the listed paths as needed for this request.]\n"
SEPARATOR = "\n\n" + HEADER
MANIFEST_PREFIX = '[{"path":"' + NATIVE_ROOT + "/"


def native_upload_message(text, files):
    return text + SEPARATOR + canonical(files)


def display_attachments(manifest):
    if len(manifest) > 256 * 1024:
        return []
    try:
        files = json.loads(manifest)
        if not isinstance(files, list) or not 1 <= len(files) <= MAX_COUNT:
            return []
        attachments = []
        for item in files:
            if not isinstance(item, dict) or set(item) != {"path", "relativePath"} or not isinstance(item["path"], str):
                return []
            name = "/".join(relative_path(item["relativePath"]))
            if not item["path"].startswith(NATIVE_ROOT + "/"):
                return []
            batch, _, path = item["path"][len(NATIVE_ROOT) + 1:].partition("/")
            if not re.fullmatch(BATCH_NAME, batch) or path != name:
                return []
            attachments.append({"relativePath": name})
        return attachments
    except (APIError, ValueError, RecursionError):
        return []


def split_upload_text(text):
    body, separator, manifest = text.rpartition(SEPARATOR)
    if not separator and text.startswith(HEADER):
        body, separator, manifest = "", HEADER, text[len(HEADER):]
    # Match the generated suffix even when the native history RPC clipped its
    # JSON. A literal copy of the heading alone is ordinary user text.
    if separator and manifest and (manifest.startswith(MANIFEST_PREFIX) or MANIFEST_PREFIX.startswith(manifest)):
        return body, display_attachments(manifest)
    return text, []


def project_upload_message(message):
    if message.get("role") != "user":
        return message, []
    content = message.get("content")
    if isinstance(content, str):
        text, attachments = split_upload_text(content)
        return ({**message, "content": text}, attachments) if text != content else (message, [])
    if not isinstance(content, list):
        return message, []
    blocks = [(index, block if isinstance(block, str) else block["text"])
              for index, block in enumerate(content) if isinstance(block, str)
              or isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)]
    if not blocks:
        return message, []
    joined = "".join(value for _, value in blocks)
    text, attachments = split_upload_text(joined)
    if text == joined:
        return message, []
    clean = content.copy()
    remaining = len(text)
    for index, value in blocks:
        visible = value[:remaining]
        clean[index] = visible if isinstance(content[index], str) else {**content[index], "text": visible}
        remaining -= len(visible)
    return {**message, "content": clean}, attachments
