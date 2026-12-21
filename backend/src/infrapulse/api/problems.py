from collections.abc import Mapping
from http import HTTPStatus
from typing import Any, is_typeddict

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel
from starlette.exceptions import HTTPException
from starlette.responses import Response

MEDIA_TYPE = "application/problem+json"
PROTOCOL_HEADERS = frozenset(
    {
        "accept",
        "accept-patch",
        "allow",
        "content-range",
        "location",
        "proxy-authenticate",
        "retry-after",
        "upgrade",
        "www-authenticate",
    }
)


class FieldError(BaseModel):
    field: str
    code: str
    message: str


class ProblemDetails(BaseModel):
    type: str
    title: str
    status: int
    detail: str
    instance: str
    code: str
    errors: list[FieldError] | None = None


class ApplicationError(Exception):
    """An expected failure with a stable code and static, public English detail."""

    def __init__(
        self, status: HTTPStatus, code: str, detail: str, headers: Mapping[str, str] | None = None
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.detail = detail
        self.headers = headers


def problem(
    request: Request,
    status: int,
    *,
    code: str | None = None,
    detail: str | None = None,
    errors: list[FieldError] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    try:
        http_status = HTTPStatus(status)
        title = http_status.phrase
        code = code or http_status.name.lower()
    except ValueError:
        title = "HTTP Error"
        code = code or f"http_{status}"

    body = ProblemDetails(
        type=f"/problems/{code}",
        title=title,
        status=status,
        detail=detail or title,
        instance=f"urn:uuid:{request.state.request_id}",
        code=code,
        errors=errors,
    )
    return JSONResponse(
        body.model_dump(exclude_none=True),
        status_code=status,
        media_type=MEDIA_TYPE,
        headers={
            key: value for key, value in (headers or {}).items() if key.lower() in PROTOCOL_HEADERS
        },
    )


async def http_error(request: Request, exc: HTTPException) -> Response:
    if exc.status_code < 400:
        return Response(status_code=exc.status_code, headers=exc.headers)
    return problem(request, exc.status_code, headers=exc.headers)


async def application_error(request: Request, exc: ApplicationError) -> Response:
    return problem(request, exc.status, code=exc.code, detail=exc.detail, headers=exc.headers)


def public_field(route: object, location: tuple[str | int, ...]) -> str:
    # Error locations can contain arbitrary input keys. Reflect only declared field names.
    source = (
        location[0]
        if location and location[0] in {"body", "query", "path", "header", "cookie"}
        else "request"
    )
    if len(location) < 2 or not isinstance(route, APIRoute):
        return str(source)
    params = getattr(route.dependant, f"{source}_params", ())
    field = location[1]
    for param in params:
        if field == param.alias:
            return f"{source}.{param.alias}"
        model = param.field_info.annotation
        if is_typeddict(model) and field in model.__annotations__:
            return f"{source}.{field}"
        if isinstance(model, type) and issubclass(model, BaseModel):
            for name, info in model.model_fields.items():
                alias = info.alias or name
                if field == alias:
                    return f"{source}.{alias}"
    return str(source)


async def validation_error(request: Request, exc: RequestValidationError) -> Response:
    messages = {
        "missing": ("required", "This field is required."),
        "json_invalid": ("invalid_json", "Provide valid JSON."),
        "extra_forbidden": ("unexpected_field", "This field is not supported."),
    }
    errors = []
    for error in exc.errors():
        code, message = messages.get(error["type"], ("invalid", "Provide a valid value."))
        errors.append(
            FieldError(
                field=public_field(request.scope.get("route"), error["loc"]),
                code=code,
                message=message,
            )
        )
    return problem(
        request,
        422,
        code="validation_error",
        detail="Correct the invalid request fields and try again.",
        errors=errors,
    )


def problem_response(description: str) -> dict[str, Any]:
    return {
        "description": description,
        "content": {MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/ProblemDetails"}}},
    }
