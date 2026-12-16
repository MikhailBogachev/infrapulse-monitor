from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class WorkspaceView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    created_at: datetime
    updated_at: datetime


class WorkspacePage(BaseModel):
    items: list[WorkspaceView]
    next_cursor: str | None


class WorkspaceRename(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)

    name: str = Field(min_length=1, description="A nonblank workspace name, stored as supplied.")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        value.encode("utf-8")
        if not value.strip() or "\x00" in value:
            raise ValueError("Provide a nonblank workspace name.")
        return value
