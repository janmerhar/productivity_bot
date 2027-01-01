from __future__ import annotations

import asyncio
import json
import re
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from bson import ObjectId, encode
from pymongo import DeleteOne, ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from services.todo_deadlines import parse_deadline, validate_due_date
from services.timezone_settings import normalize_timezone
from slack_bot.lists import (
    LIST_NAME_ACTION_ID,
    LIST_NAME_BLOCK_ID,
    LIST_NAME_ERROR,
    is_valid_list_name,
)
from slack_bot.policy import (
    can_share,
    eligible_members,
    is_workspace_admin,
    load_policy,
)
from slack_bot.todos import (
    DATE_ONLY_ALERT_ERROR,
    EDIT_TITLE_BLOCK_ID,
    MAX_NOTES_LENGTH,
    MAX_TITLE_LENGTH,
    NOTES_ACTION_ID,
    NOTES_BLOCK_ID,
    STATUS_ACTION_ID,
    STATUS_BLOCK_ID,
    STATUS_LABELS,
    TITLE_ACTION_ID,
    TITLE_BLOCK_ID,
    escape_slack_text,
    is_valid_title,
    local_due_fields,
    validate_edit_fields,
)


SHORTCUT_ADD_SHARED_TODO = "add_shared_todo"
PAGE_SIZE = 5
MAX_LIST_OPTIONS = 100
MAX_PAGE = 10_000
UNASSIGN_VALUE = "__unassign__"

ACTION_SHARED_PREV = "previous_shared_list_page"
ACTION_SHARED_NEXT = "next_shared_list_page"
ACTION_SHARED_NEW_TASK = "new_shared_task"
ACTION_SHARED_CREATE = "create_shared_list"
ACTION_SHARED_RENAME = "rename_shared_list"
ACTION_SHARED_CLEAR = "clear_shared_list"
ACTION_SHARED_DELETE = "delete_shared_list"
ACTION_SHARED_SEARCH = "search_shared_tasks"
ACTION_SHARED_OPEN = "open_shared_lists"
ACTION_SHARED_COMPLETE = "complete_shared_task"
ACTION_SHARED_REOPEN = "reopen_shared_task"
ACTION_SHARED_START = "start_shared_task"
ACTION_SHARED_TODO = "todo_shared_task"
ACTION_SHARED_EDIT = "edit_shared_task"
ACTION_SHARED_DELETE_TASK = "delete_shared_task"
ACTION_SHARED_ASSIGN = "assign_shared_task"

MODAL_SHARED_CREATE = "create_shared_list_modal"
MODAL_SHARED_RENAME = "rename_shared_list_modal"
MODAL_SHARED_CONFIRM = "confirm_shared_list_modal"
MODAL_SHARED_CAPTURE = "capture_shared_task_modal"
MODAL_SHARED_EDIT = "edit_shared_task_modal"
MODAL_SHARED_DELETE_TASK = "delete_shared_task_modal"
MODAL_SHARED_ASSIGN = "assign_shared_task_modal"
MODAL_SHARED_SEARCH = "search_shared_tasks_modal"

DESTINATION_BLOCK_ID = "shared_destination_block"
DESTINATION_ACTION_ID = "shared_destination"
CAPTURE_TITLE_BLOCK_ID = "shared_task_title_block"
CAPTURE_TITLE_ACTION_ID = "shared_task_title"
CAPTURE_NOTES_BLOCK_ID = "shared_task_notes_block"
CAPTURE_NOTES_ACTION_ID = "shared_task_notes"
CAPTURE_ASSIGNEE_BLOCK_ID = "shared_task_assignee_block"
CAPTURE_ASSIGNEE_ACTION_ID = "shared_task_assignee"
SEARCH_BLOCK_ID = "shared_search_block"
SEARCH_ACTION_ID = "shared_search"
ASSIGN_BLOCK_ID = "shared_assign_block"
ASSIGN_ACTION_ID = "shared_assign"
SHARED_DUE_DATE_BLOCK_ID = "shared_task_due_date_block"
SHARED_DUE_DATE_ACTION_ID = "shared_task_due_date"
SHARED_DUE_TIME_BLOCK_ID = "shared_task_due_time_block"
SHARED_DUE_TIME_ACTION_ID = "shared_task_due_time"
SHARED_DUE_ALERT_BLOCK_ID = "shared_task_due_alert_block"
SHARED_DUE_ALERT_ACTION_ID = "shared_task_due_alert"
SHARED_DUE_ALERT_ENABLED_VALUE = "enabled"
SHARED_DUE_ALERT_OFF_VALUE = "off"

DENIED_MESSAGE = "Shared tasks are unavailable in this channel."
NOT_FOUND_MESSAGE = "This shared task or list is unavailable."
STALE_MESSAGE = "Shared data changed. Refresh and try again."
CARD_MISSING_MESSAGE = (
    "The channel card is unavailable. Open the shared lists to recover it."
)
BUSY_MESSAGE = "This list is busy. Refresh and retry."
CAPTURE_TITLE_ERROR = "Use a single-line title of 1 to 100 characters."
CAPTURE_NOTES_ERROR = "Title and notes together must be at most 800 characters."
SHARED_DUE_FORMAT_ERROR = "Choose a valid due date and time."
SHARED_DUE_TIMEZONE_ERROR = "Use a valid IANA timezone, such as Europe/Ljubljana."
SHARED_DUE_TIMEZONE_REQUIRED = (
    "Set your timezone with `/pbot settings` before adding a shared deadline."
)
SHARED_DUE_ALERT_REQUIRED = (
    "Choose a due date and time to enable a deadline DM alert."
)
SHARED_DUE_ALERT_FUTURE = (
    "Choose a future due date and time to enable a deadline DM alert."
)
_UNSET = object()


class SharedError(ValueError):
    pass


class SharedDenied(SharedError):
    pass


class SharedNotFound(SharedError):
    pass


class SharedStale(SharedError):
    pass


def current_utc() -> datetime:
    return datetime.now(UTC)


