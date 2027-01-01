from __future__ import annotations

import html
import json
import logging
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo.database import Database

from services.todo_deadlines import validate_due_date
from services.timezone_settings import normalize_timezone
from services.todo_lists import owned_list
from services.todo_service import (
    TodoValidationError,
    completion_window,
    create_in_list,
    delete_personal,
    default_personal_list,
    due_window,
    get_personal,
    list_items_page,
    personal_list_type,
    personal_lists,
    update_personal,
)
from slack_bot import delivery as slack_delivery

logger = logging.getLogger(__name__)

PAGE_SIZE = 10
MAX_TITLE_LENGTH = 100
MAX_NOTES_LENGTH = 800
MAX_PAGE = 10_000
MAX_PRIVATE_METADATA = 3000
MAX_STATIC_OPTIONS = 100
MAX_OPTION_LABEL = 75
TITLE_BLOCK_ID = "title_block"
TITLE_ACTION_ID = "title"
LIST_BLOCK_ID = "task_list_block"
LIST_ACTION_ID = "task_list"
DEFAULT_LIST_VALUE = "default"
TITLE_ERROR = "Use a single-line title of 1 to 100 characters."
NOTES_BLOCK_ID = "task_notes_block"
NOTES_ACTION_ID = "task_notes"
DUE_DATE_BLOCK_ID = "task_due_date_block"
DUE_DATE_ACTION_ID = "task_due_date"
DUE_TIME_BLOCK_ID = "task_due_time_block"
DUE_TIME_ACTION_ID = "task_due_time"
STATUS_BLOCK_ID = "task_status_block"
STATUS_ACTION_ID = "task_status"
DUE_ALERT_BLOCK_ID = "task_due_alert_block"
DUE_ALERT_ACTION_ID = "task_due_alert"
DUE_ALERT_VALUE = "enabled"
DUE_ALERT_LABEL = "Send me a private Slack DM when due"
EDIT_TITLE_BLOCK_ID = "task_title_block"
EDIT_TITLE_ACTION_ID = "task_title"
NOTES_ERROR = "Title and notes together must be at most 800 characters."
STATUS_ERROR = "Choose To do, In progress, or Done."
DUE_ERROR = "Set both a due date and time, or clear both."
DUE_FORMAT_ERROR = "Choose a valid due date and time."
SLACK_ALERT_DUE_ERROR = (
    "Choose a future due date and time to enable a private Slack DM alert."
)
DATE_ONLY_ALERT_ERROR = (
    "Date-only deadlines have no exact-time DM alert. "
    "Clear the alert or add a due time."
)
STALE_TASK_ERROR = "This task changed or is unavailable. Close the form and refresh."
TIMEZONE_REQUIRED_MESSAGE = (
    "Set your timezone with `/pbot settings` before using local dates."
)

SHORTCUT_ADD_TODO = "add_personal_todo"
SHORTCUT_NEW_PERSONAL_TASK = "new_personal_task"
MODAL_ADD_TODO = "add_personal_todo_modal"
MODAL_EDIT_TODO = "edit_personal_todo_modal"
MODAL_RETURN_TO_TASK = "return_to_task_modal"
MODAL_DELETE_TODO = "confirm_delete_personal_todo_modal"
ACTION_COMPLETE_TODO = "complete_personal_todo"
ACTION_REOPEN_TODO = "reopen_personal_todo"
ACTION_TASK_FOCUS = "focus_personal_todo"
ACTION_EDIT_TODO = "edit_personal_todo"
ACTION_MOVE_TODO = "move_personal_todo"
ACTION_DELETE_TODO = "delete_personal_todo"
ACTION_PREV_PAGE = "previous_personal_todo_page"
ACTION_NEXT_PAGE = "next_personal_todo_page"
ACTION_FILTER_ALL = "filter_all_personal_todos"
ACTION_FILTER_TODAY = "filter_today_personal_todos"
ACTION_FILTER_OVERDUE = "filter_overdue_personal_todos"
ACTION_FILTER_COMPLETED = "filter_completed_personal_todos"
ACTION_FILTER_HISTORY = "filter_history_personal_todos"
ACTION_FILTER_LIST = "filter_personal_todos_by_list"
ACTION_OPEN_TIMEZONE_SETUP = "open_timezone_setup"
SOURCE_HOME = "home"
SOURCE_LIST = "list"
VIEW_ALL = "all"
VIEW_TODAY = "today"
VIEW_OVERDUE = "overdue"
VIEW_COMPLETED = "completed"
VIEW_HISTORY = "history"
VIEW_FILTERS = (
    VIEW_ALL,
    VIEW_TODAY,
    VIEW_OVERDUE,
    VIEW_COMPLETED,
    VIEW_HISTORY,
)
LIST_UNAVAILABLE_MESSAGE = (
    "This list is unavailable. Choose another list or return to all "
    "personal tasks."
)
STATUS_LABELS = {
    "todo": "To do",
    "in_progress": "In progress",
    "done": "Done",
}
_UNSET = object()


class TimezoneRequiredError(TodoValidationError):
    """A local-date view needs the owner's saved timezone."""


def current_utc() -> datetime:
    return datetime.now(UTC)


def _sync_todo_alert(db: Database, owner: ObjectId, todo_id: str) -> None:
    try:
        slack_delivery.sync_todo_job_from_db(db, owner, str(todo_id))
    except Exception as exc:
        logger.warning(
            "Slack task alert sync deferred category=%s",
            type(exc).__name__,
        )


def _cancel_todo_alert(db: Database, todo_id: object) -> None:
    if not ObjectId.is_valid(str(todo_id)):
        return
    try:
        slack_delivery.cancel_todo_jobs(
            db, todo_ids=[ObjectId(str(todo_id))]
        )
    except Exception as exc:
        logger.warning(
            "Slack task alert cancellation deferred category=%s",
            type(exc).__name__,
        )


def normalize_view_filter(value: object) -> str:
    return value if value in VIEW_FILTERS else VIEW_ALL


def is_valid_title(title: object) -> bool:
    return (
        isinstance(title, str)
        and 1 <= len(title) <= MAX_TITLE_LENGTH
        and bool(title.strip())
        and "\n" not in title
        and "\r" not in title
    )


