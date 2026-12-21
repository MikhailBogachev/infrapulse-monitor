from binascii import Error as Base64Error
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict

from infrapulse.monitors.schemas import MonitorState
from infrapulse.workspaces.pagination import CURSOR_TTL, invalid_cursor, sign_cursor, verify_cursor


class MonitorCursor(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    version: Literal[1] = 1
    endpoint: Literal["GET /api/v1/monitors"] = "GET /api/v1/monitors"
    subject: UUID
    tenant: UUID
    resource: Literal["workspace-monitors"] = "workspace-monitors"
    filters: str
    as_of: AwareDatetime
    expires_at: AwareDatetime
    after: tuple[UUID]


@dataclass(frozen=True)
class MonitorListing:
    owner: UUID
    workspace: UUID
    state: MonitorState | None

    @property
    def filters(self) -> str:
        return sha256(f"state={self.state or ''}".encode()).hexdigest()

    def issue(self, key: bytes, as_of: datetime, after: UUID) -> str:
        return sign_cursor(
            MonitorCursor(
                subject=self.owner,
                tenant=self.workspace,
                filters=self.filters,
                as_of=as_of,
                expires_at=as_of + CURSOR_TTL,
                after=(after,),
            ),
            key,
        )

    def read(self, key: bytes, token: str, now: datetime) -> MonitorCursor:
        try:
            data = verify_cursor(token, key)
            cursor = MonitorCursor.model_validate_json(data)
            if (
                cursor.model_dump_json().encode() != data
                or cursor.subject != self.owner
                or cursor.tenant != self.workspace
                or cursor.filters != self.filters
                or cursor.as_of > now
                or cursor.expires_at != cursor.as_of + CURSOR_TTL
                or now >= cursor.expires_at
            ):
                raise ValueError
        except (ValueError, Base64Error, OverflowError):
            raise invalid_cursor() from None
        return cursor
