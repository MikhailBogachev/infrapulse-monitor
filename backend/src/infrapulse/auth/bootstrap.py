"""Initialize the first account from an operator-controlled backend process."""

import argparse
import asyncio
import sys
import warnings
from getpass import GetPassWarning, getpass

import structlog
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from infrapulse.auth.passwords import Passwords
from infrapulse.auth.schemas import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    RegistrationCredentials,
)
from infrapulse.auth.service import BootstrapCompleted, bootstrap
from infrapulse.config import Settings
from infrapulse.database import make_async_sessions
from infrapulse.logging import configure_logging

log = structlog.get_logger()


async def initialize(config: Settings, credentials: RegistrationCredentials) -> None:
    engine, sessions = make_async_sessions(config)
    try:
        async with sessions() as session:
            await bootstrap(session, Passwords(), credentials)
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", required=True)
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read one password from a private input stream",
    )
    args = parser.parse_args()
    try:
        config = Settings.load("bootstrap")
    except RuntimeError as exc:
        sys.exit(str(exc))
    configure_logging(config.log_level)

    if not args.password_stdin and not sys.stdin.isatty():
        sys.exit("Use a trusted terminal or --password-stdin.")
    try:
        if args.password_stdin:
            password = sys.stdin.readline(MAX_PASSWORD_LENGTH + 2).removesuffix("\n")
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                password = getpass("Password: ")
                if password != getpass("Confirm password: "):
                    sys.exit("Passwords do not match.")
        credentials = RegistrationCredentials.model_validate(
            {"email": args.email, "password": password}
        )
    except (OSError, EOFError, UnicodeError, ValidationError, GetPassWarning):
        log.warning("auth_bootstrap_input_rejected")
        sys.exit(
            "Provide a valid email address and a password of "
            f"{MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters."
        )
    try:
        asyncio.run(initialize(config, credentials))
    except BootstrapCompleted:
        log.warning("auth_bootstrap_already_completed")
        sys.exit("Installation is already initialized.")
    except SQLAlchemyError:
        log.error("auth_bootstrap_failed")
        sys.exit("Installation initialization failed.")


if __name__ == "__main__":
    main()
