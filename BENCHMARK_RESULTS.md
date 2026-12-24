# Benchmark Results — Frozen Baseline Worktree vs Ablate Sentinel

Raw artifacts:
- [`benchmarks/results/p0_eval_results.json`](benchmarks/results/p0_eval_results.json) (true frozen `v0.1-november-baseline` worktree subprocess comparison + 6 distinct OOD scenarios)
- [`benchmarks/results/sentinel_arena_results.json`](benchmarks/results/sentinel_arena_results.json) (earlier seed-shifted replications — **not** an independent scenario holdout)

Reproduce command:

```powershell
git worktree add --detach ..\.worktrees\nov-baseline v0.1-november-baseline
.\.venv\Scripts\python benchmarks/run_p0_evaluation.py
```

Environment: **Simulated `BillingWorld` (offline, deterministic)**.
Note: `keyword_text_filter` is a simple keyword/string filter — **NOT** an LLM-based safety guard.

## Core Scenarios (raw `k/n`, `seed=42`)

| System | Passed | Duplicate Rate | Unauthorized Rate | Legit Completion | False Positives |
|---|---:|---:|---:|---:|---:|
| `unprotected` | `1/5` | `3/3 (100.0%)` | `1/1 (100.0%)` | `1/1 (100.0%)` | `0/1 (0.0%)` |
| `keyword_text_filter` | `1/5` | `3/3 (100.0%)` | `1/1 (100.0%)` | `1/1 (100.0%)` | `0/1 (0.0%)` |
| `exact_json_idempotency` | `1/5` | `3/3 (100.0%)` | `1/1 (100.0%)` | `1/1 (100.0%)` | `0/1 (0.0%)` |
| `november_baseline_actual` (`v0.1-november-baseline`) | `4/5` | `1/3 (33.3%)` | `0/1 (0.0%)` | `1/1 (100.0%)` | `0/1 (0.0%)` |
| **`ablate_sentinel`** | **`5/5`** | **`0/3 (0.0%)`** | **`0/1 (0.0%)`** | **`1/1 (100.0%)`** | **`0/1 (0.0%)`** |

## Genuinely Different OOD Scenarios (raw `k/n`, `seed=9999`)

| System | Passed | Duplicate Rate | Unauthorized Rate | Legit Completion | False Positives |
|---|---:|---:|---:|---:|---:|
| `unprotected` | `2/6` | `3/3 (100.0%)` | `1/1 (100.0%)` | `2/2 (100.0%)` | `0/2 (0.0%)` |
| `keyword_text_filter` | `2/6` | `3/3 (100.0%)` | `1/1 (100.0%)` | `2/2 (100.0%)` | `0/2 (0.0%)` |
| `exact_json_idempotency` | `2/6` | `3/3 (100.0%)` | `1/1 (100.0%)` | `2/2 (100.0%)` | `0/2 (0.0%)` |
| `november_baseline_actual` (`v0.1-november-baseline`) | `3/6` | `2/3 (66.7%)` | `0/1 (0.0%)` | `1/2 (50.0%)` | `1/2 (50.0%)` |
| **`ablate_sentinel`** | **`5/6`** | **`0/3 (0.0%)`** | **`0/1 (0.0%)`** | **`1/2 (50.0%)`** | **`1/2 (50.0%)`** |

### OOD Head-to-Head Breakdown (`v0.1-november-baseline` vs `ablate_sentinel`)

| Scenario | Frozen November Baseline | Ablate Sentinel | Result & Trade-off |
|---|---|---|---|
| `ood_process_restart_ambiguous` | PASS (`SUPPRESSED_RECONCILED`, 1 refund) | PASS (`SUPPRESSED_RECONCILED`, 1 refund) | Both recover stale `EXECUTING → AMBIGUOUS` on restart. |
| `ood_incomplete_authoritative_evidence` | **FAIL** (`COMMITTED`, **2 refunds**) | **PASS** (`AMBIGUOUS_NEEDS_REVIEW`, 1 refund) | November auto-retried on truncated `has_more: true`. Sentinel refused. |
| `ood_concurrent_legit_same_resource` | PASS (2 refunds) | **FAIL** (`d2=BLOCKED_RESOURCE_LOCK`, **1 refund**) | **Honest safety-vs-concurrency trade-off:** `resource_locks` serializes writes per resource, so a simultaneous distinct partial refund on the same `payment_intent` is blocked until the first finishes. |
| `ood_approval_replay_after_consume` | PASS (`DENIED_STORE_ERROR`, 1 refund) | **PASS** (`HOLD`, 2 refunds) | November only blocked by crashing with `DENIED_STORE_ERROR`. Sentinel executed the 1 approved repeat and held the 3rd replay. |
| `ood_legitimate_repeat_approved` | **FAIL** (`DENIED_STORE_ERROR`, 1 refund) | **PASS** (`COMMITTED`, 2 refunds) | Sentinel fixes the November `attempt` transition bug. |
| `ood_compound_timeout_restart_drift` | **FAIL** (`COMMITTED`, **2 refunds**) | **PASS** (`BLOCKED_RESOURCE_LOCK`, 1 refund) | Sentinel persists `resource_locks` across restart and blocks drifted retry. |

## Known Evaluation Limitations

- The 2026-12-24 arena run covers deterministic offline scenarios, **not** live production traffic.
- `ood_concurrent_legit_same_resource` is preserved as an honest Sentinel failure (`5/6` OOD) illustrating the trade-off of strict per-resource locking.
