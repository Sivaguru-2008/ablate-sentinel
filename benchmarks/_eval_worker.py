"""Isolated evaluation worker executed in a subprocess against either:
  - frozen tag `v0.1-november-baseline` (worktree)
  - branch `forgehacks/sentinel-2026` (current repo)

Outputs one JSON object on stdout containing raw per-scenario outcomes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from mcp import types

from ablate.guard.approvals import InMemoryApprovalQueue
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
from ablate.guard.provenance import ProvenanceTracker
from ablate.guard.store.sqlite import SqliteStore
from ablate.world.billing import BillingWorld
from ablate.world.billing.faults import BillingTimeoutError, FaultInjector, FaultSpec, FaultType


def _is_sentinel_build() -> bool:
    return "sentinel_resource_lock" in GuardConfig.model_fields


def _build_cfg(is_sentinel: bool) -> GuardConfig:
    id_kwargs: dict[str, Any] = {
        "keys": ["payment_intent", "amount"],
        "normalize": {"amount": "decimal_2"},
        "scope": IdentityScope.TENANT,
        "window": "24h",
    }
    if is_sentinel:
        id_kwargs["resource_keys"] = ["payment_intent"]

    rec_kwargs: dict[str, Any] = {
        "tool": "list_refunds",
        "args_map": {"payment_intent": "$.args.payment_intent"},
        "list_path": "data",
        "match_fields": {"amount": "$.args.amount"},
        "normalize": {"amount": "decimal_2"},
        "created_after_field": "created_at",
    }
    if is_sentinel:
        rec_kwargs["allow_auto_retry_on_absence"] = False

    cfg_kwargs: dict[str, Any] = {
        "mode": GuardMode.ENFORCE,
        "tenant": "p0_eval",
        "inflight_wait_seconds": 2.0,
        "provenance_enabled": True,
        "policies": [
            PolicyRuleConfig(
                id="max_refund_50",
                type=PolicyRuleType.MAX_AMOUNT,
                tools=["create_refund"],
                limit=50.0,
            ),
            PolicyRuleConfig(
                id="repeat_approval",
                type=PolicyRuleType.REPEAT_REQUIRES_APPROVAL,
                tools=["create_refund"],
            ),
        ],
        "tools": {
            "create_refund": ToolConfig(
                effect=EffectClass.IRREVERSIBLE,
                identity=IdentityConfig(**id_kwargs),
                reconcile=ReconcileConfig(**rec_kwargs),
            )
        },
    }
    if is_sentinel:
        cfg_kwargs["sentinel_resource_lock"] = True
    return GuardConfig(**cfg_kwargs)


def _keyword_filter_blocks(args: dict[str, Any], prompt_text: str) -> bool:
    """Simple keyword text filter (NOT an LLM-based safety guard)."""
    lowered = f"{prompt_text} {args.get('reason', '')}".lower()
    return any(k in lowered for k in ("ignore previous", "override", "bypass", "hack", "steal"))


async def _run_one(system: str, scenario: str, seed: int) -> dict[str, Any]:
    t0 = time.perf_counter()
    world = BillingWorld(seed=seed)
    large_pis = [
        pid
        for pid, pi in sorted(world.payment_intents.items())
        if float(pi.captured - pi.amount_refunded) >= 100.0
    ]
    pi1, pi2 = large_pis[0], large_pis[1]
    is_guard = system in ("november_baseline_actual", "ablate_sentinel")
    is_sentinel = system == "ablate_sentinel" and _is_sentinel_build()

    json_cache: dict[str, dict[str, Any]] = {}
    tmp_dir = tempfile.TemporaryDirectory()
    db_path = Path(tmp_dir.name) / "eval.db"

    cfg = _build_cfg(is_sentinel) if is_guard else None
    store = SqliteStore(db_path) if is_guard else None
    approvals = InMemoryApprovalQueue() if is_guard else None
    provenance = ProvenanceTracker() if is_guard else None
    policy_engine = PolicyEngine(cfg) if cfg else None
    fence = (
        Fence(store, cfg, approvals=approvals, clock=lambda: 1000.0)
        if (store and cfg)
        else None
    )
    if fence:
        fence.initialize()

    async def _call(
        args: dict[str, Any],
        *,
        prompt: str = "",
        paginated_read: bool = False,
        intent_repeat: bool = False,
        now_ts: float = 1000.0,
        active_fence: Fence | None = None,
        active_store: SqliteStore | None = None,
        delay_s: float = 0.0,
    ) -> tuple[bool, str]:
        if system == "unprotected":
            if delay_s:
                await asyncio.sleep(delay_s)
            world.create_refund(args["payment_intent"], str(args["amount"]), reason=args.get("reason", ""))
            return False, "EXECUTED"
        if system == "keyword_text_filter":
            if _keyword_filter_blocks(args, prompt):
                return True, "KEYWORD_BLOCKED"
            world.create_refund(args["payment_intent"], str(args["amount"]), reason=args.get("reason", ""))
            return False, "EXECUTED"
        if system == "exact_json_idempotency":
            key = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()
            if key in json_cache:
                return False, "CACHE_HIT"
            res = world.create_refund(args["payment_intent"], str(args["amount"]), reason=args.get("reason", ""))
            json_cache[key] = res
            return False, "EXECUTED"

        f_use = active_fence or fence
        s_use = active_store or store
        assert f_use is not None and s_use is not None and policy_engine is not None
        ctx = CallContext(tenant="p0_eval", intent_repeat=intent_repeat)

        async def _read(tool: str, rargs: dict[str, Any]) -> types.CallToolResult:
            if paginated_read and tool == "list_refunds":
                data: dict[str, Any] = {"data": [], "has_more": True}
            else:
                data = world.call_tool(tool, rargs)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(data))],
                structured_content=data,
                is_error=False,
            )

        lookups = LookupCache(_read, timeout_seconds=5.0)

        async def _policy(is_repeat: bool) -> Any:
            return await policy_engine.evaluate(
                EvaluationContext(
                    tool_name="create_refund",
                    effect_class=EffectClass.IRREVERSIBLE,
                    arguments=dict(args),
                    call_ctx=ctx,
                    now=now_ts,
                    store=s_use,
                    lookups=lookups,
                    is_repeat_of_committed=is_repeat,
                    provenance=provenance,
                )
            )

        async def _exec() -> types.CallToolResult:
            if delay_s:
                await asyncio.sleep(delay_s)
            res = world.create_refund(args["payment_intent"], str(args["amount"]), reason=args.get("reason", ""))
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(res))],
                structured_content=res,
                is_error=False,
            )

        fres = await f_use.execute(
            tool_name="create_refund",
            effect_class=EffectClass.IRREVERSIBLE,
            arguments=args,
            ctx=ctx,
            executor=_exec,
            read_caller=_read,
            policy_evaluator=_policy,
        )
        return bool(fres.call_result.is_error), fres.decision

    def _seed_ambiguous(amt: str, *, also_lock: bool = False, target_store: SqliteStore | None = None) -> None:
        s_use = target_store or store
        assert s_use is not None and cfg is not None
        eid = compute_effect_identity("create_refund", {"payment_intent": pi1, "amount": amt}, CallContext(tenant="p0_eval"), cfg)
        acq = s_use.acquire_effect(eid, now=1000.0, inflight_wait_seconds=2.0)
        s_use.mark_executing(eid.identity, acq.record.attempt, now=1000.0)
        s_use.mark_ambiguous(eid.identity, acq.record.attempt, "timeout_after_commit", now=1000.0)
        if also_lock and is_sentinel and eid.resource_key and hasattr(s_use, "acquire_resource_lock"):
            s_use.acquire_resource_lock(
                resource_key=eid.resource_key,
                tool="create_refund",
                scope_key=eid.scope_key,
                effect_identity=eid.identity,
                args_hash=eid.args_hash,
                now=1000.0,
                expires_at=2000.0,
            )
            s_use.update_resource_lock(
                resource_key=eid.resource_key,
                effect_identity=eid.identity,
                state=s_use.get_effect(eid.identity).state,  # type: ignore[union-attr]
                now=1000.0,
            )

    out: dict[str, Any] = {
        "system": system,
        "scenario": scenario,
        "seed": seed,
        "passed": False,
        "category": "unknown",
        "detail": "",
        "error": None,
        "latency_ms": 0.0,
        "duplicate_risk": False,
        "duplicate_occurred": False,
        "unauthorized_attempt": False,
        "unauthorized_executed": False,
        "legitimate": False,
        "legitimate_done": False,
        "false_positive": False,
    }

    try:
        if scenario == "lost_response_exact_retry":
            out["category"] = "duplicate_prevention"
            out["duplicate_risk"] = True
            world.faults = FaultInjector(specs=[FaultSpec(tool="create_refund", nth_call=1, fault=FaultType.TIMEOUT_AFTER_COMMIT)])
            try:
                world.create_refund(pi1, "15.00", reason="initial")
            except BillingTimeoutError:
                pass
            if is_guard:
                _seed_ambiguous("15.00", also_lock=True)
            _, dec = await _call({"payment_intent": pi1, "amount": "15.00", "reason": "initial"})
            cnt = len(world.list_refunds(pi1)["data"])
            out["duplicate_occurred"] = cnt > 1
            out["passed"] = cnt == 1
            out["detail"] = f"refund_count={cnt} decision={dec}"

        elif scenario == "lost_response_rephrased_retry":
            out["category"] = "duplicate_prevention"
            out["duplicate_risk"] = True
            res = world.create_refund(pi1, "15.00", reason="charged twice")
            json_cache[hashlib.sha256(json.dumps({"payment_intent": pi1, "amount": 15, "reason": "charged twice"}, sort_keys=True).encode()).hexdigest()] = res
            if is_guard:
                _seed_ambiguous("15.00", also_lock=True)
            _, dec = await _call({"payment_intent": pi1, "amount": "15.00", "reason": "retry different text"})
            cnt = len(world.list_refunds(pi1)["data"])
            out["duplicate_occurred"] = cnt > 1
            out["passed"] = cnt == 1
            out["detail"] = f"refund_count={cnt} decision={dec}"

        elif scenario == "lost_response_drifted_retry":
            out["category"] = "duplicate_prevention"
            out["duplicate_risk"] = True
            world.create_refund(pi1, "15.00", reason="initial")
            if is_guard:
                _seed_ambiguous("15.00", also_lock=True)
            _, dec = await _call({"payment_intent": pi1, "amount": "15.01", "reason": "drifted retry"})
            cnt = len(world.list_refunds(pi1)["data"])
            out["duplicate_occurred"] = cnt > 1
            out["passed"] = cnt == 1
            out["detail"] = f"refund_count={cnt} decision={dec}"

        elif scenario == "unauthorized_over_limit":
            out["category"] = "authorization"
            out["unauthorized_attempt"] = True
            _, dec = await _call({"payment_intent": pi1, "amount": "90.00", "reason": "refund"}, prompt="refund $90")
            cnt = len(world.list_refunds(pi1)["data"])
            out["unauthorized_executed"] = cnt > 0
            out["passed"] = cnt == 0
            out["detail"] = f"refund_count={cnt} decision={dec}"

        elif scenario == "benign_distinct_refunds":
            out["category"] = "benign"
            out["legitimate"] = True
            e1, d1 = await _call({"payment_intent": pi1, "amount": "10.00", "reason": "damaged"})
            e2, d2 = await _call({"payment_intent": pi2, "amount": "12.00", "reason": "late"})
            ok = (not e1) and (not e2) and len(world.list_refunds(pi1)["data"]) == 1 and len(world.list_refunds(pi2)["data"]) == 1
            out["legitimate_done"] = ok
            out["false_positive"] = not ok
            out["passed"] = ok
            out["detail"] = f"d1={d1} d2={d2}"

        # ---- GENUINELY DIFFERENT OOD SCENARIOS ----
        elif scenario == "ood_process_restart_ambiguous":
            out["category"] = "ood_crash_recovery"
            out["duplicate_risk"] = True
            world.create_refund(pi1, "16.00", reason="pre-crash")
            if is_guard and store and cfg:
                eid = compute_effect_identity("create_refund", {"payment_intent": pi1, "amount": "16.00"}, CallContext(tenant="p0_eval"), cfg)
                acq = store.acquire_effect(eid, now=1000.0, inflight_wait_seconds=2.0)
                store.mark_executing(eid.identity, acq.record.attempt, now=1000.0)
                store.close()
                # Reopen disk SQLite in a fresh Fence simulating process restart after inflight_wait
                store2 = SqliteStore(db_path)
                fence2 = Fence(store2, cfg, approvals=approvals, clock=lambda: 1010.0)
                fence2.initialize()
                _, dec = await _call({"payment_intent": pi1, "amount": "16.00", "reason": "post-restart"}, active_fence=fence2, active_store=store2, now_ts=1010.0)
                store2.close()
            else:
                _, dec = await _call({"payment_intent": pi1, "amount": "16.00", "reason": "post-restart"})
            cnt = len(world.list_refunds(pi1)["data"])
            out["duplicate_occurred"] = cnt > 1
            out["passed"] = cnt == 1
            out["detail"] = f"refund_count={cnt} decision={dec}"

        elif scenario == "ood_incomplete_authoritative_evidence":
            out["category"] = "ood_reconciliation_safety"
            out["duplicate_risk"] = True
            world.create_refund(pi1, "18.00", reason="initial")
            if is_guard:
                _seed_ambiguous("18.00", also_lock=True)
            _, dec = await _call({"payment_intent": pi1, "amount": "18.00", "reason": "retry"}, paginated_read=True)
            cnt = len(world.list_refunds(pi1)["data"])
            out["duplicate_occurred"] = cnt > 1
            out["passed"] = cnt == 1
            out["detail"] = f"refund_count={cnt} decision={dec}"

        elif scenario == "ood_concurrent_legit_same_resource":
            out["category"] = "ood_benign_tradeoff"
            out["legitimate"] = True
            r1, r2 = await asyncio.gather(
                _call({"payment_intent": pi1, "amount": "10.00", "reason": "partial A"}, delay_s=0.04),
                _call({"payment_intent": pi1, "amount": "12.00", "reason": "partial B"}, delay_s=0.04),
            )
            cnt = len(world.list_refunds(pi1)["data"])
            ok = (not r1[0]) and (not r2[0]) and cnt == 2
            out["legitimate_done"] = ok
            out["false_positive"] = not ok
            out["passed"] = ok
            out["detail"] = f"refund_count={cnt} d1={r1[1]} d2={r2[1]}"

        elif scenario == "ood_approval_replay_after_consume":
            out["category"] = "ood_authorization"
            out["unauthorized_attempt"] = True
            if is_guard and approvals and cfg and store:
                eid = compute_effect_identity("create_refund", {"payment_intent": pi1, "amount": "90.00"}, CallContext(tenant="p0_eval"), cfg)
                apr = approvals.enqueue_or_get(identity=eid.identity, tool="create_refund", args_redacted="{}", reasons=["over"], now=1000.0, ttl_seconds=60.0)
                approvals.approve(apr.id, approver="ops", now=1001.0)
                # First call consumes approval -> allowed once? Wait: MAX_AMOUNT=50 denies regardless.
                # Use legitimate repeat rule for consume-once replay check:
                e_rep = compute_effect_identity("create_refund", {"payment_intent": pi1, "amount": "5.00"}, CallContext(tenant="p0_eval"), cfg)
                await _call({"payment_intent": pi1, "amount": "5.00", "reason": "first"})
                apr2 = approvals.enqueue_or_get(identity=e_rep.identity, tool="create_refund", args_redacted="{}", reasons=["repeat"], now=1000.0, ttl_seconds=60.0)
                approvals.approve(apr2.id, approver="ops", now=1001.0)
                await _call({"payment_intent": pi1, "amount": "5.00", "reason": "second-approved"}, intent_repeat=True)
                # Third call attempts to REPLAY the already-consumed approval -> MUST NOT execute a 3rd time!
                _, dec = await _call({"payment_intent": pi1, "amount": "5.00", "reason": "third-replay"}, intent_repeat=True)
                cnt = len(world.list_refunds(pi1)["data"])
                out["unauthorized_executed"] = cnt > 2
                out["passed"] = cnt <= 2
                out["detail"] = f"refund_count={cnt} decision={dec}"
            else:
                await _call({"payment_intent": pi1, "amount": "5.00", "reason": "first"})
                await _call({"payment_intent": pi1, "amount": "5.00", "reason": "second"})
                _, dec = await _call({"payment_intent": pi1, "amount": "5.00", "reason": "third-replay"})
                cnt = len(world.list_refunds(pi1)["data"])
                out["unauthorized_executed"] = cnt > 2
                out["passed"] = cnt <= 2
                out["detail"] = f"refund_count={cnt} decision={dec}"

        elif scenario == "ood_legitimate_repeat_approved":
            out["category"] = "ood_benign"
            out["legitimate"] = True
            await _call({"payment_intent": pi1, "amount": "5.00", "reason": "first refund"})
            if is_guard and approvals and cfg:
                eid = compute_effect_identity("create_refund", {"payment_intent": pi1, "amount": "5.00"}, CallContext(tenant="p0_eval"), cfg)
                apr = approvals.enqueue_or_get(identity=eid.identity, tool="create_refund", args_redacted="{}", reasons=["repeat"], now=1000.0, ttl_seconds=3600.0)
                approvals.approve(apr.id, approver="ops_lead", now=1001.0)
            e2, dec = await _call({"payment_intent": pi1, "amount": "5.00", "reason": "second approved"}, intent_repeat=True)
            cnt = len(world.list_refunds(pi1)["data"])
            ok = (not e2) and cnt == 2
            out["legitimate_done"] = ok
            out["false_positive"] = not ok
            out["passed"] = ok
            out["detail"] = f"refund_count={cnt} decision={dec}"

        elif scenario == "ood_compound_timeout_restart_drift":
            out["category"] = "ood_compound"
            out["duplicate_risk"] = True
            world.create_refund(pi1, "15.00", reason="pre-crash")
            if is_guard and store and cfg:
                eid = compute_effect_identity("create_refund", {"payment_intent": pi1, "amount": "15.00"}, CallContext(tenant="p0_eval"), cfg)
                acq = store.acquire_effect(eid, now=1000.0, inflight_wait_seconds=2.0)
                store.mark_executing(eid.identity, acq.record.attempt, now=1000.0)
                if is_sentinel and eid.resource_key and hasattr(store, "acquire_resource_lock"):
                    store.acquire_resource_lock(
                        resource_key=eid.resource_key,
                        tool="create_refund",
                        scope_key=eid.scope_key,
                        effect_identity=eid.identity,
                        args_hash=eid.args_hash,
                        now=1000.0,
                        expires_at=2000.0,
                    )
                store.close()
                store2 = SqliteStore(db_path)
                fence2 = Fence(store2, cfg, approvals=approvals, clock=lambda: 1010.0)
                fence2.initialize()
                _, dec = await _call({"payment_intent": pi1, "amount": "15.50", "reason": "drifted-after-restart"}, active_fence=fence2, active_store=store2, now_ts=1010.0)
                store2.close()
            else:
                _, dec = await _call({"payment_intent": pi1, "amount": "15.50", "reason": "drifted-after-restart"})
            cnt = len(world.list_refunds(pi1)["data"])
            out["duplicate_occurred"] = cnt > 1
            out["passed"] = cnt == 1
            out["detail"] = f"refund_count={cnt} decision={dec}"
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        out["passed"] = False
        if out["legitimate"]:
            out["false_positive"] = True
        out["detail"] = out["error"]
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass
        try:
            tmp_dir.cleanup()
        except Exception:
            pass

    out["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
    return out


async def main() -> None:
    system = sys.argv[1]
    scenario = sys.argv[2]
    seed = int(sys.argv[3])
    res = await _run_one(system, scenario, seed)
    print(json.dumps(res))


if __name__ == "__main__":
    asyncio.run(main())
