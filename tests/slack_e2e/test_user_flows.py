from __future__ import annotations

import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from services.account_service import account_id
from slack_bot.delivery import REMINDER_KIND
from slack_bot.habits import (
    ACTION_ADD_HABIT,
    ACTION_DELETE_HABIT,
    ACTION_EDIT_HABIT,
    ACTION_PREV_DATE_HABIT,
    ACTION_SHOW_HABIT,
    MODAL_CREATE_HABIT,
    MODAL_DELETE_HABIT,
    MODAL_EDIT_HABIT,
    MODAL_PREVIOUS_HABIT,
    NAME_BLOCK_ID as HABIT_NAME_BLOCK_ID,
    PREV_DATE_BLOCK_ID as HABIT_PREV_DATE_BLOCK_ID,
    PREV_MODE_BLOCK_ID as HABIT_PREV_MODE_BLOCK_ID,
)
from slack_bot.home import (
    MODAL_SETTINGS,
    SETTINGS_ASSIGNMENT_DM_BLOCK_ID,
    SETTINGS_TIMEZONE_BLOCK_ID,
)
from slack_bot.lists import (
    ACTION_ADD_TO_LIST,
    ACTION_CREATE_LIST,
    ACTION_DELETE_LIST,
    ACTION_RENAME_LIST,
    LIST_NAME_BLOCK_ID,
    MODAL_CONFIRM_LIST,
    MODAL_CREATE_LIST,
    MODAL_MOVE_TODO,
    MODAL_RENAME_LIST,
)
from slack_bot.pomodoro import ACTION_AUTO_CYCLE_TIMER, MODAL_CONFIGURE_CYCLE
from slack_bot.reminders import (
    ACTION_DELETE_REMINDER,
    ACTION_EDIT_REMINDER,
    ACTION_FILTER_ACTIVE_REMINDERS,
    ACTION_NEW_REMINDER,
    ACTION_PAUSE_UNTIL_REMINDER,
    DATE_BLOCK_ID,
    MODAL_CREATE_REMINDER,
    MODAL_DELETE_REMINDER,
    MODAL_EDIT_REMINDER,
    MODAL_PAUSE_REMINDER,
    PAUSE_DATE_BLOCK_ID,
    PAUSE_TIME_BLOCK_ID,
    TIME_BLOCK_ID,
    TITLE_BLOCK_ID as REMINDER_TITLE_BLOCK_ID,
)
from slack_bot.shared import (
    ACTION_SHARED_COMPLETE,
    ACTION_SHARED_CREATE,
    ACTION_SHARED_DELETE,
    ACTION_SHARED_NEW_TASK,
    ACTION_SHARED_RENAME,
    CAPTURE_NOTES_BLOCK_ID,
    CAPTURE_TITLE_BLOCK_ID,
    DESTINATION_BLOCK_ID,
    MODAL_SHARED_CAPTURE,
    MODAL_SHARED_CONFIRM,
    MODAL_SHARED_CREATE,
    MODAL_SHARED_RENAME,
    SHORTCUT_ADD_SHARED_TODO,
)
from slack_bot.todos import (
    ACTION_COMPLETE_TODO,
    ACTION_DELETE_TODO,
    ACTION_EDIT_TODO,
    ACTION_MOVE_TODO,
    EDIT_TITLE_BLOCK_ID as TODO_EDIT_TITLE_BLOCK_ID,
    MODAL_ADD_TODO,
    MODAL_DELETE_TODO,
    MODAL_EDIT_TODO,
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

    async def set_timezone(self, zone: str = "Europe/Ljubljana") -> None:
        opened = await self.slack.command("settings")
        self.assertEqual(opened.status, 200)
        modal = self.slack.fake.latest_view(MODAL_SETTINGS)
        saved = await self.slack.submit_modal(
            build_modal_submission(
                modal,
                {
                    SETTINGS_TIMEZONE_BLOCK_ID: zone,
                    SETTINGS_ASSIGNMENT_DM_BLOCK_ID: "muted",
                },
            )
        )
        self.assertEqual(saved.status, 200)

    async def test_help_uses_slash_command_ack(self) -> None:
        result = await self.slack.command("help")

        self.assertEqual(result.status, 200)
        self.assertEqual(result.response["response_type"], "ephemeral")
        self.assertIn("/pbot add", result.response["text"])
        self.assertEqual(self.db.identities.count_documents({}), 0)

    async def test_personal_list_modals_refresh_the_lists_message(self) -> None:
        listing = await self.slack.command("lists")
        blocks = listing.response_post()["blocks"]
        opened = await self.slack.click(
            find_action(blocks, ACTION_CREATE_LIST),
            blocks=blocks,
        )
        self.assertEqual(opened.status, 200)
        create_modal = self.slack.fake.latest_view(MODAL_CREATE_LIST)
        submitted = await self.slack.submit_modal(
            build_modal_submission(
                create_modal,
                {LIST_NAME_BLOCK_ID: "Work"},
            )
        )
        self.assertEqual(submitted.status, 200)
        created = submitted.response_post()
        self.assertTrue(created["replace_original"])
        self.assertIn("Work", blocks_text(created["blocks"]))

        reopened = await self.slack.click(
            find_action(created["blocks"], ACTION_RENAME_LIST),
            blocks=created["blocks"],
        )
        self.assertEqual(reopened.status, 200)
        rename_modal = self.slack.fake.latest_view(MODAL_RENAME_LIST)
        renamed = await self.slack.submit_modal(
            build_modal_submission(
                rename_modal,
                {LIST_NAME_BLOCK_ID: "Projects"},
            )
        )
        self.assertEqual(renamed.status, 200)
        renamed_payload = renamed.response_post()
        self.assertTrue(renamed_payload["replace_original"])
        self.assertIn("Projects", blocks_text(renamed_payload["blocks"]))

        confirmation = await self.slack.click(
            find_action(renamed_payload["blocks"], ACTION_DELETE_LIST),
            blocks=renamed_payload["blocks"],
        )
        self.assertEqual(confirmation.status, 200)
        confirm_modal = self.slack.fake.latest_view(MODAL_CONFIRM_LIST)
        deleted = await self.slack.submit_modal(
            build_modal_submission(confirm_modal)
        )
        self.assertEqual(deleted.status, 200)
        deleted_payload = deleted.response_post()
        self.assertTrue(deleted_payload["replace_original"])
        self.assertNotIn("Projects", blocks_text(deleted_payload["blocks"]))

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

    async def test_todo_modals_refresh_the_list_message(self) -> None:
        await self.set_timezone()
        await self.slack.command("add Original task")
        listing = await self.slack.command("list")
        blocks = listing.response_post()["blocks"]

        opened = await self.slack.click(
            find_action(blocks, ACTION_EDIT_TODO),
            blocks=blocks,
        )
        self.assertEqual(opened.status, 200)
        edit_modal = self.slack.fake.latest_view(MODAL_EDIT_TODO)
        edited = await self.slack.submit_modal(
            build_modal_submission(
                edit_modal,
                {TODO_EDIT_TITLE_BLOCK_ID: "Updated task"},
            )
        )
        self.assertEqual(edited.status, 200)
        edited_payload = edited.response_post()
        self.assertTrue(edited_payload["replace_original"])
        self.assertIn("Updated task", blocks_text(edited_payload["blocks"]))

        opened = await self.slack.click(
            find_action(edited_payload["blocks"], ACTION_MOVE_TODO),
            blocks=edited_payload["blocks"],
        )
        self.assertEqual(opened.status, 200)
        move_modal = self.slack.fake.latest_view(MODAL_MOVE_TODO)
        moved = await self.slack.submit_modal(
            build_modal_submission(move_modal)
        )
        self.assertEqual(moved.status, 200)
        moved_payload = moved.response_post()
        self.assertTrue(moved_payload["replace_original"])
        self.assertIn("Updated task", blocks_text(moved_payload["blocks"]))

        opened = await self.slack.click(
            find_action(moved_payload["blocks"], ACTION_DELETE_TODO),
            blocks=moved_payload["blocks"],
        )
        self.assertEqual(opened.status, 200)
        delete_modal = self.slack.fake.latest_view(MODAL_DELETE_TODO)
        deleted = await self.slack.submit_modal(
            build_modal_submission(delete_modal)
        )
        self.assertEqual(deleted.status, 200)
        deleted_payload = deleted.response_post()
        self.assertTrue(deleted_payload["replace_original"])
        self.assertNotIn("Updated task", blocks_text(deleted_payload["blocks"]))

    async def test_add_task_button_refreshes_the_lists_message(self) -> None:
        listing = await self.slack.command("lists")
        blocks = listing.response_post()["blocks"]
        opened = await self.slack.click(
            find_action(blocks, ACTION_CREATE_LIST),
            blocks=blocks,
        )
        self.assertEqual(opened.status, 200)
        create_modal = self.slack.fake.latest_view(MODAL_CREATE_LIST)
        created = await self.slack.submit_modal(
            build_modal_submission(
                create_modal,
                {LIST_NAME_BLOCK_ID: "Work"},
            )
        )
        self.assertEqual(created.status, 200)
        blocks = created.response_post()["blocks"]

        opened = await self.slack.click(
            find_action(blocks, ACTION_ADD_TO_LIST),
            blocks=blocks,
        )
        self.assertEqual(opened.status, 200)
        add_modal = self.slack.fake.latest_view(MODAL_ADD_TODO)
        submitted = await self.slack.submit_modal(
            build_modal_submission(
                add_modal,
                {TODO_TITLE_BLOCK_ID: "Task from the list button"},
            )
        )
        self.assertEqual(submitted.status, 200)
        payload = submitted.response_post()
        self.assertTrue(payload["replace_original"])
        self.assertIn("1 task", blocks_text(payload["blocks"]))
        self.assertIsNotNone(
            self.db.todos.find_one(
                {
                    "created_by_user_id": self.account(),
                    "title": "Task from the list button",
                }
            )
        )

    async def test_habit_modals_refresh_the_habits_message(self) -> None:
        await self.set_timezone()
        listing = await self.slack.command("habits")
        blocks = listing.response_post()["blocks"]

        opened = await self.slack.click(
            find_action(blocks, ACTION_ADD_HABIT),
            blocks=blocks,
        )
        self.assertEqual(opened.status, 200)
        create_modal = self.slack.fake.latest_view(MODAL_CREATE_HABIT)
        created = await self.slack.submit_modal(
            build_modal_submission(
                create_modal,
                {HABIT_NAME_BLOCK_ID: "Read"},
            )
        )
        self.assertEqual(created.status, 200)
        created_payload = created.response_post()
        self.assertTrue(created_payload["replace_original"])
        self.assertIn("Read", blocks_text(created_payload["blocks"]))

        opened = await self.slack.click(
            find_action(created_payload["blocks"], ACTION_EDIT_HABIT),
            blocks=created_payload["blocks"],
        )
        self.assertEqual(opened.status, 200)
        edit_modal = self.slack.fake.latest_view(MODAL_EDIT_HABIT)
        edited = await self.slack.submit_modal(
            build_modal_submission(
                edit_modal,
                {HABIT_NAME_BLOCK_ID: "Read daily"},
            )
        )
        self.assertEqual(edited.status, 200)
        edited_payload = edited.response_post()
        self.assertTrue(edited_payload["replace_original"])
        self.assertIn("Read daily", blocks_text(edited_payload["blocks"]))

        opened = await self.slack.click(
            find_action(edited_payload["blocks"], ACTION_SHOW_HABIT),
            blocks=edited_payload["blocks"],
        )
        self.assertEqual(opened.status, 200)
        detail_payload = opened.response_post()
        self.assertTrue(detail_payload["replace_original"])
        opened = await self.slack.click(
            find_action(detail_payload["blocks"], ACTION_PREV_DATE_HABIT),
            blocks=detail_payload["blocks"],
        )
        self.assertEqual(opened.status, 200)
        previous_modal = self.slack.fake.latest_view(MODAL_PREVIOUS_HABIT)
        today = datetime.now(ZoneInfo("Europe/Ljubljana")).date().isoformat()
        updated = await self.slack.submit_modal(
            build_modal_submission(
                previous_modal,
                {
                    HABIT_PREV_DATE_BLOCK_ID: today,
                    HABIT_PREV_MODE_BLOCK_ID: "complete",
                },
            )
        )
        self.assertEqual(updated.status, 200)
        updated_payload = updated.response_post()
        self.assertTrue(updated_payload["replace_original"])
        self.assertIn("complete", blocks_text(updated_payload["blocks"]))

        opened = await self.slack.click(
            find_action(updated_payload["blocks"], ACTION_DELETE_HABIT),
            blocks=updated_payload["blocks"],
        )
        self.assertEqual(opened.status, 200)
        delete_modal = self.slack.fake.latest_view(MODAL_DELETE_HABIT)
        deleted = await self.slack.submit_modal(
            build_modal_submission(delete_modal)
        )
        self.assertEqual(deleted.status, 200)
        deleted_payload = deleted.response_post()
        self.assertTrue(deleted_payload["replace_original"])
        self.assertNotIn("Read daily", blocks_text(deleted_payload["blocks"]))

    async def test_reminder_modals_refresh_the_reminders_message(self) -> None:
        await self.set_timezone()
        await self.slack.command("remind Status report")
        create_modal = self.slack.fake.latest_view(MODAL_CREATE_REMINDER)
        created = await self.slack.submit_modal(
            build_modal_submission(
                create_modal,
                {
                    REMINDER_TITLE_BLOCK_ID: "Status report",
                    DATE_BLOCK_ID: "2099-01-01",
                    TIME_BLOCK_ID: "09:00",
                },
            )
        )
        self.assertEqual(created.status, 200)

        listing = await self.slack.command("reminders")
        blocks = listing.response_post()["blocks"]
        opened = await self.slack.click(
            find_action(blocks, ACTION_EDIT_REMINDER),
            blocks=blocks,
        )
        self.assertEqual(opened.status, 200)
        edit_modal = self.slack.fake.latest_view(MODAL_EDIT_REMINDER)
        edited = await self.slack.submit_modal(
            build_modal_submission(
                edit_modal,
                {REMINDER_TITLE_BLOCK_ID: "Updated report"},
            )
        )
        self.assertEqual(edited.status, 200)
        edited_payload = edited.response_post()
        self.assertTrue(edited_payload["replace_original"])
        self.assertIn("Updated report", blocks_text(edited_payload["blocks"]))

        opened = await self.slack.click(
            find_action(edited_payload["blocks"], ACTION_PAUSE_UNTIL_REMINDER),
            blocks=edited_payload["blocks"],
        )
        self.assertEqual(opened.status, 200)
        pause_modal = self.slack.fake.latest_view(MODAL_PAUSE_REMINDER)
        paused = await self.slack.submit_modal(
            build_modal_submission(
                pause_modal,
                {
                    PAUSE_DATE_BLOCK_ID: "2099-01-02",
                    PAUSE_TIME_BLOCK_ID: "09:00",
                },
            )
        )
        self.assertEqual(paused.status, 200)
        paused_payload = paused.response_post()
        self.assertTrue(paused_payload["replace_original"])
        self.assertIn("Paused", blocks_text(paused_payload["blocks"]))

        opened = await self.slack.click(
            find_action(paused_payload["blocks"], ACTION_DELETE_REMINDER),
            blocks=paused_payload["blocks"],
        )
        self.assertEqual(opened.status, 200)
        delete_modal = self.slack.fake.latest_view(MODAL_DELETE_REMINDER)
        deleted = await self.slack.submit_modal(
            build_modal_submission(delete_modal)
        )
        self.assertEqual(deleted.status, 200)
        deleted_payload = deleted.response_post()
        self.assertTrue(deleted_payload["replace_original"])
        self.assertNotIn("Updated report", blocks_text(deleted_payload["blocks"]))

    async def test_new_reminder_button_refreshes_the_reminders_message(self) -> None:
        await self.set_timezone()
        listing = await self.slack.command("reminders")
        blocks = listing.response_post()["blocks"]
        filtered = await self.slack.click(
            find_action(blocks, ACTION_FILTER_ACTIVE_REMINDERS),
            blocks=blocks,
        )
        self.assertEqual(filtered.status, 200)
        blocks = filtered.response_post()["blocks"]
        self.assertIn("Showing: *Active*.", blocks_text(blocks))

        opened = await self.slack.click(
            find_action(blocks, ACTION_NEW_REMINDER),
            blocks=blocks,
        )
        self.assertEqual(opened.status, 200)
        create_modal = self.slack.fake.latest_view(MODAL_CREATE_REMINDER)
        submitted = await self.slack.submit_modal(
            build_modal_submission(
                create_modal,
                {
                    REMINDER_TITLE_BLOCK_ID: "Created from the list button",
                    DATE_BLOCK_ID: "2099-01-01",
                    TIME_BLOCK_ID: "09:00",
                },
            )
        )
        self.assertEqual(submitted.status, 200)
        payload = submitted.response_post()
        self.assertTrue(payload["replace_original"])
        self.assertIn("Showing: *Active*.", blocks_text(payload["blocks"]))
        self.assertIn(
            "Created from the list button",
            blocks_text(payload["blocks"]),
        )

    async def test_timer_auto_cycle_modal_refreshes_the_timer_message(self) -> None:
        started = await self.slack.command("focus 30")
        blocks = started.response_post()["blocks"]
        opened = await self.slack.click(
            find_action(blocks, ACTION_AUTO_CYCLE_TIMER),
            blocks=blocks,
        )
        self.assertEqual(opened.status, 200)
        modal = self.slack.fake.latest_view(MODAL_CONFIGURE_CYCLE)
        saved = await self.slack.submit_modal(build_modal_submission(modal))
        self.assertEqual(saved.status, 200)
        payload = saved.response_post()
        self.assertTrue(payload["replace_original"])
        self.assertIn("Auto-cycle", blocks_text(payload["blocks"]))

    async def test_shared_list_modals_refresh_the_directory_message(self) -> None:
        listing = await self.slack.command("shared")
        blocks = listing.response_post()["blocks"]

        opened = await self.slack.click(
            find_action(blocks, ACTION_SHARED_CREATE),
            blocks=blocks,
        )
        self.assertEqual(opened.status, 200)
        create_modal = self.slack.fake.latest_view(MODAL_SHARED_CREATE)
        created = await self.slack.submit_modal(
            build_modal_submission(
                create_modal,
                {LIST_NAME_BLOCK_ID: "Temp"},
            )
        )
        self.assertEqual(created.status, 200)
        created_payload = created.response_post()
        self.assertTrue(created_payload["replace_original"])
        self.assertIn("Temp", blocks_text(created_payload["blocks"]))

        opened = await self.slack.click(
            find_action(created_payload["blocks"], ACTION_SHARED_RENAME),
            blocks=created_payload["blocks"],
        )
        self.assertEqual(opened.status, 200)
        rename_modal = self.slack.fake.latest_view(MODAL_SHARED_RENAME)
        renamed = await self.slack.submit_modal(
            build_modal_submission(
                rename_modal,
                {LIST_NAME_BLOCK_ID: "Renamed"},
            )
        )
        self.assertEqual(renamed.status, 200)
        renamed_payload = renamed.response_post()
        self.assertTrue(renamed_payload["replace_original"])
        self.assertIn("Renamed", blocks_text(renamed_payload["blocks"]))

        opened = await self.slack.click(
            find_action(renamed_payload["blocks"], ACTION_SHARED_DELETE),
            blocks=renamed_payload["blocks"],
        )
        self.assertEqual(opened.status, 200)
        confirm_modal = self.slack.fake.latest_view(MODAL_SHARED_CONFIRM)
        deleted = await self.slack.submit_modal(
            build_modal_submission(confirm_modal)
        )
        self.assertEqual(deleted.status, 200)
        deleted_payload = deleted.response_post()
        self.assertTrue(deleted_payload["replace_original"])
        self.assertNotIn("Renamed", blocks_text(deleted_payload["blocks"]))

    async def test_shared_new_task_refreshes_the_directory_message(self) -> None:
        listing = await self.slack.command("shared")
        blocks = listing.response_post()["blocks"]
        opened = await self.slack.click(
            find_action(blocks, ACTION_SHARED_CREATE),
            blocks=blocks,
        )
        self.assertEqual(opened.status, 200)
        create_modal = self.slack.fake.latest_view(MODAL_SHARED_CREATE)
        created = await self.slack.submit_modal(
            build_modal_submission(
                create_modal,
                {LIST_NAME_BLOCK_ID: "Roadmap"},
            )
        )
        self.assertEqual(created.status, 200)
        directory = created.response_post()
        parent = self.db.slack_shared_lists.find_one(
            {"team": TEAM, "channel": CHANNEL, "name": "Roadmap"}
        )
        self.assertIsNotNone(parent)

        opened = await self.slack.click(
            find_action(directory["blocks"], ACTION_SHARED_NEW_TASK),
            blocks=directory["blocks"],
        )
        self.assertEqual(opened.status, 200)
        capture_modal = self.slack.fake.latest_view(MODAL_SHARED_CAPTURE)
        submitted = await self.slack.submit_modal(
            build_modal_submission(
                capture_modal,
                {
                    CAPTURE_TITLE_BLOCK_ID: "Task from the shared list",
                    CAPTURE_NOTES_BLOCK_ID: "Captured from the directory",
                    DESTINATION_BLOCK_ID: str(parent["_id"]),
                },
            )
        )
        self.assertEqual(submitted.status, 200)
        payload = submitted.response_post()
        self.assertTrue(payload["replace_original"])
        self.assertIn("1 task", blocks_text(payload["blocks"]))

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
        refreshed_directory = created_list.response_post()
        self.assertTrue(refreshed_directory["replace_original"])
        self.assertIn("Roadmap", blocks_text(refreshed_directory["blocks"]))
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
