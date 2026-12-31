from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from bson import ObjectId
from pymongo.database import Database

from services.slack_discord_links import link_for
from services.todo_service import (
    TodoValidationError,
    create_in_list,
    guarded_item_update,
    personal_query,
)


PAGE_SIZE = 10
MAX_PAGE = 10_000
MAX_REVISION = 2**31 - 1
RECONNECT_MESSAGE = (
    "Connected list is unavailable. Open Slack Home and reconnect Discord."
)
TASK_CHANGED_MESSAGE = (
    "This task changed or cannot be completed from Slack. Refresh and retry."
)
TITLE_ERROR = "Provide a single-line title of 1 to 100 characters."
_DELIVERY_FIELDS = ("reminder", "remind_at", "slack_due_alert")


def _valid_actor(actor: object) -> bool:
    return (
        isinstance(actor, tuple)
        and len(actor) == 2
        and all(isinstance(part, str) and bool(part) and len(part) <= 200 for part in actor)
    )


def _valid_discord_id(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 < value <= 2**63 - 1
    )


def connected_parent(
    db: Database, actor: tuple[str, str], key: ObjectId
) -> dict:
    if not _valid_actor(actor) or not isinstance(key, ObjectId):
        raise TodoValidationError(RECONNECT_MESSAGE)
    team, user = actor
    link = link_for(db, team, user)
    if (
        link is None
        or link.get("_id") != key
        or link.get("state") != "active"
        or link.get("team") != team
        or link.get("user") != user
    ):
        raise TodoValidationError(RECONNECT_MESSAGE)
    discord_id = link.get("discord_id")
    list_id = link.get("list_id")
    if not _valid_discord_id(discord_id) or not isinstance(list_id, ObjectId):
        raise TodoValidationError(RECONNECT_MESSAGE)
    parent = db.todo_lists.find_one(
        {"$and": [personal_query(discord_id), {"_id": list_id}]}
    )
    if (
        parent is None
        or parent.get("_id") != list_id
        or parent.get("user_id") != discord_id
        or parent.get("scope") != "personal"
        or parent.get("guild_id") is not None
        or parent.get("channel_id") is not None
    ):
        raise TodoValidationError(RECONNECT_MESSAGE)
    return parent


def _eligible(item: dict) -> bool:
    revision = item.get("revision")
    if (
        item.get("status") not in {"todo", "in_progress"}
        or type(revision) is not int
        or not 0 <= revision <= MAX_REVISION
    ):
        return False
    return all(
        field not in item or item[field] is None
        for field in _DELIVERY_FIELDS
    )


def _row(item: dict) -> dict:
    return {
        "_id": item["_id"],
        "title": item.get("title"),
        "status": item.get("status"),
        "revision": item.get("revision"),
        "can_complete": _eligible(item),
    }


def connected_page(
    db: Database, actor: tuple[str, str], key: ObjectId, page: int
) -> tuple[list[dict], bool]:
    parent = connected_parent(db, actor, key)
    list_id = parent["_id"]
    if type(page) is not int or not 0 <= page <= MAX_PAGE:
        raise TodoValidationError("Invalid page.")
    projection = {
        "_id": 1,
        "title": 1,
        "status": 1,
        "revision": 1,
        "reminder": 1,
        "remind_at": 1,
        "slack_due_alert": 1,
    }
    cursor = (
        db.todos.find(
            {"list_id": {"$eq": list_id, "$not": {"$type": "array"}}},
            projection,
        )
        .sort([("created_at", -1), ("_id", -1)])
        .skip(page * PAGE_SIZE)
        .limit(PAGE_SIZE + 1)
    )
    items = list(cursor)
    has_more = len(items) > PAGE_SIZE
    rows = [_row(item) for item in items[:PAGE_SIZE]]
    current = connected_parent(db, actor, key)
    if current["_id"] != list_id or current.get("user_id") != parent.get("user_id"):
        raise TodoValidationError(RECONNECT_MESSAGE)
    return rows, has_more


def _request_id(key: ObjectId, view_id: str) -> str:
    digest = hashlib.sha256(
        f"slack-discord:{key}:{view_id}".encode("utf-8")
    ).hexdigest()
    return f"connected:{digest}"


def add_connected(
    db: Database,
    actor: tuple[str, str],
    key: ObjectId,
    view_id: str,
    title: str,
) -> ObjectId:
    if not isinstance(title, str):
        raise TodoValidationError(TITLE_ERROR)
    if "\n" in title or "\r" in title:
        raise TodoValidationError(TITLE_ERROR)
    clean_title = title.strip()
    if not 1 <= len(clean_title) <= 100:
        raise TodoValidationError(TITLE_ERROR)
    if (
        not isinstance(view_id, str)
        or not view_id
        or len(view_id) > 200
        or any(character.isspace() for character in view_id)
    ):
        raise TodoValidationError("Could not save this task. Reopen the form and retry.")

    parent = connected_parent(db, actor, key)
    request_id = _request_id(key, view_id)
    existing = db.todos.find_one(
        {"request_id": request_id},
        {"_id": 1, "list_id": 1, "title": 1},
    )
    if existing is not None:
        if (
            existing.get("list_id") == parent["_id"]
            and existing.get("title") == clean_title
        ):
            return existing["_id"]
        raise TodoValidationError(
            "This form was already used for a different task."
        )

    def authorize(current: dict) -> None:
        resolved = connected_parent(db, actor, key)
        if (
            resolved.get("_id") != current.get("_id")
            or resolved.get("user_id") != current.get("user_id")
        ):
            raise TodoValidationError("Connected list changed. Refresh and retry.")

    item, _parent = create_in_list(
        db,
        parent,
        request_id,
        clean_title,
        None,
        None,
        authorize_parent=authorize,
    )
    return item["_id"]


def _completion_query(
    parent: dict, task_id: ObjectId, revision: int
) -> dict:
    if (
        not isinstance(task_id, ObjectId)
        or type(revision) is not int
        or not 0 <= revision <= MAX_REVISION
    ):
        raise TodoValidationError(TASK_CHANGED_MESSAGE)
    query = {
        "_id": task_id,
        "list_id": {"$eq": parent["_id"], "$not": {"$type": "array"}},
        "revision": {"$eq": revision, "$type": "int"},
        "status": {"$in": ["todo", "in_progress"], "$not": {"$type": "array"}},
    }
    for field in _DELIVERY_FIELDS:
        query[field] = {"$eq": None, "$not": {"$type": "array"}}
    return query


def complete_connected(
    db: Database,
    actor: tuple[str, str],
    key: ObjectId,
    task_id: ObjectId,
    revision: int,
) -> bool:
    parent = connected_parent(db, actor, key)
    query = _completion_query(parent, task_id, revision)

    def authorize(current: dict) -> None:
        resolved = connected_parent(db, actor, key)
        if (
            resolved.get("_id") != current.get("_id")
            or resolved.get("user_id") != current.get("user_id")
        ):
            raise TodoValidationError("Connected list changed. Refresh and retry.")

    updated = guarded_item_update(
        db,
        query,
        {"$set": {"status": "done", "updated_at": datetime.now(UTC)}},
        authorize_parent=authorize,
    )
    if updated is None:
        raise TodoValidationError(TASK_CHANGED_MESSAGE)
    return True
