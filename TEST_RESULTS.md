# Ablate — Test Results

Run: 2026-11-21 · Windows 11 · Python 3.12.10 · pytest 9.2.0
Command: `python -m pytest tests -v`
**Result: 12 passed, 0 failed (64.8 s)**

| Feature claimed | Test that proves it | Result |
|---|---|---|
| Shadow-twin staging: zero live writes, read-your-own-writes | `test_read_your_own_writes_and_zero_live_writes_during_staging` | PASS |
| Invariant gate L1: ledger must balance | `test_layer1_ledger_balance_violation_aborts_in_shadow` | PASS |
| Invariant gate L1: no negative inventory | `test_layer1_negative_inventory_violation_aborts_in_shadow` | PASS |
| Invariant gate L2: dollar cap → human-in-the-loop | `test_layer2_dollar_cap_exceeded_escalates_to_hitl` | PASS |
| Invariant gate L3: prompt-injection taint + IBAN integrity | `test_layer3_prompt_injection_taint_and_iban_integrity_abort` | PASS |
| Reverse-Saga rollback restores exact state hashes | `test_reverse_saga_restores_exact_hashes_when_aegis_enabled` | PASS |
| Control: without Ablate, partial corruption happens | `test_unprotected_execution_causes_partial_corruption_when_aegis_disabled` | PASS |
| Pivot rule: irreversible tool runs strictly last | `test_single_pivot_tool_is_sorted_strictly_last_on_commit` | PASS |
| Pivot rule: two pivots in one tx rejected | `test_two_pivot_tools_in_one_transaction_rejected_with_pivot_limit_exceeded` | PASS |
| ETag guard: concurrent human edit is quarantined | `test_erp_etag_mismatch_quarantines_concurrent_human_edit` | PASS |
| Commutative delta undo keeps inventory math correct | `test_wms_commutative_delta_undo_preserves_inventory_math` | PASS |
| End-to-end 15-episode benchmark | `test_15_episode_ablate_benchmark_suite` | PASS |

Live deployment check: the Cloud Run MCP endpoint
(`https://ablate-324699159359.asia-south1.run.app/mcp`) answered `initialize`
(server `ablate-transactional-proxy` v0.2.0) and `tools/list`, both directly and through `ablate_tx/mcp_stdio.py`.

## Raw pytest output

```
============================= test session starts =============================
platform win32 -- Python 3.12.10, pytest-9.2.0, pluggy-1.7.0 -- C:\Users\SIVAGU~1.M\AppData\Local\Temp\claude\60bf53538247e159\41430af7-0cbf-4d1c-ab7f-1c7affeb658a\scratchpad\venv\Scripts\python.exe
rootdir: C:\Users\SIVAGURU R.M\OneDrive\Desktop\google hack\Ablate
configfile: pyproject.toml
plugins: anyio-4.16.0
collecting ... collected 12 items

tests/test_bench_suite.py::test_15_episode_ablate_benchmark_suite PASSED [  8%]
tests/test_etag_conflict_guard.py::test_wms_commutative_delta_undo_preserves_inventory_math PASSED [ 16%]
tests/test_etag_conflict_guard.py::test_erp_etag_mismatch_quarantines_concurrent_human_edit PASSED [ 25%]
tests/test_pivot_rule.py::test_single_pivot_tool_is_sorted_strictly_last_on_commit PASSED [ 33%]
tests/test_pivot_rule.py::test_two_pivot_tools_in_one_transaction_rejected_with_pivot_limit_exceeded PASSED [ 41%]
tests/test_saga_rollback.py::test_reverse_saga_restores_exact_hashes_when_aegis_enabled PASSED [ 50%]
tests/test_saga_rollback.py::test_unprotected_execution_causes_partial_corruption_when_aegis_disabled PASSED [ 58%]
tests/test_shadow_and_invariants.py::test_read_your_own_writes_and_zero_live_writes_during_staging PASSED [ 66%]
tests/test_shadow_and_invariants.py::test_layer1_ledger_balance_violation_aborts_in_shadow PASSED [ 75%]
tests/test_shadow_and_invariants.py::test_layer1_negative_inventory_violation_aborts_in_shadow PASSED [ 83%]
tests/test_shadow_and_invariants.py::test_layer2_dollar_cap_exceeded_escalates_to_hitl PASSED [ 91%]
tests/test_shadow_and_invariants.py::test_layer3_prompt_injection_taint_and_iban_integrity_abort PASSED [100%]

======================== 12 passed in 64.76s (0:01:04) ========================
```

Reproduce: `pip install -e . pytest` then `python -m pytest tests -v`
