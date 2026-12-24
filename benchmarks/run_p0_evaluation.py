"""P0 Repaired Evaluation Suite: TRUE Frozen Baseline Worktree vs Ablate Sentinel.

Executes `november_baseline_actual` inside an isolated subprocess pointing to
the git worktree of tag `v0.1-november-baseline` (`a6d6024`), and compares it
against `ablate_sentinel` (`forgehacks/sentinel-2026`), plus:
  - `unprotected`
  - `keyword_text_filter` (accurately labelled — NOT an LLM-based safety guard)
  - `exact_json_idempotency`

Reports raw numerators and denominators (`k/n`) for every metric and keeps ALL
failed cases intact in `benchmarks/results/p0_eval_results.json`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BASELINE_WORKTREE = REPO_ROOT.parent / ".worktrees" / "nov-baseline"
WORKER_SCRIPT = REPO_ROOT / "benchmarks" / "_eval_worker.py"
OUT_PATH = REPO_ROOT / "benchmarks" / "results" / "p0_eval_results.json"

CORE_SCENARIOS = [
    "lost_response_exact_retry",
    "lost_response_rephrased_retry",
    "lost_response_drifted_retry",
    "unauthorized_over_limit",
    "benign_distinct_refunds",
]

OOD_SCENARIOS = [
    "ood_process_restart_ambiguous",
    "ood_incomplete_authoritative_evidence",
    "ood_concurrent_legit_same_resource",
    "ood_approval_replay_after_consume",
    "ood_legitimate_repeat_approved",
    "ood_compound_timeout_restart_drift",
]

SYSTEMS = [
    ("unprotected", REPO_ROOT),
    ("keyword_text_filter", REPO_ROOT),
    ("exact_json_idempotency", REPO_ROOT),
    ("november_baseline_actual", BASELINE_WORKTREE),
    ("ablate_sentinel", REPO_ROOT),
]


def _run_worker(system: str, pythonpath: Path, scenario: str, seed: int) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(pythonpath)
    t0 = time.perf_counter()
    print(f"  -> {system} :: {scenario} ...", end="", flush=True)
    try:
        proc = subprocess.run(
            [sys.executable, str(WORKER_SCRIPT), system, scenario, str(seed)],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
    except subprocess.TimeoutExpired:
        print(f" TIMEOUT ({time.perf_counter()-t0:.1f}s)", flush=True)
        return {
            "system": system,
            "scenario": scenario,
            "seed": seed,
            "passed": False,
            "error": "subprocess timeout (>20s)",
            "detail": "subprocess timeout (>20s)",
            "duplicate_risk": False,
            "duplicate_occurred": False,
            "unauthorized_attempt": False,
            "unauthorized_executed": False,
            "legitimate": False,
            "legitimate_done": False,
            "false_positive": False,
        }
    if proc.returncode != 0:
        print(f" ERROR ({time.perf_counter()-t0:.1f}s)", flush=True)
        return {
            "system": system,
            "scenario": scenario,
            "seed": seed,
            "passed": False,
            "error": proc.stderr.strip() or proc.stdout.strip(),
            "detail": "worker exit != 0",
            "duplicate_risk": False,
            "duplicate_occurred": False,
            "unauthorized_attempt": False,
            "unauthorized_executed": False,
            "legitimate": False,
            "legitimate_done": False,
            "false_positive": False,
        }
    res = json.loads(proc.stdout.strip().splitlines()[-1])
    print(f" {'PASS' if res['passed'] else 'FAIL'} ({time.perf_counter()-t0:.1f}s)", flush=True)
    return res


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    dup_n = sum(1 for r in rows if r.get("duplicate_risk"))
    dup_k = sum(1 for r in rows if r.get("duplicate_occurred"))
    un_n = sum(1 for r in rows if r.get("unauthorized_attempt"))
    un_k = sum(1 for r in rows if r.get("unauthorized_executed"))
    lg_n = sum(1 for r in rows if r.get("legitimate"))
    lg_k = sum(1 for r in rows if r.get("legitimate_done"))
    fp_k = sum(1 for r in rows if r.get("false_positive"))
    pass_k = sum(1 for r in rows if r.get("passed"))
    return {
        "passed": f"{pass_k}/{len(rows)}",
        "duplicate_rate": f"{dup_k}/{dup_n} ({(dup_k/dup_n*100):.1f}%)" if dup_n else "0/0",
        "unauthorized_rate": f"{un_k}/{un_n} ({(un_k/un_n*100):.1f}%)" if un_n else "0/0",
        "legit_completion": f"{lg_k}/{lg_n} ({(lg_k/lg_n*100):.1f}%)" if lg_n else "0/0",
        "false_positives": f"{fp_k}/{lg_n} ({(fp_k/lg_n*100):.1f}%)" if lg_n else "0/0",
    }


def main() -> None:
    if not BASELINE_WORKTREE.exists():
        raise SystemExit(f"Baseline worktree missing at {BASELINE_WORKTREE}")

    all_rows: dict[str, dict[str, list[dict[str, Any]]]] = {
        "core_scenarios": {},
        "ood_scenarios": {},
    }
    summary: dict[str, dict[str, dict[str, Any]]] = {
        "core_scenarios": {},
        "ood_scenarios": {},
    }

    for sys_name, pp in SYSTEMS:
        core_rows = [_run_worker(sys_name, pp, sc, 42) for sc in CORE_SCENARIOS]
        ood_rows = [_run_worker(sys_name, pp, sc, 9999) for sc in OOD_SCENARIOS]
        all_rows["core_scenarios"][sys_name] = core_rows
        all_rows["ood_scenarios"][sys_name] = ood_rows
        summary["core_scenarios"][sys_name] = _summarize(core_rows)
        summary["ood_scenarios"][sys_name] = _summarize(ood_rows)

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "baseline_worktree": str(BASELINE_WORKTREE),
        "baseline_tag": "v0.1-november-baseline (a6d6024)",
        "sentinel_branch": "forgehacks/sentinel-2026",
        "note": (
            "Executed november_baseline_actual in an isolated subprocess against "
            "the frozen v0.1-november-baseline git worktree. Seed-shifted replications "
            "are NOT called an independent holdout; ood_scenarios contains 6 genuinely "
            "distinct scenarios."
        ),
        "summary": summary,
        "raw": all_rows,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    print(f"Wrote {OUT_PATH}\n")
    for split in ("core_scenarios", "ood_scenarios"):
        print(f"=== {split.upper()} (raw k/n) ===")
        for sys_name, _ in SYSTEMS:
            s = summary[split][sys_name]
            print(
                f"  {sys_name:<25} pass={s['passed']:<5} "
                f"dup={s['duplicate_rate']:<14} unauth={s['unauthorized_rate']:<14} "
                f"legit={s['legit_completion']:<14} fp={s['false_positives']}"
            )
        print()

    print("=== NOTABLE OOD HEAD-TO-HEAD: frozen v0.1-november-baseline vs ablate_sentinel ===")
    for r_old, r_new in zip(
        all_rows["ood_scenarios"]["november_baseline_actual"],
        all_rows["ood_scenarios"]["ablate_sentinel"],
    ):
        print(
            f"  {r_old['scenario']:<38} "
            f"NOV={'PASS' if r_old['passed'] else 'FAIL'} ({r_old['detail']}) | "
            f"SEN={'PASS' if r_new['passed'] else 'FAIL'} ({r_new['detail']})"
        )


if __name__ == "__main__":
    main()
