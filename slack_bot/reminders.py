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
from slack_bot import delivery as reminder_delivery
from slack_bot.delivery import (
    UNKNOWN_DELIVERY_WARNING,
    SlackReminderError,
    get_standalone_reminder,
    list_standalone_reminders,
    normalize_reminder_status_filter,
    normalize_schedule,
)
from slack_bot.todos import escape_slack_text, parse_local_due

SHORTCUT_CREATE_REMINDER = "create_slack_reminder"
SHORTCUT_NEW_REMINDER = "new_reminder"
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
ACTION_NEW_REMINDER = "new_slack_reminder"
ACTION_PREVIEW_REMINDER = "preview_slack_reminder"
ACTION_FILTER_ALL_REMINDERS = "filter_all_slack_reminders"
ACTION_FILTER_ACTIVE_REMINDERS = "filter_active_slack_reminders"
ACTION_FILTER_PAUSED_REMINDERS = "filter_paused_slack_reminders"
ACTION_FILTER_FINISHED_REMINDERS = "filter_finished_slack_reminders"

TITLE_BLOCK_ID = "reminder_title_block"
TITLE_ACTION_ID = "reminder_title"
MODE_BLOCK_ID = "reminder_mode_block"
MODE_ACTION_ID = "reminder_mode"
WEEKDAY_BLOCK_ID = "reminder_weekday_block"
WEEKDAY_ACTION_ID = "reminder_weekday"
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
PREVIEW_BLOCK_ID = "reminder_preview_block"

SCHEDULE_MODES = ("once", "daily", "weekdays", "weekly", "custom")
MODE_OPTIONS = (
    ("once", "One time"),
    ("daily", "Daily"),
    ("weekdays", "Weekdays"),
    ("weekly", "Weekly"),
    ("custom", "Custom cron"),
)
WEEKDAY_OPTIONS = (
    (0, "Monday"),
    (1, "Tuesday"),
    (2, "Wednesday"),
    (3, "Thursday"),
    (4, "Friday"),
    (5, "Saturday"),
    (6, "Sunday"),
)
MAX_METADATA_LENGTH = 3000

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
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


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
    status_filter: str = "all",
) -> str:
    return _action_value(
        {
            "team": team,
            "user": user,
            "reminder": reminder_id,
            "revision": revision,
            "page": normalize_page(page),
            "status_filter": normalize_reminder_status_filter(status_filter),
        }
    )


def page_action_value(
    team: str,
    user: str,
    page: int,
    status_filter: str = "all",
) -> str:
    return _action_value(
        {
            "team": team,
            "user": user,
            "page": normalize_page(page),
            "status_filter": normalize_reminder_status_filter(status_filter),
        }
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
        "status_filter": normalize_reminder_status_filter(
            payload.get("status_filter")
        ),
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
    return {
        "team": team,
        "user": user,
        "page": normalize_page(page),
        "status_filter": normalize_reminder_status_filter(
            payload.get("status_filter")
        ),
    }


def _draft_fields(draft: dict | None) -> dict[str, str]:
    if not isinstance(draft, dict):
        return {}
    return {
        key: value
        for key, value in draft.items()
        if key
        in {
            "mode",
            "title",
            "cron",
            "date",
            "time",
            "weekday",
            "expiry_date",
            "expiry_time",
        }
        and isinstance(value, str)
    }


def _encode_metadata(payload: dict) -> str:
    encoded = _action_value(payload)
    if len(encoded) > MAX_METADATA_LENGTH:
        raise SlackReminderError(
            "This reminder draft is too large to keep open."
        )
    return encoded


def create_modal_metadata(
    team: str,
    user: str,
    request_id: str,
    page: int = 0,
    *,
    draft: dict | None = None,
    status_filter: str = "all",
) -> str:
    payload = {
        "team": team,
        "user": user,
        "request_id": request_id,
        "page": normalize_page(page),
        "status_filter": normalize_reminder_status_filter(status_filter),
    }
    if draft_fields := _draft_fields(draft):
        payload["draft"] = draft_fields
    return _encode_metadata(payload)


def parse_create_modal_metadata(raw: object) -> dict | None:
    payload = _parse_json(raw)
    if payload is None:
        return None
    team = payload.get("team")
    user = payload.get("user")
    request_id = payload.get("request_id")
    page = payload.get("page")
    status_filter = payload.get("status_filter", "all")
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
        or not isinstance(status_filter, str)
        or normalize_reminder_status_filter(status_filter) != status_filter
    ):
        return None
    return {
        "team": team,
        "user": user,
        "request_id": request_id,
        "page": normalize_page(page),
        "status_filter": status_filter,
    }


