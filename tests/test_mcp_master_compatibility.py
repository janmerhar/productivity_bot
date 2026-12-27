import unittest

from contextlib import nullcontext
from unittest.mock import Mock, patch

from bson import ObjectId
from fastmcp.exceptions import ToolError

from mcp_tools.habits import _new_habit_document
from mcp_tools.pomodoro_jobs import _phase_data
from mcp_tools.reminder_jobs import _build_data
from mcp_tools.todo import _todo
from mcp_tools.todo_lists import _summary, remove_list_items


class MasterCompatibilityTests(unittest.TestCase):
    def test_clear_and_delete_list_check_model_revision(self):
        owner = ObjectId()
        parent = {"_id": ObjectId(), "name": "Work", "list_type": "custom", "scope": "personal", "user_id": owner}
        revision = _summary(parent, []).revision
        for delete in (False, True):
            with self.subTest(delete=delete):
                db = Mock()
                db.todo_lists.find_one.return_value = parent
                db.todos.find.return_value.sort.return_value = []
                db.todos.find_one.return_value = None
                db.todo_lists.delete_one.return_value.deleted_count = 1
                with patch("mcp_tools.todo_lists.guarded_lists", side_effect=lambda *args: nullcontext()):
                    with self.assertRaisesRegex(ToolError, "changed"):
                        remove_list_items(db, owner, str(parent["_id"]), "stale", True, delete=delete)
                    db.todo_lists.delete_one.assert_not_called()
                    count = remove_list_items(db, owner, str(parent["_id"]), revision, True, delete=delete)
                self.assertEqual(count, 0)
                self.assertEqual(db.todo_lists.delete_one.call_count, int(delete))

    def test_habit_and_pomodoro_documents_match_discord_storage(self):
        account = ObjectId()
        habit = _new_habit_document(owner_key=42, account_id=account, name="Read", description=None, request_id="one")
        self.assertEqual(habit["completitions"], [])
        self.assertEqual(habit["user_id"], 42)
        data = _phase_data(user_id=42, mode="focus", duration_minutes=25, streak=0, focus_duration=None, break_duration=None, auto_cycle=False)
        self.assertEqual(data["duration"], "25")
        self.assertNotIn("focus_duration", data)

    def test_reminder_data_and_notification_note(self):
        data = _build_data(42, "Test", "Details", ping_text=None, thumbnail_url=None, expires_at=None, notify=False)
        self.assertEqual(data["embed"], {"title": "Test", "description": "Details"})
        self.assertEqual(data["source"], "reminder")
        with self.assertRaises(ToolError):
            _build_data(42, "  ", None, ping_text=None, thumbnail_url=None, expires_at=None, notify=False)
        item = _todo({"_id": ObjectId(), "title": "Test"}, {"_id": ObjectId(), "name": "Personal"}, notification_note="Discord")
        self.assertEqual(item.model_dump()["notification_note"], "Discord")


if __name__ == "__main__":
    unittest.main()
