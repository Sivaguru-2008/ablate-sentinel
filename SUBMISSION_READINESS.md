# ForgeHacks December 2026 — Final Release Gate Checklist

## Verdict — **Stripe gate passed, submission NO-GO pending external items**

The recorded Gemini run used simulated billing. A separate deterministic runner
passed Stripe Test Mode experiments A–E and restart recovery. The public branch, video and
eligibility checks also remain open. See [Stripe verification](STRIPE_VERIFICATION.md)
and the [recorded demo](docs/media/Ablate-Sentinel.mp4). The
[final checklist](FINAL_SUBMISSION_CHECKLIST.md) tracks publication separately.

## Release Gate Status

| Requirement | Status | Evidence |
|---|---|---|
| Safety patch regression | **PASS** | Full offline suite reproduced **`133 passed, 2 skipped` in `71.54s`** via `scripts/verify_release.py` (up from `130 passed` at `0d52a00`). `ruff check ablate tests/guard scripts` and `npm --prefix ui run build` pass cleanly. [Test history](STRIPE_VERIFICATION.md#test-history) |
| Actual frozen-baseline comparison | **PASS** | Executed `v0.1-november-baseline` (`a6d6024`) inside isolated git worktree `..\.worktrees\nov-baseline` via `benchmarks/run_p0_evaluation.py` → `benchmarks/results/p0_eval_results.json` |
| Genuinely different OOD scenarios + raw `k/n` | **PASS** | Core: Sentinel `5/5` (`dup=0/3`) vs frozen Nov `4/5` (`dup=1/3`). OOD: Sentinel `5/6` (`dup=0/3`, `legit=1/2` honest trade-off) vs frozen Nov `3/6` (`dup=2/3`, `legit=1/2`) |
| `keyword_text_filter` accurately relabelled | **PASS** | Renamed from `prompt_guard`; explicitly documented as NOT an LLM-based safety guard |
| Dashboard authentication & security tests | **PASS** | Bearer auth (`SENTINEL_OPERATOR_TOKEN`, `401` tested), approval replay protection (`409` tested), emergency override justification + receipt logging (`400`/`200` tested), honest `UNKEYED_SHA256_CHECKSUM` vs `HMAC_SHA256_AUTHENTICATED` badge |
| Judge experience | **PASS locally** | Clean install, interactive refund comparison, recorded evidence, two diagrams and desktop/mobile browser checks. |
| Live AI-agent verification | **PASS** | Executed real Google Gemini (`gemini-flash-lite-latest`) through MCP (`examples/guard/live_gemini_mcp_demo.py` → `benchmarks/results/live_gemini_mcp_results.json`). Unprotected: `2` refunds (`$30.00`, `1374` tokens). Sentinel: `1` refund (`$15.00`, `SUPPRESSED_RECONCILED`, `re_0001`, `1353` tokens). |
| Stripe HTTP contract mock | **PASS locally** | [Six mock cases](benchmarks/results/contract_test_mock_stripe_results.json) including process termination and SQLite recovery. Control 2 refunds ($30), Sentinel 1 ($15). |
| Stripe Test Mode | **PASS** | [6/6 cases](benchmarks/results/stripe_test_mode_results.json). Control $30, Sentinel $15. [Read-back](benchmarks/results/stripe_test_mode_readback.json) confirmed all six charge totals, nine test refunds and eight verified Sentinel receipts. Zero production transactions. |
| Judge-accessible GitHub branch | **PASS (verify signed-out)** | Published branch `forgehacks/sentinel-2026` (default `main`) and baseline tag `v0.1-november-baseline` to [Sivaguru-2008/ablate-sentinel](https://github.com/Sivaguru-2008/ablate-sentinel). Signed-out verification pending. |
| Judge-accessible video | **PENDING** | Local 2:54.52 MP4 verified. Public hosting and signed-out access check outstanding. |
| Organizer eligibility status | **PENDING** | [Clarification drafted](FORGEHACKS_CONTRIBUTIONS.md). No approval claimed. |

## Remaining Engineering Limitations

- See [LIMITATIONS.md](LIMITATIONS.md) for the honest `ood_concurrent_legit_same_resource` trade-off (`5/6` OOD), unkeyed checksum vs HMAC signing, and offline simulation disclosures.
