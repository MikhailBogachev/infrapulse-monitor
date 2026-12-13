from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Annotated, Any, cast

import structlog
from fastapi import APIRouter, Cookie, Depends, Request, Response
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.asyncio import Redis
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from starlette.responses import Response as StarletteResponse

from infrapulse.api.dependencies import DatabaseSession
from infrapulse.api.problems import ApplicationError, problem_response
from infrapulse.auth.rate_limit import Lane, enforce_rate
from infrapulse.auth.schemas import (
    Access,
    Account,
    Credentials,
    EmptyBody,
    Registration,
    RegistrationCredentials,
)
from infrapulse.auth.service import Authentication, SessionCredentials
from infrapulse.auth.tokens import REFRESH_SECONDS
from infrapulse.config import Settings

log = structlog.get_logger()

COOKIE = "infrapulse_refresh"
COOKIE_PATH = "/api/v1/auth"
LOGOUT_FALLBACK_HEADER = "X-InfraPulse-Logout-Fallback"
CSRF_HEADER = "X-CSRF-Protection"
CSRF_VALUE = "1"
BROWSER_HEADERS = {
    "parameters": [
        {
            "in": "header",
            "name": name,
            "required": True,
            "schema": {"type": "string", **({"const": value} if value else {})},
        }
        for name, value in (("Origin", None), (CSRF_HEADER, CSRF_VALUE))
    ],
}
COOKIE_PARAMETER = Annotated[str | None, Cookie(alias=COOKIE)]
BEARER = HTTPBearer(auto_error=False, bearerFormat="JWT")


def check_browser_request(request: Request, origin: str) -> None:
    content_types = request.headers.getlist("content-type")
    is_json = (
        len(content_types) == 1
        and content_types[0].partition(";")[0].strip().lower() == "application/json"
    )
    if (
        request.headers.getlist("origin") != [origin]
        or request.headers.getlist(CSRF_HEADER) != [CSRF_VALUE]
        or not is_json
    ):
        log.info("auth_browser_request_rejected")
        raise ApplicationError(
            HTTPStatus.FORBIDDEN,
            "csrf_rejected",
            "This request must come from the configured application origin and use JSON.",
        )


def database_unavailable() -> ApplicationError:
    log.warning("auth_database_unavailable")
    return ApplicationError(
        HTTPStatus.SERVICE_UNAVAILABLE, "dependency_unavailable", "Try again later."
    )


class BrowserAuthRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, StarletteResponse]]:
        handle = super().get_route_handler()

        async def route(request: Request) -> StarletteResponse:
            if request.method == "POST":
                check_browser_request(request, request.app.state.public_origin)
            try:
                return await handle(request)
            except (OperationalError, DatabaseTimeout):
                raise database_unavailable() from None

        return route


def authentication(request: Request) -> Authentication:
    return cast(Authentication, request.app.state.authentication)


def manage_cookie(request: Request, response: Response, value: str = "") -> None:
    response.set_cookie(
        key=COOKIE,
        value=value,
        max_age=REFRESH_SECONDS if value else 0,
        expires=None if value else datetime(1970, 1, 1, tzinfo=UTC),
        path=COOKIE_PATH,
        httponly=True,
        secure=request.app.state.public_origin.startswith("https://"),
        samesite="strict",
    )


def access_response(request: Request, response: Response, issued: SessionCredentials) -> Access:
    manage_cookie(request, response, issued.refresh)
    return Access(access_token=issued.access)


async def rate(request: Request, lane: Lane, principal: str | None = None) -> None:
    config = cast(Settings, request.app.state.settings)
    await enforce_rate(
        cast(Redis, request.app.state.cache),
        lane,
        request.client.host if request.client else None,
        config.readiness_timeout,
        principal=principal,
    )


