from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
MONGO_URI = "mongodb://slack-user:db-password-secret@localhost:27017/slack_test"
BOT_TOKEN = "xoxb-secret-bot-token"
APP_TOKEN = "xapp-secret-app-token"
VALID_ENV = {
    "MONGO_URI": MONGO_URI,
    "SLACK_BOT_TOKEN": BOT_TOKEN,
    "SLACK_APP_TOKEN": APP_TOKEN,
}


class FakeAsyncApp:
    instances: list["FakeAsyncApp"] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.events: list[str] = []
        self.commands: list[str] = []
        self.shortcuts: list[str] = []
        self.views: list[str] = []
        self.actions: list[str] = []
        self.handlers = {}
        FakeAsyncApp.instances.append(self)

    def event(self, name: str):
        def decorator(handler):
            self.events.append(name)
            self.handlers[name] = handler
            return handler

        return decorator

    def command(self, name: str):
        def decorator(handler):
            self.commands.append(name)
            self.handlers[f"command:{name}"] = handler
            return handler

        return decorator

    def shortcut(self, constraint: str):
        def decorator(handler):
            self.shortcuts.append(constraint)
            self.handlers[f"shortcut:{constraint}"] = handler
            return handler

        return decorator

    def view(self, constraint: str):
        def decorator(handler):
            self.views.append(constraint)
            self.handlers[f"view:{constraint}"] = handler
            return handler

        return decorator

    def action(self, constraint: str):
        def decorator(handler):
            self.actions.append(constraint)
            self.handlers[f"action:{constraint}"] = handler
            return handler

        return decorator


class FakeSocketModeHandler:
    instances: list["FakeSocketModeHandler"] = []
    start_error: BaseException | None = None

    def __init__(self, app, app_token: str, events: list[str] | None = None):
        self.app = app
        self.app_token = app_token
        self.started = False
        self.closed = False
        self.events = events if events is not None else []
        FakeSocketModeHandler.instances.append(self)

    async def start_async(self) -> None:
        self.started = True
        self.events.append("socket.start")
        if self.start_error is not None:
            raise self.start_error

    async def close_async(self) -> None:
        self.closed = True
        self.events.append("socket.close")


class FakeMongoClient:
    instances: list["FakeMongoClient"] = []

    def __init__(self, uri: str, events: list[str] | None = None, **kwargs):
        self.uri = uri
        self.kwargs = kwargs
        self.closed = False
        self.default_database = None
        self.database = None
        self.events = events if events is not None else []
        FakeMongoClient.instances.append(self)

    def get_default_database(self, default=None):
        self.default_database = default
        self.database = MagicMock(name="mongo_db")
        return self.database

    def close(self) -> None:
        self.closed = True
        self.events.append("mongo.close")


class FakeSlackClient:
    def __init__(self):
        self.published: list[dict] = []
        self.posted: list[dict] = []
        self.opened: list[dict] = []

    async def views_open(self, **kwargs):
        self.opened.append(kwargs)
        return {"ok": True}

    async def views_publish(self, **kwargs):
        self.published.append(kwargs)
        return {"ok": True}

    async def chat_postMessage(self, **kwargs):
        self.posted.append(kwargs)
        return {"ok": True}


class FakeAck:
    def __init__(self):
        self.calls: list[dict] = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)


class SlackSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        FakeAsyncApp.instances = []
        FakeSocketModeHandler.instances = []
        FakeSocketModeHandler.start_error = None
        FakeMongoClient.instances = []

    def test_slack_env_file_is_separate_from_discord(self) -> None:
        from config.mongo_env import MongoSettings
        from config.slack_env import SlackSettings, load_settings

        self.assertEqual(SlackSettings.model_config["env_file"], ROOT / ".env.slack")
        self.assertEqual(MongoSettings.model_config["env_file"], ROOT / ".env")
        with tempfile.TemporaryDirectory() as directory:
            slack_env = Path(directory) / ".env.slack"
            discord_env = Path(directory) / ".env"
            slack_env.write_text(
                "\n".join(f"{key}={value}" for key, value in VALID_ENV.items()),
                encoding="utf-8",
            )
            discord_uri = "mongodb://localhost:27017/discord_test"
            discord_env.write_text(f"MONGO_URI={discord_uri}\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True), patch.dict(
                SlackSettings.model_config, {"env_file": slack_env}
            ):
                settings = load_settings()
                self.assertEqual(settings.mongo_uri, MONGO_URI)
                self.assertEqual(settings.slack_bot_token.get_secret_value(), BOT_TOKEN)
                self.assertEqual(settings.slack_app_token.get_secret_value(), APP_TOKEN)
                self.assertEqual(MongoSettings(_env_file=discord_env).mongo_uri, discord_uri)
                slack_env.unlink()
                with self.assertRaises(RuntimeError):
                    load_settings()

    def test_missing_tokens_are_reported_without_secrets(self) -> None:
        from config.slack_env import load_settings

        with patch.dict(os.environ, {"MONGO_URI": MONGO_URI}, clear=True):
            with self.assertRaises(RuntimeError) as caught:
                load_settings()

        message = str(caught.exception)
        self.assertIn("SLACK_BOT_TOKEN", message.upper())
        self.assertIn("SLACK_APP_TOKEN", message.upper())
        self.assertNotIn("db-password-secret", message)
        self.assertIsNone(caught.exception.__cause__)

    def test_redacted_configuration_errors_and_reprs(self) -> None:
        from config.slack_env import SlackSettings, load_settings

        with patch.dict(
            os.environ,
            {"MONGO_URI": MONGO_URI, "SLACK_BOT_TOKEN": BOT_TOKEN},
            clear=True,
        ):
            with self.assertRaises(ValidationError) as caught:
                SlackSettings(_env_file=None)
        validation_text = str(caught.exception)
        self.assertNotIn(BOT_TOKEN, validation_text)
        self.assertNotIn("db-password-secret", validation_text)
        self.assertIn("SLACK_APP_TOKEN", validation_text.upper())

        with patch.dict(
            os.environ,
            {
                "MONGO_URI": MONGO_URI,
                "SLACK_BOT_TOKEN": BOT_TOKEN,
                "SLACK_APP_TOKEN": "   ",
            },
            clear=True,
        ):
            with self.assertRaises(RuntimeError) as runtime_error:
                load_settings()
        error_text = str(runtime_error.exception)
        self.assertIn("SLACK_APP_TOKEN", error_text.upper())
        self.assertNotIn(BOT_TOKEN, error_text)
        self.assertNotIn("db-password-secret", error_text)
        self.assertIsNone(runtime_error.exception.__cause__)

        settings = SlackSettings(
            _env_file=None,
            mongo_uri=MONGO_URI,
            slack_bot_token=BOT_TOKEN,
            slack_app_token=APP_TOKEN,
        )
        for rendered in (repr(settings), str(settings)):
            self.assertNotIn(BOT_TOKEN, rendered)
            self.assertNotIn(APP_TOKEN, rendered)
            self.assertNotIn("db-password-secret", rendered)
        dumped = settings.model_dump_json()
        self.assertNotIn(BOT_TOKEN, dumped)
        self.assertNotIn(APP_TOKEN, dumped)
        self.assertNotIn("db-password-secret", dumped)
        self.assertEqual(settings.slack_bot_token.get_secret_value(), BOT_TOKEN)
        self.assertEqual(settings.slack_app_token.get_secret_value(), APP_TOKEN)

    def test_requires_no_discord_or_openai_configuration(self) -> None:
        from config.slack_env import load_settings

        with patch.dict(os.environ, VALID_ENV, clear=True):
            settings = load_settings()
        self.assertEqual(settings.mongo_uri, MONGO_URI)
        self.assertEqual(settings.slack_bot_token.get_secret_value(), BOT_TOKEN)
        self.assertEqual(settings.slack_app_token.get_secret_value(), APP_TOKEN)

        code = (
            "import sys; "
            "from config.slack_env import load_settings; "
            "import slack_bot.app; "
            "load_settings(); "
            "assert 'discord' not in sys.modules; "
            "assert 'openai' not in sys.modules; "
            "assert 'config.env' not in sys.modules"
        )
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("DISCORD", "OPENAI"))
        }
        env.update(VALID_ENV)
        completed = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_cli_configuration_error_is_redacted(self) -> None:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("DISCORD", "OPENAI", "SLACK", "MONGO"))
        }
        env.update(
            {
                "MONGO_URI": MONGO_URI,
                "SLACK_BOT_TOKEN": BOT_TOKEN,
                "SLACK_APP_TOKEN": "   ",
            }
        )
        completed = subprocess.run(
            [sys.executable, "-m", "slack_bot.app"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        output = completed.stdout + completed.stderr
        self.assertNotEqual(completed.returncode, 0)
        self.assertNotIn(BOT_TOKEN, output)
        self.assertNotIn("db-password-secret", output)
        self.assertIn("SLACK_APP_TOKEN", output.upper())


class SlackManifestTests(unittest.TestCase):
    def test_manifest_enables_socket_mode_home_interactivity_and_scopes(self) -> None:
        manifest = json.loads(
            (ROOT / "slack_bot" / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            manifest["oauth_config"]["scopes"]["bot"],
            [
                "commands",
                "chat:write",
                "users:read",
                "channels:read",
                "groups:read",
            ],
        )
        self.assertTrue(manifest["features"]["app_home"]["home_tab_enabled"])
        self.assertTrue(manifest["features"]["app_home"]["messages_tab_enabled"])
        self.assertTrue(
            manifest["features"]["app_home"]["messages_tab_read_only_enabled"]
        )
        self.assertTrue(manifest["settings"]["socket_mode_enabled"])
        self.assertTrue(manifest["settings"]["interactivity"]["is_enabled"])
        self.assertIn(
            "app_home_opened",
            manifest["settings"]["event_subscriptions"]["bot_events"],
        )

    def test_manifest_registers_pbot_once(self) -> None:
        manifest = json.loads(
            (ROOT / "slack_bot" / "manifest.json").read_text(encoding="utf-8")
        )
        commands = manifest["features"]["slash_commands"]
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0]["command"], "/pbot")
        self.assertTrue(commands[0]["url"].startswith("https://"))
        self.assertTrue(commands[0]["description"].strip())
        self.assertEqual(
            commands[0]["usage_hint"],
            "add [title] | list | lists | today | remind [text] | reminders | habits | focus [minutes] | break [minutes] | timer | shared | settings | help",
        )
        shortcuts = manifest["features"]["shortcuts"]
        self.assertEqual(
            shortcuts,
            [
                {
                    "name": "Add to Personal Todo",
                    "callback_id": "add_personal_todo",
                    "description": "Save a message as a private personal task",
                    "type": "message",
                },
                {
                    "name": "Create Reminder",
                    "callback_id": "create_slack_reminder",
                    "description": "Schedule a private reminder",
                    "type": "message",
                },
                {
                    "name": "Start Pomodoro",
                    "callback_id": "start_slack_pomodoro",
                    "description": "Start a private focus timer",
                    "type": "message",
                },
                {
                    "name": "Add to Todo",
                    "callback_id": "add_shared_todo",
                    "description": "Create a task in this channel's shared list",
                    "type": "message",
                },
            ],
        )


class SlackAppFactoryTests(unittest.TestCase):
    def test_create_app_uses_bot_token_with_async_app(self) -> None:
        from slack_bolt.async_app import AsyncApp

        from config.slack_env import SlackSettings
        from slack_bot.app import create_app

        settings = SlackSettings(
            _env_file=None,
            mongo_uri=MONGO_URI,
            slack_bot_token=BOT_TOKEN,
            slack_app_token=APP_TOKEN,
        )
        app = create_app(settings, MagicMock())
        self.assertIsInstance(app, AsyncApp)
        self.assertEqual(app.client.token, BOT_TOKEN)

    def test_create_app_registers_implemented_listeners_once(self) -> None:
        from config.slack_env import SlackSettings
        from slack_bot import app as slack_app

        settings = SlackSettings(
            _env_file=None,
            mongo_uri=MONGO_URI,
            slack_bot_token=BOT_TOKEN,
            slack_app_token=APP_TOKEN,
        )
        with patch.object(slack_app, "AsyncApp", FakeAsyncApp):
            app = slack_app.create_app(settings, MagicMock())
        self.assertEqual(app.commands, ["/pbot"])
        self.assertEqual(
            app.shortcuts,
            [
                "add_personal_todo",
                "create_slack_reminder",
                "start_slack_pomodoro",
                "add_shared_todo",
            ],
        )
        self.assertEqual(
            app.views,
            [
                "add_personal_todo_modal",
                "settings_modal",
                "edit_personal_todo_modal",
                "confirm_delete_personal_todo_modal",
                "create_personal_list_modal",
                "rename_personal_list_modal",
                "confirm_personal_list_modal",
                "move_personal_todo_modal",
                "create_slack_reminder_modal",
                "edit_slack_reminder_modal",
                "delete_slack_reminder_modal",
                "pause_slack_reminder_modal",
                "create_slack_habit_modal",
                "edit_slack_habit_modal",
                "delete_slack_habit_modal",
                "mark_previous_slack_habit_modal",
                "configure_slack_pomodoro_modal",
                "create_shared_list_modal",
                "rename_shared_list_modal",
                "confirm_shared_list_modal",
                "capture_shared_task_modal",
                "search_shared_tasks_modal",
                "edit_shared_task_modal",
                "delete_shared_task_modal",
                "assign_shared_task_modal",
                "workspace_settings_modal",
            ],
        )
        self.assertCountEqual(
            app.actions,
            [
                "complete_personal_todo",
                "reopen_personal_todo",
                "edit_personal_todo",
                "delete_personal_todo",
                "previous_personal_todo_page",
                "next_personal_todo_page",
                "filter_all_personal_todos",
                "filter_today_personal_todos",
                "filter_overdue_personal_todos",
                "filter_completed_personal_todos",
                "move_personal_todo",
                "create_personal_list",
                "rename_personal_list",
                "clear_personal_list",
                "delete_personal_list",
                "previous_personal_list_page",
                "next_personal_list_page",
                "show_slack_reminder",
                "edit_slack_reminder",
                "duplicate_slack_reminder",
                "pause_slack_reminder",
                "pause_until_slack_reminder",
                "resume_slack_reminder",
                "delete_slack_reminder",
                "back_to_slack_reminders",
                "previous_slack_reminder_page",
                "next_slack_reminder_page",
                "show_home_todos",
                "show_home_timer",
                "show_slack_habits",
                "add_slack_habit",
                "previous_slack_habit_page",
                "next_slack_habit_page",
                "back_to_slack_habits",
                "show_slack_habit",
                "edit_slack_habit",
                "delete_slack_habit",
                "mark_slack_habit",
                "mark_previous_slack_habit",
                "refresh_slack_pomodoro",
                "pause_slack_pomodoro",
                "resume_slack_pomodoro",
                "extend_slack_pomodoro",
                "stop_slack_pomodoro",
                "restart_slack_pomodoro",
                "auto_cycle_slack_pomodoro",
                "show_home_assigned",
                "open_workspace_settings",
                "open_shared_lists",
                "previous_shared_list_page",
                "next_shared_list_page",
                "create_shared_list",
                "search_shared_tasks",
                "rename_shared_list",
                "clear_shared_list",
                "delete_shared_list",
                "edit_shared_task",
                "delete_shared_task",
                "assign_shared_task",
                "complete_shared_task",
                "reopen_shared_task",
                "start_shared_task",
                "todo_shared_task",
            ],
        )
        self.assertEqual(app.events, ["app_home_opened"])


class SlackSplitCommandTests(unittest.TestCase):
    def test_split_command(self) -> None:
        from slack_bot.app import split_command

        self.assertEqual(
            split_command("  ADD  Call Sam about Friday "),
            ("add", "Call Sam about Friday"),
        )
        self.assertEqual(split_command("add"), ("add", ""))
        self.assertEqual(split_command(""), ("help", ""))
        self.assertEqual(split_command("  \t  "), ("help", ""))
        self.assertEqual(split_command("  Add   two  spaces  "), ("add", "two  spaces"))


class SlackRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        FakeAsyncApp.instances = []

    def _context(self, team_id, user_id, verified_team, verified_user):
        from slack_bolt.authorization import AuthorizeResult
        from slack_bolt.context.async_context import AsyncBoltContext

        return AsyncBoltContext(
            {
                "team_id": team_id,
                "user_id": user_id,
                "authorize_result": AuthorizeResult(
                    enterprise_id=None,
                    team_id=verified_team,
                    user_id=verified_user,
                ),
            }
        )

    def _invalid_contexts(self, team: str, user: str) -> list:
        from slack_bolt.context.async_context import AsyncBoltContext

        return [
            self._context(None, user, team, user),
            self._context(team, None, team, None),
            self._context(team, user, None, user),
            self._context("T99999999", user, team, user),
            self._context(team, "U99999999", team, user),
            AsyncBoltContext({"team_id": team, "user_id": user}),
        ]

    def _app(self, db=None):
        from config.slack_env import SlackSettings
        from slack_bot import app as slack_app

        settings = SlackSettings(
            _env_file=None,
            mongo_uri=MONGO_URI,
            slack_bot_token=BOT_TOKEN,
            slack_app_token=APP_TOKEN,
        )
        with patch.object(slack_app, "AsyncApp", FakeAsyncApp):
            return slack_app.create_app(settings, db)

    async def test_slash_command_returns_private_help_for_known_and_unknown_input(self) -> None:
        from todo_fixtures import create_test_db

        db = create_test_db(self)
        app = self._app(db)
        handler = app.handlers["command:/pbot"]
        team, user = "T01234567", "U01234567"
        context = self._context(team, user, team, user)

        for text in ("", "help", "  HELP  ", "unknown"):
            with self.subTest(text=text):
                ack = FakeAck()
                await handler(
                    ack=ack,
                    command={"text": text, "team_id": team, "user_id": user},
                    context=context,
                )
                self.assertEqual(len(ack.calls), 1)
                call = ack.calls[0]
                self.assertEqual(call["response_type"], "ephemeral")
                self.assertTrue(call["text"])
                blocks = call["blocks"]
                self.assertTrue(blocks)
                self.assertLessEqual(len(blocks), 50)
                rendered = json.dumps(call, ensure_ascii=False).lower()
                self.assertIn("/pbot help", rendered)
                self.assertIn("/pbot add", rendered)
                self.assertIn("/pbot list", rendered)
                self.assertIn("/pbot lists", rendered)
                self.assertIn("/pbot today", rendered)
                self.assertIn("/pbot remind", rendered)
                self.assertIn("/pbot reminders", rendered)
                self.assertIn("/pbot habits", rendered)
                self.assertIn("/pbot focus", rendered)
                self.assertIn("/pbot break", rendered)
                self.assertIn("/pbot timer", rendered)
                self.assertIn("/pbot shared", rendered)
                self.assertIn("/pbot settings", rendered)
                self.assertIn("add to personal todo", rendered)
                self.assertIn("add to todo", rendered)
                self.assertIn("create reminder", rendered)
                self.assertIn("start pomodoro", rendered)

        self.assertEqual(db.identities.count_documents({}), 0)
        self.assertEqual(db.todo_lists.count_documents({}), 0)
        self.assertEqual(db.todos.count_documents({}), 0)

    async def test_slash_command_rejects_unverified_context_without_ack(self) -> None:
        app = self._app(MagicMock())
        handler = app.handlers["command:/pbot"]
        team, user = "T01234567", "U01234567"

        for invalid in self._invalid_contexts(team, user):
            with self.subTest(context=invalid):
                ack = FakeAck()
                with self.assertRaisesRegex(ValueError, "Verified Slack"):
                    await handler(
                        ack=ack,
                        command={"text": "help", "team_id": team, "user_id": user},
                        context=invalid,
                    )
                self.assertEqual(ack.calls, [])

    async def test_publish_home_renders_empty_state_for_new_visitor_without_writes(self) -> None:
        from todo_fixtures import create_test_db

        from slack_bot.home import MAX_HOME_BLOCKS, publish_home

        db = create_test_db(self)
        client = FakeSlackClient()
        team, user = "T01234567", "U01234567"

        await publish_home(client, db, team, user)

        self.assertEqual(len(client.published), 1)
        call = client.published[0]
        self.assertEqual(call["user_id"], user)
        self.assertEqual(call["view"]["type"], "home")
        blocks = call["view"]["blocks"]
        self.assertTrue(blocks)
        self.assertLessEqual(len(blocks), MAX_HOME_BLOCKS)
        self.assertLessEqual(len(blocks), 100)
        self.assertTrue(all(isinstance(block, dict) and block.get("type") for block in blocks))
        rendered = json.dumps(blocks, ensure_ascii=False).lower()
        self.assertIn("/pbot help", rendered)
        self.assertEqual(client.posted, [])
        self.assertEqual(db.identities.count_documents({}), 0)
        self.assertEqual(db.todo_lists.count_documents({}), 0)
        self.assertEqual(db.todos.count_documents({}), 0)

    async def test_publish_home_uses_read_only_owner_lookup_on_each_refresh(self) -> None:
        from slack_bot import home as slack_home

        db = MagicMock(name="db")
        client = FakeSlackClient()
        team, user = "T01234567", "U01234567"
        with patch.object(slack_home, "owner", new=AsyncMock(return_value=None)) as lookup:
            await slack_home.publish_home(client, db, team, user)
            await slack_home.publish_home(client, db, team, user)

        self.assertEqual(
            lookup.await_args_list,
            [
                unittest.mock.call(db, team, user, create=False),
                unittest.mock.call(db, team, user, create=False),
            ],
        )
        self.assertEqual(len(client.published), 2)
        self.assertTrue(all(call["user_id"] == user for call in client.published))
        self.assertEqual(client.posted, [])

    async def test_home_listener_rejects_unverified_context_without_publishing(self) -> None:
        import slack_bot.app as slack_app

        app = self._app(MagicMock())
        handler = app.handlers["app_home_opened"]
        team, user = "T01234567", "U01234567"
        client = FakeSlackClient()
        with patch.object(slack_app, "publish_home", new=AsyncMock()) as publish:
            for invalid in self._invalid_contexts(team, user):
                with self.subTest(context=invalid):
                    with self.assertRaisesRegex(ValueError, "Verified Slack"):
                        await handler(invalid, client)
            publish.assert_not_awaited()
        self.assertEqual(client.published, [])
        self.assertEqual(client.posted, [])


class SlackIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_identity_scope(self) -> None:
        from bson import ObjectId
        from slack_bolt.authorization import AuthorizeResult
        from slack_bolt.context.async_context import AsyncBoltContext
        from todo_fixtures import create_test_db

        from config.slack_env import SlackSettings
        from services.account_service import account_id, owner_account_id
        from services.todo_service import (
            create_in_list,
            default_personal_list,
            list_personal,
        )
        from slack_bot import app as slack_app
        from slack_bot.identity import owner

        db = create_test_db(self)
        team = "T01234567"
        user = "U01234567"

        self.assertIsNone(await owner(db, team, user, create=False))
        self.assertEqual(db.identities.count_documents({}), 0)
        self.assertEqual(db.todo_lists.count_documents({}), 0)

        account = await owner(db, team, user, create=True)
        self.assertIsInstance(account, ObjectId)
        self.assertEqual(await owner(db, team, user, create=False), account)
        self.assertEqual(await owner(db, team, user, create=True), account)
        self.assertEqual(
            db.identities.find_one(
                {"_id": {"issuer": "slack", "subject": f"{team}:{user}"}}
            )["account_id"],
            account,
        )
        self.assertEqual(db.todo_lists.count_documents({}), 0)

        other_user = await owner(db, team, "U99999999", create=True)
        other_team = await owner(db, "T99999999", user, create=True)
        self.assertEqual(len({account, other_user, other_team}), 3)

        discord_account = owner_account_id(db, 123456789012345678, create=True)
        mcp_account = account_id(db, "local", f"{team}:{user}", create=True)
        self.assertNotIn(account, (discord_account, mcp_account))
        discord_list = default_personal_list(db, discord_account, create=True)
        mcp_list = default_personal_list(db, mcp_account, create=True)
        create_in_list(db, discord_list, "discord-request", "Discord task", None, None)
        create_in_list(db, mcp_list, "mcp-request", "MCP task", None, None)
        self.assertEqual(list_personal(db, account), [])

        settings = SlackSettings(
            _env_file=None,
            mongo_uri=MONGO_URI,
            slack_bot_token=BOT_TOKEN,
            slack_app_token=APP_TOKEN,
        )
        with patch.object(slack_app, "AsyncApp", FakeAsyncApp):
            app = slack_app.create_app(settings, db)
        handler = app.handlers["app_home_opened"]

        def context(team_id, user_id, verified_team, verified_user):
            return AsyncBoltContext(
                {
                    "team_id": team_id,
                    "user_id": user_id,
                    "authorize_result": AuthorizeResult(
                        enterprise_id=None,
                        team_id=verified_team,
                        user_id=verified_user,
                    ),
                }
            )

        invalid_contexts = [
            context(None, user, team, user),
            context(team, None, team, None),
            context(team, user, None, user),
            context("T99999999", user, team, user),
            context(team, "U99999999", team, user),
            AsyncBoltContext({"team_id": team, "user_id": user}),
        ]
        client = FakeSlackClient()
        with patch.object(slack_app, "publish_home", new=AsyncMock()) as publish:
            for invalid in invalid_contexts:
                with self.subTest(context=invalid):
                    with self.assertRaisesRegex(ValueError, "Verified Slack"):
                        await handler(invalid, client)
            publish.assert_not_awaited()

            await handler(context(team, user, team, user), client)
            publish.assert_awaited_once_with(client, db, team, user)


class SlackAppStartupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        FakeAsyncApp.instances = []
        FakeSocketModeHandler.instances = []
        FakeSocketModeHandler.start_error = None
        FakeMongoClient.instances = []

    async def test_main_starts_and_closes_socket_handler_and_mongo_client(self) -> None:
        import slack_bot.app as slack_app
        from config.mongo_env import DEFAULT_MONGO_DB

        events: list[str] = []
        original_handler_init = FakeSocketModeHandler.__init__
        original_mongo_init = FakeMongoClient.__init__

        def handler_init(self, *args, **kwargs):
            kwargs["events"] = events
            original_handler_init(self, *args, **kwargs)

        def mongo_init(self, *args, **kwargs):
            kwargs["events"] = events
            original_mongo_init(self, *args, **kwargs)

        with patch.dict(os.environ, VALID_ENV, clear=True), \
                patch.object(slack_app, "AsyncApp", FakeAsyncApp), \
                patch.object(slack_app, "AsyncSocketModeHandler", FakeSocketModeHandler), \
                patch.object(slack_app, "MongoClient", FakeMongoClient), \
                patch.object(FakeSocketModeHandler, "__init__", handler_init), \
                patch.object(FakeMongoClient, "__init__", mongo_init):
            with patch.object(
                slack_app,
                "ensure_mcp_indexes",
                side_effect=lambda _db: events.append("indexes.init"),
            ) as ensure_indexes:
                await slack_app.main()

        self.assertEqual(len(FakeAsyncApp.instances), 1)
        app = FakeAsyncApp.instances[0]
        self.assertEqual(app.kwargs["token"], BOT_TOKEN)
        self.assertIn("app_home_opened", app.events)

        self.assertEqual(len(FakeSocketModeHandler.instances), 1)
        handler = FakeSocketModeHandler.instances[0]
        self.assertIs(handler.app, app)
        self.assertEqual(handler.app_token, APP_TOKEN)
        self.assertTrue(handler.started)
        self.assertTrue(handler.closed)

        self.assertEqual(len(FakeMongoClient.instances), 1)
        client = FakeMongoClient.instances[0]
        self.assertEqual(client.uri, MONGO_URI)
        self.assertEqual(client.default_database, DEFAULT_MONGO_DB)
        ensure_indexes.assert_called_once_with(client.database)
        self.assertTrue(client.closed)
        self.assertEqual(
            events,
            ["indexes.init", "socket.start", "socket.close", "mongo.close"],
        )

    async def test_main_closes_resources_when_socket_start_fails_without_logging_secrets(self) -> None:
        import traceback

        import slack_bot.app as slack_app

        FakeSocketModeHandler.start_error = RuntimeError(
            f"{APP_TOKEN} response_token=response-secret "
            "response_url=https://hooks.slack.com/secret "
            "task private-title db-password-secret"
        )
        with patch.dict(os.environ, VALID_ENV, clear=True), \
                patch.object(slack_app, "AsyncApp", FakeAsyncApp), \
                patch.object(slack_app, "AsyncSocketModeHandler", FakeSocketModeHandler), \
                patch.object(slack_app, "MongoClient", FakeMongoClient), \
                self.assertLogs("slack_bot", level="DEBUG") as captured:
            with self.assertRaises(RuntimeError) as caught:
                await slack_app.main()

        output = "\n".join(captured.output)
        exception = caught.exception
        rendered_traceback = "".join(
            traceback.format_exception(type(exception), exception, exception.__traceback__)
        )
        for secret in (
            APP_TOKEN,
            BOT_TOKEN,
            "response-secret",
            "response_url",
            "private-title",
            "db-password-secret",
        ):
            self.assertNotIn(secret, output)
            self.assertNotIn(secret, str(exception))
            self.assertNotIn(secret, rendered_traceback)
        self.assertEqual(str(exception), "Slack socket handler failed")
        self.assertIsNone(exception.__cause__)
        self.assertTrue(exception.__suppress_context__)
        self.assertTrue(FakeSocketModeHandler.instances[0].closed)
        self.assertTrue(FakeMongoClient.instances[0].closed)

    async def test_main_closes_resources_on_cancellation(self) -> None:
        import slack_bot.app as slack_app

        FakeSocketModeHandler.start_error = asyncio.CancelledError()
        with patch.dict(os.environ, VALID_ENV, clear=True), \
                patch.object(slack_app, "AsyncApp", FakeAsyncApp), \
                patch.object(slack_app, "AsyncSocketModeHandler", FakeSocketModeHandler), \
                patch.object(slack_app, "MongoClient", FakeMongoClient):
            with self.assertRaises(asyncio.CancelledError):
                await slack_app.main()

        self.assertTrue(FakeSocketModeHandler.instances[0].closed)
        self.assertTrue(FakeMongoClient.instances[0].closed)


if __name__ == "__main__":
    unittest.main()
