import base64
import binascii
import hashlib
import hmac
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict

from infrapulse.api.problems import ApplicationError

CURSOR_TTL = timedelta(minutes=15)
MAX_CURSOR_LENGTH = 1024
BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
FILTER_FINGERPRINT = hashlib.sha256(b"{}").hexdigest()


class WorkspaceCursor(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    version: Literal[1] = 1
    endpoint: Literal["GET /api/v1/workspaces"] = "GET /api/v1/workspaces"
    subject: UUID
    tenant: str
    resource: Literal["owned-workspaces"] = "owned-workspaces"
    filters: str = FILTER_FINGERPRINT
    as_of: AwareDatetime
    expires_at: AwareDatetime
    after: tuple[UUID]


def encode_segment(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def decode_segment(value: str) -> bytes:
    if not BASE64URL.fullmatch(value):
        raise ValueError
    decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if encode_segment(decoded) != value:
        raise ValueError
    return decoded


def sign_cursor(payload: BaseModel, key: bytes) -> str:
    data = payload.model_dump_json().encode()
    mac = hmac.digest(key, data, "sha256")
    return f"{encode_segment(data)}.{encode_segment(mac)}"


def verify_cursor(token: str, key: bytes) -> bytes:
    if len(token) > MAX_CURSOR_LENGTH:
        raise ValueError
    body, signature = token.split(".")
    data = decode_segment(body)
    mac = decode_segment(signature)
    if not hmac.compare_digest(mac, hmac.digest(key, data, "sha256")):
        raise ValueError
    return data


def invalid_cursor() -> ApplicationError:
    return ApplicationError(
        HTTPStatus.BAD_REQUEST, "invalid_cursor", "Provide a valid pagination cursor."
    )


@dataclass(frozen=True, repr=False)
class WorkspacePagination:
    key: bytes

    def issue(self, owner: UUID, as_of: datetime, after: UUID) -> str:
        payload = WorkspaceCursor(
            subject=owner,
            tenant=f"owner:{owner}",
            as_of=as_of,
            expires_at=as_of + CURSOR_TTL,
            after=(after,),
        )
        return self.encode(payload)

    def encode(self, payload: WorkspaceCursor) -> str:
        return sign_cursor(payload, self.key)

    def read(self, token: str, owner: UUID, now: datetime) -> WorkspaceCursor:
        try:
            data = verify_cursor(token, self.key)
            cursor = WorkspaceCursor.model_validate_json(data)
            if (
                cursor.model_dump_json().encode() != data
                or cursor.subject != owner
                or cursor.tenant != f"owner:{owner}"
                or cursor.filters != FILTER_FINGERPRINT
                or cursor.as_of > now
                or cursor.expires_at != cursor.as_of + CURSOR_TTL
                or now >= cursor.expires_at
            ):
                raise ValueError
        except (ValueError, binascii.Error, OverflowError):
            raise invalid_cursor() from None
        return cursor
