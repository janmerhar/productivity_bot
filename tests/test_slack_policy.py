from __future__ import annotations

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import MagicMock, patch

from slack_bolt.authorization import AuthorizeResult
from slack_bolt.context.async_context import AsyncBoltContext
from todo_fixtures import create_test_db

from config.slack_env import SlackSettings
from slack_bot import policy
from slack_bot.todos import capture


TEAM = "T01234567"
OTHER_TEAM = "T99999999"
BOT = "UBOT"
ADMIN = "UADMIN"
ADMIN2 = "UADMIN2"
MEMBER = "UMEMBER"
MISSING = "UMISSING"
CHANNEL = "C01234567"
CHANNEL2 = "C07654321"
PRIVATE = "G01234567"
BOT_TOKEN = "xoxb-secret-bot-token"
APP_TOKEN = "xapp-secret-app-token"


def context(user=ADMIN, team=TEAM):
    return AsyncBoltContext(
        {
            "team_id": team,
            "user_id": user,
            "authorize_result": AuthorizeResult(
                enterprise_id=None, team_id=team, user_id=user
            ),
        }
    )


class FakeAck:
    def __init__(self):
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)


class FakeRespond:
    def __init__(self):
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)


class FakeAsyncApp:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.commands = []
        self.shortcuts = []
        self.views = []
        self.actions = []
        self.events = []
        self.handlers = {}
        FakeAsyncApp.instances.append(self)

    def event(self, name):
        def decorator(handler):
            self.events.append(name)
            self.handlers[f"event:{name}"] = handler
            return handler
        return decorator

    def command(self, name):
        def decorator(handler):
            self.commands.append(name)
            self.handlers[f"command:{name}"] = handler
            return handler
        return decorator

    def shortcut(self, name):
        def decorator(handler):
            self.shortcuts.append(name)
            self.handlers[f"shortcut:{name}"] = handler
            return handler
        return decorator

    def view(self, name):
        def decorator(handler):
            self.views.append(name)
            self.handlers[f"view:{name}"] = handler
            return handler
        return decorator

    def action(self, name):
        def decorator(handler):
            self.actions.append(name)
            self.handlers[f"action:{name}"] = handler
            return handler
        return decorator


