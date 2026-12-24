from bson import ObjectId
from pymongo.database import Database


def list_personal(
    db: Database,
    user_id: int,
    *,
    sort: str = "ascending",
    status: str = "all",
    limit: int | None = None,
) -> list[tuple[dict, dict]]:
    lists = db.todo_lists.find(
        {"scope": "personal", "user_id": user_id},
        {"name": 1, "scope": 1, "list_type": 1, "user_id": 1},
    )
    parents = {doc["_id"]: doc for doc in lists if isinstance(doc["_id"], ObjectId)}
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

    cursor = db.todos.find(query).sort("created_at", 1 if sort == "ascending" else -1)
    if limit is not None:
        cursor = cursor.limit(limit)
    return [(item, parents[item["list_id"]]) for item in cursor]


def get_personal(db: Database, user_id: int, todo_id: str) -> tuple[dict, dict] | None:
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