def capture(
    db: Database,
    owner: ObjectId,
    request_id: str,
    title: str,
    *,
    list_id: str | None = None,
    body: str | None = None,
    due_at: datetime | None = None,
    due_date: str | None = None,
    slack_due_alert: dict | None = None,
) -> dict:
    if not is_valid_title(title):
        raise TodoValidationError(TITLE_ERROR)
    if list_id is None:
        parent = default_personal_list(db, owner, create=True)
    else:
        parent = owned_list(db, owner, list_id)
    if parent is None:
        raise TodoValidationError("Personal list is unavailable.")
    item, _ = create_in_list(
        db,
        parent,
        request_id,
        title,
        body,
        due_at,
        due_date=due_date,
        slack_due_alert=slack_due_alert,
    )
    if slack_due_alert is not None:
        _sync_todo_alert(db, owner, str(item["_id"]))
    return item


def normalize_page(page: object) -> int:
    if type(page) is not int or page < 0:
        return 0
    return min(page, MAX_PAGE)


def view_page(
    db: Database,
    owner: ObjectId,
    view_filter: str = VIEW_ALL,
    page: int = 0,
    *,
    timezone: str | None = None,
    now: datetime | None = None,
    list_id: str | None = None,
) -> tuple[list[tuple[dict, dict]], int, bool]:
    selected = normalize_view_filter(view_filter)
    current = normalize_page(page)
    when = now or current_utc()
    parents = None
    if list_id is not None:
        parent = owned_list(db, owner, list_id)
        parents = {parent["_id"]: parent}
    window_kwargs: dict = {}
    if selected == VIEW_TODAY:
        zone = normalize_timezone(timezone) if isinstance(timezone, str) else None
        if zone is None:
            raise TimezoneRequiredError(TIMEZONE_REQUIRED_MESSAGE)
        status = "open"
        window_kwargs["due_period"] = "today"
        window_kwargs["timezone"] = zone
        window_kwargs["now"] = when
    elif selected == VIEW_OVERDUE:
        zone = normalize_timezone(timezone) if isinstance(timezone, str) else None
        status = "open"
        if zone is None:
            # Preserve legacy timed-only Overdue when no timezone is saved.
            window_kwargs["due_range"] = due_window("overdue", None, when)
        else:
            window_kwargs["due_period"] = "overdue"
            window_kwargs["timezone"] = zone
            window_kwargs["now"] = when
    elif selected == VIEW_COMPLETED:
        zone = normalize_timezone(timezone) if isinstance(timezone, str) else None
        if zone is None:
            raise TimezoneRequiredError(TIMEZONE_REQUIRED_MESSAGE)
        status = "done"
        window_kwargs["completed_range"] = completion_window("today", zone, when)
    elif selected == VIEW_HISTORY:
        status = "done"
    else:
        status = "open"

    if parents is None:
        parents = personal_lists(db, owner)

    def fetch(offset: int) -> list[tuple[dict, dict]]:
        rows, _ = list_items_page(
            db,
            parents,
            sort="ascending",
            status=status,
            limit=PAGE_SIZE + 1,
            offset=offset,
            **window_kwargs,
        )
        return rows

    rows = fetch(current * PAGE_SIZE)
    if not rows and current > 0:
        current = 0
        rows = fetch(0)
    return rows[:PAGE_SIZE], current, len(rows) > PAGE_SIZE


def open_tasks_page(
    db: Database,
    owner: ObjectId,
    page: int = 0,
) -> tuple[list[tuple[dict, dict]], int, bool]:
    return view_page(db, owner, VIEW_ALL, page)


def owned_task(
    db: Database,
    owner: ObjectId,
    todo_id: str,
    revision: int | None = None,
) -> tuple[dict, dict] | None:
    row = get_personal(db, owner, todo_id)
    if row is None:
        return None
    if revision is not None and row[0].get("revision", 0) != revision:
        return None
    return row


def complete_personal(
    db: Database,
    owner: ObjectId,
    todo_id: str,
    revision: int,
) -> bool:
    row = update_personal(db, owner, todo_id, {"status": "done"}, expected_revision=revision)
    if row is not None:
        _cancel_todo_alert(db, todo_id)
    return row is not None


def reopen_personal(
    db: Database,
    owner: ObjectId,
    todo_id: str,
    revision: int,
) -> bool:
    row = update_personal(db, owner, todo_id, {"status": "todo"}, expected_revision=revision)
    if row is not None:
        _sync_todo_alert(db, owner, todo_id)
    return row is not None


def edit_personal_task(
    db: Database,
    owner: ObjectId,
    todo_id: str,
    revision: int,
    *,
    title: str,
    body: str | None,
    due_at: datetime | None,
    status: str,
    due_date: str | None | object = _UNSET,
    slack_due_alert: dict | None | object = _UNSET,
    keep_due: bool = False,
) -> bool:
    errors = validate_edit_fields(title, body, status)
    if errors:
        raise TodoValidationError(next(iter(errors.values())))
    if not keep_due:
        if due_date is not _UNSET and due_date is not None:
            try:
                due_date = validate_due_date(due_date)
            except ValueError as exc:
                raise TodoValidationError(str(exc)) from None
            if due_at is not None:
                raise TodoValidationError(
                    "Choose either a due date or a due time, not both."
                )
        if due_at is not None:
            if not isinstance(due_at, datetime) or due_at.tzinfo is None:
                raise TodoValidationError(DUE_FORMAT_ERROR)
            due_at = due_at.astimezone(UTC)
    changes = {
        "title": title,
        "body": body,
        "status": status,
    }
    if not keep_due:
        changes["due_at"] = due_at
        if due_date is not _UNSET:
            changes["due_date"] = due_date
        if slack_due_alert is not _UNSET:
            changes["slack_due_alert"] = slack_due_alert
    row = update_personal(
        db,
        owner,
        todo_id,
        changes,
        expected_revision=revision,
    )
    if row is not None:
        _sync_todo_alert(db, owner, todo_id)
    return row is not None


def delete_personal_task(
    db: Database,
    owner: ObjectId,
    todo_id: str,
    revision: int,
) -> bool:
    deleted = delete_personal(db, owner, todo_id, revision)
    if deleted:
        _cancel_todo_alert(db, todo_id)
    return deleted


