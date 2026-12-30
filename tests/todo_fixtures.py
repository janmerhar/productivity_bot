import os
from datetime import datetime
from unittest import TestCase
from uuid import uuid4

from bson import ObjectId
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from pymongo import MongoClient

from mcp_tools.auth import Identity


def test_auth():
    return StaticTokenVerifier(
        {"dummy": {"client_id": "test", "scopes": ["read:todos"]}},
        required_scopes=["read:todos"],
    )


def test_identity(subject="development", *, can_write=True, discord_user_id=None):
    return Identity("local", subject, can_write, discord_user_id)


def create_test_db(test: TestCase):
    uri = os.environ.get("MCP_TEST_MONGO_URI", "").strip()
    if not uri:
        raise RuntimeError("Set MCP_TEST_MONGO_URI to a disposable MongoDB instance.")

    client = MongoClient(uri, serverSelectionTimeoutMS=5000)
    test.addCleanup(client.close)
    db = client[f"todo_mcp_test_{uuid4().hex}"]
    test.addCleanup(client.drop_database, db.name)
    return db


def seed_todos(db, a: int, b: int):
    def add_list(name, owner, scope="personal", list_type="default", **fields):
        return db.todo_lists.insert_one({
            "name": name,
            "name_key": name.lower(),
            "scope": scope,
            "list_type": list_type,
            "user_id": owner,
            **fields,
        }).inserted_id

    def add_item(title, **fields):
        return db.todos.insert_one({
            "title": title,
            "created_by_user_id": a,
            "created_at": datetime(2026, 1, 1),
            **fields,
        }).inserted_id

    personal = add_list("Personal", a)
    custom = add_list("Projects", a, list_type="custom")
    foreign = add_list("Personal", b)
    channel = add_list("general", a, "channel", guild_id=10, channel_id=20)
    server = add_list("Server Todos", a, "channel", guild_id=10, channel_id=None)

    a1 = add_item("First", list_id=personal)
    a2 = add_item("Second", list_id=custom, status="in_progress", created_at=datetime(2026, 1, 2))
    hidden = [
        add_item("Foreign", list_id=foreign),
        add_item("Channel", list_id=channel, guild_id=10),
        add_item("Server", list_id=server, guild_id=10),
        add_item("No guild list", list_id=None, guild_id=10),
        add_item("No personal list", scope="personal", user_id=a),
        add_item("Deleted list", list_id=ObjectId(), user_id=a),
    ]
    return a1, a2, hidden
