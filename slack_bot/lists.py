from __future__ import annotations

import json
import logging

from bson import ObjectId
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from schemas.todo_lists import TodoList, TodoListPage
from services.todo_lists import (
    browse_lists,
    list_summary,
    owned_list,
    remove_list_items,
    save_list,
)
from services.todo_service import TodoValidationError, update_personal
from slack_bot import delivery as slack_delivery
from slack_bot.todos import (
    SOURCE_HOME,
    SOURCE_LIST,
    escape_slack_text,
    normalize_page,
    normalize_view_filter,
    owned_task,
)

logger = logging.getLogger(__name__)
PAGE_SIZE = 10
MAX_LIST_OPTIONS = 100
MAX_OPTION_LABEL = 75
MAX_LIST_NAME = 80
LIST_NAME_BLOCK_ID = "list_name_block"
LIST_NAME_ACTION_ID = "list_name"
MOVE_DESTINATION_BLOCK_ID = "move_destination_block"
MOVE_DESTINATION_ACTION_ID = "move_destination"
LIST_NAME_ERROR = "Provide a list name of 1 to 80 characters."
LIST_NOT_FOUND_ERROR = "This list is unavailable. Refresh and try again."
LIST_GENERIC_ERROR = "Could not update your lists. Refresh and try again."

MODAL_CREATE_LIST = "create_personal_list_modal"
MODAL_RENAME_LIST = "rename_personal_list_modal"
MODAL_CONFIRM_LIST = "confirm_personal_list_modal"
MODAL_MOVE_TODO = "move_personal_todo_modal"
ACTION_CREATE_LIST = "create_personal_list"
ACTION_OPEN_LIST = "open_personal_list"
ACTION_ADD_TO_LIST = "add_to_personal_list"
ACTION_RENAME_LIST = "rename_personal_list"
ACTION_CLEAR_LIST = "clear_personal_list"
ACTION_DELETE_LIST = "delete_personal_list"
ACTION_PREV_LIST_PAGE = "previous_personal_list_page"
ACTION_NEXT_LIST_PAGE = "next_personal_list_page"

_SAFE_ERRORS = {
    LIST_NAME_ERROR,
    "A list with that name already exists.",
    "Only custom lists can be renamed.",
    "Only custom lists can be deleted.",
    "List not found.",
    "List or tasks changed. Browse and confirm again.",
    "Some tasks changed during removal. Browse and check remaining tasks.",
    "List changed during removal. Browse and check remaining tasks.",
    "List no longer exists.",
    "List is busy. Refresh and retry.",
}


def list_error_message(exc: TodoValidationError) -> str:
    message = str(exc)
    if message == "List not found.":
        return LIST_NOT_FOUND_ERROR
    return message if message in _SAFE_ERRORS else LIST_GENERIC_ERROR


def _action_value(payload: dict) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _private_metadata(payload: dict) -> str:
    encoded = _action_value(payload)
    if len(encoded) > 3000:
        raise TodoValidationError(
            "This form is too large. Reopen it and try again."
        )
    return encoded


def _parse_json_object(
    raw: object,
    *,
    max_length: int = 2000,
) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > max_length:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def list_action_value(list_id: str, revision: str, page: int) -> str:
    return _action_value(
        {"list": list_id, "revision": revision, "page": normalize_page(page)}
    )


def page_action_value(page: int) -> str:
    return _action_value({"page": normalize_page(page)})


def parse_list_action_value(raw: object) -> tuple[str, str, int] | None:
    payload = _parse_json_object(raw)
    if payload is None:
        return None
    list_id = payload.get("list")
    revision = payload.get("revision")
    page = payload.get("page", 0)
    if (
        not isinstance(list_id, str)
        or not ObjectId.is_valid(list_id)
        or not isinstance(revision, str)
        or not revision
        or len(revision) > 128
        or type(page) is not int
        or page < 0
    ):
        return None
    return list_id, revision, normalize_page(page)


def parse_list_page_action(raw: object) -> int | None:
    payload = _parse_json_object(raw)
    if payload is None:
        return None
    page = payload.get("page")
    if type(page) is not int or page < 0:
        return None
    return normalize_page(page)