def validate_edit_fields(
    title: str,
    body: str | None,
    status: str,
) -> dict[str, str]:
    errors: dict[str, str] = {}
    if not is_valid_title(title):
        errors[EDIT_TITLE_BLOCK_ID] = TITLE_ERROR
    body_text = body if isinstance(body, str) else ""
    if isinstance(title, str) and len(title) + len(body_text) > MAX_NOTES_LENGTH:
        errors[NOTES_BLOCK_ID] = NOTES_ERROR
    if status not in STATUS_LABELS:
        errors[STATUS_BLOCK_ID] = STATUS_ERROR
    return errors


def validate_due_fields(due_date: str, due_time: str) -> str | None:
    if not due_date and not due_time:
        return None
    if not due_date or not due_time:
        return DUE_ERROR
    if len(due_date) != 10 or len(due_time) != 5:
        return DUE_FORMAT_ERROR
    try:
        parsed_date = date.fromisoformat(due_date)
        datetime.strptime(due_time, "%H:%M")
    except (TypeError, ValueError):
        return DUE_FORMAT_ERROR
    if parsed_date.isoformat() != due_date:
        return DUE_FORMAT_ERROR
    return None


def parse_local_due(
    due_date: str,
    due_time: str,
    timezone: str | None,
) -> tuple[datetime | None, str | None]:
    format_error = validate_due_fields(due_date, due_time)
    if format_error is not None:
        return None, format_error
    if not due_date and not due_time:
        return None, None
    zone_name = normalize_timezone(timezone) if isinstance(timezone, str) else None
    if zone_name is None:
        return None, TIMEZONE_REQUIRED_MESSAGE
    parsed_date = date.fromisoformat(due_date)
    parsed_time = datetime.strptime(due_time, "%H:%M").time()
    zone = ZoneInfo(zone_name)
    local_due = datetime.combine(parsed_date, parsed_time, tzinfo=zone)
    utc_due = local_due.astimezone(UTC)
    roundtrip = utc_due.astimezone(zone)
    if (
        roundtrip.date() != parsed_date
        or roundtrip.hour != parsed_time.hour
        or roundtrip.minute != parsed_time.minute
    ):
        return None, "That local time does not exist in your timezone."
    return utc_due, None


def local_due_fields(
    due_at: object,
    timezone: str,
) -> tuple[str | None, str | None]:
    if not isinstance(due_at, datetime):
        return None, None
    zone_name = normalize_timezone(timezone)
    if zone_name is None:
        return None, None
    utc_value = due_at.replace(tzinfo=UTC) if due_at.tzinfo is None else due_at.astimezone(UTC)
    local_due = utc_value.astimezone(ZoneInfo(zone_name))
    return local_due.strftime("%Y-%m-%d"), local_due.strftime("%H:%M")


def escape_slack_text(value: object) -> str:
    return html.escape(str(value or ""), quote=False)


def _action_value(payload: dict) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _private_metadata(payload: dict) -> str:
    encoded = _action_value(payload)
    if len(encoded) > MAX_PRIVATE_METADATA:
        raise TodoValidationError(
            "This form is too large. Reopen it and try again."
        )
    return encoded


def ordered_personal_lists(lists) -> list[dict]:
    def sort_key(parent: dict):
        name_key = parent.get("name_key")
        if not isinstance(name_key, str):
            name_key = str(parent.get("name") or "").lower()
        return (
            personal_list_type(parent) != "default",
            name_key,
            parent["_id"],
        )

    return sorted(
        (
            parent
            for parent in lists
            if isinstance(parent, dict)
            and isinstance(parent.get("_id"), ObjectId)
        ),
        key=sort_key,
    )


def personal_list_option_label(parent: dict) -> str:
    name = str(parent.get("name") or "Personal")
    if personal_list_type(parent) == "default":
        name += " \u00b7 Default"
    if len(name) > MAX_OPTION_LABEL:
        return name[: MAX_OPTION_LABEL - 1] + "\u2026"
    return name


def personal_list_options(lists) -> list[dict]:
    return [
        {
            "text": {
                "type": "plain_text",
                "text": personal_list_option_label(parent),
            },
            "value": str(parent["_id"]),
        }
        for parent in ordered_personal_lists(lists)
    ]


def list_filter_block_id(
    source: str,
    page: int,
    view_filter: str = VIEW_ALL,
) -> str:
    return (
        f"personal_list_filter_{source}_"
        f"{normalize_view_filter(view_filter)}_{normalize_page(page)}"
    )


def parse_list_filter_block_id(
    raw: object,
) -> tuple[str, int, str] | None:
    if not isinstance(raw, str) or not raw.startswith("personal_list_filter_"):
        return None
    parts = raw.split("_")
    if len(parts) != 6:
        return None
    _, _, _, source, selected, page_text = parts
    if (
        source not in (SOURCE_HOME, SOURCE_LIST)
        or selected not in VIEW_FILTERS
        or not page_text.isascii()
        or not page_text.isdigit()
    ):
        return None
    return source, normalize_page(int(page_text)), selected


def filter_list_options(
    lists,
    source: str,
    page: int,
    view_filter: str,
) -> list[dict]:
    options = [
        {
            "text": {"type": "plain_text", "text": "All lists"},
            "value": filter_action_value(view_filter, source, page),
        }
    ]
    options.extend(
        {
            "text": {
                "type": "plain_text",
                "text": personal_list_option_label(parent),
            },
            "value": filter_action_value(
                view_filter,
                source,
                page,
                list_id=str(parent["_id"]),
            ),
        }
        for parent in ordered_personal_lists(lists)
    )
    return options


def _list_payload(
    payload: dict,
    list_id: str | None,
) -> dict:
    if list_id is not None:
        if not isinstance(list_id, str) or not ObjectId.is_valid(list_id):
            raise ValueError("Invalid personal list ID.")
        payload["list"] = list_id
    return payload


def _parse_optional_list_id(payload: dict) -> tuple[bool, str | None]:
    values = [
        payload[key]
        for key in ("list", "list_id")
        if payload.get(key) is not None
    ]
    if not values:
        return True, None
    if any(
        not isinstance(value, str) or not ObjectId.is_valid(value)
        for value in values
    ):
        return False, None
    if len(set(values)) != 1:
        return False, None
    return True, values[0]


