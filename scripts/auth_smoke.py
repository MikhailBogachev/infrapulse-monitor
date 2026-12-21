"""Exercise authentication, workspaces and monitors through Nginx in disposable Compose."""

import argparse
import json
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
SELF = "/api/v1/users/me"
WORKSPACES = "/api/v1/workspaces"
MONITORS = "/api/v1/monitors"
EDGE_BODY_LIMIT = 1024 * 1024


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


def check_upstream(
    project: str, client: httpx.Client, workspace_path: str, bearer: dict[str, str]
) -> None:
    for action, restore in (("pause", "unpause"), ("stop", "start")):
        compose(project, action, "api")
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                start = monotonic()
                auth = pool.submit(client.get, f"{AUTH_PATH}/registration", timeout=10)
                workspace = pool.submit(
                    client.patch,
                    workspace_path,
                    headers=bearer,
                    json={"name": "Unavailable"},
                    timeout=10,
                )
                check_edge(auth.result(), 503, "dependency_unavailable")
                check_edge(workspace.result(), 503, "dependency_unavailable")
                elapsed = monotonic() - start
            if action == "pause":
                assert elapsed >= 4.9
            if action == "stop":
                check_edge(client.get(SELF), 503, "dependency_unavailable")
            print(f"API {action} returned 503 for auth and workspace PATCH in {elapsed:.3f}s")
        finally:
            compose(project, restore, "api")
    deadline = monotonic() + 20
    while client.get("/health/ready").status_code != 200:
        if monotonic() >= deadline:
            raise RuntimeError("API did not recover after restart.")
        sleep(0.25)


def check_workspace_body_limit(
    client: httpx.Client, path: str, bearer: dict[str, str], workspace: dict[str, str]
) -> None:
    headers = bearer | {"Content-Type": "application/json"}
    at_limit = json.dumps({"name": workspace["name"]}).encode().ljust(EDGE_BODY_LIMIT)
    accepted = client.patch(path, content=at_limit, headers=headers)
    assert accepted.status_code == 200 and accepted.json() == workspace

    marker = "synthetic-oversized-rename"
    above_limit = json.dumps({"name": marker}).encode().ljust(EDGE_BODY_LIMIT + 1)
    rejected = client.patch(path, content=above_limit, headers=headers)
    check_edge(rejected, 413, "content_too_large")
    assert rejected.json()["detail"] == "The request body exceeds the allowed size."
    assert marker not in rejected.text
    persisted = client.get(path, headers=bearer)
    assert persisted.status_code == 200 and persisted.json() == workspace
    print("Workspace PATCH accepted 1 MiB and rejected 1 MiB + 1 byte without changing the row.")


