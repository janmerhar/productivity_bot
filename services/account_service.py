from threading import Lock

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError


_indexed_databases: set[tuple[int, str]] = set()
_index_lock = Lock()
_MAX_BSON_INT64 = 2**63 - 1


def ensure_identity_indexes(db: Database) -> None:
    key = (id(db.client), db.name)
    if key in _indexed_databases:
        return
    with _index_lock:
        if key in _indexed_databases:
            return
        db.identities.create_index(
            "discord_user_id",
            unique=True,
            partialFilterExpression={"discord_user_id": {"$exists": True}},
        )
        db.identities.create_index(
            "account_id",
            unique=True,
            partialFilterExpression={"discord_user_id": {"$exists": True}},
            name="one_discord_link_per_account",
        )
        _indexed_databases.add(key)


def account_id(
    db: Database,
    issuer: str,
    subject: str,
    *,
    create: bool,
    initial_account_id: ObjectId | None = None,
) -> ObjectId | None:
    # Multiple verified logins can later point to the same internal account.
    key = {"_id": {"issuer": issuer, "subject": subject}}
    if create:
        identity = db.identities.find_one_and_update(
            key,
            {"$setOnInsert": {"account_id": initial_account_id or ObjectId()}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    else:
        identity = db.identities.find_one(key)
    return identity["account_id"] if identity else None


def owner_account_id(db: Database, owner: object, *, create: bool = True) -> ObjectId | None:
    if isinstance(owner, ObjectId):
        return owner
    if isinstance(owner, bool):
        return None
    if isinstance(owner, int):
        discord_user_id = owner
    elif (
        isinstance(owner, str)
        and owner.strip().isascii()
        and owner.strip().isdigit()
    ):
        discord_user_id = int(owner.strip())
    else:
        return None
    if discord_user_id <= 0 or discord_user_id > _MAX_BSON_INT64:
        return None
    return _discord_account_id(db, discord_user_id, create=create)


def _discord_account_id(db: Database, discord_user_id: int, *, create: bool) -> ObjectId | None:
    link = db.identities.find_one(
        {"discord_user_id": discord_user_id},
        {"account_id": 1},
    )
    if link:
        return link["account_id"]
    if not create:
        return None

    ensure_identity_indexes(db)
    key = {"_id": {"issuer": "discord", "subject": str(discord_user_id)}}
    try:
        identity = db.identities.find_one_and_update(
            key,
            {
                "$setOnInsert": {
                    "account_id": ObjectId(),
                    "discord_user_id": discord_user_id,
                    "discord_link_state": "active",
                }
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError:
        # A concurrent Auth0 login or bot request may have created the Discord link first.
        link = db.identities.find_one(
            {"discord_user_id": discord_user_id},
            {"account_id": 1},
        )
        if link:
            return link["account_id"]
        raise
    return identity["account_id"]
