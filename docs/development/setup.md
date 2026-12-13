# Development environment

IP-007 implements the executable Stage 04 foundation for F-012 and exercises AC-055–AC-057. See the [approved deployment design](../architecture/deployment-design.md) and [technical spike results](technical-spikes.md).

## Prerequisites

| Tool | Reference version |
|---|---|
| Python | CPython 3.13.12. The package requires Python 3.13. |
| uv | 0.11.19 |
| Node and npm | Node 22.22.2 and npm 10.9.7 in the build image. Local Node 20.20.2 and npm 10.8.2 also run the locked frontend toolchain. |
| Docker | Docker Engine 28.4.0 and Compose v2.39.4 were used through Docker Desktop 4.47.0 on Apple Silicon. |
| Shell tools | Make, Bash, curl and Python 3 for development scripts. |

Use Docker Desktop on macOS for development. Use native Linux Docker Engine for production verification under AD-013. The default Compose project is a loopback-bound development foundation. Its workers have an internal control network and no outbound check or notification transports. Production Linux namespace and host policy provisioning, provider policy, secret rotation, TLS and supported deployment evidence remain acceptance work. The [deployment design](../architecture/deployment-design.md#restricted-egress) specifies their requirements.

The manifests pin direct dependencies and the lockfiles pin their resolved trees. Python development uses the root `.venv`. npm uses the frontend-local `node_modules`. Build and infrastructure images use exact release tags.

| Image | Version tag |
|---|---|
| Python | `python:3.13.12-slim-bookworm` |
| uv | `ghcr.io/astral-sh/uv:0.11.19` |
| Node | `node:22.22.2-bookworm-slim` |
| Nginx | `nginx:1.28.3-alpine` |
| PostgreSQL | `postgres:17.9-bookworm` |
| RabbitMQ | `rabbitmq:4.2.5` |
| Redis | `redis:8.6.2-alpine` |
| Browser fixture | Node build image with the Playwright 1.58.2 locked Chromium binary and its Debian runtime dependencies. |

## Start and stop

Run from the repository root.

```sh
cp .env.example .env
make install
make up
make smoke
make down
```

Open <http://127.0.0.1:8080/>. The placeholder fetches `/health/live` through Nginx. `/health/ready` requires PostgreSQL at the Alembic head and authenticated Redis. Only Nginx publishes a port. It returns the static SPA fallback for client routes and keeps API and health responses intact.

`make up` creates missing local credentials with `make secrets`, builds the two images and starts Compose. The one-shot `migrate` service locks migrations, upgrades the database using its own database role and declares the smoke queue topology. API and workers use the restricted runtime database role. RabbitMQ uses one generated credential for the local smoke stack. PostgreSQL, RabbitMQ, Beat and execution-lock files each use dedicated local volumes. Beat and the control worker run in one scheduler service under process supervision. The check worker uses two prefork children in one container. Shutdown signals let workers finish in-flight work within the Compose grace period. The host-local execution-lock volume is mounted in the API and check worker for future guarded execution.

Use a dedicated project and credential directory for experiments. Keep both the port and the base URL aligned when overriding them.

```sh
export COMPOSE_PROJECT_NAME=infrapulse-ip007
export INFRAPULSE_PORT=18087
export INFRAPULSE_BASE_URL=http://127.0.0.1:18087
export INFRAPULSE_SECRETS_DIR=./.secrets/ip007
make up
```

`make down` retains volumes. Retain the associated secret files while retaining these volumes. The secret directory is private on the host. Generated files are readable by the specific unprivileged services that receive each read-only mount. Initial role provisioning runs only on an empty PostgreSQL volume.

## Developer commands

| Command | Purpose |
|---|---|
| `make install` | Install from `uv.lock` and `frontend/package-lock.json`. |
| `make build` | Build the backend and Nginx images and produce the local frontend bundle. |
| `make format` | Apply Ruff lint fixes and Python formatting. |
| `make lint typecheck` | Check Ruff, ESLint, mypy and TypeScript. |
| `make test test-integration` | Run backend and frontend unit tests and the disposable PostgreSQL Testcontainers suite. |
| `make migrate` | Re-run the one-shot migration and queue declaration against the selected Compose project. |
| `make smoke browser-container` | Verify Nginx, health, each Celery lane's database access and the compiled SPA in Chromium. The browser image installs its dependencies from the lockfile. |
| `make browser` | Run Playwright on the host after `npm --prefix frontend exec -- playwright install chromium`. |
| `make spike-runner` | Build the image with isolated experiment dependencies. |
| `npm --prefix frontend run dev` | Serve the Vite client with an API proxy to Nginx on local port 8080. |

## Backend foundation

The standard runtime commands validate configuration at startup. Configuration is read from
`INFRAPULSE_*` environment variables, then matching mounted files under `/run/secrets`.
Keep production credentials in the mounted files. `INFRAPULSE_ENVIRONMENT` identifies
`development` (default), `testing` or `production`. Each environment requires explicitly
injected credentials.

| Process | Required secret variables |
|---|---|
| API (`python -m infrapulse`) | `INFRAPULSE_DB_PASSWORD`, `INFRAPULSE_REDIS_PASSWORD`, `INFRAPULSE_JWT_KEYRING`, `INFRAPULSE_REFRESH_KEY` |
| Celery worker and scheduler supervisor | `INFRAPULSE_DB_PASSWORD`, `INFRAPULSE_BROKER_PASSWORD` |
| Beat, smoke publisher and queue declaration | `INFRAPULSE_BROKER_PASSWORD` |
| Alembic and operator bootstrap | `INFRAPULSE_DB_PASSWORD` for the migration user |

Set `INFRAPULSE_DB_HOST`, `INFRAPULSE_DB_USER`, `INFRAPULSE_BROKER_HOST`,
`INFRAPULSE_BROKER_USER` and `INFRAPULSE_REDIS_HOST` to override Compose service defaults.
The PostgreSQL and Redis hosts accept an optional port. The migration service supplies its own DB role
and mounts the migration password under the DB password filename. `INFRAPULSE_LOG_LEVEL`
defaults to `INFO`. `INFRAPULSE_READINESS_TIMEOUT` defaults to a two-second combined
PostgreSQL/schema/Redis budget. Liveness is independent of these dependencies. Forwarded
headers are ignored by default. For a deployment with a known Nginx address, set
`INFRAPULSE_TRUSTED_PROXY` to that exact peer IP in the API process. The proxy must overwrite
forwarded metadata. Compose pins Nginx to one address on the existing internal ingress network. For concurrent or conflicting local projects, choose a distinct `INFRAPULSE_INGRESS_SUBNET`, an `INFRAPULSE_INGRESS_DYNAMIC_RANGE` within it and an `INFRAPULSE_INGRESS_PROXY_IP` outside the dynamic range.

FastAPI lifespan owns the async engine and Redis client. Inject `database_session` from
`infrapulse.api` for operation-local API sessions. Each Celery prefork child initializes a sync
engine after fork and disposes it at shutdown. Open a fresh session per task or operation.
The operation coordinator explicitly uses `async with session.begin():` or
`with session.begin():` for the complete write unit. Helpers use the supplied session.
SQLAlchemy commits on successful context exit and rolls back on error. Close DB scopes before
external I/O. The initial pools allow up to five connections per API process and one per
Celery child, with no overflow. Size the deployment with all processes in mind. These are
foundation defaults. Settle model timestamps in UTC with PostgreSQL `timestamptz` and use
native UUID columns where the database design specifies them.

`make migrate` runs the one-shot Compose service, including queue declaration. Run
`uv run --locked alembic upgrade head` or `uv run --locked alembic current` only with the
credentials and endpoint of the intended provisioned database. Revisions use the shared
`infrapulse.database.Base.metadata`. Give CHECK constraints explicit local names. Preserve
merged revisions and update the readiness revision when adding a module-owned schema
revision. The current head is `0002_authentication`.

Compose versioned routers through `infrapulse.api.v1`. The existing internal OpenAPI
document at `/openapi.json` describes the Problem Details models. Use `ApplicationError`
with static English details and stable codes for expected failures and declare their
responses using `problem_response`. Validation errors publish eligible field names and
safe codes. Correlate an error's `instance` (`urn:uuid:<id>`) with `request_id` in the
UTC JSON logs. Request IDs are generated by the API. Normal request completion is logged at
INFO and health probe completion at DEBUG. Logging admits known events and typed diagnostic
fields. Keep passwords, database URLs, headers, input values and arbitrary exception text
out of log fields. Nginx continues to route API and health traffic through its existing paths.

Use `make lint typecheck test test-integration`. Integration tests provision a disposable
PostgreSQL 17 container bound to loopback with a unique fixture principal. The fixture verifies
database identity before schema setup and the container is removed after the tests.
For isolated Compose validation, use a unique project name, port and secret directory as
shown above, then run `make config up` and `make migrate smoke browser-container`. Required
CI runs the integration suite and Compose checks on native Linux. See the
[IP-008 evidence](../product/requirements-traceability-matrix.md#ip-008-local-evidence).

## Authentication and session management

Run `make secrets` before rebuilding an existing installation. It only creates missing development credentials. Use the same secret directory and Compose project for upgrades. Run `make up` for a fresh local stack. For an existing Compose installation, stop the stack with `docker compose down` during a maintenance window, then run `make up` to recreate the ingress network and apply migrations. Keep the existing volumes and secret directory. Alembic applies `0002_authentication` after `0001_foundation`. An empty installation can downgrade to `0001_foundation` with writers stopped. The migration refuses downgrade after bootstrap or if any accounts exist.

Create the first Owner from a trusted terminal after the migration completes.

```bash
docker compose run --rm --no-deps migrate python -m infrapulse.auth.bootstrap --email operator@example.com
```

The command prompts for and confirms the password without echo. For automation, pass one password line from a private input stream using `-T` on Compose and `--password-stdin` on the command. Operator access to the migration service authorizes this command. The API database role has read-only access to the bootstrap marker. The initial account, owned workspace and permanent bootstrap marker commit together.

Set `INFRAPULSE_REGISTRATION_ENABLED=true` through operator-managed configuration and apply it to every API replica to allow signup after bootstrap. The default is `false`. Set `INFRAPULSE_PUBLIC_ORIGIN` to the canonical browser origin, with a non-default port if used. Compose defaults to `http://127.0.0.1:8080` or the configured development port. HTTP is allowed for development or testing on loopback. Production requires `INFRAPULSE_ENVIRONMENT=production`, an HTTPS public origin, TLS termination at Nginx and the normal production forwarding and HSTS policy.

Mount distinct API-only files `infrapulse_jwt_keyring` and `infrapulse_refresh_key`. The keyring JSON has an `active` key ID and a `keys` mapping from IDs to base64url strings. Each key uses at least 32 cryptographically random bytes encoded without padding. The refresh digest key is a separate base64url string of at least 32 random bytes. Back up these files separately from the database. For JWT rotation, distribute the new key to all verifiers before activating it, retain the previous key for at least 15 minutes plus five seconds after the last issuance, and then remove it. Refresh digest rotation requires an operator maintenance window. Stop the API replicas, revoke the existing families in PostgreSQL under the migration role with `revoke_reason = 'key_rotation'`, replace the refresh key on every replica and restart. Existing sessions then require sign-in. Restore preserves the bootstrap marker and needs keys matching the supported session state.

| Endpoint | Success |
|---|---|
| GET `/api/v1/auth/registration` | 200 and `{enabled}` |
| POST `/api/v1/auth/register` | 201 and `Account` with `id`, `email` and `created_at`; proceed to sign-in |
| POST `/api/v1/auth/login` | 200 and `Access` with `access_token`, `token_type` and `expires_in`, plus refresh cookie |
| POST `/api/v1/auth/refresh` | 200 and `Access` with a rotated refresh cookie |
| POST `/api/v1/auth/logout` | 204 with session revocation when recognized and cookie removal |

Send all auth POSTs with exact `Origin`, `Content-Type: application/json` and `X-CSRF-Protection: 1`. Send an empty JSON object for refresh and logout. The host-only `infrapulse_refresh` cookie is HttpOnly, SameSite=Strict and scoped to `/api/v1/auth`. HTTPS adds Secure, including on removal. Auth responses use `Cache-Control: no-store`. Keep access credentials in browser memory and send them as Bearer authorization on protected routes.

The API issues HS256 access JWTs with `kid`, installation origin as issuer, `infrapulse-api` audience, account and family IDs, `iat`, `exp` and `jti`. Access expires after 900 seconds, with a five-second allowance for future issue times. Each protected call checks the current account and active family in PostgreSQL. Logout or recognized reuse immediately blocks later authorizations with all JWTs in that family. Already authorized work may finish. Opaque refresh tokens have 256 bits of randomness and PostgreSQL stores HMAC-SHA-256 digests and generation evidence. Each issuance expires seven days later. The family has a sliding renewal window with no separate absolute deadline in this policy. Competing refreshes serialize under the family row lock. Replaying a recognized unexpired predecessor, including after a lost response, revokes that family. Re-authenticate after reuse. Spending evidence is kept for future retention maintenance.

Auth transactions use transaction-local PostgreSQL limits of 650 ms per lock wait and 950 ms per statement. A 1.25 s application deadline covers checkout through commit. Login and enabled registration use at most two transactions, leaving 2.5 s of the Nginx 5 s read timeout for Redis (2 s by default), hashing and other work. Under overload the edge may time out first. An ambiguous commit can still have taken effect. Never automatically replay login or refresh.

Nginx enforces the 16 KiB auth body limit with a 413 Problem Details response. It maps local 502 and 504 failures to 503 `dependency_unavailable` and passes API problems through. Edge errors include no-store, CSP and nosniff. The internal logout limiter also returns Retry-After on 429.

Email validation uses local syntax checks, trims surrounding whitespace, case-folds and normalizes international domains to ASCII. Provider alias characters are preserved. Registration and bootstrap accept 12–128 password characters. Argon2id uses 64 MiB, two passes and one lane per hash, with at most two hashes running simultaneously per API process outside the event loop. This allows about 128 MiB of concurrent Argon2 allocation per process and minimizes lane contention. A 20-iteration sequential sample on the local macOS arm64 host measured median hash/verify times of 52.5/52.6 ms and p95 of 58.7/56.6 ms. These preliminary measurements do not establish production performance. The [owner approved the settings](../project/decision-register.md#ip-009-owner-decisions) and assigned [Argon2id Reference Host Verification](../project/roadmap.md#stage-07-argon2id) to Stage 07. Reference Linux measurements and replica budget verification remain open.

[Security Design](../architecture/security-design.md#rate-limiting-and-secrets) defines the Redis token bucket rates and bursts. IPv4 uses the mapped or native address; IPv6 uses a /64 to group temporary addresses on one subnet while preserving independence across subnets. Redis outages produce bounded 503 errors. Nginx forwards logout to an internal fallback only when the trusted API cannot reach Redis. This fallback uses a separate Nginx per-address limit of one request per second with five excess requests permitted, then the same PostgreSQL revocation. Forwarding and fallback headers are overwritten at Nginx and trusted only for its configured peer address.

For verification, run `uv run --locked pytest backend/tests/test_auth_security.py` and `make test-integration`. On a fresh disposable Compose project with signup explicitly enabled, run `uv run --locked python scripts/auth_smoke.py --project <project> --origin <loopback-origin>`. This smoke initializes the project, creates synthetic accounts and stops and restarts its Redis container. Add `--upstream-outage` to pause, resume, stop and restart the disposable API and verify both proxy failure paths. For an isolated HTTPS binding, pass its trusted test CA via `--ca`. The protected-user dependency is exercised through a test-only route. Browser sign-in and cross-tab coordination, representative NAT traffic, and production TLS and deployment verification belong to subsequent stages.

## CI

[GitHub Actions](../../.github/workflows/ci.yml) runs on pull requests and pushes to main with read-only repository permissions and SHA-pinned actions. The backend and frontend jobs verify locked installations, lint, types and tests. Integration validates Compose, builds and starts the stack, runs migrations, checks browser and broker integration and runs the disposable PostgreSQL, RabbitMQ, HTTPX and execution-guard experiments. The Linux egress job runs the synthetic host-routing harness twice in fresh private namespaces. The separate Linux Compose topology job exercises the approved bridge layout and prefork worker with controlled targets. All five jobs passed in the [approved CI run](technical-spikes.md#approved-ci-evidence). The owner verified [main branch protection](workflow.md#main-branch-protection).

## Troubleshooting

| Symptom | Check |
|---|---|
| Docker SDK cannot find Docker Desktop | Set `DOCKER_HOST="$(docker context inspect desktop-linux --format '{{.Endpoints.docker.Host}}')"` for the Testcontainers command. |
| Buildx cannot write its activity file in a restricted shell | Point `BUILDX_CONFIG` at a writable workspace directory. uv, npm and Playwright caches can likewise use workspace-local directories. |
| Nginx responds but readiness is 503 | Check `docker compose ps -a` and the migration status. Verify PostgreSQL and Redis before restarting the API. Inspect individual service logs with care because infrastructure images have their own log configuration. |
| New database roles are missing | Confirm the selected volume was initialized with the current project and matching secret files. Use a fresh project name to verify empty-volume initialization. |
| Chromium launch fails due to host permissions | Use `make browser-container` with the running Compose project. It reaches Nginx through the private ingress bridge. |
| Compose cannot allocate the local port | Choose an unused `INFRAPULSE_PORT` and set `INFRAPULSE_BASE_URL` for the host smoke check. |
