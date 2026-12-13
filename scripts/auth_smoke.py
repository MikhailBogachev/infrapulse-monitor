"""Exercise authentication through Nginx in an explicitly selected disposable Compose project."""

import argparse
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import UUID

import httpx

AUTH_PATH = "/api/v1/auth"
COOKIE = "infrapulse_refresh"


def compose(project: str, *args: str, secret_input: str | None = None) -> str:
    result = subprocess.run(
        ["docker", "compose", "-p", project, *args],
        capture_output=True,
        text=True,
        input=secret_input,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError(f"Compose {args[0]} failed with exit status {result.returncode}.")
    return result.stdout


def check_edge(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert "set-cookie" not in response.headers
    body = response.json()
    assert body["status"] == status and body["code"] == code
    assert body["type"] == f"/problems/{code}" and body["title"] and body["detail"]
    assert body["instance"].startswith("urn:uuid:")
    UUID(body["instance"].removeprefix("urn:uuid:"))
    if status == 503:
        assert body["detail"] == "Try again later."
    assert all(value not in response.text for value in ("nginx", "api:8000", "upstream"))


def check_upstream(project: str, client: httpx.Client) -> None:
    for action, restore in (("pause", "unpause"), ("stop", "start")):
        compose(project, action, "api")
        try:
            start = monotonic()
            result = client.get(f"{AUTH_PATH}/registration", timeout=10)
            elapsed = monotonic() - start
            check_edge(result, 503, "dependency_unavailable")
            if action == "pause":
                assert elapsed >= 4.9
            print(f"API {action} returned 503 in {elapsed:.3f}s")
        finally:
            compose(project, restore, "api")
    deadline = monotonic() + 20
    while client.get("/health/ready").status_code != 200:
        if monotonic() >= deadline:
            raise RuntimeError("API did not recover after restart.")
        sleep(0.25)


def run_smoke(project: str, origin: str, ca: Path | None, upstream: bool) -> None:
    verify = ssl.create_default_context(cafile=str(ca)) if ca else True
    secure = origin.startswith("https://")
    owner = {"email": "smoke-owner@example.com", "password": token_urlsafe(24)}
    signup = {"email": "smoke-signup@example.com", "password": token_urlsafe(24)}
    headers = {"Origin": origin, "X-CSRF-Protection": "1"}

    with httpx.Client(base_url=origin, timeout=5, verify=verify, trust_env=False) as client:
        for path, state in (("/health/live", "live"), ("/health/ready", "ready")):
            assert client.get(path).json() == {"status": state}
        for endpoint in ("login", "logout"):
            oversized = client.post(
                f"{AUTH_PATH}/{endpoint}",
                content=b"x" * 16385,
                headers=headers | {"Content-Type": "application/json"},
            )
            check_edge(oversized, 413, "content_too_large")
        assert client.get(f"{AUTH_PATH}/registration").json() == {"enabled": False}
        compose(
            project,
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "migrate",
            "python",
            "-m",
            "infrapulse.auth.bootstrap",
            "--email",
            owner["email"],
            "--password-stdin",
            secret_input=owner["password"] + "\n",
        )
        assert client.get(f"{AUTH_PATH}/registration").json() == {"enabled": True}
        blocked = client.post(
            f"{AUTH_PATH}/register", json=signup, headers=headers | {"Origin": "null"}
        )
        assert blocked.status_code == 403 and blocked.json()["code"] == "csrf_rejected"
        assert blocked.headers["content-type"] == "application/problem+json"
        registered = client.post(f"{AUTH_PATH}/register", json=signup, headers=headers)
        assert registered.status_code == 201 and registered.json()["email"] == signup["email"]
        assert "set-cookie" not in registered.headers
        signed_in = client.post(f"{AUTH_PATH}/login", json=owner, headers=headers)
        assert signed_in.status_code == 200 and signed_in.json()["expires_in"] == 900
        original = check_cookie(signed_in, secure)
        refreshed = client.post(f"{AUTH_PATH}/refresh", json={}, headers=headers)
        assert refreshed.status_code == 200
        replacement = check_cookie(refreshed, secure)
        assert original != replacement
        access = refreshed.json()["access_token"]

        compose(project, "stop", "redis")
        try:
            unavailable = client.get(f"{AUTH_PATH}/registration")
            assert unavailable.status_code == 503
            assert unavailable.json()["code"] == "dependency_unavailable"
            logout = client.post(f"{AUTH_PATH}/logout", json={}, headers=headers)
            assert logout.status_code == 204 and logout.content == b""
            cleared = logout.headers["set-cookie"].lower()
            assert "max-age=0" in cleared and "path=/api/v1/auth" in cleared
            assert ("secure" in cleared) is secure
            assert client.cookies.get(COOKIE) is None
            # The edge limiter bounds the logout fallback during Redis downtime.
            with ThreadPoolExecutor(max_workers=10) as pool:
                responses = list(
                    pool.map(
                        lambda _: client.post(
                            f"{AUTH_PATH}/logout",
                            headers=headers | {"X-InfraPulse-Logout-Fallback": "1"},
                            json={},
                        ),
                        range(10),
                    )
                )
            rejected = next(outcome for outcome in responses if outcome.status_code == 429)
            check_edge(rejected, 429, "rate_limit_exceeded")
            assert int(rejected.headers["retry-after"]) >= 1
        finally:
            compose(project, "start", "redis")
        deadline = monotonic() + 15
        while client.get("/health/ready").status_code != 200:
            if monotonic() >= deadline:
                raise RuntimeError("API did not recover after the Redis restart.")
            sleep(0.25)

        marker = "synthetic-auth-query-marker"
        invalidated = client.post(
            f"{AUTH_PATH}/refresh",
            json={},
            params={"private": marker},
            headers=headers | {"Cookie": f"{COOKIE}={replacement}"},
        )
        assert invalidated.status_code == 401
        assert invalidated.json()["code"] == "invalid_refresh_token"
        assert invalidated.headers["cache-control"] == "no-store"
        assert marker not in invalidated.text
        if upstream:
            check_upstream(project, client)
        logs = compose(project, "logs", "--no-color", "api", "nginx")
        assert "auth_session_revoked" in logs
        assert all(
            secret not in logs
            for secret in (
                original,
                replacement,
                access,
                owner["password"],
                signup["password"],
                marker,
            )
        )


def check_cookie(response: httpx.Response, secure: bool) -> str:
    attributes = response.headers["set-cookie"].lower()
    assert ("secure" in attributes) is secure
    assert "httponly" in attributes and "samesite=strict" in attributes
    assert "domain=" not in attributes and "path=/api/v1/auth" in attributes
    assert "max-age=604800" in attributes
    assert response.headers["cache-control"] == "no-store"
    value = response.cookies[COOKIE]
    assert value not in response.text
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project", required=True, help="Name of a fresh disposable Compose project"
    )
    parser.add_argument("--origin", required=True, help="Loopback URL of the disposable Nginx")
    parser.add_argument("--ca", type=Path, help="Trusted CA for an isolated HTTPS fixture")
    parser.add_argument(
        "--upstream-outage", action="store_true", help="Pause and restart the disposable API"
    )
    args = parser.parse_args()
    origin = urlsplit(args.origin)
    if origin.hostname not in {"127.0.0.1", "::1", "localhost"}:
        parser.error("Use a loopback origin for the auth smoke test.")
    run_smoke(args.project, args.origin, args.ca, args.upstream_outage)
    print("Authentication smoke passed through Nginx.")


if __name__ == "__main__":
    main()
