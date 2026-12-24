# ForgeHacks December 2026 — Provenance & Contribution Disclosure

To maintain complete transparency for judges and organizers, this document cleanly
separates what existed in the **frozen November 2026 baseline** from what was
engineered during **ForgeHacks December 2026**.

- **Frozen November 2026 baseline tag:** `v0.1-november-baseline` (commit `a6d6024`, branch `baseline/november-2026`)
- **ForgeHacks December 2026 branch:** `forgehacks/sentinel-2026`
- **Verify diff yourself:** `git diff v0.1-november-baseline..forgehacks/sentinel-2026 --stat`

## Pre-Existing Capabilities (November 2026 Baseline — `v0.1-november-baseline`)

- Core MCP transparent proxy (`ablate/guard/proxy.py`, `ablate/guard/upstream.py`)
- Exact-effect-identity idempotency fence (`ablate/guard/fence.py`, `ablate/guard/identity.py`)
- Basic read-tool reconciliation (`ablate/guard/reconcile.py`)
- Policy engine (`ablate/guard/policy/`)
- Hash-chained SQLite/Postgres audit log (`ablate/guard/audit.py`, `ablate/guard/store/`)
- Approval queue (`ablate/guard/approvals.py`) and compensation helper (`ablate/guard/compensate.py`)
- Deterministic billing test world (`ablate/world/billing/`)
- 71 passing Guard unit/integration/chaos tests (`tests/guard/`)

> **Organizer Eligibility Note:** Please confirm with ForgeHacks organizers that
> substantially extending an existing project on a separate frozen-baseline branch
> satisfies the December 2026 event's existing-project rules.

## New Engineering Contributions (ForgeHacks December 2026)

1. **Resource-Level Drift & Concurrency Shield (`resource_locks`)**
   - Files: `ablate/guard/identity.py`, `ablate/guard/store/sqlite.py`, `ablate/guard/store/migrations/003_sentinel.sql`, `ablate/guard/fence.py`
   - Fixes the November vulnerability where an agent retrying an `AMBIGUOUS` or `IN_FLIGHT`
     refund with *modified arguments* (e.g., `$15.00 → $15.01`) computed a different
     `effect_identity` and bypassed the fence, causing a duplicate refund.
   - `AMBIGUOUS` resource locks never auto-expire until reconciled or explicitly released by a human operator.

2. **Authoritative Reconciliation Guards**
   - Files: `ablate/guard/reconcile.py`, `ablate/guard/config.py`
   - Refuses to conclude `FAILED` (auto-retry) from paginated/truncated responses (`has_more: true` or `next_cursor`).
   - Enforces optional settle grace period (`min_age_seconds`) and explicit `allow_auto_retry_on_absence` opt-in.
   - Records deterministic SHA-256 `evidence_hash` and summary for every reconciliation check.

3. **Intentional Repeat Execution Fix**
   - Files: `ablate/guard/store/sqlite.py`, `ablate/guard/fence.py`
   - Fixes the November baseline bug where approving an `intent_repeat=True` call threw
     `StoreError("Invalid transition to EXECUTING")` because `attempt` was not bumped from `COMMITTED -> PENDING`.

4. **Tamper-Evident Verifiable Execution Receipts**
   - Files: `ablate/guard/receipts.py`, `ablate/guard/proxy.py`
   - Seals every non-READ decision with a SHA-256 (or HMAC-SHA256 via `ABLATE_RECEIPT_SECRET`) receipt binding identity, resource lock, args hash, state transition, upstream evidence hash, and decision.

5. **Audit Completeness & MCP SDK v2 `MCPError` Fix**
   - Files: `ablate/guard/proxy.py`
   - Fixes missing `tenant`, `session`, `run_id`, `args_redacted` on `TimeoutError`/`MCPError`/`ERROR_UNKNOWN_TOOL` audit paths.
   - Fixes MCP SDK v2 `MCPError(code=..., message=...)` constructor signature crash on unknown tools.

6. **Stripe Test Mode Integration Adapter + Contract Tests**
   - Files: `ablate/guard/integrations/stripe_adapter.py`, `tests/guard/test_stripe_contract.py`
   - Enforces `sk_test_`/`rk_test_` key guard, official `Idempotency-Key` header, authoritative `GET /v1/refunds` reconciliation, and verifiable receipts.
   - Note: `STRIPE_TEST_KEY` was unset in this environment; verified offline via local mock Stripe REST contract server.

7. **Independent Adversarial Evaluation Arena**
   - Files: `benchmarks/run_sentinel_arena.py`, `benchmarks/results/sentinel_arena_results.json`
   - Compares 5 systems across main (50 runs/system) and independent holdout (30 runs/system) splits.

8. **Live Security Command Center & Deployment**
   - Files: `ablate/sentinel_server.py`, `tests/guard/test_sentinel_server.py`, `Dockerfile.sentinel`, `.env.example`
   - Real backend-connected side-by-side demo, human intervention queue, active resource locks, live arena metrics, receipt verification badge, and `/health` endpoint.
