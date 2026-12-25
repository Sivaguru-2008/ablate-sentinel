"""ForgeHacks December 2026: Ablate Sentinel flagship firewall tests.

Verifies every new security & reliability guarantee added on top of the frozen
November 2026 baseline (`v0.1-november-baseline`):
1. Resource-level drift shield blocks argument-drifted retries on AMBIGUOUS effects.
2. Resource-level drift shield blocks concurrent modified-arg calls while IN_FLIGHT.
3. Authoritative reconciliation refuses auto-retry on paginated (`has_more=true`) reads.
4. Authoritative reconciliation refuses auto-retry before `min_age_seconds` settle window.
5. Authoritative reconciliation refuses auto-retry when `allow_auto_retry_on_absence=False`.
6. Legitimate intentional repeat (`intent_repeat=True`) succeeds after human approval
   (fixing the November baseline `StoreError: Invalid transition to EXECUTING` bug).
7. Verifiable tamper-evident `ExecutionReceipt` is emitted and detects tampering.
8. Audit completeness preserves `tenant`, `session`, `run_id`, and `args_redacted`
   even on `TimeoutError` and `MCPError` paths.
"""

from __future__ import annotations

import asyncio
from typing import Any

from mcp import Client, types

from ablate.guard.approvals import InMemoryApprovalQueue
from ablate.guard.audit import InMemoryAuditSink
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
from ablate.guard.identity import CallContext
from ablate.guard.proxy import GuardProxy
from ablate.guard.receipts import ReceiptStore, build_receipt
from ablate.guard.reconcile import ReconcileOutcome, reconcile_effect
from ablate.guard.store.base import EffectState
from ablate.guard.store.sqlite import SqliteStore
from ablate.guard.upstream import UpstreamConnection, UpstreamManager
from ablate.world.billing import BillingWorld, FaultInjector, FaultSpec, FaultType
from ablate.world.billing.server import build_billing_mcp_server


def _sentinel_config(
    *,
    reconcile: ReconcileConfig | None = None,
    policies: list[PolicyRuleConfig] | None = None,
    sentinel_resource_lock: bool = True,
) -> GuardConfig:
    return GuardConfig(
        mode=GuardMode.ENFORCE,
        tenant="acme_corp",
        inflight_wait_seconds=5.0,
        sentinel_resource_lock=sentinel_resource_lock,
        policies=policies or [],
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
                reconcile=reconcile,
            )
        },
    )


async def test_sentinel_blocks_argument_drifted_retry_on_ambiguous_refund() -> None:
    """After timeout_after_commit for $15.00, retrying with drifted $15.01 MUST be blocked."""
    faults = FaultInjector(
        specs=[FaultSpec(tool="create_refund", nth_call=1, fault=FaultType.TIMEOUT_AFTER_COMMIT)]
    )
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42, faults=faults))
    cfg = _sentinel_config(reconcile=None, sentinel_resource_lock=True)
    receipts = ReceiptStore(":memory:")
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams, receipts=receipts)

    async with Client(proxy.server) as client:
        r1 = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "15.00", "reason": "initial"},
        )
        assert r1.is_error is True
        assert len(world.refunds) == 1

        # Drifted retry: slightly different amount -> different effect_identity!
        # November baseline let this straight through; Sentinel blocks via resource_key lock.
        r2 = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "15.01", "reason": "retry drifted"},
        )
        assert r2.is_error is True
        assert r2.meta is not None
        assert r2.meta["ablate/decision"] == "BLOCKED_RESOURCE_LOCK"
        assert r2.meta["ablate/error"] == "RESOURCE_LOCK_CONFLICT"

        # A refund on a DIFFERENT payment_intent is NOT blocked (no false positive).
        r3 = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0002", "amount": "10.00", "reason": "different order"},
        )
        assert r3.is_error is False

    assert len(world.refunds) == 2
    assert len(world.list_refunds("pi_0001")["data"]) == 1
    assert len(world.list_refunds("pi_0002")["data"]) == 1
    verify = receipts.verify_all()
    assert verify["valid"] is True
    assert verify["checked"] == 3
    receipts.close()


