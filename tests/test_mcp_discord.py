import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mcp_tools.auth import Identity, auth0_identity


CLAIM = "https://tasks.example/discord_user_id"
DISCORD_A = 123456789012345678
DISCORD_B = 223456789012345678


class DiscordClaimTests(unittest.TestCase):
    def test_mcp_uses_bot_mongo_settings_without_bot_credentials(self):
        from config.mcp_env import LocalMcpSettings
        from config.mongo_env import MongoSettings
        with patch.dict(os.environ, {"MONGO_URI": "mongodb://localhost", "MONGO_DB": "shared"}, clear=True):
            settings = LocalMcpSettings(_env_file=None)
            bot = MongoSettings(_env_file=None)
            self.assertEqual(settings.mcp_mongo_uri.get_secret_value(), bot.mongo_uri)
            self.assertEqual(settings.mongo_db, bot.mongo_db)
            override = LocalMcpSettings(_env_file=None, mcp_mongo_uri="mongodb://localhost:27018")
            self.assertEqual(override.mcp_mongo_uri.get_secret_value(), "mongodb://localhost:27018")
            self.assertEqual(override.mongo_db, bot.mongo_db)
            os.environ["MCP_MONGO_DB"] = "private"
            self.assertEqual(LocalMcpSettings(_env_file=None).mongo_db, "shared")

    def token(self, value=None, **changes):
        claims = {"iss": "https://tenant.example/", "sub": "oauth2|opaque",
                  "azp": "sharing-client", "scope": "read:todos"}
        if value is not None:
            claims[CLAIM] = value
        claims.update(changes)
        return SimpleNamespace(claims=claims, expires_at=time.time() + 300)

    def identity(self, token):
        with patch("mcp_tools.auth.get_access_token", return_value=token):
            return auth0_identity(discord_claim=CLAIM, discord_client_id="sharing-client")

    def test_exact_decimal_claim_and_existing_permissions(self):
        identity = self.identity(self.token(str(DISCORD_A)))
        self.assertEqual(identity.discord_user_id, DISCORD_A)
        self.assertFalse(identity.can_write)
        self.assertEqual(Identity("local", "development", True).discord_user_id, None)
        for value in (None, "0", "-1", "+1", " 1", "1 ", "1.0", [], [str(DISCORD_A)],
                      DISCORD_A, True, str(2**63), "01", "١٢٣"):
            with self.subTest(value=value):
                self.assertIsNone(self.identity(self.token(value)).discord_user_id)

    def test_other_clients_and_unconfigured_identity_cannot_link(self):
        for changes in ({"azp": "private-client"}, {"azp": None}):
            self.assertIsNone(self.identity(self.token(str(DISCORD_A), **changes)).discord_user_id)
        with patch("mcp_tools.auth.get_access_token", return_value=self.token(str(DISCORD_A))):
            self.assertIsNone(auth0_identity().discord_user_id)

    def test_sharing_is_default_with_standard_read_and_write_grants(self):
        for scope, write in (("read:todos", False), ("read:todos write:todos", True),
                             ("read:todos share:discord_todos", False)):
            identity = self.identity(self.token(str(DISCORD_A), scope=scope))
            self.assertEqual(identity.discord_user_id, DISCORD_A)
            self.assertEqual(identity.can_write, write)

    def test_service_and_missing_read_scope_are_rejected(self):
        from fastmcp.exceptions import ToolError
        for changes in ({"sub": "service@clients"}, {"scope": "share:discord_todos"}):
            with self.assertRaises(ToolError):
                self.identity(self.token(str(DISCORD_A), **changes))

    def test_action_restricts_client_audience_and_verified_connection(self):
        import json
        import subprocess
        event = {"secrets": {"MCP_CLIENT_ID": "sharing-client", "MCP_AUDIENCE": "https://tasks.example/mcp",
                             "DISCORD_CONNECTION": "discord"},
                 "client": {"client_id": "sharing-client"}, "resource_server": {"identifier": "https://tasks.example/mcp"},
                 "connection": {"name": "discord"}, "user": {"identities": [{"connection": "discord", "user_id": str(DISCORD_A)}]}}
        script = """
const action = require('./scripts/auth0_discord_action.js');
const event = JSON.parse(process.argv[1]);
const result = {claims: {}, denied: false};
action.onExecutePostLogin(event, {accessToken: {setCustomClaim: (k,v) => result.claims[k]=v},
 access: {deny: () => result.denied=true}}).then(() => process.stdout.write(JSON.stringify(result)));
"""
        def run(value):
            return json.loads(subprocess.check_output(["node", "-e", script, json.dumps(value)], text=True))
        self.assertEqual(run(event)["claims"], {CLAIM: str(DISCORD_A)})
        for field in ("client", "resource_server"):
            changed = {**event, field: {"client_id" if field == "client" else "identifier": "old-private"}}
            self.assertEqual(run(changed), {"claims": {}, "denied": False})
        event["user"]["identities"] *= 2
        self.assertTrue(run(event)["denied"])


