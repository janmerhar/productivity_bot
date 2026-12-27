import unittest
from datetime import UTC, datetime

from bson import ObjectId
from pydantic import ValidationError

from schemas.todo_lists import TodoListCreate
from schemas.todos import TodoCreate


NOW = datetime(2027, 1, 15, 10, 0, tzinfo=UTC)
DISCORD_ID = 123456789012345678


class TodoCreateTests(unittest.TestCase):
    def todo_values(self, **overrides):
        values = {
            "list_id": ObjectId(),
            "request_id": "request-1",
            "title": "Renew card",
            "title_key": "renew card",
            "body": "At the bank",
            "due_at": datetime(2027, 1, 16, 9, 0, tzinfo=UTC),
            "remind_at": datetime(2027, 1, 16, 8, 30, tzinfo=UTC),
            "created_at": NOW,
            "updated_at": NOW,
            "created_by_user_id": ObjectId(),
            "account_id": ObjectId(),
            "reminder": {"remind_before_minutes": 30, "remind_at": datetime(2027, 1, 16, 8, 30, tzinfo=UTC)},
        }
        values.update(overrides)
        return values

    def test_mcp_create_shape_keeps_types_and_defaults(self):
        model = TodoCreate.model_validate(self.todo_values())
        initial = model.model_dump(
            exclude={"list_id", "request_id", "title", "body", "due_at", "remind_at", "account_id", "reminder"}
        )

        self.assertEqual(
            sorted(initial),
            ["assignee_id", "completed_at", "created_at", "created_by_user_id", "revision", "status",
             "title_key", "updated_at"],
        )
        self.assertEqual(initial["status"], "todo")
        self.assertIsNone(initial["assignee_id"])
        self.assertIsNone(initial["completed_at"])
        self.assertEqual(initial["revision"], 0)
        self.assertEqual(initial["created_at"], NOW)
        self.assertIsInstance(model.list_id, ObjectId)
        self.assertIsInstance(model.created_by_user_id, ObjectId)
        self.assertIsInstance(model.reminder["remind_at"], datetime)

    def test_discord_creator_stays_an_int(self):
        model = TodoCreate.model_validate(self.todo_values(created_by_user_id=DISCORD_ID, account_id=None))
        document = model.model_dump()

        self.assertEqual(document["created_by_user_id"], DISCORD_ID)
        self.assertIsInstance(document["created_by_user_id"], int)
        self.assertIsNone(document["account_id"])

    def test_lowercase_key_can_expand_at_title_limit(self):
        title = "\u0130" + "x" * 99
        model = TodoCreate.model_validate(self.todo_values(title=title, title_key=title.lower()))

        self.assertEqual(model.title, title)
        self.assertEqual(model.title_key, title.lower())
        self.assertGreater(len(model.title_key), 100)

    def test_unknown_field_is_rejected(self):
        with self.assertRaises(ValidationError) as caught:
            TodoCreate.model_validate(self.todo_values(stauts="done"))

        self.assertEqual(caught.exception.errors()[0]["type"], "extra_forbidden")
        self.assertEqual(caught.exception.errors()[0]["loc"], ("stauts",))

    def test_invalid_values_are_rejected(self):
        cases = {
            "status": {"status": "finished"},
            "empty title": {"title": ""},
            "long title": {"title": "x" * 101},
            "missing list": {"list_id": None},
        }
        for name, change in cases.items():
            with self.subTest(name=name), self.assertRaises(ValidationError):
                TodoCreate.model_validate(self.todo_values(**change))


class TodoListCreateTests(unittest.TestCase):
    def test_lowercase_key_can_expand_at_name_limit(self):
        name = "\u0130" + "x" * 79
        model = TodoListCreate(name=name, name_key=name.lower(), scope="personal", user_id=DISCORD_ID)

        self.assertEqual(model.name, name)
        self.assertEqual(model.name_key, name.lower())
        self.assertGreater(len(model.name_key), 80)

    def test_personal_list_for_discord_user_writes_all_fields(self):
        account = ObjectId()
        fields = TodoListCreate(
            name="Personal", name_key="personal", list_type="default", scope="personal",
            user_id=DISCORD_ID, account_id=account, guild_id=None, channel_id=None, created_at=NOW,
        ).model_dump(exclude_unset=True)

        self.assertEqual(fields, {
            "name": "Personal", "name_key": "personal", "list_type": "default", "scope": "personal",
            "user_id": DISCORD_ID, "account_id": account, "guild_id": None, "channel_id": None,
            "created_at": NOW,
        })

    def test_personal_list_for_account_writes_only_given_fields(self):
        account = ObjectId()
        fields = TodoListCreate(
            name="Personal", name_key="personal", user_id=account, scope="personal", account_id=account,
        ).model_dump(exclude_unset=True)

        self.assertEqual(fields, {
            "name": "Personal", "name_key": "personal", "user_id": account, "scope": "personal",
            "account_id": account,
        })

    def test_custom_list_from_save_list_keeps_shape(self):
        account = ObjectId()
        document = TodoListCreate(
            name="Work", name_key="work", scope="personal", user_id=account,
            list_type="custom", account_id=account, created_at=NOW,
        ).model_dump()

        self.assertEqual(document, {
            "name": "Work", "name_key": "work", "scope": "personal", "user_id": account,
            "list_type": "custom", "guild_id": None, "channel_id": None, "account_id": account,
            "created_at": NOW,
        })

    def test_invalid_values_are_rejected(self):
        valid = {"name": "Work", "name_key": "work", "scope": "personal", "user_id": ObjectId()}
        cases = {
            "unknown field": {**valid, "color": "red"},
            "scope": {**valid, "scope": "guild"},
            "long name": {**valid, "name": "x" * 81},
            "missing user": {**valid, "user_id": None},
        }
        for name, values in cases.items():
            with self.subTest(name=name), self.assertRaises(ValidationError):
                TodoListCreate.model_validate(values)


if __name__ == "__main__":
    unittest.main()
