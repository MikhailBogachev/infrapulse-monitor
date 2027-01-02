from collections.abc import Callable, Coroutine
from datetime import datetime
from functools import partial
from typing import Annotated, Any, cast
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout

from infrapulse.api.dependencies import database_unavailable
from infrapulse.api.problems import problem_response
from infrapulse.api.v1.auth import rate, responses
from infrapulse.api.v1.workspaces import (
    BODY_TOO_LARGE,
    UNAUTHORIZED,
    OwnedScope,
    WorkspaceSession,
    pagination_clock,
)
from infrapulse.egress.policy import DestinationPolicy
from infrapulse.execution import manual, settlement
from infrapulse.execution.locks import LockUnavailable
from infrapulse.execution.schemas import ExecutionView
from infrapulse.monitors import service
from infrapulse.monitors.pagination import MonitorListing
from infrapulse.monitors.schemas import (
    MonitorAction,
    MonitorCreate,
    MonitorPage,
    MonitorPatch,
    MonitorState,
    MonitorView,
)


class MonitorRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def route(request: Request) -> Response:
            try:
                return await handle(request)
            except (OperationalError, DatabaseTimeout):
                raise database_unavailable("monitor_database_unavailable") from None
            except LockUnavailable:
                raise database_unavailable("monitor_start_unavailable") from None
            except service.InvalidMonitorConfiguration as exc:
                errors = exc.error.errors(include_input=False, include_context=False)
                for error in errors:
                    error["loc"] = ("body", *error["loc"])
                raise RequestValidationError(errors) from None

        return route


WORKSPACE_MISSING = problem_response("Workspace absent or outside the current owner's scope")
MONITOR_MISSING = problem_response("Monitor absent or outside the current owner's scope")
router = APIRouter(
    prefix="/monitors",
    tags=["monitors"],
    route_class=MonitorRoute,
    responses={
        **responses,
        401: UNAUTHORIZED,
        422: problem_response("Invalid monitor configuration or request fields"),
    },
)


@router.get(
    "",
    responses={
        400: problem_response("Invalid, expired or mismatched pagination cursor"),
        404: WORKSPACE_MISSING,
    },
)
async def list_monitors(
    request: Request,
    scope: OwnedScope,
    session: WorkspaceSession,
    workspace_id: UUID,
    now: Annotated[datetime, Depends(pagination_clock)],
    state: MonitorState | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: str | None = None,
) -> MonitorPage:
    listing = MonitorListing(scope.owner_id, workspace_id, state)
    key = cast(bytes, request.app.state.pagination_key)
    position = listing.read(key, cursor, now) if cursor is not None else None
    as_of = position.as_of if position else now
    rows = await service.list_owned(
        session,
        scope,
        workspace_id,
        state=state,
        as_of=as_of,
        after=position.after[0] if position else None,
        limit=limit,
    )
    items = rows[:limit]
    return MonitorPage(
        items=items,
        next_cursor=listing.issue(key, as_of, items[-1].id) if len(rows) > limit else None,
    )


@router.post(
    "",
    status_code=201,
    responses={
        201: {"headers": {"Location": {"schema": {"type": "string"}}}},
        404: WORKSPACE_MISSING,
        413: BODY_TOO_LARGE,
    },
)
async def create_monitor(
    request: Request,
    response: Response,
    data: MonitorCreate,
    scope: OwnedScope,
    session: WorkspaceSession,
) -> MonitorView:
    monitor = await service.create_owned(
        session,
        scope,
        data,
        partial(rate, request, "monitor_write"),
        cast(DestinationPolicy, request.app.state.destination_policy),
    )
    response.headers["Location"] = f"/api/v1/monitors/{monitor.id}"
    return monitor


@router.get("/{id}", responses={404: MONITOR_MISSING})
async def get_monitor(id: UUID, scope: OwnedScope, session: WorkspaceSession) -> MonitorView:
    return await service.get_owned(session, scope, id)


@router.patch(
    "/{id}",
    responses={
        404: MONITOR_MISSING,
        409: problem_response("Stale configuration version"),
        413: BODY_TOO_LARGE,
    },
)
async def patch_monitor(
    request: Request,
    id: UUID,
    data: Annotated[MonitorPatch, Body()],
    scope: OwnedScope,
    session: WorkspaceSession,
) -> MonitorView:
    return await service.edit_owned(
        session,
        scope,
        id,
        data,
        partial(rate, request, "monitor_write"),
        cast(DestinationPolicy, request.app.state.destination_policy),
        lock_root=request.app.state.settings.execution_lock_dir,
    )


@router.post("/{id}/pause", responses={404: MONITOR_MISSING, 413: BODY_TOO_LARGE})
async def pause_monitor(
    request: Request, id: UUID, data: MonitorAction, scope: OwnedScope, session: WorkspaceSession
) -> MonitorView:
    return await service.set_paused(
        session,
        scope,
        id,
        paused=True,
        rate=partial(rate, request, "monitor_write"),
        lock_root=request.app.state.settings.execution_lock_dir,
    )


@router.post("/{id}/resume", responses={404: MONITOR_MISSING, 413: BODY_TOO_LARGE})
async def resume_monitor(
    request: Request, id: UUID, data: MonitorAction, scope: OwnedScope, session: WorkspaceSession
) -> MonitorView:
    return await service.set_paused(
        session,
        scope,
        id,
        paused=False,
        rate=partial(rate, request, "monitor_write"),
        lock_root=request.app.state.settings.execution_lock_dir,
    )


def settlement_ready() -> bool:
    return settlement.PRODUCTION_SETTLEMENT is not None


@router.post(
    "/{id}/checks",
    status_code=202,
    responses={
        202: {"headers": {"Location": {"schema": {"type": "string"}}}},
        404: MONITOR_MISSING,
        409: problem_response("Monitor is paused or has an active execution"),
        413: BODY_TOO_LARGE,
    },
)
async def run_manual_check(
    request: Request,
    response: Response,
    id: UUID,
    data: MonitorAction,
    scope: OwnedScope,
    session: WorkspaceSession,
    ready: Annotated[bool, Depends(settlement_ready)],
) -> ExecutionView:
    execution = await manual.accept_manual(
        session,
        scope,
        id,
        partial(rate, request, "monitor_write"),
        request.app.state.settings,
        settlement_ready=ready,
    )
    response.headers["Location"] = f"/api/v1/monitors/{id}/checks/{execution.id}"
    return execution


@router.get(
    "/{id}/checks/{execution_id}",
    responses={404: problem_response("Monitor or execution absent or outside the owner's scope")},
)
async def get_check_execution(
    id: UUID, execution_id: UUID, scope: OwnedScope, session: WorkspaceSession
) -> ExecutionView:
    return await manual.progress(session, scope, id, execution_id)