def _utc_datetime(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _normalized_timezone(value: object) -> str | None:
    return normalize_timezone(value) if isinstance(value, str) else None


def _validate_deadline_record(
    due_at: object,
    due_timezone: object,
    due_alert_enabled: bool,
    *,
    due_date: object = None,
) -> tuple[datetime | None, str | None, str | None, bool]:
    zone = _normalized_timezone(due_timezone)
    if due_timezone is not None and zone is None:
        raise SharedError(SHARED_DUE_TIMEZONE_ERROR)
    if due_at is not None and due_date is not None:
        raise SharedError("Choose either a due date or a due time, not both.")
    if due_date is not None:
        try:
            clean_date = validate_due_date(due_date)
        except ValueError as exc:
            raise SharedError(str(exc)) from None
        if due_alert_enabled:
            raise SharedError(DATE_ONLY_ALERT_ERROR)
        if zone is None:
            raise SharedError(SHARED_DUE_TIMEZONE_REQUIRED)
        return None, clean_date, zone, False
    if due_at is None:
        if due_alert_enabled:
            raise SharedError(SHARED_DUE_ALERT_REQUIRED)
        return None, None, zone, False
    if (
        not isinstance(due_at, datetime)
        or due_at.tzinfo is None
        or due_at.utcoffset() is None
    ):
        raise SharedError(SHARED_DUE_FORMAT_ERROR)
    if zone is None:
        raise SharedError(SHARED_DUE_TIMEZONE_REQUIRED)
    return due_at.astimezone(UTC), None, zone, bool(due_alert_enabled)


def validate_shared_deadline_fields(
    date_value: str,
    time_value: str,
    alert_enabled: bool,
    timezone: str | None,
    now: datetime,
) -> tuple[datetime | None, str | None, dict[str, str]]:
    date_text = date_value if isinstance(date_value, str) else ""
    time_text = time_value if isinstance(time_value, str) else ""
    date_text = date_text.strip()
    time_text = time_text.strip()
    if not date_text and not time_text:
        if alert_enabled:
            return None, None, {
                SHARED_DUE_ALERT_BLOCK_ID: SHARED_DUE_ALERT_REQUIRED
            }
        return None, None, {}
    if not date_text:
        return None, None, {
            SHARED_DUE_DATE_BLOCK_ID: "Choose a due date for the due time."
        }
    zone = _normalized_timezone(timezone)
    if zone is None:
        error = (
            SHARED_DUE_TIMEZONE_REQUIRED
            if not isinstance(timezone, str) or not timezone.strip()
            else SHARED_DUE_TIMEZONE_ERROR
        )
        return None, None, {SHARED_DUE_DATE_BLOCK_ID: error}
    try:
        parsed = parse_deadline(date_text, time_text, zone)
    except ValueError as exc:
        return None, None, {SHARED_DUE_DATE_BLOCK_ID: str(exc)}
    due_at = parsed["due_at"]
    due_date = parsed["due_date"]
    if due_date is not None:
        if alert_enabled:
            return None, None, {
                SHARED_DUE_ALERT_BLOCK_ID: DATE_ONLY_ALERT_ERROR
            }
        return None, due_date, {}
    if alert_enabled:
        now_utc = _utc_datetime(now) or current_utc()
        if due_at is None or due_at <= now_utc:
            return due_at, None, {
                SHARED_DUE_ALERT_BLOCK_ID: SHARED_DUE_ALERT_FUTURE
            }
    return due_at, None, {}


def _deadline_text(task: dict) -> str | None:
    due_at = task.get("due_at")
    if not isinstance(due_at, datetime):
        stored_date = task.get("due_date")
        if isinstance(stored_date, str):
            try:
                return f"Due {validate_due_date(stored_date)} (date only)"
            except ValueError:
                pass
        return None
    zone = _normalized_timezone(task.get("due_timezone"))
    if zone is None:
        return None
    due_date, due_time = local_due_fields(due_at, zone)
    if not due_date or not due_time:
        return None
    return f"Due {due_date} {due_time} ({zone})"


def normalize_page(page: object) -> int:
    if type(page) is not int or page < 0:
        return 0
    return min(page, MAX_PAGE)


def ensure_shared_indexes(db: Database) -> None:
    db.slack_shared_lists.create_index(
        [("team", 1), ("channel", 1), ("name_key", 1)],
        unique=True,
        name="slack_shared_list_name_unique",
    )
    db.slack_shared_tasks.create_index(
        [("team", 1), ("channel", 1), ("request_id", 1)],
        unique=True,
        partialFilterExpression={"request_id": {"$type": "string"}},
        name="slack_shared_task_request_unique",
    )
    db.slack_shared_tasks.create_index(
        [("team", 1), ("channel", 1), ("parent", 1), ("_id", 1)],
        name="slack_shared_task_parent",
    )
    db.slack_shared_tasks.create_index(
        [("team", 1), ("assignee", 1)],
        name="slack_shared_task_assignee",
    )


def _response_data(response: object) -> dict:
    data = getattr(response, "data", response)
    return dict(data) if isinstance(data, dict) else {}


async def authorize_shared(
    client,
    db: Database,
    team: str,
    channel: str,
    user: str,
) -> dict:
    if db is None or client is None:
        raise SharedDenied(DENIED_MESSAGE)
    policy = await asyncio.to_thread(load_policy, db, team)
    if not await can_share(client, team, channel, user, policy):
        raise SharedDenied(DENIED_MESSAGE)
    return policy


def _list_query(team: str, channel: str) -> dict:
    return {
        "team": {"$eq": team, "$not": {"$type": "array"}},
        "channel": {"$eq": channel, "$not": {"$type": "array"}},
    }


def _list_id(list_id: object) -> ObjectId | None:
    if not isinstance(list_id, str) or not ObjectId.is_valid(list_id):
        return None
    return ObjectId(list_id)


def _task_id(task_id: object) -> ObjectId | None:
    return _list_id(task_id)


def _clean_list_name(name: object) -> str:
    if not is_valid_list_name(name):
        raise SharedError("Provide a list name of 1 to 80 characters.")
    return name.strip()


def _clean_task_fields(title: object, body: object) -> tuple[str, str | None]:
    if not is_valid_title(title):
        raise SharedError(CAPTURE_TITLE_ERROR)
    body_text = body.strip() if isinstance(body, str) else ""
    if len(title) + len(body_text) > MAX_NOTES_LENGTH:
        raise SharedError(CAPTURE_NOTES_ERROR)
    return title, body_text or None


@contextmanager
def _list_lock(
    db: Database,
    team: str,
    channel: str,
    list_id: ObjectId,
):
    token = uuid4().hex
    parent = db.slack_shared_lists.find_one_and_update(
        {
            "_id": list_id,
            **_list_query(team, channel),
            "slack_write_token": None,
        },
        {"$set": {"slack_write_token": token}},
        return_document=ReturnDocument.AFTER,
    )
    if parent is None:
        exists = db.slack_shared_lists.find_one(
            {"_id": list_id, **_list_query(team, channel)}, {"_id": 1}
        )
        if exists is None:
            raise SharedNotFound(NOT_FOUND_MESSAGE)
        raise SharedError(BUSY_MESSAGE)
    try:
        yield parent
    finally:
        db.slack_shared_lists.update_one(
            {"_id": list_id, "slack_write_token": token},
            {"$unset": {"slack_write_token": ""}},
        )


def _task_revision(task: dict) -> int:
    value = task.get("revision", 0)
    return value if type(value) is int and value >= 0 else 0


def _list_summary(db: Database, parent: dict) -> dict:
    tasks = list(
        db.slack_shared_tasks.find(
            {
                "team": parent["team"],
                "channel": parent["channel"],
                "parent": parent["_id"],
            },
            {"_id": 1, "revision": 1},
        ).sort("_id", 1)
    )
    digest = sha256(
        encode({"id": parent["_id"], "name": parent["name"]})
    )
    for task in tasks:
        digest.update(
            encode({"id": task["_id"], "revision": task.get("revision", 0)})
        )
    return {
        "id": str(parent["_id"]),
        "name": parent["name"],
        "creator": parent.get("creator"),
        "item_count": len(tasks),
        "revision": digest.hexdigest(),
        "created_at": parent.get("created_at"),
    }


def browse_shared_lists(
    db: Database,
    team: str,
    channel: str,
    page: int = 0,
) -> tuple[list[dict], int, bool]:
    current = normalize_page(page)
    parents = list(
        db.slack_shared_lists.find(_list_query(team, channel)).sort(
            [("name_key", 1), ("_id", 1)]
        )
    )
    start = current * PAGE_SIZE
    page_parents = parents[start : start + PAGE_SIZE + 1]
    has_more = len(page_parents) > PAGE_SIZE
    return (
        [_list_summary(db, parent) for parent in page_parents[:PAGE_SIZE]],
        current,
        has_more,
    )


def all_shared_lists(
    db: Database,
    team: str,
    channel: str,
) -> list[dict]:
    parents = db.slack_shared_lists.find(_list_query(team, channel)).sort(
        [("name_key", 1), ("_id", 1)]
    )
    return [_list_summary(db, parent) for parent in parents]


def _resolve_shared_list(
    db: Database,
    team: str,
    channel: str,
    list_id: object,
) -> tuple[dict, ObjectId]:
    object_id = _list_id(list_id)
    if object_id is None:
        raise SharedNotFound(NOT_FOUND_MESSAGE)
    parent = db.slack_shared_lists.find_one(
        {"_id": object_id, **_list_query(team, channel)}
    )
    if parent is None:
        raise SharedNotFound(NOT_FOUND_MESSAGE)
    return parent, object_id


def shared_list_summary(
    db: Database,
    team: str,
    channel: str,
    list_id: str,
) -> tuple[dict, dict]:
    parent, _ = _resolve_shared_list(db, team, channel, list_id)
    return _list_summary(db, parent), parent


def create_shared_list(
    db: Database,
    team: str,
    channel: str,
    user: str,
    name: str,
) -> dict:
    clean = _clean_list_name(name)
    if db.slack_shared_lists.find_one(
        {
            "team": team,
            "channel": channel,
            "name_key": clean.lower(),
        },
        {"_id": 1},
    ):
        raise SharedError(
            "A shared list with that name already exists in this channel."
        )
    now = current_utc()
    parent = {
        "team": team,
        "channel": channel,
        "creator": user,
        "name": clean,
        "name_key": clean.lower(),
        "revision": 0,
        "task_generation": 0,
        "slack_write_token": None,
        "created_at": now,
        "updated_at": now,
    }
    try:
        result = db.slack_shared_lists.insert_one(parent)
    except DuplicateKeyError:
        raise SharedError(
            "A shared list with that name already exists in this channel."
        ) from None
    parent["_id"] = result.inserted_id
    return _list_summary(db, parent)


def rename_shared_list(
    db: Database,
    team: str,
    channel: str,
    list_id: str,
    expected_revision: str,
    name: str,
) -> dict:
    clean = _clean_list_name(name)
    parent, object_id = _resolve_shared_list(db, team, channel, list_id)
    with _list_lock(db, team, channel, object_id):
        parent = db.slack_shared_lists.find_one({"_id": object_id})
        if _list_summary(db, parent)["revision"] != expected_revision:
            raise SharedStale(STALE_MESSAGE)
        try:
            updated = db.slack_shared_lists.find_one_and_update(
                {"_id": object_id, **_list_query(team, channel)},
                {
                    "$set": {
                        "name": clean,
                        "name_key": clean.lower(),
                        "updated_at": current_utc(),
                    },
                    "$inc": {"revision": 1},
                },
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            raise SharedError(
                "A shared list with that name already exists in this channel."
            ) from None
        if updated is None:
            raise SharedNotFound(NOT_FOUND_MESSAGE)
        return _list_summary(db, updated)


def remove_shared_list(
    db: Database,
    team: str,
    channel: str,
    list_id: str,
    expected_revision: str,
    *,
    delete: bool,
) -> int:
    _, object_id = _resolve_shared_list(db, team, channel, list_id)
    with _list_lock(db, team, channel, object_id):
        parent = db.slack_shared_lists.find_one({"_id": object_id})
        if parent is None:
            raise SharedNotFound(NOT_FOUND_MESSAGE)
        summary = _list_summary(db, parent)
        if summary["revision"] != expected_revision:
            raise SharedStale(STALE_MESSAGE)
        tasks = list(
            db.slack_shared_tasks.find(
                {
                    "team": team,
                    "channel": channel,
                    "parent": object_id,
                }
            )
        )
        if tasks:
            result = db.slack_shared_tasks.bulk_write(
                [
                    DeleteOne(
                        {
                            "_id": task["_id"],
                            "team": team,
                            "channel": channel,
                            "parent": object_id,
                            "revision": task.get("revision", 0),
                        }
                    )
                    for task in tasks
                ]
            )
            if result.deleted_count != len(tasks):
                raise SharedStale(STALE_MESSAGE)
        if delete:
            remaining = db.slack_shared_tasks.find_one(
                {
                    "team": team,
                    "channel": channel,
                    "parent": object_id,
                },
                {"_id": 1},
            )
            if remaining is not None:
                raise SharedStale(STALE_MESSAGE)
            deleted = db.slack_shared_lists.delete_one(
                {
                    "_id": object_id,
                    **_list_query(team, channel),
                    "slack_write_token": parent.get("slack_write_token"),
                }
            )
            if deleted.deleted_count != 1:
                raise SharedStale(STALE_MESSAGE)
        else:
            db.slack_shared_lists.update_one(
                {"_id": object_id},
                {
                    "$inc": {"task_generation": 1},
                    "$set": {"updated_at": current_utc()},
                },
            )
    from slack_bot.delivery import sync_shared_due_job

    for task in tasks:
        sync_shared_due_job(db, str(task["_id"]))
    return len(tasks)


def _create_task_record(
    db: Database,
    team: str,
    channel: str,
    user: str,
    list_id: str,
    request_id: str,
    title: str,
    body: str | None,
    *,
    due_at: datetime | None = None,
    due_date: str | None = None,
    due_timezone: str | None = None,
    due_alert_enabled: bool = False,
) -> tuple[dict, dict, bool]:
    if not isinstance(request_id, str) or not request_id.startswith("slack:"):
        raise SharedError("Couldn't save this shared task. Close the form and retry.")
    clean_title, clean_body = _clean_task_fields(title, body)
    _, object_id = _resolve_shared_list(db, team, channel, list_id)
    with _list_lock(db, team, channel, object_id):
        existing = db.slack_shared_tasks.find_one(
            {"team": team, "channel": channel, "request_id": request_id}
        )
        if existing is not None:
            parent = db.slack_shared_lists.find_one({"_id": existing["parent"]})
            if parent is None:
                raise SharedNotFound(NOT_FOUND_MESSAGE)
            return existing, parent, False
        clean_due_at, clean_due_date, clean_due_timezone, clean_due_alert = (
            _validate_deadline_record(
                due_at,
                due_timezone,
                due_alert_enabled,
                due_date=due_date,
            )
        )
        now = current_utc()
        task = {
            "team": team,
            "channel": channel,
            "parent": object_id,
            "creator": user,
            "request_id": request_id,
            "title": clean_title,
            "body": clean_body,
            "status": "todo",
            "assignee": None,
            "due_at": clean_due_at,
            "due_date": clean_due_date,
            "due_timezone": clean_due_timezone,
            "due_alert_enabled": clean_due_alert,
            "due_generation": 0,
            "revision": 0,
            "assignment_revision": 0,
            "post_state": "pending",
            "card_channel": None,
            "card_ts": None,
            "created_at": now,
            "updated_at": now,
        }
        try:
            inserted = db.slack_shared_tasks.insert_one(task)
        except DuplicateKeyError:
            existing = db.slack_shared_tasks.find_one(
                {"team": team, "channel": channel, "request_id": request_id}
            )
            if existing is None:
                raise SharedError(STALE_MESSAGE) from None
            parent = db.slack_shared_lists.find_one({"_id": existing["parent"]})
            if parent is None:
                raise SharedNotFound(NOT_FOUND_MESSAGE)
            return existing, parent, False
        task["_id"] = inserted.inserted_id
        parent = db.slack_shared_lists.find_one_and_update(
            {"_id": object_id},
            {
                "$inc": {"task_generation": 1},
                "$set": {"updated_at": now},
            },
            return_document=ReturnDocument.AFTER,
        )
        return task, parent, True


def _task_action_value(
    task: dict,
    *,
    source: str = "card",
    revision: int | None = None,
) -> str:
    return json.dumps(
        {
            "task": str(task["_id"]),
            "revision": _task_revision(task) if revision is None else revision,
            "channel": task["channel"],
            "source": source if source in ("card", "home") else "card",
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _button(
    text: str,
    action_id: str,
    value: str,
    *,
    style: str | None = None,
) -> dict:
    button = {
        "type": "button",
        "text": {"type": "plain_text", "text": text},
        "action_id": action_id,
        "value": value,
    }
    if style is not None:
        button["style"] = style
    return button


def _assignee_label(assignee: object) -> str:
    if isinstance(assignee, str) and assignee:
        return f"Assigned to {escape_slack_text(assignee)}"
    return "Unassigned"


def shared_task_card_blocks(task: dict, parent: dict) -> list[dict]:
    title = escape_slack_text(task.get("title"))
    status = str(task.get("status") or "todo").replace("_", " ")
    value = _task_action_value(task)
    list_name = escape_slack_text(parent.get("name"))
    details = (
        f"*Status:* {escape_slack_text(status.title())}\n"
        f"*List:* {list_name}\n"
        f"*{_assignee_label(task.get('assignee'))}*"
    )
    due_text = _deadline_text(task)
    if due_text is not None:
        details += f"\n*Due:* {escape_slack_text(due_text)}"
        if isinstance(task.get("due_at"), datetime):
            alert_state = (
                "on" if task.get("due_alert_enabled") is True else "off"
            )
            details += f" · Deadline DM alert {alert_state}"
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Shared task"},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"*{title}*"},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": details},
        },
    ]
    body = task.get("body")
    if isinstance(body, str) and body:
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": escape_slack_text(body)},
            }
        )
    controls: list[dict] = []
    if task.get("status") == "todo":
        controls.append(
            _button("Start", ACTION_SHARED_START, value, style="primary")
        )
    elif task.get("status") == "in_progress":
        controls.append(
            _button("Back to To do", ACTION_SHARED_TODO, value)
        )
    if task.get("status") == "done":
        controls.append(
            _button("Reopen", ACTION_SHARED_REOPEN, value, style="primary")
        )
    else:
        controls.append(
            _button("Complete", ACTION_SHARED_COMPLETE, value, style="primary")
        )
    controls.append(_button("Details/Edit", ACTION_SHARED_EDIT, value))
    controls.append(_button("Assign", ACTION_SHARED_ASSIGN, value))
    controls.append(
        _button("Delete", ACTION_SHARED_DELETE_TASK, value, style="danger")
    )
    blocks.append({"type": "actions", "elements": controls})
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        "Shared channel task. "
                        "Use `/pbot shared` to browse lists."
                    ),
                }
            ],
        }
    )
    return blocks


