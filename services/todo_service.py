import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from schemas.todo_lists import TodoListCreate
from schemas.todos import TodoCreate
from services.account_service import account_id, ensure_identity_indexes, owner_account_id
from services.timezone_settings import normalize_timezone
from services.todo_deadlines import deadline_filter, validate_due_date


class TodoValidationError(ValueError):
    """Task validation failures safe to display to the caller."""


def ensure_shared_indexes(db: Database) -> None:
    db.todo_lists.create_index([("scope", 1), ("user_id", 1), ("name_key", 1)], unique=True,
        partialFilterExpression={"scope": "personal"}, name="todo_lists_personal_name_unique")
    db.todos.create_index([("list_id", 1), ("request_id", 1)], unique=True,
        partialFilterExpression={"request_id": {"$exists": True}})


def ensure_mcp_indexes(db: Database) -> None:
    ensure_shared_indexes(db)
    ensure_identity_indexes(db)
    db.todo_lists.create_index(
        [("user_id", 1), ("scope", 1), ("list_type", 1)],
        unique=True,
        partialFilterExpression={"scope": "personal", "list_type": "default"},
    )
    db.todos.create_index([("list_id", 1), ("created_at", -1), ("_id", -1)])


@contextmanager
def resolve_todo_account(db: Database, identity, discord_db: Database | None, *, create: bool = False):
    claim = identity.discord_user_id if identity.issuer != "local" else None
    create_identity = create or (claim is not None and discord_db is not None)
    existing_identity = db.identities.find_one(
        {"_id": {"issuer": identity.issuer, "subject": identity.subject}},
        {"account_id": 1},
    )
    initial_account_id = None
    if (
        existing_identity is None
        and create_identity
        and claim is not None
        and discord_db is not None
    ):
        existing_link = db.identities.find_one(
            {"discord_user_id": claim},
            {"account_id": 1},
        )
        if existing_link:
            discord_account = db.identities.find_one(
                {"_id": {"issuer": "discord", "subject": str(claim)}},
                {"account_id": 1},
            )
            has_auth_login = db.identities.find_one(
                {
                    "account_id": existing_link["account_id"],
                    "_id.issuer": {"$ne": "discord"},
                },
                {"_id": 1},
            )
            if discord_account and not has_auth_login:
                initial_account_id = discord_account["account_id"]
    owner = (
        existing_identity["account_id"]
        if existing_identity
        else account_id(
            db,
            identity.issuer,
            identity.subject,
            create=create_identity,
            initial_account_id=initial_account_id,
        )
    )
    if owner is None:
        yield db, None, None
        return
    binding = db.identities.find_one({"account_id": owner, "discord_user_id": {"$exists": True}})
    if not binding and claim is not None and discord_db is not None:
        ensure_identity_indexes(db)
        try:
            binding = db.identities.find_one_and_update(
                {"_id": {"issuer": identity.issuer, "subject": identity.subject},
                 "account_id": owner, "discord_user_id": {"$exists": False}},
                {"$set": {"discord_user_id": claim, "discord_link_state": "active"}},
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            raise TodoValidationError("Discord account already linked. Prove both accounts before importing.") from None
        if binding is None:
            raise TodoValidationError("Account link changed. Reconnect and retry.")
    if binding:
        if claim != binding["discord_user_id"] or discord_db is None:
            raise TodoValidationError("Discord sharing requires the original verified Discord login and configured storage.")
        if binding.get("discord_link_state", "active") == "active":
            # Check the configured store before routing; never substitute an empty private workspace.
            discord_db.todo_lists.find_one({"scope": "personal", "user_id": claim}, {"_id": 1})
            yield discord_db, claim, owner
            return
        if db.mcp_todo_imports.find_one({"_id": owner, "state": "migrating"}):
            raise TodoValidationError("Account import needs recovery. Keep access paused.")
        if binding["discord_link_state"] != "pending":
            raise TodoValidationError("Account import is paused. Contact the operator.")
    yield db, owner, owner


DueFilter = Literal["today", "overdue", "today_or_overdue"]
CompletionFilter = Literal["today", "yesterday", "this_week", "last_week", "this_month", "last_month"]


def _local_midnight(timezone: str | None, now: datetime) -> datetime:
    if not timezone:
        raise TodoValidationError("Ask for the user's timezone and save it with set_timezone first.")
    return now.astimezone(ZoneInfo(timezone)).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)