def check_monitors(
    client: httpx.Client, owner: dict[str, str], other: dict[str, str], workspace_id: str
) -> None:
    params = {"workspace_id": workspace_id, "limit": 1}
    check_edge(client.get(MONITORS, params=params), 401, "invalid_access_token")
    payload = {"workspace_id": workspace_id, "name": "Synthetic", "url": "https://target.example"}
    check_edge(client.post(MONITORS, headers=other, json=payload), 404, "workspace_not_found")
    check_edge(
        client.post(MONITORS, headers=owner, json=payload | {"url": "http://127.0.0.1"}),
        422,
        "validation_error",
    )
    created = client.post(MONITORS, headers=owner, json=payload)
    assert created.status_code == 201 and created.headers["cache-control"] == "no-store"
    before = created.json()
    path = created.headers["location"]
    assert path == f"{MONITORS}/{before['id']}"
    assert before["state"] == "PENDING" and before["configuration_version"] == 1
    assert (
        client.post(MONITORS, headers=owner, json=payload | {"name": "Page two"}).status_code == 201
    )
    page = client.get(MONITORS, headers=owner, params=params).json()
    assert len(page["items"]) == 1 and page["next_cursor"]
    continued = client.get(MONITORS, headers=owner, params=params | {"cursor": page["next_cursor"]})
    assert continued.status_code == 200 and continued.json()["next_cursor"] is None
    assert len(continued.json()["items"]) == 1
    check_edge(client.get(MONITORS, headers=other, params=params), 404, "workspace_not_found")
    check_edge(
        client.get(MONITORS, headers=other, params=params | {"cursor": page["next_cursor"]}),
        400,
        "invalid_cursor",
    )
    check_edge(client.get(path, headers=other), 404, "monitor_not_found")
    check_edge(client.post(f"{path}/pause", headers=other, json={}), 404, "monitor_not_found")
    assert client.get(path, headers=owner).json() == before

    def check_oversized(method: str, url: str, body: dict[str, object]) -> None:
        oversized = json.dumps(body).encode().ljust(EDGE_BODY_LIMIT + 1)
        rejected = client.request(
            method,
            url,
            headers=owner | {"Content-Type": "application/json"},
            content=oversized,
        )
        check_edge(rejected, 413, "content_too_large")

    all_monitors = {"workspace_id": workspace_id}
    before_list = client.get(MONITORS, headers=owner, params=all_monitors).json()
    check_oversized("POST", MONITORS, payload)
    assert client.get(MONITORS, headers=owner, params=all_monitors).json() == before_list
    check_oversized("PATCH", path, {"name": "Oversized edit", "expected_configuration_version": 1})
    check_oversized("POST", f"{path}/pause", {})
    assert client.get(path, headers=owner).json() == before

    paused = client.post(f"{path}/pause", headers=owner, json={})
    assert paused.status_code == 200 and paused.json()["state"] == "PAUSED"
    assert client.post(f"{path}/pause", headers=owner, json={}).json() == paused.json()
    patch = {"expected_configuration_version": 1, "url": "https://replacement.example"}
    retargeted = client.patch(path, headers=owner, json=patch)
    assert retargeted.status_code == 200
    assert retargeted.json()["state"] == "PAUSED" and retargeted.json()["next_check_at"] is None
    assert retargeted.json()["configuration_version"] == 2
    check_edge(client.patch(path, headers=owner, json=patch), 409, "stale_configuration")
    check_oversized("POST", f"{path}/resume", {})
    assert client.get(path, headers=owner).json() == retargeted.json()
    print("All four monitor writes returned edge 413 above 1 MiB without changing saved data.")
    resumed = client.post(f"{path}/resume", headers=owner, json={})
    assert resumed.status_code == 200 and resumed.json()["state"] == "PENDING"
    assert resumed.json()["next_check_at"] is not None
    assert client.delete(path, headers=owner).status_code == 405
    assert client.get(path, headers=owner).json() == resumed.json()
    print("Monitor configuration, workspace isolation, pagination and pause/resume passed.")


def check_workspaces(
    client: httpx.Client,
    other: httpx.Client,
    owner_headers: dict[str, str],
    expected_account: dict[str, str],
    other_credentials: dict[str, str],
    csrf_headers: dict[str, str],
    workspace_name: str,
    cursor_marker: str,
) -> tuple[str, str, str]:
    unsigned = client.get(SELF)
    check_edge(unsigned, 401, "invalid_access_token")
    assert unsigned.headers["www-authenticate"] == "Bearer"
    account = client.get(SELF, headers=owner_headers)
    assert account.status_code == 200 and account.json() == expected_account
    assert account.headers["cache-control"] == "no-store"
    owned = client.get(WORKSPACES, headers=owner_headers)
    assert owned.status_code == 200 and owned.headers["cache-control"] == "no-store"
    page = owned.json()
    assert page["next_cursor"] is None and len(page["items"]) == 1
    workspace = page["items"][0]
    assert set(workspace) == {"id", "name", "created_at", "updated_at"}
    path = f"{WORKSPACES}/{workspace['id']}"
    detail = client.get(path, headers=owner_headers)
    assert detail.status_code == 200 and detail.json() == workspace
    renamed = client.patch(path, headers=owner_headers, json={"name": workspace_name})
    assert renamed.status_code == 200 and renamed.headers["cache-control"] == "no-store"
    assert renamed.json()["created_at"] == workspace["created_at"]
    assert renamed.json()["name"] == workspace_name
    assert client.get(path, headers=owner_headers).json() == renamed.json()
    check_workspace_body_limit(client, path, owner_headers, renamed.json())

    signed_in = other.post(f"{AUTH_PATH}/login", json=other_credentials, headers=csrf_headers)
    assert signed_in.status_code == 200
    other_token = signed_in.json()["access_token"]
    other_refresh = check_cookie(signed_in, client.base_url.scheme == "https")
    other_headers = {"Authorization": f"Bearer {other_token}"}
    other_page = other.get(WORKSPACES, headers=other_headers).json()
    assert len(other_page["items"]) == 1 and other_page["items"][0]["id"] != workspace["id"]
    other_path = f"{WORKSPACES}/{other_page['items'][0]['id']}"
    check_edge(other.get(path, headers=other_headers), 404, "workspace_not_found")
    check_edge(
        other.patch(path, headers=other_headers, json={"name": "Foreign write"}),
        404,
        "workspace_not_found",
    )
    check_edge(client.get(other_path, headers=owner_headers), 404, "workspace_not_found")
    assert client.get(path, headers=owner_headers).json() == renamed.json()
    invalid = client.get(WORKSPACES, headers=owner_headers, params={"cursor": cursor_marker})
    check_edge(invalid, 400, "invalid_cursor")
    assert cursor_marker not in invalid.text
    return path, other_token, other_refresh


