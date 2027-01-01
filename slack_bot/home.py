from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.database import Database

from schemas.settings import SettingsUpdate
from services.todo_lists import owned_list
from services.todo_service import TodoValidationError, personal_lists
from services.timezone_settings import normalize_timezone, resolve_timezone
from slack_bot.habits import (
    ACTION_SHOW_HABITS,
    get_habit as get_private_habit,
    habit_detail_blocks,
    habit_list_blocks,
    list_habits as list_private_habits,
    normalize_page as normalize_habit_page,
    parse_reminder_time,
)
from slack_bot import delivery as slack_delivery
from slack_bot.identity import owner
from slack_bot.policy import (
    ACTION_WORKSPACE_SETTINGS,
    is_workspace_admin,
)
from slack_bot.pomodoro import (
    peek_timer,
    resolve_timer_context_label,
    timer_blocks,
)
from slack_bot.todos import (
    MAX_NOTES_LENGTH,
    MAX_PAGE,
    MAX_TITLE_LENGTH,
    SOURCE_HOME,
    SOURCE_LIST,
    STATUS_LABELS,
    VIEW_ALL,
    VIEW_COMPLETED,
    VIEW_FILTERS,
    VIEW_TODAY,
    TimezoneRequiredError,
    list_unavailable_blocks,
    normalize_view_filter,
    ordered_personal_lists,
    todo_blocks,
    view_page,
)

MAX_HOME_BLOCKS = 100
VIEW_TODOS = "todos"
VIEW_HABITS = "habits"
VIEW_TIMER = "timer"
VIEW_ASSIGNED = "assigned"
ACTION_HOME_TODOS = "show_home_todos"
ACTION_HOME_TIMER = "show_home_timer"
ACTION_HOME_ASSIGNED = "show_home_assigned"
MODAL_SETTINGS = "settings_modal"
SETTINGS_TIMEZONE_BLOCK_ID = "timezone_block"
SETTINGS_TIMEZONE_ACTION_ID = "timezone"
SETTINGS_ASSIGNMENT_DM_BLOCK_ID = "assignment_dm_block"
SETTINGS_ASSIGNMENT_DM_ACTION_ID = "assignment_dm"
SETTINGS_DEADLINE_DM_BLOCK_ID = "deadline_dm_block"
SETTINGS_DEADLINE_DM_ACTION_ID = "deadline_dm"
MAX_SETTINGS_METADATA = 3000
SETTINGS_CONTINUATION_ROUTES = ("today", "add", "edit", "remind", "habit")
SETTINGS_TIMEZONE_ERROR = (
    "Use a valid IANA timezone, such as Europe/Ljubljana."
)


def saved_timezone(db: Database, account: ObjectId | None) -> str | None:
    if db is None or not isinstance(account, ObjectId):
        return None
    record = db.user_settings.find_one({"account_id": account}, {"timezone": 1})
    raw = record.get("timezone") if record else None
    return normalize_timezone(raw) if isinstance(raw, str) else None


def saved_assignment_dm(db: Database, account: ObjectId | None) -> bool:
    if db is None or not isinstance(account, ObjectId):
        return True
    record = db.user_settings.find_one(
        {"account_id": account}, {"assignment_dm_enabled": 1}
    )
    return not record or record.get("assignment_dm_enabled") is not False


def saved_deadline_dm(db: Database, account: ObjectId | None) -> bool:
    if db is None or not isinstance(account, ObjectId):
        return False
    record = db.user_settings.find_one(
        {"account_id": account}, {"deadline_dm_enabled": 1}
    )
    return bool(record and record.get("deadline_dm_enabled") is True)