class JwtBoundaryTests(unittest.TestCase):
    def test_verified_http_boundary(self):
        import jwt
        from fastmcp.server.auth.providers.jwt import JWTVerifier
        from starlette.testclient import TestClient
        from mcp_server import create_server
        from unittest.mock import Mock
        key = "disposable-test-signing-key-with-at-least-32-bytes"
        verifier = JWTVerifier(public_key=key, algorithm="HS256", issuer="https://tenant.example/",
                               audience="https://tasks.example/mcp", required_scopes=["read:todos"])
        with patch.dict(os.environ, MCP_WEBHOOK_KEY=""):
            app = create_server(Mock(), auth=verifier).http_app(stateless_http=True, json_response=True)
            with TestClient(app) as client:
                base = {"iss": "https://tenant.example/", "aud": "https://tasks.example/mcp", "sub": "person",
                        "scope": "read:todos", "exp": int(time.time()) + 300}
                for changes, signing_key, expected in (({}, key, 200), ({"exp": 1}, key, 401),
                                                       ({"aud": "wrong"}, key, 401), ({}, key + "wrong", 401)):
                    token = jwt.encode({**base, **changes}, signing_key, algorithm="HS256")
                    response = client.post("/mcp", headers={"Authorization": "Bearer " + token,
                        "Accept": "application/json, text/event-stream"}, json={"jsonrpc": "2.0", "id": 1,
                                                                                 "method": "tools/list"})
                    self.assertEqual(response.status_code, expected)


