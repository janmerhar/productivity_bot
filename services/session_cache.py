import copy
import threading
import uuid
from typing import Any

from cachetools import TTLCache

_SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
_MAX_SESSIONS = 10_000


class SessionCache:
    def __init__(self) -> None:
        self._cache: TTLCache[str, dict[str, Any]] = TTLCache(
            maxsize=_MAX_SESSIONS,
            ttl=_SESSION_TTL_SECONDS,
        )
        self._lock = threading.RLock()

    def create(self, state: dict[str, Any], error_message: str) -> str:
        with self._lock:
            for _ in range(5):
                session_id = uuid.uuid4().hex[:16]
                if session_id in self._cache:
                    continue
                self._cache[session_id] = copy.deepcopy(state)
                return session_id
        raise RuntimeError(error_message)

    def save(
        self,
        session_id: str,
        state: dict[str, Any],
        *,
        create: bool = False,
    ) -> None:
        cleaned_session_id = str(session_id)
        if not cleaned_session_id:
            return
        with self._lock:
            if not create and cleaned_session_id not in self._cache:
                return
            self._cache[cleaned_session_id] = copy.deepcopy(state)

    def get(self, session_id: str) -> dict[str, Any] | None:
        if not session_id:
            return None
        with self._lock:
            document = self._cache.get(str(session_id))
        if document is None:
            return None
        return copy.deepcopy(document)

    def delete(self, session_id: str) -> None:
        if not session_id:
            return
        with self._lock:
            self._cache.pop(str(session_id), None)
