from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from uuid import UUID

from sqlalchemy import Select, SQLColumnExpression, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from infrapulse.api.problems import ApplicationError
from infrapulse.auth.models import Workspace
from infrapulse.database import bounded_transaction
from infrapulse.workspaces.schemas import WorkspaceView

PUBLIC_COLUMNS = (Workspace.id, Workspace.name, Workspace.created_at, Workspace.updated_at)


@dataclass(frozen=True)
class WorkspaceScope:
    owner_id: UUID

    def owns(self, workspace_id: SQLColumnExpression[UUID]) -> ColumnElement[bool]:
        """Apply to Workspace or to a child resource's workspace ID expression."""
        owner_workspace = aliased(Workspace)
        return (
            select(owner_workspace.id)
            .where(
                owner_workspace.id == workspace_id, owner_workspace.owner_user_id == self.owner_id
            )
            .correlate_except(owner_workspace)
            .exists()
        )

    def workspaces(self) -> Select[tuple[UUID, str, datetime, datetime]]:
        return select(*PUBLIC_COLUMNS).where(Workspace.owner_user_id == self.owner_id)


def workspace_missing() -> ApplicationError:
    return ApplicationError(HTTPStatus.NOT_FOUND, "workspace_not_found", "Workspace not found.")


async def list_owned(
    session: AsyncSession,
    scope: WorkspaceScope,
    *,
    as_of: datetime,
    after: UUID | None,
    limit: int,
) -> list[WorkspaceView]:
    query = (
        scope.workspaces()
        .where(Workspace.created_at <= as_of)
        .order_by(Workspace.id)
        .limit(limit + 1)
    )
    if after is not None:
        query = query.where(Workspace.id > after)
    async with bounded_transaction(session):
        rows = (await session.execute(query)).all()
    return [WorkspaceView.model_validate(row) for row in rows]


async def get_owned(
    session: AsyncSession,
    scope: WorkspaceScope,
    workspace_id: UUID,
) -> WorkspaceView:
    async with bounded_transaction(session):
        row = (
            await session.execute(scope.workspaces().where(Workspace.id == workspace_id))
        ).one_or_none()
    if row is None:
        raise workspace_missing()
    return WorkspaceView.model_validate(row)


async def rename_owned(
    session: AsyncSession,
    scope: WorkspaceScope,
    workspace_id: UUID,
    name: str,
) -> WorkspaceView:
    target = Workspace.id == workspace_id
    async with bounded_transaction(session):
        row = (
            await session.execute(scope.workspaces().where(target).with_for_update(key_share=True))
        ).one_or_none()
        if row is None:
            raise workspace_missing()
        if row.name != name:
            row = (
                await session.execute(
                    update(Workspace)
                    .where(target, Workspace.owner_user_id == scope.owner_id)
                    .values(
                        name=name,
                        updated_at=func.greatest(
                            func.clock_timestamp(), Workspace.updated_at + text("interval '1 us'")
                        ),
                    )
                    .returning(*PUBLIC_COLUMNS)
                )
            ).one()
        result = WorkspaceView.model_validate(row)
    return result
