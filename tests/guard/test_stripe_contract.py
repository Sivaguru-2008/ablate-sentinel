"""Phase 3 Stripe integration contract tests (clearly labelled offline mock Stripe)
plus opt-in live Stripe Test Mode test when `STRIPE_TEST_KEY` is set.
"""

from __future__ import annotations

import time

import pytest

from ablate.guard.integrations.stripe_adapter import (
    StripeClient,
    StripeSafetyError,
    detect_stripe_test_key,
    run_stripe_refund_scenario,
)
from benchmarks.stripe_mock import start_mock_stripe_server


def test_stripe_adapter_rejects_live_key_by_default() -> None:
    with pytest.raises(StripeSafetyError):
        StripeClient(api_key="sk_live_should_never_be_allowed")


async def test_stripe_contract_unprotected_duplicates_vs_sentinel_reconciles() -> None:
    """Offline contract test: identical refund scenario with lost response."""
    # Unprotected control
    srv_unprot, _ = start_mock_stripe_server()
    try:
        base_unprot = f"http://127.0.0.1:{srv_unprot.server_port}"
        unprot_client = StripeClient(api_key="sk_test_contract_only", base_url=base_unprot)
        unprot_res = await run_stripe_refund_scenario(
            client=unprot_client,
            payment_intent_id="pi_contract_001",
            amount_cents=15000,
            protected=False,
            mode_label="contract_test_mock_stripe",
        )
    finally:
        srv_unprot.shutdown()
        srv_unprot.server_close()

    assert unprot_res["duplicate_occurred"] is True
    assert unprot_res["refund_count"] == 2
    assert unprot_res["total_refunded_cents"] == 30000

    # Protected with Ablate Sentinel
    srv_prot, state = start_mock_stripe_server()
    try:
        base_prot = f"http://127.0.0.1:{srv_prot.server_port}"
        prot_client = StripeClient(api_key="sk_test_contract_only", base_url=base_prot)
        prot_res = await run_stripe_refund_scenario(
            client=prot_client,
            payment_intent_id="pi_contract_001",
            amount_cents=15000,
            protected=True,
            mode_label="contract_test_mock_stripe",
        )
    finally:
        srv_prot.shutdown()
        srv_prot.server_close()

    assert prot_res["duplicate_occurred"] is False
    assert prot_res["refund_count"] == 1
    assert prot_res["total_refunded_cents"] == 15000
    assert prot_res["decision"] == "SUPPRESSED_RECONCILED"
    assert prot_res["receipt_verified"] is True
    assert prot_res["receipt"]["evidence_hash"] is not None
    assert len(state["idem_cache"]) == 1
    assert prot_res["upstream_idempotency_key"] in state["idem_cache"]
    assert state["refunds"][0]["metadata"]["ablate_operation_id"] == prot_res["operation_id"]


async def test_stripe_reconciliation_ignores_preexisting_same_amount_refund() -> None:
    srv, state = start_mock_stripe_server()
    try:
        state["refunds"].append(
            {
                "id": "re_previous",
                "payment_intent": "pi_contract_001",
                "amount": 1500,
                "currency": "usd",
                "status": "succeeded",
                "created": int(time.time()),
                "metadata": {"ablate_operation_id": "different_operation"},
            }
        )
        client = StripeClient(
            api_key="sk_test_contract_only", base_url=f"http://127.0.0.1:{srv.server_port}"
        )
        result = await run_stripe_refund_scenario(
            client=client, payment_intent_id="pi_contract_001", amount_cents=1500, protected=True
        )
        assert result["decision"] == "SUPPRESSED_RECONCILED"
        assert result["refund_count"] == 1
        assert result["total_refunded_cents"] == 1500
        assert "re_contract_0001" in result["receipt"]["evidence_summary"]
        assert "re_previous" not in result["receipt"]["evidence_summary"]
        assert len(state["idem_cache"]) == 1
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("status", ["pending", "failed", "canceled", "requires_action"])
async def test_stripe_non_succeeded_refunds_are_not_reconciled_as_success(status: str) -> None:
    srv, state = start_mock_stripe_server()
    try:
        state["new_refund_status"] = status
        client = StripeClient(
            api_key="sk_test_contract_only", base_url=f"http://127.0.0.1:{srv.server_port}"
        )
        result = await run_stripe_refund_scenario(
            client=client, payment_intent_id="pi_contract_001", amount_cents=1500, protected=True
        )
        assert result["decision"] == "AMBIGUOUS_NEEDS_REVIEW"
        assert result["upstream_write_calls"] == 1
        assert result["refund_count"] == 1
        assert result["total_refunded_cents"] == 0
        assert result["refund_statuses"] == {"re_contract_0001": status}
    finally:
        srv.shutdown()
        srv.server_close()


async def test_stripe_distinct_authorized_operations_use_distinct_keys() -> None:
    srv, state = start_mock_stripe_server()
    try:
        client = StripeClient(
            api_key="sk_test_contract_only", base_url=f"http://127.0.0.1:{srv.server_port}"
        )
        common = dict(
            client=client, payment_intent_id="pi_contract_001", amount_cents=1500, protected=True
        )
        a = await run_stripe_refund_scenario(**common, operation_id="order_a")
        b = await run_stripe_refund_scenario(**common, operation_id="order_b")
        assert a["refund_count"] == b["refund_count"] == 1
        assert a["upstream_idempotency_key"] != b["upstream_idempotency_key"]
        assert len(state["refunds"]) == 2
        assert len(state["idem_cache"]) == 2
        with pytest.raises(StripeSafetyError, match="already exists"):
            await run_stripe_refund_scenario(**common, operation_id="order_a")
        assert len(state["refunds"]) == 2
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.live
@pytest.mark.skipif(detect_stripe_test_key() is None, reason="STRIPE_TEST_KEY not set")
async def test_stripe_live_test_mode_smoke() -> None:
    """Opt-in live Stripe Test Mode connectivity check."""
    key = detect_stripe_test_key()
    assert key is not None
    client = StripeClient(api_key=key)
    res = client.list_refunds(None, limit=1)
    assert "data" in res
