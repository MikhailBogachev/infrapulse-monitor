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

IP-009 is **COMPLETED AND MERGED**. See [PR #10, Owner Approval and mandatory CI evidence](../project/decision-register.md#ip-009-owner-decisions).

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

For verification, run `uv run --locked pytest backend/tests/test_auth_security.py` and `make test-integration`. On a fresh disposable Compose project with signup explicitly enabled, run `uv run --locked python scripts/auth_smoke.py --project <project> --origin <loopback-origin>`. This smoke initializes the project, creates synthetic accounts and stops and restarts its Redis container. Add `--upstream-outage` to pause, resume, stop and restart the disposable API and verify both proxy failure paths. For an isolated HTTPS binding, pass its trusted test CA via `--ca`. The smoke also exercises the live protected account and workspace routes. Browser sign-in and cross-tab coordination, representative NAT traffic, and production TLS and deployment verification belong to subsequent stages.

## Users and workspaces

The [account and workspace API](../architecture/api-design.md#endpoint-inventory) rechecks the active IP-009 account and session family for each request and consumes one protected rate-limit admission. Auth and workspace operations own sequential, bounded PostgreSQL transactions. The workspace Owner scope comes from the authenticated account. Queries include the owner predicate in SQL, including the rename lock and update. Future child-resource queries can correlate their workspace ID to the same owner scope. The workspace PATCH accepts only `name`. It returns after commit and serializes concurrent renames with a row lock. Repeating the current name preserves both timestamps. Conflicting rename values take effect in lock order. If a response is lost, read the current workspace before deciding whether to repeat an update.

Provision a separate API-only secret file `infrapulse_cursor_key` via `make secrets` before rebuilding. Use at least 32 cryptographically random bytes encoded as unpadded base64url and a common value across API replicas. Keep it separate from JWT, refresh and other service secrets. Preserve it securely across a restart to preserve the remaining lifetime of issued cursors. To rotate it, replace it on all replicas in a coordinated restart. Previously issued cursors then return `400 invalid_cursor` and clients restart from page one. Rotation leaves session credentials valid. The 15-minute TTL starts at the initial list request. Continuations remain valid for the original TTL and reauthorize on each page. The first-page timestamp bounds new records and PostgreSQL supplies current data within that bound.

Apply `0003_workspace_access` through the usual migrator with `make migrate` before serving IP-010 API traffic. `make up` applies pending migrations as part of the development startup. The revision adds column SELECT privileges for workspace projection and ownership predicates, and UPDATE for `name` and `updated_at`. The existing INSERT privilege supports account bootstrap and signup. The runtime role has no workspace DELETE, ownership/ID/creation time UPDATE or DDL rights. The owner FK and `(owner_user_id, id)` index are preserved. For rollback, stop new API writers and use a compatible pre-IP-010 API image with `alembic downgrade 0002_authentication` in the migration service. This revokes the added grants and preserves account, workspace and session data.

Run the backend and migration tests with `uv run --locked pytest`. For runtime verification, use a fresh disposable project with a distinct `COMPOSE_PROJECT_NAME`, `INFRAPULSE_SECRETS_DIR`, available `INFRAPULSE_PORT`, non-overlapping `INFRAPULSE_INGRESS_SUBNET` and matching `INFRAPULSE_INGRESS_DYNAMIC_RANGE` and `INFRAPULSE_INGRESS_PROXY_IP`. Set `INFRAPULSE_REGISTRATION_ENABLED=true` on this fixture. Set `INFRAPULSE_BASE_URL` to its loopback origin for the infrastructure smoke.

```bash
make config up migrate smoke browser-container
docker compose exec -T nginx nginx -t
docker compose run --rm --no-deps -T migrate alembic heads
docker compose run --rm --no-deps -T migrate alembic check
uv run --locked python scripts/auth_smoke.py --project "$COMPOSE_PROJECT_NAME" \
  --origin "$INFRAPULSE_BASE_URL" --upstream-outage
```

This smoke bootstraps the installation, registers a second account, tests both owners through Nginx, refreshes the session and checks post-logout refusal. Stop and remove only the volumes and services labeled for the disposable project after verification. Later tasks verify child resources and operational workflows. Stage 06 covers the product UI.

## Monitor management

Start the local development stack with `make up`, or apply pending migrations to an existing development stack with `make migrate` before serving the new API. The migration head is `0004_monitor_management`. It preserves existing identity and workspace data and requires the standard API cursor secret. The runtime role can read monitors, create configurations, update lifecycle fields and write cadence epochs. Ownership, identity, creation date, tombstoning and deletion are outside runtime write grants. The downgrade is supported only with an empty monitor table.

Use the [Bearer-protected monitor routes](../architecture/api-design.md#endpoint-inventory). Submit effective configuration changes with the current `expected_configuration_version` and reload after `409 stale_configuration`. A successful save means the URL passed syntax and deterministic checks under the default policy, with ports 80 and 443 and public IP literals. Runtime DNS validation, operator policy and connection admission belong to IP-013.

| Operation | State | Configuration version, streaks and schedule |
|---|---|---|
| Create | PENDING | Version 1, zero streaks, active epoch with first due within one interval. |
| Effective ordinary edit | Retain state | Advance version and clear both streaks. Interval edits open a new epoch. |
| Effective URL edit while active | PENDING | Advance version and clear both streaks. Keep cadence unless the interval changes. |
| Effective URL edit while paused | PAUSED | Advance version and clear both streaks. Next due remains null. |
| Pause from active | PAUSED | Clear streaks, close the active epoch and open a paused epoch with null next due. |
| Resume from paused | PENDING | Clear streaks and open an active epoch with first due within one interval. |
| Repeated pause/resume or same-value edit | Retain state | Preserve the returned row, including version and timestamps. |

First due times are distributed across the interval by monitor UUID. The API records cadence metadata. IP-015 implements dispatch and manual execution with the [production settlement gate](#scheduler-and-check-execution). Incident updates on URL changes belong to IP-016. Full DELETE is delivered by IP-019.

Run `make lint typecheck test test-integration` locally. The [disposable Compose procedure](#users-and-workspaces) runs the same smoke script through Nginx and now includes monitor validation, ownership, paging, versioning and lifecycle.

## Native Linux check egress

IP-013 supplies the [production Compose overlay](../../infra/egress.compose.yaml), [operator policy example](../../infra/egress-policy.example.json) and a host provisioning command. The sample resolver is a synthetic address. For a deployment, use an operator-controlled numeric resolver and include all host, management and control-plane networks in `protected`. Keep the DB and broker peers synchronized with the Compose addresses. Private targets default to denied. Use `internal` for explicitly allowed RFC 1918 or ULA CIDRs and `extra_ports` for operator-approved TCP ports in addition to 80 and 443. Protected and special-use destinations take precedence. The API reads this same file at startup for deterministic save-time checks.

Use rootful native Linux Docker Engine, current Docker Compose with merge reset support, nftables, iproute2 and Python 3.13. Reserve the worker's addresses outside Docker's dynamic IPAM range. Provide a dedicated dual-stack Linux egress bridge with the configured gateways and source routing/NAT as appropriate for the host. For the sample edge addressing, provision the dedicated Docker bridge on the disposable reference host:

```bash
docker network create --driver bridge --ipv6 \
  --opt com.docker.network.bridge.name=ip013-edge \
  --subnet=10.213.71.0/24 --gateway=10.213.71.1 --ip-range=10.213.71.128/25 \
  --subnet=fd42:213:71::/64 --gateway=fd42:213:71::1 --ip-range=fd42:213:71::8000/113 \
  infrapulse-check-edge
```

Set `INFRAPULSE_EGRESS_POLICY` to an absolute, operator-owned path that is readable by the runtime container. Prepare the [host exit proof directory](#worker-execution-guard) before creating the check worker. Prepare the secrets and build the images before starting the deployment services. Start the check worker separately so the host can provision it within its startup window.

```bash
export INFRAPULSE_EGRESS_POLICY=/etc/infrapulse/check-egress.json
dc=(docker compose -f compose.yaml -f infra/egress.compose.yaml)
"${dc[@]}" up -d --wait nginx scheduler worker-notifications
"${dc[@]}" up -d --no-deps worker-checks
worker_id=$("${dc[@]}" ps -q worker-checks)
sudo env PYTHONPATH="$PWD/backend/src" "$PWD/.venv/bin/python" \
  -m infrapulse.egress.linux --container "$worker_id" --policy "$INFRAPULSE_EGRESS_POLICY"
"${dc[@]}" ps worker-checks
```

The check worker starts with `network_mode: none` and exits after 30 seconds if the host cannot grant admission. The host installs default-deny input/output rules in the worker namespace, plus host input and post-DNAT forwarding controls, before adding either veth. It verifies both live rulesets and the mounted policy before publishing the receipt. The worker verifies the receipt against its current namespace and policy bytes in root-owned tmpfs. The production overlay uses numeric DB and broker addresses. Host policy permits their configured IPv4/IPv6 peers on TCP 5432 and 5672, the selected resolver on TCP/UDP 53, IPv6 neighbor discovery and eligible target traffic. The namespace blocks loopback access, including the Docker stub resolver. The host forwarding hook denies DNAT on worker flows.

For changes, capture the old generation, drain and stop the check worker, and attest exit as described in the [worker guard procedure](#worker-execution-guard). Confirm its attachments have disappeared, update the versioned policy and recreate the API and check worker. If provisioning fails, inspect the reported Linux or Docker error, remove the stopped check worker container and repeat on a fresh instance. Keep the affected workload stopped during firewall or route changes. Firewall administration is trusted and the admission receipt attests the startup check. Product checks depend on IP-016 settlement.

Run `make test-secure-transport` after `make spike-runner` for fixture-local HTTP(S) evidence. Run `sudo make test-linux-egress` on a disposable native Linux runner with the fixture image preloaded. This target enters fresh mount and network namespaces and runs production provisioning against controlled peers. [IP-013 evidence](../product/requirements-traceability-matrix.md#ip-013-implementation-evidence) links the accepted native run.

## Transactional outbox

IP-012 adds Alembic revision `0005_transactional_outbox` and the internal
`infrapulse.messaging` module. Use the existing `make migrate` command for a supported
installation upgrade. Use `make test-outbox-compose` for the fault scenarios. The test
target provisions a fresh project, two loopback-only random ports, generated credentials
and disposable PostgreSQL and RabbitMQ volumes. It removes those resources on exit.
The default stack still runs the Stage 04 smoke tasks. The future business modules own
producer transactions, worker tasks and control tick registration.

An operation calls `enqueue(session, WorkRef(...))` in the same transaction as the
authoritative write. Async callers can use `AsyncSession.run_sync` on that session.
Consumers decode the v1 envelope, reread and lock the authoritative scoped row, and
commit the effect and durable disposition before acknowledging. Deduplicate by the
logical job identity across all wakeup generations. Validate the business state on
every delivery. Reject invalid envelopes without requeue and treat a missing or
settled authoritative row as a no-op. Delivery is at least once with idempotent effects.

| Configuration | Initial value | Purpose |
|---|---:|---|
| `INFRAPULSE_OUTBOX_BATCH_SIZE` | 8 | Bound the number of rows handled by one publication or expiry recovery pass. |
| `INFRAPULSE_OUTBOX_CLAIM_TTL_SECONDS` | 90 | Leave room for a single broker publication and its DB settlement while bounding recovery delay. A business deadline can shorten the claim. |
| `INFRAPULSE_OUTBOX_RECONCILIATION_AGE_SECONDS` | 30 | Allow ordinary delivery and settlement to progress before inspecting a confirmed but still eligible job. |

These are initial tuning values. Measure queue latency, pool occupancy and control
pass time on the reference host before adjusting them or making throughput claims.
The publisher uses a fresh confirmed AMQP channel for one persistent message. Connect,
socket read/write and confirm timeouts are initially two seconds. Mandatory returns
and missing confirms leave work retryable. The approved automated maximum is five
for each logical job, with 1, 2, 4 and 8 second retry delays and ±20% jitter. Each pass
handles rows due when it starts. The relay claims one row at a time with
`FOR UPDATE SKIP LOCKED` and commits the attempt before calling the broker. A relay
interruption leaves the remaining rows available to another pass, and recovery
preserves the attempt already spent.

| State | Transitions |
|---|---|
| `pending` | Claim when due and spend an attempt, expire if the deadline elapsed, or quarantine if the budget is exhausted. |
| `claimed` | Publish after positive confirm and successful routing. On failure or expiry, return to pending with backoff, expire at the deadline, or quarantine on exhaustion. Require the current claim token and generation for settlement. |
| `published` | Keep as diagnostic evidence. Reconciliation may stage a new generation if the minimum age elapsed and authoritative work remains eligible. |
| `quarantined` | Keep the failure code and counters for review. Allow one explicitly authorized publication on the same row. |
| `expired` | Stop publication at the deadline. The owner of the business record handles its separate disposition. |
| `superseded` | A durable business retry has advanced the generation before the older publication settled. The old claim can no longer settle. |

A broker redelivery uses the original message and does not debit PostgreSQL's publication
budget. The existing durable quorum queues use a delivery limit of three and durable DLQs
with RabbitMQ's default at-most-once dead-letter transfer. DLQ routing can fail independently
of work routing. The authoritative job and outbox support reconciliation when the DLQ is
unavailable.

For publication diagnostics, use a trusted DB session to inspect pending, claimed and
quarantined rows and their safe disposition codes. Set the psql variable
`workspace_id` to the workspace UUID before running the query.

```sql
SELECT o.id, o.kind, o.generation, o.attempt_count, o.failure_code, o.disposition_at,
       b.automated_attempts, b.total_attempts
FROM outbox AS o JOIN outbox_budget AS b USING (workspace_id, kind, reference_id)
WHERE o.workspace_id = :'workspace_id'::uuid AND o.state = 'quarantined'
ORDER BY o.disposition_at DESC
LIMIT 100;
```

For operator replay, first inspect the failure or dead letter and repair any routing
or dependency issue. In a trusted transaction, call `operator_replay` with the matching
envelope and the attempt count observed during review. Pass `from_dlq=True` only for
an inspected dead letter. The eligibility callback must lock and verify the authoritative
job in that transaction, including kind, tenant, deadline and current disposition.
The action stages the same outbox UUID and generation for one additional attempt and
preserves the automated and lifetime counters. Reconcile a dead letter with the DB
before acknowledging the inspected envelope. The implementation and evidence use a
synthetic consumer on the existing control lane.

## CI

[GitHub Actions](../../.github/workflows/ci.yml) runs on pull requests and pushes to main with read-only repository permissions and SHA-pinned actions. The backend and frontend jobs verify locked installations, lint, types and tests. Integration validates Compose, builds and starts the stack, runs migrations, checks browser and broker integration, runs the IP-012 outbox fault suite and runs the disposable PostgreSQL, RabbitMQ, HTTPX and execution-guard experiments. The Linux egress job runs the synthetic host-routing harness twice in fresh private namespaces. The separate Linux Compose topology job exercises the approved bridge layout and prefork worker with controlled targets. All five jobs passed in the [approved CI run](technical-spikes.md#approved-ci-evidence). The owner verified [main branch protection](workflow.md#main-branch-protection).

## Troubleshooting

| Symptom | Check |
|---|---|
| Docker SDK cannot find Docker Desktop | Set `DOCKER_HOST="$(docker context inspect desktop-linux --format '{{.Endpoints.docker.Host}}')"` for the Testcontainers command. |
| Buildx cannot write its activity file in a restricted shell | Point `BUILDX_CONFIG` at a writable workspace directory. uv, npm and Playwright caches can likewise use workspace-local directories. |
| Nginx responds but readiness is 503 | Check `docker compose ps -a` and the migration status. Verify PostgreSQL and Redis before restarting the API. Inspect individual service logs with care because infrastructure images have their own log configuration. |
| New database roles are missing | Confirm the selected volume was initialized with the current project and matching secret files. Use a fresh project name to verify empty-volume initialization. |
| Chromium launch fails due to host permissions | Use `make browser-container` with the running Compose project. It reaches Nginx through the private ingress bridge. |
| Compose cannot allocate the local port | Choose an unused `INFRAPULSE_PORT` and set `INFRAPULSE_BASE_URL` for the host smoke check. |

## Worker execution guard

Use the same Compose project and local `execution-locks` volume for the API, check worker and replacement. The API and check worker run as UID 10001 and open the same per-monitor files under `/locks`. Reclaim lock files only offline after verifying that all participants have stopped. The check worker opens its own descriptors after prefork. Maintain the Linux admission procedure above for each generation.

Create a root-owned attestation directory on the Linux host and keep its bind mount read-only in the worker. The default is `/var/lib/infrapulse/guard-exits`. Set `INFRAPULSE_GUARD_PROOFS` to override the host path.

```bash
sudo install -d -o root -g root -m 0755 /var/lib/infrapulse/guard-exits
worker_id=$("${dc[@]}" ps -q worker-checks)
sudo env PYTHONPATH="$PWD/backend/src" python3 -m infrapulse.execution.host_exit capture "$worker_id"
"${dc[@]}" stop worker-checks
sudo env PYTHONPATH="$PWD/backend/src" python3 -m infrapulse.execution.host_exit attest "$worker_id"
```

Run capture while the original container is present and running. Run attest before removing the stopped container. For a custom directory pass the same `--proof-dir` to both commands before the operation. Capture binds the generation to the full Docker ID, private PID namespace, host boot, namespace-init birth and observed process incarnations. Attest requires Docker exit for that exact start, an empty or removed cgroup v2 subtree and disappearance of the recorded incarnations. Same-generation recovery observes the recorded child's PID and birth through procfs and waits through the zombie state. A missing, stale or mismatched proof, changed lock inode or unsupported host boot leaves the old claim fenced. Preserve the old container and capture record until attestation succeeds. The operator can inspect `execution_claim.lease_until` and the recorded owner for unresolved work.

### Verification commands

`make test-execution-guard` exercises the disposable Compose fixture and its private TLS target. On a disposable native Linux runner with rootful Docker Engine, Compose, cgroup v2 and OpenSSL, run:

```bash
mkdir -p spike-logs
set -o pipefail
sudo make test-linux-execution-guard 2>&1 | tee spike-logs/ip014-ip015-execution.log
```

The native run verifies host exit refusal while the original generation lives, absent and mismatched proofs, successful host attestation, identical lock device/inode pairs across containers, peer-observed close before successor accept and stale-result rejection. The required `linux-compose-topology` job publishes the log in the `linux-compose-topology` artifact. The required `linux-egress-fixture` job independently retains production IP-013 admission, filtering and worker replacement coverage. Docker Desktop runs provide local fixture evidence.


## Scheduler and check execution

Start the usual Compose stack with `make up`. The scheduler runs one Beat with a
shared lock and supervises the existing two-child control worker. Compose restarts
the scheduler if either process exits unexpectedly. The one-second wakeups expire
after two seconds. PostgreSQL retains the schedule cursor, reservations and outbox
state between ticks. Control handles bounded dispatch, queued reconciliation and
relay work. Guarded recovery runs in the check pool and uses the same lock and
owner proof as execution.

An eligible `POST /api/v1/monitors/{id}/checks` returns 503 in the standard IP-015
runtime, and product dispatch remains disabled until IP-016 supplies its atomic
settlement coordinator. The controlled settlement in the verification fixture is
loaded using a separate test worker command. The progress route remains scoped and
returns null for the retained result until IP-016 provides history. The production
coordinator will receive the captured check inside the guard's settlement transaction.
It must validate the current monitor lifecycle, retain eligible stale observations and
refuse history writes for a tombstoned monitor.

Run `make test-integration` for PostgreSQL, API and migration evidence. Run
`make test-outbox-compose` for the broker-backed relay regressions and
`make test-execution-guard` for the isolated TLS, worker loss, settlement loss and
supervisor scenarios. Use the same [native Linux guard command](#verification-commands)
for the remaining host generation and egress gates. The combined CI evidence is
recorded in `spike-logs/ip014-ip015-execution.log` in the `linux-compose-topology`
artifact. The independent IP-013 regression remains in the `linux-egress-spike`
artifact in `spike-logs/ip013-linux-egress.log`.
