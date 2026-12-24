"""M7 & M8 exit tests: HOLD approval queue (inline wait + retry), CLI approvals,
and reverse-order compensation for runs (including NOT_COMPENSABLE refunds).
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

from click.testing import CliRunner
from mcp import Client

from ablate.cli import main
from ablate.guard.approvals import ApprovalStatus, InMemoryApprovalQueue, SqliteApprovalQueue
from ablate.guard.audit import InMemoryAuditSink
from ablate.guard.compensate import compensate_identity, compensate_run
from ablate.guard.config import (
    CompensateConfig,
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
from ablate.guard.identity import CallContext
from ablate.guard.proxy import GuardProxy
from ablate.guard.store.sqlite import SqliteStore
from ablate.guard.upstream import UpstreamConnection, UpstreamManager
from ablate.world.billing import BillingWorld
from ablate.world.billing.server import build_billing_mcp_server


def _hold_config(
    *,
    db_path: Path | None = None,
    approval_wait_seconds: float = 0.0,
) -> GuardConfig:
    store_cfg = (
        StoreConfig(backend="sqlite", sqlite_path=str(db_path))
        if db_path is not None
        else StoreConfig()
    )
    return GuardConfig(
        mode=GuardMode.ENFORCE,
        approval_wait_seconds=approval_wait_seconds,
        store=store_cfg,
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
                id="hold_over_50",
                type=PolicyRuleType.REQUIRE_APPROVAL_OVER,
                tools=["create_refund"],
                threshold=50.0,
            )
        ],
    )


async def test_acceptance_check_6_path1_approved_within_wait() -> None:
    """M7 path 1: HOLD waits briefly, human approves in time, tool executes once."""
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42))
    cfg = _hold_config(approval_wait_seconds=1.0)
    audit = InMemoryAuditSink()
    approvals = InMemoryApprovalQueue()
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams, audit=audit, approvals=approvals)

    async def _approve_shortly() -> None:
        for _ in range(50):
            pending = approvals.list_approvals(status=ApprovalStatus.PENDING)
            if pending:
                approvals.approve(pending[0].id, approver="alice@ops", now=1_700_000_001.0)
                return
            await asyncio.sleep(0.01)

    async with Client(proxy.server) as client:
        task = asyncio.create_task(_approve_shortly())
        res = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "75.00", "reason": "goodwill"},
        )
        await task
        assert not res.is_error
        assert len(world.refunds) == 1
        assert audit.records[-1].approver == "alice@ops"
        assert audit.records[-1].decision == "COMMITTED"


async def test_acceptance_check_6_path2_pending_then_approve_via_cli_then_retry(
    tmp_path: Path,
) -> None:
    """M7 path 2: immediate HOLD -> CLI approve -> retry executes once."""
    db_path = tmp_path / "guard.db"
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42))
    cfg = _hold_config(db_path=db_path, approval_wait_seconds=0.0)
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams)

    async with Client(proxy.server) as client:
        r1 = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "75.00", "reason": "goodwill"},
        )
        assert r1.is_error is False
        assert r1.meta is not None
        assert r1.meta["ablate/decision"] == "HOLD"
        apr_id = r1.meta["ablate/approval_id"]
        assert len(world.refunds) == 0

        # Still pending on retry before human decision
        r_still = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "75.00", "reason": "goodwill"},
        )
        assert r_still.meta is not None
        assert r_still.meta["ablate/decision"] == "HOLD"
        assert len(world.refunds) == 0

        # Approve via CLI
        runner = CliRunner()
        cli_res = runner.invoke(
            main,
            ["guard", "approvals", "approve", str(apr_id), "--by", "bob@ops", "--db", str(db_path)],
        )
        assert cli_res.exit_code == 0, cli_res.output
        assert "APPROVED" in cli_res.output

        # Retry now executes once
        r2 = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "75.00", "reason": "goodwill"},
        )
        assert not r2.is_error
        assert len(world.refunds) == 1

        # Subsequent retry is suppressed as duplicate (approval was consumed once)
        r3 = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "75.00", "reason": "goodwill"},
        )
        assert r3.meta is not None
        assert r3.meta.get("ablate/suppressed") is True
        assert len(world.refunds) == 1


async def test_rejected_approval_denies_retry(tmp_path: Path) -> None:
    db_path = tmp_path / "guard_rej.db"
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42))
    cfg = _hold_config(db_path=db_path, approval_wait_seconds=0.0)
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams)

    async with Client(proxy.server) as client:
        r1 = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "75.00", "reason": "goodwill"},
        )
        apr_id = r1.meta["ablate/approval_id"]  # type: ignore[index]

        q = SqliteApprovalQueue(db_path)
        q.reject(str(apr_id), approver="sec@ops", now=1_700_000_005.0)
        q.close()

        r2 = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "75.00", "reason": "goodwill"},
        )
        assert r2.is_error is True
        assert r2.meta is not None
        assert r2.meta["ablate/decision"] == "DENY"
        assert len(world.refunds) == 0


async def test_m8_compensation_invoice_items_credit_and_uncompensable_refund(
    tmp_path: Path,
) -> None:
    """M8 exit test: 2 invoice items + 1 credit are fully undone in reverse order;
    a run with a refund reports refund NOT_COMPENSABLE while compensating the rest."""
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42))
    cust = next(iter(world.customers.values()))
    initial_balance = cust.credit_balance
    initial_active_items = sum(1 for v in world.invoice_items.values() if not v.deleted)

    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        store=StoreConfig(backend="sqlite", sqlite_path=str(tmp_path / "comp.db")),
        tools={
            "create_invoice_item": ToolConfig(
                effect=EffectClass.IRREVERSIBLE,
                identity=IdentityConfig(
                    keys=["customer", "amount", "description"],
                    scope=IdentityScope.RUN,
                ),
                compensate=CompensateConfig(
                    tool="delete_invoice_item",
                    args_map={"id": "$.result.id"},
                ),
            ),
            "delete_invoice_item": ToolConfig(
                effect=EffectClass.IDEMPOTENT,
            ),
            "create_credit": ToolConfig(
                effect=EffectClass.IRREVERSIBLE,
                identity=IdentityConfig(
                    keys=["customer", "amount", "memo"],
                    scope=IdentityScope.RUN,
                ),
                compensate=CompensateConfig(
                    tool="create_credit",
                    args_map={
                        "customer": "$.args.customer",
                        "amount": "-$.args.amount",
                        "memo": "compensation_reversal",
                    },
                ),
            ),
            "create_refund": ToolConfig(
                effect=EffectClass.IRREVERSIBLE,
                identity=IdentityConfig(
                    keys=["payment_intent", "amount"],
                    scope=IdentityScope.RUN,
                ),
            ),
        },
    )
    audit = InMemoryAuditSink()
    store = SqliteStore(str(tmp_path / "comp.db"))
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams, store=store, audit=audit)

    async def _invoke(tool: str, args: dict, ctx: CallContext):
        return await proxy.handle_call_tool(tool, args, call_ctx=ctx)

    async with Client(proxy.server) as client:
        # Run 1: 2 invoice items + 1 credit -> fully compensated
        meta1 = {"ablate/run_id": "run_1"}
        await client.call_tool(
            "create_invoice_item",
            {"customer": cust.id, "amount": "15.00", "description": "setup fee"},
            meta=meta1,
        )
        await client.call_tool(
            "create_invoice_item",
            {"customer": cust.id, "amount": "25.00", "description": "support fee"},
            meta=meta1,
        )
        await client.call_tool(
            "create_credit",
            {"customer": cust.id, "amount": "40.00", "memo": "promo credit"},
            meta=meta1,
        )
        active_after_add = sum(1 for v in world.invoice_items.values() if not v.deleted)
        assert active_after_add == initial_active_items + 2
        assert cust.credit_balance == initial_balance + Decimal("40.00")

        rep1 = await compensate_run(
            "run_1",
            store=store,
            audit_records=audit.records,
            config=cfg,
            invoke_tool=_invoke,
        )
        assert rep1.all_reversible_compensated is True
        assert [i.status for i in rep1.items] == ["COMPENSATED", "COMPENSATED", "COMPENSATED"]
        active_after_undo = sum(1 for v in world.invoice_items.values() if not v.deleted)
        assert active_after_undo == initial_active_items
        assert cust.credit_balance == initial_balance

        # Run 2: 1 invoice item + 1 refund -> refund reported NOT_COMPENSABLE, item deleted
        meta2 = {"ablate/run_id": "run_2"}
        r_item = await client.call_tool(
            "create_invoice_item",
            {"customer": cust.id, "amount": "10.00", "description": "extra"},
            meta=meta2,
        )
        assert not r_item.is_error
        await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "10.00", "reason": "partial"},
            meta=meta2,
        )
        rep2 = await compensate_run(
            "run_2",
            store=store,
            audit_records=audit.records,
            config=cfg,
            invoke_tool=_invoke,
        )
        statuses = {i.tool: i.status for i in rep2.items}
        assert statuses["create_refund"] == "NOT_COMPENSABLE"
        assert statuses["create_invoice_item"] == "COMPENSATED"
        assert sum(1 for v in world.invoice_items.values() if not v.deleted) == initial_active_items

        # Single-identity compensation check
        refund_ident = next(
            r.identity for r in audit.records if r.run_id == "run_2" and r.tool == "create_refund"
        )
        assert refund_ident is not None
        rep_single = await compensate_identity(
            refund_ident,
            store=store,
            config=cfg,
            invoke_tool=_invoke,
        )
        assert rep_single.items[0].status == "NOT_COMPENSABLE"

    store.close()
