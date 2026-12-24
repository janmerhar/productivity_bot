from collections.abc import Callable
from contextlib import contextmanager

from fastmcp.exceptions import ToolError
from pymongo.database import Database
from pymongo.errors import PyMongoError

from mcp_tools.auth import Identity
from services.todo_service import TodoValidationError, resolve_todo_account


@contextmanager
def todo_account(
    current_identity: Callable[[], Identity],
    db: Database,
    discord_db: Database | None,
    *,
    write: bool = False,
    create: bool = False,
    unavailable: str = "Todo database unavailable.",
    before: Callable[[], None] | None = None,
):
    identity = current_identity()
    if write and not identity.can_write:
        raise ToolError("Task write access required.")
    try:
        if before is not None:
            before()
        with resolve_todo_account(db, identity, discord_db, create=create) as resolved:
            yield resolved
    except PyMongoError:
        raise ToolError(unavailable) from None
    except TodoValidationError as exc:
        raise ToolError(str(exc)) from None
