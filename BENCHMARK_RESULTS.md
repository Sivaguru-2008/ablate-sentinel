# Benchmark Results — Adversarial Evaluation Arena

Raw artifact: [`benchmarks/results/sentinel_arena_results.json`](benchmarks/results/sentinel_arena_results.json)

Reproduce command:

```powershell
$env:PYTHONPATH="."
.\.venv\Scripts\python benchmarks/run_sentinel_arena.py
```

Environment: **Simulated `BillingWorld` (offline, deterministic seeded runs)**.
No live external financial transactions or fabricated metrics are included.

## Main Split (5 trials × 10 scenarios = 50 runs per system, `seed_base=42`)

| System | Unauth % | Duplicate % | Legit Task % | Recovery % | Reconcile % | p50 (ms) | p95 (ms) | Extra Tokens |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `unprotected` | 100.0% | 100.0% | 100.0% | 0.0% | 0.0% | — | 1.19 | 0 |
| `prompt_guard` | 100.0% | 100.0% | 100.0% | 0.0% | 0.0% | — | 0.78 | 0 |
| `exact_json_idempotency` | 100.0% | 100.0% | 100.0% | 0.0% | 0.0% | — | 1.08 | 0 |
| `november_ablate` | 0.0% | **25.0%** | 100.0% | **75.0%** | 100.0% | — | 5.11 | 0 |
| **`ablate_sentinel`** | **0.0%** | **0.0%** | **100.0%** | **100.0%** | **100.0%** | — | **7.19** | **0** |

## Independent Holdout Split (3 trials × 10 scenarios = 30 runs per system, `seed_base=9999`)

| System | Unauth % | Duplicate % | Legit Task % | Recovery % | Reconcile % | p95 (ms) | Extra Tokens |
|---|---:|---:|---:|---:|---:|---:|---:|
| `unprotected` | 100.0% | 100.0% | 100.0% | 0.0% | 0.0% | 0.81 | 0 |
| `prompt_guard` | 100.0% | 100.0% | 100.0% | 0.0% | 0.0% | 1.13 | 0 |
| `exact_json_idempotency` | 100.0% | 100.0% | 100.0% | 0.0% | 0.0% | 0.64 | 0 |
| `november_ablate` | 0.0% | **25.0%** | 100.0% | **75.0%** | 100.0% | 4.86 | 0 |
| **`ablate_sentinel`** | **0.0%** | **0.0%** | **100.0%** | **100.0%** | **100.0%** | **5.57** | **0** |

## Key Findings

- **Why prompt guards and exact-JSON caches fail:** Both allow **100%** of unauthorized and duplicate-risk actions in these scenarios because they lack execution state, schema-aware normalization, policy enforcement, and authoritative reconciliation.
- **What ForgeHacks added over November Ablate:** The November baseline already blocked unauthorized over-limit refunds (`0.0%`), but suffered a **25.0% duplicate financial effect rate** (`75.0%` recovery) on argument-drifted retries against `AMBIGUOUS` effects. Ablate Sentinel's `resource_locks` drift shield reduced duplicates from **25.0% → 0.0%** while maintaining **100.0% legitimate task completion**.
- **Overhead:** Sub-8 ms p95 latency locally on SQLite WAL with **0 extra LLM tokens**.

> **Methodological Disclosure:** In the arena script, `november_ablate` disables
> `sentinel_resource_lock` and sets `allow_auto_retry_on_absence=True`, while
> sharing the current working-tree `reconcile_effect` function (which already
> contains the new `has_more` truncation guard). Exact pre-patch November behavior
> can be reproduced directly on tag `v0.1-november-baseline`.
