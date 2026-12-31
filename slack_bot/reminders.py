from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from bson import ObjectId
from croniter import croniter
from pymongo.database import Database

from services.reminder_schedule import (
    ReminderScheduleError,
    next_occurrence,
    parse_reminder_time,
    stored_utc,
)
from services.timezone_settings import normalize_timezone
from slack_bot.delivery import (
    UNKNOWN_DELIVERY_WARNING,
    SlackReminderError,
    get_standalone_reminder,
    list_standalone_reminders,
    normalize_schedule,
)
from slack_bot.todos import escape_slack_text, parse_local_due

SHORTCUT_CREATE_REMINDER = "create_slack_reminder"
MODAL_CREATE_REMINDER = "create_slack_reminder_modal"
MODAL_EDIT_REMINDER = "edit_slack_reminder_modal"
MODAL_DELETE_REMINDER = "delete_slack_reminder_modal"
MODAL_PAUSE_REMINDER = "pause_slack_reminder_modal"
ACTION_SHOW_REMINDER = "show_slack_reminder"
ACTION_EDIT_REMINDER = "edit_slack_reminder"
ACTION_DUPLICATE_REMINDER = "duplicate_slack_reminder"
ACTION_PAUSE_REMINDER = "pause_slack_reminder"
ACTION_PAUSE_UNTIL_REMINDER = "pause_until_slack_reminder"
ACTION_RESUME_REMINDER = "resume_slack_reminder"
ACTION_DELETE_REMINDER = "delete_slack_reminder"
ACTION_PREV_REMINDER_PAGE = "previous_slack_reminder_page"
ACTION_NEXT_REMINDER_PAGE = "next_slack_reminder_page"
ACTION_BACK_TO_REMINDERS = "back_to_slack_reminders"

TITLE_BLOCK_ID = "reminder_title_block"
TITLE_ACTION_ID = "reminder_title"
CRON_BLOCK_ID = "reminder_cron_block"
CRON_ACTION_ID = "reminder_cron"
DATE_BLOCK_ID = "reminder_date_block"
DATE_ACTION_ID = "reminder_date"
TIME_BLOCK_ID = "reminder_time_block"
TIME_ACTION_ID = "reminder_time"
EXPIRY_DATE_BLOCK_ID = "reminder_expiry_date_block"
EXPIRY_DATE_ACTION_ID = "reminder_expiry_date"
EXPIRY_TIME_BLOCK_ID = "reminder_expiry_time_block"
EXPIRY_TIME_ACTION_ID = "reminder_expiry_time"
PAUSE_DATE_BLOCK_ID = "pause_until_date_block"
PAUSE_DATE_ACTION_ID = "pause_until_date"
PAUSE_TIME_BLOCK_ID = "pause_until_time_block"
PAUSE_TIME_ACTION_ID = "pause_until_time"

TITLE_ERROR = "Use a single-line reminder title of 1 to 100 characters."
TIMEZONE_REQUIRED_MESSAGE = (
    "Set your timezone first with `/pbot settings`, then try the reminder again."
)
STALE_REMINDER_ERROR = (
    "This reminder changed or is unavailable. Refresh the list and try again."
)
MAX_PAGE = 10_000


def normalize_page(page: object) -> int:
    if type(page) is not int or page < 0:
        return 0
    return min(page, MAX_PAGE)


def _action_value(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _parse_json(raw: object) -> dict | None:
    if not isinstance(raw, str) or not raw or len(raw) > 3000:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def reminder_action_value(
    team: str,
    user: str,
    reminder_id: str,
    revision: int,
    page: int,
) -> str:
    return _action_value(
        {
            "team": team,
            "user": user,
            "reminder": reminder_id,
            "revision": revision,
            "page": normalize_page(page),
        }
    )


def page_action_value(team: str, user: str, page: int) -> str:
    return _action_value(
        {"team": team, "user": user, "page": normalize_page(page)}
    )


def parse_reminder_action(raw: object) -> dict | None:
    payload = _parse_json(raw)
    if payload is None:
        return None
    team = payload.get("team")
    user = payload.get("user")
    reminder = payload.get("reminder")
    revision = payload.get("revision")
    page = payload.get("page")
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or not isinstance(reminder, str)
        or not ObjectId.is_valid(reminder)
        or type(revision) is not int
        or revision < 0
        or type(page) is not int
        or page < 0
    ):
        return None
    return {
        "team": team,
        "user": user,
        "reminder": reminder,
        "revision": revision,
        "page": normalize_page(page),
    }


