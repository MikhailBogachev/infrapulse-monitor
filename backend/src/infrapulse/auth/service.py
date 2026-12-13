import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Literal
from uuid import uuid4

import structlog
from psycopg.errors import UniqueViolation
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from sqlalchemy.ext.asyncio import AsyncSession

from infrapulse.api.problems import ApplicationError
from infrapulse.auth.models import (
    InstallationState,
    RefreshFamily,
    RefreshToken,
    UserAccount,
    Workspace,
)
from infrapulse.auth.passwords import Passwords
from infrapulse.auth.schemas import Account, Credentials
from infrapulse.auth.tokens import AccessIdentity, Tokens

log = structlog.get_logger()


# At most two transactions per request, leaving 2.5s of the proxy's 5s for Redis and hashing.
TRANSACTION_SECONDS = 1.25


@asynccontextmanager
async def auth_transaction(session: AsyncSession) -> AsyncIterator[None]:
    try:
        async with asyncio.timeout(TRANSACTION_SECONDS), session.begin():
            await session.execute(
                text(
                    "SELECT set_config('lock_timeout', '650ms', true), "
                    "set_config('statement_timeout', '950ms', true)"
                )
            )
            yield
    except TimeoutError:
        raise DatabaseTimeout("Authentication transaction timed out") from None
    except DBAPIError as exc:
        # lock_not_available and query_canceled may arrive via different DBAPI wrappers.
        if getattr(exc.orig, "sqlstate", None) not in {"55P03", "57014"}:
            raise
        raise DatabaseTimeout("Authentication statement timed out") from None


@dataclass(frozen=True)
class SessionCredentials:
    access: str = field(repr=False)
    refresh: str = field(repr=False)


class BootstrapCompleted(Exception):
    pass


async def create_owned_account(
    session: AsyncSession, email: str, password_hash: str, now: datetime
) -> UserAccount:
    user = UserAccount(id=uuid4(), email=email, password_hash=password_hash, created_at=now)
    session.add(user)
    await session.flush()
    session.add(
        Workspace(
            id=uuid4(),
            owner_user_id=user.id,
            name="My Workspace",
            created_at=now,
            updated_at=now,
        )
    )
    return user


async def bootstrap(
    session: AsyncSession, passwords: Passwords, credentials: Credentials
) -> UserAccount:
    password_hash = await passwords.hash(credentials.password.get_secret_value())
    async with auth_transaction(session):
        state = (
            await session.scalars(
                select(InstallationState).where(InstallationState.id == 1).with_for_update()
            )
        ).one()
        if state.bootstrap_completed:
            raise BootstrapCompleted
        now = datetime.now(UTC)
        user = await create_owned_account(session, credentials.email, password_hash, now)
        state.initialized_at = now
        state.bootstrap_completed = True
    log.info("auth_bootstrap_completed")
    return user


