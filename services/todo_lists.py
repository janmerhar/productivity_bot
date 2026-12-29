from contextlib import AbstractContextManager
from datetime import UTC, datetime
from hashlib import sha256
from typing import Callable

from bson import ObjectId, encode
from pymongo import DeleteOne, ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from schemas.todo_lists import TodoList, TodoListCreate, TodoListPage
from services.account_service import owner_account_id
from services.todo_service import (
    TodoValidationError,
    _unchanged_item,
    default_personal_list,
    guarded_lists,
    personal_list_type,
    personal_query,
)


def owned_list(db: Database, user_id: ObjectId, list_id: str) -> dict:
    if not ObjectId.is_valid(list_id):
        raise TodoValidationError("List not found.")
    parent = db.todo_lists.find_one(
        {**personal_query(user_id), "_id": ObjectId(list_id)}
    )
    if parent is None:
        raise TodoValidationError("List not found.")
    return parent


def _items_by_list(db: Database, parents: list[dict]) -> dict[ObjectId, list[dict]]:
    items = {parent["_id"]: [] for parent in parents}
    if items:
        query = {"list_id": {"$in": list(items), "$not": {"$type": "array"}}}
        for item in db.todos.find(query, {"list_id": 1, "revision": 1}).sort("_id", 1):
            items[item["list_id"]].append(item)
    return items


def _summary(parent: dict, items: list[dict]) -> TodoList:
    # Bind confirmation to the list name and exact task versions, even if the count is unchanged.
    revision = sha256(encode({"id": parent["_id"], "name": parent["name"]}))
    for item in items:
        revision.update(encode({"id": item["_id"], "revision": item.get("revision")}))
    return TodoList(
        id=str(parent["_id"]),
        name=parent["name"],
        list_type=personal_list_type(parent),
        item_count=len(items),
        revision=revision.hexdigest(),
    )


def list_summary(db: Database, user_id: ObjectId, list_id: str) -> TodoList:
    parent = owned_list(db, user_id, list_id)
    return _summary(parent, _items_by_list(db, [parent])[parent["_id"]])


def browse_lists(db: Database, user_id: ObjectId, limit: int, offset: int) -> TodoListPage:
    query = personal_query(user_id)
    parents = sorted(db.todo_lists.find(query), key=lambda parent: (
        personal_list_type(parent) != "default",
        parent.get("name_key", parent["name"].lower()),
        parent["_id"],
    ))[offset:offset + limit + 1]
    page = parents[:limit]
    items = _items_by_list(db, page)
    return TodoListPage(
        items=[_summary(parent, items[parent["_id"]]) for parent in page],
        has_more=len(parents) > limit,
    )


def _save_list(
    db: Database,
    user_id: ObjectId,
    name: str,
    list_id: str | None,
    *,
    guard: Callable[..., AbstractContextManager],
) -> TodoList:
    name = name.strip()
    if not name or len(name) > 80:
        raise TodoValidationError("Provide a list name of 1 to 80 characters.")
    fields = {"name": name, "name_key": name.lower()}
    custom = {"scope": "personal", "user_id": user_id, "list_type": "custom", "guild_id": None, "channel_id": None}
    try:
        if list_id is None:
            default_personal_list(db, user_id)
            parent = TodoListCreate(
                name=name, name_key=name.lower(), scope="personal", user_id=user_id,
                list_type="custom", account_id=owner_account_id(db, user_id),
                created_at=datetime.now(UTC),
            ).model_dump()
            db.todo_lists.insert_one(parent)
            return _summary(parent, [])

        parent = owned_list(db, user_id, list_id)
        if personal_list_type(parent) != "custom":
            raise TodoValidationError("Only custom lists can be renamed.")
        with guard(db, parent["_id"]):
            parent = owned_list(db, user_id, list_id)
            if personal_list_type(parent) != "custom":
                raise TodoValidationError("Only custom lists can be renamed.")
            updated = db.todo_lists.find_one_and_update(
                {**custom, "_id": parent["_id"]},
                {"$set": fields},
                return_document=ReturnDocument.AFTER,
            )
    except DuplicateKeyError:
        raise TodoValidationError("A list with that name already exists.") from None
    if updated is None:
        raise TodoValidationError("List not found.")
    return _summary(updated, _items_by_list(db, [updated])[updated["_id"]])


def save_list(db: Database, user_id: ObjectId, name: str, list_id: str | None = None) -> TodoList:
    return _save_list(db, user_id, name, list_id, guard=guarded_lists)


def _remove_list_items(
    db: Database,
    user_id: ObjectId,
    list_id: str,
    revision: str,
    confirm: bool,
    *,
    delete: bool,
    guard: Callable[..., AbstractContextManager],
) -> int:
    if not confirm:
        raise TodoValidationError("Confirm the list and permanent removal of all its tasks first.")
    owned_list(db, user_id, list_id)
    with guard(db, ObjectId(list_id)):
        parent = owned_list(db, user_id, list_id)
        if delete and personal_list_type(parent) != "custom":
            raise TodoValidationError("Only custom lists can be deleted.")
        items = _items_by_list(db, [parent])[parent["_id"]]
        if _summary(parent, items).revision != revision:
            raise TodoValidationError("List or tasks changed. Browse and confirm again.")

        if items:
            result = db.todos.bulk_write([DeleteOne(_unchanged_item(item, parent)) for item in items])
            if result.deleted_count != len(items):
                raise TodoValidationError("Some tasks changed during removal. Browse and check remaining tasks.")
        if delete:
            remaining = {"list_id": {"$eq": parent["_id"], "$not": {"$type": "array"}}}
            unchanged = {
                "_id": parent["_id"],
                "user_id": user_id,
                "scope": "personal",
                "list_type": "custom",
                "name": parent["name"],
                "task_generation": parent.get("task_generation"),
            }
            if (
                db.todos.find_one(remaining, {"_id": 1})
                or not db.todo_lists.delete_one(unchanged).deleted_count
            ):
                raise TodoValidationError("List changed during removal. Browse and check remaining tasks.")
        return len(items)


def remove_list_items(
    db: Database, user_id: ObjectId, list_id: str, revision: str, confirm: bool, *, delete: bool
) -> int:
    return _remove_list_items(
        db, user_id, list_id, revision, confirm, delete=delete, guard=guarded_lists
    )