def parse_page_action(raw: object) -> dict | None:
    payload = _parse_json(raw)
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
    return {"team": team, "user": user, "page": normalize_page(page)}


def create_modal_metadata(
    team: str,
    user: str,
    request_id: str,
    page: int = 0,
) -> str:
    return _action_value(
        {
            "team": team,
            "user": user,
            "request_id": request_id,
            "page": normalize_page(page),
        }
    )


def parse_create_modal_metadata(raw: object) -> dict | None:
    payload = _parse_json(raw)
    if payload is None:
        return None
    team = payload.get("team")
    user = payload.get("user")
    request_id = payload.get("request_id")
    page = payload.get("page")
    if (
        not isinstance(team, str)
        or not team
        or not isinstance(user, str)
        or not user
        or not isinstance(request_id, str)
        or not request_id.startswith("slack:")
        or len(request_id) > 200
        or type(page) is not int
        or page < 0
    ):
        return None
    return {
        "team": team,
        "user": user,
        "request_id": request_id,
        "page": normalize_page(page),
    }


def reminder_modal_metadata(
    team: str,
    user: str,
    reminder_id: str,
    revision: int,
    page: int,
) -> str:
    return _action_value(
        {
            "team": team,
            "user": user,
            "reminder": reminder_id,
            "revision": revision,
            "page": normalize_page(page),
        }
    )


def parse_reminder_modal_metadata(raw: object) -> dict | None:
    return parse_reminder_action(raw)


def _submitted_element(
    view: object,
    block_id: str,
    action_id: str,
) -> dict:
    if not isinstance(view, dict):
        return {}
    try:
        element = view["state"]["values"][block_id][action_id]
    except (KeyError, TypeError):
        return {}
    return element if isinstance(element, dict) else {}


def submitted_reminder_fields(view: object) -> dict[str, str]:
    def text(block_id: str, action_id: str) -> str:
        value = _submitted_element(view, block_id, action_id).get("value")
        return value.strip() if isinstance(value, str) else ""

    def picked(block_id: str, action_id: str, key: str) -> str:
        element = _submitted_element(view, block_id, action_id)
        value = element.get(key, element.get("value"))
        return value.strip() if isinstance(value, str) else ""

    return {
        "title": text(TITLE_BLOCK_ID, TITLE_ACTION_ID),
        "cron": text(CRON_BLOCK_ID, CRON_ACTION_ID),
        "date": picked(DATE_BLOCK_ID, DATE_ACTION_ID, "selected_date"),
        "time": picked(TIME_BLOCK_ID, TIME_ACTION_ID, "selected_time"),
        "expiry_date": picked(
            EXPIRY_DATE_BLOCK_ID, EXPIRY_DATE_ACTION_ID, "selected_date"
        ),
        "expiry_time": picked(
            EXPIRY_TIME_BLOCK_ID, EXPIRY_TIME_ACTION_ID, "selected_time"
        ),
    }


def submitted_pause_fields(view: object) -> tuple[str, str]:
    date_element = _submitted_element(
        view, PAUSE_DATE_BLOCK_ID, PAUSE_DATE_ACTION_ID
    )
    time_element = _submitted_element(
        view, PAUSE_TIME_BLOCK_ID, PAUSE_TIME_ACTION_ID
    )
    raw_date = date_element.get("selected_date", date_element.get("value"))
    raw_time = time_element.get("selected_time", time_element.get("value"))
    return (
        raw_date.strip() if isinstance(raw_date, str) else "",
        raw_time.strip() if isinstance(raw_time, str) else "",
    )


