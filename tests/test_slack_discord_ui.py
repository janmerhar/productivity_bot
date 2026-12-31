import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from bson import ObjectId
from pymongo.errors import PyMongoError
from slack_sdk.errors import SlackApiError
from todo_fixtures import create_test_db

from services import connected_todos as connected
from services import slack_discord_links as links
from slack_bot import discord_link as link_ui


TEAM = "T1"
USER = "U1"
ACTOR = (TEAM, USER)
DISCORD = 101
MONGO_URI = "mongodb://localhost:27017/test"


class FakeAsyncApp:
    instances: list["FakeAsyncApp"] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.actions = []
        self.views = []
        self.handlers = {}
        FakeAsyncApp.instances.append(self)

    def action(self, constraint):
        def decorator(handler):
            self.actions.append(constraint)
            self.handlers[f"action:{constraint}"] = handler
            return handler

        return decorator

    def view(self, constraint):
        def decorator(handler):
            self.views.append(constraint)
            self.handlers[f"view:{constraint}"] = handler
            return handler

        return decorator

    def command(self, name):
        def decorator(handler):
            self.handlers[f"command:{name}"] = handler
            return handler

        return decorator

    def shortcut(self, constraint):
        def decorator(handler):
            self.handlers[f"shortcut:{constraint}"] = handler
            return handler

        return decorator

    def event(self, name):
        def decorator(handler):
            self.handlers[name] = handler
            return handler

        return decorator


class FakeAck:
    def __init__(self, events=None):
        self.calls = []
        self.events = events

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.events is not None:
            self.events.append("ack")


class FakeSlackClient:
    def __init__(self):
        self.opened = []
        self.updated = []
        self.published = []
        self.posted = []
        self._next_view = 0
        self.fail_first_hash_update = False

    async def views_open(self, **kwargs):
        self.opened.append(kwargs)
        self._next_view += 1
        return {
            "ok": True,
            "view": {
                "id": f"V{self._next_view}",
                "hash": f"H{self._next_view}",
            },
        }

    async def views_update(self, **kwargs):
        if self.fail_first_hash_update and "hash" in kwargs:
            self.fail_first_hash_update = False
            raise SlackApiError("hash_conflict", {"ok": False, "error": "hash_conflict"})
        self.updated.append(kwargs)
        return {"ok": True}

    async def views_publish(self, **kwargs):
        self.published.append(kwargs)
        return {"ok": True}

    async def chat_postMessage(self, **kwargs):
        self.posted.append(kwargs)
        return {"ok": True}


class FakeRespond:
    def __init__(self):
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)


def slack_context(team=TEAM, user=USER):
    from slack_bolt.authorization import AuthorizeResult
    from slack_bolt.context.async_context import AsyncBoltContext

    return AsyncBoltContext(
        {
            "team_id": team,
            "user_id": user,
            "authorize_result": AuthorizeResult(
                enterprise_id=None,
                team_id=team,
                user_id=user,
            ),
        }
    )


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


def activate(db, *, team=TEAM, user=USER, discord_id=DISCORD, list_id=None):
    if list_id is None:
        list_id = seed_list(db, discord_id, name="Work", list_type="custom")
    key, code = links.issue(db, team, user)
    assert links.claim(db, code, discord_id) is not None
    assert links.select_list(db, key, discord_id, list_id)
    assert links.approve(db, key, team, user)
    return key, list_id


class SlackDiscordUiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = create_test_db(self)
        links.ensure_link_indexes(self.db)
        FakeAsyncApp.instances = []

    def _settings(self, enabled=True):
        from config.slack_env import SlackSettings

        return SlackSettings(
            _env_file=None,
            mongo_uri=MONGO_URI,
            slack_bot_token="xoxb-test",
            slack_app_token="xapp-test",
            slack_discord_linking=enabled,
        )

    def _app(self, enabled=True, db=None):
        from slack_bot import app as slack_app

        with patch.object(slack_app, "AsyncApp", FakeAsyncApp):
            return slack_app.create_app(
                self._settings(enabled), self.db if db is None else db
            )

    async def test_disabled_setting_registers_no_link_surface(self):
        from slack_bot.home import publish_home

        app = self._app(enabled=False)
        self.assertFalse(
            any(action.startswith("slack_discord_") or "connected" in action
                for action in app.actions)
        )
        self.assertNotIn(link_ui.MODAL_CONNECTED_ADD, app.views)
        client = FakeSlackClient()
        await publish_home(client, self.db, TEAM, USER)
        rendered = json.dumps(client.published[-1]["view"]["blocks"]).lower()
        self.assertNotIn("discord connection", rendered)
        self.assertNotIn(link_ui.ACTION_LINK_CONNECT, rendered)

    async def test_slack_pairing_ack_private_code_confirm_and_disconnect(self):
        from slack_bot.home import publish_home

        app = self._app()
        for action_id in (
            link_ui.ACTION_LINK_CONNECT,
            link_ui.ACTION_LINK_CHECK,
            link_ui.ACTION_LINK_CONFIRM,
            link_ui.ACTION_LINK_CANCEL,
            link_ui.ACTION_LINK_DISCONNECT,
            link_ui.ACTION_CONNECTED_OPEN,
            link_ui.ACTION_CONNECTED_ADD,
            link_ui.ACTION_CONNECTED_REFRESH,
            link_ui.ACTION_CONNECTED_PREV,
            link_ui.ACTION_CONNECTED_NEXT,
            link_ui.ACTION_CONNECTED_COMPLETE,
        ):
            self.assertIn(action_id, app.actions)
        self.assertIn(link_ui.MODAL_CONNECTED_ADD, app.views)

        # Invalid context cannot acknowledge or create work.
        from slack_bolt.context.async_context import AsyncBoltContext

        bad_context = AsyncBoltContext({"team_id": TEAM, "user_id": USER})
        ack = FakeAck()
        with self.assertRaises(ValueError):
            await app.handlers[f"action:{link_ui.ACTION_LINK_CONNECT}"](
                ack=ack,
                context=bad_context,
                body={"trigger_id": "trigger"},
                client=FakeSlackClient(),
            )
        self.assertEqual(ack.calls, [])
        self.assertEqual(self.db.slack_discord_links.count_documents({}), 0)

        events = []
        ack = FakeAck(events)
        client = FakeSlackClient()
        key = ObjectId()

        def issue_spy(db, team, user):
            events.append("issue")
            self.assertEqual((db, team, user), (self.db, TEAM, USER))
            return key, "PRIVATE-CODE-123"

        with patch.object(link_ui, "issue", side_effect=issue_spy):
            with self.assertNoLogs(level="DEBUG"):
                await app.handlers[f"action:{link_ui.ACTION_LINK_CONNECT}"](
                    ack=ack,
                    context=slack_context(),
                    body={"trigger_id": "trigger"},
                    client=client,
                )
        self.assertEqual(events, ["ack", "issue"])
        self.assertEqual(len(ack.calls), 1)
        self.assertEqual(len(client.opened), 1)
        self.assertNotIn("PRIVATE-CODE-123", json.dumps(client.opened))
        self.assertEqual(len(client.updated), 1)
        modal = client.updated[0]["view"]
        self.assertIn("PRIVATE-CODE-123", json.dumps(modal))
        self.assertEqual(client.updated[0]["view_id"], "V1")
        self.assertEqual(client.updated[0]["hash"], "H1")
        self.assertEqual(client.posted, [])

        # Replace the patched issue with a real pending grant for the flow.
        key, code = links.issue(self.db, TEAM, USER)
        claimed = links.claim(self.db, code, DISCORD)
        self.assertEqual(claimed["_id"], key)
        personal = seed_list(self.db, name="Work", list_type="custom")
        self.assertTrue(links.select_list(self.db, key, DISCORD, personal))

        home_client = FakeSlackClient()
        await publish_home(
            home_client, self.db, TEAM, USER, discord_linking=True
        )
        home_text = json.dumps(home_client.published[-1]["view"]["blocks"])
        self.assertIn(str(DISCORD), home_text)
        self.assertIn("current and future task titles and statuses", home_text)
        self.assertIn(link_ui.ACTION_LINK_CONFIRM, home_text)
        self.assertIn(link_ui.ACTION_LINK_CANCEL, home_text)
        self.assertNotIn(code, home_text)

        # Another team and stale key cannot approve.
        respond = FakeRespond()
        other_key = ObjectId("aaaaaaaaaaaaaaaaaaaaaaaa")
        await app.handlers[f"action:{link_ui.ACTION_LINK_CONFIRM}"](
            ack=FakeAck(),
            action={"value": json.dumps({"key": str(other_key)})},
            context=slack_context(),
            client=FakeSlackClient(),
            respond=respond,
        )
        await app.handlers[f"action:{link_ui.ACTION_LINK_CONFIRM}"](
            ack=FakeAck(),
            action={"value": json.dumps({"key": str(key)})},
            context=slack_context(team="T2"),
            client=FakeSlackClient(),
            respond=FakeRespond(),
        )
        self.assertEqual(
            self.db.slack_discord_links.find_one({"_id": key})["state"],
            "awaiting",
        )

        # Wrong/malformed action values return private recovery.
        bad_respond = FakeRespond()
        await app.handlers[f"action:{link_ui.ACTION_LINK_CONFIRM}"](
            ack=FakeAck(),
            action={"value": "not-json"},
            context=slack_context(),
            client=FakeSlackClient(),
            respond=bad_respond,
        )
        self.assertTrue(bad_respond.calls)
        self.assertEqual(bad_respond.calls[0]["response_type"], "ephemeral")

        # Correct confirmation activates and Home refreshes with active controls.
        confirm_client = FakeSlackClient()
        await app.handlers[f"action:{link_ui.ACTION_LINK_CONFIRM}"](
            ack=FakeAck(),
            action={"value": json.dumps({"key": str(key)})},
            context=slack_context(),
            client=confirm_client,
            respond=FakeRespond(),
        )
        self.assertEqual(
            self.db.slack_discord_links.find_one({"_id": key})["state"],
            "active",
        )
        active_home = json.dumps(confirm_client.published[-1]["view"]["blocks"])
        self.assertIn(link_ui.ACTION_CONNECTED_OPEN, active_home)
        self.assertIn(link_ui.ACTION_CONNECTED_ADD, active_home)
        self.assertIn(link_ui.ACTION_LINK_DISCONNECT, active_home)

        # Disconnect from Slack removes the grant and redraws Home.
        disconnect_client = FakeSlackClient()
        await app.handlers[f"action:{link_ui.ACTION_LINK_DISCONNECT}"](
            ack=FakeAck(),
            action={"value": json.dumps({"key": str(key)})},
            context=slack_context(),
            client=disconnect_client,
            respond=FakeRespond(),
        )
        self.assertIsNone(self.db.slack_discord_links.find_one({"_id": key}))
        self.assertNotIn(
            link_ui.ACTION_CONNECTED_OPEN,
            json.dumps(disconnect_client.published[-1]["view"]["blocks"]),
        )

    async def test_restart_invalidates_old_buttons(self):
        from slack_bot.home import publish_home

        app = self._app()
        first_key, first_code = links.issue(self.db, TEAM, USER)
        second_key, second_code = links.issue(self.db, TEAM, USER)
        self.assertNotEqual(first_key, second_key)
        self.assertIsNone(links.claim(self.db, first_code, DISCORD))
        claim = links.claim(self.db, second_code, DISCORD)
        self.assertEqual(claim["_id"], second_key)
        personal = seed_list(self.db)
        self.assertTrue(links.select_list(self.db, second_key, DISCORD, personal))
        await app.handlers[f"action:{link_ui.ACTION_LINK_CONFIRM}"](
            ack=FakeAck(),
            action={"value": json.dumps({"key": str(first_key)})},
            context=slack_context(),
            client=FakeSlackClient(),
            respond=FakeRespond(),
        )
        self.assertEqual(
            self.db.slack_discord_links.find_one({"_id": second_key})["state"],
            "awaiting",
        )
        client = FakeSlackClient()
        await publish_home(client, self.db, TEAM, USER)
        self.assertNotIn("SECOND-CODE", json.dumps(client.published[-1]))

    async def test_connected_home_actions_and_private_modal(self):
        from slack_bot.home import publish_home

        key, selected = activate(self.db)
        secret_task = self.db.todos.insert_one({
            "list_id": selected,
            "title": "Private title on Home",
            "status": "todo",
            "revision": 0,
            "reminder": None,
            "remind_at": None,
            "slack_due_alert": None,
            "created_at": __import__("datetime").datetime.now(
                __import__("datetime").UTC
            ),
        }).inserted_id
        home_client = FakeSlackClient()
        await publish_home(
            home_client, self.db, TEAM, USER, discord_linking=True
        )
        home_render = json.dumps(home_client.published[-1]["view"]["blocks"])
        self.assertIn(link_ui.ACTION_CONNECTED_OPEN, home_render)
        self.assertIn(link_ui.ACTION_CONNECTED_ADD, home_render)
        self.assertNotIn("Private title on Home", home_render)

        app = self._app()
        open_client = FakeSlackClient()
        await app.handlers[f"action:{link_ui.ACTION_CONNECTED_OPEN}"](
            ack=FakeAck(),
            action={"value": json.dumps({"key": str(key), "page": 0})},
            context=slack_context(),
            body={"trigger_id": "trigger"},
            client=open_client,
            respond=FakeRespond(),
        )
        modal = open_client.updated[-1]["view"]
        modal_text = json.dumps(modal)
        self.assertIn("Private title on Home", modal_text)
        self.assertIn(link_ui.ACTION_CONNECTED_COMPLETE, modal_text)
        self.assertEqual(open_client.posted, [])

        # Another workspace with the same forged key gets no list content.
        wrong_actor_client = FakeSlackClient()
        await app.handlers[f"action:{link_ui.ACTION_CONNECTED_OPEN}"](
            ack=FakeAck(),
            action={"value": json.dumps({"key": str(key), "page": 0})},
            context=slack_context(team="T2"),
            body={"trigger_id": "trigger"},
            client=wrong_actor_client,
            respond=FakeRespond(),
        )
        wrong_text = json.dumps(wrong_actor_client.updated[-1]["view"])
        self.assertNotIn("Private title on Home", wrong_text)
        self.assertIn("reconnect", wrong_text.lower())

        # Completing updates storage and refreshes from storage.
        complete_value = {
            "key": str(key),
            "page": 0,
            "task": str(secret_task),
            "revision": 0,
        }
        complete_client = FakeSlackClient()
        await app.handlers[f"action:{link_ui.ACTION_CONNECTED_COMPLETE}"](
            ack=FakeAck(),
            action={"value": json.dumps(complete_value)},
            context=slack_context(),
            body={"view": {"id": "VV", "hash": "HH"}},
            client=complete_client,
            respond=FakeRespond(),
        )
        self.assertEqual(
            self.db.todos.find_one({"_id": secret_task})["status"], "done"
        )
        refreshed = json.dumps(complete_client.updated[-1]["view"])
        self.assertIn("Done", refreshed)
        self.assertNotIn(link_ui.ACTION_CONNECTED_COMPLETE, refreshed)
        self.assertEqual(complete_client.posted, [])

        # Completing the same stale control again yields a private recovery view.
        stale_client = FakeSlackClient()
        await app.handlers[f"action:{link_ui.ACTION_CONNECTED_COMPLETE}"](
            ack=FakeAck(),
            action={"value": json.dumps(complete_value)},
            context=slack_context(),
            body={"view": {"id": "VV", "hash": "HH"}},
            client=stale_client,
            respond=FakeRespond(),
        )
        stale_view = stale_client.updated[-1]["view"]
        self.assertIn(link_ui.ACTION_CONNECTED_REFRESH, json.dumps(stale_view))
        self.assertNotIn("Private title on Home", json.dumps(stale_view))

    async def test_add_modal_validation_retry_and_no_channel_post(self):
        key, selected = activate(self.db)
        app = self._app()
        trigger_client = FakeSlackClient()
        await app.handlers[f"action:{link_ui.ACTION_CONNECTED_ADD}"](
            ack=FakeAck(),
            action={"value": json.dumps({"key": str(key), "page": 0})},
            context=slack_context(),
            body={"trigger_id": "trigger"},
            client=trigger_client,
            respond=FakeRespond(),
        )
        modal_view = trigger_client.opened[-1]["view"]
        self.assertEqual(modal_view["callback_id"], link_ui.MODAL_CONNECTED_ADD)
        self.assertLessEqual(len(modal_view["private_metadata"]), 3000)
        self.assertNotIn("task title", modal_view["private_metadata"].lower())
        hint = json.dumps(modal_view).lower()
        self.assertIn("discord", hint)
        self.assertIn("linked mcp", hint)

        def submitted(value, view_id="V-SUBMIT", metadata=None):
            return {
                "id": view_id,
                "private_metadata": metadata or modal_view["private_metadata"],
                "state": {
                    "values": {
                        link_ui.CONNECTED_TITLE_BLOCK_ID: {
                            link_ui.CONNECTED_TITLE_ACTION_ID: {
                                "value": value
                            }
                        }
                    }
                },
            }

        # Field validation is returned through response_action errors.
        bad_ack = FakeAck()
        await app.handlers[f"view:{link_ui.MODAL_CONNECTED_ADD}"](
            ack=bad_ack,
            view=submitted("   "),
            context=slack_context(),
        )
        self.assertEqual(bad_ack.calls[-1]["response_action"], "errors")
        self.assertIn(
            link_ui.CONNECTED_TITLE_BLOCK_ID,
            bad_ack.calls[-1]["errors"],
        )
        self.assertEqual(self.db.todos.count_documents({}), 0)

        good_ack = FakeAck()
        await app.handlers[f"view:{link_ui.MODAL_CONNECTED_ADD}"](
            ack=good_ack,
            view=submitted("Prepare demo"),
            context=slack_context(),
        )
        self.assertEqual(good_ack.calls, [{}])
        self.assertEqual(
            self.db.todos.count_documents(
                {"list_id": selected, "title": "Prepare demo"}
            ),
            1,
        )
        # Same submitted view ID and title is idempotent.
        await app.handlers[f"view:{link_ui.MODAL_CONNECTED_ADD}"](
            ack=FakeAck(),
            view=submitted("Prepare demo"),
            context=slack_context(),
        )
        self.assertEqual(self.db.todos.count_documents({}), 1)
        # Changed title for the same view ID is a visible conflict, not a second task.
        conflict_ack = FakeAck()
        await app.handlers[f"view:{link_ui.MODAL_CONNECTED_ADD}"](
            ack=conflict_ack,
            view=submitted("Different title"),
            context=slack_context(),
        )
        self.assertEqual(conflict_ack.calls[-1]["response_action"], "errors")
        self.assertEqual(self.db.todos.count_documents({}), 1)
        self.assertEqual(self.db.slack_jobs.count_documents({}), 0)
        self.assertEqual(self.db.tasks.count_documents({}), 0)

        with patch.object(
            link_ui,
            "add_connected",
            side_effect=PyMongoError("storage unavailable"),
        ):
            uncertain_ack = FakeAck()
            await app.handlers[f"view:{link_ui.MODAL_CONNECTED_ADD}"](
                ack=uncertain_ack,
                view=submitted("Unconfirmed", view_id="V-UNCERTAIN"),
                context=slack_context(),
            )
        message = uncertain_ack.calls[-1]["errors"][
            link_ui.CONNECTED_TITLE_BLOCK_ID
        ]
        self.assertIn("unconfirmed", message.lower())
        self.assertIn("refresh", message.lower())

    async def test_reminder_tasks_stay_visible_but_not_completable_from_slack(self):
        key, selected = activate(self.db)
        task = self.db.todos.insert_one({
            "list_id": selected,
            "title": "Has reminder",
            "status": "todo",
            "revision": 0,
            "reminder": {"state": "pending", "next_attempt_at": "private"},
            "remind_at": "private-remind",
            "slack_due_alert": {"enabled": True, "due_at": "private-alert"},
            "created_at": __import__("datetime").datetime.now(
                __import__("datetime").UTC
            ),
        }).inserted_id
        app = self._app()
        client = FakeSlackClient()
        await app.handlers[f"action:{link_ui.ACTION_CONNECTED_OPEN}"](
            ack=FakeAck(),
            action={"value": json.dumps({"key": str(key), "page": 0})},
            context=slack_context(),
            body={"trigger_id": "trigger"},
            client=client,
            respond=FakeRespond(),
        )
        rendered = json.dumps(client.updated[-1]["view"])
        self.assertIn("Has reminder", rendered)
        self.assertIn("Complete this task in Discord.", rendered)
        self.assertNotIn(link_ui.ACTION_CONNECTED_COMPLETE, rendered)
        self.assertNotIn("private-alert", rendered)
        self.assertNotIn("private-remind", rendered)
        with self.assertRaises(ValueError):
            connected.complete_connected(
                self.db, ACTOR, key, task, 0
            )

    async def test_stale_connected_modal_replaced_privately(self):
        key, selected = activate(self.db)
        task = self.db.todos.insert_one({
            "list_id": selected,
            "title": "Keep private",
            "status": "todo",
            "revision": 0,
            "reminder": None,
            "remind_at": None,
            "slack_due_alert": None,
            "created_at": __import__("datetime").datetime.now(
                __import__("datetime").UTC
            ),
        }).inserted_id
        self.assertTrue(links.disconnect(self.db, key, discord_id=DISCORD))
        app = self._app()
        client = FakeSlackClient()
        respond = FakeRespond()
        await app.handlers[f"action:{link_ui.ACTION_CONNECTED_REFRESH}"](
            ack=FakeAck(),
            action={"value": json.dumps({"key": str(key), "page": 0})},
            context=slack_context(),
            body={"view": {"id": "VM", "hash": "HM"}},
            client=client,
            respond=respond,
        )
        rendered = json.dumps(client.updated[-1]["view"])
        self.assertIn("reconnect", rendered.lower())
        self.assertNotIn("Keep private", rendered)
        self.assertEqual(client.posted, [])
        self.assertEqual(respond.calls, [])

        # A concurrent hash conflict still updates to a private view without a channel post.
        key2, selected2 = activate(self.db)
        self.db.todos.insert_one({
            "list_id": selected2,
            "title": "Still private",
            "status": "todo",
            "revision": 0,
            "reminder": None,
            "remind_at": None,
            "slack_due_alert": None,
            "created_at": __import__("datetime").datetime.now(
                __import__("datetime").UTC
            ),
        })
        conflict_client = FakeSlackClient()
        conflict_client.fail_first_hash_update = True
        await app.handlers[f"action:{link_ui.ACTION_CONNECTED_REFRESH}"](
            ack=FakeAck(),
            action={"value": json.dumps({"key": str(key2), "page": 0})},
            context=slack_context(),
            body={"view": {"id": "VM", "hash": "HM"}},
            client=conflict_client,
            respond=FakeRespond(),
        )
        self.assertEqual(len(conflict_client.updated), 1)
        self.assertNotIn(
            "hash", conflict_client.updated[-1]
        )
        self.assertIn("Still private", json.dumps(conflict_client.updated[-1]["view"]))


class DiscordSlackLinkViewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = create_test_db(self)
        links.ensure_link_indexes(self.db)

    class Response:
        def __init__(self):
            self.deferred = []
            self.messages = []
            self.modals = []
            self.edits = []

        async def defer(self, **kwargs):
            self.deferred.append(kwargs)

        async def send_message(self, content, **kwargs):
            self.messages.append({"content": content, **kwargs})

        async def send_modal(self, modal):
            self.modals.append(modal)

        async def edit_message(self, **kwargs):
            self.edits.append(kwargs)

    class Followup:
        def __init__(self):
            self.messages = []

        async def send(self, content, **kwargs):
            self.messages.append({"content": content, **kwargs})

    class Interaction:
        def __init__(self, user_id=DISCORD):
            self.user = SimpleNamespace(id=user_id)
            self.response = DiscordSlackLinkViewTests.Response()
            self.followup = DiscordSlackLinkViewTests.Followup()

        async def edit_original_response(self, content, **kwargs):
            self.response.edits.append({"content": content, **kwargs})

    async def test_discord_link_private_owner_and_list_scope(self):
        from views import help_dynamic_items
        from views.SlackLinkView import (
            SlackLinkCodeModal,
            SlackLinkView,
            SlackListSelectView,
        )

        # Public help only gets a private flow for the clicker.
        button = help_dynamic_items.SlackConnectionButton()
        with patch.dict(
            sys.modules,
            {
                "config.env": SimpleNamespace(
                    settings=SimpleNamespace(slack_discord_linking=True)
                ),
                "config.db": SimpleNamespace(mongo_db=self.db),
            },
        ):
            first = self.Interaction(DISCORD)
            await button.callback(first)
            second = self.Interaction(202)
            await button.callback(second)
        self.assertEqual(first.response.deferred, [{"ephemeral": True}])
        self.assertTrue(first.followup.messages[-1]["ephemeral"])
        self.assertTrue(second.followup.messages[-1]["ephemeral"])
        self.assertIn("Enter code", first.followup.messages[-1]["content"])
        self.assertEqual(first.followup.messages[-1]["view"].owner_id, DISCORD)
        self.assertEqual(second.followup.messages[-1]["view"].owner_id, 202)

        # Another user cannot submit a modal opened for the owner.
        modal = SlackLinkCodeModal(DISCORD, db=self.db)
        modal.code._value = "not-a-code"
        other = self.Interaction(202)
        with patch("views.SlackLinkView.links.claim") as claim:
            await modal.on_submit(other)
        claim.assert_not_called()
        self.assertTrue(other.response.messages[-1]["ephemeral"])
        self.assertIn("Only the user", other.response.messages[-1]["content"])

        expired = self.Interaction(DISCORD)
        expired_modal = SlackLinkCodeModal(DISCORD, db=self.db)
        expired_modal.code._value = "expired-code"
        await expired_modal.on_submit(expired)
        expired_message = expired.followup.messages[-1]
        self.assertTrue(expired_message["ephemeral"])
        labels = {
            button.label for button in expired_message["view"].children
        }
        self.assertEqual(labels, {"Retry", "Cancel"})

        # Valid code shows the Slack IDs and only owned personal lists.
        owned = seed_list(self.db, DISCORD, name="Work", list_type="custom")
        channel = self.db.todo_lists.insert_one({
            "name": "general", "scope": "channel", "list_type": "custom",
            "user_id": DISCORD, "guild_id": 1, "channel_id": 2,
        }).inserted_id
        foreign = seed_list(self.db, 202, name="Other owner", list_type="custom")
        key, code = links.issue(self.db, TEAM, USER)
        owner = self.Interaction(DISCORD)
        valid_modal = SlackLinkCodeModal(DISCORD, db=self.db)
        valid_modal.code._value = code
        await valid_modal.on_submit(owner)
        sent = owner.followup.messages[-1]
        self.assertTrue(sent["ephemeral"])
        self.assertIn(TEAM, sent["content"])
        self.assertIn(USER, sent["content"])
        picker = sent["view"]
        self.assertIsInstance(picker, SlackListSelectView)
        option_values = {
            option.value for option in picker.children[0].options
        }
        self.assertEqual(option_values, {str(owned)})
        self.assertNotIn(str(channel), option_values)
        self.assertNotIn(str(foreign), option_values)
        before_lists = self.db.todo_lists.count_documents({})

        # A forged foreign/channel value still cannot be selected.
        picker.selected_id = str(foreign)
        forged = self.Interaction(DISCORD)
        await picker.confirm(forged)
        self.assertEqual(
            self.db.slack_discord_links.find_one({"_id": key})["state"],
            "claimed",
        )
        self.assertIn("changed", forged.response.edits[-1]["content"].lower())

        # Explicit confirmation advances to awaiting Slack approval.
        picker.selected_id = str(owned)
        confirmed = self.Interaction(DISCORD)
        await picker.confirm(confirmed)
        record = self.db.slack_discord_links.find_one({"_id": key})
        self.assertEqual(record["state"], "awaiting")
        self.assertEqual(record["list_id"], owned)
        self.assertIn("Slack", confirmed.response.edits[-1]["content"])

        # Empty list state never auto-creates a personal list.
        empty_db = create_test_db(self)
        links.ensure_link_indexes(empty_db)
        key2, code2 = links.issue(empty_db, TEAM, USER)
        empty = self.Interaction(DISCORD)
        empty_modal = SlackLinkCodeModal(DISCORD, db=empty_db)
        empty_modal.code._value = code2
        await empty_modal.on_submit(empty)
        empty_message = empty.followup.messages[-1]
        self.assertIn("No existing personal lists", empty_message["content"])
        self.assertEqual(empty_db.todo_lists.count_documents({}), 0)

        # An expired selection view offers a fresh code flow, not an endless picker.
        expired_key, expired_code = links.issue(self.db, "T2", "U2")
        links.claim(self.db, expired_code, 202)
        expired_picker = SlackListSelectView(
            202,
            expired_key,
            "T2",
            "U2",
            [{"id": str(foreign), "name": "Other owner"}],
            db=self.db,
        )
        expired_picker.selected_id = str(foreign)
        self.db.slack_discord_links.update_one(
            {"_id": expired_key},
            {"$set": {"expires_at": __import__("datetime").datetime(2000, 1, 1)}},
        )
        expired_interaction = self.Interaction(202)
        await expired_picker.confirm(expired_interaction)
        self.assertIn(
            "expired", expired_interaction.response.edits[-1]["content"].lower()
        )

        self.assertEqual(self.db.todo_lists.count_documents({}), before_lists)

    async def test_discord_help_registration_and_disconnect(self):
        from views import help_dynamic_items
        from views.HelpView import HelpView
        from views.SlackLinkView import SlackLinkView

        class FakeBot:
            def __init__(self):
                self.items = []

            def add_dynamic_items(self, *items):
                self.items.extend(items)

        bot = FakeBot()
        with patch.dict(
            sys.modules,
            {
                "config.env": SimpleNamespace(
                    settings=SimpleNamespace(slack_discord_linking=False)
                ),
                "config.db": SimpleNamespace(mongo_db=self.db),
            },
        ):
            await help_dynamic_items.register_help_dynamic_items(bot)
        self.assertEqual(bot.items, [help_dynamic_items.HelpCategorySelect])
        with patch.dict(
            sys.modules,
            {
                "config.env": SimpleNamespace(
                    settings=SimpleNamespace(slack_discord_linking=True)
                ),
                "config.db": SimpleNamespace(mongo_db=self.db),
            },
        ), \
                patch("services.slack_discord_links.ensure_link_indexes") as ensure:
            # ensure_link_indexes is imported inside the function.
            await help_dynamic_items.register_help_dynamic_items(bot)
        self.assertIn(help_dynamic_items.SlackConnectionButton, bot.items)
        ensure.assert_called_once_with(self.db)

        help_enabled = HelpView(slack_link_enabled=True)
        help_disabled = HelpView(slack_link_enabled=False)
        self.assertTrue(
            any(isinstance(item, help_dynamic_items.SlackConnectionButton)
                for item in help_enabled.children)
        )
        self.assertFalse(
            any(isinstance(item, help_dynamic_items.SlackConnectionButton)
                for item in help_disabled.children)
        )

        key, selected = activate(self.db)
        link = links.discord_link(self.db, DISCORD)
        view = SlackLinkView(DISCORD, link=link, db=self.db)
        other = self.Interaction(202)
        self.assertFalse(await view.interaction_check(other))
        self.assertTrue(other.response.messages[-1]["ephemeral"])

        owner = self.Interaction(DISCORD)
        await view.disconnect(owner)
        self.assertIsNone(links.discord_link(self.db, DISCORD))
        self.assertIn("disconnected", owner.response.edits[-1]["content"].lower())


class SettingsFlagTests(unittest.TestCase):
    def test_shared_setting_defaults_false_and_loads_for_both_bots(self):
        from config.mongo_env import MongoSettings
        from config.slack_env import SlackSettings

        self.assertFalse(MongoSettings.model_fields["slack_discord_linking"].default)
        mongo = MongoSettings(_env_file=None, mongo_uri=MONGO_URI)
        self.assertFalse(mongo.slack_discord_linking)
        slack = SlackSettings(
            _env_file=None,
            mongo_uri=MONGO_URI,
            slack_bot_token="xoxb-test",
            slack_app_token="xapp-test",
            slack_discord_linking=True,
        )
        self.assertTrue(slack.slack_discord_linking)
        from pathlib import Path

        self.assertIn(
            "SLACK_DISCORD_LINKING=false",
            Path(".env.example").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "SLACK_DISCORD_LINKING=false",
            Path(".env.slack.example").read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
