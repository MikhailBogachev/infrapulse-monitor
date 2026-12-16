from datetime import UTC, datetime
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from sqlalchemy.ext.asyncio import AsyncSession

from infrapulse.api.dependencies import database_session, database_unavailable
from infrapulse.api.problems import problem_response
from infrapulse.api.v1.auth import current_user, responses
from infrapulse.auth.schemas import Account
from infrapulse.workspaces.pagination import WorkspacePagination
from infrapulse.workspaces.schemas import WorkspacePage, WorkspaceRename, WorkspaceView
from infrapulse.workspaces.service import WorkspaceScope, get_owned, list_owned, rename_owned

CurrentAccount = Annotated[Account, Depends(current_user)]
WorkspaceSession = Annotated[AsyncSession, Depends(database_session, use_cache=False)]

UNAUTHORIZED = problem_response("Missing or unusable Bearer credential")
UNAUTHORIZED["headers"] = {"WWW-Authenticate": {"schema": {"type": "string", "const": "Bearer"}}}
NOT_FOUND = problem_response("Workspace absent or outside the current owner's scope")
BODY_TOO_LARGE = problem_response("Request body exceeds the Nginx limit (content_too_large)")
BODY_TOO_LARGE["headers"] = {"Cache-Control": {"schema": {"type": "string", "const": "no-store"}}}
router = APIRouter(
    tags=["users and workspaces"],
    responses={
        **responses,
        200: {"headers": {"Cache-Control": {"schema": {"type": "string", "const": "no-store"}}}},
        401: UNAUTHORIZED,
    },
)


def owned_scope(account: CurrentAccount) -> WorkspaceScope:
    return WorkspaceScope(account.id)


OwnedScope = Annotated[WorkspaceScope, Depends(owned_scope)]


def pagination_clock() -> datetime:
    return datetime.now(UTC)


@router.get("/users/me", summary="Read the current account")
async def me(account: CurrentAccount) -> Account:
    return account


@router.get(
    "/workspaces",
    summary="List owned workspaces",
    responses={400: problem_response("Invalid, expired or mismatched pagination cursor")},
)
async def workspaces(
    request: Request,
    scope: OwnedScope,
    session: WorkspaceSession,
    now: Annotated[datetime, Depends(pagination_clock)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(description="Opaque continuation from next_cursor")] = None,
) -> WorkspacePage:
    pagination = cast(WorkspacePagination, request.app.state.workspace_pagination)
    position = pagination.read(cursor, scope.owner_id, now) if cursor is not None else None
    as_of = position.as_of if position else now
    try:
        rows = await list_owned(
            session, scope, as_of=as_of, after=position.after[0] if position else None, limit=limit
        )
    except (OperationalError, DatabaseTimeout):
        raise database_unavailable("workspace_database_unavailable") from None
    items = rows[:limit]
    return WorkspacePage(
        items=items,
        next_cursor=(
            pagination.issue(scope.owner_id, as_of, items[-1].id) if len(rows) > limit else None
        ),
    )


@router.get("/workspaces/{id}", responses={404: NOT_FOUND}, summary="Read an owned workspace")
async def workspace(id: UUID, scope: OwnedScope, session: WorkspaceSession) -> WorkspaceView:
    try:
        return await get_owned(session, scope, id)
    except (OperationalError, DatabaseTimeout):
        raise database_unavailable("workspace_database_unavailable") from None


@router.patch(
    "/workspaces/{id}",
    responses={404: NOT_FOUND, 413: BODY_TOO_LARGE},
    summary="Rename an owned workspace",
)
async def rename_workspace(
    id: UUID, patch: WorkspaceRename, scope: OwnedScope, session: WorkspaceSession
) -> WorkspaceView:
    try:
        return await rename_owned(session, scope, id, patch.name)
    except (OperationalError, DatabaseTimeout):
        raise database_unavailable("workspace_database_unavailable") from None
