"""Context compression in grouped turns (core/turns.py): the message after a
SUMMARIZATION_CUTOFF is marked as the handoff summary on the display copy, so
the WebUI shows it as a collapsed step instead of reply text, and the stream's
"compressing" notice never becomes a segment.

Run:  venv\\Scripts\\python tests\\test_turns_summary.py
"""
import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.turns import TurnCollector  # noqa: E402

CUTOFF = {"_metadata": {"signal": "SUMMARIZATION_CUTOFF"}}


class SummaryTurnsTest(unittest.TestCase):
    def group(self, history):
        return asyncio.run(TurnCollector().group_history(history))

    def test_summary_before_a_message_is_marked_in_the_previous_turn(self):
        history = [
            {"role": "user", "content": "plan the trip"},
            {"role": "assistant", "content": "here is the plan"},
            dict(CUTOFF),
            {"role": "assistant", "content": "STATE: plan delivered"},
            {"role": "user", "content": "now the packing list"},
        ]
        turns = self.group(history)
        self.assertEqual([t["role"] for t in turns], ["user", "assistant", "user"])
        reply = turns[1]["messages"]
        self.assertNotIn("summary", reply[0].get("_metadata") or {})
        self.assertTrue(reply[2]["_metadata"]["summary"])
        self.assertEqual(reply[2]["index"], 3)
        # the stored history is not changed
        self.assertNotIn("_metadata", history[3])

    def test_summary_mid_reply_keeps_its_place_and_metadata(self):
        turns = self.group([
            {"role": "user", "content": "search"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "function": {"name": "web_search"}}]},
            {"role": "tool", "tool_call_id": "t1", "content": "results"},
            dict(CUTOFF),
            {"role": "assistant", "content": "STATE: searching", "_metadata": {"timestamp": "now"}},
            {"role": "assistant", "content": "the answer"},
        ])
        reply = turns[1]["messages"]
        summary = [m for m in reply if (m.get("_metadata") or {}).get("summary")]
        self.assertEqual([m["content"] for m in summary], ["STATE: searching"])
        self.assertEqual(summary[0]["_metadata"]["timestamp"], "now")
        self.assertNotIn("summary", reply[-1].get("_metadata") or {})

    def test_compressing_notice_is_not_a_segment(self):
        async def stream():
            yield {"type": "compressing", "content": "hi"}
            yield {"type": "summary", "content": "STATE"}
            yield {"type": "content", "content": "answer"}

        async def collect():
            return [p async for p in TurnCollector().group_stream(stream())]

        parts = asyncio.run(collect())
        segments = [p["content"]["type"] for p in parts if p["type"] == "turn"]
        self.assertEqual(segments, ["summary", "content"])
        summary = next(p["content"] for p in parts if p["type"] == "turn")
        self.assertEqual(summary["role"], "assistant")
        self.assertEqual(summary["content"], "STATE")


if __name__ == "__main__":
    unittest.main(verbosity=2)