def deleted_task_card_blocks() -> list[dict]:
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "Shared task deleted."},
        }
    ]


async def _publish_task_card(
    client,
    db: Database,
    task: dict,
    parent: dict,
) -> dict:
    claimed = db.slack_shared_tasks.find_one_and_update(
        {
            "_id": task["_id"],
            "team": task["team"],
            "channel": task["channel"],
            "post_state": "pending",
        },
        {"$set": {"post_state": "sending", "updated_at": current_utc()}},
        return_document=ReturnDocument.AFTER,
    )
    if claimed is None:
        current = db.slack_shared_tasks.find_one({"_id": task["_id"]})
        return {"task": current or task, "card_missing": False}
    blocks = shared_task_card_blocks(claimed, parent)
    try:
        response = await client.chat_postMessage(
            channel=claimed["channel"],
            text=escape_slack_text(claimed.get("title")),
            blocks=blocks,
            unfurl_links=False,
            unfurl_media=False,
        )
    except Exception:
        updated = db.slack_shared_tasks.find_one_and_update(
            {"_id": claimed["_id"], "post_state": "sending"},
            {"$set": {"post_state": "uncertain", "updated_at": current_utc()}},
            return_document=ReturnDocument.AFTER,
        )
        return {"task": updated or claimed, "card_missing": True}
    data = _response_data(response)
    channel = data.get("channel")
    ts = data.get("ts")
    if data.get("ok") is True and isinstance(channel, str) and isinstance(ts, str):
        updated = db.slack_shared_tasks.find_one_and_update(
            {"_id": claimed["_id"], "post_state": "sending"},
            {
                "$set": {
                    "post_state": "posted",
                    "card_channel": channel,
                    "card_ts": ts,
                    "updated_at": current_utc(),
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        return {"task": updated or claimed, "card_missing": False}
    updated = db.slack_shared_tasks.find_one_and_update(
        {"_id": claimed["_id"], "post_state": "sending"},
        {"$set": {"post_state": "uncertain", "updated_at": current_utc()}},
        return_document=ReturnDocument.AFTER,
    )
    return {"task": updated or claimed, "card_missing": True}


async def _refresh_task_card(
    client,
    db: Database,
    task: dict | None,
    parent: dict | None,
    *,
    deleted: bool = False,
    channel: str | None = None,
    task_id: str | None = None,
) -> dict:
    if task is not None:
        channel = task.get("channel")
        task_id = str(task["_id"])
    if task is None and task_id is not None:
        task_id_obj = _task_id(task_id)
        card = db.slack_shared_tasks.find_one({"_id": task_id_obj}) if task_id_obj else None
        card_channel = card.get("card_channel") if card else None
        card_ts = card.get("card_ts") if card else None
    else:
        card = task
        card_channel = task.get("card_channel") if task else None
        card_ts = task.get("card_ts") if task else None
    if not isinstance(card_channel, str) or not isinstance(card_ts, str):
        return {"card_missing": True, "recovery_channel": channel}
    if deleted:
        blocks = deleted_task_card_blocks()
        text = "Shared task deleted."
    else:
        if task is None or parent is None:
            return {"card_missing": True, "recovery_channel": channel}
        blocks = shared_task_card_blocks(task, parent)
        text = escape_slack_text(task.get("title"))
    try:
        response = await client.chat_update(
            channel=card_channel,
            ts=card_ts,
            text=text,
            blocks=blocks,
        )
    except Exception:
        return {"card_missing": True, "recovery_channel": channel}
    data = _response_data(response)
    if data.get("ok") is True:
        return {"card_missing": False, "recovery_channel": channel}
    return {"card_missing": True, "recovery_channel": channel}


async def capture_shared_task(
    client,
    db: Database,
    team: str,
    channel: str,
    user: str,
    list_id: str,
    request_id: str,
    title: str,
    body: str | None,
    *,
    due_at: datetime | None = None,
    due_date: str | None = None,
    due_timezone: str | None = None,
    due_alert_enabled: bool = False,
) -> dict:
    await authorize_shared(client, db, team, channel, user)
    task, parent, created = await asyncio.to_thread(
        _create_task_record,
        db,
        team,
        channel,
        user,
        list_id,
        request_id,
        title,
        body,
        due_at=due_at,
        due_date=due_date,
        due_timezone=due_timezone,
        due_alert_enabled=due_alert_enabled,
    )
    if created:
        from slack_bot.delivery import sync_shared_due_job

        await asyncio.to_thread(sync_shared_due_job, db, str(task["_id"]))
    if not created:
        return {
            "task": task,
            "created": False,
            "card_missing": task.get("post_state") != "posted",
        }
    published = await _publish_task_card(client, db, task, parent)
    return {
        "task": published["task"],
        "created": True,
        "card_missing": published["card_missing"],
    }


def get_shared_task(
    db: Database,
    team: str,
    channel: str,
    task_id: str,
    revision: int | None = None,
) -> tuple[dict, dict] | None:
    object_id = _task_id(task_id)
    if object_id is None:
        return None
    task = db.slack_shared_tasks.find_one(
        {"_id": object_id, "team": team, "channel": channel}
    )
    if task is None:
        return None
    if revision is not None and _task_revision(task) != revision:
        return None
    parent = db.slack_shared_lists.find_one(
        {"_id": task.get("parent"), "team": team, "channel": channel}
    )
    if parent is None:
        return None
    return task, parent


async def load_shared_task(
    client,
    db: Database,
    team: str,
    channel: str,
    user: str,
    task_id: str,
    revision: int | None = None,
):
    await authorize_shared(client, db, team, channel, user)
    return await asyncio.to_thread(
        get_shared_task, db, team, channel, task_id, revision
    )


def _update_task(
    db: Database,
    team: str,
    channel: str,
    task_id: str,
    revision: int,
    changes: dict,
    *,
    expected_assignee: str | None = None,
    check_assignee: bool = False,
) -> tuple[dict, dict, dict | None]:
    object_id = _task_id(task_id)
    if object_id is None:
        raise SharedNotFound(NOT_FOUND_MESSAGE)
    task = db.slack_shared_tasks.find_one(
        {"_id": object_id, "team": team, "channel": channel}
    )
    if task is None:
        raise SharedNotFound(NOT_FOUND_MESSAGE)
    parent_id = task.get("parent")
    if not isinstance(parent_id, ObjectId):
        raise SharedNotFound(NOT_FOUND_MESSAGE)
    with _list_lock(db, team, channel, parent_id):
        parent = db.slack_shared_lists.find_one({"_id": parent_id})
        task = db.slack_shared_tasks.find_one(
            {"_id": object_id, "team": team, "channel": channel}
        )
        if task is None or parent is None:
            raise SharedNotFound(NOT_FOUND_MESSAGE)
        if _task_revision(task) != revision:
            raise SharedStale(STALE_MESSAGE)
        updates = dict(changes)
        now = current_utc()
        if "status" in updates:
            if updates["status"] not in STATUS_LABELS:
                raise SharedError("Choose a valid task status.")
            if updates["status"] == "done" and task.get("status") != "done":
                updates["completed_at"] = now
            elif updates["status"] != "done":
                updates["completed_at"] = None
        updates["updated_at"] = now
        query = {
            "_id": object_id,
            "team": team,
            "channel": channel,
            "revision": revision,
        }
        if check_assignee:
            query["assignee"] = expected_assignee
        update_doc: dict = {"$set": updates, "$inc": {"revision": 1}}
        if "assignee" in updates and updates["assignee"] != task.get("assignee"):
            update_doc["$inc"]["assignment_revision"] = 1
        due_changed = False
        if "due_at" in updates:
            due_changed = _utc_datetime(task.get("due_at")) != _utc_datetime(
                updates["due_at"]
            )
        if "due_date" in updates:
            due_changed = due_changed or (
                task.get("due_date") != updates["due_date"]
            )
        if "due_alert_enabled" in updates:
            due_changed = due_changed or (
                (task.get("due_alert_enabled") is True)
                != (updates.get("due_alert_enabled") is True)
            )
        if due_changed:
            update_doc["$inc"]["due_generation"] = 1
        updated = db.slack_shared_tasks.find_one_and_update(
            query,
            update_doc,
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            raise SharedStale(STALE_MESSAGE)
        db.slack_shared_lists.update_one(
            {"_id": parent_id},
            {"$inc": {"task_generation": 1}, "$set": {"updated_at": now}},
        )
    from slack_bot.delivery import sync_shared_due_job

    sync_shared_due_job(db, str(updated["_id"]))
    return task, updated, parent


async def edit_shared_task(
    client,
    db: Database,
    team: str,
    channel: str,
    user: str,
    task_id: str,
    revision: int,
    *,
    title: str,
    body: str | None,
    status: str,
    due_at: datetime | None | object = _UNSET,
    due_date: str | None | object = _UNSET,
    due_timezone: str | None = None,
    due_alert_enabled: bool | object = _UNSET,
) -> dict:
    await authorize_shared(client, db, team, channel, user)
    errors = validate_edit_fields(title, body, status)
    if errors:
        raise SharedError(next(iter(errors.values())))
    changes: dict = {"title": title, "body": body, "status": status}
    if (
        due_at is not _UNSET
        or due_date is not _UNSET
        or due_timezone is not None
        or due_alert_enabled is not _UNSET
    ):
        row = await asyncio.to_thread(
            get_shared_task, db, team, channel, task_id
        )
        if row is None:
            raise SharedNotFound(NOT_FOUND_MESSAGE)
        current_task, _parent = row
        existing_due_at = current_task.get("due_at")
        existing_due_date = current_task.get("due_date")
        existing_zone = current_task.get("due_timezone")
        existing_alert = current_task.get("due_alert_enabled") is True
        target_zone = (
            due_timezone if due_timezone is not None else existing_zone
        )
        if due_at is _UNSET and due_date is _UNSET:
            if due_alert_enabled is not _UNSET:
                if due_alert_enabled and existing_due_at is None:
                    raise SharedError(
                        DATE_ONLY_ALERT_ERROR
                        if existing_due_date is not None
                        else SHARED_DUE_ALERT_REQUIRED
                    )
                changes["due_alert_enabled"] = bool(due_alert_enabled)
            if due_timezone is not None:
                zone = _normalized_timezone(due_timezone)
                if zone is None:
                    raise SharedError(SHARED_DUE_TIMEZONE_ERROR)
                changes["due_timezone"] = zone
        else:
            if (
                due_at is not _UNSET
                and due_at is not None
                and due_date is not _UNSET
                and due_date is not None
            ):
                raise SharedError(
                    "Choose either a due date or a due time, not both."
                )
            if due_date is not _UNSET and due_date is not None:
                target_at = None
                target_date = due_date
                target_alert = (
                    False
                    if due_alert_enabled is _UNSET
                    else bool(due_alert_enabled)
                )
            elif due_at is not _UNSET and due_at is not None:
                target_at = due_at
                target_date = None
                target_alert = (
                    existing_alert
                    if due_alert_enabled is _UNSET
                    else bool(due_alert_enabled)
                )
            else:
                target_at = None if due_at is not _UNSET else existing_due_at
                target_date = (
                    None if due_date is not _UNSET else existing_due_date
                )
                if due_alert_enabled is not _UNSET:
                    target_alert = bool(due_alert_enabled)
                elif target_at is None and target_date is None:
                    target_alert = False
                else:
                    target_alert = existing_alert
            clean_at, clean_date, clean_zone, clean_alert = (
                _validate_deadline_record(
                    target_at,
                    target_zone,
                    target_alert,
                    due_date=target_date,
                )
            )
            changes["due_at"] = clean_at
            changes["due_date"] = clean_date
            changes["due_timezone"] = clean_zone
            changes["due_alert_enabled"] = clean_alert
    _, updated, parent = await asyncio.to_thread(
        _update_task,
        db,
        team,
        channel,
        task_id,
        revision,
        changes,
    )
    refreshed = await _refresh_task_card(client, db, updated, parent)
    return {"task": updated, **refreshed}


async def set_shared_task_status(
    client,
    db: Database,
    team: str,
    channel: str,
    user: str,
    task_id: str,
    revision: int,
    status: str,
) -> dict:
    await authorize_shared(client, db, team, channel, user)
    _, updated, parent = await asyncio.to_thread(
        _update_task,
        db,
        team,
        channel,
        task_id,
        revision,
        {"status": status},
    )
    refreshed = await _refresh_task_card(client, db, updated, parent)
    return {"task": updated, **refreshed}


async def delete_shared_task(
    client,
    db: Database,
    team: str,
    channel: str,
    user: str,
    task_id: str,
    revision: int,
) -> dict:
    await authorize_shared(client, db, team, channel, user)

    def remove():
        object_id = _task_id(task_id)
        if object_id is None:
            raise SharedNotFound(NOT_FOUND_MESSAGE)
        task = db.slack_shared_tasks.find_one(
            {"_id": object_id, "team": team, "channel": channel}
        )
        if task is None:
            raise SharedNotFound(NOT_FOUND_MESSAGE)
        parent_id = task.get("parent")
        if not isinstance(parent_id, ObjectId):
            raise SharedNotFound(NOT_FOUND_MESSAGE)
        with _list_lock(db, team, channel, parent_id):
            current = db.slack_shared_tasks.find_one(
                {"_id": object_id, "team": team, "channel": channel}
            )
            if current is None:
                raise SharedNotFound(NOT_FOUND_MESSAGE)
            if _task_revision(current) != revision:
                raise SharedStale(STALE_MESSAGE)
            deleted = db.slack_shared_tasks.delete_one(
                {
                    "_id": object_id,
                    "team": team,
                    "channel": channel,
                    "parent": parent_id,
                    "revision": revision,
                }
            )
            if deleted.deleted_count != 1:
                raise SharedStale(STALE_MESSAGE)
            now = current_utc()
            db.slack_shared_lists.update_one(
                {"_id": parent_id},
                {"$inc": {"task_generation": 1}, "$set": {"updated_at": now}},
            )
        from slack_bot.delivery import sync_shared_due_job

        sync_shared_due_job(db, str(object_id))
        return current

    deleted_task = await asyncio.to_thread(remove)
    refreshed = await _refresh_task_card(
        client,
        db,
        deleted_task,
        None,
        deleted=True,
    )
    return {"deleted": deleted_task, **refreshed}


async def refresh_shared_task_card(
    client,
    db: Database,
    team: str,
    channel: str,
    user: str,
    task_id: str,
) -> dict:
    await authorize_shared(client, db, team, channel, user)
    row = await asyncio.to_thread(
        get_shared_task, db, team, channel, task_id
    )
    if row is None:
        return {"card_missing": True, "recovery_channel": channel}
    task, parent = row
    refreshed = await _refresh_task_card(client, db, task, parent)
    return {"task": task, **refreshed}


def search_tasks_sync(
    db: Database,
    team: str,
    channel: str,
    query: str,
) -> list[dict]:
    text = query.strip()
    if not text:
        raise SharedError("Enter text to search shared tasks.")
    pattern = {"$regex": re.escape(text[:100]), "$options": "i"}
    rows = db.slack_shared_tasks.find(
        {
            "team": team,
            "channel": channel,
            "$or": [{"title": pattern}, {"body": pattern}],
        }
    ).sort([("updated_at", -1), ("_id", -1)]).limit(20)
    return list(rows)


async def search_shared_tasks(
    client,
    db: Database,
    team: str,
    channel: str,
    user: str,
    query: str,
) -> list[dict]:
    await authorize_shared(client, db, team, channel, user)
    return await asyncio.to_thread(
        search_tasks_sync, db, team, channel, query
    )


def _assignment_changed(current: dict, new_assignee: str | None, actor: str) -> bool:
    return current.get("assignee") != new_assignee


def _sync_assignment_job(
    db: Database,
    team: str,
    channel: str,
    task: dict,
    actor: str,
    policy: dict,
    now: datetime,
) -> None:
    db.slack_jobs.update_many(
        {
            "team": team,
            "kind": "assignment",
            "source_id": str(task["_id"]),
            "$or": [
                {"status": {"$in": ["active", "paused"]}},
                {
                    "status": "leased",
                    "dispatch_state": {"$ne": "sending"},
                },
            ],
        },
        {
            "$set": {
                "status": "cancelled",
                "next_attempt_at": None,
                "claim_token": None,
                "lease_until": None,
                "last_error": "Assignment changed.",
                "updated_at": now,
            }
        },
    )
    assignee = task.get("assignee")
    if (
        not isinstance(assignee, str)
        or assignee == actor
        or policy.get("assignment_mode") == "self" and assignee != actor
        or policy.get("assignment_delivery") != "dm"
    ):
        return
    recipient_disabled = False
    account = db.identities.find_one(
        {"_id": {"issuer": "slack", "subject": f"{team}:{assignee}"}},
        {"account_id": 1},
    )
    if account and isinstance(account.get("account_id"), ObjectId):
        settings = db.user_settings.find_one(
            {"account_id": account["account_id"]},
            {"assignment_dm_enabled": 1},
        )
        recipient_disabled = bool(
            settings and settings.get("assignment_dm_enabled") is False
        )
    if recipient_disabled:
        return
    occurrence = (
        f"assignment:{task.get('assignment_revision', 0)}:{assignee}"
    )
    job = {
        "team": team,
        "kind": "assignment",
        "source_id": str(task["_id"]),
        "channel": channel,
        "recipient": assignee,
        "occurrence_key": occurrence,
        "policy_revision": policy.get("revision", 0),
        "revision": 0,
        "status": "active",
        "attempts": 0,
        "claim_token": None,
        "lease_until": None,
        "dispatch_state": None,
        "next_attempt_at": now,
        "scheduled_at": now,
        "created_at": now,
        "updated_at": now,
    }
    try:
        db.slack_jobs.update_one(
            {
                "team": team,
                "kind": "assignment",
                "source_id": str(task["_id"]),
                "occurrence_key": occurrence,
            },
            {"$setOnInsert": job},
            upsert=True,
        )
    except DuplicateKeyError:
        pass


async def assign(
    client,
    db: Database,
    team: str,
    channel: str,
    actor: str,
    item_id: str,
    assignee: str | None,
    revision: int,
) -> None:
    policy = await authorize_shared(client, db, team, channel, actor)
    if assignee is not None:
        if not isinstance(assignee, str) or not assignee:
            raise SharedError("Choose a channel member.")
        if not await can_share(client, team, channel, assignee, policy):
            raise SharedDenied("That member cannot access this channel.")

    def save():
        row = get_shared_task(db, team, channel, item_id, revision)
        if row is None:
            raise SharedStale(STALE_MESSAGE)
        task, parent = row
        current = task.get("assignee")
        if policy.get("assignment_mode") == "self":
            if assignee not in (actor, None) or current not in (None, actor):
                raise SharedError(
                    "Self-assignment mode lets members claim unassigned tasks "
                    "or release their own."
                )
            if assignee is None and current != actor:
                raise SharedError("You can release only your own assignment.")
        if not _assignment_changed(task, assignee, actor):
            return
        _, updated, parent = _update_task(
            db,
            team,
            channel,
            item_id,
            revision,
            {"assignee": assignee},
            expected_assignee=current,
            check_assignee=True,
        )
        _sync_assignment_job(
            db,
            team,
            channel,
            updated,
            actor,
            policy,
            current_utc(),
        )
        return updated, parent

    result = await asyncio.to_thread(save)
    if result is None:
        return
    updated, parent = result
    await _refresh_task_card(client, db, updated, parent)


def _option_label(value: object, limit: int = 75) -> str:
    text = str(value or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def shared_list_blocks(
    channel: str,
    items: list[dict],
    *,
    page: int,
    has_more: bool,
) -> list[dict]:
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Shared lists"},
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"Destination channel: {escape_slack_text(channel)}",
                }
            ],
        },
    ]
    if not items:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "No shared lists in this channel yet.",
                },
            }
        )
    for item in items:
        count = item["item_count"]
        count_text = f"{count} task" if count == 1 else f"{count} tasks"
        value = json.dumps(
            {
                "list": item["id"],
                "revision": item["revision"],
                "channel": channel,
                "page": page,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"*{escape_slack_text(item['name'])}*\n{count_text}"
                    ),
                },
            }
        )
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    _button("Rename", ACTION_SHARED_RENAME, value),
                    _button("Clear", ACTION_SHARED_CLEAR, value),
                    _button(
                        "Delete", ACTION_SHARED_DELETE, value, style="danger"
                    ),
                ],
            }
        )
    pagination: list[dict] = []
    if page > 0:
        pagination.append(
            _button(
                "Previous",
                ACTION_SHARED_PREV,
                json.dumps({"page": page - 1, "channel": channel}),
            )
        )
    if has_more:
        pagination.append(
            _button(
                "Next",
                ACTION_SHARED_NEXT,
                json.dumps({"page": page + 1, "channel": channel}),
            )
        )
    if pagination:
        blocks.append({"type": "actions", "elements": pagination})
    create_value = json.dumps({"page": page, "channel": channel})
    search_value = json.dumps({"page": page, "channel": channel})
    new_task_value = json.dumps(
        {"page": page, "channel": channel},
        separators=(",", ":"),
        sort_keys=True,
    )
    blocks.append(
        {
            "type": "actions",
            "elements": [
                _button(
                    "New shared task",
                    ACTION_SHARED_NEW_TASK,
                    new_task_value,
                    style="primary",
                ),
                _button("Create list", ACTION_SHARED_CREATE, create_value),
                _button("Search tasks", ACTION_SHARED_SEARCH, search_value),
            ],
        }
    )
    return blocks