def save_timezone(
    db: Database,
    account: ObjectId,
    raw: str,
) -> str:
    resolved = resolve_timezone(raw if isinstance(raw, str) else "")
    if resolved is None:
        raise ValueError(SETTINGS_TIMEZONE_ERROR)
    now = datetime.now(UTC).isoformat()
    fields = SettingsUpdate(
        account_id=account,
        timezone=resolved,
        updated_at=now,
    ).model_dump(exclude_none=True)
    db.user_settings.find_one_and_update(
        {"account_id": account},
        {"$set": fields, "$setOnInsert": {"created_at": now}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return resolved


def save_personal_settings(
    db: Database,
    account: ObjectId,
    raw_timezone: str,
    assignment_dm_enabled: bool,
    *,
    deadline_dm_enabled: bool | None = None,
) -> str:
    resolved = resolve_timezone(raw_timezone if isinstance(raw_timezone, str) else "")
    if resolved is None:
        raise ValueError(SETTINGS_TIMEZONE_ERROR)
    now = datetime.now(UTC).isoformat()
    fields = SettingsUpdate(
        account_id=account,
        timezone=resolved,
        updated_at=now,
    ).model_dump(exclude_none=True)
    fields["assignment_dm_enabled"] = bool(assignment_dm_enabled)
    if deadline_dm_enabled is not None:
        fields["deadline_dm_enabled"] = bool(deadline_dm_enabled)
    db.user_settings.find_one_and_update(
        {"account_id": account},
        {"$set": fields, "$setOnInsert": {"created_at": now}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return resolved


def settings_modal_view(
    team: str,
    user: str,
    timezone: str | None = None,
    assignment_dm_enabled: bool = True,
    *,
    deadline_dm_enabled: bool = False,
    continuation: dict | None = None,
) -> dict:
    metadata = _settings_modal_metadata(team, user, continuation)
    element = {
        "type": "plain_text_input",
        "action_id": SETTINGS_TIMEZONE_ACTION_ID,
        "min_length": 1,
        "max_length": 100,
        "placeholder": {"type": "plain_text", "text": "Europe/Ljubljana"},
    }
    if timezone:
        element["initial_value"] = timezone
    blocks: list[dict] = []
    if continuation is not None:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        "Save your timezone to return to your unfinished action. "
                        "Your draft will be kept."
                    ),
                },
            }
        )
    blocks.append(
        {
            "type": "input",
            "block_id": SETTINGS_TIMEZONE_BLOCK_ID,
            "label": {"type": "plain_text", "text": "Timezone"},
            "hint": {
                "type": "plain_text",
                "text": "IANA timezone or common alias, such as Europe/Ljubljana.",
            },
            "element": element,
        }
    )
    if continuation is None:
        blocks.append(
            {
                "type": "input",
                "block_id": SETTINGS_ASSIGNMENT_DM_BLOCK_ID,
                "label": {
                    "type": "plain_text",
                    "text": "Assignment notifications",
                },
                "hint": {
                    "type": "plain_text",
                    "text": (
                        "This controls only shared-task assignment DMs. "
                        "Reminders, habits and timers keep their own settings."
                    ),
                },
                "element": {
                    "type": "static_select",
                    "action_id": SETTINGS_ASSIGNMENT_DM_ACTION_ID,
                    "options": [
                        {
                            "text": {
                                "type": "plain_text",
                                "text": "One private DM when assigned",
                            },
                            "value": "enabled",
                        },
                        {
                            "text": {
                                "type": "plain_text",
                                "text": "App Home only",
                            },
                            "value": "muted",
                        },
                    ],
                    "initial_option": {
                        "text": {
                            "type": "plain_text",
                            "text": (
                                "One private DM when assigned"
                                if assignment_dm_enabled
                                else "App Home only"
                            ),
                        },
                        "value": "enabled" if assignment_dm_enabled else "muted",
                    },
                },
            }
        )
        deadline_enabled_label = "One private DM before shared deadlines"
        deadline_disabled_label = "No shared deadline DMs"
        blocks.append(
            {
                "type": "input",
                "block_id": SETTINGS_DEADLINE_DM_BLOCK_ID,
                "label": {
                    "type": "plain_text",
                    "text": "Shared deadline DMs",
                },
                "hint": {
                    "type": "plain_text",
                    "text": (
                        "Separate from assignment DMs and off by default. "
                        "A shared deadline DM is sent only when both this "
                        "setting and the task's alert are on."
                    ),
                },
                "element": {
                    "type": "static_select",
                    "action_id": SETTINGS_DEADLINE_DM_ACTION_ID,
                    "options": [
                        {
                            "text": {
                                "type": "plain_text",
                                "text": deadline_enabled_label,
                            },
                            "value": "enabled",
                        },
                        {
                            "text": {
                                "type": "plain_text",
                                "text": deadline_disabled_label,
                            },
                            "value": "muted",
                        },
                    ],
                    "initial_option": {
                        "text": {
                            "type": "plain_text",
                            "text": (
                                deadline_enabled_label
                                if deadline_dm_enabled
                                else deadline_disabled_label
                            ),
                        },
                        "value": "enabled" if deadline_dm_enabled else "muted",
                    },
                },
            }
        )
    return {
        "type": "modal",
        "callback_id": MODAL_SETTINGS,
        "private_metadata": metadata,
        "title": {
            "type": "plain_text",
            "text": "Set timezone" if continuation is not None else "My settings",
        },
        "submit": {
            "type": "plain_text",
            "text": "Save timezone" if continuation is not None else "Save",
        },
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": blocks,
    }