async def current_user(
    request: Request,
    session: DatabaseSession,
    bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(BEARER)],
) -> Account:
    request.state.no_store = True
    service = authentication(request)
    if bearer is not None and len(request.headers.getlist("authorization")) == 1:
        identity = service.tokens.read_access(bearer.credentials, datetime.now(UTC))
        if identity is not None:
            try:
                user = await service.active_user(session, identity)
            except (OperationalError, DatabaseTimeout):
                raise database_unavailable() from None
            if user is not None:
                await rate(request, "protected", str(user.id))
                return user
    raise ApplicationError(
        HTTPStatus.UNAUTHORIZED,
        "invalid_access_token",
        "Provide a valid access token.",
        headers={"WWW-Authenticate": "Bearer"},
    )


responses: dict[int | str, dict[str, Any]] = {
    429: problem_response("Rate limit exceeded"),
    503: problem_response("Required service unavailable"),
}
responses[429]["headers"] = {"Retry-After": {"schema": {"type": "integer", "minimum": 1}}}
FORBIDDEN = problem_response("Origin or CSRF check failed")
ACCESS_HEADERS = {
    "Set-Cookie": {
        "description": "Host-only refresh credential, or its removal on logout",
        "schema": {"type": "string"},
    },
    "Cache-Control": {"schema": {"type": "string", "const": "no-store"}},
}

router = APIRouter(prefix="/auth", tags=["authentication"], route_class=BrowserAuthRoute)


@router.get("/registration", responses=responses)
async def registration(request: Request, session: DatabaseSession) -> Registration:
    await rate(request, "registration")
    return Registration(enabled=await authentication(request).registration_available(session))


@router.post(
    "/register",
    status_code=201,
    openapi_extra=BROWSER_HEADERS,
    responses={
        **responses,
        403: problem_response("Registration disabled or origin/CSRF check failed"),
        409: problem_response("Account conflict"),
    },
)
async def register(
    request: Request, session: DatabaseSession, credentials: RegistrationCredentials
) -> Account:
    await rate(request, "register")
    user = await authentication(request).register(session, credentials)
    return Account.model_validate(user)


@router.post(
    "/login",
    openapi_extra=BROWSER_HEADERS,
    responses={
        **responses,
        200: {"headers": ACCESS_HEADERS},
        401: problem_response("Invalid credentials"),
        403: FORBIDDEN,
    },
)
async def login(
    request: Request, response: Response, session: DatabaseSession, credentials: Credentials
) -> Access:
    await rate(request, "login", credentials.email)
    issued = await authentication(request).login(session, credentials)
    return access_response(request, response, issued)


@router.post(
    "/refresh",
    openapi_extra=BROWSER_HEADERS,
    responses={
        **responses,
        200: {"headers": ACCESS_HEADERS},
        401: problem_response("Unusable refresh credential"),
        403: FORBIDDEN,
    },
)
async def refresh(
    request: Request,
    response: Response,
    session: DatabaseSession,
    body: EmptyBody,
    refresh_cookie: COOKIE_PARAMETER = None,
) -> Access:
    await rate(request, "refresh")
    issued = await authentication(request).refresh(session, refresh_cookie)
    return access_response(request, response, issued)


@router.post(
    "/logout",
    status_code=204,
    openapi_extra=BROWSER_HEADERS,
    responses={**responses, 204: {"headers": ACCESS_HEADERS}, 403: FORBIDDEN},
)
async def logout(
    request: Request,
    session: DatabaseSession,
    body: EmptyBody,
    refresh_cookie: COOKIE_PARAMETER = None,
) -> Response:
    trusted_edge = getattr(request.state, "trusted_edge", False)
    if not (trusted_edge and request.headers.getlist(LOGOUT_FALLBACK_HEADER) == ["1"]):
        try:
            await rate(request, "logout")
        except ApplicationError as error:
            if not trusted_edge or error.status != HTTPStatus.SERVICE_UNAVAILABLE:
                raise
            # Only the trusted proxy can enter its internal, independently limited route.
            return Response(status_code=503, headers={"X-Accel-Redirect": "@logout_fallback"})
    await authentication(request).logout(session, refresh_cookie)
    response = Response(status_code=204)
    manage_cookie(request, response)
    return response
