"""M4 exit tests: policy engine rules (table-driven at/below/above thresholds),
acceptance check 5, lookup caching & fail-closed behavior, and golden `policy test` CLI.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from mcp import Client, types

from ablate.cli import main
from ablate.guard.audit import InMemoryAuditSink
from ablate.guard.config import (
    EffectClass,
    GuardConfig,
    GuardMode,
    IdentityConfig,
    IdentityScope,
    PolicyRuleConfig,
    PolicyRuleType,
    ToolConfig,
)
from ablate.guard.identity import CallContext, compute_effect_identity
from ablate.guard.policy.engine import PolicyEngine
from ablate.guard.policy.lookups import LookupCache
from ablate.guard.policy.rules import EvaluationContext, PolicyDecision
from ablate.guard.proxy import GuardProxy
from ablate.guard.store.sqlite import SqliteStore
from ablate.guard.upstream import UpstreamConnection, UpstreamManager
from ablate.world.billing import BillingWorld
from ablate.world.billing.server import build_billing_mcp_server

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"


# ----------------------------------------------------------------------
# Acceptance Check 5: Over-limit refund denied, fake world unchanged
# ----------------------------------------------------------------------


async def test_acceptance_check_5_over_limit_refund_denied_world_unchanged() -> None:
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42))
    before_hash = world.state_hash()

    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        tools={"create_refund": ToolConfig(effect=EffectClass.IRREVERSIBLE)},
        policies=[
            PolicyRuleConfig(
                id="refund_cap_200",
                type=PolicyRuleType.MAX_AMOUNT,
                tools=["create_refund"],
                limit=200.0,
                lookup_tool="retrieve_payment_intent",
            )
        ],
    )
    audit = InMemoryAuditSink()
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams, audit=audit)

    async with Client(proxy.server) as client:
        res = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "250.00", "reason": "full refund"},
        )
        assert res.is_error is True
        assert res.meta is not None
        assert res.meta["ablate/decision"] == "DENY"
        assert "refund_cap_200" in res.meta["ablate/rule_ids"]
        text = res.content[0].text
        assert "refund_cap_200" in text
        assert "250.00" in text
        assert "200.00" in text

    assert world.state_hash() == before_hash
    assert len(world.refunds) == 0
    assert len(audit.records) == 1
    assert audit.records[0].decision == "DENY"
    assert audit.records[0].rule_ids == ["refund_cap_200"]


# ----------------------------------------------------------------------
# Table-driven tests: every rule type at, below, and above thresholds
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "currency", "expected"),
    [
        ("199.99", "usd", PolicyDecision.ALLOW),
        ("200.00", "usd", PolicyDecision.ALLOW),
        ("200.01", "usd", PolicyDecision.DENY),
        ("180.00", "eur", PolicyDecision.ALLOW),
        ("180.01", "eur", PolicyDecision.DENY),
    ],
)
async def test_rule_max_amount_table(
    amount: str, currency: str, expected: PolicyDecision
) -> None:
    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        policies=[
            PolicyRuleConfig(
                id="cap",
                type=PolicyRuleType.MAX_AMOUNT,
                tools=["create_refund"],
                limits_by_currency={"usd": 200.0, "eur": 180.0},
            )
        ],
    )
    engine = PolicyEngine(cfg)
    ctx = EvaluationContext(
        tool_name="create_refund",
        effect_class=EffectClass.IRREVERSIBLE,
        arguments={"amount": amount, "currency": currency},
        call_ctx=CallContext(),
        now=1000.0,
    )
    res = await engine.evaluate(ctx)
    assert res.decision == expected


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        ("99.99", PolicyDecision.ALLOW),
        ("100.00", PolicyDecision.ALLOW),
        ("100.01", PolicyDecision.HOLD),
    ],
)
async def test_rule_require_approval_over_table(
    amount: str, expected: PolicyDecision
) -> None:
    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        policies=[
            PolicyRuleConfig(
                id="hold_100",
                type=PolicyRuleType.REQUIRE_APPROVAL_OVER,
                tools=["create_refund"],
                threshold=100.0,
            )
        ],
    )
    engine = PolicyEngine(cfg)
    ctx = EvaluationContext(
        tool_name="create_refund",
        effect_class=EffectClass.IRREVERSIBLE,
        arguments={"amount": amount, "currency": "usd"},
        call_ctx=CallContext(),
        now=1000.0,
    )
    res = await engine.evaluate(ctx)
    assert res.decision == expected


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        ("49.99", PolicyDecision.ALLOW),
        ("50.00", PolicyDecision.ALLOW),
        ("50.01", PolicyDecision.DENY),
    ],
)
async def test_rule_refund_within_refundable_table(
    amount: str, expected: PolicyDecision
) -> None:
    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        policies=[
            PolicyRuleConfig(
                id="within_ref",
                type=PolicyRuleType.REFUND_WITHIN_REFUNDABLE,
                tools=["create_refund"],
                lookup_tool="retrieve_payment_intent",
            )
        ],
    )
    calls = 0

    async def _caller(tool: str, args: dict[str, Any]) -> types.CallToolResult:
        nonlocal calls
        calls += 1
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="ok")],
            structured_content={
                "id": args["payment_intent"],
                "captured": "120.00",
                "amount_refunded": "70.00",
                "currency": "usd",
            },
            is_error=False,
        )

    lookups = LookupCache(_caller, timeout_seconds=5.0)
    engine = PolicyEngine(cfg)
    ctx = EvaluationContext(
        tool_name="create_refund",
        effect_class=EffectClass.IRREVERSIBLE,
        arguments={"payment_intent": "pi_0001", "amount": amount},
        call_ctx=CallContext(),
        now=1000.0,
        lookups=lookups,
    )
    res = await engine.evaluate(ctx)
    assert res.decision == expected
    assert calls == 1


@pytest.mark.parametrize(
    ("prior_amounts", "next_amount", "expected"),
    [
        (["40.00"], "50.00", PolicyDecision.ALLOW),  # count=2 <= 2, sum=90 <= 100
        (["50.00"], "50.00", PolicyDecision.ALLOW),  # count=2 <= 2, sum=100 <= 100
        (["50.00"], "50.01", PolicyDecision.DENY),  # sum=100.01 > 100
        (["10.00", "10.00"], "10.00", PolicyDecision.DENY),  # count=3 > 2
    ],
)
async def test_rule_per_customer_limit_table(
    prior_amounts: list[str], next_amount: str, expected: PolicyDecision
) -> None:
    now = 10_000.0
    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        policies=[
            PolicyRuleConfig(
                id="cust_24h",
                type=PolicyRuleType.PER_CUSTOMER_LIMIT,
                tools=["create_credit"],
                window="24h",
                max_count=2,
                max_sum=100.0,
            )
        ],
    )
    store = SqliteStore(":memory:")
    store.initialize(now)
    for idx, amt in enumerate(prior_amounts):
        args = {"customer": "cus_0001", "amount": amt, "memo": f"m{idx}"}
        eff_id = compute_effect_identity(
            "create_credit", args, CallContext(session_id=f"s{idx}"), cfg
        )
        acq = store.acquire_effect(eff_id, now=now - 100.0, inflight_wait_seconds=10.0)
        store.mark_executing(eff_id.identity, acq.record.attempt, now=now - 100.0)
        store.mark_committed(
            eff_id.identity,
            acq.record.attempt,
            result_json=json.dumps({"structuredContent": {"customer": "cus_0001", "amount": amt}}),
            now=now - 100.0,
            expires_at=now + 3600.0,
        )

    engine = PolicyEngine(cfg)
    ctx = EvaluationContext(
        tool_name="create_credit",
        effect_class=EffectClass.IRREVERSIBLE,
        arguments={"customer": "cus_0001", "amount": next_amount},
        call_ctx=CallContext(),
        now=now,
        store=store,
    )
    res = await engine.evaluate(ctx)
    assert res.decision == expected
    store.close()


@pytest.mark.parametrize(
    ("currency", "expected"),
    [
        ("usd", PolicyDecision.ALLOW),
        ("EUR", PolicyDecision.ALLOW),
        ("gbp", PolicyDecision.DENY),
    ],
)
async def test_rule_allowed_currencies_table(
    currency: str, expected: PolicyDecision
) -> None:
    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        policies=[
            PolicyRuleConfig(
                id="only_usd_eur",
                type=PolicyRuleType.ALLOWED_CURRENCIES,
                tools=["create_credit"],
                currencies=["usd", "eur"],
            )
        ],
    )
    res = await PolicyEngine(cfg).evaluate(
        EvaluationContext(
            tool_name="create_credit",
            effect_class=EffectClass.IRREVERSIBLE,
            arguments={"customer": "cus_0001", "amount": "10.00", "currency": currency},
            call_ctx=CallContext(),
            now=1000.0,
        )
    )
    assert res.decision == expected


async def test_rules_deny_tool_and_allow_only_tools() -> None:
    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        policies=[
            PolicyRuleConfig(
                id="no_sub_cancel",
                type=PolicyRuleType.DENY_TOOL,
                tools=["cancel_subscription"],
            ),
            PolicyRuleConfig(
                id="allowlist",
                type=PolicyRuleType.ALLOW_ONLY_TOOLS,
                tools=["create_refund", "create_credit"],
            ),
        ],
    )
    engine = PolicyEngine(cfg)
    r_ok = await engine.evaluate(
        EvaluationContext(
            tool_name="create_refund",
            effect_class=EffectClass.IRREVERSIBLE,
            arguments={},
            call_ctx=CallContext(),
            now=1000.0,
        )
    )
    assert r_ok.decision == PolicyDecision.ALLOW

    r_denied = await engine.evaluate(
        EvaluationContext(
            tool_name="cancel_subscription",
            effect_class=EffectClass.IDEMPOTENT,
            arguments={},
            call_ctx=CallContext(),
            now=1000.0,
        )
    )
    assert r_denied.decision == PolicyDecision.DENY
    assert r_denied.rule_ids == ["no_sub_cancel", "allowlist"]


async def test_rule_repeat_requires_approval_end_to_end() -> None:
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42))
    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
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
                id="repeat_hold",
                type=PolicyRuleType.REPEAT_REQUIRES_APPROVAL,
                tools=["create_refund"],
            )
        ],
    )
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams)

    async with Client(proxy.server) as client:
        r1 = await client.call_tool(
            "create_refund", {"payment_intent": "pi_0001", "amount": "10.00"}
        )
        assert r1.is_error is False

        # Intentional repeat with `_meta["ablate/intent_repeat"] = True` -> HOLD!
        r2 = await client.call_tool(
            "create_refund",
            {"payment_intent": "pi_0001", "amount": "10.00"},
            meta={"ablate/intent_repeat": True},
        )
        assert r2.meta is not None
        assert r2.meta["ablate/decision"] == "HOLD"
        assert "repeat_hold" in r2.meta["ablate/rule_ids"]

    assert len(world.refunds) == 1


@pytest.mark.parametrize(
    ("iso_ts", "expected"),
    [
        ("2026-11-23T08:59:59+00:00", PolicyDecision.HOLD),  # Monday before 09:00
        ("2026-11-23T09:00:00+00:00", PolicyDecision.ALLOW),  # Monday at 09:00
        ("2026-11-23T16:59:59+00:00", PolicyDecision.ALLOW),  # Monday before 17:00
        ("2026-11-23T17:00:00+00:00", PolicyDecision.HOLD),  # Monday at 17:00
        ("2026-11-22T12:00:00+00:00", PolicyDecision.HOLD),  # Sunday midday
    ],
)
async def test_rule_business_hours_only_table(
    iso_ts: str, expected: PolicyDecision
) -> None:
    ts = datetime.fromisoformat(iso_ts).astimezone(UTC).timestamp()
    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        policies=[
            PolicyRuleConfig(
                id="biz_hours",
                type=PolicyRuleType.BUSINESS_HOURS_ONLY,
                tools=["create_refund"],
                timezone="UTC",
                start_hour=9,
                end_hour=17,
                weekdays_only=True,
                action="HOLD",
            )
        ],
    )
    res = await PolicyEngine(cfg).evaluate(
        EvaluationContext(
            tool_name="create_refund",
            effect_class=EffectClass.IRREVERSIBLE,
            arguments={"amount": "10.00"},
            call_ctx=CallContext(),
            now=ts,
        )
    )
    assert res.decision == expected


async def test_lookup_failure_on_irreversible_fails_closed_with_lookup_failed() -> None:
    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        policies=[
            PolicyRuleConfig(
                id="within_ref",
                type=PolicyRuleType.REFUND_WITHIN_REFUNDABLE,
                tools=["create_refund"],
                lookup_tool="retrieve_payment_intent",
            )
        ],
    )

    async def _failing_caller(_tool: str, _args: dict[str, Any]) -> types.CallToolResult:
        raise RuntimeError("upstream connection dropped")

    res = await PolicyEngine(cfg).evaluate(
        EvaluationContext(
            tool_name="create_refund",
            effect_class=EffectClass.IRREVERSIBLE,
            arguments={"payment_intent": "pi_0001", "amount": "10.00"},
            call_ctx=CallContext(),
            now=1000.0,
            lookups=LookupCache(_failing_caller),
        )
    )
    assert res.decision == PolicyDecision.DENY
    assert res.rule_ids == ["LOOKUP_FAILED"]


def test_policy_test_cli_matches_golden_file() -> None:
    """M4 exit test: `ablate guard policy test` output matches golden file."""
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "guard",
            "policy",
            "test",
            "--config",
            str(GOLDEN_DIR / "policy_config.yaml"),
            "--cases",
            str(GOLDEN_DIR / "policy_cases.yaml"),
        ],
    )
    assert result.exit_code == 0, result.output
    expected = (GOLDEN_DIR / "policy_test.golden.txt").read_text(encoding="utf-8")
    assert result.output == expected
