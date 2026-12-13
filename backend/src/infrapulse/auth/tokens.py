import hmac
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID, uuid4

import jwt

from infrapulse.auth.keys import AuthKeys

ACCESS_SECONDS = 900
REFRESH_SECONDS = 7 * 86400
REFRESH_VALUE = re.compile(r"[A-Za-z0-9_-]{43}")
ALGORITHM = "HS256"
AUDIENCE = "infrapulse-api"
CLOCK_SKEW_SECONDS = 5


@dataclass(frozen=True)
class AccessIdentity:
    user_id: UUID
    family_id: UUID


class Tokens:
    def __init__(self, keys: AuthKeys, issuer: str) -> None:
        self.keys = keys
        self.issuer = issuer

    def issue_access(self, user_id: UUID, family_id: UUID, now: datetime) -> str:
        issued = int(now.timestamp())
        return jwt.encode(
            {
                "sub": str(user_id),
                "sid": str(family_id),
                "iss": self.issuer,
                "aud": AUDIENCE,
                "iat": issued,
                "exp": issued + ACCESS_SECONDS,
                "jti": str(uuid4()),
            },
            self.keys.signing[self.keys.active],
            algorithm=ALGORITHM,
            headers={"kid": self.keys.active},
        )

    def read_access(self, value: str, now: datetime) -> AccessIdentity | None:
        if len(value) > 2048:
            return None
        try:
            header = jwt.get_unverified_header(value)
            key_id = header.get("kid")
            if (
                header.get("typ") != "JWT"
                or not isinstance(key_id, str)
                or key_id not in self.keys.signing
            ):
                return None
            claims = jwt.decode(
                value,
                self.keys.signing[key_id],
                algorithms=[ALGORITHM],
                issuer=self.issuer,
                audience=AUDIENCE,
                options={
                    "require": ["sub", "sid", "iss", "aud", "iat", "exp", "jti"],
                    "strict_aud": True,
                    "verify_iat": False,
                    "verify_exp": False,
                },
            )
            issued, expires = claims["iat"], claims["exp"]
            timestamp = now.timestamp()
            if (
                type(issued) is not int
                or type(expires) is not int
                or issued > timestamp + CLOCK_SKEW_SECONDS
                or expires <= timestamp
                or expires - issued != ACCESS_SECONDS
            ):
                return None
            read_uuid(claims["jti"])
            return AccessIdentity(
                user_id=read_uuid(claims["sub"]),
                family_id=read_uuid(claims["sid"]),
            )
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError, RecursionError):
            return None

    def refresh_digest(self, value: str | None) -> bytes | None:
        if value is None or not REFRESH_VALUE.fullmatch(value):
            return None
        return hmac.digest(self.keys.refresh, value.encode("ascii"), "sha256")

    def issue_refresh(self, now: datetime) -> tuple[str, bytes, datetime]:
        value = token_urlsafe(32)
        digest = hmac.digest(self.keys.refresh, value.encode("ascii"), "sha256")
        return value, digest, now + timedelta(seconds=REFRESH_SECONDS)


def read_uuid(value: object) -> UUID:
    if not isinstance(value, str):
        raise ValueError("Invalid identifier")
    identifier = UUID(value)
    if str(identifier) != value:
        raise ValueError("Invalid identifier")
    return identifier
