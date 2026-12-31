from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from services.todo_service import TodoValidationError, guarded_lists, personal_query


LINK_TTL = timedelta(minutes=10)
RATE_WINDOW_SECONDS = 10 * 60
RATE_LIMIT = 5
PENDING_STATES = ("issued", "claimed", "awaiting")
_MAX_DISCORD_ID = 2**63 - 1


def current_utc() -> datetime:
    return datetime.now(UTC)


def ensure_link_indexes(db: Database) -> None:
    links = db.slack_discord_links
    links.create_index(
        [("team", 1), ("user", 1)],
        unique=True,
        name="slack_discord_one_link_per_pair",
    )
    links.create_index(
        "discord_id",
        unique=True,
        partialFilterExpression={"discord_id": {"$exists": True}},
        name="slack_discord_one_link_per_discord_user",
    )
    links.create_index(
        "digest",
        unique=True,
        partialFilterExpression={"digest": {"$exists": True}},
        name="slack_discord_unique_code_digest",
    )
    links.create_index("expires_at", expireAfterSeconds=0, name="slack_discord_expiry")
    db.slack_discord_link_limits.create_index(
        "expires_at", expireAfterSeconds=0, name="slack_discord_rate_limit_expiry"
    )


def _valid_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 200


def _valid_discord_id(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 < value <= _MAX_DISCORD_ID
    )


def _consume_rate_limit(db: Database, scope: str, subject: str, now: datetime) -> None:
    bucket = int(now.timestamp()) // RATE_WINDOW_SECONDS
    key = f"{scope}:{subject}:{bucket}"
    expires_at = datetime.fromtimestamp(
        (bucket + 1) * RATE_WINDOW_SECONDS, UTC
    )
    limits = db.slack_discord_link_limits
    query = {"_id": key}
    update = {
        "$inc": {"count": 1},
        "$setOnInsert": {"expires_at": expires_at},
    }
    try:
        record = limits.find_one_and_update(
            query, update, upsert=True, return_document=ReturnDocument.AFTER
        )
    except DuplicateKeyError:
        record = limits.find_one_and_update(
            query, update, upsert=True, return_document=ReturnDocument.AFTER
        )
    if record is None or record.get("count", 0) > RATE_LIMIT:
        raise TodoValidationError(
            "Too many connection attempts. Wait a few minutes and try again."
        )


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def issue(db: Database, team: str, user: str) -> tuple[ObjectId, str]:
    now = current_utc()
    if not _valid_text(team) or not _valid_text(user):
        raise TodoValidationError("Verified Slack workspace and user are required.")
    _consume_rate_limit(db, "issue", f"{team}:{user}", now)

    links = db.slack_discord_links
    for _ in range(3):
        existing = links.find_one(
            {"team": team, "user": user},
            {"_id": 1, "state": 1},
        )
        if existing is None:
            break
        if existing.get("state") == "active":
            raise TodoValidationError("Discord is already connected for this Slack account.")
        deleted = links.delete_one(
            {"_id": existing["_id"], "state": {"$in": list(PENDING_STATES)}}
        )
        if deleted.deleted_count:
            break
    else:
        raise TodoValidationError("Connection changed. Open Home and try again.")

    code = secrets.token_urlsafe(16)
    request_id = ObjectId()
    document = {
        "_id": request_id,
        "team": team,
        "user": user,
        "state": "issued",
        "digest": _digest(code),
        "created_at": now,
        "expires_at": now + LINK_TTL,
    }
    try:
        links.insert_one(document)
    except DuplicateKeyError:
        raise TodoValidationError(
            "Connection changed. Open Home and try again."
        ) from None
    return request_id, code


