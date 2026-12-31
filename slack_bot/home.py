from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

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
)
from slack_bot.identity import owner
from slack_bot.policy import (
    ACTION_WORKSPACE_SETTINGS,
    is_workspace_admin,
)
from slack_bot.pomodoro import peek_timer, timer_blocks
from slack_bot.todos import (
    SOURCE_HOME,
    VIEW_ALL,
    VIEW_COMPLETED,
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
) -> dict:
    element = {
        "type": "plain_text_input",
        "action_id": SETTINGS_TIMEZONE_ACTION_ID,
        "min_length": 1,
        "max_length": 100,
        "placeholder": {"type": "plain_text", "text": "Europe/Ljubljana"},
    }
    if timezone:
        element["initial_value"] = timezone
    return {
        "type": "modal",
        "callback_id": MODAL_SETTINGS,
        "private_metadata": json.dumps(
            {"team": team, "user": user},
            separators=(",", ":"),
        ),
        "title": {"type": "plain_text", "text": "My settings"},
        "submit": {"type": "plain_text", "text": "Save"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": SETTINGS_TIMEZONE_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Timezone"},
                "hint": {
                    "type": "plain_text",
                    "text": "IANA timezone or common alias, such as Europe/Ljubljana.",
                },
                "element": element,
            },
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
            },
        ],
    }


def parse_settings_modal_metadata(raw: object) -> tuple[str, str] | None:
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
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
    ):
        return None
    return team, user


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
    if owner_id is not None:
        if habit_id:
            detail = await asyncio.to_thread(
                get_private_habit, db, owner_id, habit_id
            )
        if detail is None:
            habits, current_page, has_more = await asyncio.to_thread(
                list_private_habits, db, owner_id, current_page
            )
    if detail is not None:
        zone = await asyncio.to_thread(saved_timezone, db, owner_id)
        blocks = habit_detail_blocks(
            detail,
            team=team,
            user=user,
            page=current_page,
            timezone=zone,
        )
    else:
        blocks = habit_list_blocks(
            habits,
            team=team,
            user=user,
            page=current_page,
            has_more=has_more,
            home=True,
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
    blocks = timer_blocks(timer, team=team, user=user, home=True)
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