class Authentication:
    def __init__(self, tokens: Tokens, passwords: Passwords, registration_enabled: bool) -> None:
        self.tokens = tokens
        self.passwords = passwords
        self.registration_enabled = registration_enabled

    async def registration_available(self, session: AsyncSession) -> bool:
        if not self.registration_enabled:
            return False
        async with auth_transaction(session):
            return (
                await session.scalars(
                    select(InstallationState.bootstrap_completed).where(InstallationState.id == 1)
                )
            ).one()

    async def register(self, session: AsyncSession, credentials: Credentials) -> UserAccount:
        available = await self.registration_available(session)
        if not available:
            log.info("auth_registration_closed")
            raise ApplicationError(
                HTTPStatus.FORBIDDEN,
                "registration_disabled",
                "Registration is currently unavailable.",
            )

        # Release the database connection while hashing. Initialization is permanent after commit,
        # and the operator-managed signup setting is constant for this API process.
        password_hash = await self.passwords.hash(credentials.password.get_secret_value())
        try:
            async with auth_transaction(session):
                user = await create_owned_account(
                    session, credentials.email, password_hash, datetime.now(UTC)
                )
        except IntegrityError as exc:
            if (
                isinstance(exc.orig, UniqueViolation)
                and exc.orig.diag.constraint_name == "uq_user_account_email"
            ):
                log.info("auth_registration_conflict")
                raise ApplicationError(
                    HTTPStatus.CONFLICT, "account_conflict", "This account cannot be registered."
                ) from None
            raise
        log.info("auth_registration_completed")
        return user

    async def login(self, session: AsyncSession, credentials: Credentials) -> SessionCredentials:
        async with auth_transaction(session):
            owner = (
                await session.execute(
                    select(UserAccount.id, UserAccount.password_hash).where(
                        UserAccount.email == credentials.email
                    )
                )
            ).one_or_none()
        password = credentials.password.get_secret_value()
        valid, rehash = await self.passwords.verify(
            owner.password_hash if owner else None, password
        )
        if owner is None or not valid:
            raise invalid_credentials()
        upgraded = await self.passwords.hash(password) if rehash else None

        async with auth_transaction(session):
            user = await session.get(
                UserAccount,
                owner.id,
                # Share compatible locks for ordinary logins and exclude account removal. Rehash
                # takes an exclusive row lock to avoid deadlocks with other concurrent rehashes.
                with_for_update={"read": upgraded is None},
            )
            if user is None or user.password_hash != owner.password_hash:
                raise invalid_credentials()
            if upgraded is not None:
                user.password_hash = upgraded
            now = datetime.now(UTC)
            family = RefreshFamily(
                id=uuid4(), user_id=user.id, created_at=now, current_generation=1
            )
            session.add(family)
            await session.flush()
            issued = self.issue(session, family, now)
        log.info("auth_session_created")
        return issued

    def issue(
        self, session: AsyncSession, family: RefreshFamily, now: datetime
    ) -> SessionCredentials:
        value, digest, expires_at = self.tokens.issue_refresh(now)
        session.add(
            RefreshToken(
                family_id=family.id,
                generation=family.current_generation,
                digest=digest,
                issued_at=now,
                expires_at=expires_at,
            )
        )
        return SessionCredentials(self.tokens.issue_access(family.user_id, family.id, now), value)

    async def lock_family(self, session: AsyncSession, digest: bytes) -> RefreshFamily | None:
        family_id = (
            select(RefreshToken.family_id).where(RefreshToken.digest == digest).scalar_subquery()
        )
        return (
            await session.scalars(
                select(RefreshFamily).where(RefreshFamily.id == family_id).with_for_update()
            )
        ).one_or_none()

    async def refresh(self, session: AsyncSession, value: str | None) -> SessionCredentials:
        digest = self.tokens.refresh_digest(value)
        issued = None
        reused = False
        if digest is not None:
            async with auth_transaction(session):
                family = await self.lock_family(session, digest)
                if family is not None and family.revoked_at is None:
                    # READ COMMITTED gives this read a new snapshot after acquiring the family lock.
                    token = (
                        await session.scalars(
                            select(RefreshToken).where(
                                RefreshToken.family_id == family.id, RefreshToken.digest == digest
                            )
                        )
                    ).one()
                    now = datetime.now(UTC)
                    if now < token.expires_at:
                        if token.generation < family.current_generation:
                            revoke(family, "reuse", now)
                            reused = True
                        elif (
                            token.generation == family.current_generation
                            and token.consumed_at is None
                        ):
                            token.consumed_at = max(now, token.issued_at)
                            family.current_generation += 1
                            issued = self.issue(session, family, now)
        if reused:
            log.warning("auth_refresh_reuse")
        if issued is None:
            log.info("auth_refresh_rejected")
            raise ApplicationError(
                HTTPStatus.UNAUTHORIZED,
                "invalid_refresh_token",
                "The session could not be renewed.",
            )
        log.info("auth_refresh_rotated")
        return issued

    async def logout(self, session: AsyncSession, value: str | None) -> None:
        digest = self.tokens.refresh_digest(value)
        revoked = False
        if digest is not None:
            async with auth_transaction(session):
                family = await self.lock_family(session, digest)
                if family is not None and family.revoked_at is None:
                    revoke(family, "logout", datetime.now(UTC))
                    revoked = True
        if revoked:
            log.info("auth_session_revoked")

    async def active_user(self, session: AsyncSession, identity: AccessIdentity) -> Account | None:
        async with auth_transaction(session):
            row = (
                await session.execute(
                    select(UserAccount.id, UserAccount.email, UserAccount.created_at)
                    .join(RefreshFamily, RefreshFamily.user_id == UserAccount.id)
                    .where(
                        UserAccount.id == identity.user_id,
                        RefreshFamily.id == identity.family_id,
                        RefreshFamily.revoked_at.is_(None),
                    )
                )
            ).one_or_none()
        return Account.model_validate(row) if row is not None else None


def revoke(family: RefreshFamily, reason: Literal["logout", "reuse"], now: datetime) -> None:
    family.revoked_at = max(now, family.created_at)
    family.revoke_reason = reason


def invalid_credentials() -> ApplicationError:
    log.info("auth_login_rejected")
    return ApplicationError(
        HTTPStatus.UNAUTHORIZED, "invalid_credentials", "The email or password is incorrect."
    )