def reminder_modal_metadata(
    team: str,
    user: str,
    reminder_id: str,
    revision: int,
    page: int,
    *,
    draft: dict | None = None,
) -> str:
    payload = {
        "team": team,
        "user": user,
        "reminder": reminder_id,
        "revision": revision,
        "page": normalize_page(page),
    }
    if draft_fields := _draft_fields(draft):
        payload["draft"] = draft_fields
    return _encode_metadata(payload)


def parse_reminder_modal_metadata(raw: object) -> dict | None:
    return parse_reminder_action(raw)


def reminder_metadata_draft(raw: object) -> dict[str, str]:
    payload = _parse_json(raw)
    if payload is None:
        return {}
    return _draft_fields(payload.get("draft"))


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


def _element_value(element: dict, picked_key: str) -> str:
    selected = element.get("selected_option")
    if isinstance(selected, dict):
        value = selected.get("value")
        return value if isinstance(value, str) else ""
    value = element.get(picked_key, element.get("value"))
    return value if isinstance(value, str) else ""


def submitted_reminder_fields(view: object) -> dict[str, str]:
    def text(block_id: str, action_id: str) -> str:
        return _element_value(
            _submitted_element(view, block_id, action_id),
            "value",
        ).strip()

    def picked(block_id: str, action_id: str, key: str) -> str:
        return _element_value(
            _submitted_element(view, block_id, action_id),
            key,
        ).strip()

    return {
        "mode": picked(MODE_BLOCK_ID, MODE_ACTION_ID, "selected_option"),
        "title": text(TITLE_BLOCK_ID, TITLE_ACTION_ID),
        "weekday": picked(
            WEEKDAY_BLOCK_ID,
            WEEKDAY_ACTION_ID,
            "selected_option",
        ),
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


def reminder_form_values(
    view: object,
    *,
    mode_override: str | None = None,
) -> dict[str, str]:
    fields = {
        "mode": "",
        "title": "",
        "cron": "",
        "date": "",
        "time": "",
        "weekday": "0",
        "expiry_date": "",
        "expiry_time": "",
    }
    if isinstance(view, dict):
        fields.update(reminder_metadata_draft(view.get("private_metadata")))
    state_values = (
        view.get("state", {}).get("values")
        if isinstance(view, dict)
        else None
    )
    if isinstance(state_values, dict):
        block_map = (
            (MODE_BLOCK_ID, MODE_ACTION_ID, "mode", "selected_option"),
            (TITLE_BLOCK_ID, TITLE_ACTION_ID, "title", "value"),
            (CRON_BLOCK_ID, CRON_ACTION_ID, "cron", "value"),
            (DATE_BLOCK_ID, DATE_ACTION_ID, "date", "selected_date"),
            (TIME_BLOCK_ID, TIME_ACTION_ID, "time", "selected_time"),
            (
                WEEKDAY_BLOCK_ID,
                WEEKDAY_ACTION_ID,
                "weekday",
                "selected_option",
            ),
            (
                EXPIRY_DATE_BLOCK_ID,
                EXPIRY_DATE_ACTION_ID,
                "expiry_date",
                "selected_date",
            ),
            (
                EXPIRY_TIME_BLOCK_ID,
                EXPIRY_TIME_ACTION_ID,
                "expiry_time",
                "selected_time",
            ),
        )
        for block_id, action_id, key, picked_key in block_map:
            block_state = state_values.get(block_id)
            if not isinstance(block_state, dict):
                continue
            element = block_state.get(action_id)
            if not isinstance(element, dict):
                continue
            fields[key] = _element_value(element, picked_key)
    elif isinstance(view, dict):
        for block in view.get("blocks") or []:
            if block.get("type") != "input":
                continue
            block_id = block.get("block_id")
            element = block.get("element")
            if not isinstance(block_id, str) or not isinstance(element, dict):
                continue
            mapping = {
                TITLE_BLOCK_ID: ("title", "value", "initial_value"),
                CRON_BLOCK_ID: ("cron", "value", "initial_value"),
                MODE_BLOCK_ID: (
                    "mode",
                    "selected_option",
                    "initial_option",
                ),
                WEEKDAY_BLOCK_ID: (
                    "weekday",
                    "selected_option",
                    "initial_option",
                ),
                DATE_BLOCK_ID: ("date", "selected_date", "initial_date"),
                TIME_BLOCK_ID: ("time", "selected_time", "initial_time"),
                EXPIRY_DATE_BLOCK_ID: (
                    "expiry_date",
                    "selected_date",
                    "initial_date",
                ),
                EXPIRY_TIME_BLOCK_ID: (
                    "expiry_time",
                    "selected_time",
                    "initial_time",
                ),
            }
            entry = mapping.get(block_id)
            if entry is None:
                continue
            key, _, initial_key = entry
            initial = element.get(initial_key)
            if isinstance(initial, dict):
                fields[key] = _element_value(initial, "value")
            elif isinstance(initial, str):
                fields[key] = initial
    if mode_override is not None:
        fields["mode"] = mode_override
    return fields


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


def _clock_parts(value: str) -> tuple[int, int]:
    if not isinstance(value, str) or len(value) != 5:
        raise SlackReminderError("Use a 24-hour time in HH:MM format.")
    try:
        parsed = datetime.strptime(value, "%H:%M")
    except (TypeError, ValueError):
        raise SlackReminderError(
            "Use a 24-hour time in HH:MM format."
        ) from None
    if parsed.strftime("%H:%M") != value:
        raise SlackReminderError("Use a 24-hour time in HH:MM format.")
    return parsed.hour, parsed.minute


def schedule_from_fields(
    mode: str,
    timezone: str,
    *,
    date_value: str = "",
    time_value: str = "",
    weekday: int | None = None,
    cron: str = "",
    expires_at: datetime | None = None,
) -> dict:
    if mode not in SCHEDULE_MODES:
        raise SlackReminderError(
            "Choose one of one time, daily, weekdays, weekly, or custom cron."
        )
    zone = normalize_timezone(timezone) if isinstance(timezone, str) else None
    if zone is None:
        raise SlackReminderError("Use a valid IANA timezone.")
    if mode == "once":
        if (
            not isinstance(date_value, str)
            or not isinstance(time_value, str)
            or not date_value
            or not time_value
        ):
            raise SlackReminderError("Set both a reminder date and time.")
        due_at, due_error = parse_local_due(date_value, time_value, zone)
        if due_error or due_at is None:
            raise SlackReminderError(
                due_error or "Choose a valid reminder date and time."
            )
        schedule: dict = {"remind_at": due_at.isoformat()}
    else:
        if mode == "custom":
            canonical = " ".join(cron.split()) if isinstance(cron, str) else ""
            if len(canonical.split()) != 5 or not croniter.is_valid(canonical):
                raise SlackReminderError(
                    "Use a five-field cron expression, such as 0 9 * * 1-5."
                )
            schedule = {"cron": canonical, "timezone": zone}
        else:
            hour, minute = _clock_parts(time_value)
            if mode == "daily":
                cron_text = f"{minute} {hour} * * *"
            elif mode == "weekdays":
                cron_text = f"{minute} {hour} * * 1-5"
            else:
                if type(weekday) is not int or not 0 <= weekday <= 6:
                    raise SlackReminderError(
                        "Choose a weekday from Monday to Sunday."
                    )
                cron_text = f"{minute} {hour} * * {(weekday + 1) % 7}"
            schedule = {"cron": cron_text, "timezone": zone}
    normalized = normalize_schedule(schedule)
    if expires_at is not None:
        if (
            not isinstance(expires_at, datetime)
            or expires_at.tzinfo is None
            or expires_at.utcoffset() is None
        ):
            raise SlackReminderError(
                "Expiry must be a date and time with a UTC offset."
            )
        try:
            expiry = parse_reminder_time(expires_at.isoformat())
            normalized["expires_at"] = expiry.isoformat()
            normalized = normalize_schedule(normalized)
            when = next_occurrence(
                normalized,
                reminder_delivery.current_utc(),
            )
        except ReminderScheduleError as exc:
            raise SlackReminderError(str(exc)) from None
        if when is None:
            raise SlackReminderError(
                "Choose a future occurrence before expiry."
            )
    return normalized


def _schedule_error_block(mode: str) -> str:
    if mode == "once":
        return DATE_BLOCK_ID
    if mode == "custom":
        return CRON_BLOCK_ID
    if mode == "weekly":
        return WEEKDAY_BLOCK_ID
    return TIME_BLOCK_ID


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
        return title, None, None, errors
    cron = " ".join(fields.get("cron", "").split())
    mode = fields.get("mode", "").strip()
    if not mode:
        mode = "custom" if cron else "once"
    date_value = fields.get("date", "").strip()
    time_value = fields.get("time", "").strip()
    weekday_value = fields.get("weekday", "").strip()
    expiry_date = fields.get("expiry_date", "").strip()
    expiry_time = fields.get("expiry_time", "").strip()
    schedule: dict | None = None
    when: datetime | None = None
    if mode not in SCHEDULE_MODES:
        errors[MODE_BLOCK_ID] = (
            "Choose one of one time, daily, weekdays, weekly, or custom cron."
        )
    weekday: int | None = None
    if mode == "weekly":
        try:
            if len(weekday_value) != 1:
                raise ValueError
            weekday = int(weekday_value, 10)
            if str(weekday) != weekday_value or not 0 <= weekday <= 6:
                raise ValueError
        except ValueError:
            errors[WEEKDAY_BLOCK_ID] = (
                "Choose a weekday from Monday to Sunday."
            )
    expiry_at: datetime | None = None
    if expiry_date or expiry_time:
        if not expiry_date or not expiry_time:
            errors[EXPIRY_DATE_BLOCK_ID] = (
                "Set both an expiry date and time, or clear both."
            )
        else:
            expiry_at, expiry_error = parse_local_due(
                expiry_date,
                expiry_time,
                zone,
            )
            if expiry_error:
                errors[EXPIRY_DATE_BLOCK_ID] = expiry_error
    if mode in SCHEDULE_MODES and not any(
        key != TITLE_BLOCK_ID for key in errors
    ):
        try:
            schedule = schedule_from_fields(
                mode,
                zone,
                date_value=date_value,
                time_value=time_value,
                weekday=weekday,
                cron=cron,
            )
        except (SlackReminderError, ReminderScheduleError) as exc:
            errors[_schedule_error_block(mode)] = str(exc)
        else:
            if expiry_at is not None:
                try:
                    canonical_expiry = parse_reminder_time(
                        expiry_at.isoformat()
                    )
                    if schedule.get("remind_at") and (
                        canonical_expiry
                        <= parse_reminder_time(schedule["remind_at"])
                    ):
                        errors[EXPIRY_DATE_BLOCK_ID] = (
                            "Expiry must be after the reminder time."
                        )
                    else:
                        schedule["expires_at"] = canonical_expiry.isoformat()
                        schedule = normalize_schedule(schedule)
                except (SlackReminderError, ReminderScheduleError) as exc:
                    errors[EXPIRY_DATE_BLOCK_ID] = str(exc)
            if not any(key != TITLE_BLOCK_ID for key in errors):
                try:
                    when = next_occurrence(schedule, now)
                except ReminderScheduleError as exc:
                    errors[_schedule_error_block(mode)] = str(exc)
                else:
                    if when is None:
                        if mode == "once" and expiry_at is not None:
                            errors[EXPIRY_DATE_BLOCK_ID] = (
                                "Expiry must be after the reminder time."
                            )
                        elif expiry_at is not None:
                            errors[EXPIRY_DATE_BLOCK_ID] = (
                                "Choose a future occurrence before expiry."
                            )
                        else:
                            errors[_schedule_error_block(mode)] = (
                                "Choose a future date and time."
                            )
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


def reminder_preview_text(
    schedule: dict,
    timezone: str,
    when: datetime,
) -> str:
    zone = normalize_timezone(timezone) or timezone
    when_utc = stored_utc(when)
    if when_utc is None:
        raise SlackReminderError("Choose a valid future schedule.")
    if schedule.get("cron"):
        summary = f"Repeats `{schedule['cron']}` in {zone}"
    else:
        summary = f"One time in {zone}"
    lines = [
        f"*Schedule preview*\n{summary}",
        f"Next private delivery: {local_time_label(when_utc, zone)}",
        f"UTC instant: {when_utc.isoformat()}",
    ]
    expiry = stored_utc(schedule.get("expires_at"))
    if expiry is not None:
        lines.append(f"Expires: {local_time_label(expiry, zone)}")
    return "\n".join(lines)


def _select_option(value: str, label: str) -> dict:
    return {
        "text": {"type": "plain_text", "text": label},
        "value": value,
    }


def _reminder_form_view(
    *,
    callback_id: str,
    metadata: str,
    timezone: str,
    title: str,
    mode: str = "once",
    cron: str = "",
    date_value: str = "",
    time_value: str = "",
    weekday: str = "0",
    expiry_date: str = "",
    expiry_time: str = "",
    preview_text: str | None = None,
    error_text: str | None = None,
    submit: str = "Save reminder",
) -> dict:
    if mode not in SCHEDULE_MODES:
        mode = "once"
    if weekday not in {str(value) for value, _ in WEEKDAY_OPTIONS}:
        weekday = "0"
    title_input = {
        "type": "plain_text_input",
        "action_id": TITLE_ACTION_ID,
        "min_length": 1,
        "max_length": 100,
        "placeholder": {"type": "plain_text", "text": "What should I remind you about?"},
    }
    clean_title = title[:100] if isinstance(title, str) else ""
    if clean_title:
        title_input["initial_value"] = clean_title
    mode_options = [
        _select_option(value, label)
        for value, label in MODE_OPTIONS
    ]
    selected_mode = next(
        option
        for option in mode_options
        if option["value"] == mode
    )
    mode_input = {
        "type": "static_select",
        "action_id": MODE_ACTION_ID,
        "options": mode_options,
        "initial_option": selected_mode,
    }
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
    blocks: list[dict] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "Private destination: your direct messages in this Slack workspace. "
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
            "block_id": MODE_BLOCK_ID,
            "dispatch_action": True,
            "label": {"type": "plain_text", "text": "Schedule"},
            "element": mode_input,
        },
    ]
    if mode == "once":
        blocks.extend(
            [
                {
                    "type": "input",
                    "block_id": DATE_BLOCK_ID,
                    "optional": True,
                    "label": {"type": "plain_text", "text": "Date"},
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
                    "label": {"type": "plain_text", "text": "Time"},
                    "element": time_input,
                },
            ]
        )
    elif mode in ("daily", "weekdays"):
        blocks.append(
            {
                "type": "input",
                "block_id": TIME_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Time"},
                "hint": {
                    "type": "plain_text",
                    "text": f"Local time in {timezone}.",
                },
                "element": time_input,
            }
        )
    elif mode == "weekly":
        weekday_options = [
            _select_option(str(value), label)
            for value, label in WEEKDAY_OPTIONS
        ]
        selected_weekday = next(
            option
            for option in weekday_options
            if option["value"] == weekday
        )
        blocks.extend(
            [
                {
                    "type": "input",
                    "block_id": WEEKDAY_BLOCK_ID,
                    "label": {"type": "plain_text", "text": "Weekday"},
                    "element": {
                        "type": "static_select",
                        "action_id": WEEKDAY_ACTION_ID,
                        "options": weekday_options,
                        "initial_option": selected_weekday,
                    },
                },
                {
                    "type": "input",
                    "block_id": TIME_BLOCK_ID,
                    "optional": True,
                    "label": {"type": "plain_text", "text": "Time"},
                    "hint": {
                        "type": "plain_text",
                        "text": f"Local time in {timezone}.",
                    },
                    "element": time_input,
                },
            ]
        )
    else:
        blocks.append(
            {
                "type": "input",
                "block_id": CRON_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "Custom cron"},
                "hint": {
                    "type": "plain_text",
                    "text": f"Five-field cron in {timezone}.",
                },
                "element": cron_input,
            }
        )
    blocks.extend(
        [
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
        ]
    )
    if error_text:
        blocks.append(
            {
                "type": "section",
                "block_id": PREVIEW_BLOCK_ID,
                "text": {
                    "type": "mrkdwn",
                    "text": f":warning: {escape_slack_text(error_text)}",
                },
            }
        )
    elif preview_text:
        blocks.append(
            {
                "type": "section",
                "block_id": PREVIEW_BLOCK_ID,
                "text": {"type": "mrkdwn", "text": preview_text},
            }
        )
    blocks.append(
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Preview schedule"},
                    "action_id": ACTION_PREVIEW_REMINDER,
                    "value": "{}",
                }
            ],
        }
    )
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
        "blocks": blocks,
    }