def _parse_identity_page_metadata(raw: object) -> tuple[dict, str, str, int] | None:
    payload = _parse_json_object(raw, max_length=3000)
    if payload is None:
        return None
    team = payload.get("team")
    user = payload.get("user")
    page = payload.get("page")
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or type(page) is not int
        or page < 0
    ):
        return None
    return payload, team, user, normalize_page(page)


def parse_create_list_metadata(raw: object) -> dict | None:
    parsed = _parse_identity_page_metadata(raw)
    if parsed is None:
        return None
    _, team, user, page = parsed
    return {"team": team, "user": user, "page": page}


def parse_rename_list_metadata(raw: object) -> dict | None:
    parsed = _parse_identity_page_metadata(raw)
    if parsed is None:
        return None
    payload, team, user, page = parsed
    list_id = payload.get("list")
    if not isinstance(list_id, str) or not ObjectId.is_valid(list_id):
        return None
    return {"team": team, "user": user, "list": list_id, "page": page}


def parse_confirm_list_metadata(raw: object) -> dict | None:
    parsed = _parse_identity_page_metadata(raw)
    if parsed is None:
        return None
    payload, team, user, page = parsed
    list_id = payload.get("list")
    revision = payload.get("revision")
    delete = payload.get("delete")
    if (
        not isinstance(list_id, str)
        or not ObjectId.is_valid(list_id)
        or not isinstance(revision, str)
        or not revision
        or len(revision) > 128
        or type(delete) is not bool
    ):
        return None
    return {
        "team": team,
        "user": user,
        "list": list_id,
        "revision": revision,
        "page": page,
        "delete": delete,
    }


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


def is_valid_list_name(name: object) -> bool:
    return (
        isinstance(name, str)
        and 1 <= len(name.strip()) <= MAX_LIST_NAME
    )


def submitted_move_destination(view: object) -> str | None:
    element = _submitted_element(
        view, MOVE_DESTINATION_BLOCK_ID, MOVE_DESTINATION_ACTION_ID
    )
    option = element.get("selected_option")
    value = option.get("value") if isinstance(option, dict) else None
    if not isinstance(value, str) or not ObjectId.is_valid(value):
        return None
    return value


def browse_list_page(
    db: Database, owner: ObjectId, page: int = 0
) -> tuple[TodoListPage, int]:
    current = normalize_page(page)
    result = browse_lists(db, owner, PAGE_SIZE, current * PAGE_SIZE)
    if not result.items and current > 0:
        result = browse_lists(db, owner, PAGE_SIZE, 0)
        current = 0
    return result, current


def list_blocks_for(
    db: Database | None, owner: ObjectId | None, page: int = 0
) -> list[dict]:
    if db is None or not isinstance(owner, ObjectId):
        return list_blocks(TodoListPage(items=[], has_more=False), 0)
    result, current = browse_list_page(db, owner, page)
    return list_blocks(result, current)


def rename_list_target(
    db: Database, owner: ObjectId, list_id: str
) -> TodoList:
    summary = list_summary(db, owner, list_id)
    if summary.list_type != "custom":
        raise TodoValidationError("Only custom lists can be renamed.")
    return summary


def confirmation_target(
    db: Database,
    owner: ObjectId,
    list_id: str,
    revision: str,
    *,
    delete: bool,
) -> TodoList:
    summary = list_summary(db, owner, list_id)
    if summary.revision != revision:
        raise TodoValidationError("List or tasks changed. Browse and confirm again.")
    if delete and summary.list_type != "custom":
        raise TodoValidationError("Only custom lists can be deleted.")
    return summary


def create_personal_list(db: Database, owner: ObjectId, name: str) -> TodoList:
    return save_list(db, owner, name)


def rename_personal_list(
    db: Database, owner: ObjectId, list_id: str, name: str
) -> TodoList:
    return save_list(db, owner, name, list_id)


