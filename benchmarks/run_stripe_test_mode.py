"""Run with python -m benchmarks.run_stripe_test_mode [--mock]."""

from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from mcp import types

from ablate.guard.config import EffectClass
from ablate.guard.fence import Fence
from ablate.guard.identity import CallContext
from ablate.guard.integrations.stripe_adapter import (
    InjectedResponseLoss,
    StripeClient,
    StripeSafetyError,
    build_stripe_guard_config,
    refund_key,
    refund_record,
    validate_stripe_key,
)
from ablate.guard.receipts import ReceiptStore, build_receipt, compute_evidence_hash
from ablate.guard.store.sqlite import SqliteStore

RESULTS = Path(__file__).parent / "results"
CASES = {"A": 2, "B": 1, "C": 1, "D": 2, "E": 2, "restart": 1}
CRASH = 73
REFUND = 1500
Row = dict[str, Any]


class CheckFailed(Exception):
    """Only fixed messages from this module are safe to export."""


def require(ok: bool, label: str) -> None:
    if not ok:
        raise CheckFailed(label)


def client_for(mock_port: int | None) -> StripeClient:
    if mock_port is not None:
        return StripeClient("sk_test_contract_only", f"http://127.0.0.1:{mock_port}")
    key = os.getenv("STRIPE_TEST_KEY") or os.getenv("STRIPE_SECRET_KEY")
    if not key:
        raise CheckFailed("Neither STRIPE_TEST_KEY nor STRIPE_SECRET_KEY is available")
    validate_stripe_key(key)
    return StripeClient(key)


def verify_payment(client: StripeClient, pi: str, reference: str) -> Row:
    payment = client.retrieve_payment_intent(pi)
    require(
        payment.get("id") == pi
        and payment.get("object") == "payment_intent"
        and payment.get("livemode") is False
        and payment.get("currency") == "usd"
        and payment.get("amount") == payment.get("amount_received") == 10000
        and payment.get("status") == "succeeded"
        and payment.get("metadata", {}).get("ablate_verification") == reference,
        "PaymentIntent is not a confirmed $100 test payment for this run",
    )
    return {k: payment[k] for k in ("id", "livemode", "amount_received", "currency", "status")}


def snapshot(client: StripeClient, pi: str) -> Row:
    page = client.list_refunds(pi)
    require(
        page.get("has_more") is False
        and not page.get("next_cursor")
        and isinstance(page.get("data"), list),
        "Incomplete refund list",
    )
    rows = [refund_record(r) for r in page["data"]]
    for row in rows:
        if not re.fullmatch(r"[a-f0-9]{32}", str(row["ablate_operation_id"])):
            row["ablate_operation_id"] = None
    require(
        all(
            r["payment_intent"] == pi
            and r["currency"] == "usd"
            and re.fullmatch(r"re_[a-zA-Z0-9_]+", r["id"])
            for r in rows
        )
        and len({r["id"] for r in rows}) == len(rows),
        "Invalid refund list",
    )
    return {"data": rows, "has_more": False}


def post(client: StripeClient, args: Row, key: str | None) -> Row:
    raw = client.create_refund(
        args["payment_intent"],
        args["amount"],
        operation_id=args["operation_id"],
        idempotency_key=key,
    )
    row = refund_record(raw)
    require(
        row["payment_intent"] == args["payment_intent"]
        and row["amount"] == args["amount"]
        and row["ablate_operation_id"] == args["operation_id"]
        and row["currency"] == "usd"
        and re.fullmatch(r"re_[a-zA-Z0-9_]+", row["id"]) is not None,
        "Refund response does not match authorization",
    )
    return row


def operation(pi: str) -> Row:
    return {"payment_intent": pi, "amount": REFUND, "operation_id": uuid4().hex}


def result(data: Row) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(data))], structured_content=data
    )


