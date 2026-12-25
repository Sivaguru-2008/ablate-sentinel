"""Regression checks for the judge-facing, offline-only evidence viewer."""

import json
import shutil
from pathlib import Path

import pytest

from ablate.judge_evidence import recorded_evidence
from ablate.sentinel_server import BENCH_RESULTS_PATH, SentinelRuntime


def test_public_projection_is_sanitized(monkeypatch):
    monkeypatch.setenv("ABLATE_RECEIPT_SECRET", "different-local-secret")
    data = recorded_evidence(BENCH_RESULTS_PATH.parent)
    assert [c["total"] for c in data["cases"].values()] == [3000, 1500, 1500, 3000, 3000, 1500]
    assert sum(len(c["receipts"]) for c in data["cases"].values()) == 8
    assert [t["count"] for t in data["agent"]] == [2, 1]
    raw = json.dumps(data)
    for marker in ('"pi_', '"re_', "ablate-refund-", "different-local-secret", "client_secret"):
        assert marker not in raw


@pytest.mark.parametrize("change", ["run_id", "amount", "receipt", "read"])
def test_inconsistent_recording_is_rejected(tmp_path: Path, change: str):
    for name in ("stripe_test_mode_results.json", "stripe_test_mode_readback.json"):
        shutil.copyfile(BENCH_RESULTS_PATH.with_name(name), tmp_path / name)
    target = tmp_path / "stripe_test_mode_results.json"
    data = json.loads(target.read_text())
    case = data["cases"]["B"]
    if change == "run_id":
        data["run_id"] = "another-run"
    elif change == "amount":
        case["refunds"][0]["amount"] += 1
    elif change == "receipt":
        case["receipts"][0]["receipt_hash"] = "bad"
    else:
        case["reads"][0]["data"] = []
    target.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        recorded_evidence(tmp_path)


async def test_live_local_comparison_needs_no_network(tmp_path: Path, monkeypatch):
    def offline(*args, **kwargs):
        pytest.fail("The simulation must never open an upstream connection")

    monkeypatch.setattr("socket.socket.connect", offline)
    runtime = SentinelRuntime(tmp_path / "demo.db")
    try:
        trial = await runtime._run_demo_async("lost_response_exact")
        assert trial["authorized"] == 15
        assert trial["unprotected"]["total_refunded"] == 30
        assert trial["protected"]["total_refunded"] == 15
        assert trial["protected"]["receipt_verified"]
        assert len(trial["unprotected"]["refunds"]) == 2
        assert len(trial["protected"]["refunds"]) == 1
    finally:
        runtime.close()
