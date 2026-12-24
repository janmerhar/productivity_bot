"""Maintenance-window import. Run as python -m scripts.link_discord_todos."""
import argparse
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from bson import ObjectId, encode
from pymongo import MongoClient

from config.mcp_env import RemoteMcpSettings
from services.todo_service import account_guard, default_personal_list, ensure_shared_indexes, personal_query, personal_list_type


def _rollback(db, target, binding, journal):
    token = journal["token"]
    for task in journal["tasks"]:
        current = target.todos.find_one({"_id": task["_id"], "mcp_import_id": token})
        if current and current.get("revision") != task.get("revision"):
            raise ValueError("Imported task changed. Keep access paused and reconcile manually.")
        target.todos.delete_one({"_id": task["_id"], "mcp_import_id": token})
        db.todos.update_one({"_id": task["_id"]}, {"$setOnInsert": task}, upsert=True)
    for parent in journal["lists"]:
        target.todo_lists.delete_one({"_id": journal["mapping"][str(parent["_id"])] , "mcp_import_id": token})
        db.todo_lists.update_one({"_id": parent["_id"]}, {"$setOnInsert": parent}, upsert=True)
    db.account_identities.update_one({"_id": binding["_id"], "discord_link_state": "migrating"},
                                    {"$set": {"discord_link_state": "pending"}})
    db.mcp_todo_imports.update_one({"_id": binding["account_id"]}, {"$set": {"state": "rolled_back"}})


