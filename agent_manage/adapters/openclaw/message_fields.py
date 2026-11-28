"""Normalize OpenClaw message fields shared by live and stored projections."""
import json
import math
import re
from datetime import datetime, timezone


def millis(value):
    if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return int(parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp() * 1000)
        except ValueError:
            pass
    return None


def preview_arguments(arguments):
    if isinstance(arguments, str):
        try:
            # Some stored tool calls encode their arguments as JSON strings.
            arguments = json.loads(arguments)
        except ValueError:
            return {}
    if not isinstance(arguments, dict):
        return {}
    # Never summarize a code body by copying it; only show a bounded command/path.
    for key in ("command", "cmd", "path", "file_path", "filePath", "url", "query", "pattern"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            preview = re.sub(r"\s+", " ", value[:512]).strip()[:180]
            if preview:
                return {key: preview}
    return {}
