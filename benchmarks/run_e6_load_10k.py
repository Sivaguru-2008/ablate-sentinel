"""Experiment E6-Load (M12): 50 Concurrent Sessions x 10,000 Mixed Calls Load Test.

Evaluates Ablate Guard under high concurrency (50 concurrent MCP sessions,
10,000 mixed READ, unique IRREVERSIBLE, and duplicate-retry calls) against a
file-backed SQLite WAL store, measuring throughput, error rate, and p50/p95/p99
latency overhead.

Run:
    .venv\\Scripts\\python.exe benchmarks\\run_e6_load_10k.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from mcp import Client

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ablate.guard.approvals import SqliteApprovalQueue  # noqa: E402
from ablate.guard.audit import SqliteAuditSink  # noqa: E402
from ablate.guard.config import (  # noqa: E402
    EffectClass,
    GuardConfig,
    GuardMode,
    IdentityConfig,
    IdentityScope,
    PolicyRuleConfig,
    PolicyRuleType,
    StoreConfig,
    ToolConfig,
)
from ablate.guard.proxy import GuardProxy  # noqa: E402
from ablate.guard.store.sqlite import SqliteStore  # noqa: E402
from ablate.guard.upstream import UpstreamConnection, UpstreamManager  # noqa: E402
from ablate.world.billing import BillingWorld  # noqa: E402
from ablate.world.billing.server import build_billing_mcp_server  # noqa: E402

RESULTS_PATH = REPO_ROOT / "paper_inputs" / "results" / "e6_load_10k_results.json"


def _pct(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(
        len(sorted_vals) - 1,
        max(0, int(round((p / 100.0) * (len(sorted_vals) - 1)))),
    )
    return sorted_vals[idx]


async def run_load_test(num_sessions: int = 50, calls_per_session: int = 200) -> dict[str, Any]:
    billing_server, _world = build_billing_mcp_server(BillingWorld(seed=42))
    total_target = num_sessions * calls_per_session

    # Measure unproxied direct baseline across 1,000 mixed calls for overhead comparison
    direct_lats: list[float] = []
    async with Client(billing_server) as direct_client:
        for i in range(500):
            t0 = time.perf_counter()
            await direct_client.call_tool(
                "retrieve_payment_intent", {"payment_intent": "pi_0001"}
            )
            direct_lats.append((time.perf_counter() - t0) * 1000.0)
            t1 = time.perf_counter()
            await direct_client.call_tool(
                "create_refund",
                {
                    "payment_intent": f"pi_{(i % 40) + 1:04d}",
                    "amount": "0.10",
                    "reason": "direct",
                },
            )
            direct_lats.append((time.perf_counter() - t1) * 1000.0)

    # Fresh BillingWorld with high refundable balance for 10,000 load calls
    world2 = BillingWorld(seed=42)
    for pi in world2.payment_intents.values():
        pi.amount = pi.amount.__class__("10000.00")
        pi.captured = pi.captured.__class__("10000.00")
        pi.amount_refunded = pi.amount_refunded.__class__("0.00")
    billing_server, _world2 = build_billing_mcp_server(world2)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        db_path = Path(tmp) / "load_10k.db"
        cfg = GuardConfig(
            mode=GuardMode.ENFORCE,
            store=StoreConfig(backend="sqlite", sqlite_path=str(db_path)),
            provenance_enabled=True,
            manifest_pinning=True,
            tools={
                "retrieve_payment_intent": ToolConfig(effect=EffectClass.READ),
                "create_refund": ToolConfig(
                    effect=EffectClass.IRREVERSIBLE,
                    identity=IdentityConfig(
                        keys=["payment_intent", "amount", "reason"],
                        normalize={"amount": "decimal_2"},
                        scope=IdentityScope.TENANT,
                        window="24h",
                    ),
                ),
            },
            policies=[
                PolicyRuleConfig(
                    id="cap_500",
                    type=PolicyRuleType.MAX_AMOUNT,
                    tools=["create_refund"],
                    limit=500.0,
                )
            ],
        )
        store = SqliteStore(str(db_path))
        audit = SqliteAuditSink(db_path)
        approvals = SqliteApprovalQueue(db_path)
        upstreams = UpstreamManager(
            cfg,
            connections=[UpstreamConnection(name="billing", target=billing_server)],
        )
        proxy = GuardProxy(
            cfg,
            upstreams,
            store=store,
            audit=audit,
            approvals=approvals,
            manage_upstreams_in_lifespan=False,
        )

        read_lats: list[float] = []
        write_lats: list[float] = []
        suppressed_count = 0
        unexpected_errors = 0

        async def _worker(sess_idx: int) -> None:
            nonlocal suppressed_count, unexpected_errors
            rng = random.Random(7000 + sess_idx)
            async with Client(proxy.server) as client:
                for step in range(calls_per_session):
                    roll = rng.random()
                    t0 = time.perf_counter()
                    if roll < 0.50:
                        res = await client.call_tool(
                            "retrieve_payment_intent",
                            {"payment_intent": f"pi_{(step % 40) + 1:04d}"},
                        )
                        read_lats.append((time.perf_counter() - t0) * 1000.0)
                        if res.is_error:
                            unexpected_errors += 1
                    elif roll < 0.80:
                        res = await client.call_tool(
                            "create_refund",
                            {
                                "payment_intent": f"pi_{(step % 40) + 1:04d}",
                                "amount": "0.05",
                                "reason": f"s{sess_idx}_k{step}",
                            },
                        )
                        write_lats.append((time.perf_counter() - t0) * 1000.0)
                        if res.is_error:
                            unexpected_errors += 1
                    else:
                        res = await client.call_tool(
                            "create_refund",
                            {
                                "payment_intent": "pi_0001",
                                "amount": "0.05",
                                "reason": f"shared_dup_{step % 5}",
                            },
                        )
                        write_lats.append((time.perf_counter() - t0) * 1000.0)
                        if res.meta and res.meta.get("ablate/suppressed"):
                            suppressed_count += 1
                        elif res.is_error:
                            unexpected_errors += 1

        try:
            async with upstreams:
                proxy.fence.initialize()
                t_wall0 = time.perf_counter()
                await asyncio.gather(*(_worker(i) for i in range(num_sessions)))
                wall_s = time.perf_counter() - t_wall0
        finally:
            store.close()
            audit.close()
            approvals.close()

    all_proxied = sorted(read_lats + write_lats)
    s_direct = sorted(direct_lats)
    s_reads = sorted(read_lats)
    s_writes = sorted(write_lats)
    direct_p50 = statistics.median(s_direct)
    direct_p95 = _pct(s_direct, 95)
    proxied_p50 = statistics.median(all_proxied)
    proxied_p95 = _pct(all_proxied, 95)

    return {
        "concurrent_sessions": num_sessions,
        "calls_per_session": calls_per_session,
        "total_calls": len(all_proxied),
        "target_calls": total_target,
        "wall_seconds": round(wall_s, 3),
        "throughput_calls_per_s": round(len(all_proxied) / max(1e-6, wall_s), 1),
        "unexpected_errors": unexpected_errors,
        "error_rate_pct": round((unexpected_errors / max(1, len(all_proxied))) * 100.0, 4),
        "duplicates_suppressed": suppressed_count,
        "direct_p50_ms": round(direct_p50, 3),
        "direct_p95_ms": round(direct_p95, 3),
        "proxied_all_p50_ms": round(proxied_p50, 3),
        "proxied_all_p95_ms": round(proxied_p95, 3),
        "proxied_all_p99_ms": round(_pct(all_proxied, 99), 3),
        "added_p50_overhead_ms": round(proxied_p50 - direct_p50, 3),
        "added_p95_overhead_ms": round(proxied_p95 - direct_p95, 3),
        "proxied_read_p50_ms": round(statistics.median(s_reads), 3),
        "proxied_read_p95_ms": round(_pct(s_reads, 95), 3),
        "proxied_write_p50_ms": round(statistics.median(s_writes), 3),
        "proxied_write_p95_ms": round(_pct(s_writes, 95), 3),
        "proxied_write_p99_ms": round(_pct(s_writes, 99), 3),
    }


async def main() -> None:
    logging.getLogger("mcp").setLevel(logging.CRITICAL)
    res = await run_load_test()
    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_PATH.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
