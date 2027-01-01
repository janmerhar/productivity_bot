from __future__ import annotations

import ast
import pathlib
import unittest

from slack_bot.buttons import BUTTON_EMOJI, button


class SlackButtonTests(unittest.TestCase):
    def test_known_label_renders_emoji_with_accessible_name(self) -> None:
        result = button("Complete", "complete_todo", "value", style="primary")
        self.assertEqual(
            result,
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "✅", "emoji": True},
                "accessibility_label": "Complete",
                "action_id": "complete_todo",
                "value": "value",
                "style": "primary",
            },
        )

    def test_unknown_label_falls_back_to_text(self) -> None:
        result = button("Future action", "future_action")
        self.assertEqual(
            result,
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Future action"},
                "action_id": "future_action",
            },
        )

    def test_every_static_slack_button_label_has_emoji(self) -> None:
        missing: set[str] = set()
        root = pathlib.Path(__file__).resolve().parents[1] / "slack_bot"
        for path in root.glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "_button"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and node.args[0].value not in BUTTON_EMOJI
                ):
                    missing.add(node.args[0].value)
        self.assertEqual(missing, set())


if __name__ == "__main__":
    unittest.main()