def due_window(due: DueFilter, timezone: str | None, now: datetime) -> tuple[datetime | None, datetime]:
    if due == "overdue":
        return None, now
    midnight = _local_midnight(timezone, now)
    tomorrow = (midnight + timedelta(days=1)).astimezone(UTC)
    return (midnight.astimezone(UTC) if due == "today" else None), tomorrow


def completion_window(period: CompletionFilter, timezone: str | None, now: datetime) -> tuple[datetime, datetime]:
    today = _local_midnight(timezone, now)
    if period in ("today", "yesterday"):
        start = today if period == "today" else today - timedelta(days=1)
        end = start + timedelta(days=1)
    elif period in ("this_week", "last_week"):
        start = today - timedelta(days=today.weekday())
        if period == "last_week":
            start -= timedelta(weeks=1)
        end = start + timedelta(weeks=1)
    else:
        start = today.replace(day=1)
        if period == "last_month":
            start = (start - timedelta(days=1)).replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1)
    return start.astimezone(UTC), end.astimezone(UTC)


def personal_lists(db: Database, user_id: int | ObjectId) -> dict[ObjectId, dict]:
    lists = db.todo_lists.find(
        personal_query(user_id),
        {"name": 1, "scope": 1, "list_type": 1, "user_id": 1},
    )
    return {doc["_id"]: doc for doc in lists if isinstance(doc["_id"], ObjectId)}


