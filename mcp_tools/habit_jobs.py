import copy
from collections.abc import Mapping
from datetime import time

from pymongo.database import Database

from schemas.schedules import CronSchedule
from schemas.tasks import HabitTaskData


def _parse_reminder_schedule(task: dict) -> tuple[time, str | None] | None:
    schedule = task.get("schedule")
    if not isinstance(schedule, Mapping):
        return None
    parts = str(schedule.get("expression") or "").strip().split()
    if len(parts) < 2:
        return None
    try:
        minute = int(parts[0])
        hour = int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    timezone = str(schedule.get("timezone") or "").strip() or None
    return time(hour=hour, minute=minute), timezone


def list_habit_tasks(db: Database, habit_id: str) -> list[dict]:
    return list(
        db.tasks.find({
            "type": "habit",
            "data.habit_id": str(habit_id),
        }).sort("_id", 1)
    )


def get_habit_reminder(db: Database, habit_id: str) -> tuple[time | None, str | None]:
    for task in list_habit_tasks(db, habit_id):
        parsed = _parse_reminder_schedule(task)
        if parsed is not None:
            return parsed
    return None, None


def reminder_map(db: Database) -> dict[str, tuple[time | None, str | None]]:
    reminders: dict[str, tuple[time | None, str | None]] = {}
    for task in db.tasks.find({"type": "habit"}).sort("_id", 1):
        data = task.get("data") or {}
        habit_id = str(data.get("habit_id") or "")
        if not habit_id or habit_id in reminders:
            continue
        parsed = _parse_reminder_schedule(task)
        if parsed is not None:
            reminders[habit_id] = parsed
    return reminders


def sync_habit_reminder(
    db: Database,
    habit_id: str,
    account_id,
    reminder_time: time | None,
    timezone: str | None,
) -> None:
    delete_habit_tasks(db, habit_id)
    if reminder_time is None:
        return
    expression = f"{reminder_time.minute} {reminder_time.hour} * * *"
    schedule = CronSchedule(
        expression=expression,
        timezone=timezone,
    ).model_dump()
    db.tasks.insert_one({
        "guild_id": None,
        "channel_id": None,
        "type": "habit",
        "data": HabitTaskData(habit_id=str(habit_id)).model_dump(),
        "schedule": schedule,
        "last_run": None,
        "account_id": account_id,
    })


def duplicate_habit_tasks(
    db: Database,
    source_id: str,
    new_id: str,
    account_id,
) -> None:
    for task in list_habit_tasks(db, source_id):
        data = copy.deepcopy(task.get("data") or {})
        data["habit_id"] = str(new_id)
        db.tasks.insert_one({
            "guild_id": task.get("guild_id"),
            "channel_id": task.get("channel_id"),
            "type": task.get("type") or "habit",
            "data": data,
            "schedule": copy.deepcopy(task.get("schedule") or {}),
            "last_run": None,
            "account_id": task.get("account_id") or account_id,
        })


def delete_habit_tasks(db: Database, habit_id: str) -> None:
    db.tasks.delete_many({
        "type": "habit",
        "data.habit_id": str(habit_id),
    })
