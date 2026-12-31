import threading
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from bson import ObjectId
from todo_fixtures import create_test_db

from services import connected_todos as connected
from services import slack_discord_links as links
from services.todo_service import TodoValidationError, guarded_item_update


TEAM = "T1"
USER = "U1"
ACTOR = (TEAM, USER)
DISCORD = 101


def seed_list(db, owner=DISCORD, name="Personal", list_type="default"):
    return db.todo_lists.insert_one({
        "name": name,
        "name_key": name.lower(),
        "scope": "personal",
        "list_type": list_type,
        "user_id": owner,
        "guild_id": None,
        "channel_id": None,
    }).inserted_id


def seed_task(db, list_id, title, **fields):
    document = {
        "list_id": list_id,
        "title": title,
        "status": "todo",
        "revision": 0,
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "reminder": None,
        "remind_at": None,
        "slack_due_alert": None,
    }
    document.update(fields)
    return db.todos.insert_one(document).inserted_id


def activate(db, team=TEAM, user=USER, discord_id=DISCORD, list_id=None):
    if list_id is None:
        list_id = seed_list(db, discord_id)
    key, code = links.issue(db, team, user)
    assert links.claim(db, code, discord_id) is not None
    assert links.select_list(db, key, discord_id, list_id)
    assert links.approve(db, key, team, user)
    return key, list_id


