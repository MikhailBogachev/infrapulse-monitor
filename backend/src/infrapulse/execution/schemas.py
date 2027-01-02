from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict

from infrapulse.execution.reservations import Origin, Status


class ObservationView(BaseModel):
    execution_id: UUID
    monitor_id: UUID
    origin: Origin
    completed_at: AwareDatetime
    outcome: Literal["SUCCESS", "FAILURE", "TIMEOUT", "ERROR"]
    duration_us: int | None
    http_status: int | None
    diagnostic_code: str
    metrics_eligible: bool
    stale_reason: str | None


class ExecutionView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    monitor_id: UUID
    origin: Origin
    status: Status
    accepted_at: AwareDatetime
    due_at: datetime | None
    started_at: datetime | None
    ended_at: datetime | None
    diagnostic_code: str | None
    result: ObservationView | None = None
