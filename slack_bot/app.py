from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import date
from difflib import get_close_matches
from uuid import uuid4
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo import MongoClient
from pymongo.database import Database
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.webhook.async_client import AsyncWebhookClient

from config.logger import build_console_handler, parse_log_level
from config.mongo_env import DEFAULT_MONGO_DB
from config.slack_env import SlackConfigError, SlackSettings, load_settings
from services.todo_deadlines import parse_deadline
from services.todo_lists import owned_list
from services.timezone_settings import normalize_timezone, resolve_timezone
from services.todo_service import (
    TodoValidationError,
    ensure_mcp_indexes,
    personal_lists,
)
from slack_bot import delivery as slack_delivery
from slack_bot.buttons import button as _button
from slack_bot.delivery import (
    REQUEST_TIMEOUT_SECONDS,
    SlackReminderError,
    delivery_loop,
    ensure_delivery_indexes,
)
from slack_bot.home import (
    ACTION_HOME_ASSIGNED,
    ACTION_HOME_TODOS,
    ACTION_HOME_TIMER,
    MODAL_SETTINGS,
    SETTINGS_TIMEZONE_BLOCK_ID,
    SETTINGS_TIMEZONE_ERROR,
    parse_settings_modal_metadata,
    publish_home,
    save_personal_settings,
    save_timezone,
    saved_assignment_dm,
    saved_deadline_dm,
    saved_timezone,
    settings_modal_view,
    submitted_assignment_dm,
    submitted_deadline_dm,
    submitted_deadline_dm_present,
    submitted_timezone,
    VIEW_ASSIGNED,
    VIEW_HABITS,
    VIEW_TIMER,
    VIEW_TODOS,
)
from slack_bot.habits import (
    ACTION_ADD_HABIT,
    ACTION_BACK_TO_HABITS,
    ACTION_DELETE_HABIT,
    ACTION_EDIT_HABIT,
    ACTION_MARK_HABIT,
    ACTION_NEXT_HABIT_PAGE,
    ACTION_PREV_HABIT_PAGE,
    ACTION_PREV_DATE_HABIT,
    ACTION_SHOW_HABIT,
    ACTION_SHOW_HABITS,
    DESCRIPTION_BLOCK_ID,
    DESCRIPTION_ERROR,
    MODAL_CREATE_HABIT,
    MODAL_DELETE_HABIT,
    MODAL_EDIT_HABIT,
    MODAL_PREVIOUS_HABIT,
    NAME_ERROR,
    NAME_BLOCK_ID,
    PREV_DATE_BLOCK_ID,
    PREV_MODE_BLOCK_ID,
    REMINDER_BLOCK_ID,
    REMINDER_TIME_ERROR,
    SlackHabitError,
    TIMEZONE_REQUIRED_MESSAGE as HABIT_TIMEZONE_REQUIRED_MESSAGE,
    create as create_habit,
    create_habit_modal_view,
    delete_habit,
    delete_habit_modal_view,
    edit_habit_modal_view,
    get_habit,
    ensure_habit_indexes,
    habit_action_value,
    habit_checkin_blocks,
    habit_detail_blocks,
    habit_list_blocks,
    list_habits,
    mark as mark_habit,
    parse_habit_action,
    parse_mark_action,
    parse_modal_metadata as parse_habit_modal_metadata,
    parse_reminder_time,
    previous_habit_modal_view,
    saved_timezone as habit_saved_timezone,
    submitted_habit_fields,
    submitted_previous_fields,
    submitted_reminder_time,
    update_habit,
)
from slack_bot.identity import owner, verified_slack_identity
from slack_bot.notifications import (
    ACTION_HABIT_DM_COMPLETE,
    ACTION_HABIT_DM_SKIP,
    ACTION_OPEN_NOTIFICATION,
    parse_notification_action,
)
from slack_bot.policy import (
    ACTION_WORKSPACE_SETTINGS,
    ASSIGNMENT_MODES,
    CHANNEL_CHOICE_ERROR,
    CHANNELS_BLOCK_ID,
    DELIVERY_MODES,
    MODAL_WORKSPACE_SETTINGS,
    SHARING_MODES,
    SHARING_BLOCK_ID,
    PolicyError,
    PolicyRevisionError,
    WORKSPACE_ERROR,
    can_share,
    eligible_members,
    is_workspace_admin,
    load_policy,
    parse_workspace_modal_metadata,
    save_policy,
    submitted_workspace_settings,
    visible_channels,
    workspace_settings_modal_view,
)
from slack_bot.reminders import (
    ACTION_BACK_TO_REMINDERS,
    ACTION_DELETE_REMINDER,
    ACTION_DUPLICATE_REMINDER,
    ACTION_EDIT_REMINDER,
    ACTION_FILTER_ACTIVE_REMINDERS,
    ACTION_FILTER_ALL_REMINDERS,
    ACTION_FILTER_FINISHED_REMINDERS,
    ACTION_FILTER_PAUSED_REMINDERS,
    ACTION_NEW_REMINDER,
    ACTION_NEXT_REMINDER_PAGE,
    ACTION_PAUSE_REMINDER,
    ACTION_PAUSE_UNTIL_REMINDER,
    ACTION_PREV_REMINDER_PAGE,
    ACTION_PREVIEW_REMINDER,
    ACTION_RESUME_REMINDER,
    ACTION_SHOW_REMINDER,
    MODAL_CREATE_REMINDER,
    MODAL_DELETE_REMINDER,
    MODAL_EDIT_REMINDER,
    MODAL_PAUSE_REMINDER,
    MODE_ACTION_ID,
    PAUSE_DATE_BLOCK_ID,
    SCHEDULE_MODES,
    SHORTCUT_CREATE_REMINDER,
    SHORTCUT_NEW_REMINDER,
    STALE_REMINDER_ERROR,
    TITLE_BLOCK_ID as REMINDER_TITLE_BLOCK_ID,
    TIMEZONE_REQUIRED_MESSAGE as REMINDER_TIMEZONE_REQUIRED_MESSAGE,
    create_reminder_modal_view,
    delete_reminder_modal_view,
    detail_reminder_page,
    edit_reminder_modal_view,
    list_reminder_page,
    parse_create_modal_metadata,
    parse_page_action,
    parse_reminder_action,
    parse_reminder_modal_metadata,
    pause_until_modal_view,
    rebuild_reminder_modal_view,
    reminder_detail_modal_view,
    reminder_details_blocks,
    reminder_form_values,
    reminder_metadata_draft,
    reminder_preview_text,
    reminders_list_blocks,
    submitted_pause_fields,
    submitted_reminder_fields,
    validate_pause_fields,
    validate_reminder_fields,
)
from slack_bot.shared import (
    ACTION_SHARED_ASSIGN,
    ACTION_SHARED_CLEAR,
    ACTION_SHARED_COMPLETE,
    ACTION_SHARED_CREATE,
    ACTION_SHARED_DELETE,
    ACTION_SHARED_DELETE_TASK,
    ACTION_SHARED_EDIT,
    ACTION_SHARED_NEXT,
    ACTION_SHARED_NEW_TASK,
    ACTION_SHARED_OPEN,
    ACTION_SHARED_PREV,
    ACTION_SHARED_RENAME,
    ACTION_SHARED_REOPEN,
    ACTION_SHARED_SEARCH,
    ACTION_SHARED_START,
    ACTION_SHARED_TODO,
    ASSIGN_BLOCK_ID,
    CAPTURE_ASSIGNEE_BLOCK_ID,
    CAPTURE_NOTES_BLOCK_ID,
    CAPTURE_TITLE_BLOCK_ID,
    CARD_MISSING_MESSAGE,
    DESTINATION_BLOCK_ID,
    DENIED_MESSAGE as SHARED_DENIED_MESSAGE,
    MODAL_SHARED_ASSIGN,
    MODAL_SHARED_CAPTURE,
    MODAL_SHARED_CONFIRM,
    MODAL_SHARED_CREATE,
    MODAL_SHARED_DELETE_TASK,
    MODAL_SHARED_EDIT,
    MODAL_SHARED_RENAME,
    MODAL_SHARED_SEARCH,
    SEARCH_BLOCK_ID,
    SHORTCUT_ADD_SHARED_TODO,
    STALE_MESSAGE as SHARED_STALE_MESSAGE,
    SharedDenied,
    SharedError,
    SharedNotFound,
    SharedStale,
    all_shared_lists,
    assign,
    assignment_modal_view,
    authorize_shared,
    capture_shared_task,
    capture_task_modal_view,
    confirm_shared_list_modal_view,
    create_shared_list,
    create_shared_list_modal_view,
    delete_shared_task,
    delete_shared_task_modal_view,
    edit_shared_task,
    edit_shared_task_modal_view,
    ensure_shared_indexes,
    get_shared_task,
    load_shared_task,
    parse_shared_action,
    parse_shared_assign_metadata,
    parse_shared_capture_metadata,
    parse_shared_confirm_metadata,
    parse_shared_list_modal_metadata,
    parse_shared_rename_metadata,
    parse_shared_search_metadata,
    parse_shared_task_action,
    parse_shared_task_metadata,
    refresh_shared_task_card,
    remove_shared_list,
    rename_shared_list,
    rename_shared_list_modal_view,
    search_modal_view,
    search_results_modal_view,
    search_shared_tasks,
    set_shared_task_status,
    shared_list_blocks_for_user,
    shared_list_summary,
    shared_task_card_blocks,
    submitted_assignee,
    submitted_capture_assignee,
    submitted_capture_fields,
    submitted_list_name as submitted_shared_list_name,
    submitted_shared_deadline_controls_present,
    submitted_shared_deadline_fields,
    submitted_search_text,
    submitted_task_fields,
    validate_shared_deadline_fields,
)
from slack_bot.pomodoro import (
    ACTION_AUTO_CYCLE_TIMER,
    ACTION_EXTEND_TIMER,
    ACTION_NEXT_PHASE_TIMER,
    ACTION_PAUSE_TIMER,
    ACTION_RESTART_TIMER,
    ACTION_RETURN_TO_TASK_TIMER,
    ACTION_RESUME_TIMER,
    ACTION_START_TIMER,
    ACTION_STOP_TIMER,
    ACTION_TIMER_REFRESH,
    CYCLE_BLOCK_ID,
    FOCUS_MINUTES_ACTION_ID,
    BREAK_MINUTES_ACTION_ID,
    LABEL_BLOCK_ID,
    MAX_LABEL_LENGTH,
    MODAL_CONFIGURE_CYCLE,
    MODAL_START_LABEL_TIMER,
    SHORTCUT_START_POMODORO,
    SlackPomodoroError,
    TIMER_ERROR,
    apply_auto_cycle,
    apply_transition,
    cycle_modal_view,
    ensure_pomodoro_indexes,
    get_timer,
    normalize_context_label,
    parse_label_timer_metadata,
    parse_timer_action,
    parse_timer_metadata,
    peek_timer,
    resolve_timer_context_label,
    start_label_modal_view,
    start as start_pomodoro,
    start_next_phase,
    submitted_label,
    submitted_cycle_fields,
    timer_blocks,
)
from slack_bot.lists import (
    ACTION_ADD_TO_LIST,
    ACTION_CLEAR_LIST,
    ACTION_CREATE_LIST,
    ACTION_DELETE_LIST,
    ACTION_NEXT_LIST_PAGE,
    ACTION_OPEN_LIST,
    ACTION_PREV_LIST_PAGE,
    ACTION_RENAME_LIST,
    LIST_NAME_BLOCK_ID,
    LIST_NAME_ERROR,
    LIST_NOT_FOUND_ERROR,
    MODAL_CONFIRM_LIST,
    MODAL_CREATE_LIST,
    MODAL_MOVE_TODO,
    MODAL_RENAME_LIST,
    confirmation_modal_view,
    confirmation_target,
    confirm_list_removal,
    create_list_modal_view,
    create_personal_list,
    is_valid_list_name,
    list_blocks_for,
    list_error_message,
    move_personal_task,
    move_task_and_destinations,
    move_todo_modal_view,
    parse_confirm_list_metadata,
    parse_create_list_metadata,
    parse_list_action_value,
    parse_list_page_action,
    parse_rename_list_metadata,
    rename_list_modal_view,
    rename_list_target,
    rename_personal_list,
    submitted_list_name,
    submitted_move_destination,
)
from slack_bot.todos import (
    ACTION_COMPLETE_TODO,
    ACTION_DELETE_TODO,
    ACTION_EDIT_TODO,
    ACTION_FILTER_ALL,
    ACTION_FILTER_COMPLETED,
    ACTION_FILTER_HISTORY,
    ACTION_FILTER_LIST,
    ACTION_FILTER_OVERDUE,
    ACTION_FILTER_TODAY,
    ACTION_NEXT_PAGE,
    ACTION_PREV_PAGE,
    ACTION_REOPEN_TODO,
    ACTION_TASK_FOCUS,
    ACTION_MOVE_TODO,
    ACTION_OPEN_TIMEZONE_SETUP,
    DATE_ONLY_ALERT_ERROR,
    DUE_DATE_BLOCK_ID,
    DUE_ALERT_BLOCK_ID,
    EDIT_TITLE_BLOCK_ID,
    LIST_ACTION_ID,
    LIST_BLOCK_ID,
    LIST_UNAVAILABLE_MESSAGE,
    MODAL_ADD_TODO,
    MODAL_DELETE_TODO,
    MODAL_EDIT_TODO,
    SHORTCUT_ADD_TODO,
    SHORTCUT_NEW_PERSONAL_TASK,
    SOURCE_HOME,
    SOURCE_LIST,
    STALE_TASK_ERROR,
    SLACK_ALERT_DUE_ERROR,
    TIMEZONE_REQUIRED_MESSAGE,
    TITLE_BLOCK_ID,
    TITLE_ERROR,
    VIEW_ALL,
    VIEW_COMPLETED,
    VIEW_HISTORY,
    VIEW_OVERDUE,
    VIEW_TODAY,
    TimezoneRequiredError,
    add_modal_view,
    capture,
    complete_personal,
    delete_modal_view,
    delete_personal_task,
    edit_modal_view,
    edit_personal_task,
    escape_slack_text,
    filter_list_options,
    is_valid_title,
    list_unavailable_blocks,
    normalize_view_filter,
    ordered_personal_lists,
    owned_task,
    parse_filter_action_context,
    parse_list_filter_block_id,
    parse_modal_metadata,
    parse_page_navigation_context,
    parse_task_action_context,
    parse_task_modal_metadata,
    personal_list_options,
    reopen_personal,
    return_to_task_modal_view,
    submitted_list_id,
    submitted_edit_fields,
    submitted_due_alert_enabled,
    submitted_due_controls_present,
    submitted_due_fields,
    submitted_modal_title,
    todo_blocks,
    validate_edit_fields,
    view_page,
)

logger = logging.getLogger(__name__)

MAX_MESSAGE_BLOCKS = 50
CONTINUATION_TOO_LARGE_MESSAGE = (
    "Your draft is too large to carry through timezone setup. Nothing was "
    "changed. Shorten it, then choose Set timezone again."
)

HELP_TEXT = (
    "Productivity Bot help: /pbot, /pbot help, /pbot add [title], /pbot list, "
    "/pbot lists, /pbot today, /pbot remind [text], /pbot reminders, "
    "/pbot habits, /pbot focus [minutes], /pbot break [minutes], "
    "/pbot timer, /pbot shared, /pbot shared add [title], or /pbot settings. "
    "Global shortcuts: New personal task and New reminder. "
    "Message shortcuts: Add to Personal Todo, Add to Todo, Create Reminder, "
    "and Start Pomodoro. "
    "Set your timezone, assignment notifications, and shared deadline DMs "
    "with /pbot settings. "
    "Personal tasks, lists, reminders, habits, timers, and due alerts stay "
    "private; shared tasks belong to the current channel's shared lists. "
    "Tasks can be due on a date without a time; date-only deadlines have "
    "no exact-time DM alert. "
    "Examples: /pbot add Email Sam about Friday, /pbot add, /pbot list "
    "(then choose Completed history), /pbot today, /pbot shared, "
    "/pbot shared add Review proposal (then choose an existing channel list), "
    "or /pbot settings. Open App Home for your private dashboard."
)


def configure_logging(console_log_level: str = "INFO") -> None:
    level = parse_log_level(console_log_level, "INFO")
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)
    root_logger.addHandler(build_console_handler(level))
    # Slack SDK logs can include request payloads and response URLs.
    for name in ("slack_bolt", "slack_sdk"):
        sdk_logger = logging.getLogger(name)
        sdk_logger.handlers = [logging.NullHandler()]
        sdk_logger.propagate = False
    noisy_library_level = max(level, logging.WARNING)
    for name in ("aiohttp", "pymongo"):
        logging.getLogger(name).setLevel(noisy_library_level)


def split_command(text: str) -> tuple[str, str]:
    stripped = text.strip()
    if not stripped:
        return "help", ""
    parts = stripped.split(None, 1)
    route = parts[0].lower()
    title = parts[1].strip() if len(parts) > 1 else ""
    if route == "shared" and title:
        shared_parts = title.split(None, 1)
        if shared_parts[0].lower() == "add":
            shared_title = (
                shared_parts[1].strip() if len(shared_parts) > 1 else ""
            )
            return "shared add", shared_title
    return route, title


SUPPORTED_COMMANDS = (
    "add",
    "list",
    "lists",
    "today",
    "remind",
    "reminders",
    "habits",
    "focus",
    "break",
    "timer",
    "shared",
    "settings",
    "help",
)


def _unknown_command_feedback(raw: object) -> tuple[str, str | None]:
    bounded = str(raw or "").strip()[:200]
    if bounded.lower().startswith("shared "):
        suffix = bounded[7:].split(None, 1)[0][:100]
        matches = get_close_matches(
            suffix.lower(),
            ["add"],
            n=1,
            cutoff=0.75,
        )
        return (
            escape_slack_text("shared ..."),
            "shared add" if matches else None,
        )
    token = (bounded.split(None, 1)[0] if bounded else "")[:100]
    candidates = [
        command for command in SUPPORTED_COMMANDS if command != token.lower()
    ]
    matches = get_close_matches(
        token.lower(),
        candidates,
        n=1,
        cutoff=0.75,
    )
    return (
        escape_slack_text(token.replace("`", "'")),
        matches[0] if matches else None,
    )


def _unknown_command_message(raw: object) -> str:
    safe_route, suggestion = _unknown_command_feedback(raw)
    message = (
        f"Unknown command `/pbot {safe_route}` was not recognized. "
        "Nothing was changed."
    )
    if suggestion:
        message += f" Did you mean `/pbot {suggestion}`?"
    return message


def _help_blocks(*, unknown_route: str | None = None) -> list[dict]:
    blocks = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Productivity Bot help"},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "Commands:\n"
                    "- `/pbot` - Show this help.\n"
                    "- `/pbot help` - Show this help.\n"
                    "- `/pbot add [title]` - Add a personal task; omit the title to open a form.\n"
                    "- `/pbot list` - Open your private personal-task list.\n"
                    "- `/pbot lists` - Browse, create, rename, clear, or delete your personal lists.\n"
                    "- `/pbot today` - Show tasks due today in your saved timezone.\n"
                    "- `/pbot remind [text]` - Schedule a private one-time or repeating reminder.\n"
                    "- `/pbot reminders` - Show, edit, pause, resume, duplicate, or delete reminders.\n"
                    "- `/pbot habits` - Manage private habits and daily check-ins.\n"
                    "- `/pbot focus [minutes]` - Start a private focus timer (default 30).\n"
                    "- `/pbot break [minutes]` - Start a private break timer (default 5).\n"
                    "- `/pbot timer` - Show your private Pomodoro timer card.\n"
                    "- `/pbot shared` - Browse shared lists in the current channel when sharing is allowed.\n"
                    "- `/pbot shared add [title]` - Open a shared task form with an optional title; choose an existing shared list in the current channel.\n"
                    "- `/pbot settings` - Set your timezone, assignment notifications, and shared deadline DMs.\n"
                    "Global shortcuts: **New personal task** and **New reminder**.\n"
                    "Message shortcuts: **Add to Personal Todo**, **Add to Todo**, **Create Reminder**, and **Start Pomodoro**.\n"
                    "Open the App Home tab for your private dashboard."
                ),
            },
        },
    ]
    if unknown_route:
        blocks.insert(
            1,
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": _unknown_command_message(unknown_route),
                },
            },
        )
    blocks.append(
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "Destinations:\n"
                    "- *Private:* personal tasks, personal lists, reminders, "
                    "habits, focus/break timers, and due alerts stay in your "
                    "private App Home or direct messages.\n"
                    "- *Shared:* `/pbot shared`, `/pbot shared add`, and "
                    "*Add to Todo* use the current channel's shared lists "
                    "when sharing is allowed; you choose an existing list in "
                    "the form.\n"
                    "Due dates: tasks and shared deadlines can be date-only "
                    "(no exact-time DM alert) or include an optional due time."
                ),
            },
        }
    )
    blocks.append(
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "Examples:\n"
                    "- `/pbot add Email Sam about Friday`\n"
                    "- `/pbot add` - choose a list and optional due date; "
                    "the due time is optional and date-only deadlines have "
                    "no exact-time DM alert.\n"
                    "- `/pbot list` - filter by list or choose *Completed history*.\n"
                    "- `/pbot today` - see private tasks due today; use "
                    "*Overdue* or open App Home's *Assigned to me* for more.\n"
                    "- `/pbot shared` - browse shared lists in this channel.\n"
                    "- `/pbot shared add Review proposal` - open the shared "
                    "task form, then choose an existing shared list in this "
                    "channel."
                ),
            },
        }
    )
    return blocks


def _unknown_command_payload(raw: object) -> dict:
    message = _unknown_command_message(raw)
    return {
        "response_type": "ephemeral",
        "text": f"{message}\n\n{HELP_TEXT}",
        "blocks": _help_blocks(unknown_route=str(raw or "")),
    }


def _slack_request_id(team: str, user: str, trigger_id: object) -> str | None:
    trigger = _trigger_id({"trigger_id": trigger_id})
    if trigger is None:
        return None
    seed = f"{team}:{user}:{trigger}".encode()
    return f"slack:{hashlib.sha256(seed).hexdigest()}"


def _timer_action_request_id(
    team: str,
    user: str,
    body: object,
) -> str:
    trigger_id = _trigger_id(body)
    request_id = _slack_request_id(team, user, trigger_id)
    return request_id or f"slack:{uuid4().hex}"


def _trigger_id(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    trigger = payload.get("trigger_id")
    if not isinstance(trigger, str) or not trigger.strip():
        return None
    return trigger.strip()


async def _respond_private(respond, **payload) -> None:
    if respond is None:
        return
    try:
        await respond(**payload)
    except ValueError:
        # A view-originated action may have no response_url; Home is refreshed separately.
        pass


def _settings_continuation_view(
    team: str,
    user: str,
    continuation: dict,
) -> dict | None:
    try:
        return settings_modal_view(
            team,
            user,
            continuation=continuation,
        )
    except ValueError:
        return None


def _settings_loading_view() -> dict:
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "Setting up"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "Saving your timezone and restoring your draft...",
                },
            }
        ],
    }


def _settings_unavailable_view(title: str, message: str) -> dict:
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": title},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": message},
            }
        ],
    }


def _settings_recovery_view() -> dict:
    return _settings_unavailable_view(
        "Settings unavailable",
        (
            "This settings form could not be restored. Nothing was changed. "
            "Try `/pbot add` or `/pbot remind` again, or reopen `/pbot settings`."
        ),
    )


async def _notify_settings_continuation_issue(
    client,
    user: str,
    respond,
    text: str = CONTINUATION_TOO_LARGE_MESSAGE,
) -> None:
    if respond is not None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text=text,
        )
        return
    if client is None:
        return
    try:
        await client.chat_postMessage(channel=user, text=text)
    except Exception:
        pass


