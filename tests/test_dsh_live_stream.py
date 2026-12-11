"""DSH streaming must not flood a bounded browser subscription."""

import asyncio
import unittest

from agent_manage.adapters.dsh.v0_2_2_rc1.adapter import DshAdapter


class LiveStreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.adapter = object.__new__(DshAdapter)
        self.adapter.runtime_id = "runtime"
        self.adapter.idle_relay = False
        self.adapter.live = {
            "run": {
                "runId": "run", "threadId": "thread", "segmentId": "segment",
                "native": "native", "createdAt": 1, "text": "", "reasoning": "",
                "snapshotRevision": 0, "snapshotAt": None, "snapshotTask": None,
            }
        }
        self.events = []

        async def publish(runtime, thread, event):
            self.events.append(event)

        self.adapter.publish = publish
        self.adapter.dto = lambda thread, segment, row: row
        self.adapter.store = type(
            "Store", (), {"transition_run": lambda *args, **kwargs: kwargs}
        )()

    async def test_many_native_fragments_are_coalesced_and_final_text_is_flushed(self):
        for _ in range(1000):
            await self.adapter.event({"event": "text", "run": "run", "delta": "x"})
        snapshots = [e for e in self.events if e["type"] == "message.snapshot"]
        self.assertLess(len(snapshots), 10)
        await self.adapter.event({"event": "end", "run": "run", "status": "completed"})
        snapshots = [e for e in self.events if e["type"] == "message.snapshot"]
        self.assertEqual(snapshots[-1]["message"]["content"][0]["text"], "x" * 1000)
        self.assertEqual([e["type"] for e in self.events[-3:]],
                         ["message.snapshot", "run.updated", "sessions.changed"])
        count = len(self.events)
        await asyncio.sleep(.08)
        self.assertEqual(count, len(self.events))

    async def test_overflow_drops_pending_snapshots(self):
        await self.adapter.event({"event": "text", "run": "run", "delta": "a"})
        await self.adapter.event({"event": "text", "run": "run", "delta": "b"})
        await self.adapter.event({"event": "text", "run": "run", "delta": "x" * 65536})
        await asyncio.sleep(.08)
        self.assertEqual([e["type"] for e in self.events], ["message.snapshot", "resync_required"])
        await self.adapter.event({"event": "end", "run": "run", "status": "cancelled"})
        self.assertEqual(self.events[-2]["type"], "run.updated")

    async def test_lost_does_not_publish_pending_data(self):
        for delta in ("a", "b"):
            await self.adapter.event({"event": "text", "run": "run", "delta": delta})
        self.adapter.lost()
        await asyncio.sleep(.08)
        self.assertEqual(len(self.events), 1)

    async def test_overlapping_tools_correlate_failures_without_leaking_arguments(self):
        for ident, name in (("first", "web_fetch"), ("second", "exec")):
            await self.adapter.event({"event": "tool", "run": "run", "callId": ident,
                                      "name": name, "phase": "tool/call", "arguments": "private"})
        for ident, failed in (("second", False), ("first", True)):
            await self.adapter.event({"event": "tool", "run": "run", "callId": ident,
                                      "phase": "tool/result", "isError": failed, "result": "private"})
        self.assertEqual([(e["block"]["name"], e["block"]["status"], e["revision"]) for e in self.events],
                         [("web_fetch", "running", 1), ("exec", "running", 1),
                          ("exec", "completed", 2), ("web_fetch", "failed", 2)])
        self.assertNotIn("private", str(self.events))

    async def test_delayed_snapshot_reaches_browser_before_run_finishes(self):
        await self.adapter.event({"event": "reasoning", "run": "run", "delta": "thinking"})
        await self.adapter.event({"event": "text", "run": "run", "delta": "answer"})
        await asyncio.sleep(self.adapter.live_snapshot_interval * 2)
        snapshots = [e for e in self.events if e["type"] == "message.snapshot"]
        self.assertEqual(snapshots[-1]["message"]["content"][-1]["text"], "answer")
        await self.adapter.event({"event": "end", "run": "run", "status": "completed"})


if __name__ == "__main__":
    unittest.main()
