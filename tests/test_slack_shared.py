from __future__ import annotations

import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from bson import ObjectId
from test_slack_policy import (
    ADMIN,
    ADMIN2,
    APP_TOKEN,
    BOT,
    BOT_TOKEN,
    CHANNEL,
    CHANNEL2,
    MEMBER,
    OTHER_TEAM,
    PRIVATE,
    TEAM,
    FakeAck,
    FakeAsyncApp,
    FakePolicyClient,
    FakeRespond,
    context,
)
from todo_fixtures import create_test_db

from config.slack_env import SlackSettings
from slack_bot import delivery, policy, shared
from slack_bot.home import (
    ACTION_HOME_ASSIGNED,
    VIEW_ASSIGNED,
    publish_home,
    save_timezone,
    save_personal_settings,
    saved_assignment_dm,
    saved_timezone,
    settings_modal_view,
)
from slack_bot.identity import owner
from slack_bot.todos import capture as capture_personal


MISSING = "UMISSING"


class SharedSlackClient(FakePolicyClient):
    def __init__(self, **kwargs):
        members = kwargs.pop(
            "members",
            {
                CHANNEL: [ADMIN, ADMIN2, MEMBER, BOT],
                CHANNEL2: [ADMIN, BOT],
                PRIVATE: [ADMIN, BOT],
            },
        )
        channels = kwargs.pop(
            "channels",
            {
                CHANNEL: {
                    "id": CHANNEL,
                    "name": "product",
                    "team_id": TEAM,
                    "is_channel": True,
                    "is_member": True,
                    "is_archived": False,
                },
                CHANNEL2: {
                    "id": CHANNEL2,
                    "name": "general",
                    "team_id": TEAM,
                    "is_channel": True,
                    "is_member": True,
                    "is_archived": False,
                },
                PRIVATE: {
                    "id": PRIVATE,
                    "name": "secret-room",
                    "team_id": TEAM,
                    "is_group": True,
                    "is_private": True,
                    "is_member": True,
                    "is_archived": False,
                },
            },
        )
        super().__init__(
            admins={ADMIN, ADMIN2},
            members=members,
            channels=channels,
        )
        self.posted = []
        self.updates = []
        self.messages = {}
        self.missing_ts = set()
        self._next_ts = 1000

    async def chat_postMessage(self, **kwargs):
        self.posted.append(kwargs)
        ts = f"1700.{self._next_ts}"
        self._next_ts += 1
        self.messages[ts] = {
            "channel": kwargs.get("channel"),
            "text": kwargs.get("text"),
            "blocks": kwargs.get("blocks"),
        }
        return {"ok": True, "channel": kwargs.get("channel"), "ts": ts}

    async def chat_update(self, **kwargs):
        self.updates.append(kwargs)
        ts = kwargs.get("ts")
        if ts in self.missing_ts:
            return {"ok": False, "error": "message_not_found"}
        self.messages[ts] = {
            "channel": kwargs.get("channel"),
            "text": kwargs.get("text"),
            "blocks": kwargs.get("blocks"),
        }
        return {"ok": True, "channel": kwargs.get("channel"), "ts": ts}


def find_button(blocks, action_id):
    for block in blocks or []:
        for element in block.get("elements", []) or []:
            if element.get("action_id") == action_id:
                return element
    return None


def button_value(blocks, action_id):
    button = find_button(blocks, action_id)
    if button is None:
        raise AssertionError(f"Button not found: {action_id}")
    return button["value"]


class SlackSharedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeAsyncApp.instances = []
        self.db = create_test_db(self)
        shared.ensure_shared_indexes(self.db)
        self.client = SharedSlackClient()
        self.app = self._app()

    def _app(self, db=None):
        from slack_bot import app as slack_app

        settings = SlackSettings(
            _env_file=None,
            mongo_uri="mongodb://127.0.0.1:27018/test",
            slack_bot_token=BOT_TOKEN,
            slack_app_token=APP_TOKEN,
        )
        with patch.object(slack_app, "AsyncApp", FakeAsyncApp):
            return slack_app.create_app(
                settings, self.db if db is None else db
            )

    async def command(self, text, *, user=ADMIN, channel=CHANNEL):
        handler = self.app.handlers["command:/pbot"]
        ack = FakeAck()
        respond = FakeRespond()
        await handler(
            ack=ack,
            command={
                "text": text,
                "team_id": TEAM,
                "user_id": user,
                "channel_id": channel,
            },
            context=context(user, TEAM),
            client=self.client,
            respond=respond,
        )
        return ack, respond

    def create_list(self, name="Product", *, team=TEAM, channel=CHANNEL, user=ADMIN):
        return shared.create_shared_list(
            self.db, team, channel, user, name
        )

    def capture_view(self, metadata, title, body, list_id):
        return {
            "private_metadata": json.dumps(metadata),
            "state": {
                "values": {
                    shared.CAPTURE_TITLE_BLOCK_ID: {
                        shared.CAPTURE_TITLE_ACTION_ID: {"value": title}
                    },
                    shared.CAPTURE_NOTES_BLOCK_ID: {
                        shared.CAPTURE_NOTES_ACTION_ID: {
                            "value": body or ""
                        }
                    },
                    shared.DESTINATION_BLOCK_ID: {
                        shared.DESTINATION_ACTION_ID: {
                            "selected_option": {"value": list_id}
                        }
                    },
                }
            },
        }

    def edit_view(self, metadata, title, body, status):
        return {
            "private_metadata": json.dumps(metadata),
            "state": {
                "values": {
                    shared.EDIT_TITLE_BLOCK_ID: {
                        shared.TITLE_ACTION_ID: {"value": title}
                    },
                    shared.NOTES_BLOCK_ID: {
                        shared.NOTES_ACTION_ID: {"value": body or ""}
                    },
                    shared.STATUS_BLOCK_ID: {
                        shared.STATUS_ACTION_ID: {
                            "selected_option": {"value": status}
                        }
                    },
                }
            },
        }

    async def open_and_capture(
        self,
        list_id,
        *,
        title="Shared task",
        body=None,
        text=None,
        source_ts="1700.1",
        trigger_id="123.456",
        user=ADMIN,
        channel=CHANNEL,
    ):
        handler = self.app.handlers[f"shortcut:{shared.SHORTCUT_ADD_SHARED_TODO}"]
        ack = FakeAck()
        respond = FakeRespond()
        await handler(
            ack=ack,
            shortcut={
                "team": {"id": TEAM},
                "user": {"id": user},
                "channel": {"id": channel},
                "message": {
                    "ts": source_ts,
                    "text": text if text is not None else title,
                },
                "trigger_id": trigger_id,
            },
            context=context(user, TEAM),
            client=self.client,
            respond=respond,
        )
        if not self.client.opened:
            return None, respond
        modal = self.client.opened[-1]["view"]
        metadata = json.loads(modal["private_metadata"])
        view_handler = self.app.handlers[f"view:{shared.MODAL_SHARED_CAPTURE}"]
        view_ack = FakeAck()
        await view_handler(
            ack=view_ack,
            view=self.capture_view(metadata, title, body, list_id),
            context=context(user, TEAM),
            client=self.client,
        )
        task = self.db.slack_shared_tasks.find_one(
            {"request_id": metadata["request_id"]}
        )
        return {
            "modal": modal,
            "metadata": metadata,
            "view_ack": view_ack,
            "task": task,
        }, respond

    async def click_card(
        self,
        action_id,
        value,
        *,
        user=ADMIN,
        team=TEAM,
        channel=CHANNEL,
        trigger_id="999.1",
        body=None,
    ):
        handler = self.app.handlers[f"action:{action_id}"]
        ack = FakeAck()
        respond = FakeRespond()
        action = {"action_id": action_id, "value": value}
        payload_body = (
            body
            if body is not None
            else {
                "channel": {"id": channel},
                "trigger_id": trigger_id,
            }
        )
        await handler(
            ack=ack,
            action=action,
            context=context(user, team),
            body=payload_body,
            client=self.client,
            respond=respond,
        )
        return ack, respond

    async def test_revoked_access(self):
        product = self.create_list("Product")
        ack, respond = await self.command("shared", user=ADMIN)
        self.assertEqual(ack.calls, [{}])
        rendered = json.dumps(respond.calls[-1])
        self.assertIn("Product", rendered)
        self.assertIn(CHANNEL, rendered)

        ack, respond_member = await self.command("shared", user=MEMBER)
        self.assertIn("Product", json.dumps(respond_member.calls[-1]))

        captured, _ = await self.open_and_capture(
            product["id"], title="Confidential title", source_ts="1700.10"
        )
        task = captured["task"]
        self.assertIsNotNone(task)
        card = self.client.messages[task["card_ts"]]
        complete_value = button_value(
            card["blocks"], shared.ACTION_SHARED_COMPLETE
        )

        self.client.members[CHANNEL].remove(MEMBER)
        ack, denied = await self.click_card(
            shared.ACTION_SHARED_COMPLETE,
            complete_value,
            user=MEMBER,
        )
        self.assertEqual(ack.calls, [{}])
        self.assertTrue(denied.calls)
        self.assertNotIn("Confidential title", denied.calls[-1]["text"])
        self.assertEqual(
            self.db.slack_shared_tasks.find_one({"_id": task["_id"]})[
                "status"
            ],
            "todo",
        )
        updates_before = len(self.client.updates)

        _, denied_list = await self.command("shared", user=MEMBER)
        self.assertIn("unavailable", denied_list.calls[-1]["text"].lower())
        self.assertNotIn("Product", json.dumps(denied_list.calls[-1]))
        with self.assertRaises(shared.SharedDenied):
            await shared.search_shared_tasks(
                self.client, self.db, TEAM, CHANNEL, MEMBER, "Shared"
            )

        # Forged list ID from another channel cannot mutate it.
        other_list = self.create_list(
            "Other", channel=CHANNEL2, user=ADMIN
        )
        await shared.capture_shared_task(
            self.client,
            self.db,
            TEAM,
            CHANNEL2,
            ADMIN,
            other_list["id"],
            "slack:other-list-task",
            "Other task",
            None,
        )
        forged_value = json.dumps(
            {
                "list": other_list["id"],
                "revision": other_list["revision"],
                "channel": CHANNEL,
                "page": 0,
            }
        )
        await self.click_card(
            shared.ACTION_SHARED_CLEAR,
            forged_value,
            user=ADMIN,
            channel=CHANNEL,
        )
        self.assertEqual(
            self.db.slack_shared_tasks.count_documents(
                {"parent": ObjectId(other_list["id"])}
            ),
            1,
        )

        # A workspace admin outside the private channel cannot read it.
        private_list = self.create_list(
            "Secret", channel=PRIVATE, user=ADMIN
        )
        await shared.capture_shared_task(
            self.client,
            self.db,
            TEAM,
            PRIVATE,
            ADMIN,
            private_list["id"],
            "slack:private-task",
            "Secret task",
            None,
        )
        private_value = json.dumps(
            {
                "list": private_list["id"],
                "revision": private_list["revision"],
                "channel": PRIVATE,
                "page": 0,
            }
        )
        _, denied_private = await self.click_card(
            shared.ACTION_SHARED_CLEAR,
            private_value,
            user=ADMIN2,
            channel=PRIVATE,
        )
        self.assertIn("unavailable", denied_private.calls[-1]["text"].lower())
        self.assertNotIn("Secret", json.dumps(denied_private.calls[-1]))
        self.assertEqual(
            self.db.slack_shared_tasks.count_documents(
                {"parent": ObjectId(private_list["id"])}
            ),
            1,
        )
        with self.assertRaises(shared.SharedDenied):
            await shared.shared_list_blocks_for_user(
                self.client,
                self.db,
                OTHER_TEAM,
                CHANNEL,
                ADMIN,
                0,
            )

        # Stale confirmation survives concurrent additions and same-count edits.
        confirm_list = self.create_list("Confirm")
        first = await shared.capture_shared_task(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            ADMIN,
            confirm_list["id"],
            "slack:confirm-1",
            "One",
            None,
        )
        summary, parent = shared.shared_list_summary(
            self.db, TEAM, CHANNEL, confirm_list["id"]
        )
        modal = shared.confirm_shared_list_modal_view(
            TEAM,
            ADMIN,
            CHANNEL,
            summary,
            summary["revision"],
            0,
            False,
        )
        self.assertEqual(modal["close"]["text"], "Cancel")
        metadata = json.loads(modal["private_metadata"])
        await shared.capture_shared_task(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            ADMIN,
            confirm_list["id"],
            "slack:confirm-2",
            "Two",
            None,
        )
        confirm_handler = self.app.handlers[
            f"view:{shared.MODAL_SHARED_CONFIRM}"
        ]
        await confirm_handler(
            ack=FakeAck(),
            view={"private_metadata": json.dumps(metadata), "state": {"values": {}}},
            context=context(ADMIN, TEAM),
            client=self.client,
            respond=FakeRespond(),
        )
        self.assertEqual(
            self.db.slack_shared_tasks.count_documents(
                {"parent": ObjectId(confirm_list["id"])}
            ),
            2,
        )

        summary, _ = shared.shared_list_summary(
            self.db, TEAM, CHANNEL, confirm_list["id"]
        )
        await shared.edit_shared_task(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            ADMIN,
            str(first["task"]["_id"]),
            0,
            title="One edited",
            body=None,
            status="todo",
        )
        stale_metadata = {
            **metadata,
            "revision": summary["revision"],
        }
        await confirm_handler(
            ack=FakeAck(),
            view={
                "private_metadata": json.dumps(stale_metadata),
                "state": {"values": {}},
            },
            context=context(ADMIN, TEAM),
            client=self.client,
            respond=FakeRespond(),
        )
        self.assertEqual(
            self.db.slack_shared_tasks.count_documents(
                {"parent": ObjectId(confirm_list["id"])}
            ),
            2,
        )

        # Shared removal never touches personal lists or tasks.
        personal_owner = await owner(self.db, TEAM, ADMIN, create=True)
        capture_personal(
            self.db, personal_owner, "slack:private-isolation", "Personal"
        )
        personal_lists = self.db.todo_lists.count_documents({})
        personal_tasks = self.db.todos.count_documents({})
        current_summary, _ = shared.shared_list_summary(
            self.db, TEAM, CHANNEL, confirm_list["id"]
        )
        clear_view = shared.confirm_shared_list_modal_view(
            TEAM,
            ADMIN,
            CHANNEL,
            current_summary,
            current_summary["revision"],
            0,
            False,
        )
        await confirm_handler(
            ack=FakeAck(),
            view={
                "private_metadata": clear_view["private_metadata"],
                "state": {"values": {}},
            },
            context=context(ADMIN, TEAM),
            client=self.client,
            respond=FakeRespond(),
        )
        self.assertEqual(
            self.db.slack_shared_tasks.count_documents(
                {"parent": ObjectId(confirm_list["id"])}
            ),
            0,
        )
        self.assertEqual(self.db.todo_lists.count_documents({}), personal_lists)
        self.assertEqual(self.db.todos.count_documents({}), personal_tasks)
        # The clear itself did not update any shared card.
        self.assertEqual(len(self.client.updates), updates_before + 1)

    async def test_shared_card_replay(self):
        product = self.create_list("Product")
        other = self.create_list("Other", channel=CHANNEL2)
        captured, _ = await self.open_and_capture(
            product["id"],
            title="<@U999> Ship release",
            body="Details",
            text="<@U999> Ship release\nDetails",
            source_ts="1700.20",
        )
        modal = captured["modal"]
        metadata = captured["metadata"]
        task = captured["task"]
        self.assertIsNotNone(task)
        self.assertIn(CHANNEL, json.dumps(modal))
        self.assertEqual(
            self.db.slack_shared_tasks.count_documents({}), 1
        )
        channel_posts = [
            post for post in self.client.posted if post["channel"] == CHANNEL
        ]
        self.assertEqual(len(channel_posts), 1)
        post = channel_posts[0]
        self.assertFalse(post["unfurl_links"])
        self.assertFalse(post["unfurl_media"])
        rendered = json.dumps(post["blocks"])
        self.assertNotIn("<@U999>", rendered)
        self.assertIn("&lt;@U999&gt;", rendered)

        # Replay the same confirmation: one task and one original card.
        capture_handler = self.app.handlers[
            f"view:{shared.MODAL_SHARED_CAPTURE}"
        ]
        await capture_handler(
            ack=FakeAck(),
            view=self.capture_view(
                metadata,
                "<@U999> Ship release",
                "Details",
                product["id"],
            ),
            context=context(ADMIN, TEAM),
            client=self.client,
        )
        self.assertEqual(
            self.db.slack_shared_tasks.count_documents({}), 1
        )
        self.assertEqual(
            len(
                [
                    post
                    for post in self.client.posted
                    if post["channel"] == CHANNEL
                ]
            ),
            1,
        )
        card_ts = task["card_ts"]
        card = self.client.messages[card_ts]
        edit_value = button_value(
            card["blocks"], shared.ACTION_SHARED_EDIT
        )

        # Member opens edit, submits preview, and card updates in place.
        await self.click_card(
            shared.ACTION_SHARED_EDIT, edit_value, user=MEMBER
        )
        edit_modal = self.client.opened[-1]["view"]
        self.assertEqual(edit_modal["callback_id"], shared.MODAL_SHARED_EDIT)
        edit_metadata = json.loads(edit_modal["private_metadata"])
        edit_handler = self.app.handlers[
            f"view:{shared.MODAL_SHARED_EDIT}"
        ]
        await edit_handler(
            ack=FakeAck(),
            view=self.edit_view(
                edit_metadata, "Edited title", "Edited details", "in_progress"
            ),
            context=context(MEMBER, TEAM),
            client=self.client,
        )
        updated = self.db.slack_shared_tasks.find_one({"_id": task["_id"]})
        self.assertEqual(updated["title"], "Edited title")
        self.assertEqual(updated["status"], "in_progress")
        self.assertEqual(updated["revision"], 1)
        self.assertEqual(len(self.client.updates), 1)
        self.assertEqual(
            len(
                [
                    post
                    for post in self.client.posted
                    if post["channel"] == CHANNEL
                ]
            ),
            1,
        )

        card = self.client.messages[card_ts]
        complete_value = button_value(
            card["blocks"], shared.ACTION_SHARED_COMPLETE
        )
        await self.click_card(
            shared.ACTION_SHARED_COMPLETE, complete_value, user=MEMBER
        )
        completed = self.db.slack_shared_tasks.find_one({"_id": task["_id"]})
        self.assertEqual(completed["status"], "done")
        self.assertEqual(completed["revision"], 2)
        self.assertEqual(len(self.client.updates), 2)

        # Replaying the old button refreshes the card, does not mutate or repost.
        _, replay_response = await self.click_card(
            shared.ACTION_SHARED_COMPLETE, complete_value, user=MEMBER
        )
        self.assertEqual(replay_response.calls, [])
        self.assertEqual(
            self.db.slack_shared_tasks.find_one({"_id": task["_id"]})[
                "status"
            ],
            "done",
        )
        self.assertEqual(
            len(
                [
                    post
                    for post in self.client.posted
                    if post["channel"] == CHANNEL
                ]
            ),
            1,
        )
        card = self.client.messages[card_ts]
        reopen_value = button_value(
            card["blocks"], shared.ACTION_SHARED_REOPEN
        )
        await self.click_card(
            shared.ACTION_SHARED_REOPEN, reopen_value, user=MEMBER
        )
        self.assertEqual(
            self.db.slack_shared_tasks.find_one({"_id": task["_id"]})[
                "status"
            ],
            "todo",
        )

        # Removed member receives no text and cannot open a modal.
        opened_before = len(self.client.opened)
        self.client.members[CHANNEL].remove(MEMBER)
        current = self.db.slack_shared_tasks.find_one({"_id": task["_id"]})
        stale_card = self.client.messages[card_ts]
        edit_value = button_value(
            stale_card["blocks"], shared.ACTION_SHARED_EDIT
        )
        _, denied = await self.click_card(
            shared.ACTION_SHARED_EDIT, edit_value, user=MEMBER
        )
        self.assertEqual(len(self.client.opened), opened_before)
        self.assertNotIn("Edited title", denied.calls[-1]["text"])
        self.client.members[CHANNEL].append(MEMBER)

        # Forged destination list from another channel cannot create a task.
        request_metadata = {
            "team": TEAM,
            "user": ADMIN,
            "channel": CHANNEL,
            "request_id": "slack:forged-list",
            "source_ts": "1700.99",
        }
        before_tasks = self.db.slack_shared_tasks.count_documents({})
        await capture_handler(
            ack=FakeAck(),
            view=self.capture_view(
                request_metadata, "Forged", None, other["id"]
            ),
            context=context(ADMIN, TEAM),
            client=self.client,
        )
        self.assertEqual(
            self.db.slack_shared_tasks.count_documents({}), before_tasks
        )

        # Missing card: mutation may save, but never reposts blindly.
        current = self.db.slack_shared_tasks.find_one({"_id": task["_id"]})
        fresh_ts = current["card_ts"]
        card = self.client.messages[fresh_ts]
        complete_value = button_value(
            card["blocks"], shared.ACTION_SHARED_COMPLETE
        )
        self.client.missing_ts.add(fresh_ts)
        channel_posts_before = len(
            [
                post
                for post in self.client.posted
                if post["channel"] == CHANNEL
            ]
        )
        _, recovery = await self.click_card(
            shared.ACTION_SHARED_COMPLETE, complete_value, user=MEMBER
        )
        self.assertTrue(recovery.calls)
        recovery_rendered = json.dumps(recovery.calls[-1])
        self.assertIn(shared.ACTION_SHARED_OPEN, recovery_rendered)
        self.assertNotIn("Edited title", recovery_rendered)
        self.assertEqual(
            len(
                [
                    post
                    for post in self.client.posted
                    if post["channel"] == CHANNEL
                ]
            ),
            channel_posts_before,
        )
        self.client.missing_ts.discard(fresh_ts)

        # Disabling sharing while a form is open blocks the submission.
        current = self.db.slack_shared_tasks.find_one({"_id": task["_id"]})
        edit_modal = shared.edit_shared_task_modal_view(
            TEAM,
            ADMIN,
            CHANNEL,
            current,
            current["revision"],
            "card",
        )
        policy.save_policy(
            self.db,
            TEAM,
            ADMIN,
            0,
            {"sharing_mode": "off"},
        )
        before_update_count = len(self.client.updates)
        await edit_handler(
            ack=FakeAck(),
            view=self.edit_view(
                json.loads(edit_modal["private_metadata"]),
                "Blocked edit",
                None,
                "todo",
            ),
            context=context(ADMIN, TEAM),
            client=self.client,
        )
        self.assertEqual(
            self.db.slack_shared_tasks.find_one({"_id": task["_id"]})[
                "title"
            ],
            "Edited title",
        )
        self.assertEqual(len(self.client.updates), before_update_count)

        # Personal capture continues while shared work is disabled.
        personal_owner = await owner(self.db, TEAM, MEMBER, create=True)
        capture_personal(
            self.db, personal_owner, "slack:capture-off", "Still private"
        )
        self.assertEqual(self.db.todos.count_documents({}), 1)

        # Restore sharing and delete with confirmation; card becomes a tombstone.
        current_policy = policy.load_policy(self.db, TEAM)
        policy.save_policy(
            self.db,
            TEAM,
            ADMIN,
            current_policy["revision"],
            {"sharing_mode": "invited"},
        )
        await shared.refresh_shared_task_card(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            MEMBER,
            str(task["_id"]),
        )
        button_card = self.client.messages[fresh_ts]
        delete_value = button_value(
            button_card["blocks"], shared.ACTION_SHARED_DELETE_TASK
        )
        await self.click_card(
            shared.ACTION_SHARED_DELETE_TASK,
            delete_value,
            user=ADMIN,
        )
        delete_modal = self.client.opened[-1]["view"]
        delete_handler = self.app.handlers[
            f"view:{shared.MODAL_SHARED_DELETE_TASK}"
        ]
        await delete_handler(
            ack=FakeAck(),
            view={
                "private_metadata": delete_modal["private_metadata"],
                "state": {"values": {}},
            },
            context=context(ADMIN, TEAM),
            client=self.client,
        )
        self.assertIsNone(
            self.db.slack_shared_tasks.find_one({"_id": task["_id"]})
        )
        tombstone = self.client.messages[fresh_ts]
        self.assertIn("deleted", json.dumps(tombstone["blocks"]).lower())
        self.assertFalse(
            any(
                block.get("type") == "actions"
                for block in tombstone["blocks"]
            )
        )

    async def test_assignment_revoked_before_send(self):
        product = self.create_list("Product")
        captured, _ = await self.open_and_capture(
            product["id"], title="Assign me", source_ts="1700.30"
        )
        task_id = str(captured["task"]["_id"])
        task = captured["task"]
        await shared.assign(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            ADMIN,
            task_id,
            MEMBER,
            0,
        )
        task = self.db.slack_shared_tasks.find_one({"_id": task["_id"]})
        self.assertEqual(task["assignee"], MEMBER)
        self.assertEqual(task["assignment_revision"], 1)
        jobs = list(
            self.db.slack_jobs.find(
                {"kind": delivery.ASSIGNMENT_KIND, "team": TEAM}
            )
        )
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["recipient"], MEMBER)
        self.assertEqual(job["status"], "active")
        self.assertEqual(
            job["occurrence_key"], f"assignment:1:{MEMBER}"
        )

        await publish_home(
            self.client, self.db, TEAM, MEMBER, section=VIEW_ASSIGNED
        )
        self.assertIn(
            "Assign me",
            json.dumps(self.client.published[-1]["view"]["blocks"]),
        )

        # Revoke membership after assignment and before delivery.
        self.client.members[CHANNEL].remove(MEMBER)
        now = shared.current_utc() + timedelta(seconds=2)
        await delivery.deliver_due(self.db, self.client, now)
        self.assertFalse(
            any(post["channel"] == MEMBER for post in self.client.posted)
        )
        job = self.db.slack_jobs.find_one({"_id": job["_id"]})
        self.assertEqual(job["status"], "cancelled")
        await publish_home(
            self.client, self.db, TEAM, MEMBER, section=VIEW_ASSIGNED
        )
        home_rendered = json.dumps(
            self.client.published[-1]["view"]["blocks"]
        )
        self.assertNotIn("Assign me", home_rendered)

        # Restoring membership does not replay a permanently suppressed alert.
        self.client.members[CHANNEL].append(MEMBER)
        await delivery.deliver_due(
            self.db, self.client, now + timedelta(seconds=5)
        )
        self.assertFalse(
            any(post["channel"] == MEMBER for post in self.client.posted)
        )

        # Duplicate save is a no-op. Unassign cancels remaining events.
        task = self.db.slack_shared_tasks.find_one({"_id": ObjectId(task_id)})
        await shared.assign(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            ADMIN,
            task_id,
            MEMBER,
            task["revision"],
        )
        self.assertEqual(
            self.db.slack_jobs.count_documents(
                {
                    "kind": delivery.ASSIGNMENT_KIND,
                    "team": TEAM,
                    "status": "active",
                }
            ),
            0,
        )
        await shared.assign(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            ADMIN,
            task_id,
            None,
            task["revision"],
        )
        task = self.db.slack_shared_tasks.find_one({"_id": ObjectId(task_id)})
        self.assertIsNone(task["assignee"])

        # Reassign while a job is leased/claimed cancels the old event.
        await shared.assign(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            ADMIN,
            task_id,
            MEMBER,
            task["revision"],
        )
        active = self.db.slack_jobs.find_one(
            {
                "kind": delivery.ASSIGNMENT_KIND,
                "team": TEAM,
                "status": "active",
            }
        )
        self.assertIsNotNone(active)
        self.db.slack_jobs.update_one(
            {"_id": active["_id"]},
            {
                "$set": {
                    "status": "leased",
                    "claim_token": "claim-old",
                    "dispatch_state": "claimed",
                    "lease_until": now + timedelta(minutes=1),
                }
            },
        )
        task = self.db.slack_shared_tasks.find_one({"_id": ObjectId(task_id)})
        await shared.assign(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            ADMIN,
            task_id,
            ADMIN2,
            task["revision"],
        )
        old_job = self.db.slack_jobs.find_one({"_id": active["_id"]})
        self.assertEqual(old_job["status"], "cancelled")
        active_jobs = list(
            self.db.slack_jobs.find(
                {
                    "kind": delivery.ASSIGNMENT_KIND,
                    "team": TEAM,
                    "status": "active",
                }
            )
        )
        self.assertEqual(len(active_jobs), 1)
        self.assertEqual(active_jobs[0]["recipient"], ADMIN2)

        # Muted preference suppresses a pending job and never replays later.
        admin2_owner = await owner(self.db, TEAM, ADMIN2, create=True)
        save_personal_settings(
            self.db, admin2_owner, "Europe/Ljubljana", False
        )
        task = self.db.slack_shared_tasks.find_one({"_id": ObjectId(task_id)})
        await delivery.deliver_due(self.db, self.client, now)
        self.assertFalse(
            any(post["channel"] == ADMIN2 for post in self.client.posted)
        )
        self.assertEqual(
            self.db.slack_jobs.find_one({"_id": active_jobs[0]["_id"]})[
                "status"
            ],
            "cancelled",
        )
        save_personal_settings(
            self.db, admin2_owner, "Europe/Ljubljana", True
        )

        # Home-only mode queues no DM.
        current_policy = policy.load_policy(self.db, TEAM)
        policy.save_policy(
            self.db,
            TEAM,
            ADMIN,
            current_policy["revision"],
            {"assignment_delivery": "home"},
        )
        preserved = self.db.slack_shared_tasks.find_one(
            {"_id": ObjectId(task_id)}
        )
        self.assertEqual(preserved["assignee"], ADMIN2)
        task = self.db.slack_shared_tasks.find_one({"_id": ObjectId(task_id)})
        await shared.assign(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            ADMIN,
            task_id,
            MEMBER,
            task["revision"],
        )
        self.assertEqual(
            self.db.slack_jobs.count_documents(
                {
                    "kind": delivery.ASSIGNMENT_KIND,
                    "team": TEAM,
                    "status": "active",
                }
            ),
            0,
        )

        # Off -> On between scans never re-enables a cancelled job.
        current_policy = policy.load_policy(self.db, TEAM)
        policy.save_policy(
            self.db,
            TEAM,
            ADMIN,
            current_policy["revision"],
            {"assignment_delivery": "dm", "sharing_mode": "invited"},
        )
        task = self.db.slack_shared_tasks.find_one({"_id": ObjectId(task_id)})
        await shared.assign(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            ADMIN,
            task_id,
            ADMIN2,
            task["revision"],
        )
        queued = self.db.slack_jobs.find_one(
            {
                "kind": delivery.ASSIGNMENT_KIND,
                "team": TEAM,
                "status": "active",
            }
        )
        self.assertIsNotNone(queued)
        current_policy = policy.load_policy(self.db, TEAM)
        policy.save_policy(
            self.db,
            TEAM,
            ADMIN,
            current_policy["revision"],
            {"sharing_mode": "off"},
        )
        current_policy = policy.load_policy(self.db, TEAM)
        policy.save_policy(
            self.db,
            TEAM,
            ADMIN,
            current_policy["revision"],
            {"sharing_mode": "invited"},
        )
        self.assertEqual(
            self.db.slack_jobs.find_one({"_id": queued["_id"]})["status"],
            "cancelled",
        )
        await delivery.deliver_due(
            self.db, self.client, now + timedelta(minutes=1)
        )
        self.assertFalse(
            any(post["channel"] == ADMIN2 for post in self.client.posted)
        )

        # Policy changes do not cancel other personal job kinds.
        for kind in (
            delivery.REMINDER_KIND,
            delivery.HABIT_KIND,
            delivery.POMODORO_KIND,
        ):
            self.db.slack_jobs.insert_one(
                {"team": TEAM, "kind": kind, "status": "active"}
            )
        current_policy = policy.load_policy(self.db, TEAM)
        policy.save_policy(
            self.db,
            TEAM,
            ADMIN,
            current_policy["revision"],
            {"assignment_delivery": "home"},
        )
        for kind in (
            delivery.REMINDER_KIND,
            delivery.HABIT_KIND,
            delivery.POMODORO_KIND,
        ):
            self.assertEqual(
                self.db.slack_jobs.find_one(
                    {"team": TEAM, "kind": kind}
                )["status"],
                "active",
            )

        # Self-assignment only allows claiming and releasing your own task.
        task = self.db.slack_shared_tasks.find_one({"_id": ObjectId(task_id)})
        if task.get("assignee") is not None:
            await shared.assign(
                self.client,
                self.db,
                TEAM,
                CHANNEL,
                ADMIN,
                task_id,
                None,
                task["revision"],
            )
        current_policy = policy.load_policy(self.db, TEAM)
        policy.save_policy(
            self.db,
            TEAM,
            ADMIN,
            current_policy["revision"],
            {"assignment_mode": "self", "assignment_delivery": "dm"},
        )
        task = self.db.slack_shared_tasks.find_one({"_id": ObjectId(task_id)})
        with self.assertRaises(shared.SharedError):
            await shared.assign(
                self.client,
                self.db,
                TEAM,
                CHANNEL,
                ADMIN,
                task_id,
                MEMBER,
                task["revision"],
            )
        await shared.assign(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            MEMBER,
            task_id,
            MEMBER,
            task["revision"],
        )
        claimed = self.db.slack_shared_tasks.find_one(
            {"_id": ObjectId(task_id)}
        )
        self.assertEqual(claimed["assignee"], MEMBER)
        self.assertEqual(
            self.db.slack_jobs.count_documents(
                {
                    "kind": delivery.ASSIGNMENT_KIND,
                    "team": TEAM,
                    "status": "active",
                }
            ),
            0,
        )
        await shared.assign(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            MEMBER,
            task_id,
            None,
            claimed["revision"],
        )
        with self.assertRaises(shared.SharedStale):
            await shared.assign(
                self.client,
                self.db,
                TEAM,
                CHANNEL,
                ADMIN,
                task_id,
                MEMBER,
                task["revision"],
            )

        # Normal operation sends exactly one private DM.
        current_policy = policy.load_policy(self.db, TEAM)
        policy.save_policy(
            self.db,
            TEAM,
            ADMIN,
            current_policy["revision"],
            {"assignment_mode": "members", "assignment_delivery": "dm"},
        )
        task = self.db.slack_shared_tasks.find_one({"_id": ObjectId(task_id)})
        await shared.assign(
            self.client,
            self.db,
            TEAM,
            CHANNEL,
            ADMIN,
            task_id,
            MEMBER,
            task["revision"],
        )
        with self.assertRaises(shared.SharedDenied):
            await shared.assign(
                self.client,
                self.db,
                TEAM,
                CHANNEL,
                ADMIN,
                task_id,
                MISSING,
                self.db.slack_shared_tasks.find_one(
                    {"_id": ObjectId(task_id)}
                )["revision"],
            )
        dm_before = len(
            [
                post
                for post in self.client.posted
                if post["channel"] == MEMBER
            ]
        )
        await delivery.deliver_due(
            self.db, self.client, now + timedelta(minutes=2)
        )
        dm_posts = [
            post
            for post in self.client.posted
            if post["channel"] == MEMBER
        ]
        self.assertEqual(len(dm_posts), dm_before + 1)
        self.assertIn("Assign me", dm_posts[-1]["text"])
        await delivery.deliver_due(
            self.db, self.client, now + timedelta(minutes=3)
        )
        self.assertEqual(
            len(
                [
                    post
                    for post in self.client.posted
                    if post["channel"] == MEMBER
                ]
            ),
            dm_before + 1,
        )

    async def test_personal_assignment_settings_preserve_timezone(self):
        account = await owner(self.db, TEAM, MEMBER, create=True)
        save_personal_settings(
            self.db, account, "Europe/Ljubljana", False
        )
        self.assertEqual(saved_timezone(self.db, account), "Europe/Ljubljana")
        self.assertFalse(saved_assignment_dm(self.db, account))
        save_timezone(self.db, account, "UTC")
        self.assertEqual(saved_timezone(self.db, account), "Etc/UTC")
        self.assertFalse(saved_assignment_dm(self.db, account))
        modal = settings_modal_view(
            TEAM,
            MEMBER,
            saved_timezone(self.db, account),
            saved_assignment_dm(self.db, account),
        )
        assignment_block = next(
            block
            for block in modal["blocks"]
            if block.get("block_id") == "assignment_dm_block"
        )
        self.assertEqual(
            assignment_block["element"]["initial_option"]["value"], "muted"
        )


if __name__ == "__main__":
    unittest.main()
