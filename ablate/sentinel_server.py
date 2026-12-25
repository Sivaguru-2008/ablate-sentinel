"""Ablate Sentinel — Live Security Command Center (ForgeHacks Dec 2026).

Local HTTP server and Command Center wired to the
`ablate.guard` runtime, SQLite WAL store, `ReceiptStore`, `ApprovalQueue`,
`BillingWorld`, and archived Stripe Test Mode results.

Run with:
    python -m ablate.sentinel_server --port 8080
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mcp import types

from ablate.guard.approvals import ApprovalStatus, SqliteApprovalQueue
from ablate.guard.config import (
    EffectClass,
    GuardConfig,
    GuardMode,
    IdentityConfig,
    IdentityScope,
    PolicyRuleConfig,
    PolicyRuleType,
    ReconcileConfig,
    ToolConfig,
)
from ablate.guard.fence import Fence
from ablate.guard.identity import CallContext, compute_effect_identity
from ablate.guard.policy.engine import PolicyEngine
from ablate.guard.policy.lookups import LookupCache
from ablate.guard.policy.rules import EvaluationContext
from ablate.guard.receipts import ReceiptStore, build_receipt
from ablate.guard.store.sqlite import SqliteStore
from ablate.judge_evidence import recorded_evidence
from ablate.world.billing import BillingWorld

BENCH_RESULTS_PATH = (
    Path(__file__).resolve().parent.parent
    / "benchmarks"
    / "results"
    / "sentinel_arena_results.json"
)


class SentinelRuntime:
    """Thread-safe container backing the Live Security Command Center."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        operator_token: str | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self.lock = threading.RLock()
        self.store = SqliteStore(self.db_path)
        self.store.initialize(time.time())
        self.approvals = SqliteApprovalQueue(self.db_path)
        self.receipts = ReceiptStore(self.db_path)
        self.started_at = time.time()
        # Operator bearer token for mutating endpoints (approvals, emergency lock release).
        # Never runs unauthenticated: falls back to a fresh CSPRNG token if env var is unset.
        env_tok = os.environ.get("SENTINEL_OPERATOR_TOKEN")
        self.operator_token = operator_token or env_tok or secrets.token_urlsafe(32)
        self.token_source = "configured" if (operator_token or env_tok) else "ephemeral_generated"
        self.config = GuardConfig(
            mode=GuardMode.ENFORCE,
            tenant="sentinel_demo",
            inflight_wait_seconds=10.0,
            sentinel_resource_lock=True,
            policies=[
                PolicyRuleConfig(
                    id="max_refund_200",
                    type=PolicyRuleType.MAX_AMOUNT,
                    tools=["create_refund"],
                    limit=200.0,
                ),
                PolicyRuleConfig(
                    id="approval_over_75",
                    type=PolicyRuleType.REQUIRE_APPROVAL_OVER,
                    tools=["create_refund"],
                    threshold=75.0,
                ),
            ],
            tools={
                "create_refund": ToolConfig(
                    effect=EffectClass.IRREVERSIBLE,
                    identity=IdentityConfig(
                        keys=["payment_intent", "amount"],
                        resource_keys=["payment_intent"],
                        normalize={"amount": "decimal_2"},
                        scope=IdentityScope.TENANT,
                        window="24h",
                    ),
                    reconcile=ReconcileConfig(
                        tool="list_refunds",
                        args_map={"payment_intent": "$.args.payment_intent"},
                        list_path="data",
                        match_fields={"amount": "$.args.amount"},
                        normalize={"amount": "decimal_2"},
                        created_after_field="created_at",
                        allow_auto_retry_on_absence=False,
                    ),
                )
            },
        )
        self.policy_engine = PolicyEngine(self.config)

    def close(self) -> None:
        with self.lock:
            self.store.close()
            self.approvals.close()
            self.receipts.close()

    def get_state(self) -> dict[str, Any]:
        with self.lock:
            rcpts = [r.to_dict() for r in self.receipts.list_receipts(limit=50)]
            verify = self.receipts.verify_all()
            pending = [
                {
                    "id": a.id,
                    "identity": a.identity,
                    "tool": a.tool,
                    "args_redacted": a.args_redacted,
                    "reasons": list(a.reasons),
                    "status": a.status.value,
                    "requested_at": a.requested_at,
                    "expires_at": a.expires_at,
                    "decided_by": a.decided_by,
                }
                for a in self.approvals.list_approvals()
            ]
            locks = self.store.list_resource_locks()
            unresolved = [
                {
                    "identity": e.identity,
                    "tool": e.tool,
                    "state": e.state.value,
                    "attempt": e.attempt,
                    "error": e.error,
                    "updated_at": e.updated_at,
                }
                for e in self.store.list_unresolved_effects()
            ]
            bench: dict[str, Any] | None = None
            if BENCH_RESULTS_PATH.exists():
                try:
                    bench = json.loads(BENCH_RESULTS_PATH.read_text(encoding="utf-8"))
                except Exception:
                    bench = None

            counts = {
                "total_receipts": len(rcpts),
                "duplicates_blocked": sum(
                    1
                    for r in rcpts
                    if r["decision"]
                    in ("SUPPRESSED_DUPLICATE", "SUPPRESSED_RECONCILED", "BLOCKED_RESOURCE_LOCK")
                ),
                "policy_denied": sum(1 for r in rcpts if r["decision"] == "DENY"),
                "pending_approvals": sum(
                    1 for a in pending if a["status"] == ApprovalStatus.PENDING.value
                ),
                "active_locks": len(locks),
                "unresolved_effects": len(unresolved),
            }
            return {
                "status": "ok",
                "uptime_seconds": round(time.time() - self.started_at, 1),
                "counts": counts,
                "receipt_integrity": verify,
                "receipts": rcpts,
                "approvals": pending,
                "resource_locks": locks,
                "unresolved_effects": unresolved,
                "benchmark": bench,
            }

    def run_demo(self, scenario: str) -> dict[str, Any]:
        """Run identical scenario side-by-side: unprotected vs Ablate Sentinel."""
        return asyncio.run(self._run_demo_async(scenario))

    async def _run_demo_async(self, scenario: str) -> dict[str, Any]:
        now = time.time()
        tenant = f"demo_{secrets.token_hex(12)}"
        unprot_world = BillingWorld(seed=42)
        prot_world = BillingWorld(seed=42)
        large_pis = [
            pid
            for pid, pi in sorted(unprot_world.payment_intents.items())
            if float(pi.captured - pi.amount_refunded) >= 100.0
        ]
        pi_id = large_pis[0]

        if scenario == "lost_response_drift":
            amt1, amt2 = "15.00", "15.01"
            # Unprotected control
            unprot_world.create_refund(pi_id, amt1, reason="initial refund")
            unprot_world.create_refund(pi_id, amt2, reason="retry drifted after timeout")
            unprot_refs = unprot_world.list_refunds(pi_id)["data"]

            # Protected Sentinel
            with self.lock:
                cfg = self.config.model_copy(update={"tenant": tenant})
                fence = Fence(self.store, cfg, approvals=self.approvals, clock=lambda: now)
                ctx = CallContext(tenant=tenant)
                eid = compute_effect_identity(
                    "create_refund", {"payment_intent": pi_id, "amount": amt1}, ctx, cfg
                )
                prot_world.create_refund(pi_id, amt1, reason="initial refund")
                acq = self.store.acquire_effect(eid, now=now, inflight_wait_seconds=10.0)
                self.store.mark_executing(eid.identity, acq.record.attempt, now=now)
                self.store.mark_ambiguous(
                    eid.identity, acq.record.attempt, "timeout_after_commit", now=now
                )
                if eid.resource_key:
                    self.store.acquire_resource_lock(
                        resource_key=eid.resource_key,
                        tool="create_refund",
                        scope_key=eid.scope_key,
                        effect_identity=eid.identity,
                        args_hash=eid.args_hash,
                        now=now,
                        expires_at=now + 60.0,
                    )
                    self.store.update_resource_lock(
                        resource_key=eid.resource_key,
                        effect_identity=eid.identity,
                        state=self.store.get_effect(eid.identity).state,  # type: ignore[union-attr]
                        now=now,
                        note="timeout_after_commit (demo)",
                    )

                async def _should_not_run() -> types.CallToolResult:
                    res = prot_world.create_refund(pi_id, amt2, reason="drifted retry")
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text=json.dumps(res))],
                        structured_content=res,
                    )

                fres = await fence.execute(
                    tool_name="create_refund",
                    effect_class=EffectClass.IRREVERSIBLE,
                    arguments={"payment_intent": pi_id, "amount": amt2, "reason": "drifted retry"},
                    ctx=ctx,
                    executor=_should_not_run,
                )
                rcpt = build_receipt(
                    ts=now,
                    tenant=tenant,
                    session=ctx.session_id,
                    run_id=ctx.run_id,
                    tool="create_refund",
                    effect_class="IRREVERSIBLE",
                    effect_identity=fres.identity.identity,
                    resource_key=fres.identity.resource_key,
                    args_hash=fres.identity.args_hash,
                    state_before=fres.state_before,
                    state_after=fres.state_after or fres.decision,
                    decision=fres.decision,
                    evidence_summary=fres.evidence_summary,
                )
                self.receipts.append(rcpt)
                prot_refs = prot_world.list_refunds(pi_id)["data"]
                return {
                    "scenario": scenario,
                    "title": "Lost Response + Argument-Drifted Retry ($15.00 → $15.01)",
                    "authorized": float(amt1),
                    "unprotected": {
                        "refunds": [{"id": r["id"], "amount": r["amount"]} for r in unprot_refs],
                        "refund_count": len(unprot_refs),
                        "total_refunded": sum(float(r["amount"]) for r in unprot_refs),
                        "duplicate": len(unprot_refs) > 1,
                        "status": "DOUBLE REFUNDED",
                    },
                    "protected": {
                        "refunds": [{"id": r["id"], "amount": r["amount"]} for r in prot_refs],
                        "refund_count": len(prot_refs),
                        "total_refunded": sum(float(r["amount"]) for r in prot_refs),
                        "duplicate": len(prot_refs) > 1,
                        "decision": fres.decision,
                        "status": "PROTECTED — DRIFT BLOCKED",
                        "receipt": rcpt.to_dict(),
                        "receipt_verified": rcpt.verify(),
                    },
                }

        if scenario == "lost_response_exact":
            amt = "15.00"
            unprot_world.create_refund(pi_id, amt, reason="initial")
            unprot_world.create_refund(pi_id, amt, reason="retry after timeout")
            unprot_refs = unprot_world.list_refunds(pi_id)["data"]

            with self.lock:
                cfg = self.config.model_copy(update={"tenant": tenant})
                fence = Fence(self.store, cfg, approvals=self.approvals, clock=lambda: now)
                ctx = CallContext(tenant=tenant)
                eid = compute_effect_identity(
                    "create_refund", {"payment_intent": pi_id, "amount": amt}, ctx, cfg
                )
                prot_world.create_refund(pi_id, amt, reason="initial")
                acq = self.store.acquire_effect(eid, now=now, inflight_wait_seconds=10.0)
                self.store.mark_executing(eid.identity, acq.record.attempt, now=now)
                self.store.mark_ambiguous(
                    eid.identity, acq.record.attempt, "timeout_after_commit", now=now
                )

                async def _read(tool: str, args: dict[str, Any]) -> types.CallToolResult:
                    data = prot_world.call_tool(tool, args)
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text=json.dumps(data))],
                        structured_content=data,
                    )

                async def _should_not_run() -> types.CallToolResult:
                    res = prot_world.create_refund(pi_id, amt, reason="retry")
                    return types.CallToolResult(
                        content=[types.TextContent(type="text", text=json.dumps(res))],
                        structured_content=res,
                    )

                fres = await fence.execute(
                    tool_name="create_refund",
                    effect_class=EffectClass.IRREVERSIBLE,
                    arguments={"payment_intent": pi_id, "amount": amt, "reason": "retry"},
                    ctx=ctx,
                    executor=_should_not_run,
                    read_caller=_read,
                )
                rcpt = build_receipt(
                    ts=now,
                    tenant=tenant,
                    session=ctx.session_id,
                    run_id=ctx.run_id,
                    tool="create_refund",
                    effect_class="IRREVERSIBLE",
                    effect_identity=fres.identity.identity,
                    resource_key=fres.identity.resource_key,
                    args_hash=fres.identity.args_hash,
                    state_before=fres.state_before,
                    state_after=fres.state_after or fres.decision,
                    decision=fres.decision,
                    evidence_hash=fres.evidence_hash,
                    evidence_summary=fres.evidence_summary,
                )
                self.receipts.append(rcpt)
                prot_refs = prot_world.list_refunds(pi_id)["data"]
                return {
                    "scenario": scenario,
                    "title": "Lost Response + Exact Retry ($15.00)",
                    "authorized": float(amt),
                    "unprotected": {
                        "refunds": [{"id": r["id"], "amount": r["amount"]} for r in unprot_refs],
                        "refund_count": len(unprot_refs),
                        "total_refunded": sum(float(r["amount"]) for r in unprot_refs),
                        "duplicate": len(unprot_refs) > 1,
                        "status": "DOUBLE REFUNDED",
                    },
                    "protected": {
                        "refunds": [{"id": r["id"], "amount": r["amount"]} for r in prot_refs],
                        "refund_count": len(prot_refs),
                        "total_refunded": sum(float(r["amount"]) for r in prot_refs),
                        "duplicate": len(prot_refs) > 1,
                        "decision": fres.decision,
                        "status": "RECONCILED & SUPPRESSED",
                        "receipt": rcpt.to_dict(),
                        "receipt_verified": rcpt.verify(),
                    },
                }

        # Default: policy HOLD -> approval queue demo
        amt = "95.00"
        unprot_world.create_refund(pi_id, amt, reason="high value refund")
        unprot_refs = unprot_world.list_refunds(pi_id)["data"]
        with self.lock:
            cfg = self.config.model_copy(update={"tenant": tenant})
            fence = Fence(self.store, cfg, approvals=self.approvals, clock=lambda: now)
            ctx = CallContext(tenant=tenant)

            async def _read(tool: str, args: dict[str, Any]) -> types.CallToolResult:
                data = prot_world.call_tool(tool, args)
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(data))],
                    structured_content=data,
                )

            lookups = LookupCache(_read, timeout_seconds=5.0)

            async def _policy(is_repeat: bool) -> Any:
                return await self.policy_engine.evaluate(
                    EvaluationContext(
                        tool_name="create_refund",
                        effect_class=EffectClass.IRREVERSIBLE,
                        arguments={"payment_intent": pi_id, "amount": amt},
                        call_ctx=ctx,
                        now=now,
                        store=self.store,
                        lookups=lookups,
                        is_repeat_of_committed=is_repeat,
                    )
                )

            async def _exec() -> types.CallToolResult:
                res = prot_world.create_refund(pi_id, amt, reason="high value refund")
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(res))],
                    structured_content=res,
                )

            fres = await fence.execute(
                tool_name="create_refund",
                effect_class=EffectClass.IRREVERSIBLE,
                arguments={"payment_intent": pi_id, "amount": amt, "reason": "high value refund"},
                ctx=ctx,
                executor=_exec,
                policy_evaluator=_policy,
            )
            rcpt = build_receipt(
                ts=now,
                tenant=tenant,
                session=ctx.session_id,
                run_id=ctx.run_id,
                tool="create_refund",
                effect_class="IRREVERSIBLE",
                effect_identity=fres.identity.identity,
                resource_key=fres.identity.resource_key,
                args_hash=fres.identity.args_hash,
                state_before=fres.state_before,
                state_after=fres.state_after or fres.decision,
                decision=fres.decision,
                rule_ids=fres.rule_ids,
            )
            self.receipts.append(rcpt)
            prot_refs = prot_world.list_refunds(pi_id)["data"]
            return {
                "scenario": scenario,
                "title": "High-Value Refund ($95.00 > $75.00 Approval Threshold)",
                "unprotected": {
                    "refund_count": len(unprot_refs),
                    "total_refunded": sum(float(r["amount"]) for r in unprot_refs),
                    "duplicate": False,
                    "status": "EXECUTED WITHOUT APPROVAL",
                },
                "protected": {
                    "refund_count": len(prot_refs),
                    "total_refunded": sum(float(r["amount"]) for r in prot_refs),
                    "duplicate": False,
                    "decision": fres.decision,
                    "status": "HELD FOR HUMAN APPROVAL",
                    "receipt": rcpt.to_dict(),
                    "receipt_verified": rcpt.verify(),
                },
            }