def _modal_metadata(payload: dict) -> str:
    encoded = json.dumps(
        payload,
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    )
    if len(encoded) > 3000:
        raise SharedError(
            "This form is too large to continue. Reopen it and shorten the draft."
        )
    return encoded


def _parse_capture_draft(payload: object) -> dict | None:
    if not isinstance(payload, dict):
        return None
    if payload.keys() - {"request_id", "title", "body"}:
        return None
    request_id = payload.get("request_id")
    if (
        not isinstance(request_id, str)
        or not request_id.startswith("slack:")
        or len(request_id) > 200
    ):
        return None
    draft: dict = {"request_id": request_id}
    if "title" in payload:
        title = payload["title"]
        if (
            not isinstance(title, str)
            or len(title) > MAX_TITLE_LENGTH
            or "\n" in title
            or "\r" in title
        ):
            return None
        draft["title"] = title
    if "body" in payload:
        body = payload["body"]
        if not isinstance(body, str) or len(body) > MAX_NOTES_LENGTH:
            return None
        draft["body"] = body
    if len(draft.get("title", "")) + len(draft.get("body", "")) > MAX_NOTES_LENGTH:
        return None
    return draft


def _identity_page_metadata(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 3000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    team = payload.get("team")
    user = payload.get("user")
    channel = payload.get("channel")
    page = payload.get("page", 0)
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or not isinstance(channel, str)
        or not channel
        or type(page) is not int
        or page < 0
    ):
        return None
    return {
        "team": team,
        "user": user,
        "channel": channel,
        "page": normalize_page(page),
    }