def complete_action_value(
    todo_id: str,
    revision: int,
    page: int,
    source: str,
    view_filter: str = VIEW_ALL,
    *,
    list_id: str | None = None,
) -> str:
    return _action_value(
        _list_payload(
            {
                "task": todo_id,
                "revision": revision,
                "page": normalize_page(page),
                "source": source,
                "filter": normalize_view_filter(view_filter),
            },
            list_id,
        )
    )


def page_action_value(
    page: int,
    source: str,
    view_filter: str = VIEW_ALL,
    *,
    list_id: str | None = None,
) -> str:
    return _action_value(
        _list_payload(
            {
                "page": normalize_page(page),
                "source": source,
                "filter": normalize_view_filter(view_filter),
            },
            list_id,
        )
    )


def filter_action_value(
    view_filter: str,
    source: str,
    page: int,
    *,
    list_id: str | None = None,
) -> str:
    return _action_value(
        _list_payload(
            {
                "filter": normalize_view_filter(view_filter),
                "page": normalize_page(page),
                "source": source,
            },
            list_id,
        )
    )


def timezone_setup_action_value(
    *,
    page: int = 0,
    list_id: str | None = None,
) -> str:
    payload: dict = {
        "route": VIEW_TODAY,
        "draft": {},
        "page": normalize_page(page),
    }
    if list_id is not None and ObjectId.is_valid(list_id):
        payload["list_id"] = list_id
    return _action_value(payload)


