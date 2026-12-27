import copy
import datetime
from typing import Optional, Tuple, Dict, Any, List, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import dateparser
from bson.objectid import ObjectId

from classes.DailyJobManager import DailyJobManager
from classes.DailyJob import CronSchedule, OneTimeSchedule2, ScheduleConfig
from classes.OpenAIFunctions import OpenAIFunctions
from config.db import mongo_db
from config.env import settings
from services.account_service import owner_account_id
from services.due_datetime import DueDateService
from services.time_input import normalize_dotted_time_notation, parse_clock_time


class HabitFunctions:
    @staticmethod
    def _resolve_tzinfo(timezone: Optional[str]):
        timezone_value = str(timezone or "").strip()
        if not timezone_value:
            return None

        try:
            return ZoneInfo(timezone_value)
        except ZoneInfoNotFoundError:
            return None

    @staticmethod
    def _normalize_recorded_datetime(
        value: datetime.datetime,
        timezone: Optional[str] = None,
    ) -> datetime.datetime:
        parsed = value.replace(microsecond=0)
        tzinfo = HabitFunctions._resolve_tzinfo(timezone)

        if parsed.tzinfo is not None:
            return parsed.astimezone().replace(tzinfo=None)
        if tzinfo is not None:
            return parsed.replace(tzinfo=tzinfo).astimezone().replace(tzinfo=None)
        return parsed

    @staticmethod
    def _parse_recorded_datetime_local(
        value: str,
        *,
        timezone: Optional[str] = None,
        locale_code: Optional[str] = None,
    ) -> Optional[datetime.datetime]:
        text = str(value or "").strip()
        if not text:
            return None

        timezone_value = (timezone or "").strip()
        tzinfo = HabitFunctions._resolve_tzinfo(timezone_value)
        base_now = datetime.datetime.now(tzinfo) if tzinfo else datetime.datetime.now()
        settings: Dict[str, Any] = {
            "PREFER_DATES_FROM": "past",
            "RELATIVE_BASE": base_now,
            "RETURN_AS_TIMEZONE_AWARE": bool(tzinfo),
            "DATE_ORDER": DueDateService.locale_date_order(
                locale_code,
                timezone=timezone_value,
            ),
        }
        if timezone_value:
            settings["TIMEZONE"] = timezone_value
            settings["TO_TIMEZONE"] = timezone_value

        parsed: Optional[datetime.datetime] = None
        normalized_locale = DueDateService.normalize_locale_code(locale_code)
        locales: List[str] = []
        if normalized_locale:
            locales.append(normalized_locale)
            language = normalized_locale.split("-", 1)[0].strip()
            if language and language not in locales:
                locales.append(language)

        if locales:
            try:
                parsed = dateparser.parse(
                    text,
                    locales=locales,
                    settings=settings,
                )
            except Exception:
                parsed = None

        if parsed is None:
            try:
                parsed = dateparser.parse(
                    text,
                    settings=settings,
                )
            except Exception:
                parsed = None

        if parsed is None:
            return None

        return HabitFunctions._normalize_recorded_datetime(
            parsed,
            timezone=timezone,
        )

    @staticmethod
    def parse_completion_timestamp(
        value: str,
        *,
        timezone: Optional[str] = None,
        locale_code: Optional[str] = None,
    ) -> datetime.datetime:
        text = str(value or "").strip()
        if not text:
            raise ValueError("Date cannot be empty.")

        parsed = DueDateService.coerce_due_datetime(text)
        if parsed is not None:
            parsed = HabitFunctions._normalize_recorded_datetime(
                parsed,
                timezone=timezone,
            )
        else:
            parsed = HabitFunctions._parse_recorded_datetime_local(
                text,
                timezone=timezone,
                locale_code=locale_code,
            )

        if parsed is None:
            parsed = OpenAIFunctions.parse_habit_record_datetime(
                text,
                timezone=timezone,
            )

        if parsed is None:
            raise ValueError(
                "I couldn't understand that date. Try `yesterday`, "
                "`2026-04-18`, or `2026-04-18 21:00`."
            )

        now = datetime.datetime.now().replace(microsecond=0)
        if parsed > now:
            raise ValueError("Habit records cannot be in the future.")

        return parsed

    @staticmethod
    def _normalize_scope(scope: Optional[str]) -> str:
        return scope if scope in ("channel", "personal") else "channel"

    @staticmethod
    def _channel_scope_query() -> Dict[str, Any]:
        return {
            "$or": [
                {"scope": "channel"},
                {"scope": {"$exists": False}},
                {"scope": None},
                {"scope": ""},
            ]
        }

    @staticmethod
    def _scope_query(
        guild_id: Optional[int],
        user_id: Optional[int],
        channel_id: Optional[int],
        scope: str = "channel",
    ) -> Dict[str, Any]:
        raw_scope = str(scope or "").strip().lower()
        if guild_id is None:
            return {
                "scope": "personal",
                "user_id": user_id,
            }

        if raw_scope in {"guild", "server", "all_server"}:
            return {
                "guild_id": guild_id,
                **HabitFunctions._channel_scope_query(),
            }

        scope_value = HabitFunctions._normalize_scope(raw_scope)
        if guild_id is None:
            scope_value = "personal"

        if scope_value == "personal":
            return {
                "scope": "personal",
                "user_id": user_id,
            }

        return {
            "guild_id": guild_id,
            "channel_id": channel_id,
            **HabitFunctions._channel_scope_query(),
        }

    @staticmethod
    def insert_habit_task(
        habit: Dict[str, Any],
        reminder_time: datetime.time,
        timezone: Optional[str] = None,
    ) -> None:
        expression = f"{reminder_time.minute} {reminder_time.hour} * * *"
        schedule = CronSchedule(expression=expression, timezone=timezone)
        habit_id = str(habit.get("_id"))
        guild_id = habit.get("guild_id")
        manager = DailyJobManager()
        manager.insert_job(
            guild_id=guild_id,
            channel_id=habit.get("channel_id"),
            type="habit",
            data={"habit_id": habit_id},
            schedule=schedule,
            account_id=habit.get("account_id") or owner_account_id(mongo_db, habit.get("user_id")),
        )

    @staticmethod
    def _copy_job_schedule(schedule: Any) -> Optional[ScheduleConfig]:
        if schedule is None:
            return None
        if isinstance(schedule, Mapping):
            mode = str(schedule.get("mode") or "").strip().lower()
            if mode == "cron":
                return CronSchedule(
                    expression=str(schedule.get("expression") or "").strip(),
                    timezone=schedule.get("timezone"),
                )
            if mode == "one-time":
                return OneTimeSchedule2(
                    datetime=str(schedule.get("datetime") or "").strip()
                )
        if isinstance(schedule, CronSchedule):
            return copy.deepcopy(schedule)
        if isinstance(schedule, OneTimeSchedule2):
            return copy.deepcopy(schedule)
        return None

    @staticmethod
    def duplicate_habit(
        habit_id: str,
        guild_id: Optional[int],
        user_id: int,
    ) -> Optional[Dict[str, Any]]:
        habit = HabitFunctions.fetch_habit(
            habit_id,
            guild_id=guild_id,
            user_id=user_id,
        )
        if habit is None:
            return None

        original_habit_id = str(habit.get("_id") or "")
        document = copy.deepcopy(habit)
        document.pop("_id", None)
        document.pop("revision", None)
        document.pop("mcp_request_id", None)
        document.pop("mcp_duplicate_of", None)
        document["created"] = datetime.datetime.now().isoformat()
        document["completitions"] = []
        document["account_id"] = document.get("account_id") or owner_account_id(mongo_db, user_id)

        result = mongo_db["habits"].insert_one(document)
        document["_id"] = result.inserted_id

        manager = DailyJobManager()
        for job in HabitFunctions.list_habit_tasks(original_habit_id, habit.get("guild_id")):
            copied_data = copy.deepcopy(job.data or {})
            copied_data["habit_id"] = str(document["_id"])
            copied_schedule = HabitFunctions._copy_job_schedule(job.schedule)
            if copied_schedule is None:
                continue
            manager.insert_job(
                guild_id=job.guild_id,
                channel_id=job.channel_id,
                type=job.type,
                data=copied_data,
                schedule=copied_schedule,
                account_id=document.get("account_id"),
            )

        return document

    @staticmethod
    def _parse_habit_reminder_time(
        reminder: Optional[str],
        timezone: Optional[str] = None,
    ) -> Optional[datetime.time]:
        reminder_text = (
            normalize_dotted_time_notation(reminder, time_only=True).strip()
            if reminder
            else ""
        )
        if not reminder_text:
            return None

        parsed_time = parse_clock_time(reminder_text, allow_ambiguous_dotted=True)
        if parsed_time is not None:
            return parsed_time

        api_key = settings.openai_api_key
        if not api_key:
            raise ValueError("OpenAI API key is not configured.")

        reminder_time = OpenAIFunctions.parse_reminder_time(
            reminder_text,
            api_key=api_key,
            timezone=timezone,
        )
        if reminder_time is None:
            raise ValueError(
                "I couldn't understand that reminder time. Try '8am' or '20:30'."
            )

        return reminder_time

    @staticmethod
    def insert_habit(
        guild_id: Optional[int],
        user_id: int,
        channel_id: Optional[int],
        name: str,
        description: Optional[str] = None,
        reminder: Optional[str] = None,
        timezone: Optional[str] = None,
        scope: str = "channel",
    ) -> Tuple[Dict[str, Any], Optional[datetime.time]]:
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("Habit name cannot be empty.")

        scope_value = HabitFunctions._normalize_scope(scope)
        if guild_id is None:
            scope_value = "personal"

        cleaned_description = description.strip() if description else None
        if cleaned_description == "":
            cleaned_description = None

        reminder_time = HabitFunctions._parse_habit_reminder_time(
            reminder,
            timezone,
        )

        document: Dict[str, Any] = {
            "scope": scope_value,
            "guild_id": None if scope_value == "personal" else guild_id,
            "user_id": user_id,
            "account_id": owner_account_id(mongo_db, user_id),
            "channel_id": None if scope_value == "personal" else channel_id,
            "name": cleaned_name,
            "description": cleaned_description,
            "created": datetime.datetime.now().isoformat(),
            "completitions": [],
        }

        result = mongo_db["habits"].insert_one(document)
        document["_id"] = result.inserted_id

        return document, reminder_time

    @staticmethod
    def update_habit(
        habit_id: str,
        guild_id: Optional[int],
        user_id: int,
        channel_id: Optional[int],
        name: str,
        description: Optional[str] = None,
        reminder: Optional[str] = None,
        timezone: Optional[str] = None,
        scope: str = "channel",
    ) -> Tuple[Optional[Dict[str, Any]], Optional[datetime.time]]:
        habit = HabitFunctions.fetch_habit(
            habit_id,
            guild_id=guild_id,
            user_id=user_id,
        )
        if habit is None:
            return None, None

        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("Habit name cannot be empty.")

        scope_value = HabitFunctions._normalize_scope(scope)
        if guild_id is None:
            scope_value = "personal"

        cleaned_description = description.strip() if description else None
        if cleaned_description == "":
            cleaned_description = None

        reminder_time = HabitFunctions._parse_habit_reminder_time(
            reminder,
            timezone,
        )

        updated_fields: Dict[str, Any] = {
            "scope": scope_value,
            "guild_id": None if scope_value == "personal" else guild_id,
            "channel_id": None if scope_value == "personal" else channel_id,
            "name": cleaned_name,
            "description": cleaned_description,
        }

        mongo_db["habits"].update_one(
            {"_id": habit["_id"]},
            {"$set": updated_fields, "$inc": {"revision": 1}},
        )

        updated_habit = mongo_db["habits"].find_one({"_id": habit["_id"]})
        return updated_habit, reminder_time

    @staticmethod
    def delete_habit(
        habit_id: str,
        guild_id: Optional[int],
        user_id: Optional[int] = None,
    ) -> bool:
        habit = HabitFunctions.fetch_habit(
            habit_id,
            guild_id=guild_id,
            user_id=user_id,
        )
        if habit is None:
            return False

        habit_jobs = HabitFunctions.list_habit_tasks(
            habit_id,
            habit.get("guild_id"),
        )
        deleted = mongo_db["habits"].delete_one({"_id": habit["_id"]})
        if deleted.deleted_count <= 0:
            return False

        manager = DailyJobManager()
        for job in habit_jobs:
            try:
                manager.delete_job(str(job.id), guild_id=job.guild_id)
            except Exception:
                continue

        return True

    @staticmethod
    def fetch_habit_in_scope(
        habit_id: str,
        guild_id: Optional[int],
        user_id: Optional[int],
        channel_id: Optional[int],
        scope: str = "channel",
    ) -> Optional[Dict[str, Any]]:
        try:
            object_id = ObjectId(habit_id)
        except Exception:
            return None

        query = HabitFunctions._scope_query(
            guild_id,
            user_id,
            channel_id,
            scope,
        )
        query["_id"] = object_id
        return mongo_db["habits"].find_one(query)

    @staticmethod
    def find_habits_by_name(
        guild_id: Optional[int],
        user_id: Optional[int],
        channel_id: Optional[int],
        name: str,
        scope: str = "channel",
    ) -> List[Dict[str, Any]]:
        normalized_name = " ".join(str(name or "").strip().lower().split())
        if not normalized_name:
            return []

        query = HabitFunctions._scope_query(
            guild_id,
            user_id,
            channel_id,
            scope,
        )
        habits = list(mongo_db["habits"].find(query).sort("_id", 1))
        return [
            habit
            for habit in habits
            if " ".join(str(habit.get("name") or "").strip().lower().split())
            == normalized_name
        ]

    @staticmethod
    def autocomplete_habits(
        guild_id: Optional[int],
        user_id: Optional[int],
        channel_id: Optional[int],
        query: str,
        scope: str = "channel",
        limit: int = 25,
    ) -> List[Dict[str, Any]]:
        resolved_limit = max(1, min(limit, 25))
        normalized_query = " ".join(str(query or "").strip().lower().split())
        mongo_query = HabitFunctions._scope_query(
            guild_id,
            user_id,
            channel_id,
            scope,
        )
        habits = list(
            mongo_db["habits"]
            .find(mongo_query)
            .sort("_id", -1)
            .limit(200)
        )

        if not normalized_query:
            return habits[:resolved_limit]

        matches: List[Dict[str, Any]] = []
        for habit in habits:
            habit_name = " ".join(str(habit.get("name") or "").strip().lower().split())
            if normalized_query in habit_name:
                matches.append(habit)
            if len(matches) >= resolved_limit:
                break

        return matches

    @staticmethod
    def list_habits(
        guild_id: Optional[int],
        user_id: Optional[int],
        channel_id: Optional[int],
        mode: str = "all",
        scope: str = "channel",
    ) -> List[Dict[str, Any]]:
        query = HabitFunctions._scope_query(
            guild_id,
            user_id,
            channel_id,
            scope,
        )
        cursor = mongo_db["habits"].find(query).sort("_id", 1)
        habits = list(cursor)

        if mode == "incomplete":
            habits = [
                habit for habit in habits if HabitFunctions.needs_completion_today(habit)
            ]
        elif mode == "skipped":
            habits = [
                habit
                for habit in habits
                if HabitFunctions.today_status(habit) == "skip"
            ]

        return habits

    @staticmethod
    def fetch_habit(
        habit_id: str,
        guild_id: Optional[int] = None,
        user_id: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        try:
            object_id = ObjectId(habit_id)
        except Exception:
            return None

        habit = mongo_db["habits"].find_one({"_id": object_id})
        if habit is None:
            return None

        scope_value = HabitFunctions._normalize_scope(
            str(habit.get("scope") or "channel")
        )
        if (
            scope_value == "personal"
            and user_id is not None
            and int(habit.get("user_id") or 0) != int(user_id)
        ):
            return None
        if (
            scope_value == "channel"
            and guild_id is not None
            and habit.get("guild_id") != guild_id
        ):
            return None

        return habit

    @staticmethod
    def _habit_task_matches(
        data: Optional[Mapping[str, Any]],
        habit_id: str,
    ) -> bool:
        return str((data or {}).get("habit_id") or "") == str(habit_id)

    @staticmethod
    def list_habit_tasks(
        habit_id: str,
        guild_id: Optional[int] = None,
    ) -> List[Any]:
        manager = DailyJobManager()
        jobs = manager.list_jobs(guild_id=guild_id)
        return [
            job
            for job in jobs
            if job.type == "habit"
            and HabitFunctions._habit_task_matches(job.data, habit_id)
        ]

    @staticmethod
    def get_habit_reminder_time(
        habit_id: str,
        guild_id: Optional[int] = None,
    ) -> Optional[datetime.time]:
        jobs = HabitFunctions.list_habit_tasks(habit_id, guild_id)
        if not jobs:
            return None

        schedule = jobs[0].schedule
        if not isinstance(schedule, Mapping):
            return None

        expression = str(schedule.get("expression") or "").strip()
        parts = expression.split()
        if len(parts) < 2:
            return None

        try:
            minute = int(parts[0])
            hour = int(parts[1])
            return datetime.time(hour=hour, minute=minute)
        except ValueError:
            return None

    @staticmethod
    def sync_habit_tasks(
        habit: Dict[str, Any],
        reminder_time: Optional[datetime.time],
        timezone: Optional[str] = None,
    ) -> None:
        manager = DailyJobManager()
        habit_id = str(habit.get("_id") or "")
        guild_id = habit.get("guild_id")

        for job in HabitFunctions.list_habit_tasks(habit_id, guild_id):
            manager.delete_job(str(job.id), guild_id=job.guild_id)

        if reminder_time is not None:
            HabitFunctions.insert_habit_task(habit, reminder_time, timezone)

    @staticmethod
    def add_completion(
        habit_id: str,
        guild_id: Optional[int],
        mode: str,
        user_id: Optional[int] = None,
        timestamp: Optional[datetime.datetime] = None,
    ) -> bool:
        if mode not in {"complete", "skip", "incomplete"}:
            return False

        habit = HabitFunctions.fetch_habit(
            habit_id,
            guild_id=guild_id,
            user_id=user_id,
        )
        if habit is None:
            return False

        recorded_at = (
            HabitFunctions._normalize_recorded_datetime(timestamp)
            if timestamp is not None
            else datetime.datetime.now().replace(microsecond=0)
        )
        if recorded_at > datetime.datetime.now().replace(microsecond=0):
            raise ValueError("Habit records cannot be in the future.")

        entry = {
            "timestamp": recorded_at.isoformat(),
            "mode": mode,
        }

        result = mongo_db["habits"].update_one(
            {"_id": habit["_id"]},
            {"$push": {"completitions": entry}, "$inc": {"revision": 1}},
        )

        return result.modified_count > 0

    @staticmethod
    def _parse_timestamp(value: Any) -> Optional[datetime.datetime]:
        if isinstance(value, datetime.datetime):
            dt = value
        elif isinstance(value, str):
            try:
                dt = datetime.datetime.fromisoformat(value)
            except ValueError:
                return None
        else:
            return None

        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)

        return dt

    @staticmethod
    def today_status(habit: Dict[str, Any]) -> Optional[str]:
        completions = habit.get("completitions", [])
        if not isinstance(completions, list) or not completions:
            return None

        today = datetime.datetime.now().date()
        latest_dt: Optional[datetime.datetime] = None
        latest_mode: Optional[str] = None

        for entry in completions:
            if not isinstance(entry, dict):
                continue
            mode = entry.get("mode")
            timestamp = entry.get("timestamp")
            if not mode or not timestamp:
                continue
            parsed = HabitFunctions._parse_timestamp(timestamp)
            if parsed is None or parsed.date() != today:
                continue
            if latest_dt is None or parsed >= latest_dt:
                latest_dt = parsed
                latest_mode = str(mode)

        return latest_mode

    @staticmethod
    def needs_completion_today(habit: Dict[str, Any]) -> bool:
        status = HabitFunctions.today_status(habit)
        return status not in {"complete", "skip"}

    @staticmethod
    def recent_progress(habit: Dict[str, Any], days: int = 5) -> List[str]:
        days = max(1, days)
        today = datetime.datetime.now().date()
        created_value = habit.get("created")
        created_dt = HabitFunctions._parse_timestamp(created_value)
        if created_dt is not None:
            days_since_created = (today - created_dt.date()).days
            days = max(1, min(days, days_since_created + 1))

        completions = habit.get("completitions", [])
        day_status: Dict[datetime.date, Tuple[datetime.datetime, str]] = {}

        if isinstance(completions, list):
            for entry in completions:
                if not isinstance(entry, dict):
                    continue
                mode = entry.get("mode")
                timestamp = entry.get("timestamp")
                if not mode or not timestamp:
                    continue
                parsed = HabitFunctions._parse_timestamp(timestamp)
                if parsed is None:
                    continue
                day = parsed.date()
                if day < today - datetime.timedelta(days=days - 1) or day > today:
                    continue
                existing = day_status.get(day)
                if existing is None or parsed >= existing[0]:
                    day_status[day] = (parsed, str(mode))

        progress: List[str] = []
        for offset in range(days - 1, -1, -1):
            day = today - datetime.timedelta(days=offset)
            status = day_status.get(day)
            if status:
                progress.append(status[1])
            else:
                progress.append("incomplete")

        return progress
