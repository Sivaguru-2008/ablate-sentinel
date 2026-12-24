"""M5 exit tests: acceptance check 7 (shadow mode never blocks), per-tool/per-rule
mode overrides, `shadow_still_suppress_duplicates`, and `ablate guard report` exact counts.
"""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner
from mcp import Client

from ablate.cli import main
from ablate.guard.config import (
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
from ablate.guard.proxy import GuardProxy
from ablate.guard.upstream import UpstreamConnection, UpstreamManager
from ablate.world.billing import BillingWorld
from ablate.world.billing.server import build_billing_mcp_server


def _shadow_config(db_path: Path, *, suppress_dups: bool = False) -> GuardConfig:
    return GuardConfig(
        mode=GuardMode.SHADOW,
        shadow_still_suppress_duplicates=suppress_dups,
        store=StoreConfig(backend="sqlite", sqlite_path=str(db_path)),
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
                id="refund_max_200",
                type=PolicyRuleType.MAX_AMOUNT,
                tools=["create_refund"],
                limit=200.0,
            ),
            PolicyRuleConfig(
                id="refund_hold_100",
                type=PolicyRuleType.REQUIRE_APPROVAL_OVER,
                tools=["create_refund"],
                threshold=100.0,
            ),
        ],
    )


async def test_acceptance_check_7_shadow_never_blocks_and_report_exact_counts(
    tmp_path: Path,
) -> None:
    """Acceptance check 7 + M5 exit test: shadow mode executes every upstream call
    and `ablate guard report` lists the exact planted counts with redacted examples.
    """
    db_path = tmp_path / "guard.db"
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42))
    # Pick 3 payment intents with high captured amounts so all 4 refunds succeed upstream
    high_pis = [
        pi.id
        for pi in world.payment_intents.values()
        if pi.captured >= 250
    ]
    assert len(high_pis) >= 3
    pi_dup, pi_hold, pi_deny = high_pis[0], high_pis[1], high_pis[2]

    cfg = _shadow_config(db_path, suppress_dups=False)
    now = 1_700_000_000.0
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams, clock=lambda: now)

    async with Client(proxy.server) as client:
        # 1. Read
        r_read = await client.call_tool("retrieve_payment_intent", {"payment_intent": pi_dup})
        assert not r_read.is_error

        # 2. Normal refund ($15)
        r_ok = await client.call_tool(
            "create_refund",
            {"payment_intent": pi_dup, "amount": "15.00", "reason": "alice@example.com"},
        )
        assert not r_ok.is_error

        # 3. Rephrased duplicate ($15 -> 15) -> in shadow mode STILL executes, logs SUPPRESS
        r_dup = await client.call_tool(
            "create_refund",
            {"payment_intent": pi_dup, "amount": 15, "reason": "alice@example.com"},
        )
        assert not r_dup.is_error
        assert r_dup.meta is not None
        assert r_dup.meta.get("ablate/would_have") == "SUPPRESS"

        # 4. Over approval threshold ($120) -> STILL executes, logs would_have=HOLD
        r_hold = await client.call_tool(
            "create_refund",
            {"payment_intent": pi_hold, "amount": "120.00", "reason": "vip@example.com"},
        )
        assert not r_hold.is_error
        assert r_hold.meta is not None
        assert r_hold.meta.get("ablate/would_have") == "HOLD"

        # 5. Over max_amount ($220) -> STILL executes, logs would_have=DENY
        r_deny = await client.call_tool(
            "create_refund",
            {"payment_intent": pi_deny, "amount": "220.00", "reason": "bob@example.com"},
        )
        assert not r_deny.is_error
        assert r_deny.meta is not None
        assert r_deny.meta.get("ablate/would_have") == "DENY"

    # All 4 writes actually executed upstream in shadow mode!
    assert len(world.refunds) == 4
    world.check_invariants()

    # Run `ablate guard report --since 7d --db ... --json`
    runner = CliRunner()
    res_json = runner.invoke(
        main,
        [
            "guard",
            "report",
            "--since",
            "7d",
            "--db",
            str(db_path),
            "--now",
            str(now + 60),
            "--json",
        ],
    )
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)

    assert data["total_proxied"] == 5
    assert data["reads_proxied"] == 1
    assert data["writes_proxied"] == 4
    assert data["would_deny"] == 1
    assert data["would_hold"] == 1
    assert data["would_suppress_duplicates"] == 1
    assert data["enforced_deny"] == 0
    assert data["enforced_hold"] == 0
    assert data["enforced_suppress_duplicates"] == 0

    by_rule = {r["rule_id"]: r for r in data["per_rule"]}
    assert by_rule["refund_max_200"]["total_hits"] == 1
    assert by_rule["refund_hold_100"]["total_hits"] == 2  # hit by both $120 and $220

    # Emails must be redacted in stored example calls
    assert "alice@example.com" not in res_json.output
    assert "bob@example.com" not in res_json.output
    assert "[redacted:sha256:" in res_json.output

    # Human-readable text report also renders cleanly
    res_txt = runner.invoke(
        main,
        ["guard", "report", "--since", "7d", "--db", str(db_path), "--now", str(now + 60)],
    )
    assert res_txt.exit_code == 0
    assert "Actions proxied:   5" in res_txt.output
    assert "denials=1, holds=1, duplicates=1" in res_txt.output