class ConnectedTodoTests(unittest.TestCase):
    def setUp(self):
        self.db = create_test_db(self)
        links.ensure_link_indexes(self.db)

    def test_only_selected_list_and_parent_checks(self):
        selected = seed_list(self.db, name="Work", list_type="custom")
        other = seed_list(self.db, name="Other", list_type="custom")
        foreign = seed_list(self.db, owner=202, name="Foreign", list_type="custom")
        channel = self.db.todo_lists.insert_one({
            "name": "general", "scope": "channel", "list_type": "custom",
            "user_id": DISCORD, "guild_id": 1, "channel_id": 2,
        }).inserted_id
        task = seed_task(self.db, selected, "Prepare demo")
        for title, parent in (
            ("Other owned", other),
            ("Foreign", foreign),
            ("Channel", channel),
        ):
            seed_task(self.db, parent, title)

        key, _ = activate(self.db, list_id=selected)
        rows, more = connected.connected_page(self.db, ACTOR, key, 0)
        self.assertEqual([row["_id"] for row in rows], [task])
        self.assertEqual([row["title"] for row in rows], ["Prepare demo"])
        self.assertFalse(more)
        self.assertLessEqual(
            set(rows[0]), {"_id", "title", "status", "revision", "can_complete"}
        )
        self.assertTrue(rows[0]["can_complete"])

        with self.assertRaises(TodoValidationError):
            connected.connected_page(self.db, ("T2", USER), key, 0)

        pending_key, pending_code = links.issue(self.db, "T3", "U3")
        links.claim(self.db, pending_code, 303)
        links.select_list(self.db, pending_key, 303, seed_list(self.db, 303))
        with self.assertRaises(TodoValidationError):
            connected.connected_page(self.db, ("T3", "U3"), pending_key, 0)

        self.db.todo_lists.update_one({"_id": selected}, {"$set": {"user_id": 999}})
        with self.assertRaises(TodoValidationError):
            connected.connected_page(self.db, ACTOR, key, 0)
        self.db.todo_lists.delete_one({"_id": selected})
        with self.assertRaises(TodoValidationError):
            connected.connected_page(self.db, ACTOR, key, 0)

    def test_pagination_bounds_and_recheck(self):
        key, selected = activate(self.db)
        tasks = [
            seed_task(
                self.db, selected, f"Task {index}",
                created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=index),
            )
            for index in range(12)
        ]
        first, more = connected.connected_page(self.db, ACTOR, key, 0)
        second, more_second = connected.connected_page(self.db, ACTOR, key, 1)
        empty, more_empty = connected.connected_page(self.db, ACTOR, key, 2)
        self.assertEqual([row["_id"] for row in first], list(reversed(tasks[2:])))
        self.assertEqual([row["_id"] for row in second], list(reversed(tasks[:2])))
        self.assertTrue(more)
        self.assertFalse(more_second)
        self.assertEqual(empty, [])
        self.assertFalse(more_empty)
        for bad_page in (-1, True, 10_001, "0", 0.0):
            with self.subTest(page=bad_page), self.assertRaises(TodoValidationError):
                connected.connected_page(self.db, ACTOR, key, bad_page)

        real_link_for = connected.link_for
        calls = []

        def revoke_after_lookup(db, team, user):
            calls.append(1)
            return real_link_for(db, team, user) if len(calls) == 1 else None

        with patch.object(connected, "link_for", side_effect=revoke_after_lookup):
            with self.assertRaises(TodoValidationError):
                connected.connected_page(self.db, ACTOR, key, 0)

    def test_completed_items_visible_and_same_list_relink_invalidates_old_key(self):
        selected = seed_list(self.db, name="Work", list_type="custom")
        task = seed_task(
            self.db, selected, "Done item", status="done", revision=3,
            completed_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        key, _ = activate(self.db, list_id=selected)
        rows, _ = connected.connected_page(self.db, ACTOR, key, 0)
        self.assertEqual(rows[0]["status"], "done")
        self.assertFalse(rows[0]["can_complete"])

        self.assertTrue(links.disconnect(self.db, key, slack=ACTOR))
        new_key, _ = activate(self.db, list_id=selected)
        with self.assertRaises(TodoValidationError):
            connected.connected_page(self.db, ACTOR, key, 0)
        rows, _ = connected.connected_page(self.db, ACTOR, new_key, 0)
        self.assertEqual(rows[0]["_id"], task)

    def test_capture_retry_conflict_and_no_delivery_side_effects(self):
        key, selected = activate(self.db)
        first = connected.add_connected(
            self.db, ACTOR, key, "V123", "  Prepare demo  "
        )
        self.assertEqual(
            connected.add_connected(self.db, ACTOR, key, "V123", "Prepare demo"),
            first,
        )
        task = self.db.todos.find_one({"_id": first})
        self.assertEqual(task["list_id"], selected)
        self.assertEqual(task["title"], "Prepare demo")
        self.assertIsNone(task["body"])
        self.assertIsNone(task["due_at"])
        self.assertIsNone(task["remind_at"])
        self.assertIsNone(task.get("reminder"))
        self.assertEqual(task["created_by_user_id"], DISCORD)
        self.assertIsInstance(task["created_by_user_id"], int)
        self.assertEqual(self.db.todos.count_documents({"request_id": {"$exists": True}}), 1)
        self.assertEqual(self.db.slack_jobs.count_documents({}), 0)
        self.assertEqual(self.db.tasks.count_documents({}), 0)

        with self.assertRaises(TodoValidationError):
            connected.add_connected(self.db, ACTOR, key, "V123", "Different title")
        second = connected.add_connected(
            self.db, ACTOR, key, "V124", "Prepare demo"
        )
        self.assertNotEqual(second, first)

        self.assertTrue(connected.complete_connected(self.db, ACTOR, key, first, 0))
        self.assertEqual(
            connected.add_connected(self.db, ACTOR, key, "V123", "Prepare demo"),
            first,
        )
        self.assertEqual(self.db.todos.count_documents({}), 2)

        other = seed_list(self.db, name="Moved here", list_type="custom")
        self.db.todos.update_one(
            {"_id": second}, {"$set": {"list_id": other}, "$inc": {"revision": 1}}
        )
        with self.assertRaises(TodoValidationError):
            connected.add_connected(
                self.db, ACTOR, key, "V124", "Prepare demo"
            )
        self.assertEqual(self.db.todos.count_documents({}), 2)

        for bad_title in ("", "   ", "line one\nline two", "x" * 101):
            with self.subTest(title=bad_title), self.assertRaises(TodoValidationError):
                connected.add_connected(self.db, ACTOR, key, "V-BAD", bad_title)
        with self.assertRaises(TodoValidationError):
            connected.add_connected(self.db, ACTOR, key, "", "Title")

    def test_concurrent_duplicate_capture_creates_one_task(self):
        key, selected = activate(self.db)
        barrier = threading.Barrier(3)
        results = []

        def capture():
            barrier.wait()
            try:
                results.append(
                    connected.add_connected(
                        self.db, ACTOR, key, "V-CONCURRENT", "Once"
                    )
                )
            except TodoValidationError as exc:
                results.append(exc)

        threads = [threading.Thread(target=capture) for _ in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()
        self.assertEqual(len(results), 2)
        saved = [result for result in results if isinstance(result, ObjectId)]
        self.assertEqual(len(saved), 1)
        self.assertEqual(
            connected.add_connected(
                self.db, ACTOR, key, "V-CONCURRENT", "Once"
            ),
            saved[0],
        )
        self.assertEqual(
            self.db.todos.count_documents({"list_id": selected}), 1
        )

    def test_disconnect_blocks_stale_capture_and_todo_guard_retry_reauthorizes(self):
        key, selected = activate(self.db)
        parent = self.db.todo_lists.find_one({"_id": selected})
        original_parent = connected.connected_parent
        calls = []

        def disconnect_between_resolution_and_guard(db, actor, key_value):
            calls.append(1)
            result = original_parent(db, actor, key_value)
            if len(calls) == 1:
                assert links.disconnect(db, key_value, discord_id=DISCORD)
            return result

        with patch.object(connected, "connected_parent", side_effect=disconnect_between_resolution_and_guard):
            with self.assertRaises(TodoValidationError):
                connected.add_connected(self.db, ACTOR, key, "V-RACE", "Stale")
        self.assertEqual(self.db.todos.count_documents({}), 0)

        key2, selected2 = activate(self.db)
        task = seed_task(self.db, selected2, "Retry me")
        parent = self.db.todo_lists.find_one({"_id": selected2})
        snapshot = self.db.todos.find_one({"_id": task})
        self.db.todos.update_one({"_id": task}, {"$inc": {"revision": 1}})
        checks = []

        def authorize(current):
            checks.append(current["_id"])

        updated = guarded_item_update(
            self.db,
            {"_id": task},
            {"$set": {"status": "in_progress"}},
            item=snapshot,
            parent=parent,
            authorize_parent=authorize,
        )
        self.assertIsNotNone(updated)
        self.assertEqual(checks, [selected2, selected2])

    def test_completion_scope_reminders_and_delivery_records(self):
        selected = seed_list(self.db, name="Work", list_type="custom")
        other = seed_list(self.db, name="Other", list_type="custom")
        key, _ = activate(self.db, list_id=selected)
        eligible = seed_task(self.db, selected, "Eligible")
        in_progress = seed_task(self.db, selected, "In progress", status="in_progress")
        done = seed_task(self.db, selected, "Done", status="done", revision=2)
        another_owned = seed_task(self.db, other, "Other list")
        reminder_task = seed_task(
            self.db, selected, "Reminder",
            reminder={"state": "pending", "next_attempt_at": datetime.now(UTC)},
        )
        remind_at_task = seed_task(
            self.db, selected, "Remind at",
            remind_at=datetime.now(UTC) + timedelta(hours=1),
        )
        alert_task = seed_task(
            self.db, selected, "Alert",
            slack_due_alert={"enabled": True, "due_at": datetime.now(UTC)},
        )
        reminder_array = seed_task(self.db, selected, "Reminder array", reminder=[])
        malformed_revision = seed_task(self.db, selected, "Bad revision", revision="0")
        missing_revision = self.db.todos.insert_one({
            "list_id": selected, "title": "No revision", "status": "todo",
            "reminder": None, "remind_at": None, "slack_due_alert": None,
        }).inserted_id

        rows, _ = connected.connected_page(self.db, ACTOR, key, 0)
        flagged = {row["_id"]: row["can_complete"] for row in rows}
        self.assertEqual(len(rows), 9)
        self.assertTrue(flagged[eligible])
        self.assertTrue(flagged[in_progress])
        self.assertFalse(flagged[done])
        self.assertFalse(flagged[reminder_task])
        self.assertFalse(flagged[remind_at_task])
        self.assertFalse(flagged[alert_task])
        self.assertFalse(flagged[reminder_array])
        self.assertFalse(flagged[malformed_revision])
        self.assertFalse(flagged[missing_revision])

        for target in (
            another_owned, reminder_task, remind_at_task, alert_task,
            reminder_array, malformed_revision, missing_revision,
        ):
            with self.subTest(target=target), self.assertRaises(TodoValidationError):
                connected.complete_connected(self.db, ACTOR, key, target, 0)
        with self.assertRaises(TodoValidationError):
            connected.complete_connected(self.db, ACTOR, key, eligible, 1)
        with self.assertRaises(TodoValidationError):
            connected.complete_connected(self.db, ACTOR, key, eligible, True)
        with self.assertRaises(TodoValidationError):
            connected.complete_connected(self.db, ACTOR, key, str(eligible), 0)

        # A delivery field added after rendering, without a revision bump, blocks completion.
        race_task = seed_task(self.db, selected, "Late alert")
        self.db.todos.update_one(
            {"_id": race_task}, {"$set": {"slack_due_alert": {"enabled": True}}}
        )
        with self.assertRaises(TodoValidationError):
            connected.complete_connected(self.db, ACTOR, key, race_task, 0)

        jobs_before = self.db.slack_jobs.count_documents({})
        tasks_before = self.db.tasks.count_documents({})
        before = datetime.now(UTC)
        self.assertTrue(
            connected.complete_connected(self.db, ACTOR, key, eligible, 0)
        )
        completed = self.db.todos.find_one({"_id": eligible})
        self.assertEqual(completed["status"], "done")
        self.assertEqual(completed["revision"], 1)
        self.assertIsInstance(completed["completed_at"], datetime)
        updated_at = completed["updated_at"]
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=UTC)
        self.assertGreaterEqual(updated_at, before)
        with self.assertRaises(TodoValidationError):
            connected.complete_connected(self.db, ACTOR, key, eligible, 0)
        self.assertEqual(self.db.slack_jobs.count_documents({}), jobs_before)
        self.assertEqual(self.db.tasks.count_documents({}), tasks_before)

    def test_active_disconnect_orders_against_completion(self):
        selected = seed_list(self.db, name="Work", list_type="custom")
        key, _ = activate(self.db, list_id=selected)
        task = seed_task(self.db, selected, "Race")
        original_parent = connected.connected_parent
        calls = []

        def disconnect_before_write(db, actor, key_value):
            calls.append(1)
            result = original_parent(db, actor, key_value)
            if len(calls) == 1:
                assert links.disconnect(db, key_value, discord_id=DISCORD)
            return result

        with patch.object(connected, "connected_parent", side_effect=disconnect_before_write):
            with self.assertRaises(TodoValidationError):
                connected.complete_connected(self.db, ACTOR, key, task, 0)
        self.assertEqual(self.db.todos.find_one({"_id": task})["status"], "todo")


if __name__ == "__main__":
    unittest.main()