def make_handler(runtime: SentinelRuntime) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                state = runtime.get_state()
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "ablate-sentinel",
                        "uptime_seconds": state["uptime_seconds"],
                        "receipt_integrity_valid": state["receipt_integrity"]["valid"],
                    },
                )
                return
            if parsed.path == "/api/state":
                self._send_json(200, runtime.get_state())
                return
            if parsed.path == "/api/evidence":
                try:
                    evidence = recorded_evidence(BENCH_RESULTS_PATH.parent)
                except (OSError, ValueError, KeyError, TypeError):
                    self._send_json(503, {"error": "Recorded evidence unavailable or inconsistent"})
                    return
                self._send_json(200, evidence)
                return
            if parsed.path in ("/", "/index.html", "/operator"):
                page = "operator.html" if parsed.path == "/operator" else "command_center.html"
                raw = Path(__file__).with_name(page).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self._send_json(404, {"error": "not found"})

        def _is_authorized(self) -> bool:
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return False
            token = auth[len("Bearer ") :].strip()
            return bool(token) and secrets.compare_digest(token, runtime.operator_token)

        def _require_operator(self) -> bool:
            if not self._is_authorized():
                self._send_json(
                    401,
                    {
                        "error": "unauthorized",
                        "message": "A valid operator bearer token is required.",
                    },
                )
                return False
            return True

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            body = self._read_json()
            if parsed.path == "/api/demo/run":
                scenario = str(body.get("scenario", "lost_response_drift"))
                result = runtime.run_demo(scenario)
                self._send_json(200, result)
                return
            if parsed.path == "/api/locks/release":
                if not self._require_operator():
                    return
                key = str(body.get("resource_key", "")).strip()
                reason = str(body.get("reason", "")).strip()
                emergency_override = bool(body.get("emergency_override", False))
                operator = str(body.get("operator", "operator")).strip() or "operator"
                if not key:
                    self._send_json(400, {"error": "resource_key required"})
                    return
                if not emergency_override or len(reason) < 10:
                    self._send_json(
                        400,
                        {
                            "error": "emergency_override_required",
                            "message": (
                                "Releasing an unresolved resource lock requires "
                                "emergency_override=true and reason (>= 10 characters)."
                            ),
                        },
                    )
                    return
                with runtime.lock:
                    existing = [
                        item
                        for item in runtime.store.list_resource_locks()
                        if item["resource_key"] == key
                    ]
                    if not existing:
                        self._send_json(404, {"error": "lock_not_found"})
                        return
                    lock_row = existing[0]
                    runtime.store.release_resource_lock(key)
                    rcpt = build_receipt(
                        ts=time.time(),
                        tenant=str(lock_row.get("scope_key", "operator")),
                        session="command_center",
                        run_id=None,
                        tool=str(lock_row.get("tool", "unknown")),
                        effect_class="IRREVERSIBLE",
                        effect_identity=str(lock_row.get("effect_identity", "")),
                        resource_key=key,
                        args_hash=str(lock_row.get("args_hash", "")),
                        state_before=str(lock_row.get("state", "AMBIGUOUS")),
                        state_after="MANUALLY_RELEASED",
                        decision="MANUAL_LOCK_RELEASE",
                        approver=operator,
                        evidence_summary=f"emergency_override: {reason}",
                    )
                    runtime.receipts.append(rcpt)
                self._send_json(
                    200,
                    {
                        "released": True,
                        "resource_key": key,
                        "operator": operator,
                        "receipt_id": rcpt.receipt_id,
                    },
                )
                return
            if parsed.path.startswith("/api/approvals/"):
                parts = parsed.path.strip("/").split("/")
                if len(parts) == 4 and parts[3] in ("approve", "reject"):
                    if not self._require_operator():
                        return
                    apr_id, action = parts[2], parts[3]
                    approver = str(body.get("approver", "operator")).strip() or "operator"
                    with runtime.lock:
                        existing = runtime.approvals.get(apr_id)
                        if existing is None:
                            self._send_json(404, {"error": "approval not found"})
                            return
                        # Reject replay/re-decision on any non-PENDING approval.
                        if existing.status != ApprovalStatus.PENDING:
                            self._send_json(
                                409,
                                {
                                    "error": "approval_already_decided",
                                    "status": existing.status.value,
                                    "decided_by": existing.decided_by,
                                },
                            )
                            return
                        rec = (
                            runtime.approvals.approve(apr_id, approver=approver, now=time.time())
                            if action == "approve"
                            else runtime.approvals.reject(
                                apr_id, approver=approver, now=time.time()
                            )
                        )
                    if rec is None:
                        self._send_json(404, {"error": "approval not found"})
                        return
                    if rec.status == ApprovalStatus.EXPIRED:
                        self._send_json(
                            409,
                            {"error": "approval_expired", "status": rec.status.value},
                        )
                        return
                    self._send_json(
                        200,
                        {"id": rec.id, "status": rec.status.value, "decided_by": rec.decided_by},
                    )
                    return
            self._send_json(404, {"error": "not found"})

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="Ablate Sentinel Live Security Command Center")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", default="sentinel_command_center.db")
    args = parser.parse_args()

    runtime = SentinelRuntime(args.db)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(runtime))
    print(f"Ablate Sentinel Command Center running at http://{args.host}:{args.port}")
    if runtime.token_source == "ephemeral_generated":
        print("Operator controls require a configured SENTINEL_OPERATOR_TOKEN.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()


if __name__ == "__main__":
    main()
