import unittest
from datetime import UTC, datetime

from fastmcp import Client
from todo_fixtures import create_test_db, test_auth

from mcp_server import create_server
from mcp_tools.auth import Identity


DISCORD_ID = 123456789012345678


class InitialOperationLinkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = create_test_db(self)
        self.identity = Identity("https://tenant.example/", f"oauth2|discord|{DISCORD_ID}", True, DISCORD_ID)

    def server(self):
        return create_server(self.db, lambda: self.identity, auth=test_auth())

    async def test_first_todo_read_links_discord_personal_tasks(self):
        parent = self.db.todo_lists.insert_one({
            "name": "Personal", "name_key": "personal", "scope": "personal",
            "list_type": "default", "user_id": DISCORD_ID, "guild_id": None, "channel_id": None,
            "created_at": datetime.now(UTC),
        }).inserted_id
        task = self.db.todos.insert_one({
            "list_id": parent, "title": "From Discord", "status": "todo",
            "created_by_user_id": DISCORD_ID, "created_at": datetime.now(UTC),
        }).inserted_id
        async with Client(self.server()) as client:
            page = (await client.call_tool("list_todos")).structured_content
        self.assertEqual([item["id"] for item in page["items"]], [str(task)])
        record = self.db.identities.find_one({"discord_user_id": DISCORD_ID})
        self.assertEqual(record["discord_link_state"], "active")

    async def test_first_reminder_and_pomodoro_reads_link_account(self):
        async with Client(self.server()) as client:
            self.assertEqual(
                (await client.call_tool("list_reminders")).structured_content,
                {"items": [], "has_more": False},
            )
            self.assertEqual((await client.call_tool("get_pomodoro")).structured_content, {"state": "empty"})
        record = self.db.identities.find_one({"discord_user_id": DISCORD_ID})
        self.assertEqual(record["discord_link_state"], "active")

    async def test_pairing_keeps_owner_resolution_and_unrelated_mcp_slack_data(self):
        from services import connected_todos as connected
        from services import slack_discord_links as links
        from services.todo_service import (
            account_id,
            create_in_list,
            default_personal_list,
            list_personal,
        )

        links.ensure_link_indexes(self.db)
        selected = self.db.todo_lists.insert_one({
            "name": "Work", "name_key": "work", "scope": "personal",
            "list_type": "custom", "user_id": DISCORD_ID,
            "guild_id": None, "channel_id": None,
        }).inserted_id
        standalone_account = account_id(
            self.db, "local", "standalone", create=True
        )
        standalone_parent = default_personal_list(
            self.db, standalone_account, create=True
        )
        standalone_task, _ = create_in_list(
            self.db, standalone_parent, "standalone-request",
            "Standalone task", None, None,
        )
        slack_account = account_id(self.db, "slack", "T1:U1", create=True)
        slack_parent = default_personal_list(self.db, slack_account, create=True)
        slack_task, _ = create_in_list(
            self.db, slack_parent, "slack-request", "Slack task", None, None,
        )
        identities_before = self.db.identities.count_documents({})

        key, code = links.issue(self.db, "T1", "U1")
        self.assertIsNotNone(links.claim(self.db, code, DISCORD_ID))
        self.assertTrue(links.select_list(self.db, key, DISCORD_ID, selected))
        self.assertTrue(links.approve(self.db, key, "T1", "U1"))
        self.assertEqual(self.db.identities.count_documents({}), identities_before)

        task_id = connected.add_connected(
            self.db, ("T1", "U1"), key, "V-PAIR", "Prepare demo"
        )
        async with Client(self.server()) as client:
            linked_page = (
                await client.call_tool("list_todos")
            ).structured_content
        self.assertEqual(
            [item["title"] for item in linked_page["items"]],
            ["Prepare demo"],
        )
        self.assertEqual(linked_page["items"][0]["id"], str(task_id))
        record = self.db.identities.find_one(
            {"discord_user_id": DISCORD_ID}
        )
        self.assertIsNotNone(record)
        resolved_before = record["account_id"]

        # Relinking after the first MCP login preserves the same Discord owner.
        self.assertTrue(
            links.disconnect(self.db, key, discord_id=DISCORD_ID)
        )
        relinked, relink_code = links.issue(self.db, "T1", "U1")
        links.claim(self.db, relink_code, DISCORD_ID)
        links.select_list(self.db, relinked, DISCORD_ID, selected)
        self.assertTrue(links.approve(self.db, relinked, "T1", "U1"))
        connected.add_connected(
            self.db, ("T1", "U1"), relinked, "V-AFTER", "After login"
        )
        async with Client(self.server()) as client:
            after_login = (
                await client.call_tool("list_todos")
            ).structured_content
        self.assertEqual(
            {item["title"] for item in after_login["items"]},
            {"Prepare demo", "After login"},
        )
        self.assertEqual(
            self.db.identities.find_one(
                {"discord_user_id": DISCORD_ID}
            )["account_id"],
            resolved_before,
        )

        local_server = create_server(
            self.db,
            lambda: Identity("local", "standalone", True),
            auth=test_auth(),
        )
        async with Client(local_server) as client:
            local_page = (
                await client.call_tool("list_todos")
            ).structured_content
        self.assertEqual(
            [item["id"] for item in local_page["items"]],
            [str(standalone_task["_id"])],
        )
        self.assertEqual(
            [row[0]["_id"] for row in list_personal(self.db, slack_account)],
            [slack_task["_id"]],
        )

class LinkedReminderDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from datetime import timedelta
        import os
        from unittest.mock import patch
        from cryptography.fernet import Fernet
        from mcp_tools.account import todo_account
        from services.todo_service import account_id
        from fastmcp.exceptions import ToolError

        self.ToolError = ToolError
        self.timedelta = timedelta
        self.Fernet = Fernet
        self.patch = patch
        self.os = os
        self.account_id = account_id
        self.db = create_test_db(self)
        self.identity = Identity("https://tenant.example/", f"oauth2|discord|{DISCORD_ID}", True, DISCORD_ID)

    async def asyncSetUp(self):
        self.client = await self.enterAsyncContext(Client(self.server()))

    def server(self):
        return create_server(self.db, lambda: self.identity, auth=test_auth())

    def monitor(self):
        key = self.Fernet.generate_key()
        self.enterContext(self.patch.dict(self.os.environ, MCP_WEBHOOK_KEY=key.decode()))
        now = datetime.now(UTC)
        account = self.account_id(self.db, self.identity.issuer, self.identity.subject, create=False)
        self.db.mcp_subscriptions.insert_one({
            "_id": account, "issuer": self.identity.issuer, "subject": self.identity.subject,
            "subscription_id": "sub1", "generation": "generation1", "discord_user_id": DISCORD_ID,
            "verified_at": now, "expires_at": now + self.timedelta(hours=1),
            "delivery": self.Fernet(key).encrypt(b'{"url":"https://receiver.example/hook","secret":"fake"}'),
        })

    async def tool(self, method, **args):
        return (await self.client.call_tool(method, args)).structured_content

    def due(self):
        return (datetime.now(UTC) + self.timedelta(minutes=10)).isoformat()

    async def test_linked_auto_without_monitoring_uses_discord_and_returns_note(self):
        await self.tool("list_todos")
        task = await self.tool("create_todo", title="Dummy", request_id="r1",
                               due_at=self.due(), reminder_delivery="auto")
        self.assertEqual(task["reminder_delivery"], "auto")
        self.assertIn("Discord", task["notification_note"])
        self.assertIn("todo reminder monitoring", task["notification_note"])
        self.assertIn("?", task["notification_note"])
        stored = self.db.todos.find_one({"_id": __import__("bson").ObjectId(task["id"])})
        self.assertEqual(stored["reminder"]["state"], "discord_dm")
        self.assertEqual(self.db.tasks.count_documents({"type": "todo", "data.task_id": task["id"], "last_run": None}), 1)

        again = await self.tool("update_todo", todo_id=task["id"], reminder_delivery="auto")
        self.assertEqual(again, task)
        self.assertEqual(self.db.todos.find_one({"_id": stored["_id"]})["reminder"]["state"], "discord_dm")

        with self.assertRaisesRegex(self.ToolError, "not monitoring todo reminders"):
            await self.tool("update_todo", todo_id=task["id"], reminder_delivery="chatgpt")
        self.assertEqual(self.db.todos.find_one({"_id": stored["_id"]})["reminder"]["state"], "discord_dm")
        self.assertEqual(self.db.tasks.count_documents({"type": "todo", "data.task_id": task["id"], "last_run": None}), 1)

    async def test_linked_switch_to_chatgpt_after_monitoring(self):
        await self.tool("list_todos")
        task = await self.tool("create_todo", title="Switch me", request_id="r2",
                               due_at=self.due(), reminder_delivery="auto")
        self.monitor()
        switched = await self.tool("update_todo", todo_id=task["id"], reminder_delivery="chatgpt")
        self.assertNotIn("notification_note", switched)
        self.assertEqual(switched["remind_at"], task["remind_at"])
        self.assertEqual(switched["reminder_delivery"], "chatgpt")
        stored = self.db.todos.find_one({"_id": __import__("bson").ObjectId(task["id"])})
        self.assertEqual(stored["reminder"]["state"], "pending")
        self.assertEqual(stored["reminder"]["reminder_delivery"], "chatgpt")
        self.assertEqual(stored["reminder"]["discord_user_id"], DISCORD_ID)
        self.assertEqual(stored["reminder"]["account_id"], stored["reminder"]["account_id"])
        self.assertEqual(self.db.tasks.count_documents({"type": "todo", "data.task_id": task["id"]}), 0)

        from mcp_tools.reminders import deliver_due
        sent = []
        due = datetime.fromisoformat(switched["due_at"]) + self.timedelta(seconds=1)

        def fake_send(subscription, event):
            sent.append((subscription["_id"], event))
            return 200

        self.assertEqual(deliver_due(self.db, due, fake_send, accounts_db=self.db), 1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1]["name"], "todo.due")
        self.assertEqual(sent[0][1]["data"]["todo_id"], task["id"])
        self.assertEqual(
            self.db.todos.find_one({"_id": stored["_id"]})["reminder"]["state"], "accepted"
        )

        back = await self.tool("update_todo", todo_id=task["id"], reminder_delivery="dm_me")
        self.assertIn("Discord", back["notification_note"])
        self.assertEqual(back["remind_at"], task["remind_at"])
        stored = self.db.todos.find_one({"_id": stored["_id"]})
        self.assertEqual(stored["reminder"]["state"], "discord_dm")
        self.assertEqual(self.db.tasks.count_documents({"type": "todo", "data.task_id": task["id"], "last_run": None}), 1)

    async def test_linked_auto_uses_chatgpt_and_retry_keeps_original_route(self):
        await self.tool("list_todos")
        self.monitor()
        args = dict(title="Here", request_id="r3", due_at=self.due(), reminder_delivery="auto")
        task = await self.tool("create_todo", **args)
        self.assertEqual(task["reminder_delivery"], "chatgpt")
        self.assertEqual(task["remind_at"], task["due_at"])
        self.assertNotIn("notification_note", task)
        stored = self.db.todos.find_one({"request_id": "r3"})
        self.assertEqual(stored["reminder"]["state"], "pending")
        self.assertEqual(stored["reminder"]["discord_user_id"], DISCORD_ID)
        self.assertEqual(stored["reminder"]["subscription_id"], "sub1")
        explicit = await self.tool("create_todo", title="Explicit", request_id="r4",
                                   due_at=self.due(), reminder_delivery="chatgpt")
        self.assertNotIn("notification_note", explicit)
        stored = self.db.todos.find_one({"_id": __import__("bson").ObjectId(explicit["id"])})
        self.assertEqual(stored["reminder"]["state"], "pending")
        self.assertEqual(stored["reminder"]["reminder_delivery"], "chatgpt")
        self.db.mcp_subscriptions.delete_many({})
        self.assertEqual(await self.tool("create_todo", **args), task)
        self.assertEqual(self.db.tasks.count_documents({"type": "todo"}), 0)

    async def test_linked_omitted_delivery_uses_chatgpt_for_create_and_update(self):
        await self.tool("list_todos")
        self.monitor()
        created = await self.tool(
            "create_todo", title="Omitted", request_id="r5",
            due_at=self.due(), remind_before_minutes=5,
        )
        self.assertEqual(created["reminder_delivery"], "chatgpt")
        self.assertNotIn("notification_note", created)

        plain = await self.tool(
            "create_todo", title="Plain", request_id="r6", due_at=self.due(),
        )
        updated = await self.tool(
            "update_todo", todo_id=plain["id"], remind_before_minutes=5,
        )
        self.assertEqual(updated["reminder_delivery"], "chatgpt")
        self.assertNotIn("notification_note", updated)
        self.assertEqual(self.db.todos.count_documents({"reminder.state": "pending"}), 2)
        self.assertEqual(self.db.tasks.count_documents({"type": "todo"}), 0)

    async def test_unusable_monitoring_falls_back_once_and_explicit_dm_skips_offer(self):
        await self.tool("list_todos")
        self.monitor()
        dm = await self.tool("create_todo", title="DM", request_id="dm",
                             due_at=self.due(), reminder_delivery="dm_me")
        self.assertNotIn("?", dm["notification_note"])
        self.db.mcp_subscriptions.update_one({}, {"$set": {"delivery": b"invalid"}})
        args = dict(title="Fallback", request_id="fallback", due_at=self.due(), remind_before_minutes=0)
        task = await self.tool("create_todo", **args)
        self.assertIn("Discord", task["notification_note"])
        self.assertIn("?", task["notification_note"])
        self.assertEqual(await self.tool("create_todo", **args), task)
        self.assertEqual(self.db.tasks.count_documents({"data.task_id": task["id"]}), 1)

    async def test_invalid_time_does_not_fall_back_to_discord(self):
        with self.assertRaisesRegex(self.ToolError, "future reminder"):
            await self.tool("create_todo", title="Past", request_id="past",
                            due_at="2000-01-01T00:00Z", reminder_delivery="auto")
        self.assertEqual(self.db.todos.count_documents({}), 0)
        self.assertEqual(self.db.tasks.count_documents({"type": "todo"}), 0)

    async def test_linked_standalone_reminder_returns_discord_note(self):
        await self.tool("list_todos")
        created = await self.tool("create_reminder", title="Standalone", request_id="s1",
                                  remind_at=self.due())
        self.assertIn("Discord", created["notification_note"])
        self.assertIn("Monitor my todo reminders in this chat", created["notification_note"])
        self.assertIn('reminder_delivery="chatgpt"', created["notification_note"])
        updated = await self.tool("update_reminder", reminder_id=created["id"], title="Renamed")
        self.assertIn("Discord", updated["notification_note"])