def _settings_modal_metadata(
    team: str,
    user: str,
    continuation: dict | None,
) -> str:
    if not _valid_settings_identifier(team) or not _valid_settings_identifier(user):
        raise ValueError("Invalid settings identity.")
    payload: dict = {"team": team, "user": user}
    if continuation is not None:
        parsed = _parse_settings_continuation(continuation)
        if parsed is None:
            raise ValueError("Invalid timezone continuation.")
        payload["continuation"] = parsed
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if len(encoded) > MAX_SETTINGS_METADATA:
        raise ValueError("Timezone continuation exceeds Slack metadata limit.")
    return encoded


def _valid_settings_identifier(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 200


def _parse_settings_continuation(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    route = raw.get("route")
    if route not in SETTINGS_CONTINUATION_ROUTES:
        return None
    draft = raw.get("draft")
    if not isinstance(draft, dict):
        return None
    draft_keys = {
        "today": set(),
        "add": {"request_id", "title", "due_date", "due_time", "alert_enabled"},
        "edit": {"title", "body", "status"},
        "remind": {"request_id", "title"},
        "habit": {"request_id", "name", "description", "reminder_time"},
    }[route]
    context_keys = {
        "today": {"page", "list_id"},
        "add": {"list_id", "page"},
        "edit": {
            "task_id",
            "revision",
            "page",
            "source",
            "filter",
            "list_id",
        },
        "remind": {"page", "status_filter"},
        "habit": {"page"},
    }[route]
    if set(raw) - ({"route", "draft"} | context_keys):
        return None
    if set(draft) - draft_keys:
        return None

    normalized_draft: dict = {}
    for key in draft:
        value = draft[key]
        if key in ("title", "name"):
            if (
                not isinstance(value, str)
                or len(value) > MAX_TITLE_LENGTH
                or "\n" in value
                or "\r" in value
            ):
                return None
        elif key in ("body", "description"):
            if not isinstance(value, str) or len(value) > MAX_NOTES_LENGTH:
                return None
        elif key == "request_id":
            if (
                not isinstance(value, str)
                or not value.startswith("slack:")
                or len(value) > 200
            ):
                return None
        elif key == "status":
            if value not in STATUS_LABELS:
                return None
        elif key == "due_date":
            if not isinstance(value, str) or len(value) > 10:
                return None
        elif key == "due_time":
            if not isinstance(value, str) or len(value) > 5:
                return None
        elif key == "reminder_time":
            if not isinstance(value, str) or len(value) > 5:
                return None
            try:
                parsed_reminder = parse_reminder_time(value)
            except ValueError:
                return None
            value = parsed_reminder or ""
        elif key == "alert_enabled":
            if type(value) is not bool:
                return None
        normalized_draft[key] = value

    required_draft = {
        "today": set(),
        "add": {"request_id"},
        "edit": set(),
        "remind": {"request_id"},
        "habit": {"request_id"},
    }[route]
    if not required_draft <= set(normalized_draft):
        return None

    normalized: dict = {"route": route, "draft": normalized_draft}
    if "list_id" in raw:
        value = raw["list_id"]
        if not isinstance(value, str) or not ObjectId.is_valid(value):
            return None
        normalized["list_id"] = value
    if "task_id" in raw:
        value = raw["task_id"]
        if not isinstance(value, str) or not ObjectId.is_valid(value):
            return None
        normalized["task_id"] = value
    if "revision" in raw:
        value = raw["revision"]
        if type(value) is not int or value < 0:
            return None
        normalized["revision"] = value
    if "page" in raw:
        value = raw["page"]
        if type(value) is not int or value < 0 or value > MAX_PAGE:
            return None
        normalized["page"] = value
    if "source" in raw:
        value = raw["source"]
        if value not in (SOURCE_HOME, SOURCE_LIST):
            return None
        normalized["source"] = value
    if "filter" in raw:
        value = raw["filter"]
        if value not in VIEW_FILTERS:
            return None
        normalized["filter"] = value
    if "status_filter" in raw:
        value = raw["status_filter"]
        if (
            not isinstance(value, str)
            or slack_delivery.normalize_reminder_status_filter(value)
            != value
        ):
            return None
        normalized["status_filter"] = value
    if route == "edit" and (
        "task_id" not in normalized or "revision" not in normalized
    ):
        return None
    return normalized


def parse_settings_modal_metadata(raw: object) -> dict | None:
    if (
        not isinstance(raw, str)
        or not raw
        or len(raw) > MAX_SETTINGS_METADATA
    ):
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    team = payload.get("team")
    user = payload.get("user")
    if not _valid_settings_identifier(team) or not _valid_settings_identifier(user):
        return None
    raw_continuation = payload.get("continuation")
    continuation = None
    if raw_continuation is not None:
        continuation = _parse_settings_continuation(raw_continuation)
        if continuation is None:
            return None
    return {
        "team": team,
        "user": user,
        "continuation": continuation,
    }


def submitted_timezone(view: object) -> str:
    if not isinstance(view, dict):
        return ""
    try:
        value = view["state"]["values"][SETTINGS_TIMEZONE_BLOCK_ID][
            SETTINGS_TIMEZONE_ACTION_ID
        ]["value"]
    except (KeyError, TypeError):
        return ""
    return value if isinstance(value, str) else ""


def submitted_assignment_dm(view: object) -> bool:
    if not isinstance(view, dict):
        return True
    try:
        element = view["state"]["values"][SETTINGS_ASSIGNMENT_DM_BLOCK_ID][
            SETTINGS_ASSIGNMENT_DM_ACTION_ID
        ]
    except (KeyError, TypeError):
        return True
    option = element.get("selected_option") if isinstance(element, dict) else None
    value = option.get("value") if isinstance(option, dict) else None
    return value != "muted"


def submitted_deadline_dm_present(view: object) -> bool:
    if not isinstance(view, dict):
        return False
    try:
        values = view["state"]["values"]
    except (KeyError, TypeError):
        return False
    return isinstance(values, dict) and SETTINGS_DEADLINE_DM_BLOCK_ID in values


def submitted_deadline_dm(view: object) -> bool:
    if not isinstance(view, dict):
        return False
    try:
        element = view["state"]["values"][SETTINGS_DEADLINE_DM_BLOCK_ID][
            SETTINGS_DEADLINE_DM_ACTION_ID
        ]
    except (KeyError, TypeError):
        return False
    option = element.get("selected_option") if isinstance(element, dict) else None
    value = option.get("value") if isinstance(option, dict) else None
    return value == "enabled"


def home_navigation_blocks(active: str, *, is_admin: bool = False) -> list[dict]:
    elements = []
    if active != VIEW_TODOS:
        elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Tasks"},
                "action_id": ACTION_HOME_TODOS,
                "style": "primary",
            }
        )
    if active != VIEW_HABITS:
        elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Habits"},
                "action_id": ACTION_SHOW_HABITS,
                "value": "{}",
                "style": "primary",
            }
        )
    if active != VIEW_TIMER:
        elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Timer"},
                "action_id": ACTION_HOME_TIMER,
                "style": "primary",
            }
        )
    if active != VIEW_ASSIGNED:
        elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Assigned to me"},
                "action_id": ACTION_HOME_ASSIGNED,
                "style": "primary",
            }
        )
    if is_admin:
        elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Workspace settings"},
                "action_id": ACTION_WORKSPACE_SETTINGS,
                "value": "{}",
            }
        )
    return [
        {"type": "divider"},
        {"type": "actions", "elements": elements},
    ]


