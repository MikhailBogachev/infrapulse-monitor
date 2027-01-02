# Backend Development Plan

## Purpose and status

| Field | Status |
|---|---|
| Project and release | InfraPulse · v0.1.0 MVP |
| Stage 00–04 | COMPLETED AND APPROVED |
| IP-007 | COMPLETED AND MERGED |
| Backend Development Plan and BP-001–BP-010 | APPROVED · 2026-11-30 |
| Stage 05 and M3 — Monitoring Business Core | IN PROGRESS |
| M2 — Secure Monitoring Foundation | COMPLETED |
| M1 — Application Foundation | COMPLETED |
| IP-008-P0 | COMPLETED AND MERGED |
| IP-008 | COMPLETED AND MERGED · PR #9 |
| IP-009 | COMPLETED AND MERGED · PR #10 |
| IP-010 | COMPLETED AND MERGED in PR #11. [Mandatory CI run 49795297186](https://github.com/MikhailBogachev/infrapulse-monitor/actions/runs/49795297186) passed 5/5 jobs. |
| IP-011 | COMPLETED AND MERGED in PR #12. [Closure evidence](../project/decision-register.md#ip-011-closure). |
| IP-012 | COMPLETED AND MERGED in PR #13. [Closure evidence](../project/decision-register.md#ip-012-closure). |
| IP-013 | COMPLETED AND MERGED in PR #14 |
| IP-014 | COMPLETED AND MERGED in PR #15. [Closure evidence](../project/decision-register.md#ip-014-closure). |
| IP-015 | IN PROGRESS |
| IP-016–IP-020 | PENDING |
| Stage 06–09 | PENDING |

