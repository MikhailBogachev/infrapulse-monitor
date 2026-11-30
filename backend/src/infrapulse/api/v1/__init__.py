from fastapi import APIRouter

from infrapulse.api.problems import problem_response


def create_router() -> APIRouter:
    return APIRouter(
        prefix="/api/v1",
        responses={
            422: problem_response("Request validation failed"),
            500: problem_response("Internal server error"),
        },
    )