def claim(db: Database, code: str, discord_id: int) -> dict | None:
    now = current_utc()
    if not _valid_discord_id(discord_id):
        return None
    _consume_rate_limit(db, "claim", str(discord_id), now)
    db.slack_discord_links.delete_many(
        {
            "discord_id": discord_id,
            "state": {"$in": ["claimed", "awaiting"]},
            "expires_at": {"$lte": now},
        }
    )
    if not isinstance(code, str) or not code or len(code) > 200:
        return None
    try:
        record = db.slack_discord_links.find_one_and_update(
            {
                "digest": _digest(code),
                "state": "issued",
                "expires_at": {"$gt": now},
            },
            {
                "$set": {
                    "state": "claimed",
                    "discord_id": discord_id,
                    "claimed_at": now,
                },
                "$unset": {"digest": ""},
            },
            projection={"_id": 1, "team": 1, "user": 1},
            return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError:
        return None
    if record is None:
        return None
    return {
        "_id": record["_id"],
        "team": record["team"],
        "user": record["user"],
    }


def _owned_personal_list(db: Database, discord_id: int, list_id: ObjectId) -> dict | None:
    return db.todo_lists.find_one(
        {"$and": [personal_query(discord_id), {"_id": list_id}]}
    )


def select_list(
    db: Database, key: ObjectId, discord_id: int, list_id: ObjectId
) -> bool:
    if (
        not isinstance(key, ObjectId)
        or not _valid_discord_id(discord_id)
        or not isinstance(list_id, ObjectId)
    ):
        return False
    now = current_utc()
    record = db.slack_discord_links.find_one(
        {
            "_id": key,
            "state": "claimed",
            "discord_id": discord_id,
            "expires_at": {"$gt": now},
        },
        {"_id": 1},
    )
    if record is None or _owned_personal_list(db, discord_id, list_id) is None:
        return False
    result = db.slack_discord_links.update_one(
        {
            "_id": key,
            "state": "claimed",
            "discord_id": discord_id,
            "expires_at": {"$gt": now},
        },
        {"$set": {"state": "awaiting", "list_id": list_id, "selected_at": now}},
    )
    return result.modified_count == 1


def link_for(db: Database, team: str, user: str) -> dict | None:
    if not _valid_text(team) or not _valid_text(user):
        return None
    now = current_utc()
    return db.slack_discord_links.find_one(
        {
            "team": team,
            "user": user,
            "$or": [
                {"state": "active"},
                {"state": {"$in": list(PENDING_STATES)}, "expires_at": {"$gt": now}},
            ],
        },
        {"digest": 0},
    )


def discord_link(db: Database, discord_id: int) -> dict | None:
    if not _valid_discord_id(discord_id):
        return None
    now = current_utc()
    return db.slack_discord_links.find_one(
        {
            "discord_id": discord_id,
            "$or": [
                {"state": "active"},
                {"state": {"$in": ["claimed", "awaiting"]}, "expires_at": {"$gt": now}},
            ],
        },
        {"digest": 0},
    )


def approve(db: Database, key: ObjectId, team: str, user: str) -> bool:
    if (
        not isinstance(key, ObjectId)
        or not _valid_text(team)
        or not _valid_text(user)
    ):
        return False
    record = db.slack_discord_links.find_one(
        {
            "_id": key,
            "team": team,
            "user": user,
            "state": "awaiting",
            "expires_at": {"$gt": current_utc()},
        }
    )
    if record is None:
        return False
    discord_id = record.get("discord_id")
    list_id = record.get("list_id")
    if not _valid_discord_id(discord_id) or not isinstance(list_id, ObjectId):
        return False
    if _owned_personal_list(db, discord_id, list_id) is None:
        return False
    try:
        with guarded_lists(db, list_id):
            now = current_utc()
            current = db.slack_discord_links.find_one(
                {
                    "_id": key,
                    "team": team,
                    "user": user,
                    "discord_id": discord_id,
                    "list_id": list_id,
                    "state": "awaiting",
                    "expires_at": {"$gt": now},
                },
                {"_id": 1},
            )
            if current is None or _owned_personal_list(db, discord_id, list_id) is None:
                return False
            result = db.slack_discord_links.update_one(
                {
                    "_id": key,
                    "team": team,
                    "user": user,
                    "discord_id": discord_id,
                    "list_id": list_id,
                    "state": "awaiting",
                    "expires_at": {"$gt": now},
                },
                {
                    "$set": {"state": "active", "activated_at": now},
                    "$unset": {"expires_at": ""},
                },
            )
            return result.modified_count == 1
    except TodoValidationError:
        return False


def disconnect(
    db: Database,
    key: ObjectId,
    *,
    slack: tuple[str, str] | None = None,
    discord_id: int | None = None,
) -> bool:
    if not isinstance(key, ObjectId) or (slack is None) == (discord_id is None):
        return False
    if slack is not None:
        if (
            not isinstance(slack, tuple)
            or len(slack) != 2
            or not _valid_text(slack[0])
            or not _valid_text(slack[1])
        ):
            return False
        actor_filter = {"team": slack[0], "user": slack[1]}
    else:
        if not _valid_discord_id(discord_id):
            return False
        actor_filter = {"discord_id": discord_id}

    links = db.slack_discord_links
    record = links.find_one({"_id": key, **actor_filter}, {"state": 1, "list_id": 1})
    if record is None:
        return False
    state = record.get("state")
    if state != "active":
        result = links.delete_one(
            {
                "_id": key,
                **actor_filter,
                "state": {"$in": list(PENDING_STATES)},
            }
        )
        return result.deleted_count == 1

    list_id = record.get("list_id")
    if isinstance(list_id, ObjectId) and db.todo_lists.find_one(
        {"_id": list_id}, {"_id": 1}
    ):
        try:
            with guarded_lists(db, list_id):
                current = links.find_one({"_id": key, **actor_filter}, {"state": 1})
                if current is None or current.get("state") != "active":
                    return False
                result = links.delete_one(
                    {"_id": key, **actor_filter, "state": "active"}
                )
                return result.deleted_count == 1
        except TodoValidationError:
            if db.todo_lists.find_one({"_id": list_id}, {"_id": 1}):
                raise

    result = links.delete_one({"_id": key, **actor_filter, "state": "active"})
    return result.deleted_count == 1