def _parse_action_value(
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


def parse_task_action_context(
    raw: object,
) -> tuple[str, int, int, str, str, str | None] | None:
    payload = _parse_action_value(raw)
    if payload is None:
        return None
    task = payload.get("task")
    revision = payload.get("revision")
    source = payload.get("source")
    valid_list, list_id = _parse_optional_list_id(payload)
    if (
        not valid_list
        or not isinstance(task, str)
        or not ObjectId.is_valid(task)
        or type(revision) is not int
        or revision < 0
        or source not in (SOURCE_HOME, SOURCE_LIST)
    ):
        return None
    return (
        task,
        revision,
        normalize_page(payload.get("page")),
        source,
        normalize_view_filter(payload.get("filter")),
        list_id,
    )


def parse_task_action_value(
    raw: object,
) -> tuple[str, int, int, str, str] | None:
    parsed = parse_task_action_context(raw)
    return parsed[:5] if parsed is not None else None


def parse_complete_action(raw: object) -> tuple[str, int, int, str] | None:
    parsed = parse_task_action_value(raw)
    return parsed[:4] if parsed is not None else None


def parse_page_navigation_context(
    raw: object,
) -> tuple[int, str, str, str | None] | None:
    payload = _parse_action_value(raw)
    if payload is None:
        return None
    page = payload.get("page")
    source = payload.get("source")
    valid_list, list_id = _parse_optional_list_id(payload)
    if (
        not valid_list
        or type(page) is not int
        or page < 0
        or source not in (SOURCE_HOME, SOURCE_LIST)
    ):
        return None
    return (
        normalize_page(page),
        source,
        normalize_view_filter(payload.get("filter")),
        list_id,
    )


def parse_page_navigation(raw: object) -> tuple[int, str, str] | None:
    parsed = parse_page_navigation_context(raw)
    return parsed[:3] if parsed is not None else None


def parse_page_action(raw: object) -> tuple[int, str] | None:
    parsed = parse_page_navigation(raw)
    return parsed[:2] if parsed is not None else None


def parse_filter_action_context(
    raw: object,
) -> tuple[str, int, str, str | None] | None:
    payload = _parse_action_value(raw)
    if payload is None:
        return None
    page = payload.get("page")
    source = payload.get("source")
    selected = payload.get("filter")
    valid_list, list_id = _parse_optional_list_id(payload)
    if (
        not valid_list
        or selected not in VIEW_FILTERS
        or type(page) is not int
        or page < 0
        or source not in (SOURCE_HOME, SOURCE_LIST)
    ):
        return None
    return selected, normalize_page(page), source, list_id


def parse_filter_action(raw: object) -> tuple[str, int, str] | None:
    parsed = parse_filter_action_context(raw)
    return parsed[:3] if parsed is not None else None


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
    view_filter: str = VIEW_ALL,
    timezone_missing: bool = False,
    timezone: str | None = None,
    list_id: str | None = None,
    list_name: str | None = None,
    lists: list[dict] | None = None,
) -> list[dict]:
    selected = normalize_view_filter(view_filter)
    selected_list_id = (
        list_id
        if isinstance(list_id, str) and ObjectId.is_valid(list_id)
        else None
    )
    filter_labels = {
        VIEW_ALL: "All open",
        VIEW_TODAY: "Due today",
        VIEW_OVERDUE: "Overdue",
        VIEW_COMPLETED: "Completed today",
        VIEW_HISTORY: "Completed history",
    }
    if selected_list_id and list_name:
        list_label = escape_slack_text(list_name)
        if source == SOURCE_HOME:
            heading = (
                f"*Your private home*\n*{list_label}* \u00b7 "
                f"{filter_labels[selected]} personal tasks."
            )
        else:
            heading = (
                f"*Your personal tasks \u00b7 {list_label} \u00b7 "
                f"{filter_labels[selected]}*"
            )
    elif source == SOURCE_HOME:
        heading = f"*Your private home*\n{filter_labels[selected]} personal tasks."
    else:
        heading = f"*Your personal tasks · {filter_labels[selected]}*"
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Productivity Bot"},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": heading},
        },
        {
            "type": "actions",
            "elements": [
                _button(
                    "All open",
                    ACTION_FILTER_ALL,
                    filter_action_value(
                        VIEW_ALL,
                        source,
                        page,
                        list_id=selected_list_id,
                    ),
                ),
                _button(
                    "Due today",
                    ACTION_FILTER_TODAY,
                    filter_action_value(
                        VIEW_TODAY,
                        source,
                        page,
                        list_id=selected_list_id,
                    ),
                ),
                _button(
                    "Overdue",
                    ACTION_FILTER_OVERDUE,
                    filter_action_value(
                        VIEW_OVERDUE,
                        source,
                        page,
                        list_id=selected_list_id,
                    ),
                ),
                _button(
                    "Completed today",
                    ACTION_FILTER_COMPLETED,
                    filter_action_value(
                        VIEW_COMPLETED,
                        source,
                        page,
                        list_id=selected_list_id,
                    ),
                ),
                _button(
                    "Completed history",
                    ACTION_FILTER_HISTORY,
                    filter_action_value(
                        VIEW_HISTORY,
                        source,
                        page,
                        list_id=selected_list_id,
                    ),
                ),
            ],
        },
    ]
    if lists is not None:
        options = filter_list_options(
            lists,
            source,
            page,
            selected,
        )
        current_list_value = filter_action_value(
            selected,
            source,
            page,
            list_id=selected_list_id,
        )
        initial = next(
            (
                option
                for option in options
                if option["value"] == current_list_value
            ),
            options[0],
        )
        external = len(options) > MAX_STATIC_OPTIONS
        select = {
            "type": (
                "external_select" if external else "static_select"
            ),
            "action_id": ACTION_FILTER_LIST,
            "placeholder": {
                "type": "plain_text",
                "text": "Filter by list",
            },
            "initial_option": initial,
        }
        if external:
            select["min_query_length"] = 0
        else:
            select["options"] = options
        blocks.append(
            {
                "type": "actions",
                "block_id": list_filter_block_id(
                    source,
                    page,
                    selected,
                ),
                "elements": [select],
            }
        )
    if timezone_missing:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": TIMEZONE_REQUIRED_MESSAGE,
                },
            }
        )
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    _button(
                        "Set timezone",
                        ACTION_OPEN_TIMEZONE_SETUP,
                        timezone_setup_action_value(
                            page=page,
                            list_id=selected_list_id,
                        ),
                    )
                ],
            }
        )
    elif not rows:
        empty_messages = {
            VIEW_ALL: "No open personal tasks yet.",
            VIEW_TODAY: "No open personal tasks due today.",
            VIEW_OVERDUE: "No open overdue personal tasks.",
            VIEW_COMPLETED: "No personal tasks completed today.",
            VIEW_HISTORY: "No completed personal tasks yet.",
        }
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": empty_messages[selected],
                },
            }
        )
    if selected == VIEW_TODAY:
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": (
                            "Due today shows only your private tasks due today. "
                            "Use Overdue for late tasks; open App Home and choose "
                            "*Assigned to me* for shared tasks."
                        ),
                    }
                ],
            }
        )
    for item, parent in rows:
        title = escape_slack_text(item.get("title"))
        task_value = complete_action_value(
            str(item["_id"]),
            item.get("revision", 0),
            page,
            source,
            selected,
            list_id=selected_list_id,
        )
        if item.get("status") == "done":
            primary = _button(
                "Reopen",
                ACTION_REOPEN_TODO,
                task_value,
                style="primary",
            )
        else:
            primary = _button(
                "Complete",
                ACTION_COMPLETE_TODO,
                task_value,
                style="primary",
            )
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": title},
            }
        )
        detail_parts = []
        if selected_list_id is None:
            detail_parts.append(
                f"List: *{escape_slack_text(parent.get('name'))}*"
            )
        if timezone and isinstance(item.get("due_at"), datetime):
            due_date, due_time = local_due_fields(item.get("due_at"), timezone)
            if due_date and due_time:
                detail_parts.append(
                    f"Due {due_date} {due_time} ({timezone})"
                )
        elif not isinstance(item.get("due_at"), datetime) and isinstance(
            item.get("due_date"), str
        ):
            try:
                stored_due_date = validate_due_date(item.get("due_date"))
            except ValueError:
                stored_due_date = None
            if stored_due_date:
                detail_parts.append(f"Due {stored_due_date} (date only)")
        alert = item.get("slack_due_alert")
        if isinstance(alert, dict) and alert.get("enabled") is True:
            detail_parts.append(
                "Private Slack DM alert on (direct messages to you)"
            )
        if detail_parts:
            blocks.append(
                {
                    "type": "context",
                    "elements": [
                        {
                            "type": "mrkdwn",
                            "text": " · ".join(detail_parts),
                        }
                    ],
                }
            )
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    primary,
                    _button("Start focus", ACTION_TASK_FOCUS, task_value),
                    _button("Details/Edit", ACTION_EDIT_TODO, task_value),
                    _button("Move", ACTION_MOVE_TODO, task_value),
                    _button(
                        "Delete",
                        ACTION_DELETE_TODO,
                        task_value,
                        style="danger",
                    ),
                ],
            }
        )

    page_buttons = []
    if page > 0:
        page_buttons.append(
            _button(
                "Previous",
                ACTION_PREV_PAGE,
                page_action_value(
                    page - 1,
                    source,
                    selected,
                    list_id=selected_list_id,
                ),
            )
        )
    if has_more:
        page_buttons.append(
            _button(
                "Next",
                ACTION_NEXT_PAGE,
                page_action_value(
                    page + 1,
                    source,
                    selected,
                    list_id=selected_list_id,
                ),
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
                        "Use `/pbot lists`, `/pbot today`, `/pbot settings`, "
                        "`/pbot add [title]`, the **Add to Personal Todo** "
                        "message shortcut, or `/pbot help`."
                    ),
                }
            ],
        }
    )
    return blocks


def list_unavailable_blocks(
    *,
    source: str,
    page: int = 0,
    view_filter: str = VIEW_ALL,
) -> list[dict]:
    return [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Productivity Bot"},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": LIST_UNAVAILABLE_MESSAGE,
            },
        },
        {
            "type": "actions",
            "elements": [
                _button(
                    "All personal tasks",
                    ACTION_FILTER_ALL,
                    filter_action_value(
                        VIEW_ALL,
                        source,
                        0,
                    ),
                )
            ],
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        "Use `/pbot lists` to choose an available "
                        "personal list."
                    ),
                }
            ],
        },
    ]


def _task_modal_metadata(
    team: str,
    user: str,
    todo_id: str,
    revision: int,
    page: int,
    source: str,
    view_filter: str,
    list_id: str | None = None,
) -> str:
    return _private_metadata(
        _list_payload(
            {
                "team": team,
                "user": user,
                "task": todo_id,
                "revision": revision,
                "page": normalize_page(page),
                "source": source,
                "filter": normalize_view_filter(view_filter),
            },
            list_id,
        )
    )