def validate_reminder_fields(
    fields: dict[str, str],
    timezone: str | None,
    now: datetime,
) -> tuple[str, dict | None, datetime | None, dict[str, str]]:
    errors: dict[str, str] = {}
    title = fields.get("title", "").strip()
    if not title or len(title) > 100 or "\n" in title or "\r" in title:
        errors[TITLE_BLOCK_ID] = TITLE_ERROR
    zone = normalize_timezone(timezone) if isinstance(timezone, str) else None
    if zone is None:
        errors[DATE_BLOCK_ID] = TIMEZONE_REQUIRED_MESSAGE
    cron = " ".join(fields.get("cron", "").split())
    date_value = fields.get("date", "")
    time_value = fields.get("time", "")
    expiry_date = fields.get("expiry_date", "")
    expiry_time = fields.get("expiry_time", "")
    schedule: dict | None = None
    when: datetime | None = None
    if zone is None:
        return title, schedule, when, errors
    if cron:
        if date_value or time_value:
            errors[CRON_BLOCK_ID] = (
                "Choose a repeating cron or a one-time date and time, not both."
            )
        elif (
            len(cron.split()) != 5
            or not croniter.is_valid(cron)
        ):
            errors[CRON_BLOCK_ID] = (
                "Use a five-field cron expression, such as 0 9 * * 1-5."
            )
        else:
            schedule = {"cron": cron, "timezone": zone}
    else:
        if not date_value and not time_value:
            errors[DATE_BLOCK_ID] = "Choose a future date and time."
        elif not date_value or not time_value:
            errors[DATE_BLOCK_ID] = "Set both a date and time, or use a cron."
        else:
            due_at, due_error = parse_local_due(date_value, time_value, zone)
            if due_error:
                errors[DATE_BLOCK_ID] = due_error
            elif due_at is not None and due_at <= now:
                errors[DATE_BLOCK_ID] = "Choose a future date and time."
            elif due_at is not None:
                schedule = {"remind_at": due_at.isoformat()}
    if schedule is not None and (expiry_date or expiry_time):
        if not expiry_date or not expiry_time:
            errors[EXPIRY_DATE_BLOCK_ID] = (
                "Set both an expiry date and time, or clear both."
            )
        else:
            expiry_at, expiry_error = parse_local_due(
                expiry_date, expiry_time, zone
            )
            if expiry_error:
                errors[EXPIRY_DATE_BLOCK_ID] = expiry_error
            elif expiry_at is not None:
                if schedule.get("remind_at"):
                    remind = parse_reminder_time(schedule["remind_at"])
                    if expiry_at <= remind:
                        errors[EXPIRY_DATE_BLOCK_ID] = (
                            "Expiry must be after the reminder time."
                        )
                    else:
                        schedule["expires_at"] = expiry_at.isoformat()
                else:
                    schedule["expires_at"] = expiry_at.isoformat()
    if schedule is not None and not errors:
        try:
            normalized = normalize_schedule(schedule)
            when = next_occurrence(normalized, now)
        except (SlackReminderError, ReminderScheduleError) as exc:
            errors[CRON_BLOCK_ID if cron else DATE_BLOCK_ID] = str(exc)
        else:
            if when is None:
                errors[EXPIRY_DATE_BLOCK_ID if cron else DATE_BLOCK_ID] = (
                    "Choose a future occurrence before expiry."
                )
            else:
                schedule = normalized
    return title, schedule, when, errors


def validate_pause_fields(
    date_value: str,
    time_value: str,
    timezone: str | None,
    now: datetime,
) -> tuple[datetime | None, str | None]:
    zone = normalize_timezone(timezone) if isinstance(timezone, str) else None
    if zone is None:
        return None, TIMEZONE_REQUIRED_MESSAGE
    if not date_value and not time_value:
        return None, None
    if not date_value or not time_value:
        return None, "Set both a pause-end date and time, or clear both."
    until, error = parse_local_due(date_value, time_value, zone)
    if error:
        return None, error
    if until is None or until <= now:
        return None, "Choose a future pause end."
    return until, None


def _local_fields(value: object, timezone: str) -> tuple[str, str]:
    when = stored_utc(value)
    zone = normalize_timezone(timezone)
    if when is None or zone is None:
        return "", ""
    local = when.astimezone(ZoneInfo(zone))
    return local.strftime("%Y-%m-%d"), local.strftime("%H:%M")


def local_time_label(value: object, timezone: str) -> str:
    when = stored_utc(value)
    zone = normalize_timezone(timezone)
    if when is None:
        return "Not scheduled"
    if zone is None:
        return when.strftime("%Y-%m-%d %H:%M UTC")
    local = when.astimezone(ZoneInfo(zone))
    return f"{local.strftime('%Y-%m-%d %H:%M %Z')} ({zone})"