def parse_shared_list_modal_metadata(raw: object) -> dict | None:
    parsed = _identity_page_metadata(raw)
    if parsed is None:
        return None
    payload = json.loads(raw)
    if "capture_draft" in payload:
        draft = _parse_capture_draft(payload["capture_draft"])
        if draft is None:
            return None
        parsed["capture_draft"] = draft
    return parsed


def parse_shared_action(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 2000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    channel = payload.get("channel")
    page = payload.get("page", 0)
    if (
        not isinstance(channel, str)
        or not channel
        or type(page) is not int
        or page < 0
    ):
        return None
    list_id = payload.get("list")
    revision = payload.get("revision")
    result = {"channel": channel, "page": normalize_page(page)}
    if list_id is not None:
        if not isinstance(list_id, str) or not ObjectId.is_valid(list_id):
            return None
        result["list"] = list_id
    if revision is not None:
        if not isinstance(revision, str) or not revision or len(revision) > 128:
            return None
        result["revision"] = revision
    return result


def parse_shared_task_action(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 2000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    task_id = payload.get("task")
    revision = payload.get("revision")
    channel = payload.get("channel")
    source = payload.get("source", "card")
    if (
        not isinstance(task_id, str)
        or not ObjectId.is_valid(task_id)
        or type(revision) is not int
        or revision < 0
        or not isinstance(channel, str)
        or not channel
        or source not in ("card", "home")
    ):
        return None
    return {
        "task": task_id,
        "revision": revision,
        "channel": channel,
        "source": source,
    }


def parse_shared_rename_metadata(raw: object) -> dict | None:
    parsed = _identity_page_metadata(raw)
    if parsed is None:
        return None
    payload = json.loads(raw)
    list_id = payload.get("list")
    revision = payload.get("revision")
    if (
        not isinstance(list_id, str)
        or not ObjectId.is_valid(list_id)
        or not isinstance(revision, str)
        or not revision
    ):
        return None
    parsed.update(list=list_id, revision=revision)
    return parsed


def parse_shared_confirm_metadata(raw: object) -> dict | None:
    parsed = parse_shared_rename_metadata(raw)
    if parsed is None:
        return None
    payload = json.loads(raw)
    if type(payload.get("delete")) is not bool:
        return None
    parsed["delete"] = payload["delete"]
    return parsed


def parse_shared_task_metadata(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 3000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    team = payload.get("team")
    user = payload.get("user")
    channel = payload.get("channel")
    task_id = payload.get("task")
    revision = payload.get("revision")
    source = payload.get("source", "card")
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or not isinstance(channel, str)
        or not channel
        or not isinstance(task_id, str)
        or not ObjectId.is_valid(task_id)
        or type(revision) is not int
        or revision < 0
        or source not in ("card", "home")
    ):
        return None
    return {
        "team": team,
        "user": user,
        "channel": channel,
        "task": task_id,
        "revision": revision,
        "source": source,
    }


def parse_shared_capture_metadata(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 3000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    team = payload.get("team")
    user = payload.get("user")
    channel = payload.get("channel")
    request_id = payload.get("request_id")
    source_ts = payload.get("source_ts")
    page = payload.get("page")
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or not isinstance(channel, str)
        or not channel
        or not isinstance(request_id, str)
        or not request_id.startswith("slack:")
        or (
            source_ts is not None
            and (not isinstance(source_ts, str) or not source_ts)
        )
        or (
            page is not None
            and (type(page) is not int or page < 0 or page > MAX_PAGE)
        )
    ):
        return None
    result = {
        "team": team,
        "user": user,
        "channel": channel,
        "request_id": request_id,
        "source_ts": source_ts,
    }
    if page is not None:
        result["page"] = normalize_page(page)
    return result


def parse_shared_search_metadata(raw: object) -> dict | None:
    return _identity_page_metadata(raw)


def parse_shared_assign_metadata(raw: object) -> dict | None:
    return parse_shared_task_metadata(raw)


def _submitted_element(view: object, block_id: str, action_id: str) -> dict:
    if not isinstance(view, dict):
        return {}
    try:
        element = view["state"]["values"][block_id][action_id]
    except (KeyError, TypeError):
        return {}
    return element if isinstance(element, dict) else {}


def submitted_list_name(view: object) -> str:
    value = _submitted_element(
        view, LIST_NAME_BLOCK_ID, LIST_NAME_ACTION_ID
    ).get("value")
    return value.strip() if isinstance(value, str) else ""


def submitted_capture_fields(view: object) -> tuple[str, str | None, str]:
    title = _submitted_element(
        view, CAPTURE_TITLE_BLOCK_ID, CAPTURE_TITLE_ACTION_ID
    ).get("value")
    body = _submitted_element(
        view, CAPTURE_NOTES_BLOCK_ID, CAPTURE_NOTES_ACTION_ID
    ).get("value")
    destination = _submitted_element(
        view, DESTINATION_BLOCK_ID, DESTINATION_ACTION_ID
    ).get("selected_option")
    list_id = (
        destination.get("value")
        if isinstance(destination, dict)
        and isinstance(destination.get("value"), str)
        else ""
    )
    raw_title = title.strip() if isinstance(title, str) else ""
    raw_body = body.strip() if isinstance(body, str) else ""
    return raw_title, raw_body or None, list_id


def submitted_capture_assignee(view: object) -> str | None:
    option = _submitted_element(
        view, CAPTURE_ASSIGNEE_BLOCK_ID, CAPTURE_ASSIGNEE_ACTION_ID
    ).get("selected_option")
    value = option.get("value") if isinstance(option, dict) else None
    if value == UNASSIGN_VALUE:
        return None
    if isinstance(value, str) and value:
        return value
    return None


def submitted_task_fields(view: object) -> tuple[str, str | None, str]:
    title = _submitted_element(
        view, EDIT_TITLE_BLOCK_ID, TITLE_ACTION_ID
    ).get("value")
    body = _submitted_element(view, NOTES_BLOCK_ID, NOTES_ACTION_ID).get("value")
    status = _submitted_element(view, STATUS_BLOCK_ID, STATUS_ACTION_ID).get(
        "selected_option"
    )
    raw_title = title.strip() if isinstance(title, str) else ""
    raw_body = body.strip() if isinstance(body, str) else ""
    status_value = (
        status.get("value")
        if isinstance(status, dict) and isinstance(status.get("value"), str)
        else ""
    )
    return raw_title, raw_body or None, status_value


def submitted_shared_deadline_controls_present(view: object) -> bool:
    if not isinstance(view, dict):
        return False
    try:
        values = view["state"]["values"]
    except (KeyError, TypeError):
        return False
    return (
        isinstance(values, dict)
        and SHARED_DUE_DATE_BLOCK_ID in values
        and SHARED_DUE_TIME_BLOCK_ID in values
    )


def submitted_shared_deadline_fields(
    view: object,
) -> tuple[str, str, bool]:
    date_value = _submitted_element(
        view, SHARED_DUE_DATE_BLOCK_ID, SHARED_DUE_DATE_ACTION_ID
    )
    time_value = _submitted_element(
        view, SHARED_DUE_TIME_BLOCK_ID, SHARED_DUE_TIME_ACTION_ID
    )
    alert_value = _submitted_element(
        view, SHARED_DUE_ALERT_BLOCK_ID, SHARED_DUE_ALERT_ACTION_ID
    )
    raw_date = date_value.get("selected_date", date_value.get("value"))
    raw_time = time_value.get("selected_time", time_value.get("value"))
    option = alert_value.get("selected_option")
    alert_enabled = (
        isinstance(option, dict)
        and option.get("value") == SHARED_DUE_ALERT_ENABLED_VALUE
    )
    return (
        raw_date.strip() if isinstance(raw_date, str) else "",
        raw_time.strip() if isinstance(raw_time, str) else "",
        alert_enabled,
    )


def submitted_search_text(view: object) -> str:
    value = _submitted_element(view, SEARCH_BLOCK_ID, SEARCH_ACTION_ID).get(
        "value"
    )
    return value.strip() if isinstance(value, str) else ""


def submitted_assignee(view: object) -> str | None | object:
    option = _submitted_element(view, ASSIGN_BLOCK_ID, ASSIGN_ACTION_ID).get(
        "selected_option"
    )
    value = option.get("value") if isinstance(option, dict) else None
    if value == UNASSIGN_VALUE:
        return None
    if isinstance(value, str) and value:
        return value
    return object()


def create_shared_list_modal_view(
    team: str,
    user: str,
    channel: str,
    page: int,
    *,
    capture_draft: dict | None = None,
) -> dict:
    metadata: dict = {
        "team": team,
        "user": user,
        "channel": channel,
        "page": page,
    }
    if capture_draft is not None:
        draft = _parse_capture_draft(capture_draft)
        if draft is None:
            raise SharedError("Couldn't continue with this shared task draft.")
        metadata["capture_draft"] = draft
    blocks: list[dict] = []
    if capture_draft is not None:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        "No shared lists in this channel yet. "
                        "Create one to continue your task."
                    ),
                },
            }
        )
    blocks.append(
        {
            "type": "input",
            "block_id": LIST_NAME_BLOCK_ID,
            "label": {"type": "plain_text", "text": "List name"},
            "hint": {
                "type": "plain_text",
                "text": (
                    "1 to 80 characters, unique in this channel. "
                    "Only eligible channel members can see it."
                ),
            },
            "element": {
                "type": "plain_text_input",
                "action_id": LIST_NAME_ACTION_ID,
                "min_length": 1,
                "max_length": 80,
                "placeholder": {"type": "plain_text", "text": "List name"},
            },
        }
    )
    return {
        "type": "modal",
        "callback_id": MODAL_SHARED_CREATE,
        "private_metadata": _modal_metadata(metadata),
        "title": {"type": "plain_text", "text": "Create shared list"},
        "submit": {"type": "plain_text", "text": "Create"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": blocks,
    }


def rename_shared_list_modal_view(
    team: str,
    user: str,
    channel: str,
    list_id: str,
    name: str,
    revision: str,
    page: int,
) -> dict:
    element: dict = {
        "type": "plain_text_input",
        "action_id": LIST_NAME_ACTION_ID,
        "min_length": 1,
        "max_length": 80,
        "placeholder": {"type": "plain_text", "text": "List name"},
    }
    if name:
        element["initial_value"] = name[:80]
    return {
        "type": "modal",
        "callback_id": MODAL_SHARED_RENAME,
        "private_metadata": _modal_metadata(
            {
                "team": team,
                "user": user,
                "channel": channel,
                "list": list_id,
                "revision": revision,
                "page": page,
            }
        ),
        "title": {"type": "plain_text", "text": "Rename shared list"},
        "submit": {"type": "plain_text", "text": "Rename"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": LIST_NAME_BLOCK_ID,
                "label": {"type": "plain_text", "text": "List name"},
                "element": element,
            }
        ],
    }