def parse_task_modal_metadata(raw: object) -> dict | None:
    payload = _parse_action_value(
        raw,
        max_length=MAX_PRIVATE_METADATA,
    )
    if payload is None:
        return None
    team = payload.get("team")
    user = payload.get("user")
    task = payload.get("task")
    revision = payload.get("revision")
    page = payload.get("page")
    source = payload.get("source")
    selected = payload.get("filter", VIEW_ALL)
    valid_list, list_id = _parse_optional_list_id(payload)
    if (
        not valid_list
        or not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or not isinstance(task, str)
        or not ObjectId.is_valid(task)
        or type(revision) is not int
        or revision < 0
        or type(page) is not int
        or page < 0
        or source not in (SOURCE_HOME, SOURCE_LIST)
        or selected not in VIEW_FILTERS
    ):
        return None
    parsed = {
        "team": team,
        "user": user,
        "task": task,
        "revision": revision,
        "page": normalize_page(page),
        "source": source,
        "filter": selected,
    }
    if list_id is not None:
        parsed["list_id"] = list_id
    return parsed


def return_to_task_modal_view(item: dict, parent: dict) -> dict:
    status = item.get("status")
    if status not in STATUS_LABELS:
        status = "todo"
    revision = item.get("revision")
    if type(revision) is not int or revision < 0:
        revision = 0
    task_value = complete_action_value(
        str(item["_id"]),
        revision,
        0,
        SOURCE_HOME,
        VIEW_ALL,
        list_id=str(parent["_id"]),
    )
    if status == "done":
        primary = _button(
            "Reopen",
            ACTION_REOPEN_TODO,
            task_value,
            style="primary",
        )
    else:
        primary = _button(
            "Complete",
            ACTION_COMPLETE_TODO,
            task_value,
            style="primary",
        )
    return {
        "type": "modal",
        "callback_id": MODAL_RETURN_TO_TASK,
        "title": {"type": "plain_text", "text": "Task details"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"*{escape_slack_text(item.get('title'))}*\n"
                        f"Status: *{STATUS_LABELS[status]}*"
                    ),
                },
            },
            {
                "type": "actions",
                "elements": [
                    primary,
                    _button("Details/Edit", ACTION_EDIT_TODO, task_value),
                ],
            },
        ],
    }


def edit_modal_view(
    team: str,
    user: str,
    item: dict,
    *,
    revision: int,
    page: int,
    source: str,
    view_filter: str,
    timezone: str | None = None,
    list_id: str | None = None,
    draft: dict | None = None,
) -> dict:
    zone_name = normalize_timezone(timezone) if isinstance(timezone, str) else None
    due_date, due_time = (
        local_due_fields(item.get("due_at"), zone_name)
        if zone_name is not None
        else (None, None)
    )
    if (
        zone_name is not None
        and not due_date
        and not isinstance(item.get("due_at"), datetime)
        and isinstance(item.get("due_date"), str)
    ):
        try:
            due_date = validate_due_date(item.get("due_date"))
        except ValueError:
            due_date = None
    status = item.get("status") if item.get("status") in STATUS_LABELS else "todo"
    notes = item.get("body") if isinstance(item.get("body"), str) else ""
    title_value = str(item.get("title") or "")
    if isinstance(draft, dict):
        if isinstance(draft.get("title"), str):
            title_value = draft["title"]
        if isinstance(draft.get("body"), str):
            notes = draft["body"]
        if draft.get("status") in STATUS_LABELS:
            status = draft["status"]
    alert = item.get("slack_due_alert")
    alert_enabled = isinstance(alert, dict) and alert.get("enabled") is True

    title_element = {
        "type": "plain_text_input",
        "action_id": EDIT_TITLE_ACTION_ID,
        "min_length": 1,
        "max_length": MAX_TITLE_LENGTH,
        "placeholder": {"type": "plain_text", "text": "What needs doing?"},
    }
    if title_value:
        title_element["initial_value"] = title_value
    notes_element = {
        "type": "plain_text_input",
        "action_id": NOTES_ACTION_ID,
        "multiline": True,
        "max_length": MAX_NOTES_LENGTH,
        "placeholder": {"type": "plain_text", "text": "Optional notes"},
    }
    if notes:
        notes_element["initial_value"] = notes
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
            "element": notes_element,
        },
    ]
    if zone_name is None:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        "Set your timezone to add or change local due dates and "
                        "alerts. Text and status edits can still be saved, and "
                        "any existing due date or alert will be kept unchanged."
                    ),
                },
            }
        )
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    _button(
                        "Set timezone",
                        ACTION_OPEN_TIMEZONE_SETUP,
                        "edit",
                    )
                ],
            }
        )
    else:
        date_element = {
            "type": "datepicker",
            "action_id": DUE_DATE_ACTION_ID,
            "placeholder": {"type": "plain_text", "text": "Select a due date"},
        }
        if due_date:
            date_element["initial_date"] = due_date
        time_element = {
            "type": "timepicker",
            "action_id": DUE_TIME_ACTION_ID,
            "timezone": zone_name,
            "placeholder": {"type": "plain_text", "text": "Select a due time"},
        }
        if due_time:
            time_element["initial_time"] = due_time
        blocks.extend(
            [
                {
                    "type": "input",
                    "block_id": DUE_DATE_BLOCK_ID,
                    "optional": True,
                    "label": {"type": "plain_text", "text": "Due date (optional)"},
                    "hint": {
                        "type": "plain_text",
                        "text": (
                            f"Local date in {zone_name}. Time is optional; "
                            "date-only deadlines have no exact-time DM alert."
                        ),
                    },
                    "element": date_element,
                },
                {
                    "type": "input",
                    "block_id": DUE_TIME_BLOCK_ID,
                    "optional": True,
                    "label": {"type": "plain_text", "text": "Due time (optional)"},
                    "hint": {
                        "type": "plain_text",
                        "text": (
                            "Optional. Add a time to enable an exact-time due alert."
                        ),
                    },
                    "element": time_element,
                },
            ]
        )
    blocks.append(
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
        }
    )
    if zone_name is not None:
        blocks.append(
            {
                "type": "input",
                "block_id": DUE_ALERT_BLOCK_ID,
                "optional": True,
                "label": {
                    "type": "plain_text",
                    "text": "Private due alert",
                },
                "hint": {
                    "type": "plain_text",
                    "text": (
                        "Requires a future due date and time; date-only deadlines "
                        "have no exact-time DM alert. Delivery is a DM to you."
                    ),
                },
                "element": {
                    "type": "checkboxes",
                    "action_id": DUE_ALERT_ACTION_ID,
                    "options": [
                        {
                            "text": {
                                "type": "plain_text",
                                "text": DUE_ALERT_LABEL,
                            },
                            "value": DUE_ALERT_VALUE,
                        }
                    ],
                    **(
                        {
                            "initial_options": [
                                {
                                    "text": {
                                        "type": "plain_text",
                                        "text": DUE_ALERT_LABEL,
                                    },
                                    "value": DUE_ALERT_VALUE,
                                }
                            ]
                        }
                        if alert_enabled
                        else {}
                    ),
                },
            }
        )
    return {
        "type": "modal",
        "callback_id": MODAL_EDIT_TODO,
        "private_metadata": _task_modal_metadata(
            team,
            user,
            str(item["_id"]),
            revision,
            page,
            source,
            view_filter,
            list_id=list_id,
        ),
        "title": {"type": "plain_text", "text": "Task details"},
        "submit": {"type": "plain_text", "text": "Save changes"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": blocks,
    }


def delete_modal_view(
    team: str,
    user: str,
    item: dict,
    *,
    revision: int,
    page: int,
    source: str,
    view_filter: str,
    list_id: str | None = None,
) -> dict:
    title = escape_slack_text(item.get("title"))
    return {
        "type": "modal",
        "callback_id": MODAL_DELETE_TODO,
        "private_metadata": _task_modal_metadata(
            team,
            user,
            str(item["_id"]),
            revision,
            page,
            source,
            view_filter,
            list_id=list_id,
        ),
        "title": {"type": "plain_text", "text": "Delete task"},
        "submit": {"type": "plain_text", "text": "Delete"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"Delete *{title}* permanently?\n\n"
                        "1 task will be deleted. This cannot be undone."
                    ),
                },
            }
        ],
    }