def _reminder_form_view(
    *,
    callback_id: str,
    metadata: str,
    timezone: str,
    title: str,
    cron: str = "",
    date_value: str = "",
    time_value: str = "",
    expiry_date: str = "",
    expiry_time: str = "",
    submit: str = "Save reminder",
) -> dict:
    title_input = {
        "type": "plain_text_input",
        "action_id": TITLE_ACTION_ID,
        "min_length": 1,
        "max_length": 100,
        "placeholder": {"type": "plain_text", "text": "What should I remind you about?"},
    }
    clean_title = " ".join((title or "").split()).strip()[:100]
    if clean_title:
        title_input["initial_value"] = clean_title
    cron_input = {
        "type": "plain_text_input",
        "action_id": CRON_ACTION_ID,
        "max_length": 100,
        "placeholder": {"type": "plain_text", "text": "0 9 * * 1-5"},
    }
    if cron:
        cron_input["initial_value"] = cron
    date_input = {
        "type": "datepicker",
        "action_id": DATE_ACTION_ID,
        "placeholder": {"type": "plain_text", "text": "Select a date"},
    }
    if date_value:
        date_input["initial_date"] = date_value
    time_input = {
        "type": "timepicker",
        "action_id": TIME_ACTION_ID,
        "timezone": timezone,
        "placeholder": {"type": "plain_text", "text": "Select a time"},
    }
    if time_value:
        time_input["initial_time"] = time_value
    expiry_date_input = {
        "type": "datepicker",
        "action_id": EXPIRY_DATE_ACTION_ID,
        "placeholder": {"type": "plain_text", "text": "No expiry"},
    }
    if expiry_date:
        expiry_date_input["initial_date"] = expiry_date
    expiry_time_input = {
        "type": "timepicker",
        "action_id": EXPIRY_TIME_ACTION_ID,
        "timezone": timezone,
        "placeholder": {"type": "plain_text", "text": "No expiry"},
    }
    if expiry_time:
        expiry_time_input["initial_time"] = expiry_time
    return {
        "type": "modal",
        "callback_id": callback_id,
        "private_metadata": metadata,
        "title": {
            "type": "plain_text",
            "text": "Edit reminder" if callback_id == MODAL_EDIT_REMINDER else "Create reminder",
        },
        "submit": {"type": "plain_text", "text": submit},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"Private destination: your direct messages in this Slack workspace. "
                        f"Saved timezone: *{timezone}*."
                    ),
                },
            },
            {
                "type": "input",
                "block_id": TITLE_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Reminder title"},
                "element": title_input,
            },
            {
                "type": "input",
                "block_id": CRON_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Repeat (optional)"},
                "hint": {
                    "type": "plain_text",
                    "text": "Five-field cron in your saved timezone. Leave blank for one time.",
                },
                "element": cron_input,
            },
            {
                "type": "input",
                "block_id": DATE_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Date (one-time)"},
                "hint": {
                    "type": "plain_text",
                    "text": f"Local date in {timezone}. Private DM delivery.",
                },
                "element": date_input,
            },
            {
                "type": "input",
                "block_id": TIME_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Time (one-time)"},
                "element": time_input,
            },
            {
                "type": "input",
                "block_id": EXPIRY_DATE_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Expiry date (optional)"},
                "hint": {
                    "type": "plain_text",
                    "text": "No occurrence at or after this local time is delivered.",
                },
                "element": expiry_date_input,
            },
            {
                "type": "input",
                "block_id": EXPIRY_TIME_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Expiry time (optional)"},
                "element": expiry_time_input,
            },
        ],
    }


def create_reminder_modal_view(
    team: str,
    user: str,
    request_id: str,
    timezone: str,
    title: str = "",
    page: int = 0,
) -> dict:
    return _reminder_form_view(
        callback_id=MODAL_CREATE_REMINDER,
        metadata=create_modal_metadata(team, user, request_id, page),
        timezone=timezone,
        title=title,
        submit="Save reminder",
    )


def edit_reminder_modal_view(
    team: str,
    user: str,
    reminder: dict,
    timezone: str,
    page: int = 0,
) -> dict:
    schedule = reminder.get("schedule") or {}
    cron = schedule.get("cron") or ""
    date_value, time_value = _local_fields(schedule.get("remind_at"), timezone)
    expiry_date, expiry_time = _local_fields(schedule.get("expires_at"), timezone)
    return _reminder_form_view(
        callback_id=MODAL_EDIT_REMINDER,
        metadata=reminder_modal_metadata(
            team,
            user,
            str(reminder["_id"]),
            reminder.get("revision", 0),
            page,
        ),
        timezone=timezone,
        title=str(reminder.get("title") or ""),
        cron=cron,
        date_value=date_value,
        time_value=time_value,
        expiry_date=expiry_date,
        expiry_time=expiry_time,
        submit="Save changes",
    )