def confirm_list_removal(
    db: Database,
    owner: ObjectId,
    list_id: str,
    revision: str,
    *,
    delete: bool,
) -> int:
    todo_ids = slack_delivery.todo_ids_in_list(db, list_id)
    removed = remove_list_items(db, owner, list_id, revision, True, delete=delete)
    if todo_ids:
        try:
            slack_delivery.cancel_todo_jobs(db, todo_ids=todo_ids)
        except Exception as exc:
            logger.warning(
                "Slack task alert cancellation deferred category=%s",
                type(exc).__name__,
            )
    return removed


def move_task_and_destinations(
    db: Database,
    owner: ObjectId,
    todo_id: str,
    revision: int,
) -> tuple[dict, list[TodoList]] | None:
    row = owned_task(db, owner, todo_id, revision)
    if row is None:
        return None
    destinations = browse_lists(db, owner, MAX_LIST_OPTIONS, 0).items[:MAX_LIST_OPTIONS]
    if not destinations:
        return None
    return row[0], destinations


def move_personal_task(
    db: Database,
    owner: ObjectId,
    todo_id: str,
    revision: int,
    destination_id: str,
) -> tuple[dict, dict]:
    if owned_task(db, owner, todo_id, revision) is None:
        raise TodoValidationError("Task changed. Refresh and retry.")
    destination = owned_list(db, owner, destination_id)
    try:
        updated = update_personal(
            db,
            owner,
            todo_id,
            {},
            destination=destination,
            expected_revision=revision,
        )
    except DuplicateKeyError:
        raise TodoValidationError(
            "That task could not be moved. Refresh and try again."
        ) from None
    if updated is None:
        raise TodoValidationError("Task changed. Refresh and retry.")
    try:
        slack_delivery.sync_todo_job_from_db(db, owner, todo_id)
    except Exception as exc:
        logger.warning(
            "Slack task alert sync deferred category=%s",
            type(exc).__name__,
        )
    return updated


def _button(
    text: str, action_id: str, value: str, *, style: str | None = None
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


def _count_text(count: int) -> str:
    return f"{count} task" if count == 1 else f"{count} tasks"


def list_blocks(page: TodoListPage, page_number: int = 0) -> list[dict]:
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Your personal lists"},
        }
    ]
    if not page.items:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "No personal lists yet. Create one to get started.",
                },
            }
        )
    for item in page.items:
        name = escape_slack_text(item.name)
        if item.list_type == "default":
            name += " · Default"
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*{name}*\n{_count_text(item.item_count)}",
                },
            }
        )
        value = list_action_value(item.id, item.revision, page_number)
        elements = [
            _button(
                "Open",
                ACTION_OPEN_LIST,
                value,
                style="primary",
            ),
            _button("Add task here", ACTION_ADD_TO_LIST, value),
        ]
        if item.list_type == "custom":
            elements.append(_button("Rename", ACTION_RENAME_LIST, value))
        elements.append(_button("Clear", ACTION_CLEAR_LIST, value))
        if item.list_type == "custom":
            elements.append(
                _button("Delete", ACTION_DELETE_LIST, value, style="danger")
            )
        blocks.append({"type": "actions", "elements": elements})

    pagination = []
    if page_number > 0:
        pagination.append(
            _button(
                "Previous",
                ACTION_PREV_LIST_PAGE,
                page_action_value(page_number - 1),
            )
        )
    if page.has_more:
        pagination.append(
            _button(
                "Next",
                ACTION_NEXT_LIST_PAGE,
                page_action_value(page_number + 1),
            )
        )
    if pagination:
        blocks.append({"type": "actions", "elements": pagination})
    blocks.append(
        {
            "type": "actions",
            "elements": [
                _button(
                    "Create list",
                    ACTION_CREATE_LIST,
                    page_action_value(page_number),
                    style="primary",
                )
            ],
        }
    )
    return blocks


