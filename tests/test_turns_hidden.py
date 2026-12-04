"""Hidden messages (Messages.add(hide=True)) are skipped when history is grouped into turns,
and the messages around them keep their real history indices."""
import asyncio
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.turns import TurnCollector  # noqa: E402


class HiddenMessagesTest(unittest.TestCase):
    def group(self, history):
        return asyncio.run(TurnCollector().group_history(history))

    def test_hidden_user_message_makes_no_turn(self):
        turns = self.group([
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "user", "content": "context for the AI", "_metadata": {"hide": True}},
            {"role": "user", "content": "next"},
        ])
        self.assertEqual([t["role"] for t in turns], ["user", "assistant", "user"])
        self.assertEqual(turns[2]["first_message_index"], 3)
        self.assertEqual(turns[2]["messages"][0]["index"], 3)

    def test_hidden_assistant_message_left_out_of_its_turn(self):
        turns = self.group([
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "secret", "_metadata": {"hide": True}},
            {"role": "assistant", "content": "shown"},
        ])
        self.assertEqual(len(turns), 2)
        self.assertEqual([m["content"] for m in turns[1]["messages"]], ["shown"])
        self.assertEqual(turns[1]["first_message_index"], 2)
        self.assertEqual(turns[1]["last_message_index"], 2)


if __name__ == "__main__":
    unittest.main()