def confirm_shared_list_modal_view(
    team: str,
    user: str,
    channel: str,
    summary: dict,
    revision: str,
    page: int,
    delete: bool,
) -> dict:
    count = summary["item_count"]
    count_text = f"{count} task" if count == 1 else f"{count} tasks"
    name = escape_slack_text(summary["name"])
    if delete:
        title = "Delete shared list"
        submit = "Delete"
        text = (
            f"Delete *{name}* in this channel?\n\n"
            f"{count_text} will be permanently removed and the list deleted. "
            "This cannot be undone."
        )
    else:
        title = "Clear shared list"
        submit = "Clear"
        text = (
            f"Clear *{name}* in this channel?\n\n"
            f"{count_text} will be permanently removed. The list stays. "
            "This cannot be undone."
        )
    return {
        "type": "modal",
        "callback_id": MODAL_SHARED_CONFIRM,
        "private_metadata": _modal_metadata(
            {
                "team": team,
                "user": user,
                "channel": channel,
                "list": summary["id"],
                "revision": revision,
                "page": page,
                "delete": delete,
            }
        ),
        "title": {"type": "plain_text", "text": title},
        "submit": {"type": "plain_text", "text": submit},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": text},
            }
        ],
    }


def _list_options(lists: list[dict]) -> list[dict]:
    return [
        {
            "text": {
                "type": "plain_text",
                "text": _option_label(item["name"]),
            },
            "value": item["id"],
        }
        for item in lists[:MAX_LIST_OPTIONS]
    ]


