import assert from "node:assert/strict";
import test from "node:test";
import { recordedUsage } from "../agent_manage/adapters/dsh/v0_2_2_rc1/usage.mjs";

test("derives zero cache writes only when the native total proves it", () => {
  assert.deepEqual(
    recordedUsage({ inputTokens: 162, outputTokens: 318, cacheReadTokens: 3968, totalTokens: 4448 }),
    { input: 162, output: 318, cacheRead: 3968, cacheWrite: 0 },
  );
  assert.deepEqual(
    recordedUsage({ inputTokens: 162, outputTokens: 318, cacheReadTokens: 3968 }),
    { input: 162, output: 318, cacheRead: 3968 },
  );
  assert.deepEqual(
    recordedUsage({ inputTokens: 162, outputTokens: 318, cacheReadTokens: 3968, totalTokens: 4455 }),
    { input: 162, output: 318, cacheRead: 3968 },
  );
});

test("preserves explicit cache writes and unknown counters", () => {
  assert.deepEqual(
    recordedUsage({ inputTokens: 0, outputTokens: 1, cacheReadTokens: 0, cacheWriteTokens: 2 }),
    { input: 0, output: 1, cacheRead: 0, cacheWrite: 2 },
  );
  assert.deepEqual(recordedUsage({ outputTokens: 3 }), { output: 3 });
});
