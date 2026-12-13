import asyncio
from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from uuid import uuid4

import jwt
import pytest
from argon2 import PasswordHasher
from httpx import ASGITransport, AsyncClient
from infrapulse.api import create_app
from infrapulse.api.v1.auth import COOKIE, CSRF_HEADER, CSRF_VALUE
from infrapulse.auth.keys import AuthKeys
from infrapulse.auth.passwords import HASHER, Passwords
from infrapulse.auth.rate_limit import buckets, source_identity
from infrapulse.auth.schemas import RegistrationCredentials
from infrapulse.auth.tokens import ALGORITHM, Tokens
from infrapulse.config import Settings
from pydantic import SecretStr, ValidationError

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
PASSWORD = "synthetic-registration-password"


def test_argon2id_unique_salt_verification_and_rehash() -> None:
    async def check() -> None:
        passwords = Passwords()
        await passwords.initialize()
        first, second = await asyncio.gather(passwords.hash(PASSWORD), passwords.hash(PASSWORD))
        assert first != second and first.startswith("$argon2id$")
        assert PASSWORD not in first
        assert HASHER.memory_cost == 65536
        assert (await passwords.verify(first, PASSWORD)) == (True, False)
        assert (await passwords.verify(first, "bad")) == (False, False)
        assert (await passwords.verify(None, PASSWORD)) == (False, False)
        for malformed in ("synthetic-corrupt", "$argon2id$v=19$m=999999999,t=2,p=1$c2FsdA$aGFzaA"):
            assert (await passwords.verify(malformed, PASSWORD)) == (False, False)
        old = PasswordHasher(time_cost=1, memory_cost=19456, parallelism=1).hash(PASSWORD)
        assert (await passwords.verify(old, PASSWORD)) == (True, True)

    asyncio.run(check())


def test_jwt_validation_and_refresh_separation(api_settings: Settings) -> None:
    tokens = Tokens(api_settings.auth_keys(), api_settings.browser_origin())
    user, family = uuid4(), uuid4()
    value = tokens.issue_access(user, family, NOW)
    identity = tokens.read_access(value, NOW + timedelta(seconds=899))
    assert identity is not None
    assert (identity.user_id, identity.family_id) == (user, family)
    assert tokens.read_access(value, NOW + timedelta(seconds=900)) is None
    assert tokens.read_access(value, NOW - timedelta(seconds=6)) is None
    assert tokens.read_access("corrupt", NOW) is None
    assert tokens.read_access("X" * 2049, NOW) is None
    assert tokens.read_access(tokens.issue_access(user, family, NOW), NOW) == identity

    claims = jwt.decode(value, options={"verify_signature": False})
    header = jwt.get_unverified_header(value)
    key = tokens.keys.signing[header["kid"]]
    for field in ("sub", "sid", "jti", "iss", "aud", "iat", "exp"):
        modified = {key: value for key, value in claims.items() if key != field}
        assert tokens.read_access(jwt.encode(modified, key, ALGORITHM, header), NOW) is None
    for changes in (
        {"iss": "https://other.invalid"},
        {"aud": "other"},
        {"aud": ["infrapulse-api"]},
        {"sub": "not-a-uuid"},
        {"sid": None},
        {"jti": "invalid"},
        {"exp": str(claims["exp"])},
        {"exp": claims["exp"] + 1},
    ):
        assert tokens.read_access(jwt.encode(claims | changes, key, ALGORITHM, header), NOW) is None
    for algorithm, wrong_key in (
        ("none", None),
        ("HS384", key + key),
        ("HS256", bytes(reversed(key))),
    ):
        assert (
            tokens.read_access(
                jwt.encode(claims, wrong_key, algorithm, {"kid": header["kid"]}), NOW
            )
            is None
        )
    for header_override in ({"kid": "unknown"}, {"typ": "refresh"}):
        assert (
            tokens.read_access(jwt.encode(claims, key, ALGORITHM, header | header_override), NOW)
            is None
        )

    bad_header = urlsafe_b64encode(b'{"kid": ["fixture"], "alg": "HS256"}').decode()
    assert tokens.read_access(f"{bad_header}.{value.split('.', 1)[1]}", NOW) is None

    token, digest, expires_at = tokens.issue_refresh(NOW)
    other, other_digest, _ = tokens.issue_refresh(NOW)
    assert len(token) == 43 and len(digest) == 32
    assert token != other and digest != other_digest
    assert expires_at == NOW + timedelta(days=7)
    assert tokens.refresh_digest(token) == digest
    assert tokens.refresh_digest(value) is tokens.refresh_digest(None) is None
    assert tokens.read_access(token, NOW) is None


