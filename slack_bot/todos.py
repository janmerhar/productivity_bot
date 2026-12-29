from __future__ import annotations

import html
import json

from bson import ObjectId
from pymongo.database import Database

from services.todo_service import (
    TodoValidationError,
    create_in_list,
    default_personal_list,
    list_personal,
    update_personal,
)

PAGE_SIZE = 10
MAX_TITLE_LENGTH = 100
MAX_PAGE = 10_000
TITLE_BLOCK_ID = "title_block"
TITLE_ACTION_ID = "title"
TITLE_ERROR = "Use a single-line title of 1 to 100 characters."

SHORTCUT_ADD_TODO = "add_personal_todo"
MODAL_ADD_TODO = "add_personal_todo_modal"
ACTION_COMPLETE_TODO = "complete_personal_todo"
ACTION_PREV_PAGE = "previous_personal_todo_page"
ACTION_NEXT_PAGE = "next_personal_todo_page"
SOURCE_HOME = "home"
SOURCE_LIST = "list"


def is_valid_title(title: object) -> bool:
    return (
        isinstance(title, str)
        and 1 <= len(title) <= MAX_TITLE_LENGTH
        and bool(title.strip())
        and "\n" not in title
        and "\r" not in title
    )


def capture(db: Database, owner: ObjectId, request_id: str, title: str) -> dict:
    if not is_valid_title(title):
        raise TodoValidationError(TITLE_ERROR)
    parent = default_personal_list(db, owner, create=True)
    if parent is None:
        raise TodoValidationError("Personal list is unavailable.")
    item, _ = create_in_list(db, parent, request_id, title, None, None)
    return item


def normalize_page(page: object) -> int:
    if type(page) is not int or page < 0:
        return 0
    return min(page, MAX_PAGE)


def open_tasks_page(
    db: Database,
    owner: ObjectId,
    page: int = 0,
) -> tuple[list[tuple[dict, dict]], int, bool]:
    current = normalize_page(page)
    rows = list_personal(
        db,
        owner,
        status="open",
        limit=PAGE_SIZE + 1,
        offset=current * PAGE_SIZE,
    )
    if not rows and current > 0:
        current = 0
        rows = list_personal(db, owner, status="open", limit=PAGE_SIZE + 1)
    return rows[:PAGE_SIZE], current, len(rows) > PAGE_SIZE


def complete_personal(
    db: Database,
    owner: ObjectId,
    todo_id: str,
    revision: int,
) -> bool:
    row = update_personal(
        db,
        owner,
        todo_id,
        {"status": "done"},
        expected_revision=revision,
    )
    return row is not None


def escape_slack_text(value: object) -> str:
    return html.escape(str(value or ""), quote=False)


def _action_value(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def complete_action_value(
    todo_id: str,
    revision: int,
    page: int,
    source: str,
) -> str:
    return _action_value(
        {
            "task": todo_id,
            "revision": revision,
            "page": normalize_page(page),
            "source": source,
        }
    )


def page_action_value(page: int, source: str) -> str:
    return _action_value(
        {
            "page": normalize_page(page),
            "source": source,
        }
    )


def _parse_action_value(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 2000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def parse_complete_action(raw: object) -> tuple[str, int, int, str] | None:
    payload = _parse_action_value(raw)
    if payload is None:
        return None
    task = payload.get("task")
    revision = payload.get("revision")
    source = payload.get("source")
    if (
        not isinstance(task, str)
        or not ObjectId.is_valid(task)
        or type(revision) is not int
        or revision < 0
        or source not in (SOURCE_HOME, SOURCE_LIST)
    ):
        return None
    return task, revision, normalize_page(payload.get("page")), source


def parse_page_action(raw: object) -> tuple[int, str] | None:
    payload = _parse_action_value(raw)
    if payload is None:
        return None
    page = payload.get("page")
    source = payload.get("source")
    if type(page) is not int or page < 0 or source not in (SOURCE_HOME, SOURCE_LIST):
        return None
    return normalize_page(page), source


def _button(text: str, action_id: str, value: str, *, style: str | None = None) -> dict:
    button = {
        "type": "button",
        "text": {"type": "plain_text", "text": text},
        "action_id": action_id,
        "value": value,
    }
    if style is not None:
        button["style"] = style
    return button


def todo_blocks(
    rows: list[tuple[dict, dict]],
    *,
    source: str,
    page: int,
    has_more: bool,
) -> list[dict]:
    heading = (
        "*Your private home*\nOpen personal tasks."
        if source == SOURCE_HOME
        else "*Your open personal tasks*"
    )
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Productivity Bot"},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": heading},
        },
    ]
    if not rows:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "No open personal tasks yet.",
                },
            }
        )
    for item, _parent in rows:
        title = escape_slack_text(item.get("title"))
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": title},
            }
        )
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    _button(
                        "Complete",
                        ACTION_COMPLETE_TODO,
                        complete_action_value(
                            str(item["_id"]),
                            item.get("revision", 0),
                            page,
                            source,
                        ),
                        style="primary",
                    )
                ],
            }
        )

    page_buttons = []
    if page > 0:
        page_buttons.append(
            _button(
                "Previous",
                ACTION_PREV_PAGE,
                page_action_value(page - 1, source),
            )
        )
    if has_more:
        page_buttons.append(
            _button(
                "Next",
                ACTION_NEXT_PAGE,
                page_action_value(page + 1, source),
            )
        )
    if page_buttons:
        blocks.append({"type": "actions", "elements": page_buttons})
    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        "Use `/pbot add [title]`, the **Add to Personal Todo** "
                        "message shortcut, or `/pbot help`."
                    ),
                }
            ],
        }
    )
    return blocks


def add_modal_view(
    team: str,
    user: str,
    request_id: str,
    title: str = "",
) -> dict:
    preview = " ".join((title or "").splitlines()).strip()
    preview = preview[:MAX_TITLE_LENGTH]
    element = {
        "type": "plain_text_input",
        "action_id": TITLE_ACTION_ID,
        "min_length": 1,
        "max_length": MAX_TITLE_LENGTH,
        "placeholder": {"type": "plain_text", "text": "What needs doing?"},
    }
    if preview:
        element["initial_value"] = preview
    return {
        "type": "modal",
        "callback_id": MODAL_ADD_TODO,
        "private_metadata": json.dumps(
            {"team": team, "user": user, "request_id": request_id},
            separators=(",", ":"),
        ),
        "title": {"type": "plain_text", "text": "Add to Personal Todo"},
        "submit": {"type": "plain_text", "text": "Add task"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": TITLE_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Task title"},
                "hint": {
                    "type": "plain_text",
                    "text": "1 to 100 characters, on one line.",
                },
                "element": element,
            }
        ],
    }


def parse_modal_metadata(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 2000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    team = payload.get("team")
    user = payload.get("user")
    request_id = payload.get("request_id")
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or not isinstance(request_id, str)
        or not request_id.startswith("slack:")
        or len(request_id) > 200
    ):
        return None
    return {"team": team, "user": user, "request_id": request_id}


def submitted_modal_title(view: object) -> str:
    if not isinstance(view, dict):
        return ""
    try:
        value = view["state"]["values"][TITLE_BLOCK_ID][TITLE_ACTION_ID]["value"]
    except (KeyError, TypeError):
        return ""
    return value if isinstance(value, str) else ""