def create_reminder_modal_view(
    team: str,
    user: str,
    request_id: str,
    timezone: str,
    title: str = "",
    page: int = 0,
    status_filter: str = "all",
    *,
    mode: str = "once",
    cron: str = "",
    date_value: str = "",
    time_value: str = "",
    weekday: str = "0",
    expiry_date: str = "",
    expiry_time: str = "",
) -> dict:
    draft_title = title[:100] if isinstance(title, str) else ""
    draft = {
        "mode": mode,
        "title": draft_title,
        "cron": cron,
        "date": date_value,
        "time": time_value,
        "weekday": weekday,
        "expiry_date": expiry_date,
        "expiry_time": expiry_time,
    }
    return _reminder_form_view(
        callback_id=MODAL_CREATE_REMINDER,
        metadata=create_modal_metadata(
            team,
            user,
            request_id,
            page,
            draft=draft,
            status_filter=status_filter,
        ),
        timezone=timezone,
        title=draft_title,
        mode=mode,
        cron=cron,
        date_value=date_value,
        time_value=time_value,
        weekday=weekday,
        expiry_date=expiry_date,
        expiry_time=expiry_time,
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
    mode = "custom" if cron else "once"
    date_value, time_value = _local_fields(schedule.get("remind_at"), timezone)
    expiry_date, expiry_time = _local_fields(schedule.get("expires_at"), timezone)
    draft_title = str(reminder.get("title") or "")[:100]
    draft = {
        "mode": mode,
        "title": draft_title,
        "cron": cron,
        "date": date_value,
        "time": time_value,
        "weekday": "0",
        "expiry_date": expiry_date,
        "expiry_time": expiry_time,
    }
    return _reminder_form_view(
        callback_id=MODAL_EDIT_REMINDER,
        metadata=reminder_modal_metadata(
            team,
            user,
            str(reminder["_id"]),
            reminder.get("revision", 0),
            page,
            draft=draft,
        ),
        timezone=timezone,
        title=draft_title,
        mode=mode,
        cron=cron,
        date_value=date_value,
        time_value=time_value,
        expiry_date=expiry_date,
        expiry_time=expiry_time,
        submit="Save changes",
    )


def rebuild_reminder_modal_view(
    view: object,
    timezone: str,
    fields: dict[str, str],
    *,
    preview_text: str | None = None,
    error_text: str | None = None,
) -> dict | None:
    if not isinstance(view, dict):
        return None
    callback_id = view.get("callback_id")
    raw_metadata = view.get("private_metadata")
    if callback_id == MODAL_CREATE_REMINDER:
        metadata = parse_create_modal_metadata(raw_metadata)
        if metadata is None:
            return None
        encoded = create_modal_metadata(
            metadata["team"],
            metadata["user"],
            metadata["request_id"],
            metadata["page"],
            draft=fields,
            status_filter=metadata.get("status_filter", "all"),
        )
        submit = "Save reminder"
    elif callback_id == MODAL_EDIT_REMINDER:
        metadata = parse_reminder_modal_metadata(raw_metadata)
        if metadata is None:
            return None
        encoded = reminder_modal_metadata(
            metadata["team"],
            metadata["user"],
            metadata["reminder"],
            metadata["revision"],
            metadata["page"],
            draft=fields,
        )
        submit = "Save changes"
    else:
        return None
    mode = fields.get("mode", "")
    return _reminder_form_view(
        callback_id=callback_id,
        metadata=encoded,
        timezone=timezone,
        title=fields.get("title", ""),
        mode=mode if mode in SCHEDULE_MODES else "once",
        cron=fields.get("cron", ""),
        date_value=fields.get("date", ""),
        time_value=fields.get("time", ""),
        weekday=fields.get("weekday", "0"),
        expiry_date=fields.get("expiry_date", ""),
        expiry_time=fields.get("expiry_time", ""),
        preview_text=preview_text,
        error_text=error_text,
        submit=submit,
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
    *,
    status_filter: str = "all",
) -> list[dict]:
    status_filter = normalize_reminder_status_filter(status_filter)
    reminder_id = str(item["_id"])
    revision = item.get("revision", 0)
    action_value = reminder_action_value(
        team,
        user,
        reminder_id,
        revision,
        page,
        status_filter,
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
            page_action_value(team, user, page, status_filter),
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


def reminder_detail_modal_view(
    item: dict,
    team: str,
    user: str,
) -> dict:
    return {
        "type": "modal",
        "title": {"type": "plain_text", "text": "Reminder details"},
        "close": {"type": "plain_text", "text": "Close"},
        "blocks": [
            block
            for block in reminder_details_blocks(item, team, user)
            if block.get("type") != "actions"
        ],
    }


def _list_row_buttons(
    item: dict,
    team: str,
    user: str,
    page: int,
    status_filter: str,
) -> list[dict]:
    value = reminder_action_value(
        team,
        user,
        str(item["_id"]),
        item.get("revision", 0),
        page,
        status_filter,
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
    *,
    status_filter: str = "all",
) -> list[dict]:
    status_filter = normalize_reminder_status_filter(status_filter)
    filter_labels = {
        "all": "All",
        "active": "Active",
        "paused": "Paused",
        "finished": "Finished",
    }
    filter_actions = (
        ("All", ACTION_FILTER_ALL_REMINDERS, "all"),
        ("Active", ACTION_FILTER_ACTIVE_REMINDERS, "active"),
        ("Paused", ACTION_FILTER_PAUSED_REMINDERS, "paused"),
        ("Finished", ACTION_FILTER_FINISHED_REMINDERS, "finished"),
    )
    blocks: list[dict] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Your private reminders"},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "Only you can see these reminders. Delivery is always a private DM. "
                    f"Showing: *{filter_labels[status_filter]}*."
                ),
            },
        },
        {
            "type": "actions",
            "elements": [
                *[
                    _button(
                        label,
                        action_id,
                        page_action_value(team, user, 0, value),
                        style=(
                            "primary"
                            if status_filter == value
                            else None
                        ),
                    )
                    for label, action_id, value in filter_actions
                ],
                _button(
                    "New reminder",
                    ACTION_NEW_REMINDER,
                    page_action_value(team, user, page, status_filter),
                ),
            ],
        },
    ]
    if not rows:
        if status_filter == "all":
            empty_text = (
                "No private reminders yet. Use the **New reminder** button, "
                "`/pbot remind [text]`, or the **Create Reminder** message shortcut."
            )
        else:
            empty_text = (
                f"No {filter_labels[status_filter].lower()} private reminders. "
                "Use **New reminder** or change the filter."
            )
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": empty_text,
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
                "elements": _list_row_buttons(
                    item,
                    team,
                    user,
                    page,
                    status_filter,
                ),
            }
        )
    page_buttons = []
    if page > 0:
        page_buttons.append(
            _button(
                "Previous",
                ACTION_PREV_REMINDER_PAGE,
                page_action_value(
                    team,
                    user,
                    page - 1,
                    status_filter,
                ),
            )
        )
    if has_more:
        page_buttons.append(
            _button(
                "Next",
                ACTION_NEXT_REMINDER_PAGE,
                page_action_value(
                    team,
                    user,
                    page + 1,
                    status_filter,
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
    status_filter: str = "all",
) -> tuple[list[dict], int]:
    status_filter = normalize_reminder_status_filter(status_filter)
    rows, current, has_more = list_standalone_reminders(
        db,
        team,
        account,
        recipient,
        page,
        status_filter=status_filter,
    )
    return (
        reminders_list_blocks(
            rows,
            team,
            recipient,
            current,
            has_more,
            status_filter=status_filter,
        ),
        current,
    )


def detail_reminder_page(
    db: Database,
    team: str,
    account: ObjectId,
    recipient: str,
    reminder_id: str,
    revision: int | None = None,
    page: int = 0,
    status_filter: str = "all",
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
    return reminder_details_blocks(
        item,
        team,
        recipient,
        page,
        status_filter=status_filter,
    )