def _shared_deadline_blocks(
    timezone: str | None,
    *,
    due_date: str | None = None,
    due_time: str | None = None,
    alert_enabled: bool = False,
) -> list[dict]:
    zone_name = _normalized_timezone(timezone)
    picker_zone = zone_name or "UTC"
    date_element: dict = {
        "type": "datepicker",
        "action_id": SHARED_DUE_DATE_ACTION_ID,
        "placeholder": {"type": "plain_text", "text": "Select a deadline date"},
    }
    if due_date:
        date_element["initial_date"] = due_date
    time_element: dict = {
        "type": "timepicker",
        "action_id": SHARED_DUE_TIME_ACTION_ID,
        "timezone": picker_zone,
        "placeholder": {"type": "plain_text", "text": "Select a deadline time"},
    }
    if due_time:
        time_element["initial_time"] = due_time
    enabled_label = "Private deadline DM alert: on"
    off_label = "No deadline DM alert"
    if zone_name is None:
        introduction = (
            "Set your timezone with `/pbot settings` before adding a "
            "deadline. Set a due date; a due time is optional. "
        )
    else:
        introduction = (
            f"Deadlines use *{zone_name}*. Set a due date; a due time is "
            "optional. Date-only deadlines have no exact-time DM alert. "
        )
    explanation = (
        introduction
        + "A deadline DM is sent only to the current assignee and only "
        "when both this task's alert and their Shared deadline DMs "
        "setting are on."
    )
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": explanation},
        },
        {
            "type": "input",
            "block_id": SHARED_DUE_DATE_BLOCK_ID,
            "optional": True,
            "label": {"type": "plain_text", "text": "Deadline date (optional)"},
            "hint": {
                "type": "plain_text",
                "text": (
                    f"Local date in {zone_name}. Time is optional; "
                    "date-only deadlines have no exact-time DM alert."
                    if zone_name
                    else "Set your timezone in /pbot settings first."
                ),
            },
            "element": date_element,
        },
        {
            "type": "input",
            "block_id": SHARED_DUE_TIME_BLOCK_ID,
            "optional": True,
            "label": {"type": "plain_text", "text": "Deadline time (optional)"},
            "hint": {
                "type": "plain_text",
                "text": (
                    "Optional. Add a time to enable an exact-time deadline DM."
                ),
            },
            "element": time_element,
        },
        {
            "type": "input",
            "block_id": SHARED_DUE_ALERT_BLOCK_ID,
            "optional": True,
            "label": {"type": "plain_text", "text": "Deadline DM alert"},
            "hint": {
                "type": "plain_text",
                "text": (
                    "Requires a future date and time; date-only deadlines "
                    "have no exact-time DM alert. Delivery also depends on "
                    "the assignee's Shared deadline DMs setting."
                ),
            },
            "element": {
                "type": "static_select",
                "action_id": SHARED_DUE_ALERT_ACTION_ID,
                "options": [
                    {
                        "text": {"type": "plain_text", "text": enabled_label},
                        "value": SHARED_DUE_ALERT_ENABLED_VALUE,
                    },
                    {
                        "text": {"type": "plain_text", "text": off_label},
                        "value": SHARED_DUE_ALERT_OFF_VALUE,
                    },
                ],
                "initial_option": {
                    "text": {
                        "type": "plain_text",
                        "text": enabled_label if alert_enabled else off_label,
                    },
                    "value": (
                        SHARED_DUE_ALERT_ENABLED_VALUE
                        if alert_enabled
                        else SHARED_DUE_ALERT_OFF_VALUE
                    ),
                },
            },
        },
    ]


def capture_task_modal_view(
    team: str,
    user: str,
    channel: str,
    request_id: str,
    source_ts: str | None,
    title: str | None,
    body: str | None,
    lists: list[dict],
    *,
    selected_list_id: str | None = None,
    assignees: list[str] | None = None,
    timezone: str | None = None,
    require_selection: bool = False,
    page: int | None = None,
) -> dict:
    options = _list_options(lists)
    title_element: dict = {
        "type": "plain_text_input",
        "action_id": CAPTURE_TITLE_ACTION_ID,
        "min_length": 1,
        "max_length": MAX_TITLE_LENGTH,
        "placeholder": {"type": "plain_text", "text": "Task title"},
    }
    if title:
        title_element["initial_value"] = title[:MAX_TITLE_LENGTH]
    body_element: dict = {
        "type": "plain_text_input",
        "action_id": CAPTURE_NOTES_ACTION_ID,
        "multiline": True,
        "max_length": MAX_NOTES_LENGTH,
        "placeholder": {"type": "plain_text", "text": "Optional notes"},
    }
    if body:
        body_element["initial_value"] = body[:MAX_NOTES_LENGTH]
    destination_element: dict = {
        "type": "static_select",
        "action_id": DESTINATION_ACTION_ID,
        "options": options,
    }
    initial_destination = None
    if selected_list_id:
        initial_destination = next(
            (option for option in options if option["value"] == selected_list_id),
            None,
        )
    if initial_destination is None and options and not require_selection:
        initial_destination = options[0]
    if initial_destination is not None:
        destination_element["initial_option"] = initial_destination
    blocks: list[dict] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"Destination: channel *{escape_slack_text(channel)}*. "
                    "Submitting publishes a visible shared task card in this "
                    "channel."
                ),
            },
        },
        {
            "type": "input",
            "block_id": CAPTURE_TITLE_BLOCK_ID,
            "label": {"type": "plain_text", "text": "Task title"},
            "element": title_element,
        },
        {
            "type": "input",
            "block_id": CAPTURE_NOTES_BLOCK_ID,
            "optional": True,
            "label": {"type": "plain_text", "text": "Notes"},
            "element": body_element,
        },
        {
            "type": "input",
            "block_id": DESTINATION_BLOCK_ID,
            "label": {"type": "plain_text", "text": "Shared list"},
            "element": destination_element,
        },
    ]
    if assignees:
        assignee_options = [
            {
                "text": {"type": "plain_text", "text": "No assignee"},
                "value": UNASSIGN_VALUE,
            }
        ]
        for member in assignees[:99]:
            if (
                not isinstance(member, str)
                or not member
                or member == UNASSIGN_VALUE
            ):
                continue
            assignee_options.append(
                {
                    "text": {"type": "plain_text", "text": _option_label(member)},
                    "value": member,
                }
            )
        blocks.append(
            {
                "type": "input",
                "block_id": CAPTURE_ASSIGNEE_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Assignee"},
                "element": {
                    "type": "static_select",
                    "action_id": CAPTURE_ASSIGNEE_ACTION_ID,
                    "options": assignee_options,
                    "initial_option": assignee_options[0],
                },
            }
        )
    blocks.extend(_shared_deadline_blocks(timezone))
    metadata = {
        "team": team,
        "user": user,
        "channel": channel,
        "request_id": request_id,
        "source_ts": source_ts,
    }
    if page is not None:
        metadata["page"] = normalize_page(page)
    return {
        "type": "modal",
        "callback_id": MODAL_SHARED_CAPTURE,
        "private_metadata": _modal_metadata(metadata),
        "title": {"type": "plain_text", "text": "Add to Todo"},
        "submit": {"type": "plain_text", "text": "Publish task"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": blocks,
    }


def edit_shared_task_modal_view(
    team: str,
    user: str,
    channel: str,
    task: dict,
    revision: int,
    source: str,
    *,
    timezone: str | None = None,
) -> dict:
    title_element: dict = {
        "type": "plain_text_input",
        "action_id": TITLE_ACTION_ID,
        "min_length": 1,
        "max_length": MAX_TITLE_LENGTH,
    }
    if task.get("title"):
        title_element["initial_value"] = str(task["title"])
    body_element: dict = {
        "type": "plain_text_input",
        "action_id": NOTES_ACTION_ID,
        "multiline": True,
        "max_length": MAX_NOTES_LENGTH,
    }
    if task.get("body"):
        body_element["initial_value"] = str(task["body"])
    status = task.get("status") if task.get("status") in STATUS_LABELS else "todo"
    status_options = [
        {
            "text": {"type": "plain_text", "text": label},
            "value": value,
        }
        for value, label in STATUS_LABELS.items()
    ]
    initial_status = next(
        option for option in status_options if option["value"] == status
    )
    stored_zone = _normalized_timezone(task.get("due_timezone"))
    zone = stored_zone or _normalized_timezone(timezone)
    due_date = due_time = None
    if zone is not None:
        if isinstance(task.get("due_at"), datetime):
            due_date, due_time = local_due_fields(task.get("due_at"), zone)
        elif isinstance(task.get("due_date"), str):
            try:
                due_date = validate_due_date(task.get("due_date"))
            except ValueError:
                due_date = None
    blocks: list[dict] = [
        {
            "type": "input",
            "block_id": EDIT_TITLE_BLOCK_ID,
            "label": {"type": "plain_text", "text": "Task title"},
            "element": title_element,
        },
        {
            "type": "input",
            "block_id": NOTES_BLOCK_ID,
            "optional": True,
            "label": {"type": "plain_text", "text": "Notes"},
            "element": body_element,
        },
        {
            "type": "input",
            "block_id": STATUS_BLOCK_ID,
            "label": {"type": "plain_text", "text": "Status"},
            "element": {
                "type": "static_select",
                "action_id": STATUS_ACTION_ID,
                "options": status_options,
                "initial_option": initial_status,
            },
        },
    ]
    blocks.extend(
        _shared_deadline_blocks(
            zone,
            due_date=due_date,
            due_time=due_time,
            alert_enabled=(
                task.get("due_alert_enabled") is True and due_time is not None
            ),
        )
    )
    return {
        "type": "modal",
        "callback_id": MODAL_SHARED_EDIT,
        "private_metadata": _modal_metadata(
            {
                "team": team,
                "user": user,
                "channel": channel,
                "task": str(task["_id"]),
                "revision": revision,
                "source": source,
            }
        ),
        "title": {"type": "plain_text", "text": "Shared task details"},
        "submit": {"type": "plain_text", "text": "Save changes"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": blocks,
    }


def delete_shared_task_modal_view(
    team: str,
    user: str,
    channel: str,
    task: dict,
    revision: int,
    source: str,
) -> dict:
    return {
        "type": "modal",
        "callback_id": MODAL_SHARED_DELETE_TASK,
        "private_metadata": _modal_metadata(
            {
                "team": team,
                "user": user,
                "channel": channel,
                "task": str(task["_id"]),
                "revision": revision,
                "source": source,
            }
        ),
        "title": {"type": "plain_text", "text": "Delete shared task"},
        "submit": {"type": "plain_text", "text": "Delete"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"Delete *{escape_slack_text(task.get('title'))}*?\n\n"
                        "The task and its channel card will be removed. "
                        "This cannot be undone."
                    ),
                },
            }
        ],
    }


