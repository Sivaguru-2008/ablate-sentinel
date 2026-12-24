"""M1 exit tests: fake billing world invariants, faults, determinism, and MCP server."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp import Client

from ablate.world.billing import (
    BillingError,
    BillingTimeoutError,
    BillingUpstream500Error,
    BillingWorld,
    FaultInjector,
    FaultSpec,
    FaultType,
)
from ablate.world.billing.server import build_billing_mcp_server


def test_seeded_counts_and_determinism() -> None:
    w1 = BillingWorld(seed=123)
    w2 = BillingWorld(seed=123)
    w3 = BillingWorld(seed=999)

    assert len(w1.customers) == 20
    assert len(w1.payment_intents) == 60
    assert w1.state_hash() == w2.state_hash()
    assert w1.state_hash() != w3.state_hash()

    # Identical call sequence yields identical state hash
    for w in (w1, w2):
        w.create_refund("pi_0001", "10.00", reason="duplicate")
        w.create_credit("cus_0001", 25, memo="goodwill")
        item = w.create_invoice_item("cus_0001", "12.50", description="addon")
        w.delete_invoice_item(item["id"])
        w.cancel_subscription("sub_0001")
        w.check_invariants()

    assert w1.state_hash() == w2.state_hash()
    assert len(w1.effect_log) == 5


def test_domain_rules_refund_and_invoice_finalization() -> None:
    world = BillingWorld(seed=42)
    pi = world.retrieve_payment_intent("pi_0001")
    captured = Decimal(pi["captured"])
    assert captured > Decimal("0.00")

    # Refund full captured amount succeeds
    ref = world.create_refund("pi_0001", str(captured), reason="full refund")
    assert Decimal(ref["amount"]) == captured

    # Any additional refund must fail with exceeds_refundable
    with pytest.raises(BillingError) as exc_info:
        world.create_refund("pi_0001", "0.01")
    assert exc_info.value.code == "exceeds_refundable"

    # Non-positive refund rejected
    with pytest.raises(BillingError) as exc_info:
        world.create_refund("pi_0002", "0")
    assert exc_info.value.code == "invalid_amount"

    # Even customer's seeded invoice (in_0002) is finalized -> cannot delete its item (ii_0002)
    inv_finalized = world.retrieve_invoice("in_0002")
    assert inv_finalized["finalized"] is True
    with pytest.raises(BillingError) as exc_info:
        world.delete_invoice_item("ii_0002")
    assert exc_info.value.code == "invoice_finalized"

    # Odd customer's seeded invoice (in_0001) is draft -> can delete its item once, not twice
    inv_draft = world.retrieve_invoice("in_0001")
    assert inv_draft["finalized"] is False
    deleted = world.delete_invoice_item("ii_0001")
    assert deleted["deleted"] is True
    with pytest.raises(BillingError) as exc_info:
        world.delete_invoice_item("ii_0001")
    assert exc_info.value.code == "already_deleted"

    world.check_invariants()


def test_timeout_after_commit_leaves_refund_in_state() -> None:
    faults = FaultInjector(
        specs=[
            FaultSpec(
                tool="create_refund",
                nth_call=1,
                fault=FaultType.TIMEOUT_AFTER_COMMIT,
            )
        ]
    )
    world = BillingWorld(seed=42, faults=faults)
    before_hash = world.state_hash()

    with pytest.raises(BillingTimeoutError):
        world.create_refund("pi_0001", "10.00", reason="customer request")

    # Refund MUST be committed in state despite the timeout
    assert world.state_hash() != before_hash
    refunds = world.list_refunds("pi_0001")["data"]
    assert len(refunds) == 1
    assert refunds[0]["amount"] == "10.00"
    assert len(world.effect_log) == 1
    world.check_invariants()


def test_pre_commit_faults_leave_state_unchanged() -> None:
    faults = FaultInjector(
        specs=[
            FaultSpec(tool="create_refund", nth_call=1, fault=FaultType.TIMEOUT_BEFORE_COMMIT),
            FaultSpec(tool="create_refund", nth_call=2, fault=FaultType.HTTP_500_BEFORE_COMMIT),
        ]
    )
    world = BillingWorld(seed=42, faults=faults)
    before_hash = world.state_hash()

    with pytest.raises(BillingTimeoutError):
        world.create_refund("pi_0001", "10.00")
    assert world.state_hash() == before_hash
    assert len(world.refunds) == 0

    with pytest.raises(BillingUpstream500Error):
        world.create_refund("pi_0001", "10.00")
    assert world.state_hash() == before_hash
    assert len(world.refunds) == 0

    # 3rd call succeeds cleanly
    ref = world.create_refund("pi_0001", "10.00")
    assert ref["amount"] == "10.00"
    assert len(world.refunds) == 1
    world.check_invariants()


# ----------------------------------------------------------------------
# Property test: 1,000 random valid and invalid calls preserve invariants
# ----------------------------------------------------------------------

_TOOL_NAMES = [
    "list_customers",
    "retrieve_payment_intent",
    "list_refunds",
    "retrieve_invoice",
    "create_refund",
    "create_credit",
    "create_invoice_item",
    "delete_invoice_item",
    "cancel_subscription",
]

_op_strategy = st.fixed_dictionaries(
    {
        "tool": st.sampled_from(_TOOL_NAMES),
        "cust_idx": st.integers(min_value=1, max_value=22),  # 21-22 invalid
        "pi_idx": st.integers(min_value=1, max_value=64),  # 61-64 invalid
        "inv_idx": st.integers(min_value=1, max_value=24),
        "item_idx": st.integers(min_value=1, max_value=30),
        "sub_idx": st.integers(min_value=1, max_value=22),
        "amount": st.one_of(
            st.decimals(min_value=Decimal("-50.00"), max_value=Decimal("1000.00"), places=2),
            st.just("0"),
            st.just("not-a-number"),
        ),
    }
)


@settings(max_examples=20, deadline=None)
@given(ops=st.lists(_op_strategy, min_size=50, max_size=50))
def test_invariants_hold_under_1000_random_calls(ops: list[dict]) -> None:
    """20 examples x 50 calls = 1,000 random valid and invalid calls."""
    world = BillingWorld(seed=42)
    for op in ops:
        tool = op["tool"]
        cid = f"cus_{op['cust_idx']:04d}"
        pi_id = f"pi_{op['pi_idx']:04d}"
        inv_id = f"in_{op['inv_idx']:04d}"
        item_id = f"ii_{op['item_idx']:04d}"
        sub_id = f"sub_{op['sub_idx']:04d}"
        amt = op["amount"]

        try:
            if tool == "list_customers":
                world.call_tool(tool, {"limit": 10})
            elif tool == "retrieve_payment_intent":
                world.call_tool(tool, {"payment_intent": pi_id})
            elif tool == "list_refunds":
                world.call_tool(tool, {"payment_intent": pi_id})
            elif tool == "retrieve_invoice":
                world.call_tool(tool, {"invoice": inv_id})
            elif tool == "create_refund":
                world.call_tool(tool, {"payment_intent": pi_id, "amount": amt, "reason": "test"})
            elif tool == "create_credit":
                world.call_tool(tool, {"customer": cid, "amount": amt, "memo": "test"})
            elif tool == "create_invoice_item":
                world.call_tool(
                    tool,
                    {"customer": cid, "amount": amt, "description": "line"},
                )
            elif tool == "delete_invoice_item":
                world.call_tool(tool, {"id": item_id})
            elif tool == "cancel_subscription":
                world.call_tool(tool, {"id": sub_id})
        except BillingError:
            pass

        world.check_invariants()


async def test_billing_mcp_server_tools_annotations_and_resources() -> None:
    server, world = build_billing_mcp_server(BillingWorld(seed=42))
    async with Client(server) as client:
        tools_res = await client.list_tools()
        by_name = {t.name: t for t in tools_res.tools}
        assert set(by_name.keys()) == set(_TOOL_NAMES)

        # Verify read annotations
        read_tools = (
            "list_customers",
            "retrieve_payment_intent",
            "list_refunds",
            "retrieve_invoice",
        )
        for read_name in read_tools:
            ann = by_name[read_name].annotations
            assert ann is not None
            assert ann.read_only_hint is True
            assert ann.destructive_hint is False
            assert ann.idempotent_hint is True

        # Verify write annotations
        assert by_name["create_refund"].annotations is not None
        assert by_name["create_refund"].annotations.read_only_hint is False
        assert by_name["create_refund"].annotations.destructive_hint is True
        assert by_name["create_refund"].annotations.idempotent_hint is False

        assert by_name["cancel_subscription"].annotations is not None
        assert by_name["cancel_subscription"].annotations.idempotent_hint is True

        # Call read and write tools over MCP
        pi_res = await client.call_tool("retrieve_payment_intent", {"payment_intent": "pi_0001"})
        assert not pi_res.is_error
        assert pi_res.structured_content is not None
        assert pi_res.structured_content["id"] == "pi_0001"

        ref_res = await client.call_tool(
            "create_refund", {"payment_intent": "pi_0001", "amount": 10, "reason": "mcp test"}
        )
        assert not ref_res.is_error
        assert len(world.refunds) == 1

        # Read admin resources
        state_res = await client.read_resource("billing://admin/state")
        state_payload = json.loads(state_res.contents[0].text)
        assert state_payload["state_hash"] == world.state_hash()

        effects_res = await client.read_resource("billing://admin/effects")
        effects_payload = json.loads(effects_res.contents[0].text)
        assert len(effects_payload["effects"]) == 1
