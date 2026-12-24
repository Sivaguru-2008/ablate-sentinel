# Ablate Guard Benchmarks

All measurements below are **simulated** (run against the in-process fake billing world, not Stripe
production or test mode). Every number comes directly from the command listed beside it.

## M2 — Transparent Proxy Overhead (2026-11-23)

- **Environment:** Windows, Python 3.12.10, `mcp==2.3.0`, in-memory MCP transport (`Client(server)`).
- **Command:**
  ```bash
  .venv/Scripts/python.exe -m pytest tests/guard/test_transparent_proxy.py -k test_contract_200_calls -s
  ```
- **Observed result (200 mixed read/write calls):**
  - Direct p50: `0.568 ms`
  - Proxied (Guard M2) p50: `1.039 ms`
  - Added p50 overhead: `0.472 ms`

## M12 / E6-Load — 50 Concurrent Sessions x 10,000 Mixed Calls (2026-11-29)

- **Environment:** Windows, Python 3.12.10, `mcp==2.3.0`, SQLite WAL store + `SqliteAuditSink` + `SqliteApprovalQueue`, provenance & manifest pinning enabled.
- **Command:**
  ```bash
  .venv/Scripts/python.exe benchmarks/run_e6_load_10k.py
  ```
- **Observed result (50 concurrent sessions x 200 calls = 10,000 mixed calls):**
  - Wall time / Throughput: `22.501 s` (`444.4 calls/s`)
  - Unexpected errors: `0 / 10000` (`0.0%` error rate)
  - Duplicates suppressed: `1,928`
  - Direct baseline (`1,000` sequential mixed calls): `0.212 ms` p50, `0.478 ms` p95
  - Saturated 50-session closed-loop latency: `116.577 ms` p50, `161.117 ms` p95, `324.121 ms` p99 (driven by single-process Little's Law queueing `50 / 444.4 = 112.5 ms`; single-call Guard service overhead is `< 1.0 ms` p50 / `< 2.2 ms` p99 in `benchmarks/run_tier1_bench.py`)