async def publish_home(
    client,
    db: Database,
    team: str,
    user: str,
    page: int = 0,
    view_filter: str = VIEW_ALL,
    *,
    section: str = VIEW_TODOS,
    habit_page: int = 0,
    habit_id: str | None = None,
    assigned_page: int = 0,
    list_id: str | None = None,
) -> None:
    if section == VIEW_HABITS:
        await _publish_habits_home(
            client,
            db,
            team,
            user,
            habit_page=habit_page,
            habit_id=habit_id,
        )
        return
    if section == VIEW_TIMER:
        await _publish_timer_home(client, db, team, user)
        return
    if section == VIEW_ASSIGNED:
        await _publish_assigned_home(
            client, db, team, user, page=assigned_page
        )
        return
    selected = normalize_view_filter(view_filter)
    owner_id = await owner(db, team, user, create=False)
    lists: list[dict] = []
    selected_name = None
    list_missing = False
    timezone_missing = False
    zone = None
    if owner_id is None:
        rows, current_page, has_more = [], 0, False
        timezone_missing = selected in (VIEW_TODAY, VIEW_COMPLETED)
        list_missing = list_id is not None
    else:
        parents = await asyncio.to_thread(personal_lists, db, owner_id)
        lists = ordered_personal_lists(parents.values())
        if list_id is not None:
            try:
                selected_parent = await asyncio.to_thread(
                    owned_list,
                    db,
                    owner_id,
                    list_id,
                )
            except TodoValidationError:
                list_missing = True
            else:
                selected_name = selected_parent.get("name")
        zone = await asyncio.to_thread(saved_timezone, db, owner_id)
        if list_missing:
            rows, current_page, has_more = [], 0, False
        elif selected in (VIEW_TODAY, VIEW_COMPLETED) and zone is None:
            timezone_missing = True
        if timezone_missing:
            rows, current_page, has_more = [], 0, False
        elif not list_missing:
            try:
                rows, current_page, has_more = await asyncio.to_thread(
                    view_page,
                    db,
                    owner_id,
                    selected,
                    page,
                    timezone=zone,
                    list_id=list_id,
                )
            except TimezoneRequiredError:
                rows, current_page, has_more = [], 0, False
                timezone_missing = True
            except TodoValidationError:
                rows, current_page, has_more = [], 0, False
                list_missing = True
    if list_missing:
        blocks = list_unavailable_blocks(
            source=SOURCE_HOME,
            page=0,
            view_filter=selected,
        )
        is_admin = await is_workspace_admin(client, team, user)
        blocks.extend(home_navigation_blocks(VIEW_TODOS, is_admin=is_admin))
        await client.views_publish(
            user_id=user,
            view={"type": "home", "blocks": blocks[:MAX_HOME_BLOCKS]},
        )
        return
    # Slack allows at most 100 Home blocks; each page is bounded well below that.
    blocks = todo_blocks(
        rows,
        source=SOURCE_HOME,
        page=current_page,
        has_more=has_more,
        view_filter=selected,
        timezone_missing=timezone_missing,
        timezone=zone,
        list_id=list_id,
        list_name=selected_name,
        lists=lists,
    )
    if owner_id is not None:
        timer = await asyncio.to_thread(
            peek_timer, db, team, owner_id, timezone=zone
        )
        if timer.get("state") == "empty":
            timer_text = "*Pomodoro:* No active timer."
        else:
            timer_text = (
                f"*Pomodoro:* {str(timer.get('mode') or 'focus').title()} "
                f"is {timer.get('state')} with "
                f"{int(timer.get('remaining_seconds') or 0)} seconds left."
            )
            if timer.get("local_end_at"):
                timer_text += (
                    f" Local end: {timer['local_end_at']} "
                    f"({timer.get('timezone')})."
                )
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": timer_text},
            }
        )
    is_admin = await is_workspace_admin(client, team, user)
    blocks.extend(home_navigation_blocks(VIEW_TODOS, is_admin=is_admin))
    blocks = blocks[:MAX_HOME_BLOCKS]
    await client.views_publish(
        user_id=user,
        view={"type": "home", "blocks": blocks},
    )