def _modal_timezone_continuation(
    view: object,
    team: str,
    user: str,
) -> dict | None:
    if not isinstance(view, dict):
        return None
    state = view.get("state")
    if not isinstance(state, dict) or not isinstance(state.get("values"), dict):
        return None
    callback_id = view.get("callback_id")
    raw_metadata = view.get("private_metadata")
    if callback_id == MODAL_ADD_TODO:
        metadata = parse_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            return None
        valid_list, list_id = submitted_list_id(view)
        if not valid_list:
            return None
        due_date, due_time = submitted_due_fields(view)
        continuation: dict = {
            "route": "add",
            "draft": {
                "request_id": metadata["request_id"],
                "title": submitted_modal_title(view),
                "due_date": due_date,
                "due_time": due_time,
                "alert_enabled": submitted_due_alert_enabled(view),
            },
            "page": metadata.get("page", 0),
        }
        if list_id is not None:
            continuation["list_id"] = list_id
        return continuation
    if callback_id == MODAL_EDIT_TODO:
        metadata = parse_task_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            return None
        fields = submitted_edit_fields(view)
        draft = {
            "title": fields["title"],
            "body": fields["body"] or "",
        }
        if fields["status"]:
            draft["status"] = fields["status"]
        continuation = {
            "route": "edit",
            "draft": draft,
            "task_id": metadata["task"],
            "revision": metadata["revision"],
            "page": metadata["page"],
            "source": metadata["source"],
            "filter": metadata["filter"],
        }
        if metadata.get("list_id") is not None:
            continuation["list_id"] = metadata["list_id"]
        return continuation
    return None


def _timezone_action_continuation(raw: object) -> dict:
    default = {"route": "today", "draft": {}}
    if not isinstance(raw, str) or not raw:
        return default
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return default
    if not isinstance(payload, dict) or payload.get("route") != "today":
        return default
    candidate = {"route": "today", "draft": {}}
    if "page" in payload:
        candidate["page"] = payload["page"]
    if "list_id" in payload:
        candidate["list_id"] = payload["list_id"]
    return candidate


async def _build_settings_continuation_target(
    client,
    db: Database,
    team: str,
    user: str,
    timezone: str,
    continuation: dict,
) -> dict | None:
    route = continuation["route"]
    draft = continuation["draft"]
    if route == "today":
        if client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                page=continuation.get("page", 0),
                view_filter=VIEW_TODAY,
                list_id=continuation.get("list_id"),
            )
        return None
    if route == "add":
        account_owner = await owner(db, team, user, create=False)
        list_id = continuation.get("list_id")
        valid_list, _selected = await _resolve_owned_list(
            db,
            account_owner,
            list_id,
        )
        if not valid_list:
            return _settings_unavailable_view(
                "List unavailable",
                (
                    "Your timezone was saved, but the selected list is "
                    "unavailable. No task was created. Reopen the task form "
                    "from an available list."
                ),
            )
        lists = await _personal_lists_for(db, account_owner)
        return add_modal_view(
            team,
            user,
            draft["request_id"],
            timezone=timezone,
            lists=lists,
            selected_list_id=list_id,
            draft=draft,
            page=continuation.get("page", 0),
        )
    if route == "edit":
        account_owner = await owner(db, team, user, create=False)
        list_id = continuation.get("list_id")
        valid_list, _selected = await _resolve_owned_list(
            db,
            account_owner,
            list_id,
        )
        if not valid_list:
            return _settings_unavailable_view(
                "List unavailable",
                (
                    "Your timezone was saved, but the selected list is "
                    "unavailable. No task changes were made. Reopen the task "
                    "from an available list."
                ),
            )
        row = None
        if account_owner is not None:
            row = await asyncio.to_thread(
                owned_task,
                db,
                account_owner,
                continuation["task_id"],
                continuation["revision"],
            )
        if row is None:
            return _settings_unavailable_view(
                "Task unavailable",
                (
                    "Your timezone was saved, but this task changed or is "
                    "unavailable. No task changes were made. Close this form "
                    "and reopen the task from your list."
                ),
            )
        item, _parent = row
        return edit_modal_view(
            team,
            user,
            item,
            revision=continuation["revision"],
            page=continuation.get("page", 0),
            source=continuation.get("source", SOURCE_HOME),
            view_filter=continuation.get("filter", VIEW_ALL),
            timezone=timezone,
            list_id=list_id,
            draft=draft,
        )
    if route == "remind":
        return create_reminder_modal_view(
            team,
            user,
            draft["request_id"],
            timezone,
            title=draft.get("title", ""),
            page=continuation.get("page", 0),
            status_filter=continuation.get("status_filter", "all"),
        )
    if route == "habit":
        return create_habit_modal_view(
            team,
            user,
            draft["request_id"],
            continuation.get("page", 0),
            name=draft.get("name", ""),
            description=draft.get("description", ""),
            reminder_time=draft.get("reminder_time", ""),
            timezone=timezone,
        )
    return _settings_unavailable_view(
        "Setup unavailable",
        "This unfinished action is no longer available.",
    )


def _interaction_response_url(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    container = body.get("container")
    if isinstance(container, dict) and container.get("type") == "view":
        return None
    response_url = body.get("response_url")
    if (
        not isinstance(response_url, str)
        or not response_url
        or len(response_url) > 2000
    ):
        return None
    return response_url


def _with_response_url(view: dict, body: object) -> dict:
    response_url = _interaction_response_url(body)
    if response_url is None:
        return view
    try:
        metadata = json.loads(view.get("private_metadata", "{}"))
    except (TypeError, ValueError):
        return view
    if not isinstance(metadata, dict):
        return view
    updated = dict(view)
    encoded = json.dumps(
        {**metadata, "response_url": response_url},
        separators=(",", ":"),
        sort_keys=True,
    )
    if len(encoded) > 3000:
        return view
    updated["private_metadata"] = encoded
    return updated


async def _open_view(client, trigger_id: str, view: dict, body: object) -> None:
    await client.views_open(
        trigger_id=trigger_id,
        view=_with_response_url(view, body),
    )


def _view_response_url(view: object) -> str | None:
    if not isinstance(view, dict):
        return None
    raw = view.get("private_metadata")
    if not isinstance(raw, str) or not raw or len(raw) > 3000:
        return None
    try:
        metadata = json.loads(raw)
    except (TypeError, ValueError):
        return None
    response_url = (
        metadata.get("response_url") if isinstance(metadata, dict) else None
    )
    if (
        not isinstance(response_url, str)
        or not response_url
        or len(response_url) > 2000
    ):
        return None
    return response_url


def _modal_responder(view: object):
    response_url = _view_response_url(view)
    if response_url is None:
        return None

    async def respond(**payload) -> None:
        try:
            await AsyncWebhookClient(url=response_url, timeout=5).send_dict(payload)
        except Exception as exc:
            logger.warning(
                "Slack original message refresh failed category=%s",
                type(exc).__name__,
            )

    return respond


async def _notify_private(client, user: str, text: str) -> None:
    if client is None:
        return
    try:
        await client.chat_postMessage(
            channel=user,
            text=text,
            unfurl_links=False,
            unfurl_media=False,
        )
    except Exception:
        pass


async def _shared_capture_assignees(
    client,
    team: str,
    channel: str,
    user: str,
    policy: dict,
) -> list[str]:
    members = await eligible_members(client, team, channel, user, policy)
    eligible = [member for member in members if isinstance(member, str) and member]
    if policy.get("assignment_mode") == "self":
        return [user] if user in eligible else []
    return list(dict.fromkeys(eligible))


async def _shared_capture_lookup(
    client,
    db: Database,
    team: str,
    channel: str,
    user: str,
) -> tuple[dict, list[dict]]:
    policy = await authorize_shared(client, db, team, channel, user)
    lists = await asyncio.to_thread(all_shared_lists, db, team, channel)
    return policy, lists


async def _shared_capture_view(
    client,
    db: Database,
    team: str,
    user: str,
    channel: str,
    request_id: str,
    *,
    policy: dict,
    lists: list[dict],
    source_ts: str | None,
    title: str,
    body: str | None = None,
    selected_list_id: str | None = None,
    require_selection: bool = False,
    page: int | None = None,
) -> dict:
    assignees = await _shared_capture_assignees(
        client, team, channel, user, policy
    )
    account_owner = await owner(db, team, user, create=False)
    timezone = await _timezone_for(db, account_owner)
    return capture_task_modal_view(
        team,
        user,
        channel,
        request_id,
        source_ts,
        title,
        body,
        lists,
        selected_list_id=selected_list_id,
        assignees=assignees,
        timezone=timezone,
        require_selection=require_selection,
        page=page,
    )


async def _send_shared_lists(
    client,
    db: Database | None,
    team: str,
    user: str,
    channel: str,
    page: int,
    respond,
    *,
    replace: bool = False,
) -> None:
    if db is None or client is None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text="Shared lists are unavailable right now.",
        )
        return
    try:
        blocks, _ = await shared_list_blocks_for_user(
            client, db, team, channel, user, page
        )
    except SharedDenied:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text=SHARED_DENIED_MESSAGE,
        )
        return
    except SharedError:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text="Shared lists changed. Try `/pbot shared` again.",
        )
        return
    payload = {
        "response_type": "ephemeral",
        "text": "Shared lists in this channel.",
        "blocks": blocks[:MAX_MESSAGE_BLOCKS],
    }
    if replace:
        payload["replace_original"] = True
    await _respond_private(respond, **payload)


def _shared_page_value(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 2000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    page = payload.get("page", 0)
    if type(page) is not int or page < 0:
        return None
    source = payload.get("source")
    if source == "home":
        return {"page": page, "source": "home"}
    channel = payload.get("channel")
    if not isinstance(channel, str) or not channel:
        return None
    return {"page": page, "channel": channel, "source": "list"}


def _body_channel(body: object) -> str | None:
    if not isinstance(body, dict):
        return None
    channel = body.get("channel")
    if isinstance(channel, dict) and isinstance(channel.get("id"), str):
        return channel["id"]
    return None


def _response_view_id(response: object) -> str | None:
    data = getattr(response, "data", response)
    if not isinstance(data, dict):
        return None
    view = data.get("view")
    if isinstance(view, dict) and isinstance(view.get("id"), str):
        return view["id"]
    return None


def _action_channel(payload: dict, body: object, *, card: bool) -> str | None:
    payload_channel = payload.get("channel")
    if not isinstance(payload_channel, str) or not payload_channel:
        return None
    body_channel = _body_channel(body)
    if card:
        return body_channel if body_channel == payload_channel else None
    if body_channel is not None and body_channel != payload_channel:
        return None
    return payload_channel


def _shared_recovery_blocks(channel: str) -> list[dict]:
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": CARD_MISSING_MESSAGE},
        },
        {
            "type": "actions",
            "elements": [
                _button(
                    "Open shared lists",
                    ACTION_SHARED_OPEN,
                    json.dumps(
                        {"channel": channel, "page": 0},
                        separators=(",", ":"),
                    ),
                )
            ],
        },
    ]


async def _send_shared_recovery(
    respond,
    channel: str | None,
) -> None:
    if not channel:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text=CARD_MISSING_MESSAGE,
        )
        return
    await _respond_private(
        respond,
        response_type="ephemeral",
        text=CARD_MISSING_MESSAGE,
        blocks=_shared_recovery_blocks(channel),
    )


async def _finish_shared_modal_result(
    client,
    db: Database | None,
    team: str,
    user: str,
    source: str,
    result: dict | None,
) -> None:
    if result and result.get("card_missing"):
        await _notify_private(client, user, CARD_MISSING_MESSAGE)
    if source == "home" and client is not None and db is not None:
        await publish_home(
            client, db, team, user, section=VIEW_ASSIGNED
        )


async def _refresh_after_shared_stale(
    client,
    db: Database | None,
    team: str,
    user: str,
    channel: str,
    task_id: str,
    source: str,
    respond=None,
) -> None:
    if db is None or client is None:
        return
    try:
        result = await refresh_shared_task_card(
            client, db, team, channel, user, task_id
        )
    except SharedDenied:
        if source == "home":
            await publish_home(
                client, db, team, user, section=VIEW_ASSIGNED
            )
        elif respond is not None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_DENIED_MESSAGE,
            )
        return
    except SharedError:
        result = {"card_missing": True, "recovery_channel": channel}
    if source == "home":
        await publish_home(
            client, db, team, user, section=VIEW_ASSIGNED
        )
    if result.get("card_missing"):
        if respond is not None:
            await _send_shared_recovery(
                respond, result.get("recovery_channel") or channel
            )
        else:
            await _notify_private(client, user, CARD_MISSING_MESSAGE)


async def _deny_shared_action(
    client,
    db: Database | None,
    team: str,
    user: str,
    source: str,
    respond,
    text: str = SHARED_DENIED_MESSAGE,
) -> None:
    if source == "home" and client is not None and db is not None:
        await publish_home(
            client, db, team, user, section=VIEW_ASSIGNED
        )
    elif respond is not None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text=text,
        )


async def _shared_action_target(
    client,
    db: Database | None,
    team: str,
    user: str,
    raw_value: object,
    body: object,
    respond,
) -> tuple[dict, str, tuple[dict, dict]] | None:
    parsed = parse_shared_task_action(raw_value)
    if parsed is None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text=SHARED_STALE_MESSAGE,
        )
        return None
    channel = _action_channel(
        parsed, body, card=parsed["source"] == "card"
    )
    if channel is None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text=SHARED_DENIED_MESSAGE,
        )
        return None
    if client is None or db is None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text="Shared tasks are unavailable right now.",
        )
        return None
    try:
        row = await load_shared_task(
            client,
            db,
            team,
            channel,
            user,
            parsed["task"],
            parsed["revision"],
        )
    except SharedDenied:
        await _deny_shared_action(
            client,
            db,
            team,
            user,
            parsed["source"],
            respond,
        )
        return None
    if row is None:
        await _refresh_after_shared_stale(
            client,
            db,
            team,
            user,
            channel,
            parsed["task"],
            parsed["source"],
            respond,
        )
        return None
    return parsed, channel, row


async def _open_add_modal(
    client,
    team: str,
    user: str,
    trigger_id: object,
    title: str,
    respond,
    timezone: str | None = None,
    *,
    db: Database | None = None,
    list_id: str | None = None,
    page: int = 0,
    body: object | None = None,
) -> None:
    request_id = _slack_request_id(team, user, trigger_id)
    trigger = _trigger_id({"trigger_id": trigger_id})
    if client is None or request_id is None or trigger is None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text="Couldn't open the task form. Try again.",
        )
        return
    account_owner = (
        await owner(db, team, user, create=False)
        if db is not None
        else None
    )
    valid_list, _selected = await _resolve_owned_list(
        db,
        account_owner,
        list_id,
    )
    if not valid_list:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text=LIST_UNAVAILABLE_MESSAGE,
        )
        return
    lists = await _personal_lists_for(db, account_owner)
    try:
        view = add_modal_view(
            team,
            user,
            request_id,
            title,
            timezone=timezone,
            lists=lists,
            selected_list_id=list_id,
            page=page,
        )
    except TodoValidationError as exc:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text=str(exc),
        )
        return
    if body is None:
        await client.views_open(trigger_id=trigger, view=view)
    else:
        await _open_view(client, trigger, view, body)


async def _capture_and_confirm(
    db: Database | None,
    client,
    team: str,
    user: str,
    title: str,
    trigger_id: object,
    respond,
) -> None:
    request_id = _slack_request_id(team, user, trigger_id)
    if request_id is None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text="Couldn't save the task. Try again.",
        )
        return
    if db is None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text="Personal tasks are unavailable right now.",
        )
        return
    account_owner = await owner(db, team, user, create=True)
    try:
        item = await asyncio.to_thread(
            capture,
            db,
            account_owner,
            request_id,
            title,
        )
    except TodoValidationError as exc:
        await _respond_private(respond, response_type="ephemeral", text=str(exc))
        return
    await _respond_private(
        respond,
        response_type="ephemeral",
        text=f"Saved to your personal todos: {escape_slack_text(item.get('title', title))}",
    )
    if client is not None:
        await publish_home(client, db, team, user)


async def _timezone_for(db: Database | None, account_owner) -> str | None:
    if db is None or account_owner is None:
        return None
    return await asyncio.to_thread(saved_timezone, db, account_owner)


def _habit_today_for(timezone: str | None) -> date | None:
    if not isinstance(timezone, str) or not timezone:
        return None
    stamp = slack_delivery.current_utc()
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=ZoneInfo("UTC"))
    return stamp.astimezone(ZoneInfo(timezone)).date()


async def _personal_lists_for(
    db: Database | None,
    account_owner,
) -> list[dict]:
    if db is None or account_owner is None:
        return []
    parents = await asyncio.to_thread(
        personal_lists,
        db,
        account_owner,
    )
    return ordered_personal_lists(parents.values())


async def _resolve_owned_list(
    db: Database | None,
    account_owner,
    list_id: str | None,
) -> tuple[bool, dict | None]:
    if list_id is None:
        return True, None
    if db is None or account_owner is None:
        return False, None
    try:
        selected = await asyncio.to_thread(
            owned_list,
            db,
            account_owner,
            list_id,
        )
    except TodoValidationError:
        return False, None
    return True, selected


async def _saved_zone_for(
    db: Database | None,
    team: str,
    user: str,
) -> str | None:
    if db is None:
        return None
    account_owner = await owner(db, team, user, create=False)
    return await _timezone_for(db, account_owner)


def _reminder_modal_context(
    view: object,
    team: str,
    user: str,
) -> tuple[str, dict] | None:
    if not isinstance(view, dict):
        return None
    callback_id = view.get("callback_id")
    raw_metadata = view.get("private_metadata")
    if callback_id == MODAL_CREATE_REMINDER:
        metadata = parse_create_modal_metadata(raw_metadata)
    elif callback_id == MODAL_EDIT_REMINDER:
        metadata = parse_reminder_modal_metadata(raw_metadata)
    else:
        return None
    if (
        metadata is None
        or metadata["team"] != team
        or metadata["user"] != user
    ):
        return None
    return callback_id, metadata


async def _reminder_modal_zone(
    db: Database | None,
    team: str,
    user: str,
    callback_id: str,
    metadata: dict,
) -> str | None:
    if db is None:
        return None
    account_owner = await owner(db, team, user, create=False)
    if account_owner is None:
        return None
    zone = await _timezone_for(db, account_owner)
    if callback_id == MODAL_EDIT_REMINDER:
        item = await asyncio.to_thread(
            slack_delivery.get_standalone_reminder,
            db,
            team,
            account_owner,
            user,
            metadata["reminder"],
            metadata["revision"],
        )
        if item is None:
            return None
        zone = zone or item.get("timezone")
    return zone


def _reminder_modal_view_id(view: object, body: object) -> str | None:
    if isinstance(view, dict) and isinstance(view.get("id"), str):
        return view["id"]
    if isinstance(body, dict):
        container = body.get("container")
        if isinstance(container, dict):
            view_id = container.get("view_id")
            if isinstance(view_id, str):
                return view_id
    return None


async def _send_reminders(
    db: Database | None,
    team: str,
    user: str,
    account_owner,
    page: int,
    respond,
    *,
    replace: bool = True,
    status_filter: str = "all",
) -> None:
    if db is None or account_owner is None:
        blocks = await asyncio.to_thread(
            reminders_list_blocks,
            [],
            team,
            user,
            0,
            False,
            status_filter=status_filter,
        )
    else:
        blocks, _current = await asyncio.to_thread(
            list_reminder_page,
            db,
            team,
            account_owner,
            user,
            page,
            status_filter,
        )
    payload = {
        "response_type": "ephemeral",
        "text": "Your private reminders.",
        "blocks": blocks,
    }
    if replace:
        payload["replace_original"] = True
    await _respond_private(respond, **payload)


async def _send_reminder_details(
    db: Database | None,
    team: str,
    user: str,
    account_owner,
    reminder_id: str,
    revision: int,
    page: int,
    respond,
    *,
    replace: bool = True,
    status_filter: str = "all",
) -> bool:
    if db is None or account_owner is None:
        await _send_reminders(
            db,
            team,
            user,
            account_owner,
            page,
            respond,
            replace=replace,
            status_filter=status_filter,
        )
        return False
    blocks = await asyncio.to_thread(
        detail_reminder_page,
        db,
        team,
        account_owner,
        user,
        reminder_id,
        revision,
        page,
        status_filter,
    )
    if blocks is None:
        await _send_reminders(
            db,
            team,
            user,
            account_owner,
            page,
            respond,
            replace=replace,
            status_filter=status_filter,
        )
        return False
    await _respond_private(
        respond,
        response_type="ephemeral",
        replace_original=replace,
        text="Private reminder.",
        blocks=blocks,
    )
    return True


def _trusted_reminder_action(
    raw_value: object,
    team: str,
    user: str,
) -> dict | None:
    parsed = parse_reminder_action(raw_value)
    if (
        parsed is None
        or parsed["team"] != team
        or parsed["user"] != user
    ):
        return None
    return parsed


async def _reminder_for_action(
    db: Database | None,
    team: str,
    user: str,
    parsed: dict,
):
    if db is None:
        return None, None
    account_owner = await owner(db, team, user, create=False)
    if account_owner is None:
        return None, None
    item = await asyncio.to_thread(
        slack_delivery.get_standalone_reminder,
        db,
        team,
        account_owner,
        user,
        parsed["reminder"],
        parsed["revision"],
    )
    return account_owner, item


async def _refresh_reminders_after_stale(
    db: Database | None,
    team: str,
    user: str,
    page: int,
    respond,
    *,
    status_filter: str = "all",
) -> None:
    account_owner = (
        await owner(db, team, user, create=False) if db is not None else None
    )
    await _send_reminders(
        db,
        team,
        user,
        account_owner,
        page,
        respond,
        replace=True,
        status_filter=status_filter,
    )


async def _list_blocks_for(
    db: Database | None,
    account_owner,
    *,
    source: str,
    page: int,
    view_filter: str,
    list_id: str | None = None,
) -> list[dict]:
    selected = normalize_view_filter(view_filter)
    selected_name = None
    if list_id is not None:
        valid_list, selected_parent = await _resolve_owned_list(
            db,
            account_owner,
            list_id,
        )
        if not valid_list:
            return list_unavailable_blocks(
                source=source,
                page=page,
                view_filter=selected,
            )[:MAX_MESSAGE_BLOCKS]
        selected_name = (
            selected_parent.get("name")
            if isinstance(selected_parent, dict)
            else None
        )
    if db is None or account_owner is None:
        return todo_blocks(
            [],
            source=source,
            page=0,
            has_more=False,
            view_filter=selected,
            timezone_missing=selected in (VIEW_TODAY, VIEW_COMPLETED),
            list_id=list_id,
            list_name=selected_name,
            lists=[],
        )[:MAX_MESSAGE_BLOCKS]
    lists = await _personal_lists_for(db, account_owner)
    zone = await _timezone_for(db, account_owner)
    if selected in (VIEW_TODAY, VIEW_COMPLETED) and zone is None:
        return todo_blocks(
            [],
            source=source,
            page=0,
            has_more=False,
            view_filter=selected,
            timezone_missing=True,
            list_id=list_id,
            list_name=selected_name,
            lists=lists,
        )[:MAX_MESSAGE_BLOCKS]
    try:
        rows, current_page, has_more = await asyncio.to_thread(
            view_page,
            db,
            account_owner,
            selected,
            page,
            timezone=zone,
            list_id=list_id,
        )
    except TimezoneRequiredError:
        return todo_blocks(
            [],
            source=source,
            page=0,
            has_more=False,
            view_filter=selected,
            timezone_missing=True,
            list_id=list_id,
            list_name=selected_name,
            lists=lists,
        )[:MAX_MESSAGE_BLOCKS]
    except TodoValidationError:
        return list_unavailable_blocks(
            source=source,
            page=page,
            view_filter=selected,
        )[:MAX_MESSAGE_BLOCKS]
    return todo_blocks(
        rows,
        source=source,
        page=current_page,
        has_more=has_more,
        view_filter=selected,
        timezone=zone,
        list_id=list_id,
        list_name=selected_name,
        lists=lists,
    )[:MAX_MESSAGE_BLOCKS]