def delete_reminder_modal_view(
    team: str,
    user: str,
    reminder: dict,
    page: int = 0,
) -> dict:
    title = escape_slack_text(reminder.get("title"))
    return {
        "type": "modal",
        "callback_id": MODAL_DELETE_REMINDER,
        "private_metadata": reminder_modal_metadata(
            team,
            user,
            str(reminder["_id"]),
            reminder.get("revision", 0),
            page,
        ),
        "title": {"type": "plain_text", "text": "Delete reminder"},
        "submit": {"type": "plain_text", "text": "Delete"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"Delete *{title}* permanently?\n\nPending deliveries will be cancelled.",
                },
            }
        ],
    }


def pause_until_modal_view(
    team: str,
    user: str,
    reminder: dict,
    timezone: str,
    page: int = 0,
) -> dict:
    date_value, time_value = _local_fields(
        reminder.get("paused_until"), timezone
    )
    date_input = {
        "type": "datepicker",
        "action_id": PAUSE_DATE_ACTION_ID,
        "placeholder": {"type": "plain_text", "text": "Select a date"},
    }
    if date_value:
        date_input["initial_date"] = date_value
    time_input = {
        "type": "timepicker",
        "action_id": PAUSE_TIME_ACTION_ID,
        "timezone": timezone,
        "placeholder": {"type": "plain_text", "text": "Select a time"},
    }
    if time_value:
        time_input["initial_time"] = time_value
    return {
        "type": "modal",
        "callback_id": MODAL_PAUSE_REMINDER,
        "private_metadata": reminder_modal_metadata(
            team,
            user,
            str(reminder["_id"]),
            reminder.get("revision", 0),
            page,
        ),
        "title": {"type": "plain_text", "text": "Pause reminder until"},
        "submit": {"type": "plain_text", "text": "Pause"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"Resume at the next occurrence after this local time in *{timezone}*.",
                },
            },
            {
                "type": "input",
                "block_id": PAUSE_DATE_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Resume date"},
                "element": date_input,
            },
            {
                "type": "input",
                "block_id": PAUSE_TIME_BLOCK_ID,
                "label": {"type": "plain_text", "text": "Resume time"},
                "element": time_input,
            },
        ],
    }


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


def _schedule_summary(item: dict) -> str:
    schedule = item.get("schedule") or {}
    zone = item.get("timezone") or "UTC"
    if schedule.get("cron"):
        summary = f"Repeats `{schedule['cron']}` in {zone}"
    elif schedule.get("remind_at"):
        summary = f"One time · {local_time_label(schedule['remind_at'], zone)}"
    else:
        summary = "Schedule unavailable"
    expiry = stored_utc(schedule.get("expires_at"))
    if expiry is not None:
        summary += f" · expires {local_time_label(expiry, zone)}"
    return summary


def _status_label(status: object) -> str:
    return {
        "active": "Active",
        "paused": "Paused",
        "leased": "Sending",
        "delivered": "Delivered",
        "uncertain": "Outcome unknown",
        "failed": "Failed",
        "expired": "Expired",
        "cancelled": "Cancelled",
    }.get(str(status), "Unavailable")


def _next_summary(item: dict) -> str:
    status = item.get("status")
    zone = item.get("timezone") or "UTC"
    if status == "paused":
        until = stored_utc(item.get("paused_until"))
        if until is not None:
            return f"Paused until {local_time_label(until, zone)}"
        return "Paused until you resume it"
    if status in ("active", "leased", "uncertain", "failed"):
        target = (
            item.get("next_attempt_at")
            if status == "active" and item.get("last_error")
            else item.get("scheduled_at")
        )
        return f"Next private delivery: {local_time_label(target, zone)}"
    if status == "delivered":
        return f"Delivered: {local_time_label(item.get('delivered_at') or item.get('scheduled_at'), zone)}"
    if status == "expired":
        return "No future delivery"
    return "No pending delivery"


def _warning_text(item: dict) -> str | None:
    if item.get("status") == "uncertain":
        return UNKNOWN_DELIVERY_WARNING
    if item.get("status") == "failed":
        return (
            f"{item.get('last_error') or 'Slack delivery failed.'} "
            "Check your Slack DMs before resending."
        )
    if item.get("status") == "active" and item.get("last_error"):
        return str(item["last_error"])
    return None