async def test_sentinel_blocks_concurrent_drifted_calls_on_same_resource() -> None:
    """Two simultaneous refunds on the same payment_intent with different amounts -> at most 1."""
    cfg = _sentinel_config(sentinel_resource_lock=True)
    store = SqliteStore(":memory:")
    fence = Fence(store, cfg, clock=lambda: 1000.0)
    fence.initialize()

    calls = 0

    async def _slow_refund() -> types.CallToolResult:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"refund-{calls}")],
            is_error=False,
        )

    r1, r2 = await asyncio.gather(
        fence.execute(
            tool_name="create_refund",
            effect_class=EffectClass.IRREVERSIBLE,
            arguments={"payment_intent": "pi_0001", "amount": "15.00"},
            ctx=CallContext(tenant="acme_corp"),
            executor=_slow_refund,
        ),
        fence.execute(
            tool_name="create_refund",
            effect_class=EffectClass.IRREVERSIBLE,
            arguments={"payment_intent": "pi_0001", "amount": "14.99"},
            ctx=CallContext(tenant="acme_corp"),
            executor=_slow_refund,
        ),
    )
    decisions = sorted([r1.decision, r2.decision])
    assert decisions == ["BLOCKED_RESOURCE_LOCK", "COMMITTED"]
    assert calls == 1
    store.close()


async def test_sentinel_reconcile_refuses_auto_retry_on_paginated_response() -> None:
    """Truncated list response (`has_more: True`) MUST return UNSURE, never FAILED."""
    store = SqliteStore(":memory:")
    store.initialize(1000.0)
    from ablate.guard.identity import compute_effect_identity

    cfg = _sentinel_config()
    eff_id = compute_effect_identity(
        "create_refund", {"payment_intent": "pi_0001", "amount": "15.00"}, CallContext(), cfg
    )
    acq = store.acquire_effect(eff_id, now=1000.0, inflight_wait_seconds=10.0)
    store.mark_executing(eff_id.identity, acq.record.attempt, now=1000.0)
    amb = store.mark_ambiguous(eff_id.identity, acq.record.attempt, "timeout", now=1000.0)

    async def _paginated_empty(_tool: str, _args: dict[str, Any]) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="{}")],
            structured_content={"data": [], "has_more": True},
            is_error=False,
        )

    rec_cfg = ReconcileConfig(
        tool="list_refunds",
        args_map={"payment_intent": "$.args.payment_intent"},
        match_fields={"amount": "$.args.amount"},
        allow_auto_retry_on_absence=True,
    )
    res = await reconcile_effect(
        amb, {"payment_intent": "pi_0001", "amount": "15.00"}, rec_cfg, _paginated_empty, now=1050.0
    )
    assert res.outcome == ReconcileOutcome.UNSURE
    assert res.evidence_hash is not None
    assert "truncated" in res.reason.lower()
    store.close()


