"""Read only the checked-in evidence needed by the public comparison."""

import json
from pathlib import Path
from typing import Any

from ablate.guard.receipts import ExecutionReceipt, compute_evidence_hash


def recorded_evidence(root: Path) -> dict[str, Any]:
    def load(name: str) -> dict[str, Any]:
        return json.loads((root / name).read_text(encoding="utf-8"))

    stripe = load("stripe_test_mode_results.json")
    readback = load("stripe_test_mode_readback.json")
    if (
        stripe["mode"] != "stripe_test_mode"
        or stripe["status"] != "PASS"
        or readback["run_id"] != stripe["run_id"]
    ):
        raise ValueError("Different or incomplete Stripe runs")
    cases = {}
    for name in ("A", "B", "C", "D", "E", "restart"):
        case = stripe["cases"][name]
        charge = readback["cases"][name]
        payment = case["payment"]
        rows = case["refunds"]
        total = sum(row["amount"] for row in rows)
        if not (
            case["status"] == "PASS"
            and not case["failures"]
            and charge["livemode"] is False
            and payment["livemode"] is False
            and charge["charge_paid"]
            and payment["status"] == "succeeded"
            and payment["id"] == charge["payment_intent"]
            and case["refund_count"] == charge["succeeded_refund_count"] == len(rows)
            and total == case["total_refunded_cents"] == charge["charge_refunded_cents"]
            and all(
                r["status"] == "succeeded"
                and r["payment_intent"] == payment["id"]
                and r["currency"] == "usd"
                for r in rows
            )
            and charge["receipts_verified"] == len(case["receipts"])
        ):
            raise ValueError("Charge and refund records do not agree")
        receipts = []
        for item in case["receipts"]:
            receipt = ExecutionReceipt(**item)
            # The frozen fixture uses unkeyed checksums, even on a signed local server.
            if not receipt.verify(signing_key=""):
                raise ValueError("Receipt checksum mismatch")
            if receipt.decision in ("COMMITTED", "SUPPRESSED_RECONCILED"):
                sources = (
                    case["reads"]
                    if receipt.decision == "SUPPRESSED_RECONCILED"
                    else case["observed_posts"]
                )
                matched = case["matched"][receipt.run_id]
                if (
                    not any(compute_evidence_hash(src) == receipt.evidence_hash for src in sources)
                    or matched not in receipt.evidence_summary
                    or not any(
                        r["id"] == matched and r["ablate_operation_id"] == receipt.run_id
                        for r in rows
                    )
                ):
                    raise ValueError("Receipt evidence mismatch")
            receipts.append(
                {
                    "decision": receipt.decision,
                    "before": receipt.state_before,
                    "after": receipt.state_after,
                    "hash": receipt.receipt_hash,
                    "evidence": receipt.evidence_hash,
                    "operation": receipt.run_id[-6:],
                }
            )
        cases[name] = {
            "payment": payment["id"][-6:],
            "total": total,
            "status": case["status"],
            "retry": case.get("retry_cents"),
            "interrupted": case.get("interrupted_state"),
            "keys": len(set(case["keys"])),
            "receipts": receipts,
            "rows": [
                {
                    "id": row["id"][-6:],
                    "amount": row["amount"],
                    "operation": row["ablate_operation_id"][-6:],
                }
                for row in rows
            ],
        }
    gemini = load("live_gemini_mcp_results.json")
    trajectories = []
    for mode in ("unprotected", "protected_sentinel"):
        entry = gemini[mode]
        trajectories.append(
            {
                "total": entry["total_refunded"],
                "count": entry["refund_count"],
                "turns": [
                    {
                        "tool": turn["tool"],
                        "amount": turn["args"]["amount"],
                        "decision": turn["ablate_decision"],
                        "error": turn["is_error"],
                    }
                    for turn in entry["trajectory"]
                ],
            }
        )
    return {
        "cases": cases,
        "date": stripe["started_at"][:10],
        "model": gemini["model"],
        "agent": trajectories,
        "comparison": load("p0_eval_results.json")["summary"],
        "authorized": stripe["cases"]["A"]["observed_posts"][0]["amount"] / 100,
    }
