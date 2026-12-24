from typing import Annotated

from pydantic import Field


READ = {"readOnlyHint": True, "openWorldHint": False, "destructiveHint": False}
CREATE = {"readOnlyHint": False, "openWorldHint": False, "destructiveHint": False}
MODIFY = {"readOnlyHint": False, "openWorldHint": False, "destructiveHint": True}

Title = Annotated[str, Field(min_length=1, max_length=100)]
Description = Annotated[str, Field(max_length=800)]
RequestId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")]
Revision = Annotated[int, Field(ge=0)]
Limit = Annotated[int, Field(ge=1, le=50)]
Offset = Annotated[int, Field(ge=0, le=2147483647)]