class FakePolicyClient:
    def __init__(self, *, admins=None, channels=None, members=None, pages=None):
        self.admins = set(admins or {ADMIN})
        self.channels = channels or {
            CHANNEL: {
                "id": CHANNEL,
                "name": "product",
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
        }
        self.members = members or {
            CHANNEL: [ADMIN, ADMIN2, MEMBER, BOT],
            PRIVATE: [ADMIN, BOT],
        }
        self.pages = pages or {}
        self.member_errors = set()
        self.views = []
        self.opened = []
        self.updated = []
        self.published = []
        self._view_counter = 0

    async def users_info(self, user):
        return {
            "ok": True,
            "user": {
                "id": user,
                "team_id": TEAM,
                "is_admin": user in self.admins,
                "is_owner": False,
                "deleted": False,
                "is_bot": False,
            },
        }

    async def conversations_info(self, channel):
        info = self.channels.get(channel)
        if info is None:
            return {"ok": False, "error": "channel_not_found"}
        return {"ok": True, "channel": dict(info)}

    async def conversations_members(self, channel, cursor=None, limit=200):
        if channel in self.member_errors:
            return {"ok": False, "error": "internal_error"}
        pages = self.pages.get(channel)
        if pages is None:
            members = list(self.members.get(channel, []))
            return {"ok": True, "members": members, "response_metadata": {"next_cursor": ""}}
        index = int(cursor or 0)
        if index >= len(pages):
            return {"ok": True, "members": [], "response_metadata": {"next_cursor": ""}}
        next_cursor = str(index + 1) if index + 1 < len(pages) else ""
        return {
            "ok": True,
            "members": list(pages[index]),
            "response_metadata": {"next_cursor": next_cursor},
        }

    async def conversations_list(self, **kwargs):
        return {
            "ok": True,
            "channels": [dict(channel) for channel in self.channels.values()],
            "response_metadata": {"next_cursor": ""},
        }

    async def auth_test(self):
        return {"ok": True, "user_id": BOT, "team_id": TEAM}

    async def views_open(self, **kwargs):
        self.opened.append(kwargs)
        self._view_counter += 1
        return {"ok": True, "view": {"id": f"V{self._view_counter}"}}

    async def views_update(self, **kwargs):
        self.updated.append(kwargs)
        return {"ok": True}

    async def views_publish(self, **kwargs):
        self.published.append(kwargs)
        return {"ok": True}


def submitted_view(metadata: str, sharing: str, selected: list[str], assignment: str, delivery: str):
    selected_options = [
        {"text": {"type": "plain_text", "text": channel}, "value": channel}
        for channel in selected
    ]
    return {
        "id": "V01234567",
        "private_metadata": metadata,
        "state": {
            "values": {
                policy.SHARING_BLOCK_ID: {
                    policy.SHARING_ACTION_ID: {
                        "selected_option": {
                            "text": {"type": "plain_text", "text": sharing},
                            "value": sharing,
                        }
                    }
                },
                policy.CHANNELS_BLOCK_ID: {
                    policy.CHANNELS_ACTION_ID: {
                        "selected_options": selected_options
                    }
                },
                policy.ASSIGNMENT_BLOCK_ID: {
                    policy.ASSIGNMENT_ACTION_ID: {
                        "selected_option": {
                            "text": {"type": "plain_text", "text": assignment},
                            "value": assignment,
                        }
                    }
                },
                policy.DELIVERY_BLOCK_ID: {
                    policy.DELIVERY_ACTION_ID: {
                        "selected_option": {
                            "text": {"type": "plain_text", "text": delivery},
                            "value": delivery,
                        }
                    }
                },
            }
        },
    }


class WorkspacePolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeAsyncApp.instances = []
        self.db = create_test_db(self)

    def app(self, db=None):
        from slack_bot import app as slack_app

        settings = SlackSettings(
            _env_file=None,
            mongo_uri="mongodb://127.0.0.1:27018/test",
            slack_bot_token=BOT_TOKEN,
            slack_app_token=APP_TOKEN,
        )
        with patch.object(slack_app, "AsyncApp", FakeAsyncApp):
            return slack_app.create_app(settings, db if db is not None else self.db)

    async def test_demoted_admin(self):
        client = FakePolicyClient(admins={ADMIN, ADMIN2})
        app = self.app()
        open_handler = app.handlers[f"action:{policy.ACTION_WORKSPACE_SETTINGS}"]
        submit_handler = app.handlers[f"view:{policy.MODAL_WORKSPACE_SETTINGS}"]

        ack = FakeAck()
        await open_handler(
            ack=ack,
            context=context(ADMIN),
            body={"trigger_id": "123.456"},
            client=client,
        )
        self.assertEqual(ack.calls, [{}])
        self.assertEqual(len(client.updated), 1)
        first_view = client.updated[0]["view"]
        self.assertEqual(first_view["callback_id"], policy.MODAL_WORKSPACE_SETTINGS)
        self.assertEqual(self.db.slack_workspace_settings.count_documents({}), 0)
        self.assertEqual(
            [option["value"] for option in first_view["blocks"][1]["element"]["options"]],
            ["invited", "selected", "off"],
        )
        self.assertEqual(
            [option["value"] for option in first_view["blocks"][3]["element"]["options"]],
            ["members", "self"],
        )
        self.assertEqual(
            [option["value"] for option in first_view["blocks"][4]["element"]["options"]],
            ["dm", "home"],
        )

        # Opening and cancelling does not write.
        self.assertEqual(self.db.slack_workspace_settings.count_documents({}), 0)

        # Demote after opening. A stale form must not write.
        client.admins.discard(ADMIN)
        rejected = FakeAck()
        await submit_handler(
            ack=rejected,
            view=submitted_view(
                first_view["private_metadata"],
                "selected",
                [CHANNEL],
                "members",
                "dm",
            ),
            context=context(ADMIN),
            client=client,
        )
        self.assertEqual(rejected.calls[0]["response_action"], "errors")
        self.assertEqual(self.db.slack_workspace_settings.count_documents({}), 0)

        # A non-admin cannot open the form.
        client.admins.discard(ADMIN2)
        denied_ack = FakeAck()
        denied_respond = FakeRespond()
        await open_handler(
            ack=denied_ack,
            context=context(ADMIN2),
            body={"trigger_id": "123.457"},
            client=client,
            respond=denied_respond,
        )
        self.assertEqual(len(client.updated), 2)
        self.assertIn(
            "admins",
            json.dumps(client.updated[-1]["view"]).lower(),
        )

        # Two concurrent first saves conflict; stale revision is rejected.
        client.admins.add(ADMIN)

        def first_save(editor):
            return policy.save_policy(
                self.db,
                TEAM,
                editor,
                0,
                {
                    "sharing_mode": "selected",
                    "selected_channels": [CHANNEL],
                    "visible_channels": [CHANNEL],
                },
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(first_save, ADMIN), pool.submit(first_save, ADMIN2)]
            outcomes = []
            for future in futures:
                try:
                    outcomes.append(future.result())
                except policy.PolicyRevisionError as exc:
                    outcomes.append(exc)
        successes = [item for item in outcomes if isinstance(item, dict)]
        failures = [item for item in outcomes if isinstance(item, policy.PolicyRevisionError)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 1)
        saved = self.db.slack_workspace_settings.find_one({"_id": TEAM})
        self.assertEqual(saved["revision"], 1)
        with self.assertRaises(policy.PolicyRevisionError):
            policy.save_policy(
                self.db,
                TEAM,
                ADMIN,
                0,
                {"sharing_mode": "off"},
            )

        # An admin who cannot see PRIVATE edits the visible channel and mode only.
        second_client = FakePolicyClient(admins={ADMIN2})
        visible = await policy.visible_channels(second_client, TEAM, ADMIN2)
        self.assertEqual([item["id"] for item in visible], [CHANNEL])
        saved = policy.save_policy(
            self.db,
            TEAM,
            ADMIN,
            1,
            {
                "sharing_mode": "selected",
                "selected_channels": [CHANNEL, PRIVATE],
                "visible_channels": [CHANNEL, PRIVATE],
            },
        )
        self.assertEqual(saved["revision"], 2)
        modal = policy.workspace_settings_modal_view(
            TEAM,
            ADMIN2,
            saved,
            visible,
        )
        rendered = json.dumps(modal)
        self.assertNotIn(PRIVATE, rendered)
        self.assertNotIn("secret-room", rendered.lower())
        updated = policy.save_policy(
            self.db,
            TEAM,
            ADMIN2,
            2,
            {
                "sharing_mode": "selected",
                "selected_channels": [],
                "visible_channels": [CHANNEL],
                "assignment_mode": "self",
                "assignment_delivery": "home",
            },
        )
        self.assertEqual(updated["selected_channels"], [PRIVATE])
        self.assertEqual(updated["assignment_mode"], "self")
        self.assertEqual(updated["assignment_delivery"], "home")
        self.assertEqual(updated["editor"], ADMIN2)
        self.assertEqual(updated["revision"], 3)
        self.assertIsInstance(updated["updated_at"], datetime)

    async def test_channel_membership(self):
        good = {
            "id": CHANNEL,
            "name": "product",
            "team_id": TEAM,
            "is_channel": True,
            "is_member": True,
        }
        no_bot = {**good, "id": CHANNEL2, "is_member": False}
        archived = {**good, "id": "C_ARCH", "is_archived": True}
        dm = {**good, "id": "D_DM", "is_channel": False, "is_im": True}
        shared = {**good, "id": "C_SHARE", "is_shared": True, "is_ext_shared": True}
        pending = {**good, "id": "C_PEND", "is_pending_ext_shared": True}
        other_team = {**good, "id": "C_OTHER", "team_id": OTHER_TEAM}
        broken = {**good, "id": "C_BROKEN", "name": "broken"}
        missing_shape = {"id": "C_SHAPE", "team_id": TEAM, "is_member": True}
        channels = {
            item["id"]: item
            for item in (good, no_bot, archived, dm, shared, pending, other_team, broken, missing_shape)
        }
        client = FakePolicyClient(
            channels=channels,
            members={CHANNEL: [MISSING, MEMBER, ADMIN, BOT]},
            pages={CHANNEL: [[MEMBER, BOT], [ADMIN]]},
        )
        client.member_errors.add(broken["id"])
        invited = {"sharing_mode": "invited"}
        self.assertTrue(await policy.can_share(client, TEAM, CHANNEL, ADMIN, invited))
        self.assertFalse(await policy.can_share(client, TEAM, CHANNEL, MISSING, invited))
        for channel in (
            no_bot["id"],
            archived["id"],
            dm["id"],
            shared["id"],
            pending["id"],
            other_team["id"],
            broken["id"],
            missing_shape["id"],
        ):
            with self.subTest(channel=channel):
                self.assertFalse(
                    await policy.can_share(client, TEAM, channel, ADMIN, invited)
                )

        # A failed second page never authorizes access.
        class BrokenPageClient(FakePolicyClient):
            async def conversations_members(self, channel, cursor=None, limit=200):
                if cursor == "1":
                    raise RuntimeError("page failed")
                return {
                    "ok": True,
                    "members": [MEMBER],
                    "response_metadata": {"next_cursor": "1"},
                }

        broken_client = BrokenPageClient(channels={CHANNEL: good})
        self.assertFalse(
            await policy.can_share(broken_client, TEAM, CHANNEL, ADMIN, invited)
        )

    async def test_workspace_settings_app_round_trip(self):
        policy.save_policy(
            self.db,
            TEAM,
            ADMIN,
            0,
            {
                "sharing_mode": "selected",
                "selected_channels": [PRIVATE],
                "visible_channels": [PRIVATE],
            },
        )
        client = FakePolicyClient(
            admins={ADMIN2},
            channels={
                CHANNEL: {
                    "id": CHANNEL,
                    "name": "product",
                    "team_id": TEAM,
                    "is_channel": True,
                    "is_member": True,
                },
                PRIVATE: {
                    "id": PRIVATE,
                    "name": "secret-room",
                    "team_id": TEAM,
                    "is_group": True,
                    "is_private": True,
                    "is_member": True,
                },
            },
            members={CHANNEL: [ADMIN2, BOT], PRIVATE: [ADMIN, BOT]},
        )
        app = self.app()
        await app.handlers[f"action:{policy.ACTION_WORKSPACE_SETTINGS}"](
            ack=FakeAck(),
            context=context(ADMIN2),
            body={"trigger_id": "123.789"},
            client=client,
        )
        view = client.updated[-1]["view"]
        rendered = json.dumps(view)
        self.assertNotIn(PRIVATE, rendered)
        self.assertNotIn("secret-room", rendered)
        ack = FakeAck()
        await app.handlers[f"view:{policy.MODAL_WORKSPACE_SETTINGS}"](
            ack=ack,
            view=submitted_view(
                view["private_metadata"],
                "selected",
                [CHANNEL],
                "self",
                "home",
            ),
            context=context(ADMIN2),
            client=client,
        )
        self.assertEqual(ack.calls, [{}])
        saved = policy.load_policy(self.db, TEAM)
        self.assertEqual(saved["selected_channels"], sorted([CHANNEL, PRIVATE]))
        self.assertEqual(saved["assignment_mode"], "self")
        self.assertEqual(saved["assignment_delivery"], "home")
        self.assertEqual(saved["revision"], 2)
        self.assertEqual(saved["editor"], ADMIN2)

    async def test_policy_modes(self):
        client = FakePolicyClient(
            channels={
                CHANNEL: {
                    "id": CHANNEL,
                    "name": "product",
                    "team_id": TEAM,
                    "is_channel": True,
                    "is_member": True,
                },
                CHANNEL2: {
                    "id": CHANNEL2,
                    "name": "random",
                    "team_id": TEAM,
                    "is_channel": True,
                    "is_member": True,
                },
            },
            members={CHANNEL: [ADMIN, BOT], CHANNEL2: [ADMIN, BOT]},
        )
        selected = {"sharing_mode": "selected", "selected_channels": [CHANNEL]}
        self.assertTrue(await policy.can_share(client, TEAM, CHANNEL, ADMIN, selected))
        self.assertFalse(await policy.can_share(client, TEAM, CHANNEL2, ADMIN, selected))
        self.assertFalse(
            await policy.can_share(client, TEAM, CHANNEL, ADMIN, {"sharing_mode": "off"})
        )
        self.assertFalse(
            await policy.can_share(client, TEAM, CHANNEL, ADMIN, {"sharing_mode": "bogus"})
        )

        owner = await policy_app_owner(self.db, TEAM, MEMBER)
        capture(self.db, owner, "slack:personal-when-off", "Private task")
        self.assertEqual(self.db.todos.count_documents({}), 1)
        self.assertEqual(self.db.slack_workspace_settings.count_documents({}), 0)

    def test_defaults_and_validation(self):
        self.assertEqual(
            policy.load_policy(self.db, TEAM),
            {
                "sharing_mode": "invited",
                "selected_channels": [],
                "assignment_mode": "members",
                "assignment_delivery": "dm",
                "revision": 0,
                "editor": None,
                "updated_at": None,
            },
        )
        self.assertEqual(self.db.slack_workspace_settings.count_documents({}), 0)
        with self.assertRaises(policy.PolicyError):
            policy.save_policy(self.db, TEAM, ADMIN, 0, {"sharing_mode": "bad"})
        with self.assertRaises(policy.PolicyError):
            policy.save_policy(
                self.db,
                TEAM,
                ADMIN,
                0,
                {
                    "sharing_mode": "selected",
                    "selected_channels": [CHANNEL],
                    "visible_channels": [],
                },
            )


async def policy_app_owner(db, team, user):
    from slack_bot.identity import owner

    return await owner(db, team, user, create=True)


if __name__ == "__main__":
    unittest.main()