def _name_input(initial: str = "") -> list[dict]:
    element = {
        "type": "plain_text_input",
        "action_id": LIST_NAME_ACTION_ID,
        "min_length": 1,
        "max_length": MAX_LIST_NAME,
        "placeholder": {"type": "plain_text", "text": "List name"},
    }
    if initial:
        element["initial_value"] = initial[:MAX_LIST_NAME]
    return [
        {
            "type": "input",
            "block_id": LIST_NAME_BLOCK_ID,
            "label": {"type": "plain_text", "text": "List name"},
            "hint": {
                "type": "plain_text",
                "text": "1 to 80 characters, unique for your lists.",
            },
            "element": element,
        }
    ]


def create_list_modal_view(team: str, user: str, page: int = 0) -> dict:
    return {
        "type": "modal",
        "callback_id": MODAL_CREATE_LIST,
        "private_metadata": _private_metadata(
            {"team": team, "user": user, "page": normalize_page(page)}
        ),
        "title": {"type": "plain_text", "text": "Create list"},
        "submit": {"type": "plain_text", "text": "Create"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": _name_input(),
    }


def rename_list_modal_view(
    team: str,
    user: str,
    list_id: str,
    name: str,
    page: int = 0,
) -> dict:
    return {
        "type": "modal",
        "callback_id": MODAL_RENAME_LIST,
        "private_metadata": _private_metadata(
            {
                "team": team,
                "user": user,
                "list": list_id,
                "page": normalize_page(page),
            }
        ),
        "title": {"type": "plain_text", "text": "Rename list"},
        "submit": {"type": "plain_text", "text": "Rename"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": _name_input(name if isinstance(name, str) else ""),
    }


def confirmation_modal_view(
    team: str,
    user: str,
    summary: TodoList,
    *,
    page: int,
    delete: bool,
) -> dict:
    name = escape_slack_text(summary.name)
    count = _count_text(summary.item_count)
    if delete:
        title = "Delete list"
        submit = "Delete"
        text = (
            f"Delete *{name}*?\n\n"
            f"{count} will be permanently removed, and the list will be deleted. "
            "This cannot be undone."
        )
    else:
        title = "Clear list"
        submit = "Clear"
        text = (
            f"Clear *{name}*?\n\n"
            f"{count} will be permanently removed from the list. "
            "The list will be kept. This cannot be undone."
        )
    return {
        "type": "modal",
        "callback_id": MODAL_CONFIRM_LIST,
        "private_metadata": _private_metadata(
            {
                "team": team,
                "user": user,
                "list": summary.id,
                "revision": summary.revision,
                "page": normalize_page(page),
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


def _option_label(name: object) -> str:
    text = str(name or "")
    if len(text) > MAX_OPTION_LABEL:
        return text[: MAX_OPTION_LABEL - 1] + "…"
    return text


def move_todo_modal_view(
    team: str,
    user: str,
    item: dict,
    destinations: list[TodoList],
    *,
    revision: int,
    page: int,
    source: str,
    view_filter: str,
    list_id: str | None = None,
) -> dict:
    options = [
        {
            "text": {"type": "plain_text", "text": _option_label(destination.name)},
            "value": destination.id,
        }
        for destination in destinations[:MAX_LIST_OPTIONS]
    ]
    metadata = {
        "team": team,
        "user": user,
        "task": str(item["_id"]),
        "revision": revision,
        "page": normalize_page(page),
        "source": source if source in (SOURCE_HOME, SOURCE_LIST) else SOURCE_HOME,
        "filter": normalize_view_filter(view_filter),
    }
    if list_id is not None:
        metadata["list"] = list_id
    return {
        "type": "modal",
        "callback_id": MODAL_MOVE_TODO,
        "private_metadata": _private_metadata(metadata),
        "title": {"type": "plain_text", "text": "Move task"},
        "submit": {"type": "plain_text", "text": "Move"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"Move *{escape_slack_text(item.get('title'))}* to another list.",
                },
            },
            {
                "type": "input",
                "block_id": MOVE_DESTINATION_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Destination list"},
                "element": {
                    "type": "static_select",
                    "action_id": MOVE_DESTINATION_ACTION_ID,
                    "placeholder": {"type": "plain_text", "text": "Choose a list"},
                    "options": options,
                },
            },
        ],
    }
