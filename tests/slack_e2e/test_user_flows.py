from __future__ import annotations

import unittest

from services.account_service import account_id
from slack_bot.delivery import REMINDER_KIND
from slack_bot.home import (
    MODAL_SETTINGS,
    SETTINGS_ASSIGNMENT_DM_BLOCK_ID,
    SETTINGS_TIMEZONE_BLOCK_ID,
)
from slack_bot.lists import LIST_NAME_BLOCK_ID
from slack_bot.reminders import (
    DATE_BLOCK_ID,
    MODAL_CREATE_REMINDER,
    TIME_BLOCK_ID,
    TITLE_BLOCK_ID as REMINDER_TITLE_BLOCK_ID,
)
from slack_bot.shared import (
    ACTION_SHARED_COMPLETE,
    ACTION_SHARED_CREATE,
    CAPTURE_NOTES_BLOCK_ID,
    CAPTURE_TITLE_BLOCK_ID,
    DESTINATION_BLOCK_ID,
    MODAL_SHARED_CAPTURE,
    MODAL_SHARED_CREATE,
    SHORTCUT_ADD_SHARED_TODO,
)
from slack_bot.todos import (
    ACTION_COMPLETE_TODO,
    MODAL_ADD_TODO,
    TITLE_BLOCK_ID as TODO_TITLE_BLOCK_ID,
)

from .harness import (
    ADMIN,
    BOT_TOKEN,
    CHANNEL,
    TEAM,
    SlackHarness,
    blocks_text,
    build_modal_submission,
    find_action,
)


class SlackUserFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.slack = await SlackHarness().start()
        self.db = self.slack.db

    async def asyncTearDown(self) -> None:
        await self.slack.close()

    def account(self, user: str = ADMIN):
        found = account_id(
            self.db,
            "slack",
            f"{TEAM}:{user}",
            create=False,
        )
        self.assertIsNotNone(found)
        return found

    async def test_help_uses_slash_command_ack(self) -> None:
        result = await self.slack.command("help")

        self.assertEqual(result.status, 200)
        self.assertEqual(result.response["response_type"], "ephemeral")
        self.assertIn("/pbot add", result.response["text"])
        self.assertEqual(self.db.identities.count_documents({}), 0)

    async def test_personal_task_from_typed_command_to_completion(self) -> None:
        trigger_id = self.slack.next_trigger_id()
        created = await self.slack.command(
            "add Ship the release notes",
            trigger_id=trigger_id,
        )

        self.assertEqual(created.status, 200)
        receipt = created.response_post()
        self.assertEqual(receipt["response_type"], "ephemeral")
        self.assertIn("Ship the release notes", receipt["text"])
        owner = self.account()
        self.assertEqual(
            self.db.todos.count_documents(
                {
                    "created_by_user_id": owner,
                    "title": "Ship the release notes",
                }
            ),
            1,
        )

        replay = await self.slack.command(
            "add Ship the release notes",
            trigger_id=trigger_id,
        )
        self.assertEqual(replay.status, 200)
        self.assertEqual(
            self.db.todos.count_documents(
                {
                    "created_by_user_id": owner,
                    "title": "Ship the release notes",
                }
            ),
            1,
        )

        listing = await self.slack.command("list")
        listing_blocks = listing.response_post()["blocks"]
        self.assertIn(
            "Ship the release notes",
            blocks_text(listing_blocks),
        )
        complete_button = find_action(listing_blocks, ACTION_COMPLETE_TODO)

        completed = await self.slack.click(
            complete_button,
            blocks=listing_blocks,
        )
        self.assertEqual(completed.status, 200)
        task = self.db.todos.find_one(
            {"created_by_user_id": owner, "title": "Ship the release notes"}
        )
        self.assertEqual(task["status"], "done")
        self.assertIsNotNone(task.get("completed_at"))
        refreshed = completed.response_post()
        self.assertTrue(refreshed["replace_original"])
        self.assertNotIn(
            "Ship the release notes",
            blocks_text(refreshed["blocks"]),
        )

    async def test_modal_task_appears_in_app_home(self) -> None:
        opened = await self.slack.command("add")
        self.assertEqual(opened.status, 200)
        self.assertIsNone(opened.response)
        self.assertEqual(len(opened.api_calls_named("views.open")), 1)
        self.assertEqual(
            opened.api_calls_named("views.open")[0]["headers"][
                "Authorization"
            ],
            f"Bearer {BOT_TOKEN}",
        )

        modal = self.slack.fake.latest_view(MODAL_ADD_TODO)
        submitted = build_modal_submission(
            modal,
            {TODO_TITLE_BLOCK_ID: "Plan the next sprint"},
        )
        saved = await self.slack.submit_modal(submitted)

        self.assertEqual(saved.status, 200)
        task = self.db.todos.find_one(
            {
                "created_by_user_id": self.account(),
                "title": "Plan the next sprint",
            }
        )
        self.assertIsNotNone(task)
        self.assertIn(
            "Plan the next sprint",
            blocks_text(self.slack.fake.home_views[ADMIN]["blocks"]),
        )

        home = await self.slack.open_home()
        self.assertEqual(home.status, 200)
        self.assertEqual(len(home.api_calls_named("views.publish")), 1)
        self.assertIn(
            "Plan the next sprint",
            blocks_text(self.slack.fake.home_views[ADMIN]["blocks"]),
        )

    async def test_settings_then_reminder_from_typed_command(self) -> None:
        settings_opened = await self.slack.command("settings")
        self.assertEqual(settings_opened.status, 200)
        settings_modal = self.slack.fake.latest_view(MODAL_SETTINGS)
        settings_submitted = build_modal_submission(
            settings_modal,
            {
                SETTINGS_TIMEZONE_BLOCK_ID: "Europe/Ljubljana",
                SETTINGS_ASSIGNMENT_DM_BLOCK_ID: "muted",
            },
        )
        saved_settings = await self.slack.submit_modal(settings_submitted)
        self.assertEqual(saved_settings.status, 200)
        owner = self.account()
        settings = self.db.user_settings.find_one({"account_id": owner})
        self.assertEqual(settings["timezone"], "Europe/Ljubljana")
        self.assertFalse(settings["assignment_dm_enabled"])

        remind = await self.slack.command("remind Send weekly status")
        self.assertEqual(remind.status, 200)
        reminder_modal = self.slack.fake.latest_view(
            MODAL_CREATE_REMINDER
        )
        reminder_submitted = build_modal_submission(
            reminder_modal,
            {
                REMINDER_TITLE_BLOCK_ID: "Send weekly status",
                DATE_BLOCK_ID: "2099-01-01",
                TIME_BLOCK_ID: "09:00",
            },
        )
        saved_reminder = await self.slack.submit_modal(reminder_submitted)
        self.assertEqual(saved_reminder.status, 200)
        job = self.db.slack_jobs.find_one(
            {
                "team": TEAM,
                "recipient": ADMIN,
                "kind": REMINDER_KIND,
                "title": "Send weekly status",
            }
        )
        self.assertIsNotNone(job)
        self.assertEqual(job["status"], "active")
        self.assertEqual(job["timezone"], "Europe/Ljubljana")

        reminders = await self.slack.command("reminders")
        reminder_blocks = reminders.response_post()["blocks"]
        self.assertIn("Send weekly status", blocks_text(reminder_blocks))

    async def test_shared_list_and_message_shortcut_card(self) -> None:
        shared = await self.slack.command("shared")
        shared_blocks = shared.response_post()["blocks"]
        create_button = find_action(shared_blocks, ACTION_SHARED_CREATE)
        create_modal_result = await self.slack.click(
            create_button,
            blocks=shared_blocks,
        )
        self.assertEqual(create_modal_result.status, 200)

        create_modal = self.slack.fake.latest_view(MODAL_SHARED_CREATE)
        submitted_list = build_modal_submission(
            create_modal,
            {LIST_NAME_BLOCK_ID: "Roadmap"},
        )
        created_list = await self.slack.submit_modal(submitted_list)
        self.assertEqual(created_list.status, 200)
        parent = self.db.slack_shared_lists.find_one(
            {"team": TEAM, "channel": CHANNEL, "name": "Roadmap"}
        )
        self.assertIsNotNone(parent)
        listed = await self.slack.command("shared")
        self.assertIn("Roadmap", blocks_text(listed.response_post()["blocks"]))

        shortcut = await self.slack.shortcut(
            SHORTCUT_ADD_SHARED_TODO,
            message_text="Prepare the launch checklist",
        )
        self.assertEqual(shortcut.status, 200)
        capture_modal = self.slack.fake.latest_view(MODAL_SHARED_CAPTURE)
        submitted_task = build_modal_submission(
            capture_modal,
            {
                CAPTURE_TITLE_BLOCK_ID: "Prepare the launch checklist",
                CAPTURE_NOTES_BLOCK_ID: "Include rollback steps",
                DESTINATION_BLOCK_ID: str(parent["_id"]),
            },
        )
        captured = await self.slack.submit_modal(submitted_task)
        self.assertEqual(captured.status, 200)
        self.assertEqual(len(captured.api_calls_named("chat.postMessage")), 1)

        card = next(
            message
            for message in self.slack.fake.messages.values()
            if message["channel"] == CHANNEL
            and "Prepare the launch checklist" in message["text"]
        )
        self.assertIn(
            "Prepare the launch checklist",
            blocks_text(card["blocks"]),
        )
        complete_button = find_action(
            card["blocks"],
            ACTION_SHARED_COMPLETE,
        )
        completed = await self.slack.click(
            complete_button,
            blocks=card["blocks"],
        )
        self.assertEqual(completed.status, 200)
        task = self.db.slack_shared_tasks.find_one(
            {
                "team": TEAM,
                "channel": CHANNEL,
                "title": "Prepare the launch checklist",
            }
        )
        self.assertEqual(task["status"], "done")
        self.assertIn(
            "Done",
            blocks_text(self.slack.fake.messages[card["ts"]]["blocks"]),
        )


if __name__ == "__main__":
    unittest.main()