def reminder_details_blocks(
    item: dict,
    team: str,
    user: str,
    page: int = 0,
) -> list[dict]:
    reminder_id = str(item["_id"])
    revision = item.get("revision", 0)
    action_value = reminder_action_value(
        team, user, reminder_id, revision, page
    )
    lines = [
        f"*{escape_slack_text(item.get('title'))}*",
        f"Status: *{_status_label(item.get('status'))}*",
        _schedule_summary(item),
        _next_summary(item),
        "Private destination: your direct messages in this workspace.",
    ]
    warning = _warning_text(item)
    if warning:
        lines.append(f":warning: {escape_slack_text(warning)}")
    buttons = []
    if item.get("status") in ("active", "paused"):
        buttons.append(_button("Edit", ACTION_EDIT_REMINDER, action_value))
    buttons.append(_button("Duplicate", ACTION_DUPLICATE_REMINDER, action_value))
    if item.get("status") == "active":
        buttons.append(_button("Pause", ACTION_PAUSE_REMINDER, action_value))
        buttons.append(
            _button("Pause until", ACTION_PAUSE_UNTIL_REMINDER, action_value)
        )
    elif item.get("status") == "paused":
        buttons.append(
            _button(
                "Resume",
                ACTION_RESUME_REMINDER,
                action_value,
                style="primary",
            )
        )
    buttons.append(
        _button("Delete", ACTION_DELETE_REMINDER, action_value, style="danger")
    )
    buttons.append(
        _button(
            "Back",
            ACTION_BACK_TO_REMINDERS,
            page_action_value(team, user, page),
        )
    )
    return [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Private reminder"},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(lines)},
        },
        {"type": "actions", "elements": buttons[:5]},
        *(
            [{"type": "actions", "elements": buttons[5:]}]
            if len(buttons) > 5
            else []
        ),
    ]


def _list_row_buttons(
    item: dict,
    team: str,
    user: str,
    page: int,
) -> list[dict]:
    value = reminder_action_value(
        team,
        user,
        str(item["_id"]),
        item.get("revision", 0),
        page,
    )
    buttons = [_button("Show", ACTION_SHOW_REMINDER, value)]
    if item.get("status") in ("active", "paused"):
        buttons.append(_button("Edit", ACTION_EDIT_REMINDER, value))
    buttons.append(_button("Duplicate", ACTION_DUPLICATE_REMINDER, value))
    if item.get("status") == "active":
        buttons.append(_button("Pause", ACTION_PAUSE_REMINDER, value))
    elif item.get("status") == "paused":
        buttons.append(
            _button("Resume", ACTION_RESUME_REMINDER, value, style="primary")
        )
    buttons.append(
        _button("Delete", ACTION_DELETE_REMINDER, value, style="danger")
    )
    return buttons


def reminders_list_blocks(
    rows: list[dict],
    team: str,
    user: str,
    page: int,
    has_more: bool,
) -> list[dict]:
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Your private reminders"},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "Only you can see these reminders. Delivery is always a private DM.",
            },
        },
    ]
    if not rows:
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        "No private reminders yet. Use `/pbot remind [text]` "
                        "or the **Create Reminder** message shortcut."
                    ),
                },
            }
        )
    for item in rows:
        lines = [
            f"*{escape_slack_text(item.get('title'))}*",
            f"{_status_label(item.get('status'))} · {_schedule_summary(item)}",
            _next_summary(item),
        ]
        warning = _warning_text(item)
        if warning:
            lines.append(f":warning: {escape_slack_text(warning)}")
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "\n".join(lines)},
            }
        )
        blocks.append(
            {
                "type": "actions",
                "elements": _list_row_buttons(item, team, user, page),
            }
        )
    page_buttons = []
    if page > 0:
        page_buttons.append(
            _button(
                "Previous",
                ACTION_PREV_REMINDER_PAGE,
                page_action_value(team, user, page - 1),
            )
        )
    if has_more:
        page_buttons.append(
            _button(
                "Next",
                ACTION_NEXT_REMINDER_PAGE,
                page_action_value(team, user, page + 1),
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
                    "text": "Use `/pbot remind [text]`, `/pbot reminders`, or `/pbot settings`.",
                }
            ],
        }
    )
    return blocks


def list_reminder_page(
    db: Database,
    team: str,
    account: ObjectId,
    recipient: str,
    page: int = 0,
) -> tuple[list[dict], int]:
    rows, current, has_more = list_standalone_reminders(
        db, team, account, recipient, page
    )
    return reminders_list_blocks(rows, team, recipient, current, has_more), current


def detail_reminder_page(
    db: Database,
    team: str,
    account: ObjectId,
    recipient: str,
    reminder_id: str,
    revision: int | None = None,
    page: int = 0,
) -> list[dict] | None:
    item = get_standalone_reminder(
        db,
        team,
        account,
        recipient,
        reminder_id,
        revision=revision,
    )
    if item is None:
        return None
    return reminder_details_blocks(item, team, recipient, page)