async def protected(
    client: StripeClient, db: Path, args: Row, case: Row, *, action: str, original_key: str
) -> None:
    cfg = build_stripe_guard_config()
    ctx = CallContext(tenant=cfg.tenant, run_id=args["operation_id"])
    key = refund_key(args, ctx, cfg)
    if action != "drift":
        require(key == original_key, "Idempotency key changed")
    evidence = None

    async def read(tool: str, query: Row) -> types.CallToolResult:
        nonlocal evidence
        require(
            tool == "list_refunds" and query["payment_intent"] == args["payment_intent"],
            "Unexpected reconciliation lookup",
        )
        evidence = snapshot(client, query["payment_intent"])
        case["reads"].append(evidence)
        matches = [r for r in evidence["data"] if r["ablate_operation_id"] == args["operation_id"]]
        require(len(matches) <= 1, "Multiple refunds for one operation")
        return result(evidence)

    async def execute() -> types.CallToolResult:
        nonlocal evidence
        require(action in ("lose", "crash", "normal"), "Unexpected retry write attempted")
        row = post(client, args, key)
        if action == "crash" and row["status"] == "succeeded":
            # Kill the child inside Fence.execute, before a local result or receipt exists.
            os._exit(CRASH)
        case["observed_posts"].append(row)
        if row["status"] != "succeeded":
            raise CheckFailed("Refund did not succeed, no further write allowed")
        if action == "lose":
            raise InjectedResponseLoss("Injected loss after successful refund")
        evidence = row
        return result(row)

    with closing(SqliteStore(str(db))) as store, closing(ReceiptStore(db)) as receipts:
        fence = Fence(store, cfg)
        if action == "recover":
            store.initialize(time.time())
            before = store.get_effect(key.removeprefix("ablate-refund-"))
            require(
                before is not None and before.state.value == "EXECUTING",
                "No interrupted execution in SQLite",
            )
            case["interrupted_state"] = before.state.value
            # Only this terminated child owned this case's database.
            await asyncio.sleep(max(0, before.updated_at + cfg.inflight_wait_seconds - time.time()))
        fence.initialize()
        try:
            response = await fence.execute(
                tool_name="create_refund",
                effect_class=EffectClass.IRREVERSIBLE,
                arguments=args,
                ctx=ctx,
                executor=execute,
                read_caller=read,
            )
        except InjectedResponseLoss:
            record = store.get_effect(key.removeprefix("ablate-refund-"))
            require(
                record is not None and record.state.value == "AMBIGUOUS",
                "Loss did not persist AMBIGUOUS",
            )
            case["ambiguous"] = True
            return
        rid = (response.call_result.structured_content or {}).get("id")
        digest = compute_evidence_hash(evidence) if evidence is not None else None
        receipt = build_receipt(
            ts=time.time(),
            tenant=cfg.tenant,
            session=ctx.session_id,
            run_id=ctx.run_id,
            tool="create_refund",
            effect_class=EffectClass.IRREVERSIBLE.value,
            effect_identity=response.identity.identity,
            resource_key=response.identity.resource_key,
            args_hash=response.identity.args_hash,
            state_before=response.state_before,
            state_after=response.state_after or response.decision,
            decision=response.decision,
            evidence_hash=response.evidence_hash or digest,
            evidence_summary=response.evidence_summary or (f"refund id={rid}" if rid else None),
        )
        receipts.append(receipt)
        saved = receipts.get(receipt.receipt_id)
        case["receipts"].append(receipt.to_dict())
        require(saved == receipt and saved.verify(), "Receipt failed SQLite round trip")
        if action == "drift":
            require(
                response.decision == "BLOCKED_RESOURCE_LOCK" and response.call_result.is_error,
                "Drifted retry was not blocked by the resource lock",
            )
            return
        expected = "COMMITTED" if action == "normal" else "SUPPRESSED_RECONCILED"
        require(
            response.decision == expected and not response.call_result.is_error,
            "Expected successful decision missing",
        )
        if action != "normal":
            require(
                response.suppressed and response.evidence_hash == digest and digest is not None,
                "Reconciliation evidence mismatch",
            )
        require(
            rid is not None and f"id={rid}" in receipt.evidence_summary.split(" "),
            "Receipt does not reference the matched refund",
        )
        case["matched"][args["operation_id"]] = rid


