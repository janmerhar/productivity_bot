from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator


def _positive_int(value: object, default: int) -> int:
    return max(1, int(value or default))


def _int_or_zero(value: object) -> int:
    return int(value or 0)


def _ids(value: object) -> list[int]:
    return [int(item) for item in list(value or [])][:25]


def _false_if_none(value: object) -> object:
    return False if value is None else value


Page = Annotated[int, BeforeValidator(lambda value: _positive_int(value, 1))]
PageSize = Annotated[int, BeforeValidator(lambda value: _positive_int(value, 5))]
ZeroInt = Annotated[int, BeforeValidator(_int_or_zero)]
Ids = Annotated[list[int], BeforeValidator(_ids)]
FalseIfNone = Annotated[bool, BeforeValidator(_false_if_none)]


class _SessionState(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class HabitListState(_SessionState):
    scope_label: str = ""
    scope_value: str = "channel"
    mode: str = "all"
    sort: str = "ascending"
    guild_id: int | None = None
    channel_id: int | None = None
    user_id: int | None = None
    page: Page = 1
    response_ephemeral: FalseIfNone = False

    @field_validator("scope_value", "mode", "sort", mode="before")
    @classmethod
    def _fill_defaults(cls, value: object, info) -> str:
        defaults = {"scope_value": "channel", "mode": "all", "sort": "ascending"}
        return str(value or "").strip() or defaults[info.field_name]


class ReminderListState(_SessionState):
    scope_label: str = ""
    target_value: str = ""
    status_filter: str = "all"
    guild_id: int | None = None
    channel_id: int | None = None
    destination_type: str | None = None
    user_id: int | None = None
    sort: str = "ascending"
    response_ephemeral: FalseIfNone = False
    page: Page = 1
    search_query: str = ""
    ping_filter_user_ids: Ids = Field(default_factory=list)
    ping_filter_label: str = "All"

    @field_validator("status_filter", "sort", "ping_filter_label", mode="before")
    @classmethod
    def _fill_defaults(cls, value: object, info) -> str:
        defaults = {"status_filter": "all", "sort": "ascending", "ping_filter_label": "All"}
        return str(value or "").strip() or defaults[info.field_name]

    @field_validator("destination_type", mode="before")
    @classmethod
    def _clean_destination_type(cls, value: object) -> str | None:
        if value is None:
            return None
        return str(value).strip() or None


class StockListState(_SessionState):
    user_id: ZeroInt = 0
    guild_id: int | None = None
    channel_id: int | None = None
    kind: str = "all"
    response_ephemeral: bool = True
    page: Page = 1
    selected_entry_type: str = ""
    selected_entry_id: str = ""

    @field_validator("kind", mode="before")
    @classmethod
    def _fill_kind(cls, value: object) -> str:
        return str(value or "").strip() or "all"


class TodoListDirectoryState(_SessionState):
    current_scope: str = "server"
    guild_id: int | None = None
    channel_id: int | None = None
    channel_name: str | None = None
    user_id: int | None = None
    page: Page = 1
    page_size: PageSize = 5
    sort_direction: str = "ascending"

    @field_validator("current_scope", "sort_direction", mode="before")
    @classmethod
    def _fill_defaults(cls, value: object, info) -> str:
        defaults = {"current_scope": "server", "sort_direction": "ascending"}
        return str(value or "").strip() or defaults[info.field_name]

    @field_validator("channel_name", mode="before")
    @classmethod
    def _clean_channel_name(cls, value: object) -> str | None:
        if value is None:
            return None
        return str(value).strip() or None


class TodoListItemState(_SessionState):
    todo_list_id: str = ""
    todo_list_name: str = ""
    todo_scope: str = "channel"
    todo_channel_id: int | None = None
    todo_user_id: int | None = None
    sort: str = "ascending"
    status_filter: str = "active"
    due_filter: str | None = None
    completed_filter: str | None = None
    due_timezone: str | None = None
    assignee_filter_ids: Ids = Field(default_factory=list)
    assignee_filter_unassigned: FalseIfNone = False
    user_id: int | None = None
    view_scope: str = "list"
    guild_id: int | None = None
    page: Page = 1
    page_size: PageSize = 5
    search_query: str = ""

    @field_validator("todo_scope", "sort", "status_filter", "view_scope", mode="before")
    @classmethod
    def _fill_defaults(cls, value: object, info) -> str:
        defaults = {
            "todo_scope": "channel",
            "sort": "ascending",
            "status_filter": "active",
            "view_scope": "list",
        }
        return str(value or "").strip() or defaults[info.field_name]
