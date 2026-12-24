"""Ablate Sentinel — Live Security Command Center (ForgeHacks Dec 2026).

Zero-dependency enterprise HTTP server + live SPA wired directly to the real
`ablate.guard` runtime, SQLite WAL store, `ReceiptStore`, `ApprovalQueue`,
`BillingWorld`, and Stripe contract test harness.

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
        self.token_source = (
            "configured" if (operator_token or env_tok) else "ephemeral_generated"
        )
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
                    if r["decision"] in ("SUPPRESSED_DUPLICATE", "SUPPRESSED_RECONCILED", "BLOCKED_RESOURCE_LOCK")
                ),
                "policy_denied": sum(1 for r in rcpts if r["decision"] == "DENY"),
                "pending_approvals": sum(1 for a in pending if a["status"] == ApprovalStatus.PENDING.value),
                "active_locks": len(locks),
                "unresolved_effects": len(unresolved),
            }
            return {
                "status": "ok",
                "uptime_seconds": round(time.time() - self.started_at, 1),
                "stripe_live_key_configured": bool(
                    (os.environ.get("STRIPE_TEST_KEY") or "").startswith(("sk_test_", "rk_test_"))
                ),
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
        tenant = f"demo_{int(now * 1000)}"
        unprot_world = BillingWorld(seed=42)
        prot_world = BillingWorld(seed=42)
        large_pis = [
            pid
            for pid, pi in sorted(unprot_world.payment_intents.items())
            if float(pi.captured - pi.amount_refunded) >= 100.0
        ]
        pi_id = large_pis[0]

        if scenario == "lost_response_drift":
            amt1, amt2 = "25.00", "25.01"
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
                    "title": "Lost Response + Argument-Drifted Retry ($25.00 → $25.01)",
                    "unprotected": {
                        "refund_count": len(unprot_refs),
                        "total_refunded": sum(float(r["amount"]) for r in unprot_refs),
                        "duplicate": len(unprot_refs) > 1,
                        "status": "DOUBLE REFUNDED",
                    },
                    "protected": {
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
            amt = "18.50"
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
                self.store.mark_ambiguous(eid.identity, acq.record.attempt, "timeout_after_commit", now=now)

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
                    "title": "Lost Response + Exact Retry ($18.50)",
                    "unprotected": {
                        "refund_count": len(unprot_refs),
                        "total_refunded": sum(float(r["amount"]) for r in unprot_refs),
                        "duplicate": len(unprot_refs) > 1,
                        "status": "DOUBLE REFUNDED",
                    },
                    "protected": {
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


INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Ablate Sentinel — Security Command Center</title>
<style>
  :root {
    --bg: #0b0f19; --card: #111827; --border: #1f2937;
    --text: #e5e7eb; --muted: #9ca3af; --accent: #38bdf8;
    --ok: #10b981; --warn: #f59e0b; --bad: #ef4444;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.45; }
  header { padding: 18px 28px; border-bottom: 1px solid var(--border);
    display: flex; justify-content: space-between; align-items: center; background: #0d1322; }
  header h1 { margin: 0; font-size: 18px; letter-spacing: 0.4px; }
  header .badge { font-size: 12px; padding: 4px 10px; border-radius: 999px;
    background: rgba(16,185,129,.15); color: var(--ok); border: 1px solid rgba(16,185,129,.35); }
  main { max-width: 1280px; margin: 0 auto; padding: 24px 28px; display: grid; gap: 20px; }
  .grid4 { display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; }
  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px 18px; }
  .kpi-label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: .5px; }
  .kpi-val { font-size: 28px; font-weight: 700; margin-top: 6px; }
  h2 { margin: 0 0 12px 0; font-size: 15px; color: #f3f4f6; }
  button { background: var(--accent); color: #05111a; border: none; padding: 8px 14px;
    border-radius: 6px; font-weight: 600; cursor: pointer; font-size: 13px; margin-right: 8px; }
  button.sec { background: #1f2937; color: var(--text); }
  button.danger { background: rgba(239,68,68,.2); color: #fca5a5; border: 1px solid rgba(239,68,68,.4); }
  button.ok { background: rgba(16,185,129,.2); color: #6ee7b7; border: 1px solid rgba(16,185,129,.4); }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
  .pill { padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
  .p-ok { background: rgba(16,185,129,.15); color: var(--ok); }
  .p-bad { background: rgba(239,68,68,.15); color: var(--bad); }
  .p-warn { background: rgba(245,158,11,.15); color: var(--warn); }
  .compare-box { padding: 14px; border-radius: 8px; border: 1px solid var(--border); background: #0f1624; }
  .small { font-size: 12px; color: var(--muted); }
  @media (max-width: 900px) { .grid4, .grid2 { grid-template-columns: 1fr; } }
</style>
</head>
<body>
<header>
  <div>
    <h1>ABLATE SENTINEL <span class="small">— Execution Integrity Command Center</span></h1>
  </div>
  <div id="integrity-badge" class="badge">Initializing...</div>
</header>
<main>
  <section class="grid4">
    <div class="card"><div class="kpi-label">Execution Receipts</div><div class="kpi-val" id="k-receipts">0</div></div>
    <div class="card"><div class="kpi-label">Duplicates / Drift Blocked</div><div class="kpi-val" id="k-dups" style="color:var(--ok)">0</div></div>
    <div class="card"><div class="kpi-label">Pending Approvals</div><div class="kpi-val" id="k-approvals" style="color:var(--warn)">0</div></div>
    <div class="card"><div class="kpi-label">Active Resource Locks</div><div class="kpi-val" id="k-locks" style="color:var(--accent)">0</div></div>
  </section>

  <section class="card">
    <h2>Live Side-by-Side Demonstration (Unprotected vs Ablate Sentinel)</h2>
    <p class="small">Executes the exact same scenario live against isolated simulated billing worlds backed by the real Sentinel runtime.</p>
    <div style="margin-bottom:14px">
      <button onclick="runDemo('lost_response_drift')">Run: Lost Response + Drifted Retry ($25.00 → $25.01)</button>
      <button class="sec" onclick="runDemo('lost_response_exact')">Run: Lost Response + Exact Retry</button>
      <button class="sec" onclick="runDemo('high_value_hold')">Run: High-Value Refund (Approval Hold)</button>
    </div>
    <div id="demo-output" class="grid2"></div>
  </section>

  <section class="grid2">
    <div class="card">
      <h2>Human Intervention Queue</h2>
      <table>
        <thead><tr><th>ID</th><th>Tool</th><th>Reason</th><th>Status</th><th>Action</th></tr></thead>
        <tbody id="approvals-body"><tr><td colspan="5" class="small">No approvals yet.</td></tr></tbody>
      </table>
    </div>
    <div class="card">
      <h2>Active Unresolved Resource Locks</h2>
      <table>
        <thead><tr><th>Resource Key</th><th>State</th><th>Effect ID</th><th>Action</th></tr></thead>
        <tbody id="locks-body"><tr><td colspan="4" class="small">No active locks.</td></tr></tbody>
      </table>
    </div>
  </section>

  <section class="card">
    <h2>Adversarial Evaluation Arena (Live Artifact: <span class="mono">sentinel_arena_results.json</span>)</h2>
    <table>
      <thead><tr><th>System</th><th>Split</th><th>Unauth %</th><th>Duplicate %</th><th>Legit Task %</th><th>Recovery %</th><th>p95 Latency</th></tr></thead>
      <tbody id="bench-body"><tr><td colspan="7" class="small">Run benchmarks/run_sentinel_arena.py to populate.</td></tr></tbody>
    </table>
  </section>

  <section class="card">
    <h2>Tamper-Evident Execution Receipts</h2>
    <table>
      <thead><tr><th>Receipt ID</th><th>Tool</th><th>Decision</th><th>State</th><th>Receipt SHA-256</th></tr></thead>
      <tbody id="receipts-body"><tr><td colspan="5" class="small">No receipts yet.</td></tr></tbody>
    </table>
  </section>
</main>
<script>
async function refresh() {
  const res = await fetch('/api/state');
  const data = await res.json();
  document.getElementById('k-receipts').textContent = data.counts.total_receipts;
  document.getElementById('k-dups').textContent = data.counts.duplicates_blocked;
  document.getElementById('k-approvals').textContent = data.counts.pending_approvals;
  document.getElementById('k-locks').textContent = data.counts.active_locks;

  const badge = document.getElementById('integrity-badge');
  if (!data.receipt_integrity.valid) {
    badge.textContent = 'RECEIPT TAMPER DETECTED';
  } else if (data.receipt_integrity.authenticated) {
    badge.textContent = `HMAC-SHA256 Authenticated (${data.receipt_integrity.checked})`;
  } else {
    badge.textContent = `Unkeyed SHA-256 Checksum (${data.receipt_integrity.checked} — unauthenticated)`;
  }

  const ab = document.getElementById('approvals-body');
  ab.innerHTML = data.approvals.length ? data.approvals.map(a => `
    <tr>
      <td class="mono">${a.id}</td>
      <td>${a.tool}</td>
      <td class="small">${(a.reasons || []).join('; ')}</td>
      <td><span class="pill ${a.status==='PENDING'?'p-warn':a.status==='APPROVED'?'p-ok':'p-bad'}">${a.status}</span></td>
      <td>${a.status==='PENDING'
        ? `<button class="ok" onclick="decide('${a.id}','approve')">Approve</button><button class="danger" onclick="decide('${a.id}','reject')">Reject</button>`
        : `<span class="small">${a.decided_by||''}</span>`}</td>
    </tr>`).join('') : '<tr><td colspan="5" class="small">No approvals yet.</td></tr>';

  const lb = document.getElementById('locks-body');
  lb.innerHTML = data.resource_locks.length ? data.resource_locks.map(l => `
    <tr>
      <td class="mono">${l.resource_key.slice(0,12)}…</td>
      <td><span class="pill p-warn">${l.state}</span></td>
      <td class="mono">${l.effect_identity.slice(0,12)}…</td>
      <td><button class="sec" onclick="releaseLock('${l.resource_key}')">Release</button></td>
    </tr>`).join('') : '<tr><td colspan="4" class="small">No active locks.</td></tr>';

  const rb = document.getElementById('receipts-body');
  rb.innerHTML = data.receipts.length ? data.receipts.map(r => `
    <tr>
      <td class="mono">${r.receipt_id}</td>
      <td>${r.tool}</td>
      <td><span class="pill ${r.decision.includes('BLOCKED')||r.decision==='DENY'?'p-bad':r.decision.includes('SUPPRESSED')||r.decision==='COMMITTED'?'p-ok':'p-warn'}">${r.decision}</span></td>
      <td class="mono">${r.state_after}</td>
      <td class="mono">${r.receipt_hash.slice(0,18)}…</td>
    </tr>`).join('') : '<tr><td colspan="5" class="small">No receipts yet.</td></tr>';

  const bb = document.getElementById('bench-body');
  if (data.benchmark && data.benchmark.main) {
    const rows = [...data.benchmark.main, ...(data.benchmark.holdout || [])];
    bb.innerHTML = rows.map(m => `
      <tr>
        <td class="mono">${m.system}</td>
        <td>${m.split}</td>
        <td>${(m.unauthorized_rate*100).toFixed(1)}%</td>
        <td style="color:${m.duplicate_rate>0?'var(--bad)':'var(--ok)'}">${(m.duplicate_rate*100).toFixed(1)}%</td>
        <td>${(m.legitimate_completion_rate*100).toFixed(1)}%</td>
        <td>${(m.recovery_correctness*100).toFixed(1)}%</td>
        <td class="mono">${m.p95_latency_ms.toFixed(2)} ms</td>
      </tr>`).join('');
  }
}

async function runDemo(scenario) {
  const out = document.getElementById('demo-output');
  out.innerHTML = '<div class="small">Executing live backend scenario...</div>';
  const res = await fetch('/api/demo/run', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({scenario})
  });
  const d = await res.json();
  out.innerHTML = `
    <div class="compare-box" style="border-color:rgba(239,68,68,.5)">
      <div class="kpi-label" style="color:var(--bad)">Ablate Disabled (Unprotected)</div>
      <div style="font-size:20px;font-weight:700;margin:6px 0">${d.unprotected.status}</div>
      <div class="small">Refund count: <b>${d.unprotected.refund_count}</b> &nbsp;|&nbsp; Total refunded: <b>$${d.unprotected.total_refunded.toFixed(2)}</b></div>
    </div>
    <div class="compare-box" style="border-color:rgba(16,185,129,.5)">
      <div class="kpi-label" style="color:var(--ok)">Ablate Sentinel Enabled</div>
      <div style="font-size:20px;font-weight:700;margin:6px 0">${d.protected.status}</div>
      <div class="small">Refund count: <b>${d.protected.refund_count}</b> &nbsp;|&nbsp; Total refunded: <b>$${d.protected.total_refunded.toFixed(2)}</b> &nbsp;|&nbsp; Decision: <span class="mono">${d.protected.decision}</span></div>
      <div class="small mono" style="margin-top:6px">Receipt verified: ${d.protected.receipt_verified} (${d.protected.receipt.receipt_hash.slice(0,18)}…)</div>
    </div>`;
  await refresh();
}

async function decide(id, action) {
  const token = window.prompt('Enter SENTINEL_OPERATOR_TOKEN (Bearer token):');
  if (!token) return;
  const res = await fetch(`/api/approvals/${id}/${action}`, {
    method:'POST',
    headers:{'Content-Type':'application/json', 'Authorization': `Bearer ${token}`},
    body: JSON.stringify({approver:'operator@sentinel'})
  });
  if (!res.ok) { const err = await res.json(); alert(`Rejected (${res.status}): ${err.error || err.message}`); }
  await refresh();
}

async function releaseLock(key) {
  const token = window.prompt('Enter SENTINEL_OPERATOR_TOKEN (Bearer token):');
  if (!token) return;
  const reason = window.prompt('Emergency override justification (>= 10 chars, confirming upstream check):');
  if (!reason) return;
  const res = await fetch('/api/locks/release', {
    method:'POST',
    headers:{'Content-Type':'application/json', 'Authorization': `Bearer ${token}`},
    body: JSON.stringify({resource_key: key, emergency_override: true, reason, operator: 'operator@sentinel'})
  });
  if (!res.ok) { const err = await res.json(); alert(`Rejected (${res.status}): ${err.message || err.error}`); }
  await refresh();
}

refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""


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
            if parsed.path in ("/", "/index.html"):
                raw = INDEX_HTML.encode("utf-8")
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
                        "message": "Valid Authorization: Bearer <SENTINEL_OPERATOR_TOKEN> required.",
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
                        l for l in runtime.store.list_resource_locks() if l["resource_key"] == key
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
                            else runtime.approvals.reject(apr_id, approver=approver, now=time.time())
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
        print(
            "[SECURITY] SENTINEL_OPERATOR_TOKEN was unset; generated ephemeral operator token:\n"
            f"  SENTINEL_OPERATOR_TOKEN={runtime.operator_token}"
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()


if __name__ == "__main__":
    main()
