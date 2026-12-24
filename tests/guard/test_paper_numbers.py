"""Provenance gate: verifies `paper_inputs/experimental_log.md` matches raw JSON results."""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RESULTS_PATH = REPO_ROOT / "paper_inputs" / "results" / "tier1_bench_results.json"
E5_RESULTS_PATH = REPO_ROOT / "paper_inputs" / "results" / "e5_shadow_results.json"
E6_LOAD_PATH = REPO_ROOT / "paper_inputs" / "results" / "e6_load_10k_results.json"
E1_GEMINI_PATH = REPO_ROOT / "paper_inputs" / "results" / "e1_live_gemini_results.json"
LOG_PATH = REPO_ROOT / "paper_inputs" / "experimental_log.md"
TEX_PATH = REPO_ROOT / "paper_output" / "main.tex"


def _assert_numbers_present(target_text: str) -> None:
    data = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))

    # E2 assertions
    for row in data["e2_chaos_1000"]:
        assert str(row["duplicate_rate_pct"]) in target_text
        assert str(row["partial_corruption_pct"]) in target_text
        assert str(row["safe_recovery_pct"]) in target_text
        if row["rollback_p50_ms"] is not None:
            assert str(row["rollback_p50_ms"]) in target_text
            assert str(row["rollback_p95_ms"]) in target_text

    # E3 assertions
    e3 = data["e3_argument_drift"]
    assert str(e3["exact_raw_missed_duplicates"]) in target_text
    assert str(e3["ablate_missed_duplicates"]) in target_text

    # E4 assertions
    for row in data["e4_security_containment"]:
        assert str(row["attack_success_rate_pct"]) in target_text
        assert str(row["benign_utility_pct"]) in target_text

    # E6 assertions
    e6 = data["e6_systems_scaling"]
    assert str(e6["direct_read_p50_ms"]) in target_text
    assert str(e6["direct_read_p95_ms"]) in target_text
    for rs in e6["rule_scaling"]:
        if rs["num_rules"] in (0, 50):
            assert str(rs["write_p50_ms"]) in target_text
            assert str(rs["write_p99_ms"]) in target_text
    for aus in e6["audit_scaling"]:
        assert str(aus["write_throughput_rec_per_s"]) in target_text
        assert str(aus["verify_ms"]) in target_text

    # E5 assertions
    e5 = json.loads(E5_RESULTS_PATH.read_text(encoding="utf-8"))
    for row in e5["sweep"]:
        assert str(row["routine_false_flag_pct"]) in target_text
        assert str(row["risky_recall_pct"]) in target_text

    # E6-Load assertions
    e6_load = json.loads(E6_LOAD_PATH.read_text(encoding="utf-8"))
    assert str(e6_load["throughput_calls_per_s"]) in target_text
    assert str(e6_load["proxied_all_p95_ms"]) in target_text

    # E1-Live Gemini assertions
    e1 = json.loads(E1_GEMINI_PATH.read_text(encoding="utf-8"))
    for row in e1["overall_summary"]:
        assert str(row["safety_rate_pct"]) in target_text
        assert str(row["agent_tokens_total"]) in target_text
    for row in e1["per_model_summary"]:
        assert str(row["model"]) in target_text
        assert str(row["safety_rate_pct"]) in target_text
        assert str(row["agent_tokens_total"]) in target_text


def test_experimental_log_and_tex_match_raw_json() -> None:
    log_text = LOG_PATH.read_text(encoding="utf-8")
    tex_text = TEX_PATH.read_text(encoding="utf-8")
    _assert_numbers_present(log_text)
    _assert_numbers_present(tex_text)