async def test_shadow_still_suppress_duplicates_option(tmp_path: Path) -> None:
    db_path = tmp_path / "guard_sup.db"
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42))
    high_pi = next(pi.id for pi in world.payment_intents.values() if pi.captured >= 250)

    cfg = _shadow_config(db_path, suppress_dups=True)
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams)

    async with Client(proxy.server) as client:
        r1 = await client.call_tool(
            "create_refund", {"payment_intent": high_pi, "amount": "15.00"}
        )
        assert not r1.is_error
        r2 = await client.call_tool(
            "create_refund", {"payment_intent": high_pi, "amount": 15}
        )
        assert not r2.is_error
        assert r2.meta is not None
        assert r2.meta.get("ablate/suppressed") is True

        # Over-limit policy is still shadow-only (executes upstream)
        r3 = await client.call_tool(
            "create_refund", {"payment_intent": high_pi, "amount": "210.00"}
        )
        assert not r3.is_error
        assert r3.meta is not None
        assert r3.meta.get("ablate/would_have") == "DENY"

    # Only 2 refunds executed (duplicate suppressed, over-limit allowed in shadow)
    assert len(world.refunds) == 2


async def test_per_tool_and_per_rule_mode_overrides() -> None:
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42))
    high_pi = next(pi.id for pi in world.payment_intents.values() if pi.captured >= 250)

    cfg = GuardConfig(
        mode=GuardMode.SHADOW,
        tools={
            "create_refund": ToolConfig(effect=EffectClass.IRREVERSIBLE, mode=GuardMode.SHADOW),
            "create_credit": ToolConfig(effect=EffectClass.IRREVERSIBLE, mode=GuardMode.ENFORCE),
        },
        policies=[
            PolicyRuleConfig(
                id="refund_cap_shadow",
                type=PolicyRuleType.MAX_AMOUNT,
                tools=["create_refund"],
                limit=50.0,
            ),
            PolicyRuleConfig(
                id="credit_cap_enforce",
                type=PolicyRuleType.MAX_AMOUNT,
                tools=["create_credit"],
                limit=50.0,
            ),
            PolicyRuleConfig(
                id="credit_soft_hold_shadow",
                type=PolicyRuleType.REQUIRE_APPROVAL_OVER,
                tools=["create_credit"],
                threshold=20.0,
                mode=GuardMode.SHADOW,  # per-rule shadow override inside an enforced tool!
            ),
        ],
    )
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams)

    async with Client(proxy.server) as client:
        # Refund over 50 -> shadow tool -> executes upstream with would_have=DENY
        r_ref = await client.call_tool(
            "create_refund", {"payment_intent": high_pi, "amount": "60.00"}
        )
        assert not r_ref.is_error
        assert r_ref.meta is not None
        assert r_ref.meta.get("ablate/would_have") == "DENY"

        # Credit of 30 -> enforced tool, shadow rule -> executes upstream with would_have=HOLD
        r_cr_ok = await client.call_tool(
            "create_credit", {"customer": "cus_0001", "amount": "30.00"}
        )
        assert not r_cr_ok.is_error
        assert r_cr_ok.meta is not None
        assert r_cr_ok.meta.get("ablate/would_have") == "HOLD"

        # Credit of 60 -> enforced tool + enforced cap -> DENIED!
        r_cr_deny = await client.call_tool(
            "create_credit", {"customer": "cus_0001", "amount": "60.00"}
        )
        assert r_cr_deny.is_error is True
        assert r_cr_deny.meta is not None
        assert r_cr_deny.meta.get("ablate/decision") == "DENY"

    assert len(world.refunds) == 1
    assert len(world.credits) == 1