def _submitted_element(view: object, block_id: str, action_id: str) -> dict:
    if not isinstance(view, dict):
        return {}
    try:
        element = view["state"]["values"][block_id][action_id]
    except (KeyError, TypeError):
        return {}
    return element if isinstance(element, dict) else {}


def submitted_edit_fields(view: object) -> dict[str, str | None]:
    title = _submitted_element(view, EDIT_TITLE_BLOCK_ID, EDIT_TITLE_ACTION_ID).get("value")
    notes = _submitted_element(view, NOTES_BLOCK_ID, NOTES_ACTION_ID).get("value")
    date_value = _submitted_element(view, DUE_DATE_BLOCK_ID, DUE_DATE_ACTION_ID)
    time_value = _submitted_element(view, DUE_TIME_BLOCK_ID, DUE_TIME_ACTION_ID)
    status_value = _submitted_element(view, STATUS_BLOCK_ID, STATUS_ACTION_ID)
    raw_title = title.strip() if isinstance(title, str) else ""
    raw_notes = notes.strip() if isinstance(notes, str) else ""
    raw_date = date_value.get("selected_date", date_value.get("value"))
    raw_time = time_value.get("selected_time", time_value.get("value"))
    option = status_value.get("selected_option")
    status = option.get("value") if isinstance(option, dict) else None
    return {
        "title": raw_title,
        "body": raw_notes or None,
        "due_date": raw_date.strip() if isinstance(raw_date, str) else "",
        "due_time": raw_time.strip() if isinstance(raw_time, str) else "",
        "status": status.strip() if isinstance(status, str) else "",
    }


def submitted_due_controls_present(view: object) -> bool:
    if not isinstance(view, dict):
        return False
    try:
        values = view["state"]["values"]
    except (KeyError, TypeError):
        return False
    return (
        isinstance(values, dict)
        and DUE_DATE_BLOCK_ID in values
        and DUE_TIME_BLOCK_ID in values
    )


def submitted_due_fields(view: object) -> tuple[str, str]:
    date_value = _submitted_element(
        view, DUE_DATE_BLOCK_ID, DUE_DATE_ACTION_ID
    )
    time_value = _submitted_element(view, DUE_TIME_BLOCK_ID, DUE_TIME_ACTION_ID)
    raw_date = date_value.get("selected_date", date_value.get("value"))
    raw_time = time_value.get("selected_time", time_value.get("value"))
    return (
        raw_date.strip() if isinstance(raw_date, str) else "",
        raw_time.strip() if isinstance(raw_time, str) else "",
    )


def submitted_due_alert_enabled(view: object) -> bool:
    element = _submitted_element(
        view, DUE_ALERT_BLOCK_ID, DUE_ALERT_ACTION_ID
    )
    selected = element.get("selected_options")
    if not isinstance(selected, list):
        return False
    return any(
        isinstance(option, dict) and option.get("value") == DUE_ALERT_VALUE
        for option in selected
    )