def run_smoke(project: str, origin: str, ca: Path | None, upstream: bool) -> None:
    verify = ssl.create_default_context(cafile=str(ca)) if ca else True
    secure = origin.startswith("https://")
    owner = {"email": "smoke-owner@example.com", "password": token_urlsafe(24)}
    signup = {"email": "smoke-signup@example.com", "password": token_urlsafe(24)}
    headers = {"Origin": origin, "X-CSRF-Protection": "1"}

    with (
        httpx.Client(base_url=origin, timeout=5, verify=verify, trust_env=False) as client,
        httpx.Client(base_url=origin, timeout=5, verify=verify, trust_env=False) as other,
    ):
        for path, state in (("/health/live", "live"), ("/health/ready", "ready")):
            assert client.get(path).json() == {"status": state}
        for endpoint in ("login", "logout"):
            oversized = client.post(
                f"{AUTH_PATH}/{endpoint}",
                content=b"x" * 16385,
                headers=headers | {"Content-Type": "application/json"},
            )
            check_edge(oversized, 413, "content_too_large")
            assert oversized.json()["detail"] == "The request body exceeds 16 KiB."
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
        workspace_name = "Synthetic production workspace"
        cursor_marker = "synthetic-private-cursor-marker"
        first_token = signed_in.json()["access_token"]
        account = client.get(SELF, headers={"Authorization": f"Bearer {first_token}"}).json()
        assert set(account) == {"id", "email", "created_at"} and account["email"] == owner["email"]
        workspace_path, other_token, other_refresh = check_workspaces(
            client,
            other,
            {"Authorization": f"Bearer {first_token}"},
            account,
            signup,
            headers,
            workspace_name,
            cursor_marker,
        )
        check_monitors(
            client,
            {"Authorization": f"Bearer {first_token}"},
            {"Authorization": f"Bearer {other_token}"},
            workspace_path.rsplit("/", 1)[-1],
        )
        refreshed = client.post(f"{AUTH_PATH}/refresh", json={}, headers=headers)
        assert refreshed.status_code == 200
        replacement = check_cookie(refreshed, secure)
        assert original != replacement
        access = refreshed.json()["access_token"]
        bearer = {"Authorization": f"Bearer {access}"}
        refreshed_account = client.get(SELF, headers=bearer)
        assert refreshed_account.status_code == 200 and refreshed_account.json() == account

        compose(project, "stop", "redis")
        try:
            unavailable = client.get(f"{AUTH_PATH}/registration")
            assert unavailable.status_code == 503
            assert unavailable.json()["code"] == "dependency_unavailable"
            blocked_rename = client.patch(workspace_path, headers=bearer, json={"name": "Blocked"})
            check_edge(blocked_rename, 503, "dependency_unavailable")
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

        revoked = client.get(SELF, headers=bearer)
        check_edge(revoked, 401, "invalid_access_token")
        assert revoked.headers["www-authenticate"] == "Bearer"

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
        recovered = client.post(f"{AUTH_PATH}/login", json=owner, headers=headers)
        assert recovered.status_code == 200
        recovered_refresh = check_cookie(recovered, secure)
        recovered_access = recovered.json()["access_token"]
        persisted = client.get(
            workspace_path, headers={"Authorization": f"Bearer {recovered_access}"}
        )
        assert persisted.status_code == 200 and persisted.json()["name"] == workspace_name
        if upstream:
            check_upstream(
                project, client, workspace_path, {"Authorization": f"Bearer {recovered_access}"}
            )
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
                first_token,
                other_token,
                other_refresh,
                recovered_access,
                recovered_refresh,
                workspace_name,
                cursor_marker,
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
    print("Authentication, workspace and monitor smoke passed through Nginx.")


if __name__ == "__main__":
    main()
