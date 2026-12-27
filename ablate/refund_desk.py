"""Single-process local support workspace. All billing and identities are simulated."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from mcp import types
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ablate.guard.config import EffectClass
from ablate.guard.fence import Fence
from ablate.guard.identity import CallContext
from ablate.guard.policy.rules import EvaluationContext
from ablate.guard.receipts import build_receipt, compute_evidence_hash
from ablate.judge_evidence import recorded_evidence
from ablate.sentinel_server import BENCH_RESULTS_PATH, SentinelRuntime

STATIC = Path(__file__).with_name("desk")
PRODUCTS = [
    ("Everyday crew tee", "Sage · M", 1500),
    ("Studio headphones", "Graphite", 9500),
    ("Canvas carryall", "Natural", 3850),
    ("Cotton cap", "Ocean blue", 2400),
    ("Insulated bottle", "Coral · 750 ml", 3200),
    ("Court sneakers", "White · US 9", 12000),
]
SAMPLES = [
    (
        "Maya Chen",
        0,
        "Size issue",
        "I sent the green T-shirt back last week. The return shows delivered, "
        "but I never got a refund confirmation. Could you check?",
        "lost",
    ),
    (
        "Daniel Park",
        2,
        "Damaged item",
        "My tote arrived with a torn seam. The return has been accepted. "
        "Can you refund the original payment?",
        "new",
    ),
    (
        "Amara Ellis",
        1,
        "Defective item",
        "The left speaker stopped working. I returned the headphones and would prefer a refund.",
        "approval",
    ),
    (
        "Leo Martin",
        3,
        "Incorrect amount",
        "The refund amount in the follow-up looks a cent higher than what I paid. "
        "Could you verify it?",
        "changed",
    ),
    (
        "Priya Shah",
        4,
        "Changed mind",
        "I returned the bottle unopened. Please put the refund back on my card.",
        "new",
    ),
    (
        "Jamie Reed",
        5,
        "Size issue",
        "The shoes run small. Can I have a refund for the pair I returned?",
        "new",
    ),
]
SUCCESS = {"SUPPRESSED_RECONCILED", "COMMITTED", "SUPPRESSED_DUPLICATE"}


class Invalid(Exception):
    pass


def check(condition, message):
    if not condition:
        raise Invalid(message)


def clean(value, length):
    check(isinstance(value, str) and 0 < len(value.strip()) <= length, "Check the text fields.")
    return value.strip()


def money(cents):
    return f"{cents // 100}.{cents % 100:02d}"


def event(case, label, **extra):
    case["events"].append({"at": time.time(), "label": label, **extra})


class Desk:
    def __init__(self, path):
        self.runtime = SentinelRuntime(path)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.lock = asyncio.Lock()
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS desk_cases(
            owner TEXT NOT NULL, ref TEXT NOT NULL, body TEXT NOT NULL,
            PRIMARY KEY(owner, ref)
        );
        CREATE TABLE IF NOT EXISTS desk_ledger(
            payment TEXT PRIMARY KEY, body TEXT NOT NULL
        );
        """)
        config = self.runtime.config
        config.tools["create_refund"].reconcile.match_fields.update(
            {
                "payment_intent": "$.args.payment_intent",
                "operation": "$.args.operation",
                "status": "succeeded",
                "currency": "usd",
            }
        )

    def close(self):
        self.runtime.close()
        self.db.close()

    def cases(self, owner):
        rows = self.db.execute(
            "SELECT body FROM desk_cases WHERE owner=? ORDER BY rowid DESC", (owner,)
        )
        return [json.loads(row[0]) for row in rows]

    def save(self, owner, case):
        case["version"] += 1
        self.db.execute(
            "INSERT INTO desk_cases VALUES (?,?,?) ON CONFLICT(owner,ref) "
            "DO UPDATE SET body=excluded.body",
            (owner, case["ref"], json.dumps(case)),
        )

    def ledger(self, payment):
        row = self.db.execute("SELECT body FROM desk_ledger WHERE payment=?", (payment,)).fetchone()
        return json.loads(row[0]) if row else None

    def new(self, owner, data):
        ref = clean(data.get("ref"), 24).upper().lstrip("#")
        check(
            re.fullmatch(r"[A-Z0-9-]{1,22}", ref),
            "Use an order number with letters, digits or dashes.",
        )
        check(
            not self.db.execute(
                "SELECT 1 FROM desk_cases WHERE owner=? AND ref=?", (owner, ref)
            ).fetchone(),
            "This order is already in your inbox.",
        )
        product = data.get("product")
        check(type(product) is int and 0 <= product < len(PRODUCTS), "Select an item.")
        paid = data.get("paid")
        check(type(paid) is int and 0 < paid <= 1000000, "Check the original payment.")
        case = {
            "ref": ref,
            "name": clean(data.get("name"), 60),
            "product": product,
            "paid": paid,
            "amount": paid,
            "reason": clean(data.get("reason"), 80),
            "message": clean(data.get("message"), 1000),
            "payment": "pay_" + secrets.token_hex(8),
            "operation": "op_" + secrets.token_hex(8),
            "status": "new",
            "events": [],
            "version": 0,
        }
        event(case, "Request received")
        self.save(owner, case)
        return case

    async def seed(self, owner):
        for i in reversed(range(len(SAMPLES))):
            name, product, reason, note, mode = SAMPLES[i]
            case = self.new(
                owner,
                {
                    "ref": str(10482 - i),
                    "name": name,
                    "product": product,
                    "paid": PRODUCTS[product][2],
                    "reason": reason,
                    "message": note,
                },
            )
            if mode != "new":
                event(case, "Agent requested refund", amount=case["amount"])
                await self.execute(owner, case, case["amount"], mode in ("lost", "changed"))
                if mode == "changed":
                    await self.execute(owner, case, case["amount"] + 1, False)
                self.save(owner, case)

    async def execute(self, owner, case, cents, lose_reply):
        runtime = self.runtime
        payment = case["payment"]
        ctx = CallContext(tenant=owner, session_id=case["ref"], run_id=case["operation"])
        arguments = {
            "payment_intent": payment,
            "operation": case["operation"],
            "amount": money(cents),
            "reason": case["reason"],
        }
        irreversible = EffectClass.IRREVERSIBLE
        fence = Fence(runtime.store, runtime.config, approvals=runtime.approvals)

        async def read(tool, args):
            check(
                tool == "list_refunds" and args["payment_intent"] == payment,
                "Payment lookup mismatch.",
            )
            row = self.ledger(payment)
            return types.CallToolResult(
                content=[], structured_content={"data": [row] if row else []}
            )

        async def policy(repeat):
            return await runtime.policy_engine.evaluate(
                EvaluationContext(
                    tool_name="create_refund",
                    effect_class=irreversible,
                    arguments=arguments,
                    call_ctx=ctx,
                    now=time.time(),
                    store=runtime.store,
                    is_repeat_of_committed=repeat,
                )
            )

        async def write():
            # A status check can never cause a write, including after recovery or expiry.
            if case["status"] not in ("new", "approval", "denied") or cents > case["paid"]:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="Write refused")], is_error=True
                )
            row = self.ledger(payment)
            if not row:
                row = {
                    **arguments,
                    "id": "re_" + secrets.token_hex(6),
                    "currency": "usd",
                    "status": "succeeded",
                    "created_at": time.time(),
                }
                self.db.execute("INSERT INTO desk_ledger VALUES (?,?)", (payment, json.dumps(row)))
            if row["amount"] != arguments["amount"]:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="Amount conflict")], is_error=True
                )
            if lose_reply:
                return types.CallToolResult(
                    content=[
                        types.TextContent(type="text", text="Timeout after payment submission")
                    ],
                    is_error=True,
                )
            return types.CallToolResult(content=[], structured_content=row)

        result = await fence.execute(
            tool_name="create_refund",
            effect_class=irreversible,
            arguments=arguments,
            ctx=ctx,
            executor=write,
            read_caller=read,
            policy_evaluator=policy,
        )
        decision = result.decision
        receipt = build_receipt(
            ts=time.time(),
            tenant=owner,
            session=case["ref"],
            run_id=ctx.run_id,
            tool="create_refund",
            effect_class="IRREVERSIBLE",
            effect_identity=result.identity.identity,
            resource_key=result.identity.resource_key,
            args_hash=result.identity.args_hash,
            state_before=result.state_before,
            state_after=result.state_after or decision,
            decision=decision,
            rule_ids=result.rule_ids,
            approver=result.approver,
            evidence_hash=result.evidence_hash,
            evidence_summary=result.evidence_summary,
        )
        runtime.receipts.append(receipt)
        if decision in SUCCESS:
            row = self.ledger(payment)
            check(
                row and row["amount"] == money(cents) and row["operation"] == ctx.run_id,
                "Payment requires investigation.",
            )
            case.update(status="refunded", refund=row["id"])
            label = {
                "COMMITTED": "Refund issued",
                "SUPPRESSED_DUPLICATE": "Duplicate prevented",
                "SUPPRESSED_RECONCILED": "Original refund confirmed",
            }[decision]
        elif decision == "HOLD":
            case.update(
                status="approval", approval=result.call_result.structured_content["approval_id"]
            )
            label = "Sent for approval"
        elif decision == "AMBIGUOUS_TIMEOUT":
            case["status"] = "uncertain"
            label = "Confirmation timed out"
        elif decision == "BLOCKED_RESOURCE_LOCK":
            case.update(status="changed", changed=cents)
            label = "Changed retry blocked"
        elif decision == "DENY":
            case["status"] = "rejected" if case["status"] == "approval" else "denied"
            label = (
                "Approval declined or expired"
                if case["status"] == "rejected"
                else "Policy limit exceeded"
            )
        else:
            case["status"] = "uncertain"
            label = "Payment unresolved"
        event(case, label, amount=cents, receipt=receipt.to_dict())

    async def act(self, owner, data):
        action = data.get("action")
        if action == "create":
            return self.new(owner, data)
        case = next((c for c in self.cases(owner) if c["ref"] == data.get("ref")), None)
        check(
            case and case["version"] == data.get("version"),
            "This request has changed. Refresh the inbox before trying again.",
        )
        state = case["status"]
        if action != "note":
            audit = self.protection(owner, case, {}, annotate=False)
            check(
                audit["verified"] and all(audit["checks"].values()),
                "Payment verification failed. Refresh and review the records.",
            )
        if action == "submit" and state in ("new", "denied"):
            cents = data.get("amount")
            check(
                type(cents) is int and 0 < cents <= case["paid"],
                "The refund must be positive and within the payment amount.",
            )
            case["amount"] = cents
            case["lose"] = data.get("lose") is True
            event(case, "Refund requested", amount=cents)
            await self.execute(owner, case, cents, case["lose"])
        elif action == "reject" and state in ("new", "denied"):
            case["status"] = "rejected"
            event(case, "Request declined")
        elif action == "drift" and state == "uncertain":
            await self.execute(owner, case, case["amount"] + 1, False)
        elif action == "check" and state in ("uncertain", "changed", "refunded"):
            await self.execute(owner, case, case["amount"], False)
        elif action in ("approve", "reject") and state == "approval":
            queue = self.runtime.approvals
            decide = queue.approve if action == "approve" else queue.reject
            rec = decide(case["approval"], approver="Sandbox reviewer", now=time.time())
            check(rec is not None, "Approval request unavailable.")
            event(case, "Review · " + rec.status.value.title())
            await self.execute(owner, case, case["amount"], case.get("lose", False))
        elif action == "close" and state in ("refunded", "rejected"):
            case["reply"] = clean(data.get("reply"), 2000)
            case["status"] = "closed"
            event(case, "Reply saved · Case closed")
        elif action == "note" and state != "closed":
            event(case, "Internal note", note=clean(data.get("note"), 1000))
        else:
            raise Invalid("This action is no longer available. Refresh your inbox.")
        self.save(owner, case)
        return case

    def protection(self, owner, case, locks, *, annotate=True):
        """Read persisted proof independently of the case snapshot. Never trigger a write."""
        receipts = [event for event in case["events"] if "receipt" in event]
        verified = True
        for entry in receipts:
            snapshot = entry["receipt"]
            saved = self.runtime.receipts.get(snapshot.get("receipt_id", ""))
            matches = bool(
                saved
                and saved.tenant == owner
                and saved.session == case["ref"]
                and saved.run_id == case["operation"]
                and saved.verify()
                and saved.to_dict() == snapshot
            )
            verified = verified and matches
            if annotate:
                entry["verified"] = matches
        key = receipts[-1]["receipt"].get("resource_key") if receipts else None
        audit = {"lock": locks.get(key), "checks": {}, "verified": verified}
        # Reveal a settlement only after the guarded path has returned a refund.
        if case.get("refund") or case["status"] == "refunded":
            row = self.ledger(case["payment"]) or {}
            expected = {
                "payment_intent": case["payment"],
                "operation": case["operation"],
                "amount": money(case["amount"]),
                "currency": "usd",
                "status": "succeeded",
                "id": case.get("refund") or "",
            }
            checks = {k: row.get(k) == v for k, v in expected.items()}
            if not any(e["receipt"].get("decision") in SUCCESS for e in receipts):
                checks["receipt"] = False
            for entry in receipts:
                receipt = entry["receipt"]
                if receipt.get("decision") == "SUPPRESSED_RECONCILED":
                    checks["readback"] = verified and receipt.get(
                        "evidence_hash"
                    ) == compute_evidence_hash({"data": [row]})
            audit["checks"] = checks
        return audit

    def view(self, owner):
        cases = self.cases(owner)
        locks = {
            entry["resource_key"]: entry["state"]
            for entry in self.runtime.store.list_resource_locks()
            if entry["scope_key"] == f"tenant:{owner}"
        }
        for case in cases:
            case["protection"] = self.protection(owner, case, locks)
        return {
            "cases": cases,
            "products": PRODUCTS,
            "integrity": "HMAC-SHA256" if os.environ.get("ABLATE_RECEIPT_SECRET") else "SHA-256",
        }


