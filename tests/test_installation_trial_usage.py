import unittest

from scripts.installation_trial_usage import Usage


class TrialUsageTests(unittest.TestCase):
    def test_fragmented_sse_and_repeated_usage_are_one_request(self):
        raw = b'data: {"usage":{"prompt_tokens":100,"completion_tokens":4,"total_tokens":104,"prompt_tokens_details":{"cached_tokens":0}}}\r\n'
        meter = Usage()
        for byte in raw * 2 + b"data: [DONE]\n":
            meter.feed(bytes([byte]))
        self.assertEqual(meter.counts, {"input": 100, "output": 4, "total": 104, "cacheHit": 0})

    def test_missing_usage_is_unknown_and_output_text_is_not_logged(self):
        meter = Usage()
        meter.feed(b'data: {"choices":[{"delta":{"content":"private"}}]}\n')
        meter.record(b'{"usage":{"prompt_cache_hit_tokens":25,"prompt_cache_miss_tokens":3,"cost":"0"}}')
        self.assertEqual(meter.counts, {"cacheHit": 25, "cacheMiss": 3})