def assignment_modal_view(
    team: str,
    user: str,
    channel: str,
    task: dict,
    revision: int,
    members: list[str],
    policy: dict,
    source: str,
) -> dict:
    current = task.get("assignee")
    if policy.get("assignment_mode") == "self":
        choices = [user]
        if current == user:
            choices = [user]
    else:
        choices = [member for member in members if member]
    options = [
        {
            "text": {"type": "plain_text", "text": member},
            "value": member,
        }
        for member in choices[:99]
    ]
    if current in choices and current:
        initial = next(option for option in options if option["value"] == current)
    elif options:
        initial = options[0]
    else:
        initial = None
    allow_unassign = policy.get("assignment_mode") == "members" or current == user
    if allow_unassign:
        options.append(
            {
                "text": {"type": "plain_text", "text": "Unassign"},
                "value": UNASSIGN_VALUE,
            }
        )
    element: dict = {
        "type": "static_select",
        "action_id": ASSIGN_ACTION_ID,
        "options": options,
    }
    if initial:
        element["initial_option"] = initial
    return {
        "type": "modal",
        "callback_id": MODAL_SHARED_ASSIGN,
        "private_metadata": _modal_metadata(
            {
                "team": team,
                "user": user,
                "channel": channel,
                "task": str(task["_id"]),
                "revision": revision,
                "source": source,
            }
        ),
        "title": {"type": "plain_text", "text": "Assign shared task"},
        "submit": {"type": "plain_text", "text": "Assign"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"Choose an eligible member for "
                        f"*{escape_slack_text(task.get('title'))}*."
                    ),
                },
            },
            {
                "type": "input",
                "block_id": ASSIGN_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Assignee"},
                "element": element,
            },
        ],
    }


def search_modal_view(
    team: str,
    user: str,
    channel: str,
    page: int,
) -> dict:
    return {
        "type": "modal",
        "callback_id": MODAL_SHARED_SEARCH,
        "private_metadata": _modal_metadata(
            {"team": team, "user": user, "channel": channel, "page": page}
        ),
        "title": {"type": "plain_text", "text": "Search shared tasks"},
        "submit": {"type": "plain_text", "text": "Search"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": SEARCH_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Search this channel"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": SEARCH_ACTION_ID,
                    "min_length": 1,
                    "max_length": 100,
                },
            }
        ],
    }


def search_results_modal_view(tasks: list[dict], query: str) -> dict:
    blocks: list[dict] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"Results for: *{escape_slack_text(query)}*",
            },
        }
    ]
    if not tasks:
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "No matching shared tasks."},
            }
        )
    for task in tasks[:15]:
        title = escape_slack_text(task.get("title"))
        status = str(task.get("status") or "todo").replace("_", " ")
        details = escape_slack_text(status)
        deadline = _deadline_text(task)
        if deadline is not None:
            details += f"\n{escape_slack_text(deadline)}"
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*{title}*\n{details}",
                },
            }
        )
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "Shared task results"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": blocks,
    }


async def shared_list_blocks_for_user(
    client,
    db: Database,
    team: str,
    channel: str,
    user: str,
    page: int = 0,
) -> tuple[list[dict], int]:
    await authorize_shared(client, db, team, channel, user)
    items, current, has_more = await asyncio.to_thread(
        browse_shared_lists, db, team, channel, page
    )
    return (
        shared_list_blocks(channel, items, page=current, has_more=has_more),
        current,
    )


async def assigned_home_blocks(
    client,
    db: Database,
    team: str,
    user: str,
    page: int = 0,
) -> list[dict]:
    candidates = list(
        db.slack_shared_tasks.find(
            {"team": team, "assignee": user},
            {
                "_id": 1,
                "team": 1,
                "channel": 1,
                "parent": 1,
                "title": 1,
                "status": 1,
                "due_at": 1,
                "due_date": 1,
                "due_timezone": 1,
                "revision": 1,
                "assignee": 1,
            },
        ).sort([("updated_at", -1), ("_id", -1)])
    )
    policy = await asyncio.to_thread(load_policy, db, team)
    allowed_channels: set[str] = set()
    for task in candidates:
        channel = task.get("channel")
        if not isinstance(channel, str) or channel in allowed_channels:
            continue
        if await can_share(client, team, channel, user, policy):
            allowed_channels.add(channel)
    visible = [task for task in candidates if task.get("channel") in allowed_channels]
    current = normalize_page(page)
    start = current * PAGE_SIZE
    page_tasks = visible[start : start + PAGE_SIZE]
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Assigned to me"},
        }
    ]
    if not page_tasks:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "No accessible shared tasks are assigned to you.",
                },
            }
        )
    parent_ids = {
        task["parent"] for task in page_tasks if isinstance(task.get("parent"), ObjectId)
    }
    parents = {
        parent["_id"]: parent
        for parent in db.slack_shared_lists.find({"_id": {"$in": list(parent_ids)}})
    }
    for task in page_tasks:
        parent = parents.get(task.get("parent"))
        if parent is None:
            continue
        list_name = escape_slack_text(parent.get("name"))
        status = escape_slack_text(str(task.get("status") or "todo").replace("_", " "))
        details = f"{status} · {list_name}"
        deadline = _deadline_text(task)
        if deadline is not None:
            details += f"\n{escape_slack_text(deadline)}"
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"*{escape_slack_text(task.get('title'))}*\n"
                        f"{details}"
                    ),
                },
            }
        )
        value = _task_action_value(task, source="home")
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    _button("Details/Edit", ACTION_SHARED_EDIT, value),
                    _button(
                        "Complete"
                        if task.get("status") != "done"
                        else "Reopen",
                        ACTION_SHARED_COMPLETE
                        if task.get("status") != "done"
                        else ACTION_SHARED_REOPEN,
                        value,
                    ),
                ],
            }
        )
    buttons: list[dict] = []
    if current > 0:
        buttons.append(
            _button(
                "Previous",
                ACTION_SHARED_PREV,
                json.dumps({"page": current - 1, "source": "home"}),
            )
        )
    if len(visible) > start + PAGE_SIZE:
        buttons.append(
            _button(
                "Next",
                ACTION_SHARED_NEXT,
                json.dumps({"page": current + 1, "source": "home"}),
            )
        )
    if buttons:
        blocks.append({"type": "actions", "elements": buttons})
    return blocks
