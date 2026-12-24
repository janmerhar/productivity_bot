from datetime import UTC, datetime

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError


class TodoValidationError(ValueError):
    """Task validation failures safe to display to the caller."""


def ensure_mcp_indexes(db: Database) -> None:
    db.todo_lists.create_index(
        [("scope", 1), ("user_id", 1), ("name_key", 1)],
        unique=True,
        partialFilterExpression={"scope": "personal"},
        name="todo_lists_personal_name_unique",
    )
    db.todo_lists.create_index(
        [("user_id", 1), ("scope", 1), ("list_type", 1)],
        unique=True,
        partialFilterExpression={"scope": "personal", "list_type": "default"},
    )
    db.todos.create_index([("list_id", 1), ("created_at", -1), ("_id", -1)])
    db.todos.create_index(
        [("list_id", 1), ("request_id", 1)],
        unique=True,
        partialFilterExpression={"request_id": {"$exists": True}},
    )


def account_id(db: Database, issuer: str, subject: str, *, create: bool) -> ObjectId | None:
    # Multiple verified logins can later point to the same internal account.
    key = {"_id": {"issuer": issuer, "subject": subject}}
    if create:
        identity = db.account_identities.find_one_and_update(
            key,
            {"$setOnInsert": {"account_id": ObjectId()}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    else:
        identity = db.account_identities.find_one(key)
    return identity["account_id"] if identity else None


def list_personal(
    db: Database,
    user_id: int | ObjectId,
    *,
    sort: str = "ascending",
    status: str = "all",
    limit: int | None = None,
    offset: int = 0,
) -> list[tuple[dict, dict]]:
    lists = db.todo_lists.find(
        {"scope": "personal", "user_id": user_id},
        {"name": 1, "scope": 1, "list_type": 1, "user_id": 1},
    )
    parents = {doc["_id"]: doc for doc in lists if isinstance(doc["_id"], ObjectId)}
    return list_items(db, parents, sort=sort, status=status, limit=limit, offset=offset)


def list_items(
    db: Database,
    parents: dict[ObjectId, dict],
    *,
    sort: str,
    status: str,
    limit: int | None,
    offset: int,
) -> list[tuple[dict, dict]]:
    if not parents:
        return []

    # MongoDB's $in also matches arrays containing an owned ID.
    query = {"list_id": {"$in": list(parents), "$not": {"$type": "array"}}}
    if status == "open":
        query["status"] = {"$ne": "done"}  # Includes legacy items without a status.
    elif status == "done":
        query["status"] = "done"
    elif status != "all":
        raise ValueError("Invalid Todo status filter.")

    direction = 1 if sort == "ascending" else -1
    ordering = [("created_at", direction)]
    if limit is not None:
        ordering.append(("_id", direction))  # Break ties between pages.
    cursor = db.todos.find(query).sort(ordering)
    if offset:
        cursor = cursor.skip(offset)
    if limit is not None:
        cursor = cursor.limit(limit)
    return [(item, parents[item["list_id"]]) for item in cursor]


def get_personal(db: Database, user_id: int | ObjectId, todo_id: str) -> tuple[dict, dict] | None:
    if not isinstance(todo_id, str) or not ObjectId.is_valid(todo_id):
        return None

    item = db.todos.find_one({"_id": ObjectId(todo_id)})
    if item is None or not isinstance(item.get("list_id"), ObjectId):
        return None

    parent = db.todo_lists.find_one(
        {"_id": item["list_id"], "scope": "personal", "user_id": user_id}
    )
    if parent is None:
        return None
    return item, parent


def _check_text(title: str, body: str | None) -> None:
    if not title or len(title) > 100 or "\n" in title or "\r" in title:
        raise TodoValidationError("Provide a single-line title of 1 to 100 characters.")
    if len(title) + len(body or "") > 800:
        raise TodoValidationError("Title and description together must be at most 800 characters.")


def default_personal_list(db: Database, user_id: ObjectId) -> dict:
    return db.todo_lists.find_one_and_update(
        {"user_id": user_id, "scope": "personal", "list_type": "default"},
        {"$setOnInsert": {"name": "Personal", "name_key": "personal"}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


def create_in_list(
    db: Database,
    parent: dict,
    request_id: str,
    title: str,
    body: str | None,
    due_at: datetime | None,
    *,
    remind_at: datetime | None = None,
    reminder: dict | None = None,
) -> tuple[dict, dict]:
    _check_text(title, body)
    request = {
        "list_id": parent["_id"],
        "request_id": request_id,
        "title": title,
        "body": body,
        "due_at": due_at,
        "remind_at": remind_at,
    }
    initial = {"status": "todo", "created_at": datetime.now(UTC)}
    if reminder is not None:
        request["reminder.remind_before_minutes"] = reminder["remind_before_minutes"]
        initial["reminder"] = reminder
    try:
        item = db.todos.find_one_and_update(
            request,
            {"$setOnInsert": initial},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError:
        # A concurrent retry may have inserted the same request already.
        item = db.todos.find_one(request)
        if item is None:
            raise TodoValidationError(
                "This request_id is already used for a different task."
            ) from None
    return item, parent


def _unchanged_item(item: dict, parent: dict) -> dict:
    # Recheck the list and revision so a concurrent move or edit cannot invalidate the check.
    return {
        "_id": item["_id"],
        "list_id": {"$eq": parent["_id"], "$not": {"$type": "array"}},
        "revision": item.get("revision"),
    }


def update_personal(
    db: Database,
    user_id: ObjectId,
    todo_id: str,
    changes: dict,
    *,
    destination: dict | None = None,
    expected_revision: int | None = None,
    expected_reminder_state: str | None = None,
) -> tuple[dict, dict] | None:
    editable = {"title", "body", "due_at", "status", "remind_at", "reminder"}
    if (not changes and destination is None) or changes.keys() - editable:
        raise TodoValidationError("Supply at least one editable task field.")
    row = get_personal(db, user_id, todo_id)
    if row is None:
        return None
    item, parent = row
    if expected_revision is not None and item.get("revision", 0) != expected_revision:
        raise TodoValidationError("Task changed. Refresh and retry.")
    if "title" in changes or "body" in changes:
        _check_text(changes.get("title", item["title"]), changes.get("body", item.get("body")))
    if destination is not None and destination["_id"] != parent["_id"]:
        changes = {**changes, "list_id": destination["_id"], "updated_at": datetime.now(UTC)}
    if not changes or (changes == {"status": "done"} and item.get("status") == "done"):
        return row
    query = _unchanged_item(item, parent)
    if expected_reminder_state is not None:
        # Delivery changes reminder state without incrementing the task revision.
        query["reminder.state"] = expected_reminder_state
    updated = db.todos.find_one_and_update(
        query,
        {"$set": changes, "$inc": {"revision": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise TodoValidationError("Task changed. Refresh and retry.")
    return updated, destination or parent


def delete_personal(db: Database, user_id: ObjectId, todo_id: str, revision: int) -> bool:
    row = get_personal(db, user_id, todo_id)
    if row is None:
        return False
    item, parent = row
    if item.get("revision", 0) != revision:
        raise TodoValidationError("Task changed. Refresh and confirm deletion again.")
    result = db.todos.delete_one(_unchanged_item(item, parent))
    return result.deleted_count == 1