async def _publish_habits_home(
    client,
    db: Database,
    team: str,
    user: str,
    *,
    habit_page: int = 0,
    habit_id: str | None = None,
) -> None:
    if db is None:
        owner_id = None
    else:
        owner_id = await owner(db, team, user, create=False)
    habits: list[dict] = []
    current_page = normalize_habit_page(habit_page)
    has_more = False
    detail: dict | None = None
    zone = None
    today = None
    if owner_id is not None:
        if habit_id:
            detail = await asyncio.to_thread(
                get_private_habit, db, owner_id, habit_id
            )
        if detail is None:
            habits, current_page, has_more = await asyncio.to_thread(
                list_private_habits, db, owner_id, current_page
            )
        zone = await asyncio.to_thread(saved_timezone, db, owner_id)
        if zone is not None:
            stamp = slack_delivery.current_utc()
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            today = stamp.astimezone(ZoneInfo(zone)).date()
    if detail is not None:
        blocks = habit_detail_blocks(
            detail,
            team=team,
            user=user,
            page=current_page,
            timezone=zone,
            today=today,
        )
    else:
        blocks = habit_list_blocks(
            habits,
            team=team,
            user=user,
            page=current_page,
            has_more=has_more,
            home=True,
            timezone=zone,
            today=today,
        )
    is_admin = await is_workspace_admin(client, team, user)
    blocks.extend(home_navigation_blocks(VIEW_HABITS, is_admin=is_admin))
    await client.views_publish(
        user_id=user,
        view={"type": "home", "blocks": blocks[:MAX_HOME_BLOCKS]},
    )