def list_personal(
    db: Database,
    user_id: int | ObjectId,
    *,
    sort: str = "ascending",
    status: str = "all",
    query: str | None = None,
    due_range: tuple[datetime | None, datetime] | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[tuple[dict, dict]]:
    rows, _ = list_items_page(
        db, personal_lists(db, user_id), sort=sort, status=status, query=query,
        due_range=due_range, limit=limit, offset=offset,
    )
    return rows


def list_items_page(
    db: Database,
    parents: dict[ObjectId, dict],
    *,
    sort: str,
    status: str,
    query: str | None = None,
    due_range: tuple[datetime | None, datetime] | None = None,
    completed_range: tuple[datetime, datetime] | None = None,
    limit: int | None,
    offset: int,
    due_period: str | None = None,
    timezone: str | None = None,
    now: datetime | None = None,
) -> tuple[list[tuple[dict, dict]], int]:
    if due_period is not None and (due_range is not None or completed_range is not None):
        raise ValueError("Use due_period without due_range or completed_range.")
    if not parents:
        return [], 0

    # MongoDB's $in also matches arrays containing an owned ID.
    filters: list[dict] = [{"list_id": {"$in": list(parents), "$not": {"$type": "array"}}}]
    if status in ("open", "active"):
        filters.append({"status": {"$ne": "done"}})  # Includes legacy items without a status.
    elif status == "todo":
        filters.append({"$or": [
            {"status": "todo"},
            {"status": {"$exists": False}},
            {"status": None},
            {"status": ""},
        ]})
    elif status == "in_progress":
        filters.append({"status": "in_progress"})
    elif status == "done":
        filters.append({"status": "done"})
    elif status != "all":
        raise ValueError("Invalid Todo status filter.")

    window = completed_range or due_range
    sort_field = "created_at"
    if window:
        sort_field = "completed_at" if completed_range else "due_at"
        start, end = window
        bounds = {"$lt": end, "$not": {"$type": "array"}}
        if start is not None:
            bounds["$gte"] = start
        filters.append({sort_field: bounds})
    zone_name = None
    if due_period is not None:
        zone_name = normalize_timezone(timezone) if isinstance(timezone, str) else None
        if zone_name is None:
            raise ValueError("Choose a valid timezone for the due filter.")
        when = now if now is not None else datetime.now(UTC)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        filters.append(deadline_filter(due_period, zone_name, when))

    search_text = (query or "").strip()
    if search_text:
        pattern = {"$regex": re.escape(search_text), "$options": "i"}
        matching_lists = [
            list_id for list_id, parent in parents.items()
            if search_text.lower() in str(parent.get("name") or "").lower()
        ]
        search_filters = [{"title": pattern}, {"body": pattern}]
        if matching_lists:
            search_filters.append({"list_id": {"$in": matching_lists}})
        filters.append({"$or": search_filters})

    item_query = filters[0] if len(filters) == 1 else {"$and": filters}
    direction = 1 if sort == "ascending" else -1
    if due_period is not None:
        pipeline: list[dict] = [
            {"$match": item_query},
            {"$set": {"_due_sort_instant": {"$ifNull": [
                "$due_at",
                {"$ifNull": [
                    {"$dateFromString": {
                        "dateString": "$due_date",
                        "format": "%Y-%m-%d",
                        "timezone": zone_name,
                        "onError": None,
                        "onNull": None,
                    }},
                    datetime(1970, 1, 1, tzinfo=UTC),
                ]},
            ]}}},
            {"$sort": {"_due_sort_instant": direction, "_id": direction}},
        ]
        if offset:
            pipeline.append({"$skip": offset})
        if limit is not None:
            pipeline.append({"$limit": limit + 1})
        rows = []
        for item in db.todos.aggregate(pipeline):
            item.pop("_due_sort_instant", None)
            rows.append((item, parents[item["list_id"]]))
        total = db.todos.count_documents(item_query)
        if limit is not None and len(rows) > limit:
            return rows[:limit], total
        return rows, total
    ordering = [(sort_field, direction)]
    if limit is not None or window:
        ordering.append(("_id", direction))  # Break ties between pages.
    cursor = db.todos.find(item_query).sort(ordering)
    if offset:
        cursor = cursor.skip(offset)
    if limit is not None:
        cursor = cursor.limit(limit + 1)
    rows = [(item, parents[item["list_id"]]) for item in cursor]
    if (limit is not None and len(rows) > limit) or (offset and not rows):
        return rows[:limit], db.todos.count_documents(item_query)
    return rows, offset + len(rows)


def get_personal(db: Database, user_id: int | ObjectId, todo_id: str) -> tuple[dict, dict] | None:
    if not isinstance(todo_id, str) or not ObjectId.is_valid(todo_id):
        return None

    item = db.todos.find_one({"_id": ObjectId(todo_id)})
    if item is None or not isinstance(item.get("list_id"), ObjectId):
        return None

    parent = db.todo_lists.find_one(
        {**personal_query(user_id), "_id": item["list_id"]}
    )
    if parent is None:
        return None
    return item, parent


def _check_text(title: str, body: str | None) -> None:
    if not title or len(title) > 100 or "\n" in title or "\r" in title:
        raise TodoValidationError("Provide a single-line title of 1 to 100 characters.")
    if len(title) + len(body or "") > 800:
        raise TodoValidationError("Title and description together must be at most 800 characters.")


def personal_query(user_id: int | ObjectId) -> dict:
    return {
        "_id": {"$type": "objectId"},
        "scope": {"$eq": "personal", "$not": {"$type": "array"}},
        "user_id": {"$eq": user_id, "$not": {"$type": "array"}},
        "guild_id": {"$eq": None, "$not": {"$type": "array"}},
        "channel_id": {"$eq": None, "$not": {"$type": "array"}},
    }


def personal_list_type(parent: dict) -> str:
    return parent.get("list_type") or ("default" if parent.get("name_key") == "personal" or parent.get("name") == "Personal" else "custom")


def default_personal_list(db: Database, user_id: int | ObjectId, *, create: bool = True) -> dict | None:
    if isinstance(user_id, int):
        candidates = list(db.todo_lists.find({**personal_query(user_id), "$or": [
            {"name_key": "personal"}, {"name": "Personal", "list_type": {"$exists": False}}, {"list_type": "default"},
        ]}))
        if len(candidates) > 1 or (candidates and personal_list_type(candidates[0]) != "default"):
            raise TodoValidationError("Personal list is ambiguous. Resolve it in Discord first.")
        if candidates:
            return candidates[0]
        if not create:
            return None
        query = {**personal_query(user_id), "name_key": "personal"}
        query.pop("_id")
        fields = TodoListCreate(
            name="Personal", name_key="personal", list_type="default", scope="personal",
            user_id=user_id, account_id=owner_account_id(db, user_id),
            guild_id=None, channel_id=None, created_at=datetime.now(UTC),
        ).model_dump(exclude_unset=True)
        try:
            db.todo_lists.update_one(query, {"$setOnInsert": fields}, upsert=True)
        except DuplicateKeyError:
            pass
        return default_personal_list(db, user_id, create=False)
    if not create:
        return db.todo_lists.find_one({**personal_query(user_id), "list_type": "default"})
    fields = TodoListCreate(
        name="Personal", name_key="personal", user_id=user_id, scope="personal",
        account_id=owner_account_id(db, user_id),
    ).model_dump(exclude_unset=True)
    return db.todo_lists.find_one_and_update(
        {**personal_query(user_id), "list_type": "default"},
        {"$setOnInsert": fields},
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
    status: str = "todo",
    assignee_id: int | None = None,
    creator_id: int | ObjectId | None = None,
    slack_due_alert: dict | None = None,
    due_date: str | None = None,
) -> tuple[dict, dict]:
    _check_text(title, body)
    if status not in {"todo", "in_progress", "done"}:
        raise TodoValidationError("Invalid Todo status.")
    if due_date is not None:
        try:
            due_date = validate_due_date(due_date)
        except ValueError as exc:
            raise TodoValidationError(str(exc)) from None
    if due_at is not None and due_date is not None:
        raise TodoValidationError("Choose either a due date or a due time, not both.")
    if due_date is not None and (
        remind_at is not None or reminder is not None or slack_due_alert is not None
    ):
        raise TodoValidationError("Date-only deadlines cannot have exact-time reminders or alerts.")
    account_id = parent.get("account_id") or owner_account_id(db, parent.get("user_id"))
    now = datetime.now(UTC)
    new_todo = TodoCreate(
        list_id=parent["_id"],
        request_id=request_id,
        title=title,
        body=body,
        status=status,
        assignee_id=assignee_id,
        due_at=due_at,
        due_date=due_date,
        remind_at=remind_at,
        completed_at=now if status == "done" else None,
        created_at=now,
        updated_at=now,
        title_key=title.lower(),
        created_by_user_id=creator_id if creator_id is not None else parent["user_id"],
        account_id=account_id,
        reminder=reminder,
        slack_due_alert=slack_due_alert,
    )
    request = {
        "list_id": {"$eq": parent["_id"], "$not": {"$type": "array"}},
        "request_id": {"$eq": request_id, "$not": {"$type": "array"}},
        "title": new_todo.title,
        "body": new_todo.body,
        "status": new_todo.status,
        "assignee_id": new_todo.assignee_id,
        "due_at": new_todo.due_at,
        "due_date": new_todo.due_date,
        "remind_at": new_todo.remind_at,
    }
    # Equality filters above become part of the upserted document; everything else is $setOnInsert.
    initial = new_todo.model_dump(
        exclude={
            "list_id", "request_id", "title", "body", "status", "assignee_id",
            "due_at", "due_date", "remind_at", "account_id", "reminder", "slack_due_alert",
        }
    )
    if account_id is not None:
        initial["account_id"] = account_id
    if reminder is not None:
        request["reminder.remind_before_minutes"] = reminder["remind_before_minutes"]
        if "reminder_delivery" in reminder:
            request["reminder.reminder_delivery"] = reminder["reminder_delivery"]
        initial["reminder"] = reminder
    if slack_due_alert is not None:
        request["slack_due_alert.enabled"] = True
        request["slack_due_alert.due_at"] = slack_due_alert["due_at"]
        initial["slack_due_alert"] = slack_due_alert
    with guarded_lists(db, parent["_id"]) as parents:
        current = parents[parent["_id"]]
        if current.get("scope") != parent.get("scope") or current.get("user_id") != parent.get("user_id"):
            raise TodoValidationError("List changed. Refresh and retry.")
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
        if parent.get("list_type") == "custom":
            result = db.todo_lists.update_one(
                {"_id": parent["_id"], "user_id": parent.get("user_id"), "scope": parent["scope"]},
                {"$inc": {"task_generation": 1}},
            )
            if not result.matched_count:
                db.todos.delete_one(_unchanged_item(item, parent))
                raise TodoValidationError("List no longer exists.")
    return item, parent


MAX_CAPTURE = 20


def capture_titles(
    db: Database, parent: dict, creator_id: int | ObjectId, entries: list[tuple[str, str]],
) -> tuple[dict[int, dict], dict[int, str]]:
    """Save (request ID, title) pairs independently, keyed by one-based input position."""
    if not 1 <= len(entries) <= MAX_CAPTURE:
        raise TodoValidationError(f"Provide 1 to {MAX_CAPTURE} task titles.")
    if parent.get("scope") == "personal" and parent.get("user_id") != creator_id:
        raise TodoValidationError("List not found.")
    saved, failed = {}, {}
    seen = set()
    for position, (key, title) in enumerate(entries, start=1):
        if key in seen:
            failed[position] = "Use a separate request_id for each task."
            continue
        seen.add(key)
        try:
            saved[position], _ = create_in_list(
                db, parent, key, title.strip(), None, None, creator_id=creator_id,
            )
        except TodoValidationError as exc:
            failed[position] = str(exc)
        except PyMongoError:
            failed[position] = "Save unconfirmed. Check the list before resubmitting."
            for remaining in range(position + 1, len(entries) + 1):
                failed[remaining] = "Skipped because storage is unavailable."
            break
    return saved, failed


def duplicate_personal(
    db: Database,
    user_id: int | ObjectId,
    todo_id: str,
    request_id: str,
) -> tuple[dict, dict] | None:
    row = get_personal(db, user_id, todo_id)
    if row is None:
        return None
    item, parent = row
    status = item.get("status") if item.get("status") in {"todo", "in_progress", "done"} else "todo"
    return create_in_list(
        db,
        parent,
        request_id,
        item["title"],
        item.get("body"),
        item.get("due_at"),
        status=status,
        assignee_id=item.get("assignee_id"),
        due_date=item.get("due_date"),
    )


def _unchanged_item(item: dict, parent: dict) -> dict:
    # Recheck the list and revision so a concurrent move or edit cannot invalidate the check.
    return {
        "_id": item["_id"],
        "list_id": {"$eq": parent["_id"], "$not": {"$type": "array"}},
        "revision": item.get("revision"),
    }


def _same_utc_datetime(first: object, second: object) -> bool:
    if not isinstance(first, datetime) or not isinstance(second, datetime):
        return first == second
    first = first.replace(tzinfo=UTC) if first.tzinfo is None else first.astimezone(UTC)
    second = second.replace(tzinfo=UTC) if second.tzinfo is None else second.astimezone(UTC)
    return first == second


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
    editable = {
        "title",
        "body",
        "due_at",
        "due_date",
        "status",
        "remind_at",
        "reminder",
        "slack_due_alert",
    }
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
    if changes.get("status") == "done":
        changes.setdefault("slack_due_alert", None)
    if (
        "due_at" in changes
        and not _same_utc_datetime(changes.get("due_at"), item.get("due_at"))
        and "slack_due_alert" not in changes
    ):
        changes["slack_due_alert"] = None
    query = _unchanged_item(item, parent)
    if expected_reminder_state is not None:
        # Delivery changes reminder state without incrementing the task revision.
        query["reminder.state"] = expected_reminder_state
    updated = guarded_item_update(db,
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
    result = guarded_item_delete(db, _unchanged_item(item, parent))
    return result.deleted_count == 1


@contextmanager
def guarded_lists(db: Database, *list_ids, known_lists=None):
    held = []
    parents = {}
    token = uuid4().hex
    known = {
        doc["_id"]: doc
        for doc in (known_lists or ())
        if isinstance(doc, dict) and isinstance(doc.get("_id"), ObjectId)
    }
    try:
        for list_id in sorted({value for value in list_ids if isinstance(value, ObjectId)}):
            known_parent = known.get(list_id)
            parent = (
                known_parent
                if known_parent and known_parent.get("scope") == "personal"
                else None
            )
            if parent is None:
                parent = db.todo_lists.find_one({"_id": list_id})
            if parent is None:
                raise TodoValidationError("List no longer exists.")
            if parent.get("scope") == "personal":
                locked = db.todo_lists.find_one_and_update(
                    {"_id": list_id, "mcp_write_token": None},
                    {"$set": {"mcp_write_token": token}},
                    return_document=ReturnDocument.AFTER,
                )
                if locked is None:
                    if db.todo_lists.find_one({"_id": list_id}, {"_id": 1}) is None:
                        raise TodoValidationError("List no longer exists.")
                    raise TodoValidationError("List is busy. Refresh and retry.")
                held.append(list_id)
                parent = locked
            parents[list_id] = parent
        yield parents
    finally:
        for list_id in held:
            db.todo_lists.update_one({"_id": list_id, "mcp_write_token": token}, {"$unset": {"mcp_write_token": ""}})


def _normalize_deadline_update(changes: dict, unset: dict, item: dict) -> None:
    if changes.get("due_at") is not None and changes.get("due_date") is not None:
        raise TodoValidationError("Choose either a due date or a due time, not both.")
    if "due_date" in changes:
        if changes["due_date"] is not None:
            try:
                changes["due_date"] = validate_due_date(changes["due_date"])
            except ValueError as exc:
                raise TodoValidationError(str(exc)) from None
            if changes.get("remind_at") is not None or changes.get("reminder") is not None:
                raise TodoValidationError(
                    "Date-only deadlines cannot have exact-time reminders or alerts."
                )
            changes["due_at"] = None
            if item.get("reminder") is not None or "reminder" in changes:
                changes["reminder"] = None
            if item.get("remind_at") is not None or "remind_at" in changes:
                changes["remind_at"] = None
            if item.get("slack_due_alert") is not None or "slack_due_alert" in changes:
                changes["slack_due_alert"] = None
        else:
            changes.pop("due_date")
            unset["due_date"] = ""
    elif changes.get("due_at") is not None and item.get("due_date") is not None:
        unset["due_date"] = ""
    for key in unset:
        changes.pop(key, None)


def guarded_item_update(
    db: Database,
    query: dict,
    update: dict,
    *,
    bot_write=False,
    item=None,
    parent=None,
    **kwargs,
):
    provided_item = item
    original_query = query
    if item is None:
        item = db.todos.find_one(query)
    if item is None:
        return None
    if isinstance(item.get("_id"), ObjectId):
        query = {**query, "_id": item["_id"]}
    changes = dict(update.get("$set", {}))
    unset: dict[str, str] = {}
    with guarded_lists(
        db,
        item.get("list_id"),
        changes.get("list_id"),
        known_lists=[parent] if parent is not None else None,
    ) as parents:
        parent_id = item.get("list_id")
        target_id = changes.get("list_id", parent_id)
        parent_doc = parents.get(parent_id) if isinstance(parent_id, ObjectId) else None
        target = parents.get(target_id) if isinstance(target_id, ObjectId) else None
        if parent_doc and parent_doc.get("scope") == "personal" and target and (
            target.get("scope") != "personal" or target.get("user_id") != parent_doc.get("user_id")
        ):
            raise TodoValidationError("Destination must belong to the same personal owner.")
        if "title" in changes:
            changes["title_key"] = changes["title"].strip().lower()
        if "status" in changes:
            if changes["status"] != "done":
                changes["completed_at"] = None
            elif item.get("status") != "done":
                changes["completed_at"] = changes.get("updated_at") or datetime.now(UTC)
        _normalize_deadline_update(changes, unset, item)
        if bot_write and item.get("reminder") and (changes.get("status") == "done" or (
            "due_at" in changes and not _same_utc_datetime(changes["due_at"], item.get("due_at")) and "reminder" not in changes
        )):
            changes.update(reminder=None, remind_at=None)
        if bot_write and item.get("slack_due_alert") and (
            changes.get("status") == "done"
            or (
                "due_at" in changes
                and not _same_utc_datetime(changes["due_at"], item.get("due_at"))
                and "slack_due_alert" not in changes
            )
        ):
            changes["slack_due_alert"] = None
        if "slack_due_alert" in changes and changes["slack_due_alert"] is None:
            changes.pop("slack_due_alert")
            unset["slack_due_alert"] = ""
        combined_unset = {**update.get("$unset", {}), **unset}
        for key in combined_unset:
            changes.pop(key, None)
        update_document = {
            **update,
            "$set": changes,
            "$inc": {**update.get("$inc", {}), "revision": 1},
        }
        if combined_unset:
            update_document["$unset"] = combined_unset
        updated = db.todos.find_one_and_update(
            {**query, "list_id": item.get("list_id"), "revision": item.get("revision")},
            update_document,
            return_document=ReturnDocument.AFTER,
        )
    if updated is None and provided_item is not None:
        return guarded_item_update(db, original_query, update, bot_write=bot_write, **kwargs)
    return updated


def guarded_item_delete(db: Database, query: dict, *, item=None, parent=None):
    provided_item = item
    original_query = query
    if item is None:
        item = db.todos.find_one(query)
    if isinstance(item, dict) and isinstance(item.get("_id"), ObjectId):
        query = {**query, "_id": item["_id"]}
    with guarded_lists(
        db,
        item.get("list_id") if item else None,
        known_lists=[parent] if parent is not None else None,
    ):
        deleted = db.todos.delete_one({**query, **({"list_id": item.get("list_id"), "revision": item.get("revision")} if item else {})})
    if deleted.deleted_count == 0 and provided_item is not None:
        return guarded_item_delete(db, original_query)
    return deleted


def guarded_insert(db: Database, parent: dict, document: dict):
    account_id = parent.get("account_id") or owner_account_id(db, parent.get("user_id"))
    if account_id is not None:
        document["account_id"] = account_id
    with guarded_lists(db, parent["_id"], known_lists=[parent]) as parents:
        parent_id = parent.get("_id")
        current = parents.get(parent_id) if isinstance(parent_id, ObjectId) else None
        if current is None or current.get("user_id") != parent.get("user_id"):
            raise TodoValidationError("List changed. Refresh and retry.")
        result = db.todos.insert_one(document)
        db.todo_lists.update_one({"_id": parent_id}, {"$inc": {"task_generation": 1}})
        return result