This plan defines the order, acceptance and evidence for Stage 05. The [PRD](../product/prd.md), [SRS](../product/srs.md), [business rules](../product/business-rules.md), [acceptance criteria](../product/acceptance-criteria.md), [backlog](../product/product-backlog.md) and [system design](../architecture/system-architecture.md) govern the implementation. See [Stage 04 setup](setup.md), the [six accepted experiments](technical-spikes.md) and [IP-007 Final Owner Acceptance](../project/decision-register.md#ip-007-verification) for the verified starting point.

## Approved owner decisions

The [decision register](../project/decision-register.md#approved-stage-05-planning-decisions) records the 2026-11-30 approval.

| ID | Application in Stage 05 |
|---|---|
| BP-001 | Complete the 13 tasks below. Outbox, secure transport and egress, execution guard and retention each have their own task. |
| BP-002 | Require verified secure transport, production egress and execution guard before requests to user targets. Keep execution disabled or restricted to controlled fixtures until the business path is ready. |
| BP-003 | Add schema and Alembic revisions incrementally with the owning module. IP-008 extends the foundation. Existing merged revisions are preserved unless a separately justified change is approved. |
| BP-004 | IP-016 commits the observation, state, incident and corresponding outbox event in one transaction. |
| BP-005 | Add unit, integration, concurrency, security and regression tests with their respective changes. |
| BP-006 | Apply the common Task Definition of Done alongside each task's acceptance criteria. |
| BP-007 | Close the stage once backend MVP requirements, integrated evidence, required CI and Owner Approval are complete. |
| BP-008 | Use native Linux for egress, worker lifecycle and isolation evidence. Develop locally on macOS with Docker Desktop and retain mandatory GitHub Actions gates. Access to a separate Linux VM or VPS is unconfirmed. |
| BP-009 | Use one primary implementation prompt per task. Codex implements, tests and fixes in-scope defects in the same session. Additional iterations address material findings, blockers or decisions needing approval. |
| BP-010 | Document and reconcile the approved plan before IP-008 implementation. |

## Stage 05 objectives

Deliver the backend of the MVP on the Stage 04 foundation, keep each merged slice safe and testable, and supply OpenAPI and integrated evidence for the approved frontend journeys. A later stage validates browser behavior, representative load, production operations and release acceptance.

## Backend MVP scope

- Operator bootstrap, configurable signup, email/password authentication, rotating refresh sessions, read-only self profile and Owner-scoped workspace management.
- HTTP/HTTPS monitors with GET and HEAD, scheduled and manual checks, pause/resume, versioned configuration and deletion; partitioned history, monitor state and incidents.
- Telegram for eligible incident transitions, dashboard and single-monitor uptime and latency, retention and authorized removal.
- Workspace isolation, SSRF protection, production egress, execution exclusion, reliable asynchronous processing, rate limiting, secret protection and operational diagnostics.

The [feature catalog](../product/prd.md#feature-catalog) controls release assignments. Beta includes TCP, SSL expiry, HTTP keyword and JSON assertion checks, advanced RBAC and invitations, email and webhooks, public status pages, API keys, maintenance windows, SSE and expanded multi-monitor analytics. Prometheus/Grafana, interactive public demo and other release features remain at their catalogued release. Editable account settings remain subject to separate approval under [Q-01](../product/prd.md#q-01). The approved backend workspace settings mutation is workspace rename, and authorized workspace destruction is an offline operator procedure.

## Architecture constraints

Use the [approved AD-001–AD-016](../project/decision-register.md#approved-stage-02-architecture-decisions) and their [task mapping](../product/requirements-traceability-matrix.md#stage-05-architecture-and-ui-planning-index).

- [ADR-001](../architecture/adr/adr-001-modular-runtime.md) retains one modular monolith and shared backend codebase. FastAPI runs asynchronously with per-operation async SQLAlchemy sessions. Celery prefork children create their sync DB and I/O resources after fork. Transaction coordinators own settlement and rollback. Services release sessions before external calls.
- [ADR-002](../architecture/adr/adr-002-postgresql-history.md) makes PostgreSQL authoritative, with scoped constraints, canonical execution identity and UTC history partitions. Redis supplies ephemeral rate counters.
- [ADR-003](../architecture/adr/adr-003-background-processing.md) requires transactional outbox, RabbitMQ at-least-once delivery, positive confirms and mandatory routing, bounded recovery and idempotent business effects. Check and notification queues are independent.
- [ADR-004](../architecture/adr/adr-004-http-identity-and-spa.md) defines versioned same-origin REST/OpenAPI, RFC 9457, JWT access, rotating sessions and current workspace authorization.
- [ADR-005](../architecture/adr/adr-005-outbound-and-deployment.md) requires verified HTTPX transport, host-managed dual-stack egress on production Linux Docker Engine/Compose, one check-worker container with prefork children and the AD-014 guard. AD-016 uses a single scheduler service supervising separate Beat and control worker processes. The [deployment design](../architecture/deployment-design.md) governs production topology and service privileges.

The baseline already includes typed settings, async/sync session factories, health probes, sanitized JSON logging, Alembic 0001, Beat/control supervision, check/notification smoke lanes, and isolated API and PostgreSQL tests. The default Compose stack runs those lanes on its internal network. Reuse this foundation as described in the [setup guide](setup.md).

Use the dependency and image versions pinned by IP-007 in [pyproject.toml](../../pyproject.toml), [uv.lock](../../uv.lock) and [Compose](../../compose.yaml). The baseline uses Python 3.13.12, PostgreSQL 17.9, RabbitMQ 4.2.5, Celery 5.6.3 and HTTPX 0.28.1. Preserve required [GitHub Actions](../../.github/workflows/ci.yml) checks and the existing stack. The plan introduces no microservices, Kubernetes, CQRS, Event Sourcing or replacement broker.

## Task breakdown

All tasks are mandatory and execute in the order below. The [Stage 05 implementation index](../product/requirements-traceability-matrix.md#stage-05-implementation-index) gives the requirements, decisions and evidence associated with each task. Scope and acceptance below are engineering criteria. Product acceptance uses the linked AC.

| Task | Branch | Approved dependencies |
|---|---|---|
| [IP-008](#ip-008) Backend Foundation & Persistence | `feat/IP-008-backend-foundation` | IP-007, IP-008-P0 |
| [IP-009](#ip-009) Authentication & Session Management | `feat/IP-009-authentication` | IP-008 |
| [IP-010](#ip-010) Users & Workspaces | `feat/IP-010-workspaces` | IP-009 |
| [IP-011](#ip-011) Monitor Management | `feat/IP-011-monitor-management` | IP-010 |
| [IP-012](#ip-012) Transactional Outbox & Messaging | `feat/IP-012-transactional-outbox` | IP-008, IP-011 |
| [IP-013](#ip-013) Secure HTTP Transport & Egress Enforcement | `feat/IP-013-secure-http-transport` | IP-008, IP-011 |
| [IP-014](#ip-014) Worker Execution Guard | `feat/IP-014-execution-guard` | IP-008, IP-011 |
| [IP-015](#ip-015) Scheduler & Check Execution | `feat/IP-015-check-execution` | IP-011, IP-012, IP-013, IP-014 |
| [IP-016](#ip-016) Check Results, Monitor State & Incidents | `feat/IP-016-results-and-incidents` | IP-011, IP-012, IP-015 |
| [IP-017](#ip-017) Notification Engine & Telegram | `feat/IP-017-notifications` | IP-012, IP-013, IP-016 |
| [IP-018](#ip-018) Dashboard & Metrics API | `feat/IP-018-metrics-api` | IP-011, IP-016 |
| [IP-019](#ip-019) Data Retention & Maintenance | `feat/IP-019-data-retention` | IP-012, IP-016, IP-018 |
| [IP-020](#ip-020) Backend Integration & Acceptance | `test/IP-020-backend-acceptance` | IP-008–IP-019 |

## Task-level acceptance criteria

<a id="ip-008"></a>

### IP-008 — Backend Foundation & Persistence

Extend the existing typed settings, secret injection, async/sync factories, transaction boundaries, Alembic conventions, structured logging, health endpoints and test scaffolding. Establish `/api/v1`, OpenAPI/Problem Details, request correlation and shared security foundations for subsequent task entry points.

- Verify startup with valid settings and fail-safe startup with invalid or missing required configuration. Preserve liveness independence and bounded DB/Redis/schema readiness.
- Verify per-operation API and per-child worker resource lifecycle, rollback and cleanup, fresh DB migration, isolated fixtures and stable, sanitized error responses. Check secret redaction with synthetic markers and preserve existing smoke tests and CI.
- Limit schema work to the foundation. Use module-owned migrations for subsequent business entities.

Technical acceptance is **9/9 PASS** for the implementation reviewed in
[PR #9](https://github.com/MikhailBogachev/infrapulse-monitor/pull/9). The
[foundation guide](setup.md#backend-foundation) documents setup. The
[acceptance evidence](../product/requirements-traceability-matrix.md#ip-008-acceptance-evidence)
records all nine criteria, required CI, and the scope of native Linux database lifecycle
verification under [BP-008](../project/decision-register.md#bp-008).
IP-008 received Owner Approval and merged in PR #9.

<a id="ip-009"></a>

### IP-009 — Authentication & Session Management

IP-009 is **COMPLETED AND MERGED** in PR #10. The [owner approved the final implementation and confirmed mandatory CI passed 5/5](../project/decision-register.md#ip-009-owner-decisions). See [approved settings and Stage 07 verification](#ip-009-authentication-settings).

Use the [approved identity and session design](../architecture/security-design.md#identity-and-sessions) for protected local bootstrap, registration policy, Argon2id, JWT, refresh, reuse detection, logout, cookies, CSRF and authentication rate limits. Add only the minimum account, workspace and ownership schema needed for atomic bootstrap and signup.

- Concurrent bootstrap produces one initial Owner and workspace and permanently closes bootstrap after commit. Test rollback, closed-by-default/explicitly enabled signup, DB-enforced normalized email uniqueness and generic credential errors.
- Verify 15-minute access JWTs, seven-day refresh expiry per issuance, rotation, concurrent reuse and logout. Revocation takes effect on subsequent authorization via the current family/user check; work already authorized may finish under its business transaction.
- Verify exact origin, JSON and CSRF header enforcement, host-only HttpOnly and SameSite=Strict cookie with Secure on HTTPS and correct path, no-store responses, bounded rate limits and dependency failures, and redaction of credentials and tokens. Use the existing Redis policy and logout fallback in Security Design.

See the [authentication operator guide](setup.md#authentication-and-session-management) for settings, session behavior and verification, and the [IP-009 evidence](../product/requirements-traceability-matrix.md#ip-009-implementation-evidence) for the applicable requirements and remaining checks. Migration `0002_authentication` extends the foundation. IP-010 uses its protected dependency for live account and workspace routes.

<a id="ip-010"></a>

### IP-010 — Users & Workspaces

The read-only self endpoint and workspace list, detail and rename routes use [the approved API contract](../architecture/api-design.md#endpoint-inventory) and IP-009 ownership. IP-019 owns the offline workspace deletion lifecycle. MVP ownership is immutable. See [workspace operation and migration](setup.md#users-and-workspaces) and the [IP-010 evidence](../product/requirements-traceability-matrix.md#ip-010-implementation-evidence).

- Verify self and allowed workspace access, tenant-scoped reads and mutations, DB constraints, rejection of installation settings through the workspace API, and indistinguishable missing/foreign resources.
- Exercise workspace ID, resource ID and cursor substitution with at least two users and two independent workspaces. Propagate the same tenant scope to later modules and worker jobs.

<a id="ip-011"></a>

### IP-011 — Monitor Management

IP-011 is **COMPLETED AND MERGED** in PR #12. The [closure record](../project/decision-register.md#ip-011-closure) identifies the squash commit, reviewed PR HEAD and mandatory CI run.

Implement scoped creation, listing, detail and edits, save-time deterministic target validation, pause/resume, configuration version, cadence metadata and lifecycle interfaces. Use the [monitor API](../architecture/api-design.md#schemas-and-conventions) and [approved lifecycle](../product/business-rules.md#monitor-lifecycle).

- Validate GET/HEAD with GET default, 30–86,400 s interval with 60 s default, and 1–30 s timeout with 10 s default and timeout at most the interval. Preserve the runtime contract of HTTP 200–299 success, mandatory TLS and disabled redirects. Validate positive representable thresholds with defaults of three failures and two recoveries. Reject unsupported fields and invalid merged edits.
- Create PENDING, pause to PAUSED and resume to PENDING. Verify idempotent repeated actions, optimistic configuration version enforcement, streak reset and PD-016 for a target change while PAUSED. An active checked-address change enters PENDING; ordinary edits retain state. Verify the scoped monitor API. Full deletion is implemented and exposed in IP-019 with atomic history removal.
- IP-014 integrates start exclusion with lifecycle changes; IP-016 completes incident effects and IP-019 completes atomic history removal. Keep execution disabled and verify partial lifecycle behavior against controlled data until all linked product criteria are satisfied.

See [operation and lifecycle](setup.md#monitor-management) and [implementation evidence](../product/requirements-traceability-matrix.md#ip-011-implementation-evidence).

<a id="ip-012"></a>

### IP-012 — Transactional Outbox & Messaging

IP-012 is **COMPLETED AND MERGED** in PR #13. See [closure evidence](../project/decision-register.md#ip-012-closure), [operation and replay](setup.md#transactional-outbox) and [implementation evidence](../product/requirements-traceability-matrix.md#ip-012-implementation-evidence).

Persist an outbox row with the business write and publish durable references through RabbitMQ. Implement claim/recovery and the consumer acknowledgement/idempotency contract per [Backend Design](../architecture/backend-design.md#outbox-and-message-recovery).

- Verify with PostgreSQL and RabbitMQ that rollback leaves no orphan event, broker outage retains durable work, mandatory routing detects returns, and only positive confirm plus successful routing settles a publish. Exercise crash after publish, duplicate delivery, claim expiry and recovery.
- Enforce the approved publication budget, including across recovery generations. Quarantine exhausted publications with diagnostics and controlled replay. Distinguish publisher retry, durable business retry, bounded broker redelivery and DLQ reconciliation. Verify one logical effect on replay with a controlled consumer, then apply that contract to each business consumer.
- Preserve late acknowledgement after durable commit and finite redelivery. Delivery is at least once and logical effects are idempotent.

<a id="ip-013"></a>

### IP-013 — Secure HTTP Transport & Egress Enforcement

IP-013 is **COMPLETED AND MERGED**. See the [closure record](../project/decision-register.md#ip-013-closure), [implementation evidence](../product/requirements-traceability-matrix.md#ip-013-implementation-evidence) and the [Linux operator procedure](setup.md#native-linux-check-egress).

Security-critical. Apply the [approved outbound policy](../architecture/security-design.md#outbound-policy-and-pinned-transport) and [deployment controls](../architecture/deployment-design.md#restricted-egress). Implement strict HTTP(S) URL/port validation, exact A/AAAA resolution and IPv4/IPv6/mapped-address normalization, full answer-set validation, numeric destination pinning, preserved authority and mandatory TLS verification.

- Verify eligible targets and refusal of forbidden or mixed answers, including always-deny over the operator allowlist and controlled changing DNS. Observe the effective destination and Host, SNI and certificate identity paths. Cover timeouts, TLS and IP SAN behavior, ignored proxy environment variables and disabled follow-up paths for redirects, retries, fallback, reconnect and cross-execution pooling.
- On native Linux observe both address families, namespace and host enforcement including post-DNAT, exact service peers and ports, and fail-closed startup/recreation for missing, stale or drifted policy. Monitor target rules and worker infrastructure service exceptions are distinct. Gather connection and network evidence for AC-051 and AC-052. Production code gets separate evidence from the Stage 04 fixtures. The closure record confirms verification of both worker generations. R-02 retains the integrated verification gate.

<a id="ip-014"></a>

### IP-014 — Worker Execution Guard

IP-014 is **COMPLETED AND MERGED** in PR #15. See the [execution guard evidence](../product/requirements-traceability-matrix.md#ip-014-implementation-evidence) and [host recovery procedure](setup.md#worker-execution-guard).

Reliability-critical. Integrate [AD-014](../project/decision-register.md#ad-014), the shared per-monitor start and execution locks, durable lease and execution/configuration identity, prefork child ownership and exact prior-generation termination proof. Use only minimal coordination storage and controlled fixtures.

- Verify scheduled and manual entry points use the same guard, a duplicate or expired lease cannot overlap, and a DB disconnect cannot release OS protection. Race start against pause and verify queued invalidation at the start boundary.
- Verify soft/hard deadlines, full exit or confirmed socket closure before successor execution, stable host lock identity across recreation, and fail-closed handling of unknown prior owners. Capture runtime evidence of no overlapping InfraPulse HTTP/TLS connections. Use IP-013 phase boundaries for integrated proof and the approved lock order. R-03 remains open for product integration evidence.

<a id="ip-015"></a>

### IP-015 — Scheduler & Check Execution

IP-015 is **IN PROGRESS**. See the [implementation evidence](../product/requirements-traceability-matrix.md#ip-015-implementation-evidence) and [operating notes](setup.md#scheduler-and-check-execution).

Extend the Stage 04 supervisor with production Beat/control ticks and dispatch. Use bounded due batches with `FOR UPDATE SKIP LOCKED`, atomic reservation/cursor/outbox writes, execution orchestration and guarded stale recovery. Add the scoped asynchronous manual request and progress contract.

- Verify slot/epoch cadence, queued deadlines and missed/busy dispositions, concurrent dispatcher uniqueness, pause and queued revalidation, and the same guard for scheduled and manual work. Use bounded control passes and verify single Beat ownership, readiness and graceful supervisor recovery. Authorize manual accepts only for active idle monitors, return 409 for busy/paused and 429 for the 30-second limit, then expose progress through the execution resource. Preserve due times and persist accepted timestamps using DB time.
- Verify secure transport and guard use on all permitted executions, healthy target deadlines as TIMEOUT, internal errors as platform faults, and recovery from broker, DB and worker loss. A started probe must not be replayed.
- Pass captured observations to the settlement boundary below. Verify runtime behavior with controlled fixtures while product execution remains disabled by default pending IP-016. Stage 07 measures throughput and delay.

<a id="ip-016"></a>

### IP-016 — Check Results, Monitor State & Incidents

Implement partitioned history, canonical result identity, ordered state/streak processing, scoped incident list/details, transition records and corresponding outbox writes within the settlement/lifecycle transaction. Use the full [incident engine](../architecture/backend-design.md#incident-engine).

- Verify single logical result and at most one open incident per monitor. A qualifying scheduled success moves a new PENDING monitor without a retained incident to UP. Positive integer thresholds default to three failures and two recoveries, with representation validation and saturated counters.
- Qualifying failures and target timeouts advance the failure streak and can open one incident at DOWN. Confirmed recovery closes it at the configured success threshold. Verify replay, out-of-order and stale versions, and exclusion of manual, internal errors and skipped work from state decisions. Save completed manual observations for history.
- Verify pause preserves an open incident, resume enters PENDING with the incident retained, and only qualifying recovery or an authorized lifecycle closure closes it. Test both recovery and renewed DOWN after resume. Checked-address edits close the prior incident as CONFIGURATION_CHANGED and honor PD-016. Deletion closes it as MONITOR_DELETED and preserves incident history. Administrative closures do not trigger a recovery notification.
- Verify atomic rollback across result, monitor, incident and outbox writes and tenant isolation of incident routes. Provide the lifecycle transaction for IP-019 deletion and the in-transaction eligibility point for IP-017 deliveries.

<a id="ip-017"></a>

### IP-017 — Notification Engine & Telegram

Add one Telegram channel per workspace, write-only encrypted credentials, channel and delivery APIs, provider-only egress, delivery reservation, a dedicated queue/worker and bounded recovery. Persist an eligible delivery snapshot in the incident transition transaction; send after a separate committed reservation with current configuration revalidation.

- Verify default Incident Opened/Resolved preferences, disabled channels, destination/version snapshots and preservation of incident processing during outages. Use the approved provider deadline and bounded retry schedule for confirmed non-delivery.
- For AC-045, hold the first controlled provider success while a second handler attempts processing and verify one recipient receipt. Replay after SENT and verify no further send. Test acceptance followed by a crash before SENT, expired reservations and terminal UNKNOWN with no automatic resend. Test confirmed failure and retry exhaustion under AC-046.
- Confirm secret redaction in responses and logs and distinct provider egress verified on Linux. External notification delivery can be indeterminate.

<a id="ip-018"></a>

### IP-018 — Dashboard & Metrics API

Deliver authorized dashboard counts, bounded recent summaries, active incident reads via the scoped incident list, monitor details, history, pagination and per-monitor metrics/freshness. Verify endpoints against the approved screens and optimize scoped queries with relevant plans.

- Use one DB-sourced UTC as-of for 24h/7d/30d with the approved completion-time boundaries. Calculate uptime as successful divided by successful plus failed scheduled observations, including target TIMEOUT in failures. Exclude manual/internal/stale results, skips and pause periods as required. Expose missing slots and known exclusions separately.
- Use successful scheduled observations for average latency and exact nearest-rank percentiles. p95 requires 20 and p99 requires 100 samples. Return null for no data or insufficient samples. Verify status and active incident counts, tied-sort cursors and clipping, and two-workspace isolation. Multi-monitor aggregate metrics remain Beta.

<a id="ip-019"></a>

### IP-019 — Data Retention & Maintenance

Implement future partition creation, physical expiry, ledger/outbox cleanup, authorized monitor history removal and offline workspace cleanup. Add diagnostics and recovery for interrupted or contended maintenance.

- Use six-hour UTC partitions, a 30-day completion-time window and hourly maintenance with bounded lock handling. Verify functional expiry and physical cleanup within the 24-hour lag under the defined conditions, with future coverage, contention fallback, retries and idempotence. Confirm pruning on representative queries. Exercise concurrent readers/writers and interrupted maintenance.
- Complete deletion in the approved lifecycle transaction, tombstoning the monitor, closing any open incident and removing its scoped check history in dependency order. Preserve incident history until authorized offline workspace destruction, with effects drained first. Stage 07 measures full-scale retention and capacity.

<a id="ip-020"></a>

### IP-020 — Backend Integration & Acceptance

Run clean setup and migration, contract and frontend readiness checks, security/reliability integration and documentation synchronization. Reconcile AC evidence and risk status before Owner Approval.

- Run the complete journey on a controlled target and provider. Bootstrap or sign in, create a monitor, observe a successful scheduled check and UP, make the target unavailable, reach the failure threshold and verify DOWN, incident opening and Telegram. Restore the target, reach the recovery threshold and verify UP, incident resolution, recovery notification, history and metrics.
- Cover authentication failure and expiration, tenant isolation, full lifecycle, manual rate/state isolation, broker outage and outbox recovery, DB outage and recovery, worker crash and replacement, duplicate messages, Telegram outage and ambiguous delivery, SSRF and native Linux enforcement, retention and API compatibility.
- Verify all applicable backend MVP requirements and evidence, OpenAPI and screen data readiness, production evidence for R-02/R-03, current documentation and matrix, all five mandatory CI jobs and absence of blocking defects. Obtain Owner Approval for the stage.

## Task dependencies and integration boundaries

| Boundary | Handoff and safe intermediate behavior |
|---|---|
| IP-008 → IP-009 → IP-010 | Reuse the foundation unit of work. Bootstrap/sign-up provision account, workspace and ownership in one transaction; IP-010 consumes those entities for current authorization. |
| IP-011 → IP-013/014 → IP-015 | Establish versioned monitor and lifecycle contracts first. IP-013 supplies the pinned dial/TLS/write phase boundaries that IP-014 uses for runtime proof in the approved order. IP-014 owns any minimal lock/lease coordination fields; IP-015 extends the same execution identity with reservation and scheduling data. Preserve the lifecycle start guard across edits, pause, resume and removal. |
| IP-012 → IP-015/016/017 | Each producer inserts its reference in the owning business transaction. The relay publishes stable IDs with routing/generation and consumers reload authoritative scoped rows. Each module adds its own replay and recovery evidence. |
| IP-015 → IP-016 | IP-015 captures tenant, execution and attempt identity, configuration version, sequence, origin, canonical UTC completion, outcome, monotonic timing and safe diagnostics for a settlement interface. Test with controlled settlement fixtures; do not expose acceptance of user work that cannot settle. IP-016 connects the production coordinator within the guard, revalidates identity, commits the canonical result and state effects, then permits acknowledgement. Enable real checks only when the complete applicable business path and verified production controls are ready. |
| IP-016 → IP-017 | IP-016 writes immutable transitions and their event references. IP-017 adds channel and recipient eligibility snapshot plus unique PENDING delivery in that same transaction when enabled. Historical transitions without an eligible snapshot never send to a subsequently enabled destination. Use IP-013's host-policy foundation with IP-017's fixed-provider lane and test those restrictions independently. |
| IP-011/016/018 → IP-019 | IP-016 establishes result partitions and the shared transition writer. IP-018 uses time-bounded authorized reads. IP-019 completes partition operations and removal with DB/lifecycle serialization. A full DELETE success is exposed only with the approved atomic history and incident behavior; test earlier slices on scoped fixtures with no user check data. |
| IP-009–IP-019 → IP-020 → Stage 06 | Contract checks cover auth/self, workspaces, monitor versions, execution progress, history, metrics, incidents, delivery and safe errors. Stage 06 verifies the browser consumes those APIs, including freshness, refusal and recovery behavior. |

Each prerequisite in the task table precedes its consumer. Fixture and interface handoffs allow an earlier merge without depending on a later runtime implementation. Keep unsupported mutation or outbound paths unavailable until their required guarantees are present. At each merge verify the intended enabled paths and confirm unfinished paths fail safely.

## Requirements traceability

The [Requirements Traceability Matrix](../product/requirements-traceability-matrix.md#stage-05-implementation-index) records primary and supporting tasks, verification owners, methods and evidence status for actual feature, FR, NFR, BR, AC, PD, AD and UI identifiers. Use the [reverse task index](../product/requirements-traceability-matrix.md#stage-05-reverse-task-index) to look up the source IDs for a task. The [stories](../product/user-stories.md), [flows](../product/user-flows.md), [screen specifications](../design/screen-specifications.md), [information architecture](../design/information-architecture.md) and [interaction patterns](../design/interaction-patterns.md) define the related journeys. Retain their existing scopes and product statuses.

Implementations record observed evidence against their linked AC. The Stage 04 setup evidence applies to its foundation and controlled experiments. Production behavior remains planned until verified on the implemented paths. Stage 06 owns visual, browser/session and polling behavior, Stage 07 owns comprehensive QA and measured targets, and Stage 08/09 retain deployment and release evidence.

## Incremental database strategy

Reuse the IP-007 Alembic setup and [0001_foundation](../../backend/migrations/versions/0001_foundation.py). Apply new revisions in sequence under the migration lock with a separate migrator role. Verify clean installation and upgrade from the supported prior schema with data. Add identity/ownership in IP-009/010, monitors in IP-011, outbox in IP-012, minimal coordination and reservation state in IP-014/015, result and incident storage in IP-016, channel and delivery state in IP-017 and maintenance in IP-019. IP-018 can add indexes justified by scoped reads.

Follow the [Database Design](../architecture/database-design.md#result-identity-and-partitioning) for the execution ledger, canonical completion key, scoped composite FK and partition key. Create covered partitions before settlement, without a default partition. Freeze canonical execution completion and result identity together. IP-019 handles ahead creation and cleanup in [retention and authorized removal](../architecture/database-design.md#retention-and-authorized-removal). Incident evidence survives a result expiry or monitor deletion. Keep live and recoverable job references until eligible for removal.

## Testing strategy

| Layer | Planned evidence |
|---|---|
| Unit and regression | Validators, state/threshold rules, metrics and single-operation error paths, plus regressions for discovered defects. |
| PostgreSQL integration | Clean migration and upgrade, rollback, scoped constraints, lock order, concurrent reservations/settlement, canonical result identity, pruning and cleanup. |
| API integration | OpenAPI schemas, authorization, Problem Details, CSRF, expiry/reuse, rate limits, paging, lifecycle and diagnostics. |
| RabbitMQ integration | Confirms and returns, DLQ/late ack, failure windows, idempotent redelivery and recovery against real fixture services. |
| Concurrency and security | Bootstrap and refresh races, ID substitution, duplicate jobs/transitions/sends, transport restrictions, redaction and guarded pause/start. |
| Native Linux runtime | Production code under supported Docker Engine/Compose with dual-stack and post-DNAT observations, host-policy lifecycle, exact process/generation termination and no overlapping owned connections. Use controlled fixtures. |
| Backend end-to-end | IP-020 cross-module scenarios with controlled services and observable state, side effects and recovery. |

Within Stage 05, run applicable tests with each implementation and preserve the IP-007 checks. Use the [repository commands](setup.md#developer-commands), including `make lint typecheck` and `make test test-integration`, plus relevant task-specific fixtures and runtime tests. Required CI jobs are `backend`, `frontend`, `integration`, `linux-compose-topology` and `linux-egress-fixture`. Spike tests remain baseline experiments; verify new production paths directly. Use isolated synthetic data and actual observed test results.

Stage 07 applies the [SRS measurement protocol](../product/srs.md#performance-measurement-protocol) and [Q-11](../product/prd.md#q-11). Baseline is 1,000 monitors at 60 s, API p95 ≤ 200 ms excluding external check time, server errors < 1% and scheduled start delay p95 ≤ 5 s. The reference host is 4 vCPU, 8 GB RAM and SSD with 20 concurrent API users, a five-minute warm-up and 30 minutes of measurement. Use a separate 30-second stress profile. Backend line coverage target is ≥ 80%. Stage 07 verifies 30-day UTC retention and ≤ 24-hour physical cleanup lag under the approved conditions at representative volume, including contention and recovery. Stage 05 supplies functional evidence and diagnostics for these measurements.

## Task definition of done

- **Requirements and scope.** Deliver the task scope, identify applicable requirements/AC and preserve approved product and architecture boundaries.
- **Implementation.** Follow AGENTS.md and the approved architecture, with types, error handling, appropriate migrations and DB constraints, and protection of sensitive data.
- **Testing.** Pass unit and applicable integration tests, cover negative and boundary cases, and add regression tests where needed. Include concurrency, security and runtime evidence where the task requires it.
- **Quality.** Pass Ruff lint and format, mypy and `git diff HEAD --check`. Inspect the diff for temporary files and secrets.
- **Documentation.** Update API and development documentation, matrix evidence and risks or limitations as applicable.
- **Acceptance and delivery.** Complete Owner Review, resolve blockers, pass the required CI jobs, merge the PR with explicit approval and synchronize local main. Give a brief reason for each N/A criterion.

`READY FOR OWNER REVIEW` means implementation and task checks are ready for the owner. `READY TO COMMIT` for implementation tasks follows the owner's review of the final diff. `COMPLETED AND MERGED` requires merge and local main synchronization.

## Stage 05 definition of done

1. All 13 engineering tasks are complete and merged to main.
2. All applicable backend MVP requirements are implemented.
3. The backend conforms to the approved API contract.
4. Authentication and session management are complete.
5. Workspace isolation is verified.
6. Monitor lifecycle and manual checks are complete.
7. Transactional outbox and recovery are verified.
8. Production SSRF protection and egress are verified.
9. Worker Execution Guard has runtime evidence.
10. Scheduler and automatic checks work.
11. History, state engine and incidents are complete.
12. Telegram delivery and failure handling are verified.
13. Dashboard, uptime and latency APIs are ready.
14. Retention is implemented and functionally verified.
15. Backend integration scenarios pass.
16. Applicable AC have traceable evidence.
17. Documentation is current.
18. Blocking security and reliability findings are resolved.
19. All mandatory CI checks pass.
20. The owner approves closure.

## Milestones

| Milestone | Tasks | Outcome |
|---|---|---|
| M1 — Application Foundation | IP-008–IP-010 | Transaction boundaries, identity and tenant access. |
| M2 — Secure Monitoring Foundation | IP-011–IP-014 | Monitor contracts, durable messaging, verified outbound policy and exclusion. |
| M3 — Monitoring Business Core | IP-015–IP-016 | Guarded dispatch and atomic check settlement. |
| M4 — Product Functionality | IP-017–IP-019 | Telegram, dashboard and metrics, and retention. |
| M5 — Backend Acceptance | IP-020 | Integrated evidence and owner decision. |

Use milestone checkpoints to review the task evidence and integration state.

## Risks and limitations

The [Risk Register](../project/risk-register.md) remains authoritative. IP-013 and IP-014 verified production egress and exclusion independently. R-02 and R-03 remain open for integrated evidence in IP-020. The native Linux jobs and Stage 04 fixtures establish a starting point; schedule suitable Linux runtime access before those tasks. A separate host is unconfirmed.

IP-009/010 address identity, secret handling and tenant isolation (R-11, R-14, R-15). IP-012/015/016 address loss, duplicate processing, scheduler delays and duplicate or false incidents (R-03–R-05, R-16). IP-017 handles provider outage and ambiguous delivery (R-07). IP-018/019 address query cost, partition/ledger growth and cleanup (R-06), with Stage 07 load evidence outstanding. Control scope and unnecessary complexity through R-01 and task reviews under R-08. Preserve the documented non-blocking Node.js 20 warning for the pinned `actions/upload-artifact` action as [Stage 04 technical debt](technical-spikes.md#approved-ci-evidence).

## Deferred technical decisions

Use existing decisions for the local operator bootstrap, refresh family locking and reuse, authentication rate defaults, positive integer thresholds, policy drain/version/verification, hourly retention maintenance and page size 50/100. The initial publisher budget is five attempts with jittered delays of 1, 2, 4 and 8 seconds and quarantine on exhaustion. Notification retry uses up to three attempts in ten minutes with 10s then 60s plus jitter and an initial 10s provider deadline. The initial control tick is one second and the manual queue deadline is two minutes. See [Security Design](../architecture/security-design.md), [Backend Design](../architecture/backend-design.md) and [API Design](../architecture/api-design.md).

### IP-009 authentication settings

**Approved implementation.** On [2026-12-13](../project/decision-register.md#ip-009-owner-decisions), the owner approved Argon2id with 65,536 KiB of memory, two passes, one lane and at most two concurrent hashes per API process. The approved IPv6 rate-limit source prefix is /64.

**Deferred verification.** [Stage 07 — Argon2id Reference Host Verification](../project/roadmap.md#stage-07-argon2id) will measure hashing and password verification latency and the per-process memory budget on the reference Linux host. The [local measurements](setup.md#authentication-and-session-management) are preliminary.

### IP-015 initial pass settings

Beat emits a one-second tick for each independent pass. Ticks expire after two seconds.
A dispatch transaction takes at most 32 monitors in due order. Queued reconciliation
and guarded recovery each inspect at most 16 candidates per pass. Guarded recovery
can use up to four of those places for unresolved legacy claims. The scheduler
keeps two control children and the check worker keeps two check children. Dispatch
and queued reconciliation run separately from the existing eight-item relay pass.
Guarded recovery runs in the check pool with a bounded candidate scan that
continues past deferred owners. These limits bound row locks and work per pass
and allow later due monitors to advance without replaying older slots. They are
initial operational settings. Stage 07 measures throughput and scheduling delay.

### Open parameters

| Open parameter | Task | Existing constraint | Owner Approval | Latest decision point |
|---|---|---|---|---|
| Monitor name and URL representation limits | IP-011 | Approved required fields and URL policy; positive threshold representation with no added product bounds | Required if adding a user-visible product restriction beyond the approved contract | Before schema/API validators |
| Relay claim duration, reconciliation age and batch size | IP-012 | Use approved publication budget, deadline, bounded transactions and durable recovery | No for operational tuning | Before recovery tests |
| Header resource and DNS preparation budgets | IP-013 | Header-only probe with no body download, separate bounded DNS preparation and configured target deadline | No within approved phase model | Before transport tests |
| Execution lease, process deadlines and settlement/shutdown margins | IP-014 | Lease never authorizes overlap; hard deadline covers preparation, request and settlement; require exact termination proof | No for tuning within design | Before native Linux lifecycle tests |
| Dispatch and recovery batch/capacity settings | IP-015 | See [initial pass settings](#ip-015-initial-pass-settings) | No for operational tuning | Set before scheduler concurrency tests |
| Cursor expiry duration | IP-010 | 15 minutes from the first workspace page, with no extension on continuation | No for operational tuning | Set in IP-010 |
| Future partition creation horizon | IP-016/019 | Six-hour UTC partitions, no default partition, startup coverage; hourly maintenance and approved expiry | No for operational tuning | Initial coverage before IP-016 settlement, rolling horizon before IP-019 maintenance |

Escalate any change to approved product behavior or architecture to the owner. Later tasks can select implementation details within the recorded constraints.

## Implementation workflow

Use the [development workflow](workflow.md) and AGENTS.md. For each task use one primary prompt with its scope, dependencies, evidence and handoff. Implement and self-validate, fix in-scope defects and report the reviewed diff with walkthrough candidates. The owner selects the learning scope before the Implementation Walkthrough and Owner Review. Proceed to commit, PR and merge only under the approved GitHub Flow and required CI. Resolve material blockers before delivery. The owner controls the start of each task.

## Stage entry and exit criteria

Entry for planning follows completed Stage 04, merged IP-007 and approved BP-001–BP-010. Entry for IP-008 implementation requires the reviewed planning documentation merged, local main synchronized and explicit owner authorization to implement. Start each subsequent task on the approved sequence with its prerequisite contracts and evidence available.

Exit requires the [Stage 05 Definition of Done](#stage-05-definition-of-done). Stage 06 integrates and verifies the production UI, Stage 07 completes comprehensive QA and performance/coverage/retention verification, Stage 08 verifies deployment and recovery operations, and Stage 09 handles release acceptance.
