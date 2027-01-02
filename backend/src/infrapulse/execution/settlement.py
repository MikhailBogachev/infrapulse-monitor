from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.orm import Session

from infrapulse.egress.transport import Observation
from infrapulse.execution.reservations import Origin


@dataclass(frozen=True)
class CompletedCheck:
    workspace_id: UUID
    monitor_id: UUID
    execution_id: UUID
    attempt_id: UUID
    configuration_version: int
    schedule_epoch_id: UUID
    sequence: int
    origin: Origin
    completed_at: datetime
    observation: Observation
    preparation_seconds: float


CheckSettlement = Callable[[Session, CompletedCheck], None]

# IP-016 installs the production coordinator in code. The API and production
# tasks use the same gate. There is no configuration or request override.
PRODUCTION_SETTLEMENT: CheckSettlement | None = None