async def _publish_timer_home(
    client,
    db: Database,
    team: str,
    user: str,
) -> None:
    owner_id = (
        await owner(db, team, user, create=False)
        if db is not None
        else None
    )
    zone = (
        await asyncio.to_thread(saved_timezone, db, owner_id)
        if db is not None and owner_id is not None
        else None
    )
    timer = (
        await asyncio.to_thread(
            peek_timer, db, team, owner_id, timezone=zone
        )
        if db is not None and owner_id is not None
        else {"state": "empty"}
    )
    context_label = (
        await asyncio.to_thread(
            resolve_timer_context_label,
            db,
            owner_id,
            timer,
        )
        if db is not None and owner_id is not None
        else None
    )
    blocks = timer_blocks(
        timer,
        team=team,
        user=user,
        home=True,
        context_label=context_label,
    )
    is_admin = await is_workspace_admin(client, team, user)
    blocks.extend(home_navigation_blocks(VIEW_TIMER, is_admin=is_admin))
    await client.views_publish(
        user_id=user,
        view={"type": "home", "blocks": blocks[:MAX_HOME_BLOCKS]},
    )


async def _publish_assigned_home(
    client,
    db: Database,
    team: str,
    user: str,
    *,
    page: int = 0,
) -> None:
    from slack_bot.shared import assigned_home_blocks

    blocks = await assigned_home_blocks(client, db, team, user, page=page)
    is_admin = await is_workspace_admin(client, team, user)
    blocks.extend(home_navigation_blocks(VIEW_ASSIGNED, is_admin=is_admin))
    await client.views_publish(
        user_id=user,
        view={"type": "home", "blocks": blocks[:MAX_HOME_BLOCKS]},
    )
