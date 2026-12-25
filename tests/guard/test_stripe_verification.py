"""Tests of the actual benchmark entry points. All network calls stay on loopback."""

import json
from unittest.mock import Mock

import pytest

from ablate.guard.identity import CallContext
from ablate.guard.integrations.stripe_adapter import (
    StripeClient,
    StripeSafetyError,
    refund_key,
    run_stripe_refund_scenario,
)
from ablate.guard.receipts import ExecutionReceipt, compute_evidence_hash
from benchmarks import run_stripe_test_mode as bench
from benchmarks.stripe_mock import start_mock_stripe_server


@pytest.fixture
def loopback():
    server, state = start_mock_stripe_server()
    try:
        yield server.server_port, state
    finally:
        server.shutdown()
        server.server_close()


async def test_full_offline_run(tmp_path, loopback, monkeypatch):
    port, state = loopback
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_must_never_be_used")
    report = await bench.run(tmp_path, port)
    assert report["mode"] == "contract_test_mock_stripe"
    assert report["status"] == "PASS"
    assert not (tmp_path / "stripe_test_mode_results.json").exists()
    cases = report["cases"]
    assert [c["total_refunded_cents"] for c in cases.values()] == [
        3000,
        1500,
        1500,
        3000,
        3000,
        1500,
    ]
    assert len({c["payment"]["id"] for c in cases.values()}) == 6
    for name, case in cases.items():
        pi = case["payment"]["id"]
        posts = [(amount, key) for p, amount, key in state["refund_posts"] if p == pi]
        keys = case["keys"]
        expected = [None, None] if name == "A" else keys * 2 if name == "B" else keys
        assert posts == [(1500, key) for key in expected]
        for receipt in case["receipts"]:
            assert ExecutionReceipt(**receipt).verify()
            if receipt["decision"] == "SUPPRESSED_RECONCILED":
                assert receipt["evidence_hash"] == compute_evidence_hash(case["reads"][0])
    assert cases["C"]["receipts"][0]["decision"] == "BLOCKED_RESOURCE_LOCK"
    assert cases["D"]["prior"][0]["id"] not in cases["D"]["receipts"][-1]["evidence_summary"]
    assert len(set(cases["E"]["keys"])) == 2
    assert cases["restart"]["interrupted_state"] == "EXECUTING"
    assert cases["restart"]["receipts"][0]["state_before"] == "AMBIGUOUS"
    assert "must-never-be-exported" not in json.dumps(report)
    assert "sk_live" not in json.dumps(report)


async def test_missing_or_live_credentials_block_before_network(tmp_path, monkeypatch):
    monkeypatch.delenv("STRIPE_TEST_KEY", raising=False)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    request = Mock(side_effect=AssertionError)
    monkeypatch.setattr(StripeClient, "_request", request)
    for value in (None, "sk_live_forbidden", "rk_live_forbidden", "pk_test_invalid"):
        if value:
            monkeypatch.setenv("STRIPE_SECRET_KEY", value)
        report = await bench.run(tmp_path)
        assert report["status"] == "BLOCKED"
        assert all(c["status"] == "NOT_RUN" for c in report["cases"].values())
        assert not value or value not in json.dumps(report)
    request.assert_not_called()
    assert len(list((tmp_path / "stripe_runs").glob("*/report.json"))) == 4
    with pytest.raises(StripeSafetyError):
        StripeClient("sk_live_forbidden", allow_live_keys=True)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "rk_test_synthetic")
    client = bench.client_for(None)
    assert client.api_key == "rk_test_synthetic"
    assert client.api_key not in repr(client)


@pytest.mark.parametrize("status", ["pending", "failed", "requires_action", "canceled"])
async def test_unsettled_response_without_transport_fault(loopback, status):
    port, state = loopback
    state["new_refund_status"] = status
    outcome = await run_stripe_refund_scenario(
        client=bench.client_for(port),
        payment_intent_id="pi_mock",
        amount_cents=1500,
        protected=True,
        inject_lost_response=False,
    )
    assert outcome["decision"] == "AMBIGUOUS_NEEDS_REVIEW"
    assert outcome["total_refunded_cents"] == 0
    assert len(state["refund_posts"]) == 1


async def test_no_control_retry_on_real_timeout(monkeypatch):
    client = StripeClient("sk_test_synthetic")
    monkeypatch.setattr(client, "list_refunds", lambda pi: {"data": [], "has_more": False})
    timeout = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(client, "create_refund", timeout)
    with pytest.raises(TimeoutError):
        await run_stripe_refund_scenario(
            client=client,
            payment_intent_id="pi_mock",
            amount_cents=1500,
            protected=False,
        )
    timeout.assert_called_once()


@pytest.mark.parametrize("missing", [True, False])
async def test_unresolved_read_never_reissues_refund(tmp_path, loopback, missing):
    port, state = loopback
    client = bench.client_for(port)
    args = bench.operation("pi_mock")
    cfg = bench.build_stripe_guard_config()
    key = refund_key(args, CallContext(tenant=cfg.tenant), cfg)
    db = tmp_path / "guard.sqlite"
    case = {"receipts": [], "observed_posts": [], "reads": [], "matched": {}}
    await bench.protected(client, db, args, case, action="lose", original_key=key)
    if missing:
        state["refunds"].clear()
    else:
        state["refunds"][0]["status"] = "pending"
    with pytest.raises(bench.CheckFailed, match="successful decision missing"):
        await bench.protected(client, db, args, case, action="retry", original_key=key)
    assert case["receipts"][-1]["decision"] == "AMBIGUOUS_NEEDS_REVIEW"
    assert len(state["refund_posts"]) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("livemode", True),
        ("status", "processing"),
        ("amount_received", 9900),
        ("currency", "eur"),
        ("metadata", {}),
    ],
)
def test_requires_paid_test_payment_for_this_case(loopback, field, value):
    port, state = loopback
    client = bench.client_for(port)
    pi = client.create_test_payment("ref")["id"]
    state["payments"][pi][field] = value
    with pytest.raises(bench.CheckFailed):
        bench.verify_payment(client, pi, "ref")
    assert not state["refund_posts"]