async def _refresh_list(
    db: Database | None,
    account_owner,
    page: int,
    respond,
    view_filter: str = VIEW_ALL,
    *,
    list_id: str | None = None,
) -> None:
    selected = normalize_view_filter(view_filter)
    blocks = await _list_blocks_for(
        db,
        account_owner,
        source=SOURCE_LIST,
        page=page,
        view_filter=selected,
        list_id=list_id,
    )
    messages = {
        VIEW_ALL: "Your personal tasks.",
        VIEW_TODAY: "Your tasks due today.",
        VIEW_OVERDUE: "Your overdue tasks.",
        VIEW_COMPLETED: "Your tasks completed today.",
        VIEW_HISTORY: "Your completed personal tasks.",
    }
    await _respond_private(
        respond,
        response_type="ephemeral",
        replace_original=True,
        text=messages[selected],
        blocks=blocks,
    )


async def _refresh_task_views(
    db: Database,
    client,
    team: str,
    user: str,
    account_owner,
    *,
    page: int,
    source: str,
    view_filter: str,
    respond,
    list_id: str | None = None,
) -> None:
    selected = normalize_view_filter(view_filter)
    if client is not None:
        await publish_home(
            client,
            db,
            team,
            user,
            page=page if source == SOURCE_HOME else 0,
            view_filter=selected,
            list_id=list_id,
        )
    if source != SOURCE_HOME:
        await _refresh_list(
            db,
            account_owner,
            page,
            respond,
            selected,
            list_id=list_id,
        )


async def _refresh_return_task_view(
    db: Database,
    client,
    account_owner,
    body: object,
    todo_id: str,
) -> None:
    container = body.get("container") if isinstance(body, dict) else None
    if (
        client is None
        or not isinstance(container, dict)
        or container.get("type") != "view"
    ):
        return
    view_id = container.get("view_id")
    if not isinstance(view_id, str) or not view_id:
        return
    row = None
    if account_owner is not None:
        row = await asyncio.to_thread(
            owned_task,
            db,
            account_owner,
            todo_id,
        )
    if (
        row is not None
        and row[1].get("scope") == "personal"
        and row[1].get("user_id") == account_owner
    ):
        view = return_to_task_modal_view(row[0], row[1])
    else:
        view = _notification_unavailable_view("todo")
    await client.views_update(view_id=view_id, view=view)


async def _send_lists(
    db: Database | None,
    account_owner,
    page: int,
    respond,
    *,
    replace: bool = False,
) -> None:
    blocks = await asyncio.to_thread(list_blocks_for, db, account_owner, page)
    payload = {
        "response_type": "ephemeral",
        "text": "Your personal lists.",
        "blocks": blocks,
    }
    if replace:
        payload["replace_original"] = True
    await _respond_private(respond, **payload)


async def _open_list_confirmation(
    db: Database,
    client,
    team: str,
    user: str,
    account_owner,
    raw_value: object,
    body,
    respond,
    *,
    delete: bool,
) -> None:
    parsed = parse_list_action_value(raw_value)
    page = parsed[2] if parsed is not None else 0
    if parsed is None or account_owner is None:
        await _send_lists(db, account_owner, page, respond, replace=True)
        return
    list_id, revision, page = parsed
    try:
        summary = await asyncio.to_thread(
            confirmation_target,
            db,
            account_owner,
            list_id,
            revision,
            delete=delete,
        )
    except TodoValidationError:
        await _send_lists(db, account_owner, page, respond, replace=True)
        return
    trigger = _trigger_id(body)
    if client is None or trigger is None:
        await _send_lists(db, account_owner, page, respond, replace=True)
        return
    await _open_view(
        client,
        trigger,
        confirmation_modal_view(
            team, user, summary, page=page, delete=delete
        ),
        body,
    )


async def _open_rename_list(
    db: Database,
    client,
    team: str,
    user: str,
    account_owner,
    raw_value: object,
    body,
    respond,
) -> None:
    parsed = parse_list_action_value(raw_value)
    page = parsed[2] if parsed is not None else 0
    if parsed is None or account_owner is None:
        await _send_lists(db, account_owner, page, respond, replace=True)
        return
    list_id, _, page = parsed
    try:
        summary = await asyncio.to_thread(
            rename_list_target, db, account_owner, list_id
        )
    except TodoValidationError:
        await _send_lists(db, account_owner, page, respond, replace=True)
        return
    trigger = _trigger_id(body)
    if client is None or trigger is None:
        await _send_lists(db, account_owner, page, respond, replace=True)
        return
    await _open_view(
        client,
        trigger,
        rename_list_modal_view(
            team, user, summary.id, summary.name, page=page
        ),
        body,
    )


async def _open_move_modal(
    db: Database,
    client,
    team: str,
    user: str,
    account_owner,
    raw_value: object,
    body,
    respond,
) -> None:
    parsed = parse_task_action_context(raw_value)
    if parsed is None:
        if client is not None:
            await publish_home(client, db, team, user)
        return
    todo_id, revision, page, source, selected, list_id = parsed
    valid_list, _selected = await _resolve_owned_list(
        db,
        account_owner,
        list_id,
    )
    if not valid_list:
        await _refresh_task_views(
            db,
            client,
            team,
            user,
            account_owner,
            page=page,
            source=source,
            view_filter=selected,
            respond=respond,
            list_id=list_id,
        )
        return
    loaded = None
    if account_owner is not None:
        loaded = await asyncio.to_thread(
            move_task_and_destinations,
            db,
            account_owner,
            todo_id,
            revision,
        )
    if loaded is None:
        await _refresh_task_views(
            db,
            client,
            team,
            user,
            account_owner,
            page=page,
            source=source,
            view_filter=selected,
            respond=respond,
            list_id=list_id,
        )
        return
    item, destinations = loaded
    trigger = _trigger_id(body)
    if client is None or trigger is None:
        await _refresh_task_views(
            db,
            client,
            team,
            user,
            account_owner,
            page=page,
            source=source,
            view_filter=selected,
            respond=respond,
            list_id=list_id,
        )
        return
    await _open_view(
        client,
        trigger,
        move_todo_modal_view(
            team,
            user,
            item,
            destinations,
            revision=revision,
            page=page,
            source=source,
            view_filter=selected,
            list_id=list_id,
        ),
        body,
    )


def _notification_modal(title: str, blocks: list[dict]) -> dict:
    visible = [
        block for block in blocks if block.get("type") != "actions"
    ]
    if not visible:
        visible = [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "No current details are available.",
                },
            }
        ]
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": title},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": visible,
    }


def _timer_modal_view(blocks: list[dict]) -> dict:
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "Focus timer"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": blocks,
    }


def _notification_unavailable_view(kind: str) -> dict:
    label = {
        "todo": "Task",
        "reminder": "Reminder",
        "habit": "Habit",
        "timer": "Timer",
        "shared": "Shared task",
    }.get(kind, "Item")
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": f"{label} unavailable"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"This {label.lower()} is unavailable or no longer "
                        "belongs to you. Nothing was changed."
                    ),
                },
            }
        ],
    }


async def _update_habit_dm_message(
    client,
    body: object,
    user: str,
    text: str,
    blocks: list[dict],
) -> None:
    if client is None:
        return
    container = body.get("container") if isinstance(body, dict) else None
    message_ts = (
        container.get("message_ts")
        if isinstance(container, dict)
        else None
    )
    if not isinstance(message_ts, str) or not message_ts:
        return
    channel_id = (
        container.get("channel_id")
        if isinstance(container, dict)
        else None
    )
    if not isinstance(channel_id, str) or not channel_id:
        channel = body.get("channel") if isinstance(body, dict) else None
        channel_id = (
            channel.get("id")
            if isinstance(channel, dict)
            else None
        )
    if not isinstance(channel_id, str) or not channel_id:
        channel_id = user
    try:
        await client.chat_update(
            channel=channel_id,
            ts=message_ts,
            text=text,
            blocks=blocks,
        )
    except Exception:
        await _notify_private(client, user, text)


def _habit_unavailable_dm(
    prompted_day: date,
) -> tuple[str, list[dict]]:
    text = (
        f"Habit check-in for {prompted_day.isoformat()}: unavailable.\n"
        "This habit is unavailable or no longer belongs to you. "
        "Nothing was changed."
    )
    return text, [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": text},
        }
    ]


async def _notification_open_view(
    db: Database | None,
    team: str,
    user: str,
    parsed: dict,
    *,
    client=None,
) -> dict:
    kind = parsed["kind"]
    source_id = parsed["source_id"]
    if kind == "shared":
        return await _shared_notification_open_view(
            db, client, team, user, source_id
        )
    account_owner = (
        await owner(db, team, user, create=False)
        if db is not None
        else None
    )
    if db is not None and account_owner is not None:
        if kind == "todo":
            row = await asyncio.to_thread(
                owned_task,
                db,
                account_owner,
                source_id,
            )
            if row is not None:
                item, parent = row
                revision = item.get("revision")
                if type(revision) is not int or revision < 0:
                    revision = 0
                list_id = parent.get("_id")
                return edit_modal_view(
                    team,
                    user,
                    item,
                    revision=revision,
                    page=0,
                    source=SOURCE_HOME,
                    view_filter=VIEW_ALL,
                    timezone=await _timezone_for(db, account_owner),
                    list_id=str(list_id) if list_id is not None else None,
                )
        elif kind == "reminder":
            item = await asyncio.to_thread(
                slack_delivery.get_standalone_reminder,
                db,
                team,
                account_owner,
                user,
                source_id,
            )
            if item is not None:
                return reminder_detail_modal_view(item, team, user)
        elif kind == "habit":
            item = await asyncio.to_thread(
                get_habit,
                db,
                account_owner,
                source_id,
            )
            if item is not None:
                zone = await asyncio.to_thread(
                    habit_saved_timezone,
                    db,
                    account_owner,
                )
                return _notification_modal(
                    "Habit details",
                    habit_detail_blocks(
                        item,
                        team=team,
                        user=user,
                        page=0,
                        timezone=zone,
                        today=_habit_today_for(zone),
                    ),
                )
        elif kind == "timer":
            zone = await asyncio.to_thread(
                habit_saved_timezone,
                db,
                account_owner,
            )
            timer = await asyncio.to_thread(
                get_timer,
                db,
                team,
                account_owner,
                now=slack_delivery.current_utc(),
                timezone=zone,
            )
            return _timer_modal_view(
                await _timer_blocks_with_context(
                    db,
                    account_owner,
                    timer,
                    team=team,
                    user=user,
                )
            )
    return _notification_unavailable_view(kind)


async def _shared_notification_open_view(
    db: Database | None,
    client,
    team: str,
    user: str,
    source_id: str,
) -> dict:
    if db is None or client is None or not ObjectId.is_valid(source_id):
        return _notification_unavailable_view("shared")
    task = await asyncio.to_thread(
        db.slack_shared_tasks.find_one,
        {"_id": ObjectId(source_id), "team": team},
    )
    channel = task.get("channel") if isinstance(task, dict) else None
    if not isinstance(channel, str) or not channel:
        return _notification_unavailable_view("shared")
    try:
        await authorize_shared(client, db, team, channel, user)
    except SharedError:
        return _notification_unavailable_view("shared")
    row = await asyncio.to_thread(
        get_shared_task, db, team, channel, source_id
    )
    if row is None:
        return _notification_unavailable_view("shared")
    task, parent = row
    return _notification_modal(
        "Shared task", shared_task_card_blocks(task, parent)
    )


async def _open_task_modal(
    db: Database,
    client,
    team: str,
    user: str,
    account_owner,
    *,
    kind: str,
    raw_value: object,
    body: object,
    respond,
) -> None:
    parsed = parse_task_action_context(raw_value)
    if parsed is None:
        if client is not None:
            await publish_home(client, db, team, user)
        return
    todo_id, revision, page, source, selected, list_id = parsed
    valid_list, _selected = await _resolve_owned_list(
        db,
        account_owner,
        list_id,
    )
    if not valid_list:
        await _refresh_task_views(
            db,
            client,
            team,
            user,
            account_owner,
            page=page,
            source=source,
            view_filter=selected,
            respond=respond,
            list_id=list_id,
        )
        return
    trigger = _trigger_id(body)
    row = None
    if account_owner is not None:
        row = await asyncio.to_thread(
            owned_task,
            db,
            account_owner,
            todo_id,
            revision,
        )
    if row is None:
        await _refresh_task_views(
            db,
            client,
            team,
            user,
            account_owner,
            page=page,
            source=source,
            view_filter=selected,
            respond=respond,
            list_id=list_id,
        )
        return
    if client is None or trigger is None:
        await _refresh_task_views(
            db,
            client,
            team,
            user,
            account_owner,
            page=page,
            source=source,
            view_filter=selected,
            respond=respond,
            list_id=list_id,
        )
        await _respond_private(
            respond,
            response_type="ephemeral",
            text="Couldn't open the task form. Try again.",
        )
        return
    item, _parent = row
    if kind == "edit":
        zone = await _timezone_for(db, account_owner)
        view = edit_modal_view(
            team,
            user,
            item,
            revision=revision,
            page=page,
            source=source,
            view_filter=selected,
            timezone=zone,
            list_id=list_id,
        )
    else:
        view = delete_modal_view(
            team,
            user,
            item,
            revision=revision,
            page=page,
            source=source,
            view_filter=selected,
            list_id=list_id,
        )
    await _open_view(client, trigger, view, body)


async def _send_habits(
    db: Database | None,
    team: str,
    user: str,
    account_owner,
    page: int,
    respond,
    *,
    replace: bool = False,
) -> None:
    zone = await _timezone_for(db, account_owner)
    today = _habit_today_for(zone)
    if db is None or account_owner is None:
        blocks = habit_list_blocks(
            [],
            team=team,
            user=user,
            page=0,
            has_more=False,
            timezone=zone,
            today=today,
        )
    else:
        try:
            rows, current_page, has_more = await asyncio.to_thread(
                list_habits, db, account_owner, page
            )
        except Exception:
            rows, current_page, has_more = [], 0, False
        blocks = habit_list_blocks(
            rows,
            team=team,
            user=user,
            page=current_page,
            has_more=has_more,
            timezone=zone,
            today=today,
        )
    await _respond_private(
        respond,
        response_type="ephemeral",
        replace_original=replace,
        text="Your private habits.",
        blocks=blocks[:MAX_MESSAGE_BLOCKS],
    )


async def _refresh_habits(
    client,
    db: Database | None,
    team: str,
    user: str,
    account_owner,
    page: int,
    respond,
    body,
    *,
    habit_id: str | None = None,
) -> None:
    container = body.get("container") if isinstance(body, dict) else None
    from_home = isinstance(container, dict) and container.get("type") == "view"
    if from_home and client is not None and db is not None:
        await publish_home(
            client,
            db,
            team,
            user,
            section=VIEW_HABITS,
            habit_page=page,
            habit_id=habit_id,
        )
        return
    if respond is not None:
        await _send_habits(
            db,
            team,
            user,
            account_owner,
            page,
            respond,
            replace=True,
        )
        return
    if client is not None and db is not None:
        await publish_home(
            client,
            db,
            team,
            user,
            section=VIEW_HABITS,
            habit_page=page,
            habit_id=habit_id,
        )


async def _refresh_habit_detail_or_list(
    client,
    db: Database | None,
    team: str,
    user: str,
    account_owner,
    parsed: dict,
    respond,
    body,
) -> None:
    habit = None
    if db is not None and account_owner is not None:
        habit = await asyncio.to_thread(
            get_habit,
            db,
            account_owner,
            parsed["habit"],
            parsed["revision"],
        )
    if habit is None:
        await _refresh_habits(
            client,
            db,
            team,
            user,
            account_owner,
            parsed["page"],
            respond,
            body,
        )
        return
    zone = (
        await asyncio.to_thread(habit_saved_timezone, db, account_owner)
        if db is not None and account_owner is not None
        else None
    )
    blocks = habit_detail_blocks(
        habit,
        team=team,
        user=user,
        page=parsed["page"],
        timezone=zone,
        today=_habit_today_for(zone),
    )
    container = body.get("container") if isinstance(body, dict) else None
    from_home = isinstance(container, dict) and container.get("type") == "view"
    if from_home and client is not None and db is not None:
        await publish_home(
            client,
            db,
            team,
            user,
            section=VIEW_HABITS,
            habit_page=parsed["page"],
            habit_id=str(habit["_id"]),
        )
        return
    if respond is not None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            replace_original=True,
            text="Habit details.",
            blocks=blocks,
        )
        return
    if client is not None and db is not None:
        await publish_home(
            client,
            db,
            team,
            user,
            section=VIEW_HABITS,
            habit_page=parsed["page"],
            habit_id=str(habit["_id"]),
        )


def _command_minutes(text: str) -> int | None:
    value = text.strip()
    if not value:
        return None
    if not value.isascii() or not value.isdigit():
        raise SlackPomodoroError(TIMER_ERROR)
    minutes = int(value)
    if minutes <= 0:
        raise SlackPomodoroError(TIMER_ERROR)
    return minutes


async def _timer_blocks_with_context(
    db: Database | None,
    account_owner,
    timer: dict,
    *,
    team: str,
    user: str,
    home: bool = False,
) -> list[dict]:
    context_label = (
        await asyncio.to_thread(
            resolve_timer_context_label,
            db,
            account_owner,
            timer,
        )
        if db is not None and account_owner is not None
        else None
    )
    return timer_blocks(
        timer,
        team=team,
        user=user,
        home=home,
        context_label=context_label,
    )


async def _send_timer_card(
    db: Database | None,
    team: str,
    user: str,
    account_owner,
    respond,
    *,
    replace: bool = False,
    client=None,
    body=None,
    notice: str | None = None,
) -> None:
    if db is None or account_owner is None:
        timer = {"state": "empty"}
    else:
        zone = await asyncio.to_thread(
            habit_saved_timezone, db, account_owner
        )
        timer = await asyncio.to_thread(
            get_timer,
            db,
            team,
            account_owner,
            now=slack_delivery.current_utc(),
            timezone=zone,
        )
    container = body.get("container") if isinstance(body, dict) else None
    from_home = isinstance(container, dict) and container.get("type") == "view"
    modal = body.get("view") if isinstance(body, dict) else None
    view_id = container.get("view_id") if isinstance(container, dict) else None
    if (
        from_home
        and isinstance(modal, dict)
        and modal.get("type") == "modal"
        and isinstance(view_id, str)
        and view_id
        and client is not None
        and db is not None
        and account_owner is not None
    ):
        await client.views_update(
            view_id=view_id,
            view=_timer_modal_view(
                await _timer_blocks_with_context(
                    db,
                    account_owner,
                    timer,
                    team=team,
                    user=user,
                )
            ),
        )
        return
    if from_home and client is not None and db is not None:
        await publish_home(client, db, team, user, section=VIEW_TIMER)
        return
    blocks = await _timer_blocks_with_context(
        db,
        account_owner,
        timer,
        team=team,
        user=user,
    )
    if respond is not None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            replace_original=replace,
            text=notice or "Your private Pomodoro timer.",
            blocks=blocks,
        )
    elif client is not None and db is not None:
        await publish_home(client, db, team, user, section=VIEW_TIMER)


async def _start_timer_and_respond(
    db: Database | None,
    team: str,
    user: str,
    request_id: str | None,
    mode: str,
    minutes: int | None,
    respond,
    *,
    context: dict | None = None,
    client=None,
) -> None:
    if db is None:
        if respond is not None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Pomodoro timers are unavailable right now.",
            )
        else:
            await _notify_private(
                client,
                user,
                "Pomodoro timers are unavailable right now.",
            )
        return
    if request_id is None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text="Couldn't start the timer. Try again.",
        )
        return
    account_owner = await owner(db, team, user, create=True)
    try:
        timer = await asyncio.to_thread(
            start_pomodoro,
            db,
            team,
            account_owner,
            user,
            request_id,
            mode,
            minutes,
            slack_delivery.current_utc(),
            context=context,
        )
    except SlackPomodoroError as exc:
        if respond is not None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=str(exc),
            )
        else:
            await _notify_private(client, user, str(exc))
        return
    blocks = await _timer_blocks_with_context(
        db,
        account_owner,
        timer,
        team=team,
        user=user,
    )
    if respond is not None:
        await _respond_private(
            respond,
            response_type="ephemeral",
            text="Your private Pomodoro timer.",
            blocks=blocks,
        )
    elif client is not None:
        try:
            await client.chat_postMessage(
                channel=user,
                text="Your private Pomodoro timer.",
                blocks=blocks,
                unfurl_links=False,
                unfurl_media=False,
            )
        except Exception:
            pass


async def _transition_timer_and_respond(
    db: Database | None,
    client,
    team: str,
    user: str,
    parsed: dict | None,
    action: str,
    respond,
    body,
    *,
    minutes: int | None = None,
) -> None:
    if db is None:
        return
    account_owner = await owner(db, team, user, create=False)
    if (
        parsed is None
        or parsed["team"] != team
        or parsed["user"] != user
        or account_owner is None
    ):
        await _send_timer_card(
            db,
            team,
            user,
            account_owner,
            respond,
            replace=True,
            client=client,
            body=body,
        )
        return
    zone = await asyncio.to_thread(
        habit_saved_timezone, db, account_owner
    )
    try:
        await asyncio.to_thread(
            apply_transition,
            db,
            team,
            account_owner,
            action,
            session_id=parsed["session_id"],
            phase_id=parsed["phase_id"],
            revision=parsed["revision"],
            now=slack_delivery.current_utc(),
            minutes=minutes,
            timezone=zone,
        )
    except SlackPomodoroError:
        pass
    await _send_timer_card(
        db,
        team,
        user,
        account_owner,
        respond,
        replace=True,
        client=client,
        body=body,
    )