def interrupted_worker(db: Path, port: int | None) -> None:
    try:
        client = client_for(port)
        with closing(sqlite3.connect(db)) as conn:
            raw, key, reference = conn.execute("SELECT * FROM authorization").fetchone()
        args = json.loads(raw)
        verify_payment(client, args["payment_intent"], reference)
        require(not snapshot(client, args["payment_intent"])["data"], "Nonempty restart baseline")
        asyncio.run(
            protected(
                client,
                db,
                args,
                {"observed_posts": [], "receipts": []},
                action="crash",
                original_key=key,
            )
        )
    except Exception:
        # Never let a child traceback print response data or credentials.
        raise SystemExit(1) from None


async def restart(
    client: StripeClient, port: int | None, db: Path, args: Row, key: str, case: Row
) -> None:
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE authorization (args TEXT, idem TEXT, reference TEXT)")
        conn.execute(
            "INSERT INTO authorization VALUES (?, ?, ?)", (json.dumps(args), key, case["reference"])
        )
        conn.commit()
    child = multiprocessing.get_context("spawn").Process(target=interrupted_worker, args=(db, port))
    child.start()
    child.join(60)
    if child.is_alive():
        child.terminate()
        child.join()
    case["child_exit"] = child.exitcode
    require(child.exitcode == CRASH, "Worker did not reach the post-success crash point")
    with closing(sqlite3.connect(db)) as conn:
        raw, persisted_key, _ = conn.execute("SELECT * FROM authorization").fetchone()
    restored = json.loads(raw)
    require(restored == args and persisted_key == key, "Authorization changed on restart")
    await protected(client, db, restored, case, action="recover", original_key=persisted_key)


async def experiment(
    name: str, client: StripeClient, port: int | None, db: Path, case: Row
) -> None:
    pi = case["payment"]["id"]
    args = operation(pi)
    cfg = build_stripe_guard_config()
    ctx = CallContext(tenant=cfg.tenant)
    key = refund_key(args, ctx, cfg)
    case.update(
        operations=[args["operation_id"]],
        keys=[] if name == "A" else [key],
        observed_posts=[],
        reads=[],
        receipts=[],
        matched={},
    )
    posts = case["observed_posts"]
    if name == "A":
        try:
            posts.append(post(client, args, None))
            require(posts[0]["status"] == "succeeded", "Control refund did not succeed")
            raise InjectedResponseLoss("Deliberate control loss")
        except InjectedResponseLoss:
            case["ambiguous"] = True
            posts.append(post(client, args, None))
        return
    if name == "restart":
        await restart(client, port, db, args, key, case)
        return
    if name in ("D", "E"):
        prior = operation(pi)
        prior_key = refund_key(prior, ctx, cfg)
        require(prior_key != key and prior != args, "Repeated authorization identity")
        case["operations"].insert(0, prior["operation_id"])
        case["keys"].insert(0, prior_key)
        await protected(client, db, prior, case, action="normal", original_key=prior_key)
        case["prior"] = snapshot(client, pi)["data"]
        require(
            case["prior"] == posts and posts[0]["status"] == "succeeded",
            "First partial refund not confirmed",
        )
    if name == "E":
        await protected(client, db, args, case, action="normal", original_key=key)
        return
    await protected(client, db, args, case, action="lose", original_key=key)
    require(case.get("ambiguous") is True, "Fault did not interrupt confirmation")
    if name == "C":
        case["retry_cents"] = REFUND + 1
        await protected(
            client,
            db,
            {**args, "amount": case["retry_cents"]},
            case,
            action="drift",
            original_key=key,
        )
    await protected(client, db, args, case, action="retry", original_key=key)
    require(
        posts[-1]["status"] == "succeeded"
        and posts[-1]["id"] == case["matched"][args["operation_id"]],
        "Receipt matched the wrong upstream refund",
    )
    if name == "B":
        # Explicit API idempotency probe only AFTER definitive read-back and suppression.
        require(case["reads"][-1]["data"] == posts, "Unsafe replay probe baseline")
        case["confirmed_key_replay"] = post(client, args, key)
        require(case["confirmed_key_replay"] == posts[0], "Key replay changed refund")


