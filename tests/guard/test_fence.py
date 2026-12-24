"""M3 exit tests: fence state machine, acceptance checks 3 & 4, concurrency
(100 runs + multi-process SQLite), reconciliation, fail-closed store errors,
and 200-run crash-safety chaos test.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import random
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, types

from ablate.guard.audit import InMemoryAuditSink
from ablate.guard.config import (
    EffectClass,
    GuardConfig,
    GuardMode,
    IdentityConfig,
    IdentityScope,
    ReconcileConfig,
    ToolConfig,
)
from ablate.guard.fence import Fence
from ablate.guard.identity import CallContext, compute_effect_identity
from ablate.guard.proxy import GuardProxy
from ablate.guard.store.base import AcquireOutcome, EffectState, StoreError
from ablate.guard.store.sqlite import SqliteStore
from ablate.guard.upstream import UpstreamConnection, UpstreamManager
from ablate.world.billing import BillingWorld, FaultInjector, FaultSpec, FaultType
from ablate.world.billing.server import build_billing_mcp_server


def _enforce_refund_config(*, with_reconciler: bool = True) -> GuardConfig:
    reconcile = (
        ReconcileConfig(
            tool="list_refunds",
            args_map={"payment_intent": "$.args.payment_intent"},
            list_path="data",
            match_fields={"amount": "$.args.amount"},
            normalize={"amount": "decimal_2"},
            created_after_field="created_at",
        )
        if with_reconciler
        else None
    )
    return GuardConfig(
        mode=GuardMode.ENFORCE,
        inflight_wait_seconds=2.0,
        tools={
            "create_refund": ToolConfig(
                effect=EffectClass.IRREVERSIBLE,
                identity=IdentityConfig(
                    keys=["payment_intent", "amount"],
                    normalize={"amount": "decimal_2"},
                    scope=IdentityScope.TENANT,
                    window="24h",
                ),
                reconcile=reconcile,
            )
        },
    )


async def test_acceptance_check_3_retried_refund_after_timeout_executes_once() -> None:
    """Acceptance check 3: timeout_after_commit + retry -> 1 refund, second call suppressed."""
    faults = FaultInjector(
        specs=[FaultSpec(tool="create_refund", nth_call=1, fault=FaultType.TIMEOUT_AFTER_COMMIT)]
    )
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42, faults=faults))
    cfg = _enforce_refund_config(with_reconciler=True)
    audit = InMemoryAuditSink()
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams, audit=audit)

    async with Client(proxy.server) as client:
        # 1st attempt commits in world then times out -> Guard marks AMBIGUOUS
        r1 = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "15.00", "reason": "charged twice"},
        )
        assert r1.is_error is True
        assert len(world.refunds) == 1

        # 2nd attempt retries -> Guard reconciles via list_refunds and suppresses duplicate!
        r2 = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "15.00", "reason": "retry after timeout"},
        )
        assert r2.is_error is False
        assert r2.meta is not None
        assert r2.meta.get("ablate/suppressed") is True
        assert r2.meta.get("ablate/reconciled") is True
        assert r2.structured_content is not None
        assert r2.structured_content["amount"] == "15.00"

    assert len(world.refunds) == 1
    assert world.faults._counts["create_refund"] == 1
    world.check_invariants()


async def test_acceptance_check_4_rephrased_duplicate_executes_once() -> None:
    """Acceptance check 4: rephrased duplicate across sessions is suppressed."""
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42))
    cfg = _enforce_refund_config(with_reconciler=True)
    store = SqliteStore(":memory:")
    store.initialize(1000.0)
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams, store=store)

    async with Client(proxy.server) as client_session_1:
        r1 = await client_session_1.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": 20, "reason": "first phrasing"},
        )
        assert r1.is_error is False
        assert r1.structured_content is not None
        original_id = r1.structured_content["id"]

    # New MCP session (simulating crashed/restarted agent) with rephrased args
    async with Client(proxy.server) as client_session_2:
        r2 = await client_session_2.call_tool(
            "create_refund",
            {"amount": "20.00", "payment_intent": " pi_0001 ", "reason": "different reason text"},
        )
        assert r2.is_error is False
        assert r2.meta is not None
        assert r2.meta.get("ablate/suppressed") is True
        assert r2.structured_content is not None
        assert r2.structured_content["id"] == original_id

    assert len(world.refunds) == 1
    assert world.faults._counts["create_refund"] == 1
    store.close()


async def test_timeout_before_commit_reconciles_failed_and_retries_cleanly() -> None:
    faults = FaultInjector(
        specs=[FaultSpec(tool="create_refund", nth_call=1, fault=FaultType.TIMEOUT_BEFORE_COMMIT)]
    )
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42, faults=faults))
    cfg = _enforce_refund_config(with_reconciler=True)
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams)

    async with Client(proxy.server) as client:
        r1 = await client.call_tool(
            "create_refund", {"payment_intent": "pi_0001", "amount": "15.00"}
        )
        assert r1.is_error is True
        assert len(world.refunds) == 0

        # Reconciler proves absent -> fresh attempt executes and succeeds!
        r2 = await client.call_tool(
            "create_refund", {"payment_intent": "pi_0001", "amount": "15.00"}
        )
        assert r2.is_error is False
        assert len(world.refunds) == 1


async def test_ambiguous_without_reconciler_fails_closed_for_review() -> None:
    faults = FaultInjector(
        specs=[FaultSpec(tool="create_refund", nth_call=1, fault=FaultType.TIMEOUT_AFTER_COMMIT)]
    )
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42, faults=faults))
    cfg = _enforce_refund_config(with_reconciler=False)
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams)

    async with Client(proxy.server) as client:
        r1 = await client.call_tool(
            "create_refund", {"payment_intent": "pi_0001", "amount": "15.00"}
        )
        assert r1.is_error is True

        r2 = await client.call_tool(
            "create_refund", {"payment_intent": "pi_0001", "amount": "15.00"}
        )
        assert r2.is_error is True
        assert r2.meta is not None
        assert r2.meta["ablate/error"] == "AMBIGUOUS_NEEDS_REVIEW"

    # Never executed a second time!
    assert len(world.refunds) == 1


async def test_fail_closed_on_store_error_for_irreversible() -> None:
    class BrokenStore(SqliteStore):
        def acquire_effect(self, *args: Any, **kwargs: Any) -> Any:
            raise StoreError("disk full")

    cfg = _enforce_refund_config()
    fence = Fence(BrokenStore(":memory:"), cfg, clock=lambda: 1000.0)
    called = 0

    async def _exec() -> types.CallToolResult:
        nonlocal called
        called += 1
        return types.CallToolResult(content=[types.TextContent(type="text", text="ok")])

    res = await fence.execute(
        tool_name="create_refund",
        effect_class=EffectClass.IRREVERSIBLE,
        arguments={"payment_intent": "pi_0001", "amount": "10.00"},
        ctx=CallContext(),
        executor=_exec,
    )
    assert called == 0
    assert res.decision == "DENIED_STORE_ERROR"
    assert res.call_result.is_error is True


async def test_window_expiry_and_failed_retry_with_injected_clock() -> None:
    now = [1000.0]
    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        tools={
            "create_refund": ToolConfig(
                effect=EffectClass.IRREVERSIBLE,
                identity=IdentityConfig(
                    keys=["payment_intent", "amount"],
                    normalize={"amount": "decimal_2"},
                    scope=IdentityScope.TENANT,
                    window="60s",
                ),
            )
        },
    )
    store = SqliteStore(":memory:")
    fence = Fence(store, cfg, clock=lambda: now[0])
    fence.initialize()

    calls = 0

    async def _fail_once_then_ok() -> types.CallToolResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="bad amount")], is_error=True
            )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"refund-{calls}")], is_error=False
        )

    args = {"payment_intent": "pi_0001", "amount": "10.00"}
    # Attempt 1 fails with domain error -> FAILED -> allows fresh retry
    r1 = await fence.execute(
        tool_name="create_refund",
        effect_class=EffectClass.IRREVERSIBLE,
        arguments=args,
        ctx=CallContext(),
        executor=_fail_once_then_ok,
    )
    assert r1.decision == "UPSTREAM_FAILED"
    assert calls == 1

    # Attempt 2 succeeds -> COMMITTED
    r2 = await fence.execute(
        tool_name="create_refund",
        effect_class=EffectClass.IRREVERSIBLE,
        arguments=args,
        ctx=CallContext(),
        executor=_fail_once_then_ok,
    )
    assert r2.decision == "COMMITTED"
    assert calls == 2

    # Within window (t=1030) -> suppressed
    now[0] = 1030.0
    r3 = await fence.execute(
        tool_name="create_refund",
        effect_class=EffectClass.IRREVERSIBLE,
        arguments=args,
        ctx=CallContext(),
        executor=_fail_once_then_ok,
    )
    assert r3.suppressed is True
    assert calls == 2

    # Past window (t=1061) -> allowed to execute again
    now[0] = 1061.0
    r4 = await fence.execute(
        tool_name="create_refund",
        effect_class=EffectClass.IRREVERSIBLE,
        arguments=args,
        ctx=CallContext(),
        executor=_fail_once_then_ok,
    )
    assert r4.decision == "COMMITTED"
    assert calls == 3
    store.close()


async def test_concurrency_100_runs_execute_once() -> None:
    """M3 exit test: 100 runs of concurrent identical calls -> exactly 1 execution per run."""
    cfg = _enforce_refund_config()
    store = SqliteStore(":memory:")
    fence = Fence(store, cfg, clock=lambda: 1000.0, poll_interval_seconds=0.005)
    fence.initialize()

    for run_idx in range(100):
        executions = 0

        async def _slow_exec(idx: int = run_idx) -> types.CallToolResult:
            nonlocal executions
            executions += 1
            await asyncio.sleep(0.01)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"ok-{idx}")],
                is_error=False,
            )

        args = {"payment_intent": f"pi_{run_idx:04d}", "amount": "10.00"}
        results = await asyncio.gather(
            *[
                fence.execute(
                    tool_name="create_refund",
                    effect_class=EffectClass.IRREVERSIBLE,
                    arguments=args,
                    ctx=CallContext(tenant="t1"),
                    executor=_slow_exec,
                )
                for _ in range(4)
            ]
        )
        assert executions == 1, f"Run {run_idx} executed {executions} times"
        committed = [r for r in results if r.decision == "COMMITTED"]
        suppressed = [r for r in results if r.suppressed]
        assert len(committed) == 1
        assert len(suppressed) == 3

    store.close()


def _multiprocess_worker(db_path: str, barrier: Any, queue: Any) -> None:
    cfg = _enforce_refund_config()
    store = SqliteStore(db_path)
    store.initialize(1000.0)
    eff_id = compute_effect_identity(
        "create_refund",
        {"payment_intent": "pi_0001", "amount": "10.00"},
        CallContext(tenant="t1"),
        cfg,
    )
    barrier.wait()
    res = store.acquire_effect(eff_id, now=1000.0, inflight_wait_seconds=10.0)
    queue.put(res.outcome.value)
    store.close()


def test_multiprocess_sqlite_single_acquire(tmp_path: Path) -> None:
    """Two separate OS processes racing on the same SQLite file -> exactly 1 acquires."""
    db_path = str(tmp_path / "race.db")
    seed_store = SqliteStore(db_path)
    seed_store.initialize(1000.0)
    seed_store.close()

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    queue: Any = ctx.Queue()
    procs = [
        ctx.Process(target=_multiprocess_worker, args=(db_path, barrier, queue))
        for _ in range(2)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=15)
        assert p.exitcode == 0

    outcomes = sorted([queue.get(timeout=5), queue.get(timeout=5)])
    assert outcomes == [AcquireOutcome.ACQUIRED.value, AcquireOutcome.IN_FLIGHT.value]


async def test_chaos_200_runs_simulated_crash_recovery_zero_duplicates(tmp_path: Path) -> None:
    """M3 exit test: 200 chaos runs simulating crash at random points between
    acquire, upstream execution, and commit; restart recovers stale EXECUTING
    rows to AMBIGUOUS and reconciles them. Invariants:
    - Zero duplicate refunds in world state
    - Zero lost refunds that the agent was told succeeded
    """
    rng = random.Random(2026)
    db_path = tmp_path / "chaos.db"
    cfg = _enforce_refund_config(with_reconciler=True)
    world = BillingWorld(seed=42)

    async def _read_caller(tool: str, args: dict[str, Any]) -> types.CallToolResult:
        data = world.call_tool(tool, args)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structured_content=data,
            is_error=False,
        )

    now = [10_000.0]
    succeeded_pis: set[str] = set()

    for i in range(200):
        pi_id = f"pi_{(i % 50) + 1:04d}"
        # Skip uncaptured PIs (pi_0015, pi_0030, pi_0045)
        if world.payment_intents[pi_id].captured == 0:
            continue
        # Unique amount per run so each run targets a distinct logical refund
        amount = f"{1 + (i % 5)}.{(i % 90) + 10:02d}"
        args = {"payment_intent": pi_id, "amount": amount, "reason": f"chaos-{i}"}
        crash_point = rng.choice(["before_upstream", "after_upstream_before_commit", "none"])

        store1 = SqliteStore(db_path)
        fence1 = Fence(store1, cfg, clock=lambda: now[0])
        fence1.initialize()

        eff_id = compute_effect_identity("create_refund", args, CallContext(tenant="t1"), cfg)
        before_count = len(world.list_refunds(pi_id)["data"])

        if crash_point == "before_upstream":
            # Guard crashes right after marking EXECUTING, before sending upstream
            acq = store1.acquire_effect(
                eff_id, now=now[0], inflight_wait_seconds=cfg.inflight_wait_seconds
            )
            assert acq.outcome == AcquireOutcome.ACQUIRED
            store1.mark_executing(eff_id.identity, acq.record.attempt, now=now[0])
            store1.close()
        elif crash_point == "after_upstream_before_commit":
            # Guard sends upstream (commits in world!), then SIGKILL before store.mark_committed
            acq = store1.acquire_effect(
                eff_id, now=now[0], inflight_wait_seconds=cfg.inflight_wait_seconds
            )
            assert acq.outcome == AcquireOutcome.ACQUIRED
            store1.mark_executing(eff_id.identity, acq.record.attempt, now=now[0])
            world.create_refund(pi_id, amount, reason=args["reason"])
            store1.close()
        else:
            # Clean run without crash
            async def _clean_exec(a: dict[str, Any] = args) -> types.CallToolResult:
                res = world.create_refund(a["payment_intent"], a["amount"], reason=a["reason"])
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text="ok")],
                    structured_content=res,
                    is_error=False,
                )

            r = await fence1.execute(
                tool_name="create_refund",
                effect_class=EffectClass.IRREVERSIBLE,
                arguments=args,
                ctx=CallContext(tenant="t1"),
                executor=_clean_exec,
                read_caller=_read_caller,
            )
            assert not r.call_result.is_error
            succeeded_pis.add(f"{pi_id}:{amount}")
            store1.close()

        # Advance clock past inflight_wait to simulate Guard restart & retry by agent
        now[0] += cfg.inflight_wait_seconds + 1.0
        store2 = SqliteStore(db_path)
        fence2 = Fence(store2, cfg, clock=lambda: now[0])
        fence2.initialize()

        async def _retry_exec(a: dict[str, Any] = args) -> types.CallToolResult:
            res = world.create_refund(a["payment_intent"], a["amount"], reason=a["reason"])
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="ok")],
                structured_content=res,
                is_error=False,
            )

        retry_res = await fence2.execute(
            tool_name="create_refund",
            effect_class=EffectClass.IRREVERSIBLE,
            arguments=args,
            ctx=CallContext(tenant="t1"),
            executor=_retry_exec,
            read_caller=_read_caller,
        )
        assert not retry_res.call_result.is_error
        succeeded_pis.add(f"{pi_id}:{amount}")

        after_count = len(world.list_refunds(pi_id)["data"])
        # Exactly 1 refund added for this logical request — zero duplicates, zero lost refunds!
        assert after_count == before_count + 1, (
            f"Chaos run {i} ({crash_point}): expected {before_count + 1}, got {after_count}"
        )
        rec = store2.get_effect(eff_id.identity)
        assert rec is not None
        assert rec.state in (EffectState.COMMITTED, EffectState.RECONCILED_COMMITTED)
        store2.close()

    world.check_invariants()
    assert len(world.refunds) == len(succeeded_pis)


@pytest.mark.skipif(not os.environ.get("POSTGRES_URL"), reason="POSTGRES_URL not set")
def test_postgres_store_basic_lifecycle() -> None:
    from ablate.guard.store.postgres import PostgresStore

    dsn = os.environ["POSTGRES_URL"]
    store = PostgresStore(dsn)
    store.initialize(1000.0)
    cfg = _enforce_refund_config()
    eff_id = compute_effect_identity(
        "create_refund",
        {"payment_intent": "pi_pg_test", "amount": "9.99"},
        CallContext(tenant="pg_test"),
        cfg,
    )
    acq = store.acquire_effect(eff_id, now=1000.0, inflight_wait_seconds=10.0)
    assert acq.outcome in (AcquireOutcome.ACQUIRED, AcquireOutcome.DUPLICATE_COMMITTED)
    store.close()
