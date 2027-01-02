# Instructions for coding agents

## Project context
Repository documentation is the primary source of project context. Before work, read the [charter](docs/project/charter.md), [roadmap](docs/project/roadmap.md), [risk register](docs/project/risk-register.md) and [glossary](docs/project/glossary.md). Read applicable approved product specifications and ADRs when present.

- Stage 00 — Project Initialization is COMPLETED AND APPROVED.
- Stage 01 — Product Discovery is COMPLETED AND APPROVED.
- Stage 02 — System Design is COMPLETED AND APPROVED.
- Stage 03 — UI/UX is COMPLETED AND APPROVED.
- Stage 04 — Development Setup is COMPLETED AND APPROVED.
- Stage 05 — Backend and M3 — Monitoring Business Core are IN PROGRESS. M1 — Application Foundation and M2 — Secure Monitoring Foundation are COMPLETED. The [Backend Development Plan](docs/development/backend-development-plan.md) is APPROVED.
- IP-000 — Project Context Initialization is accepted.
- IP-001 — Project Initialization Baseline Corrections is complete and merged.
- IP-002 — Product Discovery Decision Review is approved.
- IP-003 — Product Requirements Documentation is COMPLETED AND MERGED.
- IP-004 — Product Requirements Finalization is COMPLETED AND MERGED.
- IP-005 — System Design and Architecture is COMPLETED AND APPROVED.
- IP-006 — UI/UX Design is COMPLETED AND APPROVED.
- IP-007 — Development Environment Setup is COMPLETED AND MERGED. See [IP-007 Final Owner Acceptance](docs/project/decision-register.md#ip-007-verification).
- IP-008 — Backend Foundation & Persistence is COMPLETED AND MERGED in PR #9.
- IP-009 — Authentication & Session Management is COMPLETED AND MERGED in PR #10. See [IP-009 closure evidence](docs/project/decision-register.md#ip-009-owner-decisions).
- IP-010 — Users & Workspaces is COMPLETED AND MERGED. See [IP-010 closure evidence](docs/project/decision-register.md#ip-010-closure).
- IP-011 — Monitor Management is COMPLETED AND MERGED in PR #12. See [IP-011 closure evidence](docs/project/decision-register.md#ip-011-closure).
- IP-012 — Transactional Outbox & Messaging is COMPLETED AND MERGED in PR #13. See [IP-012 closure evidence](docs/project/decision-register.md#ip-012-closure).
- IP-013 — Secure HTTP Transport & Egress Enforcement is COMPLETED AND MERGED in PR #14. See [IP-013 closure evidence](docs/project/decision-register.md#ip-013-closure).
- IP-014 — Worker Execution Guard is COMPLETED AND MERGED in PR #15. See [IP-014 closure evidence](docs/project/decision-register.md#ip-014-closure).
- IP-015 — Scheduler & Check Execution is IN PROGRESS. The owner controls the start of each subsequent task.

## Product requirements

- Read [approved product decisions PD-001–PD-015](docs/project/decision-register.md#approved-product-decisions) and [approved Q-01–Q-15](docs/project/decision-register.md#ip-004-product-decisions) for Stage 01 scope. Apply [PD-016](docs/project/decision-register.md#pd-016) as the approved IP-005 refinement.
- Use the [PRD](docs/product/prd.md) for scope and catalog, the [SRS](docs/product/srs.md) for normative requirements and the [Acceptance Criteria](docs/product/acceptance-criteria.md) for expected evidence. The product documents form the approved Stage 01 baseline.
- Preserve feature IDs and release assignments. Trace requirements to their sources, verification methods and acceptance criteria in the [Requirements Traceability Matrix](docs/product/requirements-traceability-matrix.md). Link applicable stories, rules, flows and screens. Record exceptions and gaps.
- Use the decision register for approved scope and the PRD for deferred design details. For Stage 02, use the [architecture overview](docs/architecture/system-architecture.md) and [approved architecture decisions](docs/project/decision-register.md#approved-stage-02-architecture-decisions). The owner accepted Stage 02 in IP-005 Final Acceptance.
- For Stage 03, use the [approved UX decisions](docs/project/decision-register.md#approved-stage-03-ux-decisions), [design system](docs/design/design-system.md) and [MVP screen specifications](docs/design/screen-specifications.md).

## Codex CLI
- Use Codex CLI as the current development assistant interface.
- Use the read-only sandbox for analysis tasks and the workspace-write sandbox for approved editing tasks.
- Obtain human approval before expanding task scope and human review before committing or merging changes.
- Never push automatically to remote repositories.

## Lean Development workflow

Follow the approved [development workflow](docs/development/workflow.md#lean-development-workflow) from task preparation through merge and synchronization, including the owner-selected Implementation Walkthrough.

- Deliver one complete outcome per task. In the same session, validate the result and fix in-scope defects. Group small corrections in the original task.
- Revisit accepted areas when evidence points to regression. Use independent review as needed for material architectural, security-sensitive or release-critical changes.
- CRITICAL and material HIGH defects block acceptance. Fix MEDIUM defects within scope and document any that require material expansion. LOW defects and optional improvements do not block acceptance.
- Keep reports compact and evidence-based. Use the repository instructions directly so task prompts can focus on the task. Obtain owner approval for material product and architectural decisions.
- Preserve GitHub Flow, Conventional Commits, required CI, automated tests, security, ADRs and change control. Follow the [development workflow](docs/development/workflow.md).
- Follow the [main branch protection rules](docs/development/workflow.md#main-branch-protection) and obtain manual Owner Approval before merging.

## Working rules
- Follow the current issue, acceptance criteria and approved scope. Ask about contradictions or missing requirements; do not silently invent product behavior.
- Prefer a modular monolith, explicit boundaries, simple solutions and typed Python. Do not introduce dependencies or architectural changes without justification and approval where material.
- Never commit secrets, tokens, real credentials or sensitive logs. Use synthetic fixtures. Do not probe external networks without authorization; test with controlled targets.
- Preserve workspace isolation, bounded retries, idempotency and SSRF defenses. Do not weaken security or tests to make a task pass.
- Inspect existing files before editing; preserve unrelated changes. Keep diffs focused. Do not push, merge, deploy or perform destructive operations without explicit authorization.
- Write code, comments and repository documentation in English. Discuss work with the owner in Russian unless requested otherwise.
- Run relevant checks once tooling exists. Report exact commands, outcomes, skipped checks and blockers. Never claim unrun tests passed.
- Do not assume dependency versions or verification commands exist before setup. Update docs with behavioral changes.

## Task completion report
Summarize changes, affected files, requirement IDs, tests run and results, remaining risks and suggested next step. Follow the [development workflow](docs/development/workflow.md).
