# Ablate Sentinel

**Crash-resilient, intent-aware financial execution firewall for autonomous AI agents.**

Autonomous agents do not need malicious prompts to cause financial damage — a lost network response followed by a slightly modified retry is enough to double-refund a customer. Ablate Sentinel sits deterministically between MCP agents and money-moving APIs with **zero LLMs in the decision path**.

> **Provenance & Eligibility Disclosure:**
> The November 2026 baseline is frozen at tag `v0.1-november-baseline` (`a6d6024`, branch `baseline/november-2026`).
> ForgeHacks December 2026 engineering lives on branch `forgehacks/sentinel-2026`.
> See [FORGEHACKS_CONTRIBUTIONS.md](FORGEHACKS_CONTRIBUTIONS.md) for the exact diff and pre-existing vs new breakdown.

## New in ForgeHacks December 2026 (`forgehacks/sentinel-2026`)

- **Resource-Level Drift & Concurrency Shield (`resource_locks`):** Blocks modified-argument and concurrent retries targeting any `PENDING`, `EXECUTING`, or `AMBIGUOUS` resource (`ablate/guard/identity.py`, `ablate/guard/store/sqlite.py`, `ablate/guard/fence.py`). `AMBIGUOUS` locks never auto-expire.
- **Authoritative Reconciliation Guards:** Refuses auto-retry on paginated/truncated responses (`has_more: true` / `next_cursor`), enforces optional settle grace (`min_age_seconds`) and explicit `allow_auto_retry_on_absence` opt-in, and records SHA-256 `evidence_hash` (`ablate/guard/reconcile.py`).
- **Intentional Repeat Fix:** Fixes the November baseline `StoreError("Invalid transition to EXECUTING")` crash when an operator approves `intent_repeat=True`.
- **Verifiable Execution Receipts:** Emits `ExecutionReceipt` records labelled honestly as `HMAC_SHA256_AUTHENTICATED` (when `ABLATE_RECEIPT_SECRET` is set) or `UNKEYED_SHA256_CHECKSUM` (when unkeyed — detects accidental corruption, NOT attacker-authenticated).
- **Hardened Live Security Command Center:** Bearer-token auth (`SENTINEL_OPERATOR_TOKEN`), approval replay protection (`409 Conflict`), emergency-override justification + receipt logging for manual lock releases (`ablate/sentinel_server.py`).
- **Stripe Test Mode Adapter + Contract Tests:** Official REST adapter with strict `sk_test_`/`rk_test_` check (`ablate/guard/integrations/stripe_adapter.py`).
- **Repaired Evaluation Harness:** Subprocess comparison against the actual frozen `v0.1-november-baseline` git worktree with 6 genuinely distinct OOD scenarios and raw `k/n` counts (`benchmarks/run_p0_evaluation.py`).
- **Live OpenAI MCP Harness:** Ready-to-run real LLM-through-MCP comparison script (`examples/guard/live_openai_mcp_demo.py`).

## Quick Start

```powershell
# 1. Install / use the project virtualenv
.\.venv\Scripts\activate
$env:PYTHONPATH="."

# 2. Run the full test suite (offline; skips opt-in Postgres/live Stripe tests)
.\.venv\Scripts\pytest tests/guard -q

# 3. Start the Live Security Command Center (requires Bearer token for mutations)
$env:SENTINEL_OPERATOR_TOKEN="replace-with-strong-random-token"
$env:ABLATE_RECEIPT_SECRET="replace-with-hmac-signing-secret"
.\.venv\Scripts\python -m ablate.sentinel_server --port 8080
```

Health check: `GET http://127.0.0.1:8080/health`

## Reproducing Evaluations

```powershell
# Frozen v0.1-november-baseline worktree vs Sentinel (core + 6 OOD scenarios, raw k/n)
git worktree add --detach ..\.worktrees\nov-baseline v0.1-november-baseline
.\.venv\Scripts\python benchmarks/run_p0_evaluation.py

# Live LLM MCP demo (requires funded OPENAI_API_KEY)
.\.venv\Scripts\python examples/guard/live_openai_mcp_demo.py
```

## Docker Deployment

```powershell
docker build -f Dockerfile.sentinel -t ablate-sentinel .
docker run -p 8080:8080 `
  -e SENTINEL_OPERATOR_TOKEN="replace-with-strong-random-token" `
  -e ABLATE_RECEIPT_SECRET="replace-with-hmac-signing-secret" `
  ablate-sentinel
```

## Documentation

- [FORGEHACKS_CONTRIBUTIONS.md](FORGEHACKS_CONTRIBUTIONS.md) — November vs December provenance
- [ARCHITECTURE.md](ARCHITECTURE.md) — execution firewall pipeline & state machine
- [SECURITY.md](SECURITY.md) — security controls, auth, receipt authenticity limits
- [BENCHMARK_RESULTS.md](BENCHMARK_RESULTS.md) — evaluation tables & raw counts
- [LIMITATIONS.md](LIMITATIONS.md) — honest external verification & scope limits
- [SUBMISSION_READINESS.md](SUBMISSION_READINESS.md) — P0 release gate & status
