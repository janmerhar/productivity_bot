from typing import Any, Dict, Optional

from schemas.sessions import ReminderListState
from services.session_cache import SessionCache

_SESSIONS = SessionCache()


def _state_document(state: Dict[str, Any]) -> Dict[str, Any]:
    return ReminderListState.model_validate(state).model_dump()


def create_session(state: Dict[str, Any]) -> str:
    return _SESSIONS.create(
        _state_document(state),
        "Could not create a reminder list session.",
    )


def save_session(session_id: str, state: Dict[str, Any]) -> None:
    _SESSIONS.save(str(session_id), _state_document(state))


def get_session(session_id: str) -> Optional[Dict[str, Any]]:
    document = _SESSIONS.get(session_id)
    if not document:
        return None
    return {
        "session_id": str(session_id).strip(),
        **document,
    }


def delete_session(session_id: str) -> None:
    _SESSIONS.delete(session_id)