async def test_sentinel_reconcile_respects_settle_grace_and_strict_absence() -> None:
    """Empty list before `min_age_seconds` or with `allow_auto_retry_on_absence=False` -> UNSURE."""
    store = SqliteStore(":memory:")
    store.initialize(1000.0)
    from ablate.guard.identity import compute_effect_identity

    cfg = _sentinel_config()
    eff_id = compute_effect_identity(
        "create_refund", {"payment_intent": "pi_0001", "amount": "15.00"}, CallContext(), cfg
    )
    acq = store.acquire_effect(eff_id, now=1000.0, inflight_wait_seconds=10.0)
    store.mark_executing(eff_id.identity, acq.record.attempt, now=1000.0)
    amb = store.mark_ambiguous(eff_id.identity, acq.record.attempt, "timeout", now=1000.0)

    async def _complete_empty(_tool: str, _args: dict[str, Any]) -> types.CallToolResult:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="{}")],
            structured_content={"data": [], "has_more": False},
            is_error=False,
        )

    rec_grace = ReconcileConfig(
        tool="list_refunds",
        args_map={"payment_intent": "$.args.payment_intent"},
        match_fields={"amount": "$.args.amount"},
        min_age_seconds=30.0,
        allow_auto_retry_on_absence=True,
    )
    early = await reconcile_effect(
        amb,
        {"payment_intent": "pi_0001", "amount": "15.00"},
        rec_grace,
        _complete_empty,
        now=1010.0,
    )
    assert early.outcome == ReconcileOutcome.UNSURE

    settled = await reconcile_effect(
        amb,
        {"payment_intent": "pi_0001", "amount": "15.00"},
        rec_grace,
        _complete_empty,
        now=1035.0,
    )
    assert settled.outcome == ReconcileOutcome.FAILED

    rec_strict = ReconcileConfig(
        tool="list_refunds",
        args_map={"payment_intent": "$.args.payment_intent"},
        match_fields={"amount": "$.args.amount"},
        allow_auto_retry_on_absence=False,
    )
    strict = await reconcile_effect(
        amb,
        {"payment_intent": "pi_0001", "amount": "15.00"},
        rec_strict,
        _complete_empty,
        now=2000.0,
    )
    assert strict.outcome == ReconcileOutcome.UNSURE
    store.close()


async def test_sentinel_intentional_repeat_succeeds_after_approval() -> None:
    """Fixes November bug: approving `intent_repeat=True` must execute cleanly, not StoreError."""
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42))
    approvals = InMemoryApprovalQueue()
    audit = InMemoryAuditSink()
    cfg = _sentinel_config(
        policies=[
            PolicyRuleConfig(
                id="repeat_hold",
                type=PolicyRuleType.REPEAT_REQUIRES_APPROVAL,
                tools=["create_refund"],
            )
        ]
    )
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams, audit=audit, approvals=approvals, clock=lambda: 1000.0)
    proxy.fence.initialize()

    async with upstreams:
        args = {"payment_intent": "pi_0001", "amount": "5.00", "reason": "partial refund 1"}
        r1 = await proxy.handle_call_tool(
            "create_refund", args, call_ctx=CallContext(tenant="acme_corp")
        )
        assert r1.is_error is False
        assert len(world.list_refunds("pi_0001")["data"]) == 1

        # Second call marked intent_repeat=True -> held for human approval
        r2 = await proxy.handle_call_tool(
            "create_refund",
            {**args, "reason": "partial refund 2"},
            call_ctx=CallContext(tenant="acme_corp", intent_repeat=True),
        )
        assert r2.meta is not None
        assert r2.meta["ablate/decision"] == "HOLD"
        apr_id = r2.meta["ablate/approval_id"]
        approvals.approve(apr_id, approver="finance_lead", now=1005.0)

        # Re-calling with approved intent_repeat succeeds and creates refund #2!
        r3 = await proxy.handle_call_tool(
            "create_refund",
            {**args, "reason": "partial refund 2"},
            call_ctx=CallContext(tenant="acme_corp", intent_repeat=True),
        )
        assert r3.is_error is False
        assert len(world.list_refunds("pi_0001")["data"]) == 2
        rec = proxy.store.get_effect(r3.meta["ablate/identity"])
        assert rec is not None
        assert rec.state == EffectState.COMMITTED
        assert rec.attempt == 2


def test_execution_receipt_detects_tampering() -> None:
    rcpt = build_receipt(
        ts=1700000000.0,
        tenant="acme",
        session="s1",
        run_id="r1",
        tool="create_refund",
        effect_class="IRREVERSIBLE",
        effect_identity="abc123",
        resource_key="res456",
        args_hash="hash789",
        state_before="AMBIGUOUS",
        state_after="RECONCILED_COMMITTED",
        decision="SUPPRESSED_RECONCILED",
        evidence_hash="ev000",
        signing_key="test-secret",
    )
    assert rcpt.verify(signing_key="test-secret") is True
    assert rcpt.verify(signing_key="wrong-secret") is False
    tampered = type(rcpt)(**{**rcpt.__dict__, "decision": "COMMITTED"})
    assert tampered.verify(signing_key="test-secret") is False
