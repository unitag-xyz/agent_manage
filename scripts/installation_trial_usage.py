"""Read numeric usage only. One instance per upstream HTTP attempt, never per SSE frame."""

import json


class Usage:
    def __init__(self):
        self.pending = b""
        self.dropping = False
        self.counts = {}

    def record(self, raw):
        try:
            usage = json.loads(raw).get("usage")
        except (ValueError, AttributeError, UnicodeError):
            return
        if not isinstance(usage, dict):
            return
        details = usage.get("prompt_tokens_details")
        hit = usage.get("prompt_cache_hit_tokens")
        if hit is None and isinstance(details, dict):
            hit = details.get("cached_tokens")
        for key, value in (("input", usage.get("prompt_tokens")), ("output", usage.get("completion_tokens")),
                           ("total", usage.get("total_tokens")), ("cacheHit", hit),
                           ("cacheMiss", usage.get("prompt_cache_miss_tokens"))):
            if type(value) is int and value >= 0:
                self.counts[key] = value

    def feed(self, chunk):
        parts = chunk.split(b"\n")
        for i, part in enumerate(parts):
            if len(self.pending) + len(part) > 1024 * 1024:
                self.dropping = True
            if not self.dropping:
                self.pending += part
            if i < len(parts) - 1:
                if not self.dropping and self.pending.startswith(b"data:"):
                    self.record(self.pending[5:].strip())
                self.pending, self.dropping = b"", False
