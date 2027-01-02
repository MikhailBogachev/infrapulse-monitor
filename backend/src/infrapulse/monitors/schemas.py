from datetime import datetime
from typing import Annotated, Literal, NotRequired, Self, TypedDict
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
    with_config,
)

from infrapulse.egress.policy import DestinationPolicy
from infrapulse.execution.schemas import ExecutionView
from infrapulse.monitors.targets import normalize_target, parse_target

MonitorState = Literal["PENDING", "UP", "DOWN", "PAUSED"]
Method = Literal["GET", "HEAD"]
Interval = Annotated[int, Field(ge=30, le=86400, strict=True)]
Timeout = Annotated[int, Field(ge=1, le=30, strict=True)]
PositiveBigInt = Annotated[int, Field(ge=1, le=2**63 - 1, strict=True)]
Name = Annotated[str, Field(min_length=1, strict=True)]
STRICT_INPUT = ConfigDict(extra="forbid", hide_input_in_errors=True)


class MonitorInput(BaseModel):
    model_config = STRICT_INPUT

    name: Name
    url: str
    method: Method = "GET"
    interval_seconds: Interval = 60
    timeout_seconds: Timeout = 10
    failure_threshold: PositiveBigInt = 3
    recovery_threshold: PositiveBigInt = 2

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        value.encode("utf-8")
        if not value.strip() or "\x00" in value:
            raise ValueError("Provide a nonblank monitor name.")
        return value

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str, info: ValidationInfo) -> str:
        policy = info.context if isinstance(info.context, DestinationPolicy) else None
        return normalize_target(value, policy)

    @model_validator(mode="after")
    def validate_timeout(self) -> Self:
        if self.timeout_seconds > self.interval_seconds:
            raise ValueError("Timeout must not exceed the interval.")
        return self


class MonitorCreate(MonitorInput):
    workspace_id: UUID

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str, info: ValidationInfo) -> str:
        # FastAPI validates the payload before the service applies the installation policy.
        return parse_target(value).url


@with_config(STRICT_INPUT)
class MonitorPatch(TypedDict):
    expected_configuration_version: PositiveBigInt
    name: NotRequired[Name]
    url: NotRequired[str]
    method: NotRequired[Method]
    interval_seconds: NotRequired[Interval]
    timeout_seconds: NotRequired[Timeout]
    failure_threshold: NotRequired[PositiveBigInt]
    recovery_threshold: NotRequired[PositiveBigInt]


class MonitorAction(BaseModel):
    model_config = STRICT_INPUT


class MonitorSummary(BaseModel):
    model_config = ConfigDict(
        from_attributes=True, json_schema_serialization_defaults_required=True
    )

    id: UUID
    workspace_id: UUID
    name: str
    state: MonitorState
    next_check_at: datetime | None
    latest_manual_execution: ExecutionView | None = None


class MonitorView(MonitorSummary):
    url: str
    method: Method
    interval_seconds: int
    timeout_seconds: int
    failure_threshold: int
    recovery_threshold: int
    configuration_version: int
    created_at: datetime
    updated_at: datetime


class MonitorPage(BaseModel):
    items: list[MonitorSummary]
    next_cursor: str | None