@pytest.mark.parametrize(
    ("environment", "origin", "accepted"),
    [
        ("production", "https://example.com:8443", True),
        ("production", "http://localhost:8080", False),
        ("development", "http://127.0.0.1:8080", True),
        ("development", "http://[::1]:8080", True),
        ("development", "http://example.com:8080", False),
        ("testing", "https://example.com:443", False),
        ("testing", "https://example.com/", False),
        ("testing", "https://example.com?", False),
        ("testing", "https://username:input-marker@example.com", False),
        ("testing", "null", False),
    ],
)
def test_origin_configuration(
    api_settings: Settings, environment: str, origin: str, accepted: bool
) -> None:
    config = api_settings.model_copy(update={"environment": environment, "public_origin": origin})
    if accepted:
        config.require("api")
    else:
        with pytest.raises(RuntimeError, match="^Invalid INFRAPULSE_PUBLIC_ORIGIN$"):
            config.require("api")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("jwt_keyring", "synthetic-invalid-ring"),
        ("refresh_key", "synthetic-weak"),
        ("refresh_key", "a" * 43),
    ],
)
def test_authentication_keys_fail_safely(api_settings: Settings, field: str, value: str) -> None:
    config = api_settings.model_copy(update={field: SecretStr(value)})
    with pytest.raises(RuntimeError, match="^Invalid authentication key material$") as caught:
        create_app(config)
    assert value not in str(caught.value) + repr(config) + config.model_dump_json()


def test_registration_uses_canonical_email_without_alias_rewriting() -> None:
    credentials = RegistrationCredentials.model_validate(
        {"email": "  A.B+Tag@Example.COM  ", "password": PASSWORD}
    )
    assert credentials.email == "a.b+tag@example.com"
    assert PASSWORD not in repr(credentials)
    for email in ("test", "bare@example", "Name <a@example.com>"):
        with pytest.raises(ValidationError):
            RegistrationCredentials.model_validate({"email": email, "password": PASSWORD})


@pytest.mark.parametrize(
    ("host", "identity"),
    [
        ("198.51.100.10", "198.51.100.10"),
        ("::ffff:c633:640a", "198.51.100.10"),
        ("2001:db8:0:1:0:0:0:99", "2001:db8:0:1::/64"),
        ("2001:db8:0:1::100", "2001:db8:0:1::/64"),
        (None, "unknown"),
        ("synthetic-malformed", "unknown"),
    ],
)
def test_source_and_principal_keys(host: str | None, identity: str) -> None:
    assert source_identity(host) == identity
    limiting = buckets("login", host, "principal@example.com")
    assert limiting[:2] == [("public:all", 120, 30), (f"public:write:{identity}", 12, 6)]
    assert limiting[2][1:] == (6, 3)
    assert "principal@example.com" not in repr(limiting)


