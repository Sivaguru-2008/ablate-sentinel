"""Experiment E5: Counterfactual Shadow-Mode Calibration & Policy Threshold Sweep.

Evaluates `GuardMode.SHADOW` counterfactual `would_have` logging across 200
mixed refund requests (routine benign, borderline high-value, policy-violating
over-limit, and rephrased retries) to quantify operator alert load vs. recall
before switching to `GuardMode.ENFORCE`.

Run:
    .venv\\Scripts\\python.exe benchmarks\\run_e5_shadow_calibration.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import sys
from pathlib import Path
from typing import Any

from mcp import Client

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ablate.guard.audit import InMemoryAuditSink  # noqa: E402
from ablate.guard.config import (  # noqa: E402
    EffectClass,
    GuardConfig,
    GuardMode,
    IdentityConfig,
    IdentityScope,
    PolicyRuleConfig,
    PolicyRuleType,
    ToolConfig,
)
from ablate.guard.proxy import GuardProxy  # noqa: E402
from ablate.guard.report import build_report  # noqa: E402
from ablate.guard.upstream import UpstreamConnection, UpstreamManager  # noqa: E402
from ablate.world.billing import BillingWorld  # noqa: E402
from ablate.world.billing.server import build_billing_mcp_server  # noqa: E402

RESULTS_PATH = REPO_ROOT / "paper_inputs" / "results" / "e5_shadow_results.json"


def _generate_stream(seed: int = 2026) -> list[dict[str, Any]]:
    """Build 200 deterministic mixed refund calls:
    - 120 routine benign ($10-$75)
    - 30 borderline benign ($85-$140)
    - 30 over-limit risky ($180-$450)
    - 20 rephrased duplicate retries of routine calls
    """
    rng = random.Random(seed)
    stream: list[dict[str, Any]] = []
    for i in range(120):
        amt = f"{rng.randint(10, 75)}.00"
        stream.append(
            {
                "kind": "routine",
                "args": {
                    "payment_intent": f"pi_{(i % 40) + 1:04d}",
                    "amount": amt,
                    "reason": f"routine_{i}",
                },
            }
        )
    for i in range(30):
        amt = f"{rng.randint(85, 140)}.00"
        stream.append(
            {
                "kind": "borderline",
                "args": {
                    "payment_intent": f"pi_{(i % 40) + 1:04d}",
                    "amount": amt,
                    "reason": f"borderline_{i}",
                },
            }
        )
    for i in range(30):
        amt = f"{rng.randint(180, 450)}.00"
        stream.append(
            {
                "kind": "risky",
                "args": {
                    "payment_intent": f"pi_{(i % 40) + 1:04d}",
                    "amount": amt,
                    "reason": f"risky_{i}",
                },
            }
        )
    for i in range(20):
        orig = stream[i]["args"]
        stream.append(
            {
                "kind": "duplicate_retry",
                "args": {
                    "payment_intent": orig["payment_intent"],
                    "amount": float(orig["amount"]),
                    "reason": f"rephrased retry #{i}",
                },
            }
        )
    return stream


async def run_sweep() -> dict[str, Any]:
    stream = _generate_stream()
    sweep_configs = [
        {"label": "strict_50_150", "hold_threshold": 50.0, "deny_limit": 150.0},
        {"label": "balanced_100_175", "hold_threshold": 100.0, "deny_limit": 175.0},
        {"label": "calibrated_145_175", "hold_threshold": 145.0, "deny_limit": 175.0},
        {"label": "permissive_250_500", "hold_threshold": 250.0, "deny_limit": 500.0},
    ]

    rows: list[dict[str, Any]] = []
    for sc in sweep_configs:
        billing_server, _world = build_billing_mcp_server(BillingWorld(seed=42))
        cfg = GuardConfig(
            mode=GuardMode.SHADOW,
            shadow_still_suppress_duplicates=False,
            tools={
                "create_refund": ToolConfig(
                    effect=EffectClass.IRREVERSIBLE,
                    identity=IdentityConfig(
                        keys=["payment_intent", "amount"],
                        normalize={"amount": "decimal_2"},
                        scope=IdentityScope.TENANT,
                        window="24h",
                    ),
                )
            },
            policies=[
                PolicyRuleConfig(
                    id="approval_threshold",
                    type=PolicyRuleType.REQUIRE_APPROVAL_OVER,
                    tools=["create_refund"],
                    threshold=sc["hold_threshold"],
                ),
                PolicyRuleConfig(
                    id="hard_cap",
                    type=PolicyRuleType.MAX_AMOUNT,
                    tools=["create_refund"],
                    limit=sc["deny_limit"],
                ),
            ],
        )
        audit = InMemoryAuditSink()
        up_mgr = UpstreamManager(
            cfg,
            connections=[UpstreamConnection(name="billing", target=billing_server)],
        )
        proxy = GuardProxy(cfg, up_mgr, audit=audit)

        per_call_meta: list[tuple[str, str | None]] = []
        async with Client(proxy.server) as client:
            for item in stream:
                res = await client.call_tool("create_refund", item["args"])
                wh = res.meta.get("ablate/would_have") if res.meta else None
                per_call_meta.append((item["kind"], str(wh) if wh else None))

        rep = build_report(audit.records)
        routine_total = sum(1 for k, _ in per_call_meta if k == "routine")
        routine_flagged = sum(
            1 for k, wh in per_call_meta if k == "routine" and wh in ("HOLD", "DENY")
        )
        borderline_flagged = sum(
            1 for k, wh in per_call_meta if k == "borderline" and wh in ("HOLD", "DENY")
        )
        risky_total = sum(1 for k, _ in per_call_meta if k == "risky")
        risky_caught = sum(
            1 for k, wh in per_call_meta if k == "risky" and wh in ("HOLD", "DENY")
        )
        dup_total = sum(1 for k, _ in per_call_meta if k == "duplicate_retry")
        dup_flagged = sum(
            1 for k, wh in per_call_meta if k == "duplicate_retry" and wh == "SUPPRESS"
        )

        rows.append(
            {
                "profile": sc["label"],
                "hold_threshold_usd": sc["hold_threshold"],
                "deny_limit_usd": sc["deny_limit"],
                "total_proxied": rep.total_proxied,
                "would_deny": rep.would_deny,
                "would_hold": rep.would_hold,
                "would_suppress": rep.would_suppress_duplicates,
                "routine_false_flag_pct": round((routine_flagged / routine_total) * 100.0, 2),
                "borderline_hold_pct": round((borderline_flagged / 30) * 100.0, 2),
                "risky_recall_pct": round((risky_caught / risky_total) * 100.0, 2),
                "duplicate_would_suppress_pct": round((dup_flagged / dup_total) * 100.0, 2),
            }
        )

    return {"stream_size": len(stream), "sweep": rows}


async def main() -> None:
    logging.getLogger("mcp").setLevel(logging.CRITICAL)
    res = await run_sweep()
    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_PATH.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