def evaluate(name: str, case: Row) -> None:
    rows = case["refunds"]
    require(
        case["refund_count"] == CASES[name]
        and case["total_refunded_cents"] == REFUND * CASES[name]
        and all(r["status"] == "succeeded" and r["amount"] == REFUND for r in rows),
        "Wrong refund count, amount or status",
    )
    ops = case["operations"]
    expected_ops = ops * 2 if name == "A" else ops
    require(
        sorted(r["ablate_operation_id"] for r in rows) == sorted(expected_ops),
        "Refund operation metadata mismatch",
    )
    if name != "restart":
        require(
            all(row in rows for row in case["observed_posts"])
            and {row["id"] for row in case["observed_posts"]} == {r["id"] for r in rows}
            and len(case["observed_posts"]) == len(rows),
            "POST/list discrepancy",
        )
    if name != "A":
        require(
            case["matched"] == {r["ablate_operation_id"]: r["id"] for r in rows},
            "Receipt/refund discrepancy",
        )


def safe_error(exc: Exception) -> str:
    if isinstance(exc, CheckFailed) or re.fullmatch(r"Stripe HTTP [0-9]{3}", str(exc)):
        return str(exc)
    if isinstance(exc, StripeSafetyError):
        return "Rejected credential or unsafe Stripe configuration"
    return type(exc).__name__


async def run(directory: Path, port: int | None = None) -> Row:
    run_id = uuid4().hex
    mode = "stripe_test_mode" if port is None else "contract_test_mock_stripe"
    state = directory / "stripe_runs" / run_id
    state.mkdir(parents=True)
    report = {
        "mode": mode,
        "run_id": run_id,
        "started_at": datetime.now(UTC).isoformat(),
        "status": "INCOMPLETE",
        "production_transactions": 0,
        "cases": {name: {"status": "NOT_RUN"} for name in CASES},
    }

    def save() -> None:
        data = json.dumps(report, indent=2) + "\n"
        for target in (state / "report.json", directory / f"{mode}_results.json"):
            tmp = target.with_suffix(f".{run_id}.tmp")
            tmp.write_text(data, encoding="utf8")
            tmp.replace(target)

    try:
        client = client_for(port)
    except (CheckFailed, StripeSafetyError) as exc:
        report.update(status="BLOCKED", blocker=safe_error(exc))
        save()
        return report
    seen = set()
    for name, case in report["cases"].items():
        ref = f"{run_id}-{name}"
        case.update(reference=ref, status="RUNNING", failures=[])
        save()
        try:
            created = client.create_test_payment(ref)
            pi = created["id"]
            require(
                created.get("livemode") is False
                and re.fullmatch(r"pi_[A-Za-z0-9_]+", pi)
                and pi not in seen,
                "Invalid or reused test payment",
            )
            seen.add(pi)
            case["payment"] = verify_payment(client, pi, ref)
            case["baseline"] = snapshot(client, pi)["data"]
            require(not case["baseline"], "Preexisting refunds on fresh test payment")
            save()
            await experiment(name, client, port, state / f"{name}.sqlite", case)
        except Exception as exc:
            case["failures"].append(safe_error(exc))
        if "payment" in case:
            try:
                rows = snapshot(client, case["payment"]["id"])["data"]
                case.update(
                    refunds=rows,
                    refund_count=len(rows),
                    total_refunded_cents=sum(
                        row["amount"] for row in rows if row["status"] == "succeeded"
                    ),
                )
                if "operations" in case:
                    evaluate(name, case)
            except Exception as exc:
                case["failures"].append(safe_error(exc))
        case["status"] = "FAIL" if case["failures"] else "PASS"
        save()
    report["status"] = (
        "PASS" if all(case["status"] == "PASS" for case in report["cases"].values()) else "FAIL"
    )
    save()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mock", action="store_true", help="Use loopback and synthetic keys only")
    options = parser.parse_args()
    if options.mock:
        from benchmarks.stripe_mock import start_mock_stripe_server

        server, _ = start_mock_stripe_server()
        try:
            report = asyncio.run(run(RESULTS, server.server_port))
        finally:
            server.shutdown()
            server.server_close()
    else:
        report = asyncio.run(run(RESULTS))
    print(report["mode"], report["status"], report.get("blocker", ""))
    for name, case in report["cases"].items():
        print(name, case["status"], case.get("refund_count"), case.get("failures", []))
    return {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
