from typing import Annotated

from pydantic import Field


READ = {"readOnlyHint": True, "openWorldHint": False, "destructiveHint": False}
CREATE = {"readOnlyHint": False, "openWorldHint": False, "destructiveHint": False}
UPDATE = {"readOnlyHint": False, "openWorldHint": False, "destructiveHint": False}
DESTRUCTIVE = {"readOnlyHint": False, "openWorldHint": False, "destructiveHint": True}

_TITLE_DESCRIPTION = "Task or reminder title, trimmed before saving."
_DESCRIPTION_DESCRIPTION = "Optional details. Use an empty string on update to clear."
_LIST_ID_DESCRIPTION = "Personal list ID from browse_todo_lists."

Title = Annotated[
    str,
    Field(min_length=1, max_length=100, description=_TITLE_DESCRIPTION),
]
OptionalTitle = Annotated[Title | None, Field(description=_TITLE_DESCRIPTION)]
Description = Annotated[
    str,
    Field(max_length=800, description=_DESCRIPTION_DESCRIPTION),
]
OptionalDescription = Annotated[Description | None, Field(description=_DESCRIPTION_DESCRIPTION)]
RequestId = Annotated[
    str,
    Field(
        min_length=1, max_length=64, pattern=r"^\S+$",
        description="Fresh unique request ID per intended creation; reuse only for identical retries.",
    ),
]
Revision = Annotated[
    int, Field(ge=0, description="Current item revision; stale changes are rejected."),
]
ListRevision = Annotated[
    str,
    Field(description="Current list revision from browse_todo_lists or the latest list edit."),
]
Limit = Annotated[
    int, Field(ge=1, le=50, description="Maximum results to return, from 1 to 50."),
]
Offset = Annotated[
    int, Field(ge=0, le=2147483647, description="Number of results to skip for paging."),
]
Confirm = Annotated[
    bool,
    Field(description="Set true only after the user explicitly confirms this destructive change."),
]
ListId = Annotated[
    str, Field(description=_LIST_ID_DESCRIPTION),
]
OptionalListId = Annotated[ListId | None, Field(description=_LIST_ID_DESCRIPTION)]
TodoId = Annotated[
    str, Field(description="Personal task ID from list_todos or a task mutation."),
]
ReminderId = Annotated[
    str, Field(description="Personal reminder ID from list_reminders or a reminder mutation."),
]
