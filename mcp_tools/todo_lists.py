from bson import ObjectId
from fastmcp.exceptions import ToolError
from pymongo.database import Database

from schemas.todo_lists import TodoList, TodoListPage
from services.todo_lists import (
    _remove_list_items as _service_remove_list_items,
    _save_list as _service_save_list,
    _summary,
    browse_lists as _browse_lists,
    owned_list as _owned_list,
)
from services.todo_service import TodoValidationError, guarded_lists


def _translate(action, *args, **kwargs):
    try:
        return action(*args, **kwargs)
    except TodoValidationError as exc:
        raise ToolError(str(exc)) from None


def owned_list(db: Database, user_id: ObjectId, list_id: str) -> dict:
    return _translate(_owned_list, db, user_id, list_id)


def browse_lists(db: Database, user_id: ObjectId, limit: int, offset: int) -> TodoListPage:
    return _translate(_browse_lists, db, user_id, limit, offset)


def save_list(db: Database, user_id: ObjectId, name: str, list_id: str | None = None) -> TodoList:
    return _translate(
        _service_save_list, db, user_id, name, list_id, guard=guarded_lists
    )


def remove_list_items(
    db: Database, user_id: ObjectId, list_id: str, revision: str, confirm: bool, *, delete: bool
) -> int:
    return _translate(
        _service_remove_list_items,
        db, user_id, list_id, revision, confirm,
        delete=delete,
        guard=guarded_lists,
    )