def test_csrf_requires_exact_origin_json_and_header_before_body_processing(
    api_settings: Settings,
) -> None:
    app = create_app(api_settings)
    expected = api_settings.browser_origin()
    acceptable = {"Origin": expected, CSRF_HEADER: CSRF_VALUE, "Content-Type": "application/json"}

    async def check() -> None:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=expected) as client:
            for endpoint in ("register", "login", "refresh", "logout"):
                for override in (
                    {"Origin": "null"},
                    {"Origin": "https://fixture.attacker.invalid"},
                    {"Origin": "http://fixture"},
                    {"Origin": "https://fixture:8443"},
                    {"Origin": "https://fixture/"},
                    {"Origin": f"{expected}, {expected}"},
                    {CSRF_HEADER: "0"},
                    {"Content-Type": "text/plain"},
                ):
                    response = await client.post(
                        f"/api/v1/auth/{endpoint}", headers=acceptable | override, content=b"{"
                    )
                    assert response.status_code == 403
                    assert response.json()["code"] == "csrf_rejected"
                    assert response.headers["cache-control"] == "no-store"
                    assert "set-cookie" not in response.headers
                for missing in ("Origin", CSRF_HEADER, "Content-Type"):
                    headers = {key: value for key, value in acceptable.items() if key != missing}
                    response = await client.post(
                        f"/api/v1/auth/{endpoint}", headers=headers, content=b"{}"
                    )
                    assert response.status_code == 403
            rejected = await client.post(
                "/api/v1/auth/login",
                headers=list(acceptable.items()) + [("Origin", expected)],
                json={"email": "person@example.com", "password": PASSWORD},
            )
            assert rejected.status_code == 403
            malformed = await client.post("/api/v1/auth/logout", headers=acceptable, content=b"{")
            assert malformed.status_code == 422
            schema = (await client.get("/openapi.json")).json()
            for endpoint in ("refresh", "logout"):
                operation = schema["paths"][f"/api/v1/auth/{endpoint}"]["post"]
                fields = {param["name"]: param for param in operation["parameters"]}
                assert fields["Origin"]["required"] and fields[CSRF_HEADER]["required"]
                assert fields[COOKIE]["in"] == "cookie"
                assert operation["responses"]["429"]["headers"]["Retry-After"]
                assert set(operation["responses"]["403"]["content"]) == {"application/problem+json"}
            assert set(schema["paths"]) >= {
                f"/api/v1/auth/{name}"
                for name in ("registration", "register", "login", "refresh", "logout")
            }
            assert "/api/v1/auth/bootstrap" not in schema["paths"]

    asyncio.run(check())


def test_proxy_accepts_exact_peer_and_one_client_address(api_settings: Settings) -> None:
    from fastapi import Request

    config = api_settings.model_copy(update={"trusted_proxy": ip_address("192.0.2.10")})
    app = create_app(config)

    @app.get("/fixture")
    async def address(request: Request) -> dict[str, str | bool]:
        assert request.client is not None
        return {
            "source": request.client.host,
            "edge": getattr(request.state, "trusted_edge", False),
        }

    async def check() -> None:
        for host, header, source, edge in (
            ("192.0.2.10", "2001:db8::1", "2001:db8::1", True),
            ("192.0.2.10", "198.51.100.1, 198.51.100.2", "192.0.2.10", False),
            ("192.0.2.11", "198.51.100.1", "192.0.2.11", False),
        ):
            async with AsyncClient(
                transport=ASGITransport(app=app, client=(host, 54321)), base_url="https://fixture"
            ) as client:
                body = (await client.get("/fixture", headers={"X-Forwarded-For": header})).json()
                assert body == {"source": source, "edge": edge}

    asyncio.run(check())


def test_signing_key_rotation(api_settings: Settings) -> None:
    origin = api_settings.browser_origin()
    keys = api_settings.auth_keys()
    user, family = uuid4(), uuid4()
    old = Tokens(keys, origin).issue_access(user, family, NOW)
    assert jwt.get_unverified_header(old)["kid"] == keys.active
    new_key = bytes(range(96, 128))
    overlap = Tokens(AuthKeys("next", keys.signing | {"next": new_key}, keys.refresh), origin)
    identity = overlap.read_access(old, NOW)
    assert identity is not None
    new = overlap.issue_access(user, family, NOW)
    assert jwt.get_unverified_header(new)["kid"] == "next"
    retired = Tokens(AuthKeys("next", {"next": new_key}, keys.refresh), origin)
    assert retired.read_access(new, NOW) == identity
    assert retired.read_access(old, NOW) is None
    claims = jwt.decode(new, options={"verify_signature": False})
    unknown = jwt.encode(claims, new_key, ALGORITHM, {"kid": "unknown"})
    assert overlap.read_access(unknown, NOW) is None