class AccountResolutionTests(unittest.TestCase):
    def setUp(self):
        from todo_fixtures import create_test_db
        self.db = create_test_db(self)
        self.discord = create_test_db(self)
        self.identity = Identity("https://tenant.example/", "a", True, DISCORD_A)

    def resolve(self, identity=None, discord=True, **kwargs):
        from services.todo_service import resolve_todo_account
        with resolve_todo_account(self.db, identity or self.identity, self.discord if discord else None, **kwargs) as result:
            return result

    def test_new_binding_alias_and_fail_closed(self):
        from services.todo_service import account_id, TodoValidationError
        target, owner, internal = self.resolve()
        self.assertEqual(target.name, self.discord.name)
        self.assertEqual(owner, DISCORD_A)
        self.assertEqual(internal, account_id(self.db, self.identity.issuer, "a", create=False))
        alias = Identity(self.identity.issuer, "alias", True)
        self.db.account_identities.insert_one({"_id": {"issuer": alias.issuer, "subject": alias.subject}, "account_id": internal})
        for identity in (Identity(self.identity.issuer, "a", True), alias,
                         Identity(self.identity.issuer, "a", True, DISCORD_B)):
            with self.assertRaises(TodoValidationError):
                self.resolve(identity)
        with self.assertRaises(TodoValidationError):
            self.resolve(discord=False)
        self.assertEqual(self.resolve()[1], DISCORD_A)

    def test_pending_private_data_and_dummy_never_link(self):
        from services.todo_service import account_id, default_personal_list
        owner = account_id(self.db, self.identity.issuer, "a", create=True)
        parent = default_personal_list(self.db, owner)
        target, resolved, internal = self.resolve()
        self.assertEqual((target.name, resolved, internal), (self.db.name, owner, owner))
        record = self.db.account_identities.find_one({"account_id": owner})
        self.assertEqual(record["discord_link_state"], "pending")
        self.assertIsNotNone(self.db.todo_lists.find_one({"_id": parent["_id"]}))
        target, dummy, _ = self.resolve(Identity("local", "development", True, DISCORD_B), create=True)
        self.assertEqual(target.name, self.db.name)
        self.assertNotEqual(dummy, DISCORD_B)

    def test_conflicting_users_and_concurrent_activation(self):
        from services.todo_service import TodoValidationError
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor() as pool:
            futures = [pool.submit(self.resolve) for _ in range(4)]
            results = []
            for future in futures:
                try:
                    results.append(future.result()[1])
                except TodoValidationError:
                    pass
        self.assertTrue(results)
        self.assertTrue(all(result == DISCORD_A for result in results))
        with self.assertRaises(TodoValidationError):
            self.resolve(Identity(self.identity.issuer, "other", True, DISCORD_A))
        self.assertEqual(self.db.account_identities.count_documents({"discord_user_id": DISCORD_A}), 1)

    def test_optional_storage_settings(self):
        from config.mcp_env import LocalMcpSettings, RemoteMcpSettings
        from pydantic import ValidationError
        env = {"MCP_MONGO_URI": "mongodb://localhost",
               "MCP_BASE_URL": "https://tasks.example", "MCP_AUTH0_ISSUER": "https://tenant.example",
               "MCP_DISCORD_MONGO_URI": "", "MCP_DISCORD_MONGO_DB": ""}
        with patch.dict(os.environ, env):
            self.assertIsNone(RemoteMcpSettings(_env_file=None).mcp_discord_mongo_uri)
            os.environ["MCP_DISCORD_MONGO_URI"] = "mongodb://localhost"
            with self.assertRaises(ValidationError):
                RemoteMcpSettings(_env_file=None)
            self.assertFalse(hasattr(LocalMcpSettings(_env_file=None), "mcp_discord_mongo_uri"))
            os.environ["MCP_DISCORD_MONGO_DB"] = "discord"
            self.assertEqual(RemoteMcpSettings(_env_file=None).mcp_discord_mongo_db, "discord")

    def test_import_report_apply_rerun_and_rollback(self):
        from services.todo_service import account_id, default_personal_list, ensure_shared_indexes
        from scripts.link_discord_todos import import_account
        import tempfile
        owner = account_id(self.db, self.identity.issuer, "a", create=True)
        parent = default_personal_list(self.db, owner)
        task = self.db.todos.insert_one({"list_id": parent["_id"], "title": "Private", "status": "done"}).inserted_id
        self.resolve()
        ensure_shared_indexes(self.discord)
        report = import_account(self.db, self.discord, owner)
        self.assertEqual((report["lists"], report["tasks"]), (1, 1))
        self.assertNotIn("Private", str(report))
        with self.assertRaises(ValueError):
            import_account(self.db, self.discord, owner, apply=True)
        with tempfile.TemporaryDirectory() as backup:
            result = import_account(self.db, self.discord, owner, apply=True, consent=True, maintenance=True, backup_path=backup)
            self.assertEqual(result["state"], "active")
            self.assertEqual(self.discord.todos.find_one({"_id": task})["status"], "done")
            self.assertEqual(self.db.todos.count_documents({}), 0)
            self.assertEqual(import_account(self.db, self.discord, owner, apply=True, consent=True, maintenance=True,
                                            backup_path=backup)["state"], "active")
            with self.assertRaises(ValueError):
                import_account(self.db, self.discord, owner, apply=True, consent=True, maintenance=True,
                               backup_path=backup, rollback=True)

    def test_import_failure_restores_private_view_and_preserves_existing_shared_tasks(self):
        from services.todo_service import account_id, default_personal_list, ensure_shared_indexes
        from scripts.link_discord_todos import import_account
        from pymongo.collection import Collection
        import tempfile
        owner = account_id(self.db, self.identity.issuer, "a", create=True)
        parent = default_personal_list(self.db, owner)
        source = self.db.todos.insert_one({"list_id": parent["_id"], "title": "Source", "revision": 0}).inserted_id
        self.resolve()
        shared = default_personal_list(self.discord, DISCORD_A)
        untouched = self.discord.todos.insert_one({"list_id": shared["_id"], "title": "Existing"}).inserted_id
        real = Collection.update_one
        failed = []
        def interrupt(collection, *args, **kwargs):
            if collection.database.name == self.discord.name and collection.name == "todos" and not failed:
                failed.append(True)
                raise RuntimeError("Interrupted copy")
            return real(collection, *args, **kwargs)
        with tempfile.TemporaryDirectory() as backup:
            with patch.object(Collection, "update_one", interrupt), self.assertRaises(RuntimeError):
                import_account(self.db, self.discord, owner, apply=True, consent=True, maintenance=True, backup_path=backup)
            self.assertIsNotNone(self.db.todos.find_one({"_id": source}))
            self.assertIsNotNone(self.discord.todos.find_one({"_id": untouched}))
            self.assertEqual(self.db.account_identities.find_one({"account_id": owner})["discord_link_state"], "pending")
            self.assertEqual(import_account(self.db, self.discord, owner, apply=True, consent=True,
                maintenance=True, backup_path=backup)["state"], "active")

    def test_import_crash_before_pause_and_error_after_activation(self):
        from services.todo_service import account_id, default_personal_list
        from scripts.link_discord_todos import import_account
        from pymongo.collection import Collection
        import tempfile
        owner = account_id(self.db, self.identity.issuer, "a", create=True)
        parent = default_personal_list(self.db, owner)
        task = self.db.todos.insert_one({"list_id": parent["_id"], "title": "Keep"}).inserted_id
        self.resolve()
        real = Collection.update_one
        def crash(collection, query, update, **kwargs):
            if collection.name == "account_identities" and update.get("$set", {}).get("discord_link_state") == "migrating":
                raise SystemExit("process stopped before pause")
            return real(collection, query, update, **kwargs)
        def final_error(collection, query, update, **kwargs):
            if collection.name == "mcp_todo_imports" and update.get("$set", {}).get("state") == "active":
                raise RuntimeError("journal acknowledgement unavailable")
            return real(collection, query, update, **kwargs)
        with tempfile.TemporaryDirectory() as backup:
            with patch.object(Collection, "update_one", crash), self.assertRaises(SystemExit):
                import_account(self.db, self.discord, owner, apply=True, consent=True, maintenance=True, backup_path=backup)
            from services.todo_service import TodoValidationError
            with self.assertRaises(TodoValidationError):
                self.resolve()
            with patch.object(Collection, "update_one", final_error):
                try:
                    import_account(self.db, self.discord, owner, apply=True, consent=True, maintenance=True, backup_path=backup)
                except RuntimeError:
                    pass
            self.assertEqual(self.db.account_identities.find_one({"account_id": owner})["discord_link_state"], "active")
            self.assertIsNotNone(self.discord.todos.find_one({"_id": task}))
            self.assertIsNone(self.db.todos.find_one({"_id": task}))

    def test_import_resume_rejects_reassigned_target_parent(self):
        from services.todo_service import account_id, default_personal_list
        from scripts.link_discord_todos import import_account
        from pymongo.collection import Collection
        import tempfile
        owner = account_id(self.db, self.identity.issuer, "a", create=True)
        parent = default_personal_list(self.db, owner)
        task = self.db.todos.insert_one({"list_id": parent["_id"], "title": "Keep"}).inserted_id
        self.resolve()
        real = Collection.update_one
        def crash(collection, query, update, **kwargs):
            if collection.name == "account_identities" and update.get("$set", {}).get("discord_link_state") == "migrating":
                raise SystemExit("pause window")
            return real(collection, query, update, **kwargs)
        with tempfile.TemporaryDirectory() as backup:
            with patch.object(Collection, "update_one", crash), self.assertRaises(SystemExit):
                import_account(self.db, self.discord, owner, apply=True, consent=True, maintenance=True, backup_path=backup)
            mapped = self.db.mcp_todo_imports.find_one()["mapping"][str(parent["_id"])]
            self.discord.todo_lists.update_one({"_id": mapped}, {"$set": {"user_id": DISCORD_B}})
            with self.assertRaises(ValueError):
                import_account(self.db, self.discord, owner, apply=True, consent=True, maintenance=True, backup_path=backup)
            self.assertIsNotNone(self.db.todos.find_one({"_id": task}))
            self.assertIsNone(self.discord.todos.find_one({"_id": task}))

    def test_import_report_detects_untagged_id_conflict_and_unsupported_record(self):
        from services.todo_service import account_id, default_personal_list
        from scripts.link_discord_todos import import_account
        owner = account_id(self.db, self.identity.issuer, "a", create=True)
        parent = default_personal_list(self.db, owner)
        task = self.db.todos.insert_one({"list_id": parent["_id"], "title": ["Invalid"]}).inserted_id
        self.resolve()
        self.discord.todos.insert_one({"_id": task, "title": "Unrelated"})
        report = import_account(self.db, self.discord, owner)
        self.assertEqual(report["id_conflicts"], 1)
        self.assertEqual(report["unsupported_records"], 1)

    def test_import_pending_alert_requires_approved_monitoring(self):
        from services.todo_service import account_id, default_personal_list
        from scripts.link_discord_todos import import_account
        import tempfile
        owner = account_id(self.db, self.identity.issuer, "a", create=True)
        parent = default_personal_list(self.db, owner)
        task = self.db.todos.insert_one({"list_id": parent["_id"], "title": "Alert", "reminder": {"state": "pending"}}).inserted_id
        self.resolve()
        with tempfile.TemporaryDirectory() as backup, self.assertRaises(ValueError):
            import_account(self.db, self.discord, owner, apply=True, consent=True, maintenance=True, backup_path=backup)
        self.assertIsNotNone(self.db.todos.find_one({"_id": task}))

    def test_import_preserves_one_approved_pending_schedule(self):
        from services.todo_service import account_id, default_personal_list
        from scripts.link_discord_todos import import_account
        from mcp_tools import events, reminders
        from cryptography.fernet import Fernet
        from datetime import UTC, datetime, timedelta
        import tempfile
        import base64
        owner = account_id(self.db, self.identity.issuer, "a", create=True)
        parent = default_personal_list(self.db, owner)
        self.resolve()
        key = Fernet.generate_key()
        now = datetime.now(UTC).replace(microsecond=0)
        due, alert = now + timedelta(hours=1), now + timedelta(minutes=30)
        with patch.dict(os.environ, MCP_WEBHOOK_KEY=key.decode()), patch.object(events, "verify_callback", return_value=None):
            events._subscribe(self.db, self.identity, events.Subscribe(name="todo.due", delivery={"mode": "webhook",
                "url": "https://receiver.example/hook", "secret": "whsec_" + base64.b64encode(bytes(range(32))).decode()}), Fernet(key), None)
            reminder = reminders.schedule_reminder(self.db, owner, alert, due, 30)
            task = self.db.todos.insert_one({"list_id": parent["_id"], "title": "Alert", "revision": 0,
                "status": "todo", "due_at": due, "remind_at": alert, "reminder": reminder}).inserted_id
            with tempfile.TemporaryDirectory() as backup:
                import_account(self.db, self.discord, owner, apply=True, consent=True, maintenance=True, backup_path=backup)
            sent = []
            self.assertEqual(reminders.deliver_due(self.discord, alert, lambda s,e: 202), 0)
            self.assertEqual(reminders.deliver_due(self.discord, alert, lambda s,e: sent.append(e) or 202, accounts_db=self.db), 1)
            self.assertEqual(sent[0]["eventId"], reminder["event_id"])
            self.assertEqual(reminders.deliver_due(self.discord, alert, lambda s,e: 202, accounts_db=self.db), 0)
            self.assertIsNone(self.db.todos.find_one({"_id": task}))


class SharedTodoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from todo_fixtures import create_test_db
        from services.todo_service import ensure_mcp_indexes
        from fastmcp import Client
        from mcp_server import create_server
        self.db = create_test_db(self)
        self.discord = create_test_db(self)
        ensure_mcp_indexes(self.db)
        self.identity = Identity("https://tenant.example/", "a", True, DISCORD_A)
        self.client = await self.enterAsyncContext(Client(create_server(self.db, lambda: self.identity, discord_db=self.discord)))
        self.parent = self.discord.todo_lists.insert_one({"scope": "personal", "user_id": DISCORD_A,
            "name": "Personal", "name_key": "personal", "guild_id": None, "channel_id": None}).inserted_id
        self.custom = self.discord.todo_lists.insert_one({"scope": "personal", "user_id": DISCORD_A,
            "name": "Work", "name_key": "work", "list_type": "custom"}).inserted_id
        self.foreign = self.discord.todo_lists.insert_one({"scope": "personal", "user_id": DISCORD_B,
            "name": "Personal", "name_key": "personal", "list_type": "default"}).inserted_id
        self.task = self.discord.todos.insert_one({"list_id": self.parent, "title": "From Discord", "status": "todo"}).inserted_id

    async def tool(self, method, **args):
        return (await self.client.call_tool(method, args)).structured_content

    async def test_shared_reads_live_status_and_legacy_default(self):
        from bson import ObjectId
        from fastmcp.exceptions import ToolError
        expected = self.discord.todo_lists.find_one({"_id": self.parent})
        lists = (await self.tool("browse_todo_lists"))["items"]
        self.assertEqual([(x["name"], x["list_type"]) for x in lists], [("Personal", "default"), ("Work", "custom")])
        tasks = (await self.tool("list_todos"))["items"]
        self.assertEqual([x["title"] for x in tasks], ["From Discord"])
        self.assertEqual(tasks[0]["revision"], 0)
        self.discord.todos.update_one({"_id": self.task}, {"$set": {"status": "done"}})
        self.assertEqual((await self.tool("list_todos"))["items"], [])
        self.assertEqual((await self.tool("get_todo", todo_id=str(self.task)))["status"], "done")
        self.assertEqual(self.discord.todo_lists.find_one({"_id": self.parent}), expected)
        for parent in (self.foreign, ObjectId(), [self.parent]):
            item = self.discord.todos.insert_one({"list_id": parent, "title": "Hidden", "created_by_user_id": DISCORD_A}).inserted_id
            with self.assertRaisesRegex(ToolError, "Todo not found"):
                await self.tool("get_todo", todo_id=str(item))

    async def test_malformed_parents_and_private_data_are_excluded(self):
        from services.todo_service import account_id, default_personal_list
        await self.tool("list_todos")
        internal = account_id(self.db, self.identity.issuer, "a", create=False)
        private = default_personal_list(self.db, internal)
        self.db.todos.insert_one({"list_id": private["_id"], "title": "Stale private"})
        for fields in ({"user_id": [DISCORD_A]}, {"scope": ["personal"]}, {"scope": "channel"},
                       {"guild_id": 123}, {"channel_id": [None]}):
            parent = self.discord.todo_lists.insert_one({"scope": "personal", "user_id": DISCORD_A,
                "name": "Malformed", "name_key": "malformed", **fields}).inserted_id
            self.discord.todos.insert_one({"list_id": parent, "title": "Hidden"})
        self.assertEqual([x["title"] for x in (await self.tool("list_todos"))["items"]], ["From Discord"])
        self.assertEqual(len((await self.tool("browse_todo_lists"))["items"]), 2)

    async def test_discovery_unchanged(self):
        from fastmcp import Client
        from mcp_server import create_server
        async with Client(create_server(self.db)) as local:
            expected = {tool.name: tool.input_schema for tool in await local.list_tools()}
        self.assertEqual({tool.name: tool.input_schema for tool in await self.client.list_tools()}, expected)

    async def test_shared_create_edit_move_and_confirmed_removal(self):
        from bson import ObjectId
        from fastmcp.exceptions import ToolError
        first = await self.tool("create_todo", title="Buy Groceries", request_id="first", description="Milk")
        self.assertEqual(first["list_id"], str(self.parent))
        self.assertEqual(await self.tool("create_todo", title="Buy Groceries", request_id="first", description="Milk"), first)
        stored = self.discord.todos.find_one({"_id": ObjectId(first["id"])})
        self.assertEqual((stored["created_by_user_id"], stored["title_key"], stored["assignee_id"]), (DISCORD_A, "buy groceries", None))
        with self.assertRaises(ToolError):
            await self.tool("create_todo", title="Different", request_id="first")
        moved = await self.tool("update_todo", todo_id=first["id"], list_id=str(self.custom), title="Read Book")
        self.assertEqual(moved["list_id"], str(self.custom))
        self.assertEqual(self.discord.todos.find_one({"_id": ObjectId(first["id"])})["title_key"], "read book")
        for operation, args in (("update_todo", {"list_id": str(self.foreign)}), ("delete_todo", {"revision": 0, "confirm": True})):
            with self.assertRaises(ToolError):
                await self.tool(operation, todo_id=first["id"], **args)
        done = await self.tool("complete_todo", todo_id=first["id"])
        self.assertEqual(done["status"], "done")
        await self.tool("set_todo_status", todo_id=first["id"], status="todo")
        created = await self.tool("create_todo_list", name="Projects")
        renamed = await self.tool("edit_todo_list", list_id=created["id"], name="Trips")
        self.assertEqual(renamed["name"], "Trips")
        await self.tool("delete_todo_list", list_id=created["id"], revision=renamed["revision"], confirm=True)
        current = await self.tool("get_todo", todo_id=first["id"])
        await self.tool("delete_todo", todo_id=first["id"], revision=current["revision"], confirm=True)

    def bot(self):
        import importlib.util
        import sys
        from types import ModuleType
        # Load real persistence methods with only their Discord scheduler imports stubbed.
        config = ModuleType("config.db")
        config.mongo_db = self.discord
        job = ModuleType("classes.DailyJob")
        job.CronSchedule = job.OneTimeSchedule2 = job.ScheduleConfig = type("Schedule", (), {})
        name = "todo_discord_test_module"
        spec = importlib.util.spec_from_file_location(name, "classes/TodoFunctions.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"config.db": config, "classes.DailyJob": job}):
            spec.loader.exec_module(module)
        return module.TodoFunctions

    async def test_real_bot_edits_invalidate_confirmations_and_autocomplete(self):
        from bson import ObjectId
        from fastmcp.exceptions import ToolError
        bot = self.bot()
        self.assertEqual(bot.list_type(self.discord.todo_lists.find_one({"_id": self.parent})), "default")
        first = await self.tool("create_todo", title="Groceries", request_id="first")
        self.assertEqual([x["_id"] for x in bot.autocomplete_items_for_scope(None, DISCORD_A, "grocer")], [ObjectId(first["id"])])
        lists = (await self.tool("browse_todo_lists"))["items"]
        revision = next(x["revision"] for x in lists if x["id"] == str(self.parent))
        bot.set_item_text(first["id"], "Updated by Discord")
        with self.assertRaises(ToolError):
            await self.tool("delete_todo", todo_id=first["id"], revision=first["revision"], confirm=True)
        with self.assertRaises(ToolError):
            await self.tool("clear_todo_list", list_id=str(self.parent), revision=revision, confirm=True)
        self.assertEqual((await self.tool("get_todo", todo_id=first["id"]))["title"], "Updated by Discord")
        bot.set_item_status(first["id"], "done")
        self.assertEqual((await self.tool("get_todo", todo_id=first["id"]))["status"], "done")

    async def test_database_guards_prevent_insert_during_delete_and_stale_move(self):
        from fastmcp.exceptions import ToolError
        from services.todo_service import guarded_lists
        bot = self.bot()
        with guarded_lists(self.discord, self.custom):
            with self.assertRaises(ValueError):
                bot.add_item_to_list(self.discord.todo_lists.find_one({"_id": self.custom}), DISCORD_A, "Late insert")
            with self.assertRaises(ToolError):
                await self.tool("update_todo", todo_id=str(self.task), list_id=str(self.custom))
        self.assertEqual(self.discord.todos.count_documents({"list_id": self.custom}), 0)
        self.discord.todo_lists.delete_one({"_id": self.custom})
        with self.assertRaises(ValueError):
            bot.add_item_to_list({"_id": self.custom}, DISCORD_A, "Orphan")

    async def test_shared_schedule_uses_internal_subscription_and_bot_completion_cancels(self):
        from datetime import UTC, datetime, timedelta
        from mcp_tools import reminders
        from services.todo_service import account_id
        now = datetime(2027, 1, 1, tzinfo=UTC)
        subscription = {"_id": "sub", "generation": "one"}
        with patch.object(reminders, "active_subscription", return_value=subscription), patch.object(reminders, "_now", return_value=now):
            item = await self.tool("create_todo", title="Shared alert", request_id="alert",
                due_at="2027-01-01T01:00Z", remind_at="2027-01-01T00:30Z")
            await self.tool("update_todo", todo_id=item["id"], due_at="2027-01-01T02:00Z")
            sent = []
            self.assertEqual(reminders.deliver_due(self.discord, now + timedelta(minutes=30),
                lambda s,e: sent.append(e) or 202, accounts_db=self.db), 1)
            self.assertEqual(sent[0]["data"]["todo_id"], item["id"])
            item2 = await self.tool("create_todo", title="Cancelled", request_id="cancel",
                due_at="2027-01-01T01:00Z", remind_at="2027-01-01T00:30Z")
            self.bot().set_item_status(item2["id"], "done")
            self.assertEqual(reminders.deliver_due(self.discord, now + timedelta(minutes=30), lambda s,e: 202,
                accounts_db=self.db), 0)

    async def test_scheduled_create_cannot_use_malformed_default_or_array_task(self):
        from datetime import UTC, datetime
        from mcp_tools import reminders
        from fastmcp.exceptions import ToolError
        self.discord.todo_lists.update_one({"_id": self.parent}, {"$set": {"user_id": [DISCORD_A], "list_type": "default"}})
        with patch.object(reminders, "active_subscription", return_value={"_id": "s", "generation": "g"}), \
                patch.object(reminders, "_now", return_value=datetime(2027, 1, 1, tzinfo=UTC)):
            try:
                result = await self.tool("create_todo", title="Safe", request_id="safe", due_at="2027-01-02T00:00Z", remind_at="2027-01-01T01:00Z")
            except ToolError:
                result = None
            if result:
                self.assertNotEqual(result["list_id"], str(self.parent))
        self.discord.todo_lists.update_one({"_id": self.parent}, {"$set": {"user_id": DISCORD_A}})
        self.discord.todos.insert_one({"list_id": [self.parent], "title": "Poison", "body": None,
                                      "request_id": "poison", "due_at": None, "remind_at": None})
        with self.assertRaises(ToolError):
            await self.tool("create_todo", title="Poison", request_id="poison")

    async def test_unrelated_discord_schedule_is_not_claimed(self):
        from datetime import UTC, datetime
        from mcp_tools.reminders import deliver_due
        task = self.discord.todos.insert_one({"list_id": self.parent, "title": "Bot", "reminder": {
            "state": "pending", "next_attempt_at": datetime(2020, 1, 1)}}).inserted_id
        from bson import ObjectId
        self.discord.todos.insert_one({"list_id": self.parent, "title": "Malformed", "reminder": [{
            "state": "pending", "next_attempt_at": datetime(2020, 1, 1), "account_id": ObjectId(),
            "discord_user_id": DISCORD_A, "event_id": "array", "generation": "one", "subscription_id": "sub", "attempts": 0}]})
        self.assertEqual(deliver_due(self.discord, datetime.now(UTC), lambda s,e: 202), 0)
        self.assertEqual(deliver_due(self.discord, datetime.now(UTC), lambda s,e: 202, accounts_db=self.db), 0)
        self.assertNotIn("claim_token", self.discord.todos.find_one({"_id": task})["reminder"])

    async def test_private_client_cannot_subscribe_to_shared_tasks(self):
        from cryptography.fernet import Fernet
        from mcp_tools import events
        from mcp.shared.exceptions import MCPError
        import base64
        params = events.Subscribe(name="todo.due", delivery={"mode": "webhook", "url": "https://receiver.example/hook",
            "secret": "whsec_" + base64.b64encode(bytes(range(32))).decode()})
        with patch.object(events, "verify_callback", return_value=None):
            events._subscribe(self.db, self.identity, params, Fernet(Fernet.generate_key()), None)
        self.assertEqual(self.db.mcp_subscriptions.find_one().get("discord_user_id"), DISCORD_A)
        await self.tool("list_todos")
        with patch.object(events, "verify_callback", return_value=None), self.assertRaises(MCPError):
            events._subscribe(self.db, Identity(self.identity.issuer, self.identity.subject, True), params, Fernet(Fernet.generate_key()), None)

    async def test_bot_move_uses_original_parent_and_revision(self):
        from services.todo_service import guarded_item_update
        bot = self.bot()
        def intervene(db, query, update, **kwargs):
            db.todos.update_one({"_id": self.task}, {"$set": {"list_id": self.foreign}, "$inc": {"revision": 1}})
            return guarded_item_update(db, query, update, **kwargs)
        with patch.dict(bot.move_item_to_list.__globals__, guarded_item_update=intervene):
            self.assertIsNone(bot.move_item_to_list(self.task, self.discord.todo_lists.find_one({"_id": self.custom})))
        self.assertEqual(self.discord.todos.find_one({"_id": self.task})["list_id"], self.foreign)