def create_app(
    settings: SlackSettings,
    db: Database | None = None,
    *,
    client: AsyncWebClient | None = None,
    process_before_response: bool = False,
) -> AsyncApp:
    options = {}
    if process_before_response:
        options["process_before_response"] = True
    if client is None:
        app = AsyncApp(
            token=settings.slack_bot_token.get_secret_value(),
            **options,
        )
    else:
        app = AsyncApp(client=client, **options)

    # Socket Mode delivers /pbot over the websocket; the manifest URL is a required placeholder.
    @app.command("/pbot")
    async def handle_pbot_command(
        ack,
        command,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_text = command.get("text", "") if isinstance(command, dict) else ""
        route, title = split_command(raw_text if isinstance(raw_text, str) else "")
        if route == "help":
            await ack(
                response_type="ephemeral",
                text=HELP_TEXT,
                blocks=_help_blocks(),
            )
            return
        if route == "add":
            title = title.strip()
            trigger_id = command.get("trigger_id") if isinstance(command, dict) else None
            if not is_valid_title(title):
                await ack()
                zone = await _saved_zone_for(db, team, user)
                await _open_add_modal(
                    client,
                    team,
                    user,
                    trigger_id,
                    title,
                    respond,
                    timezone=zone,
                    db=db,
                )
                return
            await ack()
            await _capture_and_confirm(
                db,
                client,
                team,
                user,
                title,
                trigger_id,
                respond,
            )
            return
        if route == "list":
            await ack()
            if db is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Personal tasks are unavailable right now.",
                )
                return
            account_owner = await owner(db, team, user, create=False)
            await _refresh_list(db, account_owner, 0, respond, VIEW_ALL)
            return
        if route == "lists":
            await ack()
            if db is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Personal lists are unavailable right now.",
                )
                return
            account_owner = await owner(db, team, user, create=False)
            await _send_lists(db, account_owner, 0, respond)
            return
        if route == "settings":
            await ack()
            if db is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Personal settings are unavailable right now.",
                )
                return
            trigger = _trigger_id(command)
            if client is None or trigger is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Couldn't open settings. Try `/pbot settings` again.",
                )
                return
            account_owner = await owner(db, team, user, create=False)
            zone = await _timezone_for(db, account_owner)
            assignment_dm = await asyncio.to_thread(
                saved_assignment_dm, db, account_owner
            )
            deadline_dm = await asyncio.to_thread(
                saved_deadline_dm, db, account_owner
            )
            await client.views_open(
                trigger_id=trigger,
                view=settings_modal_view(
                    team,
                    user,
                    zone,
                    assignment_dm_enabled=assignment_dm,
                    deadline_dm_enabled=deadline_dm,
                ),
            )
            return
        if route == "today":
            await ack()
            if db is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Personal tasks are unavailable right now.",
                )
                return
            account_owner = await owner(db, team, user, create=False)
            zone = await _timezone_for(db, account_owner)
            if account_owner is None or zone is None:
                trigger = _trigger_id(command)
                if client is None or trigger is None:
                    await _respond_private(
                        respond,
                        response_type="ephemeral",
                        text=TIMEZONE_REQUIRED_MESSAGE,
                    )
                    return
                view = _settings_continuation_view(
                    team,
                    user,
                    {"route": "today", "draft": {}},
                )
                if view is None:
                    await _respond_private(
                        respond,
                        response_type="ephemeral",
                        text=CONTINUATION_TOO_LARGE_MESSAGE,
                    )
                    return
                await client.views_open(trigger_id=trigger, view=view)
                return
            try:
                rows, current_page, has_more = await asyncio.to_thread(
                    view_page,
                    db,
                    account_owner,
                    VIEW_TODAY,
                    0,
                    timezone=zone,
                )
            except TimezoneRequiredError:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text=TIMEZONE_REQUIRED_MESSAGE,
                )
                return
            blocks = todo_blocks(
                rows,
                source=SOURCE_LIST,
                page=current_page,
                has_more=has_more,
                view_filter=VIEW_TODAY,
                timezone=zone,
                lists=await _personal_lists_for(db, account_owner),
            )[:MAX_MESSAGE_BLOCKS]
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Your tasks due today.",
                blocks=blocks,
            )
            return
        if route == "remind":
            await ack()
            if db is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Private reminders are unavailable right now.",
                )
                return
            trigger_id = (
                command.get("trigger_id") if isinstance(command, dict) else None
            )
            trigger = _trigger_id({"trigger_id": trigger_id})
            request_id = _slack_request_id(team, user, trigger_id)
            zone = await _saved_zone_for(db, team, user)
            if zone is None:
                if client is None or trigger is None or request_id is None:
                    await _respond_private(
                        respond,
                        response_type="ephemeral",
                        text=REMINDER_TIMEZONE_REQUIRED_MESSAGE,
                    )
                    return
                draft_title = " ".join((title or "").split()).strip()[:100]
                view = _settings_continuation_view(
                    team,
                    user,
                    {
                        "route": "remind",
                        "draft": {
                            "request_id": request_id,
                            "title": draft_title,
                        },
                    },
                )
                if view is None:
                    await _respond_private(
                        respond,
                        response_type="ephemeral",
                        text=CONTINUATION_TOO_LARGE_MESSAGE,
                    )
                    return
                await client.views_open(trigger_id=trigger, view=view)
                return
            if client is None or trigger is None or request_id is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Couldn't open the reminder form. Try again.",
                )
                return
            await client.views_open(
                trigger_id=trigger,
                view=create_reminder_modal_view(
                    team,
                    user,
                    request_id,
                    zone,
                    title=title,
                ),
            )
            return
        if route == "reminders":
            await ack()
            if db is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Private reminders are unavailable right now.",
                )
                return
            account_owner = await owner(db, team, user, create=False)
            await _send_reminders(
                db,
                team,
                user,
                account_owner,
                0,
                respond,
                replace=False,
            )
            return
        if route == "habits":
            await ack()
            if db is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Private habits are unavailable right now.",
                )
                return
            account_owner = await owner(db, team, user, create=False)
            await _send_habits(
                db,
                team,
                user,
                account_owner,
                0,
                respond,
            )
            return
        if route in ("focus", "break"):
            try:
                minutes = _command_minutes(title)
            except SlackPomodoroError as exc:
                await ack(response_type="ephemeral", text=str(exc))
                return
            await ack()
            trigger_id = command.get("trigger_id") if isinstance(command, dict) else None
            request_id = _slack_request_id(team, user, trigger_id)
            await _start_timer_and_respond(
                db,
                team,
                user,
                request_id,
                route,
                minutes,
                respond,
            )
            return
        if route == "timer":
            await ack()
            if db is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Pomodoro timers are unavailable right now.",
                )
                return
            account_owner = await owner(db, team, user, create=False)
            await _send_timer_card(
                db,
                team,
                user,
                account_owner,
                respond,
            )
            return
        if route == "shared" and title:
            suffix_token = title.split(None, 1)[0][:100]
            await ack(
                **_unknown_command_payload(f"shared {suffix_token}")
            )
            return
        if route in ("shared", "shared add"):
            await ack()
            raw_channel = (
                command.get("channel_id") if isinstance(command, dict) else None
            )
            raw_team = (
                command.get("team_id") if isinstance(command, dict) else None
            )
            if (
                db is None
                or client is None
                or not isinstance(raw_channel, str)
                or not raw_channel
                or (raw_team is not None and raw_team != team)
            ):
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Shared lists are unavailable here.",
                )
                return
            if route == "shared":
                await _send_shared_lists(
                    client,
                    db,
                    team,
                    user,
                    raw_channel,
                    0,
                    respond,
                )
                return
            title = title.strip()
            if title and not is_valid_title(title):
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text=TITLE_ERROR,
                )
                return
            trigger = _trigger_id(command)
            trigger_id = (
                command.get("trigger_id") if isinstance(command, dict) else None
            )
            request_id = _slack_request_id(team, user, trigger_id)
            if trigger is None or request_id is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Couldn't open the shared task form. Try again.",
                )
                return
            try:
                policy, lists = await _shared_capture_lookup(
                    client, db, team, raw_channel, user
                )
            except SharedDenied:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text=SHARED_DENIED_MESSAGE,
                )
                return
            except SharedError:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Shared tasks are unavailable right now.",
                )
                return
            if not lists:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text=(
                        "Create a shared list first with `/pbot shared` "
                        "in this channel."
                    ),
                )
                return
            try:
                view = await _shared_capture_view(
                    client,
                    db,
                    team,
                    user,
                    raw_channel,
                    request_id,
                    policy=policy,
                    lists=lists,
                    source_ts=None,
                    title=title,
                    require_selection=True,
                )
            except SharedError as exc:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text=str(exc),
                )
                return
            await client.views_open(trigger_id=trigger, view=view)
            return
        # Unknown or not-yet-implemented routes return private help and touch no stored data.
        await ack(**_unknown_command_payload(route))

    @app.shortcut(SHORTCUT_NEW_PERSONAL_TASK)
    @app.shortcut(SHORTCUT_ADD_TODO)
    async def handle_add_personal_todo(
        ack,
        shortcut,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        title = ""
        trigger_id = None
        if isinstance(shortcut, dict):
            trigger_id = shortcut.get("trigger_id")
            if shortcut.get("callback_id") == SHORTCUT_ADD_TODO:
                message = shortcut.get("message")
                if isinstance(message, dict):
                    raw_title = message.get("text", "")
                    if isinstance(raw_title, str):
                        title = raw_title.strip()
        if not is_valid_title(title):
            await ack()
            zone = await _saved_zone_for(db, team, user)
            await _open_add_modal(
                client,
                team,
                user,
                trigger_id,
                title,
                respond,
                timezone=zone,
                db=db,
            )
            return
        await ack()
        await _capture_and_confirm(
            db,
            client,
            team,
            user,
            title,
            trigger_id,
            respond,
        )

    @app.shortcut(SHORTCUT_NEW_REMINDER)
    @app.shortcut(SHORTCUT_CREATE_REMINDER)
    async def handle_create_reminder_shortcut(
        ack,
        shortcut,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Private reminders are unavailable right now.",
            )
            return
        title = ""
        trigger_id = None
        if isinstance(shortcut, dict):
            trigger_id = shortcut.get("trigger_id")
            if shortcut.get("callback_id") == SHORTCUT_CREATE_REMINDER:
                message = shortcut.get("message")
                if isinstance(message, dict):
                    raw_title = message.get("text", "")
                    if isinstance(raw_title, str):
                        title = raw_title.strip()
        trigger = _trigger_id({"trigger_id": trigger_id})
        request_id = _slack_request_id(team, user, trigger_id)
        zone = await _saved_zone_for(db, team, user)
        if zone is None:
            if client is None or trigger is None or request_id is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text=REMINDER_TIMEZONE_REQUIRED_MESSAGE,
                )
                return
            draft_title = " ".join((title or "").split()).strip()[:100]
            view = _settings_continuation_view(
                team,
                user,
                {
                    "route": "remind",
                    "draft": {
                        "request_id": request_id,
                        "title": draft_title,
                    },
                },
            )
            if view is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text=CONTINUATION_TOO_LARGE_MESSAGE,
                )
                return
            await client.views_open(trigger_id=trigger, view=view)
            return
        if client is None or trigger is None or request_id is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Couldn't open the reminder form. Try again.",
            )
            return
        await client.views_open(
            trigger_id=trigger,
            view=create_reminder_modal_view(
                team,
                user,
                request_id,
                zone,
                title=title,
            ),
        )

    @app.shortcut(SHORTCUT_START_POMODORO)
    async def handle_start_pomodoro_shortcut(
        ack,
        shortcut,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        trigger_id = (
            shortcut.get("trigger_id")
            if isinstance(shortcut, dict)
            else None
        )
        request_id = _slack_request_id(team, user, trigger_id) or (
            f"slack:{uuid4().hex}"
        )
        label = ""
        if isinstance(shortcut, dict):
            message = shortcut.get("message")
            if isinstance(message, dict):
                raw_text = message.get("text")
                if isinstance(raw_text, str):
                    label = " ".join(raw_text.split()).strip()
        if db is None:
            await _start_timer_and_respond(
                db,
                team,
                user,
                request_id,
                "focus",
                None,
                respond,
            )
            return
        if label and len(label) > MAX_LABEL_LENGTH:
            trigger = _trigger_id({"trigger_id": trigger_id})
            if client is None or trigger is None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Couldn't open the label form. Try again.",
                )
                return
            try:
                view = start_label_modal_view(
                    team,
                    user,
                    request_id,
                    label,
                )
            except SlackPomodoroError as exc:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text=str(exc),
                )
                return
            await client.views_open(trigger_id=trigger, view=view)
            return
        await _start_timer_and_respond(
            db,
            team,
            user,
            request_id,
            "focus",
            None,
            respond,
            context=(
                {"kind": "label", "label": label}
                if label
                else None
            ),
        )

    @app.shortcut(SHORTCUT_ADD_SHARED_TODO)
    async def handle_add_shared_todo(
        ack,
        shortcut,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None or client is None or not isinstance(shortcut, dict):
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Shared tasks are unavailable right now.",
            )
            return
        team_obj = shortcut.get("team")
        user_obj = shortcut.get("user")
        channel_obj = shortcut.get("channel")
        message = shortcut.get("message")
        payload_team = (
            team_obj.get("id")
            if isinstance(team_obj, dict)
            else shortcut.get("team_id")
        )
        payload_user = (
            user_obj.get("id")
            if isinstance(user_obj, dict)
            else shortcut.get("user_id")
        )
        channel = (
            channel_obj.get("id")
            if isinstance(channel_obj, dict)
            else None
        )
        source_ts = (
            message.get("ts") if isinstance(message, dict) else None
        )
        raw_text = (
            message.get("text") if isinstance(message, dict) else ""
        )
        if (
            payload_team != team
            or payload_user != user
            or not isinstance(channel, str)
            or not channel
            or not isinstance(source_ts, str)
            or not source_ts
        ):
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_DENIED_MESSAGE,
            )
            return
        link_trigger = shortcut.get("trigger_id")
        trigger = _trigger_id({"trigger_id": link_trigger})
        request_id = _slack_request_id(team, user, link_trigger)
        if trigger is None or request_id is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Couldn't open the shared task form. Try again.",
            )
            return
        try:
            policy, lists = await _shared_capture_lookup(
                client, db, team, channel, user
            )
        except SharedDenied:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_DENIED_MESSAGE,
            )
            return
        except SharedError:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Shared tasks are unavailable right now.",
            )
            return
        if not lists:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=(
                    "Create a shared list first with `/pbot shared` "
                    "in this channel."
                ),
            )
            return
        normalized = " ".join(str(raw_text or "").split()).strip()
        title = (normalized or "Shared task")[:100]
        body = None
        if len(normalized) > len(title):
            room = 800 - len(title)
            if room > 0:
                body = normalized[:room]
        try:
            view = await _shared_capture_view(
                client,
                db,
                team,
                user,
                channel,
                request_id,
                policy=policy,
                lists=lists,
                source_ts=source_ts,
                title=title,
                body=body,
            )
        except SharedError as exc:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=str(exc),
            )
            return
        await client.views_open(trigger_id=trigger, view=view)

    @app.view(MODAL_ADD_TODO)
    async def handle_add_modal_submit(ack, view, context, client=None) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        response_url = _view_response_url(view)
        valid_selection, selected_list_id = submitted_list_id(view)
        if not valid_selection:
            await ack(
                response_action="errors",
                errors={
                    LIST_BLOCK_ID: (
                        "Choose an available personal list."
                    )
                },
            )
            return
        title = submitted_modal_title(view).strip()
        if not is_valid_title(title):
            await ack(
                response_action="errors",
                errors={TITLE_BLOCK_ID: TITLE_ERROR},
            )
            return
        if db is None:
            await ack()
            return
        current_owner = await owner(db, team, user, create=False)
        if selected_list_id is not None:
            valid_selected, _ = await _resolve_owned_list(
                db,
                current_owner,
                selected_list_id,
            )
            if not valid_selected:
                await ack(
                    response_action="errors",
                    errors={LIST_BLOCK_ID: LIST_UNAVAILABLE_MESSAGE},
                )
                return
        due_date, due_time = submitted_due_fields(view)
        alert_enabled = submitted_due_alert_enabled(view)
        if not (due_date and due_time):
            try:
                parse_deadline(due_date, due_time, None)
            except ValueError as exc:
                await ack(
                    response_action="errors",
                    errors={DUE_DATE_BLOCK_ID: str(exc)},
                )
                return
        due_at = None
        stored_due_date = None
        slack_due_alert = None
        if due_date or due_time or alert_enabled:
            zone = await _saved_zone_for(db, team, user)
            if zone is None:
                continuation: dict = {
                    "route": "add",
                    "draft": {
                        "request_id": metadata["request_id"],
                        "title": title,
                        "due_date": due_date,
                        "due_time": due_time,
                        "alert_enabled": alert_enabled,
                    },
                    "page": metadata.get("page", 0),
                }
                if selected_list_id is not None:
                    continuation["list_id"] = selected_list_id
                timezone_view = _settings_continuation_view(
                    team,
                    user,
                    continuation,
                )
                if timezone_view is None:
                    await ack(
                        response_action="errors",
                        errors={
                            DUE_DATE_BLOCK_ID: CONTINUATION_TOO_LARGE_MESSAGE
                        },
                    )
                    return
                if response_url is not None:
                    timezone_view = _with_response_url(
                        timezone_view,
                        {"response_url": response_url},
                    )
                await ack(
                    response_action="update",
                    view=timezone_view,
                )
                return
            try:
                deadline = parse_deadline(due_date, due_time, zone)
            except ValueError as exc:
                await ack(
                    response_action="errors",
                    errors={DUE_DATE_BLOCK_ID: str(exc)},
                )
                return
            due_at = deadline["due_at"]
            stored_due_date = deadline["due_date"]
            if stored_due_date is not None and alert_enabled:
                await ack(
                    response_action="errors",
                    errors={DUE_ALERT_BLOCK_ID: DATE_ONLY_ALERT_ERROR},
                )
                return
            if alert_enabled:
                if due_at is None or due_at <= slack_delivery.current_utc():
                    await ack(
                        response_action="errors",
                        errors={DUE_ALERT_BLOCK_ID: SLACK_ALERT_DUE_ERROR},
                    )
                    return
                slack_due_alert = {
                    "enabled": True,
                    "team": team,
                    "recipient": user,
                    "due_at": due_at,
                }
        await ack(response_action="clear")
        account_owner = await owner(db, team, user, create=True)
        try:
            await asyncio.to_thread(
                capture,
                db,
                account_owner,
                metadata["request_id"],
                title,
                list_id=selected_list_id,
                due_at=due_at,
                due_date=stored_due_date,
                slack_due_alert=slack_due_alert,
            )
        except TodoValidationError:
            return
        if client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                list_id=selected_list_id,
            )
        if respond is not None:
            await _send_lists(
                db,
                account_owner,
                metadata.get("page", 0),
                respond,
                replace=True,
            )

    @app.view(MODAL_SETTINGS)
    async def handle_settings_modal_submit(ack, view, context, client=None) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_settings_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            view_id = view.get("id") if isinstance(view, dict) else None
            if isinstance(view_id, str) and view_id:
                await ack(
                    response_action="update",
                    view=_settings_recovery_view(),
                )
            else:
                await ack()
            return
        response_url = _view_response_url(view)
        raw_timezone = submitted_timezone(view).strip()
        resolved = resolve_timezone(raw_timezone)
        if resolved is None:
            await ack(
                response_action="errors",
                errors={SETTINGS_TIMEZONE_BLOCK_ID: SETTINGS_TIMEZONE_ERROR},
            )
            return
        continuation = metadata["continuation"]
        if continuation is None:
            assignment_dm = submitted_assignment_dm(view)
            deadline_dm = (
                submitted_deadline_dm(view)
                if submitted_deadline_dm_present(view)
                else None
            )
            await ack()
            if db is None:
                return
            account_owner = await owner(db, team, user, create=True)
            try:
                await asyncio.to_thread(
                    save_personal_settings,
                    db,
                    account_owner,
                    resolved,
                    assignment_dm,
                    deadline_dm_enabled=deadline_dm,
                )
            except (TodoValidationError, ValueError):
                return
            try:
                await asyncio.to_thread(
                    slack_delivery.repair_habit_jobs,
                    db,
                    now=slack_delivery.current_utc(),
                )
            except Exception:
                pass
            try:
                await asyncio.to_thread(
                    slack_delivery.repair_shared_due_jobs,
                    db,
                    now=slack_delivery.current_utc(),
                )
            except Exception:
                pass
            if client is not None:
                await publish_home(client, db, team, user)
            return

        route = continuation["route"]
        view_id = view.get("id") if isinstance(view, dict) else None
        loading_update = (
            route != "today"
            and client is not None
            and isinstance(view_id, str)
            and bool(view_id)
        )
        if loading_update:
            await ack(response_action="update", view=_settings_loading_view())
        elif route == "today":
            await ack()
        if db is None:
            if loading_update:
                await client.views_update(
                    view_id=view_id,
                    view=_settings_unavailable_view(
                        "Setup unavailable",
                        "Personal settings are unavailable right now.",
                    ),
                )
            elif route != "today":
                await ack()
            return
        account_owner = await owner(db, team, user, create=True)
        try:
            await asyncio.to_thread(
                save_timezone,
                db,
                account_owner,
                resolved,
            )
        except (TodoValidationError, ValueError):
            if loading_update:
                await client.views_update(
                    view_id=view_id,
                    view=_settings_unavailable_view(
                        "Timezone not saved",
                        "Could not save your timezone. Try `/pbot settings` again.",
                    ),
                )
            elif route != "today":
                await ack(
                    response_action="errors",
                    errors={
                        SETTINGS_TIMEZONE_BLOCK_ID: (
                            "Could not save your timezone. Try again."
                        )
                    },
                )
            elif client is not None:
                await client.chat_postMessage(
                    channel=user,
                    text="Could not save your timezone. Try `/pbot settings` again.",
                )
            return
        try:
            await asyncio.to_thread(
                slack_delivery.repair_habit_jobs,
                db,
                now=slack_delivery.current_utc(),
            )
        except Exception:
            pass
        if route == "today":
            if client is not None:
                await _build_settings_continuation_target(
                    client,
                    db,
                    team,
                    user,
                    resolved,
                    continuation,
                )
            return
        target = await _build_settings_continuation_target(
            client,
            db,
            team,
            user,
            resolved,
            continuation,
        )
        if target is None:
            target = _settings_unavailable_view(
                "Setup unavailable",
                "This unfinished action is no longer available.",
            )
        elif response_url is not None and target.get("callback_id") is not None:
            target = _with_response_url(
                target,
                {"response_url": response_url},
            )
        if loading_update:
            await client.views_update(view_id=view_id, view=target)
        else:
            await ack(response_action="update", view=target)

    @app.view(MODAL_EDIT_TODO)
    async def handle_edit_modal_submit(ack, view, context, client=None) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_task_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        fields = submitted_edit_fields(view)
        due_controls_present = submitted_due_controls_present(view)
        alert_enabled = (
            due_controls_present
            and fields["status"] != "done"
            and submitted_due_alert_enabled(view)
        )
        errors = validate_edit_fields(
            fields["title"],
            fields["body"],
            fields["status"],
        )
        if due_controls_present and not (
            fields["due_date"] and fields["due_time"]
        ):
            try:
                parse_deadline(fields["due_date"], fields["due_time"], None)
            except ValueError as exc:
                errors[DUE_DATE_BLOCK_ID] = str(exc)
        if errors:
            await ack(response_action="errors", errors=errors)
            return
        if db is None:
            await ack()
            return
        account_owner = await owner(db, team, user, create=False)
        valid_context, _ = await _resolve_owned_list(
            db,
            account_owner,
            metadata.get("list_id"),
        )
        if not valid_context:
            await ack(
                response_action="errors",
                errors={EDIT_TITLE_BLOCK_ID: LIST_UNAVAILABLE_MESSAGE},
            )
            if client is not None:
                await publish_home(
                    client,
                    db,
                    team,
                    user,
                    list_id=metadata.get("list_id"),
                )
            return
        row = None
        if account_owner is not None:
            row = await asyncio.to_thread(
                owned_task,
                db,
                account_owner,
                metadata["task"],
                metadata["revision"],
            )
        if row is None:
            await ack(
                response_action="errors",
                errors={EDIT_TITLE_BLOCK_ID: STALE_TASK_ERROR},
            )
            await _refresh_task_views(
                db,
                client,
                team,
                user,
                account_owner,
                page=metadata["page"],
                source=metadata["source"],
                view_filter=metadata["filter"],
                respond=respond,
                list_id=metadata.get("list_id"),
            )
            return
        due_at = None
        stored_due_date = None
        slack_due_alert = None
        if due_controls_present:
            zone = await _timezone_for(db, account_owner)
            try:
                deadline = parse_deadline(
                    fields["due_date"],
                    fields["due_time"],
                    zone,
                )
            except ValueError as exc:
                await ack(
                    response_action="errors",
                    errors={DUE_DATE_BLOCK_ID: str(exc)},
                )
                return
            due_at = deadline["due_at"]
            stored_due_date = deadline["due_date"]
            if stored_due_date is not None and alert_enabled:
                await ack(
                    response_action="errors",
                    errors={DUE_ALERT_BLOCK_ID: DATE_ONLY_ALERT_ERROR},
                )
                return
            if alert_enabled and (
                due_at is None or due_at <= slack_delivery.current_utc()
            ):
                await ack(
                    response_action="errors",
                    errors={DUE_ALERT_BLOCK_ID: SLACK_ALERT_DUE_ERROR},
                )
                return
            if alert_enabled:
                slack_due_alert = {
                    "enabled": True,
                    "team": team,
                    "recipient": user,
                    "due_at": due_at,
                }
        await ack(response_action="clear")
        try:
            await asyncio.to_thread(
                edit_personal_task,
                db,
                account_owner,
                metadata["task"],
                metadata["revision"],
                title=fields["title"],
                body=fields["body"],
                due_at=due_at,
                due_date=stored_due_date,
                status=fields["status"],
                slack_due_alert=slack_due_alert,
                keep_due=not due_controls_present,
            )
        except TodoValidationError:
            pass
        await _refresh_task_views(
            db,
            client,
            team,
            user,
            account_owner,
            page=metadata["page"],
            source=metadata["source"],
            view_filter=metadata["filter"],
            respond=respond,
            list_id=metadata.get("list_id"),
        )

    @app.view(MODAL_DELETE_TODO)
    async def handle_delete_modal_submit(ack, view, context, client=None) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_task_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        if db is None:
            await ack()
            return
        account_owner = await owner(db, team, user, create=False)
        valid_context, _ = await _resolve_owned_list(
            db,
            account_owner,
            metadata.get("list_id"),
        )
        if not valid_context:
            await ack()
            if client is not None:
                await publish_home(
                    client,
                    db,
                    team,
                    user,
                    list_id=metadata.get("list_id"),
                )
            return
        row = None
        if account_owner is not None:
            row = await asyncio.to_thread(
                owned_task,
                db,
                account_owner,
                metadata["task"],
                metadata["revision"],
            )
        await ack()
        if row is not None:
            try:
                await asyncio.to_thread(
                    delete_personal_task,
                    db,
                    account_owner,
                    metadata["task"],
                    metadata["revision"],
                )
            except TodoValidationError:
                pass
        await _refresh_task_views(
            db,
            client,
            team,
            user,
            account_owner,
            page=metadata["page"],
            source=metadata["source"],
            view_filter=metadata["filter"],
            respond=respond,
            list_id=metadata.get("list_id"),
        )

    @app.view(MODAL_CREATE_LIST)
    async def handle_create_list_modal_submit(
        ack, view, context, client=None, respond=None
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_create_list_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        name = submitted_list_name(view)
        if not is_valid_list_name(name):
            await ack(
                response_action="errors",
                errors={LIST_NAME_BLOCK_ID: LIST_NAME_ERROR},
            )
            return
        if db is None:
            await ack()
            return
        account_owner = await owner(db, team, user, create=True)
        try:
            await asyncio.to_thread(create_personal_list, db, account_owner, name)
        except TodoValidationError as exc:
            await ack(
                response_action="errors",
                errors={LIST_NAME_BLOCK_ID: list_error_message(exc)},
            )
            return
        await ack()
        if client is not None:
            await publish_home(client, db, team, user)
        if respond is not None:
            await _send_lists(
                db, account_owner, metadata["page"], respond, replace=True
            )

    @app.view(MODAL_RENAME_LIST)
    async def handle_rename_list_modal_submit(
        ack, view, context, client=None, respond=None
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_rename_list_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        name = submitted_list_name(view)
        if not is_valid_list_name(name):
            await ack(
                response_action="errors",
                errors={LIST_NAME_BLOCK_ID: LIST_NAME_ERROR},
            )
            return
        if db is None:
            await ack()
            return
        account_owner = await owner(db, team, user, create=False)
        if account_owner is None:
            await ack(
                response_action="errors",
                errors={LIST_NAME_BLOCK_ID: LIST_NOT_FOUND_ERROR},
            )
            return
        try:
            await asyncio.to_thread(
                rename_personal_list,
                db,
                account_owner,
                metadata["list"],
                name,
            )
        except TodoValidationError as exc:
            await ack(
                response_action="errors",
                errors={LIST_NAME_BLOCK_ID: list_error_message(exc)},
            )
            return
        await ack()
        if client is not None:
            await publish_home(client, db, team, user)
        if respond is not None:
            await _send_lists(
                db, account_owner, metadata["page"], respond, replace=True
            )

    @app.view(MODAL_CONFIRM_LIST)
    async def handle_confirm_list_modal_submit(
        ack, view, context, client=None, respond=None
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_confirm_list_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        await ack()
        if db is None:
            return
        account_owner = await owner(db, team, user, create=False)
        if account_owner is not None:
            try:
                await asyncio.to_thread(
                    confirm_list_removal,
                    db,
                    account_owner,
                    metadata["list"],
                    metadata["revision"],
                    delete=metadata["delete"],
                )
            except TodoValidationError:
                pass
        if client is not None:
            await publish_home(client, db, team, user)
        if respond is not None:
            await _send_lists(
                db, account_owner, metadata["page"], respond, replace=True
            )

    @app.view(MODAL_MOVE_TODO)
    async def handle_move_todo_modal_submit(
        ack, view, context, client=None, respond=None
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_task_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        destination_id = submitted_move_destination(view)
        if db is None:
            await ack()
            return
        await ack()
        account_owner = await owner(db, team, user, create=False)
        valid_context, _ = await _resolve_owned_list(
            db,
            account_owner,
            metadata.get("list_id"),
        )
        if not valid_context:
            if client is not None:
                await publish_home(
                    client,
                    db,
                    team,
                    user,
                    list_id=metadata.get("list_id"),
                )
            if respond is not None and metadata["source"] == SOURCE_LIST:
                await _refresh_list(
                    db,
                    account_owner,
                    metadata["page"],
                    respond,
                    metadata["filter"],
                    list_id=metadata.get("list_id"),
                )
            return
        if destination_id is not None and account_owner is not None:
            try:
                await asyncio.to_thread(
                    move_personal_task,
                    db,
                    account_owner,
                    metadata["task"],
                    metadata["revision"],
                    destination_id,
                )
            except TodoValidationError:
                pass
        await _refresh_task_views(
            db,
            client,
            team,
            user,
            account_owner,
            page=metadata["page"],
            source=metadata["source"],
            view_filter=metadata["filter"],
            respond=respond,
            list_id=metadata.get("list_id"),
        )

    @app.action(ACTION_COMPLETE_TODO)
    async def handle_complete_todo(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_task_action_context(raw_value)
        if parsed is None:
            if client is not None:
                await publish_home(client, db, team, user)
            return
        todo_id, revision, page, source, view_filter, list_id = parsed
        account_owner = await owner(db, team, user, create=False)
        valid_list, _selected = await _resolve_owned_list(
            db,
            account_owner,
            list_id,
        )
        if account_owner is not None and valid_list:
            try:
                await asyncio.to_thread(
                    complete_personal,
                    db,
                    account_owner,
                    todo_id,
                    revision,
                )
            except TodoValidationError:
                pass
        await _refresh_task_views(
            db,
            client,
            team,
            user,
            account_owner,
            page=page,
            source=source,
            view_filter=view_filter,
            respond=respond,
            list_id=list_id,
        )
        await _refresh_return_task_view(
            db,
            client,
            account_owner,
            body,
            todo_id,
        )

    @app.action(ACTION_REOPEN_TODO)
    async def handle_reopen_todo(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_task_action_context(raw_value)
        if parsed is None:
            if client is not None:
                await publish_home(client, db, team, user)
            return
        todo_id, revision, page, source, view_filter, list_id = parsed
        account_owner = await owner(db, team, user, create=False)
        valid_list, _selected = await _resolve_owned_list(
            db,
            account_owner,
            list_id,
        )
        if account_owner is not None and valid_list:
            try:
                await asyncio.to_thread(
                    reopen_personal,
                    db,
                    account_owner,
                    todo_id,
                    revision,
                )
            except TodoValidationError:
                pass
        await _refresh_task_views(
            db,
            client,
            team,
            user,
            account_owner,
            page=page,
            source=source,
            view_filter=view_filter,
            respond=respond,
            list_id=list_id,
        )
        await _refresh_return_task_view(
            db,
            client,
            account_owner,
            body,
            todo_id,
        )

    @app.action(ACTION_TASK_FOCUS)
    async def handle_focus_todo(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        account_owner = await owner(db, team, user, create=False)
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_task_action_context(raw_value)
        if parsed is None or account_owner is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="This task is unavailable or no longer belongs to you.",
            )
            return
        todo_id, _revision, page, source, view_filter, list_id = parsed
        row = await asyncio.to_thread(
            owned_task,
            db,
            account_owner,
            todo_id,
        )
        if (
            row is None
            or row[1].get("scope") != "personal"
            or row[1].get("user_id") != account_owner
        ):
            await _refresh_task_views(
                db,
                client,
                team,
                user,
                account_owner,
                page=page,
                source=source,
                view_filter=view_filter,
                respond=respond,
                list_id=list_id,
            )
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=(
                    "This task is unavailable or no longer belongs to you. "
                    "Nothing was changed."
                ),
            )
            return
        request_id = _timer_action_request_id(team, user, body)
        try:
            await asyncio.to_thread(
                start_pomodoro,
                db,
                team,
                account_owner,
                user,
                request_id,
                "focus",
                None,
                slack_delivery.current_utc(),
                context={"kind": "personal_task", "task_id": todo_id},
            )
        except SlackPomodoroError as exc:
            await _send_timer_card(
                db,
                team,
                user,
                account_owner,
                respond,
                replace=True,
                client=client,
                body=body,
                notice=str(exc),
            )
            return
        await _send_timer_card(
            db,
            team,
            user,
            account_owner,
            respond,
            replace=True,
            client=client,
            body=body,
        )

    @app.action(ACTION_EDIT_TODO)
    async def handle_edit_todo(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        account_owner = await owner(db, team, user, create=False)
        raw_value = action.get("value") if isinstance(action, dict) else None
        await _open_task_modal(
            db,
            client,
            team,
            user,
            account_owner,
            kind="edit",
            raw_value=raw_value,
            body=body,
            respond=respond,
        )

    @app.action(ACTION_DELETE_TODO)
    async def handle_delete_todo(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        account_owner = await owner(db, team, user, create=False)
        raw_value = action.get("value") if isinstance(action, dict) else None
        await _open_task_modal(
            db,
            client,
            team,
            user,
            account_owner,
            kind="delete",
            raw_value=raw_value,
            body=body,
            respond=respond,
        )

    @app.action(ACTION_PREV_PAGE)
    @app.action(ACTION_NEXT_PAGE)
    async def handle_page_todos(
        ack,
        action,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_page_navigation_context(raw_value)
        if parsed is None:
            page, source, view_filter, list_id = (
                0,
                SOURCE_HOME,
                VIEW_ALL,
                None,
            )
        else:
            page, source, view_filter, list_id = parsed
        if source == SOURCE_HOME:
            if client is not None:
                await publish_home(
                    client,
                    db,
                    team,
                    user,
                    page=page,
                    view_filter=view_filter,
                    list_id=list_id,
                )
            return
        account_owner = await owner(db, team, user, create=False)
        await _refresh_list(
            db,
            account_owner,
            page,
            respond,
            view_filter,
            list_id=list_id,
        )

    @app.action(ACTION_FILTER_ALL)
    @app.action(ACTION_FILTER_TODAY)
    @app.action(ACTION_FILTER_OVERDUE)
    @app.action(ACTION_FILTER_COMPLETED)
    @app.action(ACTION_FILTER_HISTORY)
    async def handle_filter_todos(
        ack,
        action,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_filter_action_context(raw_value)
        if parsed is None:
            view_filter, page, source, list_id = (
                VIEW_ALL,
                0,
                SOURCE_HOME,
                None,
            )
        else:
            view_filter, page, source, list_id = parsed
        if source == SOURCE_HOME:
            if client is not None:
                await publish_home(
                    client,
                    db,
                    team,
                    user,
                    page=page,
                    view_filter=view_filter,
                    list_id=list_id,
                )
            return
        account_owner = await owner(db, team, user, create=False)
        await _refresh_list(
            db,
            account_owner,
            page,
            respond,
            view_filter,
            list_id=list_id,
        )

    @app.action(ACTION_FILTER_LIST)
    async def handle_filter_todos_by_list(
        ack,
        action,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        selected = (
            action.get("selected_option")
            if isinstance(action, dict)
            else None
        )
        raw_value = (
            selected.get("value")
            if isinstance(selected, dict)
            else None
        )
        parsed = parse_filter_action_context(raw_value)
        if parsed is None:
            if client is not None:
                await publish_home(client, db, team, user)
            return
        view_filter, page, source, list_id = parsed
        if source == SOURCE_HOME:
            if client is not None:
                await publish_home(
                    client,
                    db,
                    team,
                    user,
                    page=page,
                    view_filter=view_filter,
                    list_id=list_id,
                )
            return
        account_owner = await owner(db, team, user, create=False)
        await _refresh_list(
            db,
            account_owner,
            page,
            respond,
            view_filter,
            list_id=list_id,
        )

    @app.action(ACTION_OPEN_TIMEZONE_SETUP)
    async def handle_open_timezone_setup(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if client is None:
            await _notify_settings_continuation_issue(
                client,
                user,
                respond,
                "Time zone setup is unavailable right now.",
            )
            return
        trigger = _trigger_id(body)
        if trigger is None:
            await _notify_settings_continuation_issue(
                client,
                user,
                respond,
                "Couldn't open time zone setup. Try again.",
            )
            return
        view = body.get("view") if isinstance(body, dict) else None
        container = body.get("container") if isinstance(body, dict) else None
        from_modal = (
            isinstance(container, dict)
            and container.get("type") == "view"
            and isinstance(view, dict)
            and view.get("type") == "modal"
        )
        if from_modal:
            continuation = _modal_timezone_continuation(view, team, user)
            if continuation is None:
                await _notify_settings_continuation_issue(
                    client,
                    user,
                    respond,
                    (
                        "Couldn't preserve this draft for time zone setup. "
                        "Nothing was changed."
                    ),
                )
                return
            settings_view = _settings_continuation_view(
                team,
                user,
                continuation,
            )
            if settings_view is None:
                await _notify_settings_continuation_issue(
                    client,
                    user,
                    respond,
                )
                return
            response_url = _view_response_url(view)
            if response_url is not None:
                settings_view = _with_response_url(
                    settings_view,
                    {"response_url": response_url},
                )
            await client.views_push(trigger_id=trigger, view=settings_view)
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        continuation = _timezone_action_continuation(raw_value)
        settings_view = _settings_continuation_view(
            team,
            user,
            continuation,
        )
        if settings_view is None:
            settings_view = _settings_continuation_view(
                team,
                user,
                {"route": "today", "draft": {}},
            )
        if settings_view is None:
            await _notify_settings_continuation_issue(
                client,
                user,
                respond,
            )
            return
        await client.views_open(trigger_id=trigger, view=settings_view)

    @app.options(LIST_ACTION_ID)
    async def handle_add_list_options(ack, body, context) -> None:
        team, user = verified_slack_identity(context)
        query = body.get("value") if isinstance(body, dict) else ""
        query = query.strip().lower() if isinstance(query, str) else ""
        options: list[dict] = []
        if db is not None:
            account_owner = await owner(db, team, user, create=False)
            lists = await _personal_lists_for(db, account_owner)
            options = personal_list_options(lists)
        if query:
            options = [
                option
                for option in options
                if query
                in str(
                    option["text"].get("text") or ""
                ).lower()
            ]
        await ack(options=options[:100])

    @app.options(ACTION_FILTER_LIST)
    async def handle_filter_list_options(ack, body, context) -> None:
        team, user = verified_slack_identity(context)
        block_id = body.get("block_id") if isinstance(body, dict) else None
        parsed = parse_list_filter_block_id(block_id)
        query = body.get("value") if isinstance(body, dict) else ""
        query = query.strip().lower() if isinstance(query, str) else ""
        options: list[dict] = []
        if parsed is not None and db is not None:
            source, page, view_filter = parsed
            account_owner = await owner(db, team, user, create=False)
            lists = await _personal_lists_for(db, account_owner)
            options = filter_list_options(
                lists,
                source,
                page,
                view_filter,
            )
        if query:
            options = [
                option
                for option in options
                if query
                in str(
                    option["text"].get("text") or ""
                ).lower()
            ]
        await ack(options=options[:100])

    @app.action(ACTION_MOVE_TODO)
    async def handle_move_todo(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        account_owner = await owner(db, team, user, create=False)
        await _open_move_modal(
            db,
            client,
            team,
            user,
            account_owner,
            raw_value,
            body,
            respond,
        )

    @app.action(ACTION_OPEN_LIST)
    async def handle_open_list(
        ack,
        action,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_list_action_value(raw_value)
        account_owner = await owner(db, team, user, create=False)
        if parsed is None:
            await _send_lists(
                db,
                account_owner,
                0,
                respond,
                replace=True,
            )
            return
        list_id, _revision, _page = parsed
        if respond is not None:
            await _refresh_list(
                db,
                account_owner,
                0,
                respond,
                VIEW_ALL,
                list_id=list_id,
            )
        elif client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                list_id=list_id,
            )

    @app.action(ACTION_ADD_TO_LIST)
    async def handle_add_to_list(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Personal tasks are unavailable right now.",
            )
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_list_action_value(raw_value)
        account_owner = await owner(db, team, user, create=False)
        if parsed is None:
            await _send_lists(
                db,
                account_owner,
                0,
                respond,
                replace=True,
            )
            return
        list_id, _revision, page = parsed
        valid_list, _selected = await _resolve_owned_list(
            db,
            account_owner,
            list_id,
        )
        if not valid_list:
            if respond is not None:
                await _refresh_list(
                    db,
                    account_owner,
                    0,
                    respond,
                    VIEW_ALL,
                    list_id=list_id,
                )
            elif client is not None:
                await publish_home(
                    client,
                    db,
                    team,
                    user,
                    list_id=list_id,
                )
            return
        zone = await _timezone_for(db, account_owner)
        await _open_add_modal(
            client,
            team,
            user,
            _trigger_id(body),
            "",
            respond,
            timezone=zone,
            db=db,
            list_id=list_id,
            page=page,
            body=body,
        )

    @app.action(ACTION_CREATE_LIST)
    async def handle_create_list(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed_page = parse_list_page_action(raw_value)
        page = 0 if parsed_page is None else parsed_page
        trigger = _trigger_id(body)
        if client is None or trigger is None:
            if db is not None:
                account_owner = await owner(db, team, user, create=False)
                await _send_lists(db, account_owner, page, respond, replace=True)
            return
        await _open_view(
            client,
            trigger,
            create_list_modal_view(team, user, page),
            body,
        )

    @app.action(ACTION_RENAME_LIST)
    async def handle_rename_list(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        account_owner = await owner(db, team, user, create=False)
        await _open_rename_list(
            db,
            client,
            team,
            user,
            account_owner,
            raw_value,
            body,
            respond,
        )

    @app.action(ACTION_CLEAR_LIST)
    async def handle_clear_list(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        account_owner = await owner(db, team, user, create=False)
        await _open_list_confirmation(
            db,
            client,
            team,
            user,
            account_owner,
            raw_value,
            body,
            respond,
            delete=False,
        )

    @app.action(ACTION_DELETE_LIST)
    async def handle_delete_list(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        account_owner = await owner(db, team, user, create=False)
        await _open_list_confirmation(
            db,
            client,
            team,
            user,
            account_owner,
            raw_value,
            body,
            respond,
            delete=True,
        )

    @app.action(ACTION_PREV_LIST_PAGE)
    @app.action(ACTION_NEXT_LIST_PAGE)
    async def handle_page_lists(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed_page = parse_list_page_action(raw_value)
        page = 0 if parsed_page is None else parsed_page
        account_owner = await owner(db, team, user, create=False)
        await _send_lists(db, account_owner, page, respond, replace=True)

    @app.view(MODAL_CREATE_REMINDER)
    async def handle_create_reminder_modal_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_create_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        if db is None:
            await ack()
            return
        account_owner = await owner(db, team, user, create=False)
        zone = await _timezone_for(db, account_owner)
        now = slack_delivery.current_utc()
        fields = submitted_reminder_fields(view)
        draft = reminder_metadata_draft(raw_metadata)
        if not fields.get("mode"):
            fields["mode"] = draft.get("mode", "")
        if not fields.get("weekday"):
            fields["weekday"] = draft.get("weekday", "")
        title, schedule, _when, errors = validate_reminder_fields(
            fields, zone, now
        )
        if errors:
            await ack(response_action="errors", errors=errors)
            return
        await ack()
        try:
            await asyncio.to_thread(
                slack_delivery.create_standalone_reminder,
                db,
                team=team,
                account=account_owner,
                recipient=user,
                request_id=metadata["request_id"],
                title=title,
                schedule=schedule,
                timezone=zone,
                now=now,
            )
        except SlackReminderError:
            pass
        if client is not None:
            await publish_home(client, db, team, user)
        if respond is not None:
            await _send_reminders(
                db,
                team,
                user,
                account_owner,
                metadata["page"],
                respond,
                replace=True,
                status_filter=metadata.get("status_filter", "all"),
            )

    @app.view(MODAL_EDIT_REMINDER)
    async def handle_edit_reminder_modal_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_reminder_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        if db is None:
            await ack()
            return
        account_owner = await owner(db, team, user, create=False)
        item = None
        if account_owner is not None:
            item = await asyncio.to_thread(
                slack_delivery.get_standalone_reminder,
                db,
                team,
                account_owner,
                user,
                metadata["reminder"],
                metadata["revision"],
            )
        if item is None:
            await ack(
                response_action="errors",
                errors={REMINDER_TITLE_BLOCK_ID: STALE_REMINDER_ERROR},
            )
            if respond is not None:
                await _refresh_reminders_after_stale(
                    db,
                    team,
                    user,
                    metadata["page"],
                    respond,
                    status_filter=metadata.get("status_filter", "all"),
                )
            return
        zone = await _timezone_for(db, account_owner) or item.get("timezone")
        now = slack_delivery.current_utc()
        fields = submitted_reminder_fields(view)
        draft = reminder_metadata_draft(raw_metadata)
        if not fields.get("mode"):
            fields["mode"] = draft.get("mode", "")
        if not fields.get("weekday"):
            fields["weekday"] = draft.get("weekday", "")
        title, schedule, _when, errors = validate_reminder_fields(
            fields, zone, now
        )
        if errors:
            await ack(response_action="errors", errors=errors)
            return
        await ack()
        updated = None
        try:
            updated = await asyncio.to_thread(
                slack_delivery.update_standalone_reminder,
                db,
                team=team,
                account=account_owner,
                recipient=user,
                reminder_id=metadata["reminder"],
                revision=metadata["revision"],
                title=title,
                schedule=schedule,
                timezone=zone,
                now=now,
            )
        except SlackReminderError:
            pass
        if client is not None:
            await publish_home(client, db, team, user)
        if respond is not None:
            if updated is not None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    replace_original=True,
                    text="Reminder updated.",
                    blocks=reminder_details_blocks(
                        updated,
                        team,
                        user,
                        metadata["page"],
                        status_filter=metadata.get("status_filter", "all"),
                    ),
                )
            else:
                await _send_reminders(
                    db,
                    team,
                    user,
                    account_owner,
                    metadata["page"],
                    respond,
                    replace=True,
                    status_filter=metadata.get("status_filter", "all"),
                )

    @app.view(MODAL_DELETE_REMINDER)
    async def handle_delete_reminder_modal_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_reminder_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        if db is None:
            await ack()
            return
        account_owner = await owner(db, team, user, create=False)
        await ack()
        if account_owner is not None:
            try:
                await asyncio.to_thread(
                    slack_delivery.delete_standalone_reminder,
                    db,
                    team=team,
                    account=account_owner,
                    recipient=user,
                    reminder_id=metadata["reminder"],
                    revision=metadata["revision"],
                )
            except SlackReminderError:
                pass
        if client is not None:
            await publish_home(client, db, team, user)
        if respond is not None:
            await _send_reminders(
                db,
                team,
                user,
                account_owner,
                metadata["page"],
                respond,
                replace=True,
                status_filter=metadata.get("status_filter", "all"),
            )

    @app.view(MODAL_PAUSE_REMINDER)
    async def handle_pause_reminder_modal_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_reminder_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        if db is None:
            await ack()
            return
        account_owner = await owner(db, team, user, create=False)
        item = None
        if account_owner is not None:
            item = await asyncio.to_thread(
                slack_delivery.get_standalone_reminder,
                db,
                team,
                account_owner,
                user,
                metadata["reminder"],
                metadata["revision"],
            )
        if item is None:
            await ack(
                response_action="errors",
                errors={PAUSE_DATE_BLOCK_ID: STALE_REMINDER_ERROR},
            )
            if respond is not None:
                await _refresh_reminders_after_stale(
                    db,
                    team,
                    user,
                    metadata["page"],
                    respond,
                    status_filter=metadata.get("status_filter", "all"),
                )
            return
        zone = await _timezone_for(db, account_owner) or item.get("timezone")
        now = slack_delivery.current_utc()
        date_value, time_value = submitted_pause_fields(view)
        until, error = validate_pause_fields(date_value, time_value, zone, now)
        if until is None:
            await ack(
                response_action="errors",
                errors={
                    PAUSE_DATE_BLOCK_ID: error
                    or "Choose a future pause date and time."
                },
            )
            return
        await ack()
        updated = None
        try:
            updated = await asyncio.to_thread(
                slack_delivery.pause_standalone_reminder,
                db,
                team=team,
                account=account_owner,
                recipient=user,
                reminder_id=metadata["reminder"],
                revision=metadata["revision"],
                until=until,
                now=now,
            )
        except SlackReminderError:
            pass
        if client is not None:
            await publish_home(client, db, team, user)
        if respond is not None:
            if updated is not None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    replace_original=True,
                    text="Reminder paused.",
                    blocks=reminder_details_blocks(
                        updated,
                        team,
                        user,
                        metadata["page"],
                        status_filter=metadata.get("status_filter", "all"),
                    ),
                )
            else:
                await _send_reminders(
                    db,
                    team,
                    user,
                    account_owner,
                    metadata["page"],
                    respond,
                    replace=True,
                    status_filter=metadata.get("status_filter", "all"),
                )

    @app.action(MODE_ACTION_ID)
    async def handle_reminder_mode_change(
        ack,
        action,
        view,
        context,
        client=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        modal_view = (
            view
            if isinstance(view, dict)
            else body.get("view") if isinstance(body, dict) else None
        )
        modal_context = _reminder_modal_context(modal_view, team, user)
        if modal_context is None:
            return
        callback_id, metadata = modal_context
        selected = (
            action.get("selected_option")
            if isinstance(action, dict)
            else None
        )
        mode = (
            selected.get("value")
            if isinstance(selected, dict)
            else None
        )
        if mode not in SCHEDULE_MODES:
            return
        zone = await _reminder_modal_zone(
            db,
            team,
            user,
            callback_id,
            metadata,
        )
        if zone is None:
            return
        fields = reminder_form_values(modal_view, mode_override=mode)
        try:
            updated = rebuild_reminder_modal_view(modal_view, zone, fields)
        except SlackReminderError:
            return
        view_id = _reminder_modal_view_id(modal_view, body)
        if client is None or view_id is None or updated is None:
            return
        response_url = _view_response_url(modal_view)
        if response_url is not None:
            updated = _with_response_url(
                updated,
                {"response_url": response_url},
            )
        await client.views_update(view_id=view_id, view=updated)

    @app.action(ACTION_PREVIEW_REMINDER)
    async def handle_preview_reminder(
        ack,
        action,
        view,
        context,
        client=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        modal_view = (
            view
            if isinstance(view, dict)
            else body.get("view") if isinstance(body, dict) else None
        )
        modal_context = _reminder_modal_context(modal_view, team, user)
        if modal_context is None:
            return
        callback_id, metadata = modal_context
        zone = await _reminder_modal_zone(
            db,
            team,
            user,
            callback_id,
            metadata,
        )
        if zone is None:
            return
        fields = reminder_form_values(modal_view)
        draft = reminder_metadata_draft(
            modal_view.get("private_metadata")
            if isinstance(modal_view, dict)
            else None
        )
        if not fields.get("mode"):
            fields["mode"] = draft.get("mode", "")
        if not fields.get("weekday"):
            fields["weekday"] = draft.get("weekday", "")
        now = slack_delivery.current_utc()
        _title, schedule, when, errors = validate_reminder_fields(
            fields,
            zone,
            now,
        )
        preview_text = None
        error_text = None
        if errors:
            error_text = "\n".join(dict.fromkeys(errors.values()))
        elif schedule is None or when is None:
            error_text = "Choose a valid future schedule."
        else:
            try:
                preview_text = reminder_preview_text(
                    schedule,
                    zone,
                    when,
                )
            except SlackReminderError as exc:
                error_text = str(exc)
        try:
            updated = rebuild_reminder_modal_view(
                modal_view,
                zone,
                fields,
                preview_text=preview_text,
                error_text=error_text,
            )
        except SlackReminderError:
            return
        view_id = _reminder_modal_view_id(modal_view, body)
        if client is None or view_id is None or updated is None:
            return
        response_url = _view_response_url(modal_view)
        if response_url is not None:
            updated = _with_response_url(
                updated,
                {"response_url": response_url},
            )
        await client.views_update(view_id=view_id, view=updated)

    @app.action(ACTION_NEW_REMINDER)
    async def handle_new_reminder(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_page_action(raw_value)
        valid_page = (
            parsed is not None
            and parsed["team"] == team
            and parsed["user"] == user
        )
        page = parsed["page"] if valid_page else 0
        status_filter = parsed["status_filter"] if valid_page else "all"
        trigger = _trigger_id(body)
        request_id = _slack_request_id(team, user, trigger)
        zone = await _saved_zone_for(db, team, user)
        if zone is None:
            if client is None or trigger is None or request_id is None:
                if respond is not None:
                    await _respond_private(
                        respond,
                        response_type="ephemeral",
                        text=REMINDER_TIMEZONE_REQUIRED_MESSAGE,
                    )
                return
            view = _settings_continuation_view(
                team,
                user,
                {
                    "route": "remind",
                    "draft": {
                        "request_id": request_id,
                        "title": "",
                    },
                    "page": page,
                    "status_filter": status_filter,
                },
            )
            if view is None:
                if respond is not None:
                    await _respond_private(
                        respond,
                        response_type="ephemeral",
                        text=CONTINUATION_TOO_LARGE_MESSAGE,
                    )
                return
            await _open_view(client, trigger, view, body)
            return
        if client is None or trigger is None or request_id is None:
            if respond is not None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Couldn't open the reminder form. Try again.",
                )
            return
        await _open_view(
            client,
            trigger,
            create_reminder_modal_view(
                team,
                user,
                request_id,
                zone,
                page=page,
                status_filter=status_filter,
            ),
            body,
        )

    @app.action(ACTION_SHOW_REMINDER)
    async def handle_show_reminder(
        ack,
        action,
        context,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = _trusted_reminder_action(raw_value, team, user)
        if parsed is None:
            await _refresh_reminders_after_stale(db, team, user, 0, respond)
            return
        account_owner, item = await _reminder_for_action(
            db, team, user, parsed
        )
        if item is None:
            await _refresh_reminders_after_stale(
                db,
                team,
                user,
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        blocks = reminder_details_blocks(
            item,
            team,
            user,
            parsed["page"],
            status_filter=parsed["status_filter"],
        )
        await _respond_private(
            respond,
            response_type="ephemeral",
            replace_original=True,
            text="Private reminder.",
            blocks=blocks,
        )

    @app.action(ACTION_EDIT_REMINDER)
    async def handle_edit_reminder(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = _trusted_reminder_action(raw_value, team, user)
        if parsed is None:
            await _refresh_reminders_after_stale(db, team, user, 0, respond)
            return
        account_owner, item = await _reminder_for_action(
            db, team, user, parsed
        )
        if item is None:
            await _refresh_reminders_after_stale(
                db,
                team,
                user,
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        trigger = _trigger_id(body)
        if client is None or trigger is None:
            await _send_reminder_details(
                db,
                team,
                user,
                account_owner,
                parsed["reminder"],
                parsed["revision"],
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        zone = await _timezone_for(db, account_owner) or item["timezone"]
        await _open_view(
            client,
            trigger,
            edit_reminder_modal_view(
                team,
                user,
                item,
                zone,
                page=parsed["page"],
            ),
            body,
        )

    @app.action(ACTION_DUPLICATE_REMINDER)
    async def handle_duplicate_reminder(
        ack,
        action,
        context,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = _trusted_reminder_action(raw_value, team, user)
        if parsed is None:
            await _refresh_reminders_after_stale(db, team, user, 0, respond)
            return
        account_owner, item = await _reminder_for_action(
            db, team, user, parsed
        )
        if item is None or account_owner is None:
            await _refresh_reminders_after_stale(
                db,
                team,
                user,
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        try:
            duplicated = await asyncio.to_thread(
                slack_delivery.duplicate_standalone_reminder,
                db,
                team=team,
                account=account_owner,
                recipient=user,
                reminder_id=parsed["reminder"],
                revision=parsed["revision"],
                now=slack_delivery.current_utc(),
            )
        except SlackReminderError:
            await _refresh_reminders_after_stale(
                db,
                team,
                user,
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        blocks = reminder_details_blocks(
            duplicated,
            team,
            user,
            parsed["page"],
            status_filter=parsed["status_filter"],
        )
        await _respond_private(
            respond,
            response_type="ephemeral",
            replace_original=True,
            text="Reminder duplicated.",
            blocks=blocks,
        )

    @app.action(ACTION_PAUSE_REMINDER)
    async def handle_pause_reminder(
        ack,
        action,
        context,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = _trusted_reminder_action(raw_value, team, user)
        if parsed is None:
            await _refresh_reminders_after_stale(db, team, user, 0, respond)
            return
        account_owner, item = await _reminder_for_action(
            db, team, user, parsed
        )
        if item is None or account_owner is None:
            await _refresh_reminders_after_stale(
                db,
                team,
                user,
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        try:
            updated = await asyncio.to_thread(
                slack_delivery.pause_standalone_reminder,
                db,
                team=team,
                account=account_owner,
                recipient=user,
                reminder_id=parsed["reminder"],
                revision=parsed["revision"],
                now=slack_delivery.current_utc(),
            )
        except SlackReminderError:
            await _refresh_reminders_after_stale(
                db,
                team,
                user,
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        await _respond_private(
            respond,
            response_type="ephemeral",
            replace_original=True,
            text="Reminder paused.",
            blocks=reminder_details_blocks(
                updated,
                team,
                user,
                parsed["page"],
                status_filter=parsed["status_filter"],
            ),
        )

    @app.action(ACTION_PAUSE_UNTIL_REMINDER)
    async def handle_pause_until_reminder(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = _trusted_reminder_action(raw_value, team, user)
        if parsed is None:
            await _refresh_reminders_after_stale(db, team, user, 0, respond)
            return
        account_owner, item = await _reminder_for_action(
            db, team, user, parsed
        )
        if item is None or account_owner is None:
            await _refresh_reminders_after_stale(
                db,
                team,
                user,
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        trigger = _trigger_id(body)
        if client is None or trigger is None:
            await _send_reminder_details(
                db,
                team,
                user,
                account_owner,
                parsed["reminder"],
                parsed["revision"],
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        zone = await _timezone_for(db, account_owner) or item["timezone"]
        await _open_view(
            client,
            trigger,
            pause_until_modal_view(
                team,
                user,
                item,
                zone,
                page=parsed["page"],
            ),
            body,
        )

    @app.action(ACTION_RESUME_REMINDER)
    async def handle_resume_reminder(
        ack,
        action,
        context,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = _trusted_reminder_action(raw_value, team, user)
        if parsed is None:
            await _refresh_reminders_after_stale(db, team, user, 0, respond)
            return
        account_owner, item = await _reminder_for_action(
            db, team, user, parsed
        )
        if item is None or account_owner is None:
            await _refresh_reminders_after_stale(
                db,
                team,
                user,
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        try:
            updated = await asyncio.to_thread(
                slack_delivery.resume_standalone_reminder,
                db,
                team=team,
                account=account_owner,
                recipient=user,
                reminder_id=parsed["reminder"],
                revision=parsed["revision"],
                now=slack_delivery.current_utc(),
            )
        except SlackReminderError:
            await _refresh_reminders_after_stale(
                db,
                team,
                user,
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        await _respond_private(
            respond,
            response_type="ephemeral",
            replace_original=True,
            text="Reminder resumed.",
            blocks=reminder_details_blocks(
                updated,
                team,
                user,
                parsed["page"],
                status_filter=parsed["status_filter"],
            ),
        )

    @app.action(ACTION_DELETE_REMINDER)
    async def handle_delete_reminder(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = _trusted_reminder_action(raw_value, team, user)
        if parsed is None:
            await _refresh_reminders_after_stale(db, team, user, 0, respond)
            return
        account_owner, item = await _reminder_for_action(
            db, team, user, parsed
        )
        if item is None or account_owner is None:
            await _refresh_reminders_after_stale(
                db,
                team,
                user,
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        trigger = _trigger_id(body)
        if client is None or trigger is None:
            await _send_reminder_details(
                db,
                team,
                user,
                account_owner,
                parsed["reminder"],
                parsed["revision"],
                parsed["page"],
                respond,
                status_filter=parsed["status_filter"],
            )
            return
        await _open_view(
            client,
            trigger,
            delete_reminder_modal_view(
                team,
                user,
                item,
                page=parsed["page"],
            ),
            body,
        )

    @app.action(ACTION_BACK_TO_REMINDERS)
    @app.action(ACTION_PREV_REMINDER_PAGE)
    @app.action(ACTION_NEXT_REMINDER_PAGE)
    @app.action(ACTION_FILTER_ALL_REMINDERS)
    @app.action(ACTION_FILTER_ACTIVE_REMINDERS)
    @app.action(ACTION_FILTER_PAUSED_REMINDERS)
    @app.action(ACTION_FILTER_FINISHED_REMINDERS)
    async def handle_reminder_page(
        ack,
        action,
        context,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        action_id = (
            action.get("action_id")
            if isinstance(action, dict)
            else None
        )
        filter_by_action = {
            ACTION_FILTER_ALL_REMINDERS: "all",
            ACTION_FILTER_ACTIVE_REMINDERS: "active",
            ACTION_FILTER_PAUSED_REMINDERS: "paused",
            ACTION_FILTER_FINISHED_REMINDERS: "finished",
        }
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_page_action(raw_value)
        if (
            parsed is None
            or parsed["team"] != team
            or parsed["user"] != user
        ):
            page = 0
            status_filter = "all"
        else:
            page = parsed["page"]
            status_filter = parsed["status_filter"]
        if action_id in filter_by_action:
            page = 0
            status_filter = filter_by_action[action_id]
        await _refresh_reminders_after_stale(
            db,
            team,
            user,
            page,
            respond,
            status_filter=status_filter,
        )

    @app.action(ACTION_OPEN_NOTIFICATION)
    async def handle_open_notification(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        await ack()
        try:
            team, user = verified_slack_identity(context)
        except ValueError:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_notification_action(raw_value)
        if (
            parsed is None
            or parsed["team"] != team
            or parsed["user"] != user
        ):
            return
        trigger = _trigger_id(body)
        if client is None or trigger is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Couldn't open this item. Refresh and try again.",
            )
            return
        view = await _notification_open_view(
            db, team, user, parsed, client=client
        )
        await client.views_open(trigger_id=trigger, view=view)

    @app.action(ACTION_HABIT_DM_COMPLETE)
    @app.action(ACTION_HABIT_DM_SKIP)
    async def handle_habit_notification_mark(
        ack,
        action,
        context,
        body=None,
        client=None,
    ) -> None:
        await ack()
        try:
            team, user = verified_slack_identity(context)
        except ValueError:
            return
        action_id = (
            action.get("action_id")
            if isinstance(action, dict)
            else None
        )
        if action_id == ACTION_HABIT_DM_COMPLETE:
            mode = "complete"
        elif action_id == ACTION_HABIT_DM_SKIP:
            mode = "skip"
        else:
            return
        raw_value = (
            action.get("value")
            if isinstance(action, dict)
            else None
        )
        parsed = parse_notification_action(raw_value)
        if (
            parsed is None
            or parsed["kind"] != "habit"
            or parsed["team"] != team
            or parsed["user"] != user
        ):
            return
        prompted_day = date.fromisoformat(parsed["occurrence"])
        unavailable_text, unavailable_blocks = (
            _habit_unavailable_dm(prompted_day)
        )
        if db is None:
            await _update_habit_dm_message(
                client,
                body,
                user,
                unavailable_text,
                unavailable_blocks,
            )
            return
        account_owner = await owner(db, team, user, create=False)
        habit = None
        if account_owner is not None:
            habit = await asyncio.to_thread(
                get_habit,
                db,
                account_owner,
                parsed["source_id"],
            )
        if habit is None:
            await _update_habit_dm_message(
                client,
                body,
                user,
                unavailable_text,
                unavailable_blocks,
            )
            return
        zone = await asyncio.to_thread(
            habit_saved_timezone,
            db,
            account_owner,
        )
        if zone is None:
            name = escape_slack_text(habit.get("name") or "Habit")
            text = (
                f"Habit check-in for {prompted_day.isoformat()}: {name}\n"
                "Set your timezone with `/pbot settings` to check in. "
                "Nothing was changed."
            )
            await _update_habit_dm_message(
                client,
                body,
                user,
                text,
                [
                    {
                        "type": "section",
                        "text": {"type": "mrkdwn", "text": text},
                    }
                ],
            )
            if client is not None:
                await publish_home(
                    client,
                    db,
                    team,
                    user,
                    section=VIEW_HABITS,
                )
            return
        now = slack_delivery.current_utc()
        if now.tzinfo is None:
            now = now.replace(tzinfo=ZoneInfo("UTC"))
        local_today = now.astimezone(ZoneInfo(zone)).date()
        if prompted_day > local_today:
            name = escape_slack_text(habit.get("name") or "Habit")
            text = (
                f"Habit check-in for {prompted_day.isoformat()}: {name}\n"
                "This check-in is in the future; nothing was changed."
            )
            await _update_habit_dm_message(
                client,
                body,
                user,
                text,
                [
                    {
                        "type": "section",
                        "text": {"type": "mrkdwn", "text": text},
                    }
                ],
            )
            return
        expected_revision = parsed.get("revision")
        current = habit
        if expected_revision is not None:
            try:
                current = await asyncio.to_thread(
                    mark_habit,
                    db,
                    account_owner,
                    parsed["source_id"],
                    prompted_day,
                    mode,
                    expected_revision,
                    timezone=zone,
                    now=now,
                    team=team,
                    recipient=user,
                )
            except SlackHabitError:
                current = await asyncio.to_thread(
                    get_habit,
                    db,
                    account_owner,
                    parsed["source_id"],
                )
        if current is None:
            await _update_habit_dm_message(
                client,
                body,
                user,
                unavailable_text,
                unavailable_blocks,
            )
            return
        text, blocks = habit_checkin_blocks(
            current,
            team=team,
            user=user,
            prompted_day=prompted_day,
            timezone=zone,
            today=local_today,
        )
        await _update_habit_dm_message(
            client,
            body,
            user,
            text,
            blocks,
        )
        if client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                section=VIEW_HABITS,
            )

    @app.action(ACTION_SHOW_HABITS)
    async def handle_show_habits(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_habit_action(raw_value, require_habit=False)
        page = 0
        if parsed is not None and (
            parsed["team"] != team or parsed["user"] != user
        ):
            page = 0
        elif parsed is not None:
            page = parsed["page"]
        container = body.get("container") if isinstance(body, dict) else None
        from_home = isinstance(container, dict) and container.get("type") == "view"
        if from_home and client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                section=VIEW_HABITS,
                habit_page=page,
            )
            return
        account_owner = await owner(db, team, user, create=False)
        if respond is not None:
            await _send_habits(
                db,
                team,
                user,
                account_owner,
                page,
                respond,
                replace=True,
            )
        elif client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                section=VIEW_HABITS,
                habit_page=page,
            )

    @app.action(ACTION_ADD_HABIT)
    async def handle_add_habit(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_habit_action(raw_value, require_habit=False)
        page = (
            parsed["page"]
            if parsed is not None
            and parsed["team"] == team
            and parsed["user"] == user
            else 0
        )
        trigger_id = _trigger_id(body)
        request_id = _slack_request_id(team, user, trigger_id)
        if client is None or trigger_id is None or request_id is None:
            await _refresh_habits(
                client,
                db,
                team,
                user,
                await owner(db, team, user, create=False),
                page,
                respond,
                body,
            )
            return
        account_owner = await owner(db, team, user, create=False)
        zone = (
            await asyncio.to_thread(
                habit_saved_timezone,
                db,
                account_owner,
            )
            if account_owner is not None
            else None
        )
        await _open_view(
            client,
            trigger_id,
            create_habit_modal_view(
                team,
                user,
                request_id,
                page,
                timezone=zone,
            ),
            body,
        )

    @app.action(ACTION_PREV_HABIT_PAGE)
    @app.action(ACTION_NEXT_HABIT_PAGE)
    @app.action(ACTION_BACK_TO_HABITS)
    async def handle_habit_pages(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_habit_action(raw_value, require_habit=False)
        if (
            parsed is None
            or parsed["team"] != team
            or parsed["user"] != user
        ):
            page = 0
        else:
            page = parsed["page"]
        account_owner = await owner(db, team, user, create=False)
        await _refresh_habits(
            client,
            db,
            team,
            user,
            account_owner,
            page,
            respond,
            body,
        )

    @app.action(ACTION_SHOW_HABIT)
    async def handle_show_habit(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_habit_action(raw_value)
        account_owner = await owner(db, team, user, create=False)
        if (
            parsed is None
            or parsed["team"] != team
            or parsed["user"] != user
        ):
            await _refresh_habits(
                client,
                db,
                team,
                user,
                account_owner,
                0,
                respond,
                body,
            )
            return
        await _refresh_habit_detail_or_list(
            client,
            db,
            team,
            user,
            account_owner,
            parsed,
            respond,
            body,
        )

    @app.action(ACTION_EDIT_HABIT)
    async def handle_edit_habit(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_habit_action(raw_value)
        account_owner = await owner(db, team, user, create=False)
        if (
            parsed is None
            or parsed["team"] != team
            or parsed["user"] != user
            or account_owner is None
        ):
            await _refresh_habits(
                client,
                db,
                team,
                user,
                account_owner,
                0,
                respond,
                body,
            )
            return
        habit = await asyncio.to_thread(
            get_habit,
            db,
            account_owner,
            parsed["habit"],
            parsed["revision"],
        )
        trigger_id = _trigger_id(body)
        if habit is None or client is None or trigger_id is None:
            await _refresh_habits(
                client,
                db,
                team,
                user,
                account_owner,
                parsed["page"],
                respond,
                body,
            )
            return
        zone = await asyncio.to_thread(
            habit_saved_timezone, db, account_owner
        )
        await _open_view(
            client,
            trigger_id,
            edit_habit_modal_view(
                team,
                user,
                habit,
                parsed["page"],
                timezone=zone,
            ),
            body,
        )

    @app.action(ACTION_DELETE_HABIT)
    async def handle_delete_habit(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_habit_action(raw_value)
        account_owner = await owner(db, team, user, create=False)
        if (
            parsed is None
            or parsed["team"] != team
            or parsed["user"] != user
            or account_owner is None
        ):
            await _refresh_habits(
                client,
                db,
                team,
                user,
                account_owner,
                0,
                respond,
                body,
            )
            return
        habit = await asyncio.to_thread(
            get_habit,
            db,
            account_owner,
            parsed["habit"],
            parsed["revision"],
        )
        trigger_id = _trigger_id(body)
        if habit is None or client is None or trigger_id is None:
            await _refresh_habits(
                client,
                db,
                team,
                user,
                account_owner,
                parsed["page"],
                respond,
                body,
            )
            return
        await _open_view(
            client,
            trigger_id,
            delete_habit_modal_view(
                team,
                user,
                habit,
                parsed["page"],
            ),
            body,
        )

    @app.action(ACTION_MARK_HABIT)
    async def handle_mark_habit(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_mark_action(raw_value)
        account_owner = await owner(db, team, user, create=False)
        if (
            parsed is None
            or parsed["team"] != team
            or parsed["user"] != user
            or account_owner is None
        ):
            await _refresh_habits(
                client,
                db,
                team,
                user,
                account_owner,
                0,
                respond,
                body,
            )
            return
        try:
            updated = await asyncio.to_thread(
                mark_habit,
                db,
                account_owner,
                parsed["habit"],
                parsed["day"],
                parsed["mode"],
                parsed["revision"],
                now=slack_delivery.current_utc(),
                team=team,
                recipient=user,
            )
        except SlackHabitError:
            await _refresh_habits(
                client,
                db,
                team,
                user,
                account_owner,
                parsed["page"],
                respond,
                body,
            )
            return
        if parsed.get("surface") == "list":
            await _refresh_habits(
                client,
                db,
                team,
                user,
                account_owner,
                parsed["page"],
                respond,
                body,
            )
            return
        zone = await asyncio.to_thread(
            habit_saved_timezone, db, account_owner
        )
        blocks = habit_detail_blocks(
            updated,
            team=team,
            user=user,
            page=parsed["page"],
            timezone=zone,
            today=_habit_today_for(zone),
        )
        container = body.get("container") if isinstance(body, dict) else None
        from_home = isinstance(container, dict) and container.get("type") == "view"
        if from_home and client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                section=VIEW_HABITS,
                habit_page=parsed["page"],
                habit_id=str(updated["_id"]),
            )
        elif respond is not None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                replace_original=True,
                text="Habit updated.",
                blocks=blocks,
            )
        elif client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                section=VIEW_HABITS,
                habit_page=parsed["page"],
                habit_id=str(updated["_id"]),
            )

    @app.action(ACTION_PREV_DATE_HABIT)
    async def handle_previous_habit_date(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_habit_action(raw_value)
        account_owner = await owner(db, team, user, create=False)
        if (
            parsed is None
            or parsed["team"] != team
            or parsed["user"] != user
            or account_owner is None
        ):
            await _refresh_habits(
                client,
                db,
                team,
                user,
                account_owner,
                0,
                respond,
                body,
            )
            return
        habit = await asyncio.to_thread(
            get_habit,
            db,
            account_owner,
            parsed["habit"],
            parsed["revision"],
        )
        trigger_id = _trigger_id(body)
        if habit is None or client is None or trigger_id is None:
            await _refresh_habits(
                client,
                db,
                team,
                user,
                account_owner,
                parsed["page"],
                respond,
                body,
            )
            return
        await _open_view(
            client,
            trigger_id,
            previous_habit_modal_view(
                team,
                user,
                habit,
                parsed["page"],
            ),
            body,
        )

    @app.view(MODAL_CREATE_HABIT)
    async def handle_create_habit_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_habit_modal_metadata(
            raw_metadata, require_request=True
        )
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        name, description = submitted_habit_fields(view)
        reminder = submitted_reminder_time(view)
        errors: dict[str, str] = {}
        clean_name = name.strip()
        if (
            not clean_name
            or len(clean_name) > 100
            or "\n" in clean_name
            or "\r" in clean_name
        ):
            errors[NAME_BLOCK_ID] = NAME_ERROR
        if len(description.strip()) > 800:
            errors[DESCRIPTION_BLOCK_ID] = DESCRIPTION_ERROR
        try:
            clean_reminder = parse_reminder_time(reminder)
        except SlackHabitError:
            clean_reminder = None
            errors[REMINDER_BLOCK_ID] = REMINDER_TIME_ERROR
        if errors:
            await ack(response_action="errors", errors=errors)
            return
        if db is None:
            await ack()
            return
        existing_owner = await owner(db, team, user, create=False)
        zone = (
            await asyncio.to_thread(
                habit_saved_timezone,
                db,
                existing_owner,
            )
            if existing_owner is not None
            else None
        )
        if clean_reminder is not None and zone is None:
            draft = {
                "request_id": metadata["request_id"],
                "name": clean_name,
                "description": description.strip(),
            }
            if clean_reminder:
                draft["reminder_time"] = clean_reminder
            timezone_view = _settings_continuation_view(
                team,
                user,
                {
                    "route": "habit",
                    "draft": draft,
                    "page": metadata["page"],
                },
            )
            if timezone_view is None:
                await ack(
                    response_action="errors",
                    errors={
                        REMINDER_BLOCK_ID: CONTINUATION_TOO_LARGE_MESSAGE
                    },
                )
                return
            response_url = _view_response_url(view)
            if response_url is not None:
                timezone_view = _with_response_url(
                    timezone_view,
                    {"response_url": response_url},
                )
            await ack(
                response_action="update",
                view=timezone_view,
            )
            return
        await ack()
        account_owner = await owner(db, team, user, create=True)
        try:
            await asyncio.to_thread(
                create_habit,
                db,
                account_owner,
                metadata["request_id"],
                name,
                description,
                reminder_time=clean_reminder,
                team=team,
                recipient=user,
                now=slack_delivery.current_utc(),
            )
        except SlackHabitError:
            pass
        if client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                section=VIEW_HABITS,
                habit_page=metadata["page"],
            )
        if respond is not None:
            await _send_habits(
                db,
                team,
                user,
                account_owner,
                metadata["page"],
                respond,
                replace=True,
            )

    @app.view(MODAL_EDIT_HABIT)
    async def handle_edit_habit_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_habit_modal_metadata(raw_metadata, require_habit=True)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        name, description = submitted_habit_fields(view)
        reminder = submitted_reminder_time(view)
        errors: dict[str, str] = {}
        clean_name = name.strip()
        if (
            not clean_name
            or len(clean_name) > 100
            or "\n" in clean_name
            or "\r" in clean_name
        ):
            errors[NAME_BLOCK_ID] = NAME_ERROR
        if len(description.strip()) > 800:
            errors[DESCRIPTION_BLOCK_ID] = DESCRIPTION_ERROR
        try:
            clean_reminder = parse_reminder_time(reminder)
        except SlackHabitError:
            clean_reminder = None
            errors[REMINDER_BLOCK_ID] = REMINDER_TIME_ERROR
        if clean_reminder is not None and db is not None:
            existing_owner = await owner(db, team, user, create=False)
            if existing_owner is None or await asyncio.to_thread(
                habit_saved_timezone, db, existing_owner
            ) is None:
                errors[REMINDER_BLOCK_ID] = HABIT_TIMEZONE_REQUIRED_MESSAGE
        if errors:
            await ack(response_action="errors", errors=errors)
            return
        await ack()
        if db is None:
            return
        account_owner = await owner(db, team, user, create=False)
        if account_owner is not None:
            try:
                await asyncio.to_thread(
                    update_habit,
                    db,
                    account_owner,
                    metadata["habit"],
                    metadata["revision"],
                    name=name,
                    description=description,
                    description_supplied=True,
                    reminder_time=reminder,
                    reminder_supplied=True,
                    team=team,
                    recipient=user,
                    now=slack_delivery.current_utc(),
                )
            except SlackHabitError:
                pass
        if client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                section=VIEW_HABITS,
                habit_page=metadata["page"],
            )
        if respond is not None:
            await _send_habits(
                db,
                team,
                user,
                account_owner,
                metadata["page"],
                respond,
                replace=True,
            )

    @app.view(MODAL_DELETE_HABIT)
    async def handle_delete_habit_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_habit_modal_metadata(raw_metadata, require_habit=True)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        await ack()
        if db is None:
            return
        account_owner = await owner(db, team, user, create=False)
        if account_owner is not None:
            try:
                await asyncio.to_thread(
                    delete_habit,
                    db,
                    account_owner,
                    metadata["habit"],
                    metadata["revision"],
                )
            except SlackHabitError:
                pass
        if client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                section=VIEW_HABITS,
                habit_page=metadata["page"],
            )
        if respond is not None:
            await _send_habits(
                db,
                team,
                user,
                account_owner,
                metadata["page"],
                respond,
                replace=True,
            )

    @app.view(MODAL_PREVIOUS_HABIT)
    async def handle_previous_habit_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_habit_modal_metadata(raw_metadata, require_habit=True)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        selected_day, mode = submitted_previous_fields(view)
        errors: dict[str, str] = {}
        if selected_day is None:
            errors[PREV_DATE_BLOCK_ID] = "Choose a valid local date."
        if mode not in ("complete", "skip", "incomplete"):
            errors[PREV_MODE_BLOCK_ID] = "Choose complete, skip, or incomplete."
        if db is None:
            await ack()
            return
        account_owner = await owner(db, team, user, create=False)
        zone = (
            await asyncio.to_thread(
                habit_saved_timezone, db, account_owner
            )
            if account_owner is not None
            else None
        )
        if zone is None:
            errors[PREV_DATE_BLOCK_ID] = HABIT_TIMEZONE_REQUIRED_MESSAGE
        elif selected_day is not None:
            local_today = slack_delivery.current_utc().astimezone(
                ZoneInfo(zone)
            ).date()
            if selected_day > local_today:
                errors[PREV_DATE_BLOCK_ID] = (
                    "Habit records cannot be in the future."
                )
        if errors:
            await ack(response_action="errors", errors=errors)
            return
        await ack()
        if account_owner is None:
            return
        updated = None
        try:
            updated = await asyncio.to_thread(
                mark_habit,
                db,
                account_owner,
                metadata["habit"],
                selected_day,
                mode,
                metadata["revision"],
                timezone=zone,
                now=slack_delivery.current_utc(),
                team=team,
                recipient=user,
            )
        except SlackHabitError:
            pass
        if client is not None:
            await publish_home(
                client,
                db,
                team,
                user,
                section=VIEW_HABITS,
                habit_page=metadata["page"],
                habit_id=metadata["habit"],
            )
        if respond is not None:
            if updated is not None:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    replace_original=True,
                    text="Habit updated.",
                    blocks=habit_detail_blocks(
                        updated,
                        team=team,
                        user=user,
                        page=metadata["page"],
                        timezone=zone,
                    ),
                )
            else:
                await _send_habits(
                    db,
                    team,
                    user,
                    account_owner,
                    metadata["page"],
                    respond,
                    replace=True,
                )

    @app.action(ACTION_TIMER_REFRESH)
    async def handle_refresh_timer(
        ack,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        account_owner = await owner(db, team, user, create=False)
        await _send_timer_card(
            db,
            team,
            user,
            account_owner,
            respond,
            replace=True,
            client=client,
            body=body,
        )

    @app.action(ACTION_START_TIMER)
    async def handle_start_timer(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_timer_action(raw_value)
        mode = parsed.get("mode") if parsed is not None else None
        if (
            parsed is None
            or parsed["team"] != team
            or parsed["user"] != user
            or mode not in ("focus", "break")
        ):
            account_owner = await owner(db, team, user, create=False)
            await _send_timer_card(
                db,
                team,
                user,
                account_owner,
                respond,
                replace=True,
                client=client,
                body=body,
            )
            return
        account_owner = await owner(db, team, user, create=True)
        request_id = _timer_action_request_id(team, user, body)
        try:
            await asyncio.to_thread(
                start_pomodoro,
                db,
                team,
                account_owner,
                user,
                request_id,
                mode,
                None,
                slack_delivery.current_utc(),
            )
        except SlackPomodoroError:
            pass
        await _send_timer_card(
            db,
            team,
            user,
            account_owner,
            respond,
            replace=True,
            client=client,
            body=body,
        )

    @app.action(ACTION_NEXT_PHASE_TIMER)
    async def handle_next_phase_timer(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_timer_action(raw_value)
        account_owner = await owner(db, team, user, create=False)
        if (
            parsed is None
            or parsed["team"] != team
            or parsed["user"] != user
            or parsed["session_id"] is None
            or parsed["phase_id"] is None
            or parsed["revision"] is None
            or account_owner is None
        ):
            await _send_timer_card(
                db,
                team,
                user,
                account_owner,
                respond,
                replace=True,
                client=client,
                body=body,
            )
            return
        request_id = _timer_action_request_id(team, user, body)
        try:
            await asyncio.to_thread(
                start_next_phase,
                db,
                team,
                account_owner,
                user,
                parsed["session_id"],
                parsed["phase_id"],
                parsed["revision"],
                request_id,
                slack_delivery.current_utc(),
            )
        except SlackPomodoroError:
            pass
        await _send_timer_card(
            db,
            team,
            user,
            account_owner,
            respond,
            replace=True,
            client=client,
            body=body,
        )

    @app.action(ACTION_PAUSE_TIMER)
    async def handle_pause_timer(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        await _transition_timer_and_respond(
            db,
            client,
            team,
            user,
            parse_timer_action(raw_value),
            "pause",
            respond,
            body,
        )

    @app.action(ACTION_RESUME_TIMER)
    async def handle_resume_timer(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        await _transition_timer_and_respond(
            db,
            client,
            team,
            user,
            parse_timer_action(raw_value),
            "resume",
            respond,
            body,
        )

    @app.action(ACTION_EXTEND_TIMER)
    async def handle_extend_timer(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        await _transition_timer_and_respond(
            db,
            client,
            team,
            user,
            parse_timer_action(raw_value),
            "extend",
            respond,
            body,
            minutes=5,
        )

    @app.action(ACTION_STOP_TIMER)
    async def handle_stop_timer(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        await _transition_timer_and_respond(
            db,
            client,
            team,
            user,
            parse_timer_action(raw_value),
            "stop",
            respond,
            body,
        )

    @app.action(ACTION_RESTART_TIMER)
    async def handle_restart_timer(
        ack,
        action,
        context,
        client=None,
        respond=None,
        body=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        await _transition_timer_and_respond(
            db,
            client,
            team,
            user,
            parse_timer_action(raw_value),
            "restart",
            respond,
            body,
        )

    @app.action(ACTION_AUTO_CYCLE_TIMER)
    async def handle_auto_cycle_timer(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_timer_action(raw_value)
        account_owner = await owner(db, team, user, create=False)
        if (
            parsed is None
            or parsed["team"] != team
            or parsed["user"] != user
            or account_owner is None
        ):
            await _send_timer_card(
                db,
                team,
                user,
                account_owner,
                respond,
                replace=True,
                client=client,
                body=body,
            )
            return
        zone = await asyncio.to_thread(
            habit_saved_timezone, db, account_owner
        )
        timer = await asyncio.to_thread(
            get_timer,
            db,
            team,
            account_owner,
            now=slack_delivery.current_utc(),
            timezone=zone,
        )
        trigger_id = _trigger_id(body)
        if (
            timer.get("session_id") != parsed["session_id"]
            or timer.get("phase_id") != parsed["phase_id"]
            or timer.get("revision") != parsed["revision"]
            or client is None
            or trigger_id is None
        ):
            await _send_timer_card(
                db,
                team,
                user,
                account_owner,
                respond,
                replace=True,
                client=client,
                body=body,
            )
            return
        await _open_view(
            client,
            trigger_id,
            cycle_modal_view(team, user, timer),
            body,
        )

    @app.action(ACTION_RETURN_TO_TASK_TIMER)
    async def handle_return_to_task_timer(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None:
            return
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_timer_action(raw_value)
        account_owner = await owner(db, team, user, create=False)
        if (
            parsed is None
            or parsed["team"] != team
            or parsed["user"] != user
            or account_owner is None
        ):
            await _send_timer_card(
                db,
                team,
                user,
                account_owner,
                respond,
                replace=True,
                client=client,
                body=body,
            )
            return
        timer = await asyncio.to_thread(
            peek_timer,
            db,
            team,
            account_owner,
        )
        row = None
        timer_context = timer.get("context")
        if (
            isinstance(timer_context, dict)
            and timer_context.get("kind") == "personal_task"
        ):
            task_id = timer_context.get("task_id")
            if isinstance(task_id, str):
                row = await asyncio.to_thread(
                    owned_task,
                    db,
                    account_owner,
                    task_id,
                )
        if (
            row is not None
            and row[1].get("scope") == "personal"
            and row[1].get("user_id") == account_owner
        ):
            view = return_to_task_modal_view(row[0], row[1])
        else:
            view = _notification_unavailable_view("todo")
        trigger = _trigger_id(body)
        if client is None or trigger is None:
            await _send_timer_card(
                db,
                team,
                user,
                account_owner,
                respond,
                replace=True,
                client=client,
                body=body,
            )
            return
        await client.views_open(trigger_id=trigger, view=view)

    @app.view(MODAL_CONFIGURE_CYCLE)
    async def handle_configure_cycle_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = view.get("private_metadata") if isinstance(view, dict) else None
        metadata = parse_timer_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        enabled, focus_raw, break_raw = submitted_cycle_fields(view)
        errors: dict[str, str] = {}
        try:
            focus_minutes = _command_minutes(focus_raw)
            if focus_minutes is None:
                raise SlackPomodoroError(TIMER_ERROR)
        except SlackPomodoroError:
            focus_minutes = None
            errors["pomodoro_focus_minutes_block"] = TIMER_ERROR
        try:
            break_minutes = _command_minutes(break_raw)
            if break_minutes is None:
                raise SlackPomodoroError(TIMER_ERROR)
        except SlackPomodoroError:
            break_minutes = None
            errors["pomodoro_break_minutes_block"] = TIMER_ERROR
        if errors:
            await ack(response_action="errors", errors=errors)
            return
        await ack()
        if db is None:
            return
        account_owner = await owner(db, team, user, create=False)
        if account_owner is not None:
            zone = await asyncio.to_thread(
                habit_saved_timezone, db, account_owner
            )
            try:
                await asyncio.to_thread(
                    apply_auto_cycle,
                    db,
                    team,
                    account_owner,
                    session_id=metadata["session_id"],
                    phase_id=metadata["phase_id"],
                    revision=metadata["revision"],
                    enabled=enabled,
                    focus_minutes=focus_minutes,
                    break_minutes=break_minutes,
                    now=slack_delivery.current_utc(),
                    timezone=zone,
                )
            except SlackPomodoroError:
                pass
        if client is not None:
            await _send_timer_card(
                db,
                team,
                user,
                account_owner,
                None,
                client=client,
            )
        if respond is not None:
            await _send_timer_card(
                db,
                team,
                user,
                account_owner,
                respond,
                replace=True,
                client=client,
            )

    @app.view(MODAL_START_LABEL_TIMER)
    async def handle_start_label_timer_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        metadata = parse_label_timer_metadata(
            view.get("private_metadata") if isinstance(view, dict) else None
        )
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        try:
            label = normalize_context_label(submitted_label(view))
        except SlackPomodoroError as exc:
            await ack(response_action="errors", errors={LABEL_BLOCK_ID: str(exc)})
            return
        await ack(response_action="clear")
        await _start_timer_and_respond(
            db,
            team,
            user,
            metadata["request_id"],
            "focus",
            None,
            None,
            context={"kind": "label", "label": label},
            client=client,
        )

    @app.view(MODAL_SHARED_CREATE)
    async def handle_shared_create_list_submit(
        ack,
        view,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        metadata = parse_shared_list_modal_metadata(
            view.get("private_metadata") if isinstance(view, dict) else None
        )
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        name = submitted_shared_list_name(view)
        if not is_valid_list_name(name):
            await ack(
                response_action="errors",
                errors={LIST_NAME_BLOCK_ID: LIST_NAME_ERROR},
            )
            return
        if db is None or client is None:
            await ack()
            return
        try:
            policy = await authorize_shared(
                client, db, team, metadata["channel"], user
            )
            created_list = await asyncio.to_thread(
                create_shared_list,
                db,
                team,
                metadata["channel"],
                user,
                name,
            )
        except SharedDenied:
            await ack(
                response_action="errors",
                errors={LIST_NAME_BLOCK_ID: SHARED_DENIED_MESSAGE},
            )
            return
        except SharedError as exc:
            await ack(
                response_action="errors",
                errors={LIST_NAME_BLOCK_ID: str(exc)},
            )
            return
        draft = metadata.get("capture_draft")
        if draft is not None:
            lists = await asyncio.to_thread(
                all_shared_lists, db, team, metadata["channel"]
            )
            assignees = await _shared_capture_assignees(
                client, team, metadata["channel"], user, policy
            )
            account_owner = await owner(db, team, user, create=False)
            timezone = await _timezone_for(db, account_owner)
            try:
                resumed_view = capture_task_modal_view(
                    team,
                    user,
                    metadata["channel"],
                    draft["request_id"],
                    None,
                    draft.get("title") or "",
                    draft.get("body") or None,
                    lists,
                    selected_list_id=created_list["id"],
                    assignees=assignees,
                    timezone=timezone,
                    page=metadata["page"],
                )
            except SharedError as exc:
                await ack()
                await _notify_private(client, user, str(exc))
                return
            response_url = _view_response_url(view)
            if response_url is not None:
                resumed_view = _with_response_url(
                    resumed_view,
                    {"response_url": response_url},
                )
            await ack(response_action="update", view=resumed_view)
            return
        await ack()
        if respond is not None:
            await _send_shared_lists(
                client,
                db,
                team,
                user,
                metadata["channel"],
                metadata["page"],
                respond,
                replace=True,
            )

    @app.view(MODAL_SHARED_RENAME)
    async def handle_shared_rename_list_submit(
        ack,
        view,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        metadata = parse_shared_rename_metadata(
            view.get("private_metadata") if isinstance(view, dict) else None
        )
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        name = submitted_shared_list_name(view)
        if not is_valid_list_name(name):
            await ack(
                response_action="errors",
                errors={LIST_NAME_BLOCK_ID: LIST_NAME_ERROR},
            )
            return
        if db is None or client is None:
            await ack()
            return
        try:
            await authorize_shared(
                client, db, team, metadata["channel"], user
            )
            await asyncio.to_thread(
                rename_shared_list,
                db,
                team,
                metadata["channel"],
                metadata["list"],
                metadata["revision"],
                name,
            )
        except SharedDenied:
            await ack(
                response_action="errors",
                errors={LIST_NAME_BLOCK_ID: SHARED_DENIED_MESSAGE},
            )
            return
        except SharedError as exc:
            await ack(
                response_action="errors",
                errors={LIST_NAME_BLOCK_ID: str(exc)},
            )
            return
        await ack()
        if respond is not None:
            await _send_shared_lists(
                client,
                db,
                team,
                user,
                metadata["channel"],
                metadata["page"],
                respond,
                replace=True,
            )

    @app.view(MODAL_SHARED_CONFIRM)
    async def handle_shared_confirm_list_submit(
        ack,
        view,
        context,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        metadata = parse_shared_confirm_metadata(
            view.get("private_metadata") if isinstance(view, dict) else None
        )
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        await ack()
        if db is None or client is None:
            return
        try:
            await authorize_shared(
                client, db, team, metadata["channel"], user
            )
            _summary, parent = await asyncio.to_thread(
                shared_list_summary,
                db,
                team,
                metadata["channel"],
                metadata["list"],
            )
            if parent.get("creator") != user and not await is_workspace_admin(
                client, team, user
            ):
                raise SharedDenied(SHARED_DENIED_MESSAGE)
            await asyncio.to_thread(
                remove_shared_list,
                db,
                team,
                metadata["channel"],
                metadata["list"],
                metadata["revision"],
                delete=metadata["delete"],
            )
        except SharedDenied:
            await _notify_private(client, user, SHARED_DENIED_MESSAGE)
            return
        except SharedStale:
            await _notify_private(client, user, SHARED_STALE_MESSAGE)
            if respond is not None:
                await _send_shared_lists(
                    client,
                    db,
                    team,
                    user,
                    metadata["channel"],
                    metadata["page"],
                    respond,
                    replace=True,
                )
            return
        except SharedError:
            await _notify_private(
                client,
                user,
                "Shared list changed. Try `/pbot shared` again.",
            )
            return
        if respond is not None:
            await _send_shared_lists(
                client,
                db,
                team,
                user,
                metadata["channel"],
                metadata["page"],
                respond,
                replace=True,
            )

    @app.view(MODAL_SHARED_CAPTURE)
    async def handle_shared_capture_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        metadata = parse_shared_capture_metadata(
            view.get("private_metadata") if isinstance(view, dict) else None
        )
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        respond = _modal_responder(view)
        title, body, list_id = submitted_capture_fields(view)
        if not is_valid_title(title):
            await ack(
                response_action="errors",
                errors={CAPTURE_TITLE_BLOCK_ID: TITLE_ERROR},
            )
            return
        if len(title) + len(body or "") > 800:
            await ack(
                response_action="errors",
                errors={
                    CAPTURE_NOTES_BLOCK_ID: (
                        "Title and notes together must be at most 800 characters."
                    )
                },
            )
            return
        if db is None or client is None:
            await ack()
            return
        due_at = None
        due_date = None
        due_timezone = None
        due_alert_enabled = False
        if submitted_shared_deadline_controls_present(view):
            due_date_input, due_time, due_alert_enabled = (
                submitted_shared_deadline_fields(view)
            )
            account_owner = await owner(db, team, user, create=False)
            timezone = await _timezone_for(db, account_owner)
            due_at, due_date, deadline_errors = validate_shared_deadline_fields(
                due_date_input,
                due_time,
                due_alert_enabled,
                timezone,
                slack_delivery.current_utc(),
            )
            if deadline_errors:
                await ack(
                    response_action="errors",
                    errors=deadline_errors,
                )
                return
            due_timezone = (
                normalize_timezone(timezone)
                if isinstance(timezone, str)
                else None
            )
            if due_at is None:
                due_alert_enabled = False
        assignee = submitted_capture_assignee(view)
        try:
            policy = await authorize_shared(
                client, db, team, metadata["channel"], user
            )
        except SharedDenied:
            await ack()
            await _notify_private(client, user, SHARED_DENIED_MESSAGE)
            return
        except SharedError as exc:
            await ack()
            await _notify_private(client, user, str(exc))
            return
        lists = await asyncio.to_thread(
            all_shared_lists, db, team, metadata["channel"]
        )
        if not any(item.get("id") == list_id for item in lists):
            await ack(
                response_action="errors",
                errors={
                    DESTINATION_BLOCK_ID: (
                        "Choose an available shared list in this channel."
                    )
                },
            )
            return
        if assignee is not None and (
            policy.get("assignment_mode") == "self"
            and assignee != user
            or not await can_share(
                client, team, metadata["channel"], assignee, policy
            )
        ):
            await ack(
                response_action="errors",
                errors={
                    CAPTURE_ASSIGNEE_BLOCK_ID: (
                        "That member cannot be assigned in this channel."
                    )
                },
            )
            return
        await ack()
        try:
            result = await capture_shared_task(
                client,
                db,
                team,
                metadata["channel"],
                user,
                list_id,
                metadata["request_id"],
                title,
                body,
                due_at=due_at,
                due_date=due_date,
                due_timezone=due_timezone,
                due_alert_enabled=due_alert_enabled,
            )
        except SharedDenied:
            await _notify_private(client, user, SHARED_DENIED_MESSAGE)
            return
        except SharedError as exc:
            await _notify_private(client, user, str(exc))
            return
        if result.get("card_missing"):
            await _notify_private(client, user, CARD_MISSING_MESSAGE)
        task = result["task"]
        if assignee is not None and task.get("assignee") != assignee:
            task_id = str(task["_id"])
            try:
                await assign(
                    client,
                    db,
                    team,
                    metadata["channel"],
                    user,
                    task_id,
                    assignee,
                    task.get("revision", 0),
                )
            except SharedError:
                try:
                    await refresh_shared_task_card(
                        client,
                        db,
                        team,
                        metadata["channel"],
                        user,
                        task_id,
                    )
                except SharedError:
                    pass
                await _notify_private(
                    client,
                    user,
                    (
                        "The shared task was created, but its assignment "
                        "could not be completed. Assign it from the task card."
                    ),
                )
        if respond is not None:
            await _send_shared_lists(
                client,
                db,
                team,
                user,
                metadata["channel"],
                metadata.get("page", 0),
                respond,
                replace=True,
            )

    @app.view(MODAL_SHARED_SEARCH)
    async def handle_shared_search_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        metadata = parse_shared_search_metadata(
            view.get("private_metadata") if isinstance(view, dict) else None
        )
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        query = submitted_search_text(view)
        if not query:
            await ack(
                response_action="errors",
                errors={SEARCH_BLOCK_ID: "Enter text to search shared tasks."},
            )
            return
        if db is None or client is None:
            await ack()
            return
        try:
            results = await search_shared_tasks(
                client,
                db,
                team,
                metadata["channel"],
                user,
                query,
            )
        except SharedDenied:
            await ack(
                response_action="errors",
                errors={SEARCH_BLOCK_ID: SHARED_DENIED_MESSAGE},
            )
            return
        except SharedError as exc:
            await ack(
                response_action="errors",
                errors={SEARCH_BLOCK_ID: str(exc)},
            )
            return
        await ack(
            response_action="update",
            view=search_results_modal_view(results, query),
        )

    @app.view(MODAL_SHARED_EDIT)
    async def handle_shared_edit_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        metadata = parse_shared_task_metadata(
            view.get("private_metadata") if isinstance(view, dict) else None
        )
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        title, body, status = submitted_task_fields(view)
        errors = validate_edit_fields(title, body, status)
        if errors:
            await ack(response_action="errors", errors=errors)
            return
        if db is None or client is None:
            await ack()
            return
        deadline_kwargs: dict = {}
        if submitted_shared_deadline_controls_present(view):
            due_date_input, due_time, due_alert_enabled = (
                submitted_shared_deadline_fields(view)
            )
            row = await asyncio.to_thread(
                get_shared_task,
                db,
                team,
                metadata["channel"],
                metadata["task"],
            )
            if row is not None:
                current_task, _parent = row
                stored_zone = current_task.get("due_timezone")
                stored_zone = (
                    normalize_timezone(stored_zone)
                    if isinstance(stored_zone, str)
                    else None
                )
                account_owner = await owner(db, team, user, create=False)
                personal_zone = await _timezone_for(db, account_owner)
                timezone = stored_zone or personal_zone
                due_at, due_date, deadline_errors = validate_shared_deadline_fields(
                    due_date_input,
                    due_time,
                    due_alert_enabled,
                    timezone,
                    slack_delivery.current_utc(),
                )
                if deadline_errors:
                    await ack(
                        response_action="errors",
                        errors=deadline_errors,
                    )
                    return
                deadline_kwargs = {
                    "due_at": due_at,
                    "due_date": due_date,
                    "due_timezone": (
                        normalize_timezone(timezone)
                        if isinstance(timezone, str)
                        else None
                    ),
                    "due_alert_enabled": (
                        due_alert_enabled if due_at is not None else False
                    ),
                }
        await ack()
        try:
            result = await edit_shared_task(
                client,
                db,
                team,
                metadata["channel"],
                user,
                metadata["task"],
                metadata["revision"],
                title=title,
                body=body,
                status=status,
                **deadline_kwargs,
            )
        except SharedDenied:
            await _notify_private(client, user, SHARED_DENIED_MESSAGE)
            return
        except SharedStale:
            await _refresh_after_shared_stale(
                client,
                db,
                team,
                user,
                metadata["channel"],
                metadata["task"],
                metadata["source"],
            )
            return
        except SharedError as exc:
            await _notify_private(client, user, str(exc))
            return
        await _finish_shared_modal_result(
            client,
            db,
            team,
            user,
            metadata["source"],
            result,
        )

    @app.view(MODAL_SHARED_DELETE_TASK)
    async def handle_shared_delete_task_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        metadata = parse_shared_task_metadata(
            view.get("private_metadata") if isinstance(view, dict) else None
        )
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        await ack()
        if db is None or client is None:
            return
        try:
            result = await delete_shared_task(
                client,
                db,
                team,
                metadata["channel"],
                user,
                metadata["task"],
                metadata["revision"],
            )
        except SharedDenied:
            await _notify_private(client, user, SHARED_DENIED_MESSAGE)
            return
        except (SharedStale, SharedNotFound):
            await _refresh_after_shared_stale(
                client,
                db,
                team,
                user,
                metadata["channel"],
                metadata["task"],
                metadata["source"],
            )
            return
        except SharedError as exc:
            await _notify_private(client, user, str(exc))
            return
        await _finish_shared_modal_result(
            client,
            db,
            team,
            user,
            metadata["source"],
            result,
        )

    @app.view(MODAL_SHARED_ASSIGN)
    async def handle_shared_assign_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        metadata = parse_shared_assign_metadata(
            view.get("private_metadata") if isinstance(view, dict) else None
        )
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        assignee = submitted_assignee(view)
        if assignee is not None and not isinstance(assignee, str):
            await ack(
                response_action="errors",
                errors={ASSIGN_BLOCK_ID: "Choose a channel member."},
            )
            return
        if db is None or client is None:
            await ack()
            return
        await ack()
        try:
            await assign(
                client,
                db,
                team,
                metadata["channel"],
                user,
                metadata["task"],
                assignee,
                metadata["revision"],
            )
        except SharedDenied:
            await _notify_private(client, user, SHARED_DENIED_MESSAGE)
            return
        except SharedStale:
            await _refresh_after_shared_stale(
                client,
                db,
                team,
                user,
                metadata["channel"],
                metadata["task"],
                metadata["source"],
            )
            return
        except SharedError as exc:
            await _notify_private(client, user, str(exc))
            return
        await _finish_shared_modal_result(
            client,
            db,
            team,
            user,
            metadata["source"],
            None,
        )

    @app.action(ACTION_SHARED_OPEN)
    @app.action(ACTION_SHARED_PREV)
    @app.action(ACTION_SHARED_NEXT)
    async def handle_shared_navigation(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = _shared_page_value(raw_value)
        await ack()
        if parsed is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_STALE_MESSAGE,
            )
            return
        if parsed["source"] == "home":
            if db is not None and client is not None:
                await publish_home(
                    client,
                    db,
                    team,
                    user,
                    section=VIEW_ASSIGNED,
                    assigned_page=parsed["page"],
                )
            return
        channel = _action_channel(parsed, body, card=False)
        if channel is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_DENIED_MESSAGE,
            )
            return
        await _send_shared_lists(
            client,
            db,
            team,
            user,
            channel,
            parsed["page"],
            respond,
            replace=True,
        )

    @app.action(ACTION_SHARED_NEW_TASK)
    async def handle_shared_new_task(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_shared_action(raw_value)
        await ack()
        if parsed is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_STALE_MESSAGE,
            )
            return
        channel = _action_channel(parsed, body, card=False)
        trigger = _trigger_id(body)
        if (
            channel is None
            or db is None
            or client is None
            or trigger is None
        ):
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_DENIED_MESSAGE,
            )
            return
        request_id = _slack_request_id(team, user, trigger) or (
            f"slack:{uuid4().hex}"
        )
        try:
            policy, lists = await _shared_capture_lookup(
                client, db, team, channel, user
            )
        except SharedDenied:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_DENIED_MESSAGE,
            )
            return
        except SharedError:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Shared tasks are unavailable right now.",
            )
            return
        if not lists:
            try:
                view = create_shared_list_modal_view(
                    team,
                    user,
                    channel,
                    parsed["page"],
                    capture_draft={"request_id": request_id},
                )
            except SharedError as exc:
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text=str(exc),
                )
                return
            await _open_view(client, trigger, view, body)
            return
        try:
            view = await _shared_capture_view(
                client,
                db,
                team,
                user,
                channel,
                request_id,
                policy=policy,
                lists=lists,
                source_ts=None,
                title="",
                page=parsed["page"],
            )
        except SharedError as exc:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=str(exc),
            )
            return
        await _open_view(client, trigger, view, body)

    @app.action(ACTION_SHARED_CREATE)
    @app.action(ACTION_SHARED_SEARCH)
    async def handle_shared_open_modal(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = _shared_page_value(raw_value)
        await ack()
        if parsed is None or parsed["source"] != "list":
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_STALE_MESSAGE,
            )
            return
        channel = _action_channel(parsed, body, card=False)
        trigger = _trigger_id(body)
        if (
            channel is None
            or db is None
            or client is None
            or trigger is None
        ):
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_DENIED_MESSAGE,
            )
            return
        try:
            await authorize_shared(client, db, team, channel, user)
        except SharedDenied:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_DENIED_MESSAGE,
            )
            return
        except SharedError:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Shared lists are unavailable right now.",
            )
            return
        action_id = action.get("action_id") if isinstance(action, dict) else ""
        if action_id == ACTION_SHARED_CREATE:
            view = create_shared_list_modal_view(
                team, user, channel, parsed["page"]
            )
        else:
            view = search_modal_view(
                team, user, channel, parsed["page"]
            )
        await _open_view(client, trigger, view, body)

    @app.action(ACTION_SHARED_RENAME)
    @app.action(ACTION_SHARED_CLEAR)
    @app.action(ACTION_SHARED_DELETE)
    async def handle_shared_list_modal(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_shared_action(raw_value)
        await ack()
        if (
            parsed is None
            or "list" not in parsed
            or "revision" not in parsed
        ):
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_STALE_MESSAGE,
            )
            return
        channel = _action_channel(parsed, body, card=False)
        trigger = _trigger_id(body)
        if (
            channel is None
            or db is None
            or client is None
            or trigger is None
        ):
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_DENIED_MESSAGE,
            )
            return
        try:
            await authorize_shared(client, db, team, channel, user)
            summary, parent = await asyncio.to_thread(
                shared_list_summary,
                db,
                team,
                channel,
                parsed["list"],
            )
        except SharedDenied:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_DENIED_MESSAGE,
            )
            return
        except SharedError:
            await _send_shared_lists(
                client,
                db,
                team,
                user,
                channel,
                parsed["page"],
                respond,
                replace=True,
            )
            return
        if summary["revision"] != parsed["revision"]:
            await _send_shared_lists(
                client,
                db,
                team,
                user,
                channel,
                parsed["page"],
                respond,
                replace=True,
            )
            return
        action_id = action.get("action_id") if isinstance(action, dict) else ""
        if action_id == ACTION_SHARED_RENAME:
            view = rename_shared_list_modal_view(
                team,
                user,
                channel,
                parsed["list"],
                summary["name"],
                summary["revision"],
                parsed["page"],
            )
        else:
            if parent.get("creator") != user and not await is_workspace_admin(
                client, team, user
            ):
                await _respond_private(
                    respond,
                    response_type="ephemeral",
                    text="Only the list creator or a workspace admin can do that.",
                )
                return
            view = confirm_shared_list_modal_view(
                team,
                user,
                channel,
                summary,
                summary["revision"],
                parsed["page"],
                delete=action_id == ACTION_SHARED_DELETE,
            )
        await _open_view(client, trigger, view, body)

    @app.action(ACTION_SHARED_EDIT)
    async def handle_shared_edit_action(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        target = await _shared_action_target(
            client, db, team, user, raw_value, body, respond
        )
        if target is None:
            return
        parsed, channel, (task, _parent) = target
        trigger = _trigger_id(body)
        if client is None or trigger is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=CARD_MISSING_MESSAGE,
            )
            return
        timezone = None
        if db is not None:
            account_owner = await owner(db, team, user, create=False)
            timezone = await _timezone_for(db, account_owner)
        await _open_view(
            client,
            trigger,
            edit_shared_task_modal_view(
                team,
                user,
                channel,
                task,
                parsed["revision"],
                parsed["source"],
                timezone=timezone,
            ),
            body,
        )

    @app.action(ACTION_SHARED_DELETE_TASK)
    async def handle_shared_delete_action(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        target = await _shared_action_target(
            client, db, team, user, raw_value, body, respond
        )
        if target is None:
            return
        parsed, channel, (task, _parent) = target
        trigger = _trigger_id(body)
        if client is None or trigger is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=CARD_MISSING_MESSAGE,
            )
            return
        await _open_view(
            client,
            trigger,
            delete_shared_task_modal_view(
                team,
                user,
                channel,
                task,
                parsed["revision"],
                parsed["source"],
            ),
            body,
        )

    @app.action(ACTION_SHARED_ASSIGN)
    async def handle_shared_assign_action(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        target = await _shared_action_target(
            client, db, team, user, raw_value, body, respond
        )
        if target is None:
            return
        parsed, channel, (task, _parent) = target
        trigger = _trigger_id(body)
        if client is None or db is None or trigger is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=CARD_MISSING_MESSAGE,
            )
            return
        policy = await asyncio.to_thread(load_policy, db, team)
        members = await eligible_members(
            client, team, channel, user, policy
        )
        await _open_view(
            client,
            trigger,
            assignment_modal_view(
                team,
                user,
                channel,
                task,
                parsed["revision"],
                members,
                policy,
                parsed["source"],
            ),
            body,
        )

    @app.action(ACTION_SHARED_COMPLETE)
    @app.action(ACTION_SHARED_REOPEN)
    @app.action(ACTION_SHARED_START)
    @app.action(ACTION_SHARED_TODO)
    async def handle_shared_status_action(
        ack,
        action,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        raw_value = action.get("value") if isinstance(action, dict) else None
        parsed = parse_shared_task_action(raw_value)
        if parsed is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=SHARED_STALE_MESSAGE,
            )
            return
        channel = _action_channel(
            parsed, body, card=parsed["source"] == "card"
        )
        if channel is None:
            await _deny_shared_action(
                client, db, team, user, parsed["source"], respond
            )
            return
        if db is None or client is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Shared tasks are unavailable right now.",
            )
            return
        action_id = action.get("action_id") if isinstance(action, dict) else ""
        status = {
            ACTION_SHARED_COMPLETE: "done",
            ACTION_SHARED_REOPEN: "todo",
            ACTION_SHARED_START: "in_progress",
            ACTION_SHARED_TODO: "todo",
        }.get(action_id, "todo")
        try:
            result = await set_shared_task_status(
                client,
                db,
                team,
                channel,
                user,
                parsed["task"],
                parsed["revision"],
                status,
            )
        except SharedDenied:
            await _deny_shared_action(
                client, db, team, user, parsed["source"], respond
            )
            return
        except (SharedStale, SharedNotFound):
            await _refresh_after_shared_stale(
                client,
                db,
                team,
                user,
                channel,
                parsed["task"],
                parsed["source"],
                respond,
            )
            return
        except SharedError as exc:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text=str(exc),
            )
            return
        if result.get("card_missing") and parsed["source"] != "home":
            await _send_shared_recovery(
                respond, result.get("recovery_channel") or channel
            )
        if parsed["source"] == "home":
            await publish_home(
                client, db, team, user, section=VIEW_ASSIGNED
            )

    @app.action(ACTION_HOME_TODOS)
    async def handle_home_todos(
        ack,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is not None and client is not None:
            await publish_home(client, db, team, user)

    @app.action(ACTION_HOME_ASSIGNED)
    async def handle_home_assigned(
        ack,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is not None and client is not None:
            await publish_home(
                client, db, team, user, section=VIEW_ASSIGNED
            )

    @app.action(ACTION_HOME_TIMER)
    async def handle_home_timer(
        ack,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is not None and client is not None:
            await publish_home(
                client, db, team, user, section=VIEW_TIMER
            )

    @app.action(ACTION_WORKSPACE_SETTINGS)
    async def handle_workspace_settings(
        ack,
        context,
        body=None,
        client=None,
        respond=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        await ack()
        if db is None or client is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Workspace settings are unavailable right now.",
            )
            return
        trigger = _trigger_id(body)
        if trigger is None:
            await _respond_private(
                respond,
                response_type="ephemeral",
                text="Couldn't open workspace settings. Try again from Home.",
            )
            return
        open_response = await client.views_open(
            trigger_id=trigger,
            view={
                "type": "modal",
                "title": {"type": "plain_text", "text": "Workspace settings"},
                "close": {"type": "plain_text", "text": "Close"},
                "blocks": [
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": "Checking workspace permissions...",
                        },
                    }
                ],
            },
        )
        view_id = _response_view_id(open_response)
        if not await is_workspace_admin(client, team, user):
            denied_view = {
                "type": "modal",
                "title": {"type": "plain_text", "text": "Workspace settings"},
                "close": {"type": "plain_text", "text": "Close"},
                "blocks": [
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": (
                                "Only current workspace admins can open "
                                "workspace settings."
                            ),
                        },
                    }
                ],
            }
            if view_id is not None:
                await client.views_update(view_id=view_id, view=denied_view)
            return
        policy = await asyncio.to_thread(load_policy, db, team)
        channels = await visible_channels(client, team, user)
        actual_view = workspace_settings_modal_view(
            team, user, policy, channels
        )
        if view_id is not None:
            await client.views_update(view_id=view_id, view=actual_view)
        else:
            await client.views_open(trigger_id=trigger, view=actual_view)

    @app.view(MODAL_WORKSPACE_SETTINGS)
    async def handle_workspace_settings_submit(
        ack,
        view,
        context,
        client=None,
    ) -> None:
        team, user = verified_slack_identity(context)
        raw_metadata = (
            view.get("private_metadata") if isinstance(view, dict) else None
        )
        metadata = parse_workspace_modal_metadata(raw_metadata)
        if (
            metadata is None
            or metadata["team"] != team
            or metadata["user"] != user
        ):
            await ack()
            return
        if client is None or not await is_workspace_admin(
            client, team, user
        ):
            await ack(
                response_action="errors",
                errors={
                    SHARING_BLOCK_ID: (
                        "Only current workspace admins can change these settings."
                    )
                },
            )
            return
        fields = submitted_workspace_settings(view)
        if (
            fields["sharing_mode"] not in SHARING_MODES
            or fields["assignment_mode"] not in ASSIGNMENT_MODES
            or fields["assignment_delivery"] not in DELIVERY_MODES
        ):
            await ack(
                response_action="errors",
                errors={SHARING_BLOCK_ID: WORKSPACE_ERROR},
            )
            return
        if db is None:
            await ack()
            return
        visible = set(metadata["visible"])
        requested = fields["selected_channels"]
        if any(channel not in visible for channel in requested):
            await ack(
                response_action="errors",
                errors={CHANNELS_BLOCK_ID: CHANNEL_CHOICE_ERROR},
            )
            return
        verified_visible: list[str] = []
        verified_selected: list[str] = []
        invited_policy = {"sharing_mode": "invited"}
        for channel in metadata["visible"]:
            eligible = await can_share(
                client, team, channel, user, invited_policy
            )
            if eligible:
                verified_visible.append(channel)
                if channel in requested:
                    verified_selected.append(channel)
        try:
            await asyncio.to_thread(
                save_policy,
                db,
                team,
                user,
                metadata["revision"],
                {
                    "sharing_mode": fields["sharing_mode"],
                    "selected_channels": verified_selected,
                    "visible_channels": verified_visible,
                    "assignment_mode": fields["assignment_mode"],
                    "assignment_delivery": fields["assignment_delivery"],
                },
            )
        except (PolicyError, PolicyRevisionError) as exc:
            await ack(
                response_action="errors",
                errors={SHARING_BLOCK_ID: str(exc) or WORKSPACE_ERROR},
            )
            return
        await ack()
        try:
            await asyncio.to_thread(
                slack_delivery.repair_shared_due_jobs,
                db,
                now=slack_delivery.current_utc(),
            )
        except Exception:
            pass
        if client is not None:
            await publish_home(client, db, team, user)

    @app.event("app_home_opened")
    async def handle_app_home_opened(context, client) -> None:
        team, user = verified_slack_identity(context)
        if db is not None:
            await publish_home(client, db, team, user)

    return app


async def main(settings: SlackSettings | None = None) -> None:
    if settings is None:
        settings = load_settings()
    mongo_client = MongoClient(settings.mongo_uri)
    handler: AsyncSocketModeHandler | None = None
    worker: asyncio.Task | None = None
    try:
        # Resolve the shared database early; later handlers reuse this client.
        db = mongo_client.get_default_database(DEFAULT_MONGO_DB)
        await asyncio.to_thread(ensure_mcp_indexes, db)
        await asyncio.to_thread(ensure_delivery_indexes, db)
        await asyncio.to_thread(ensure_habit_indexes, db)
        await asyncio.to_thread(ensure_pomodoro_indexes, db)
        await asyncio.to_thread(ensure_shared_indexes, db)
        app = create_app(settings, db)
        delivery_client = AsyncWebClient(
            token=settings.slack_bot_token.get_secret_value(),
            timeout=REQUEST_TIMEOUT_SECONDS,
            retry_handlers=[],
        )
        worker = asyncio.create_task(delivery_loop(db, delivery_client))
        handler = AsyncSocketModeHandler(app, settings.slack_app_token.get_secret_value())
        logger.info("Slack bot starting")
        await handler.start_async()
    except Exception as exc:
        logger.error("Slack socket handler failed category=%s", type(exc).__name__)
        raise RuntimeError("Slack socket handler failed") from None
    finally:
        try:
            if worker is not None:
                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass
            if handler is not None:
                await handler.close_async()
        finally:
            mongo_client.close()
        logger.info("Slack bot stopped")


def run() -> None:
    try:
        settings = load_settings()
    except SlackConfigError as exc:
        configure_logging()
        logger.error("%s", exc)
        raise SystemExit(1) from None
    configure_logging(settings.console_log_level)
    try:
        asyncio.run(main(settings))
    except KeyboardInterrupt:
        logger.info("Slack bot stopped")
    except Exception as exc:
        logger.error("Slack bot failed category=%s", type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    run()