def import_account(db, target, owner, *, apply=False, consent=False, maintenance=False, backup_path=None, rollback=False):
    binding = db.account_identities.find_one({"account_id": owner, "discord_user_id": {"$exists": True}})
    if not binding or binding["_id"].get("issuer") == "local":
        raise ValueError("A verified non-local pending Discord binding is required.")
    if binding["discord_link_state"] == "active":
        if rollback:
            raise ValueError("Shared storage is authoritative after activation. Reverse migration requires reconciliation.")
        return {"state": "active"}
    if binding["discord_link_state"] not in ("pending", "migrating"):
        raise ValueError("Unsupported link state.")
    existing = db.mcp_todo_imports.find_one({"_id": owner, "state": "migrating"})
    parents = existing["lists"] if existing else list(db.todo_lists.find(personal_query(owner)))
    tasks = existing["tasks"] if existing else list(db.todos.find({"list_id": {"$in": [p["_id"] for p in parents], "$not": {"$type": "array"}}}))
    conflicts = sum((current := target.todos.find_one({"_id": task["_id"]})) is not None and
                    (not existing or current.get("mcp_import_id") != existing["token"]) for task in tasks)
    unsupported = sum(not isinstance(t.get("title"), str) or t.get("status") not in (None, "todo", "in_progress", "done") for t in tasks)
    unsupported += sum(not isinstance(p.get("name"), str) or personal_list_type(p) not in ("default", "custom") for p in parents)
    request_conflicts = 0
    for parent in parents:
        if personal_list_type(parent) == "default":
            mapped = default_personal_list(target, binding["discord_user_id"], create=False)
            if mapped:
                request_conflicts += sum(target.todos.find_one({"list_id": mapped["_id"], "request_id": t["request_id"], "_id": {"$ne": t["_id"]}}) is not None
                    for t in tasks if t["list_id"] == parent["_id"] and t.get("request_id"))
    report = {"state": binding["discord_link_state"], "lists": len(parents), "tasks": len(tasks),
              "id_conflicts": conflicts, "request_conflicts": request_conflicts, "unsupported_records": unsupported,
              "pending_alerts": sum((t.get("reminder") or {}).get("state") == "pending" for t in tasks)}
    if not apply:
        return report
    if not consent or not maintenance or not backup_path:
        raise ValueError("Apply requires explicit import consent, both clients stopped, and a private backup directory.")
    if conflicts or request_conflicts or unsupported:
        raise ValueError("Unrelated target task IDs conflict. No import performed.")
    if report["pending_alerts"] and not rollback:
        from cryptography.fernet import Fernet
        from config.mcp_env import WebhookSettings
        from mcp_tools.events import _delivery
        from services.todo_service import account_id
        now = datetime.now(UTC)
        record = db.mcp_subscriptions.find_one({"_id": owner, "discord_user_id": binding["discord_user_id"],
            "verified_at": {"$type": "date"}, "expires_at": {"$gt": now}})
        key = WebhookSettings().mcp_webhook_key
        if not record or key is None or account_id(db, record["issuer"], record["subject"], create=False) != owner:
            raise ValueError("Renew todo monitoring with the approved Discord sharing client before importing pending alerts.")
        _delivery(record, Fernet(key.get_secret_value()), now)
    with account_guard(db, owner):
        binding = db.account_identities.find_one({"_id": binding["_id"], "account_id": owner,
            "discord_user_id": binding["discord_user_id"], "discord_link_state": {"$in": ["pending", "migrating"]}})
        if not binding:
            raise ValueError("Link changed. Keep maintenance enabled and inspect the journal.")
        if existing is None:
            current_parents = list(db.todo_lists.find(personal_query(owner)))
            current_tasks = list(db.todos.find({"list_id": {"$in": [p["_id"] for p in current_parents], "$not": {"$type": "array"}}}))
            if {p["_id"]: p for p in parents} != {p["_id"]: p for p in current_parents} or {t["_id"]: t for t in tasks} != {t["_id"]: t for t in current_tasks}:
                raise ValueError("Private workspace changed. Review a new report.")
        if rollback:
            if not existing:
                raise ValueError("No interrupted import to roll back.")
            _rollback(db, target, binding, existing)
            return {"state": "pending"}
        ensure_shared_indexes(target)
        journal = existing
        if journal is None:
            # shortcut: one journal up to 12 MiB, use per-record journaling for larger accounts.
            journal = {"_id": owner, "token": uuid4().hex, "state": "migrating", "lists": parents, "tasks": tasks, "mapping": {}}
            if len(encode(journal)) > 12 * 1024 * 1024:
                raise ValueError("Account exceeds the 12 MiB import journal limit. Use an operator migration.")
            now = datetime.now(UTC).replace(tzinfo=None)
            if any((t.get("reminder") or {}).get("claim_token") and (t["reminder"].get("next_attempt_at") or now) > now for t in tasks):
                raise ValueError("Drain in-flight reminder leases before import.")
            backup = Path(backup_path)
            backup.mkdir(parents=True, exist_ok=True)
            with (backup / (str(owner) + "-" + journal["token"] + ".bson")).open("xb") as output:
                output.write(encode(journal))
            for parent in parents:
                journal["mapping"][str(parent["_id"])] = (
                    default_personal_list(target, binding["discord_user_id"])["_id"]
                    if personal_list_type(parent) == "default" else ObjectId()
                )
            db.mcp_todo_imports.replace_one({"_id": owner}, journal, upsert=True)
        changed = db.account_identities.update_one({"_id": binding["_id"], "discord_link_state": {"$in": ["pending", "migrating"]}},
            {"$set": {"discord_link_state": "migrating"}})
        if not changed.matched_count:
            raise ValueError("Link changed. Check maintenance state.")
        activation_attempted = False
        try:
            for parent in parents:
                if personal_list_type(parent) == "default":
                    continue
                target_id = journal["mapping"][str(parent["_id"])]
                if target.todo_lists.find_one({"_id": target_id, "mcp_import_id": journal["token"]}):
                    continue
                name = parent["name"]
                suffix = 1
                while target.todo_lists.find_one({"scope": "personal", "user_id": binding["discord_user_id"], "name_key": name.lower()}):
                    suffix += 1
                    name = parent["name"][:70] + f" ({suffix})"
                target.todo_lists.insert_one({**parent, "_id": target_id, "name": name, "name_key": name.lower(),
                    "user_id": binding["discord_user_id"], "mcp_import_id": journal["token"]})
            for task in tasks:
                parent = next(p for p in parents if p["_id"] == task["list_id"])
                mapped_id = journal["mapping"][str(task["list_id"])]
                mapped = target.todo_lists.find_one({**personal_query(binding["discord_user_id"]), "_id": mapped_id})
                if not mapped or personal_list_type(mapped) != personal_list_type(parent):
                    raise ValueError("Mapped target ownership or type changed.")
                copied = {**task, "list_id": journal["mapping"][str(task["list_id"])],
                          "created_by_user_id": binding["discord_user_id"], "mcp_import_id": journal["token"]}
                if copied.get("reminder"):
                    copied["reminder"] = {**copied["reminder"], "account_id": owner,
                        "discord_user_id": binding["discord_user_id"], "claim_token": None}
                target.todos.update_one({"_id": task["_id"], "mcp_import_id": journal["token"]}, {"$setOnInsert": copied}, upsert=True)
                if target.todos.find_one({"_id": task["_id"]}) != copied:
                    raise ValueError("Target verification failed. Import rolled back.")
            for task in tasks:
                db.todos.delete_one({"_id": task["_id"], "list_id": task["list_id"], "revision": task.get("revision")})
            for parent in parents:
                db.todo_lists.delete_one({"_id": parent["_id"], "user_id": owner})
            if db.todo_lists.find_one({"user_id": owner}) or db.todos.find_one({"_id": {"$in": [t["_id"] for t in tasks]}}):
                raise ValueError("Source verification failed.")
            # Once activation is attempted an uncertain acknowledgement cannot justify deleting shared data.
            activation_attempted = True
            activated = db.account_identities.update_one({"_id": binding["_id"], "discord_link_state": "migrating"}, {"$set": {"discord_link_state": "active"}})
            if not activated.matched_count:
                raise ValueError("Activation conflict. Keep both stores and inspect the journal.")
            db.mcp_todo_imports.update_one({"_id": owner}, {"$set": {"state": "active"}})
        except Exception:
            if not activation_attempted:
                _rollback(db, target, binding, journal)
            raise
    return {"state": "active", "lists": len(parents), "tasks": len(tasks)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("account_id", type=ObjectId)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--consent", action="store_true")
    parser.add_argument("--maintenance", action="store_true")
    parser.add_argument("--backup-path")
    parser.add_argument("--rollback", action="store_true")
    args = parser.parse_args()
    settings = RemoteMcpSettings()
    if settings.mcp_discord_mongo_uri is None:
        parser.error("Configure the separate Discord storage pair first.")
    with MongoClient(settings.mcp_mongo_uri.get_secret_value()) as private, MongoClient(settings.mcp_discord_mongo_uri.get_secret_value()) as shared:
        print(import_account(private[settings.mcp_mongo_db], shared[settings.mcp_discord_mongo_db],
            args.account_id, apply=args.apply, consent=args.consent, maintenance=args.maintenance,
            backup_path=args.backup_path, rollback=args.rollback))