def add_modal_view(
    team: str,
    user: str,
    request_id: str,
    title: str = "",
    timezone: str | None = None,
    *,
    lists: list[dict] | None = None,
    selected_list_id: str | None = None,
    draft: dict | None = None,
    page: int = 0,
) -> dict:
    if isinstance(draft, dict) and isinstance(draft.get("title"), str):
        preview = draft["title"]
    else:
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
    zone = normalize_timezone(timezone) if isinstance(timezone, str) else None
    picker_zone = zone or "UTC"
    due_date_input = {
        "type": "datepicker",
        "action_id": DUE_DATE_ACTION_ID,
        "placeholder": {"type": "plain_text", "text": "Optional due date"},
    }
    due_time_input = {
        "type": "timepicker",
        "action_id": DUE_TIME_ACTION_ID,
        "timezone": picker_zone,
        "placeholder": {"type": "plain_text", "text": "Optional due time"},
    }
    draft_due_date = (
        draft.get("due_date")
        if isinstance(draft, dict) and isinstance(draft.get("due_date"), str)
        else ""
    )
    draft_due_time = (
        draft.get("due_time")
        if isinstance(draft, dict) and isinstance(draft.get("due_time"), str)
        else ""
    )
    draft_alert_enabled = (
        draft.get("alert_enabled") is True if isinstance(draft, dict) else False
    )
    if draft_due_date:
        due_date_input["initial_date"] = draft_due_date
    if draft_due_time:
        due_time_input["initial_time"] = draft_due_time
    timezone_text = (
        f"Saved timezone: *{zone}*."
        if zone
        else "Set your timezone before adding a due date or alert. You can still save this task without one."
    )
    list_block = None
    if lists is not None:
        ordered = ordered_personal_lists(lists)
        options = (
            personal_list_options(ordered)
            if ordered
            else [
                {
                    "text": {
                        "type": "plain_text",
                        "text": "Personal \u00b7 Default",
                    },
                    "value": DEFAULT_LIST_VALUE,
                }
            ]
        )
        values = {option["value"] for option in options}
        selected_value = (
            selected_list_id
            if isinstance(selected_list_id, str)
            and selected_list_id in values
            else options[0]["value"]
        )
        initial_option = next(
            option
            for option in options
            if option["value"] == selected_value
        )
        external = len(options) > MAX_STATIC_OPTIONS
        select = {
            "type": (
                "external_select" if external else "static_select"
            ),
            "action_id": LIST_ACTION_ID,
            "placeholder": {
                "type": "plain_text",
                "text": "Choose a list",
            },
            "initial_option": initial_option,
        }
        if external:
            select["min_query_length"] = 0
        else:
            select["options"] = options
        list_block = {
            "type": "input",
            "block_id": LIST_BLOCK_ID,
            "label": {"type": "plain_text", "text": "List"},
            "hint": {
                "type": "plain_text",
                "text": "Choose where to save this task.",
            },
            "element": select,
        }
    metadata = {
        "team": team,
        "user": user,
        "request_id": request_id,
        "page": normalize_page(page),
    }
    metadata = _list_payload(metadata, selected_list_id)
    blocks = [
        {
            "type": "input",
            "block_id": TITLE_BLOCK_ID,
            "label": {"type": "plain_text", "text": "Task title"},
            "hint": {
                "type": "plain_text",
                "text": "1 to 100 characters, on one line.",
            },
            "element": element,
        },
    ]
    if list_block is not None:
        blocks.append(list_block)
    blocks.append(
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"{timezone_text} A due date alone is enough; date-only "
                    "deadlines have no exact-time DM alert. Optional timed due "
                    "alerts arrive only in your private Slack direct messages."
                ),
            },
        }
    )
    if zone is None:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    _button(
                        "Set timezone",
                        ACTION_OPEN_TIMEZONE_SETUP,
                        "add",
                    )
                ],
            }
        )
    blocks.extend(
        [
            {
                "type": "input",
                "block_id": DUE_DATE_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Due date (optional)"},
                "hint": {
                    "type": "plain_text",
                    "text": (
                        f"Local date in {picker_zone}. Time is optional; "
                        "date-only deadlines have no exact-time DM alert."
                    ),
                },
                "element": due_date_input,
            },
            {
                "type": "input",
                "block_id": DUE_TIME_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Due time (optional)"},
                "hint": {
                    "type": "plain_text",
                    "text": "Optional. Add a time to enable an exact-time due alert.",
                },
                "element": due_time_input,
            },
            {
                "type": "input",
                "block_id": DUE_ALERT_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Private due alert"},
                "hint": {
                    "type": "plain_text",
                    "text": (
                        "Off by default. Requires a future due date and time; "
                        "date-only deadlines have no exact-time DM alert."
                    ),
                },
                "element": {
                    "type": "checkboxes",
                    "action_id": DUE_ALERT_ACTION_ID,
                    "options": [
                        {
                            "text": {
                                "type": "plain_text",
                                "text": DUE_ALERT_LABEL,
                            },
                            "value": DUE_ALERT_VALUE,
                        }
                    ],
                    **(
                        {
                            "initial_options": [
                                {
                                    "text": {
                                        "type": "plain_text",
                                        "text": DUE_ALERT_LABEL,
                                    },
                                    "value": DUE_ALERT_VALUE,
                                }
                            ]
                        }
                        if draft_alert_enabled
                        else {}
                    ),
                },
            },
        ]
    )
    return {
        "type": "modal",
        "callback_id": MODAL_ADD_TODO,
        "private_metadata": _private_metadata(metadata),
        "title": {"type": "plain_text", "text": "Add to Personal Todo"},
        "submit": {"type": "plain_text", "text": "Add task"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": blocks,
    }


def parse_modal_metadata(raw: object) -> dict | None:
    payload = _parse_action_value(
        raw,
        max_length=MAX_PRIVATE_METADATA,
    )
    if payload is None:
        return None
    team = payload.get("team")
    user = payload.get("user")
    request_id = payload.get("request_id")
    page = payload.get("page", 0)
    valid_list, list_id = _parse_optional_list_id(payload)
    if (
        not valid_list
        or not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or not isinstance(request_id, str)
        or not request_id.startswith("slack:")
        or len(request_id) > 200
        or type(page) is not int
        or page < 0
        or page > MAX_PAGE
    ):
        return None
    parsed = {
        "team": team,
        "user": user,
        "request_id": request_id,
        "page": normalize_page(page),
    }
    if list_id is not None:
        parsed["list_id"] = list_id
    return parsed


def submitted_list_id(view: object) -> tuple[bool, str | None]:
    element = _submitted_element(view, LIST_BLOCK_ID, LIST_ACTION_ID)
    if not element:
        return True, None
    option = element.get("selected_option")
    value = option.get("value") if isinstance(option, dict) else None
    if value == DEFAULT_LIST_VALUE:
        return True, None
    if isinstance(value, str) and ObjectId.is_valid(value):
        return True, value
    return False, None


def submitted_modal_title(view: object) -> str:
    if not isinstance(view, dict):
        return ""
    try:
        value = view["state"]["values"][TITLE_BLOCK_ID][TITLE_ACTION_ID]["value"]
    except (KeyError, TypeError):
        return ""
    return value if isinstance(value, str) else ""