def create_app(path, *, home_path="/"):
    @asynccontextmanager
    async def lifespan(app):
        app.state.desk = Desk(path)
        try:
            yield
        finally:
            app.state.desk.close()

    async def home(request):
        return FileResponse(
            STATIC / "index.html",
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'self'; object-src 'none'; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            },
        )

    def archive(request):
        try:
            data = recorded_evidence(BENCH_RESULTS_PATH.parent)
        except (OSError, KeyError, TypeError, ValueError):
            return JSONResponse({"error": "Test evidence unavailable or inconsistent."}, 503)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    async def api(request):
        desk = request.app.state.desk
        token = request.cookies.get("sentinel_desk")
        valid = bool(token and re.fullmatch("[0-9a-f]{64}", token))
        if not valid:
            token = secrets.token_hex(32)
        owner = hashlib.sha256(token.encode()).hexdigest()
        selected = None
        try:
            async with desk.lock:
                if request.method == "POST":
                    check(valid and request.headers.get("x-desk") == "1", "Reload the workspace.")
                    check(
                        request.headers.get("origin", str(request.base_url).rstrip("/"))
                        == str(request.base_url).rstrip("/"),
                        "Invalid origin.",
                    )
                    raw = await request.body()
                    check(len(raw) <= 16000, "Request too large.")
                    data = json.loads(raw)
                    check(isinstance(data, dict), "Invalid request.")
                    selected = (await desk.act(owner, data))["ref"]
                elif not desk.cases(owner):
                    await desk.seed(owner)
                response = JSONResponse(
                    {**desk.view(owner), "selected": selected},
                    headers={"Cache-Control": "no-store"},
                )
                if not valid:
                    response.set_cookie(
                        "sentinel_desk",
                        token,
                        httponly=True,
                        samesite="strict",
                        max_age=2592000,
                        path="/desk",
                    )
                return response
        except Invalid as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except (json.JSONDecodeError, UnicodeError):
            return JSONResponse({"error": "Invalid request."}, status_code=400)

    return Starlette(
        routes=[
            Route(home_path, home),
            Route("/recordings", archive),
            Route("/desk", api, methods=["GET", "POST"]),
            Mount("/ui", app=StaticFiles(directory=STATIC)),
        ],
        lifespan=lifespan,
        middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18854)
    parser.add_argument("--db", default="refund_desk.db")
    args = parser.parse_args()
    uvicorn.run(create_app(args.db), host="127.0.0.1", port=args.port, access_log=False)
