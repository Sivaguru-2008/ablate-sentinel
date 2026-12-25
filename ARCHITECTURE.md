# Ablate Sentinel — Architecture

Ablate Sentinel is a deterministic, crash-resilient, intent-aware **financial
execution firewall** sitting between autonomous AI agents (MCP clients) and
money-moving external systems (Stripe, billing APIs, ERP/WMS tools).

No LLM sits anywhere in Sentinel's decision path.

## Execution Pipeline

![Operation identity, payment lock and provider read-back](docs/architecture.svg)

![How the same lost response leads to two different refund totals](docs/lost-response.svg)

```text
AI Agent (MCP client)
  |  tools/call
  v
+-------------------------- Ablate Sentinel Proxy --------------------------+
| 1. Classify        READ | IDEMPOTENT | IRREVERSIBLE (fail closed)         |
| 2. Identify        effect_identity = H(scope, tool, normalized_args)      |
|                    resource_key    = H(scope, tool, resource_fields)      |
| 3. Fence           SQLite WAL / Postgres atomic state machine             |
|                    PENDING -> EXECUTING -> COMMITTED | FAILED | AMBIGUOUS |
| 4. Drift Shield    resource_locks blocks modified-arg & concurrent calls  |
|                    targeting any PENDING / EXECUTING / AMBIGUOUS resource |
| 5. Reconcile       Authoritative read-only lookup with truncation guard   |
|                    (has_more), settle grace (min_age_seconds), & opt-in   |
|                    auto-retry-on-absence; hashes upstream evidence        |
| 6. Policy Engine   Deterministic YAML rules (caps, approvals, provenance) |
| 7. Approvals       Human-in-the-loop HOLD queue + intentional repeat fix  |
| 8. Audit & Receipt Hash-chained audit log + verifiable ExecutionReceipt   |
+---------------------------------------------------------------------------+
  |  MCP / Stripe REST (with Idempotency-Key)
  v
Upstream Financial Systems
```

## Durable State Machine

- `PENDING -> EXECUTING -> COMMITTED | FAILED | AMBIGUOUS`
- `AMBIGUOUS -> RECONCILED_COMMITTED` (matching upstream evidence found)
- `AMBIGUOUS -> RECONCILED_FAILED` (only when response is complete, settled past `min_age_seconds`, and `allow_auto_retry_on_absence=True`)
- `AMBIGUOUS` remains locked (`BLOCKED_RESOURCE_LOCK`) for both exact and **argument-drifted** retries until resolved or released by an operator.
- `COMMITTED | RECONCILED_COMMITTED -> PENDING (attempt + 1)` **only** via `prepare_intentional_repeat(...)` after policy & human approval succeed.

## Key Modules

- `ablate/guard/identity.py` — `compute_effect_identity` & `compute_resource_key`
- `ablate/guard/fence.py` — transactional execution fence + drift shield
- `ablate/guard/reconcile.py` — authoritative reconciliation with truncation/settle guards & `evidence_hash`
- `ablate/guard/receipts.py` — tamper-evident SHA-256 / HMAC-SHA256 execution receipts
- `ablate/guard/integrations/stripe_adapter.py` — Stripe Test Mode REST adapter
- `ablate/sentinel_server.py` — Live Security Command Center (HTTP + SPA)
- `benchmarks/run_sentinel_arena.py` — 5-system adversarial evaluation arena
