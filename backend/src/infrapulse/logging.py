import logging
import logging.config
import sys
from types import TracebackType
from typing import Any
from uuid import UUID

import structlog
from structlog.contextvars import get_contextvars

SAFE_EVENTS = frozenset(
    {
        "auth_bootstrap_already_completed",
        "auth_bootstrap_completed",
        "auth_bootstrap_failed",
        "auth_bootstrap_input_rejected",
        "auth_browser_request_rejected",
        "auth_database_unavailable",
        "auth_login_rejected",
        "auth_rate_dependency_unavailable",
        "auth_rate_rejected",
        "auth_refresh_rejected",
        "auth_refresh_reuse",
        "auth_refresh_rotated",
        "auth_registration_closed",
        "auth_registration_completed",
        "auth_registration_conflict",
        "auth_session_created",
        "auth_session_revoked",
        "readiness_failed",
        "request_completed",
        "request_failed",
        "scheduler_child_exited",
        "scheduler_shutdown",
        "smoke_completed",
        "workspace_database_unavailable",
    }
)


def failure_line(traceback: TracebackType) -> int:
    while traceback.tb_next is not None:
        traceback = traceback.tb_next
    return traceback.tb_lineno


def safe_fields(
    logger: Any, method: str, event: structlog.types.EventDict
) -> structlog.types.EventDict:
    value = event.get("event")
    name = value if isinstance(value, str) and value in SAFE_EVENTS else "runtime_event"
    fields: structlog.types.EventDict = {"event": name}
    level = event.get("level")
    if isinstance(level, str) and level in {"debug", "info", "warning", "error", "critical"}:
        fields["level"] = level
    identifiers = {"request_id": get_contextvars().get("request_id")}
    if name == "smoke_completed":
        identifiers["task_id"] = event.get("task_id")
    for key, identifier in identifiers.items():
        if isinstance(identifier, str) and len(identifier) == 36:
            try:
                fields[key] = str(UUID(identifier))
            except ValueError:
                pass
    status = event.get("status")
    if name == "request_completed" and type(status) is int and 100 <= status <= 599:
        fields["status"] = status
    dependency = event.get("dependency")
    if name == "readiness_failed" and dependency in ("postgres", "schema", "redis"):
        fields["dependency"] = dependency
    exc_info = event.get("exc_info")
    if exc_info is True:
        exc_info = sys.exc_info()
    if (
        isinstance(exc_info, tuple)
        and len(exc_info) == 3
        and isinstance(exc_info[2], TracebackType)
    ):
        fields["exception_line"] = failure_line(exc_info[2])
    line = event.get("exception_line")
    if name == "request_failed" and type(line) is int and line > 0:
        fields["exception_line"] = line
    return fields


def configure_logging(level: str) -> None:
    logging.raiseExceptions = False
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "handlers": {
                "stdout": {
                    "class": "logging.StreamHandler",
                    "stream": "ext://sys.stdout",
                    "formatter": "safe_json",
                }
            },
            "formatters": {
                "safe_json": {
                    "()": structlog.stdlib.ProcessorFormatter,
                    "foreign_pre_chain": [structlog.stdlib.add_log_level],
                    "use_get_message": False,
                    "processors": [
                        safe_fields,
                        structlog.processors.TimeStamper(fmt="iso", utc=True),
                        structlog.processors.JSONRenderer(),
                    ],
                    "keep_exc_info": False,
                    "keep_stack_info": False,
                }
            },
            "root": {"handlers": ["stdout"], "level": level},
        }
    )
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "celery", "celery.task"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    structlog.configure(
        processors=[
            structlog.stdlib.add_log_level,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def main() -> None:
    from uvicorn import run

    from infrapulse.config import Settings

    try:
        settings = Settings.load("api")
    except RuntimeError as exc:
        sys.exit(str(exc))
    configure_logging(settings.log_level)
    run(
        "infrapulse.api:create_app",
        factory=True,
        host="0.0.0.0",
        port=8000,
        access_log=False,
        proxy_headers=False,
        log_config=None,
    )
