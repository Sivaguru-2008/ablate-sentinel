# ForgeHacks contribution record

**Ablate Sentinel extends an existing project.** The submission is the December work on safe execution of agent-issued financial actions. The underlying Buildathon application and earlier Guard work are excluded from the claim of new work.

## Prior work

The original Google Buildathon application staged changes across simulated ERP, warehouse and billing services, checked invariants and attempted compensating operations. The November 21 repository history includes the Mission Control UI at `a2677c2`.

The comparison snapshot labelled November Guard was committed on **December 24** as `a6d6024` and tagged `v0.1-november-baseline`. Its commit date does not establish when every file was authored. We conservatively count the entire snapshot as prior work, including the transparent MCP proxy, exact-operation fence, basic read-back, policy engine, approval queue, audit log, billing simulator and 71 reported Guard tests.

## December work

| Date | Commit | What changed | Where to inspect |
|---|---|---|---|
| Dec 24 | `01574fb` | Added resource locks across changed arguments, stricter reconciliation, approved-repeat handling, receipts, Stripe adapter, initial evaluation and Command Center. | [Fence](ablate/guard/fence.py), [reconciliation](ablate/guard/reconcile.py), [receipts](ablate/guard/receipts.py) |
| Dec 24 | `f2d4504` | Added authenticated operator decisions, replay checks, emergency release requirements and actual frozen-worktree comparison. Distinguished six new cases from earlier seed variants. | [Evaluation](BENCHMARK_RESULTS.md), [server tests](tests/guard/test_sentinel_server.py) |
| Dec 24 | `91d3bc8` | Recorded a real Gemini agent using MCP against simulated billing. Two attempts produced $30 without protection and $15 with Sentinel. | [Model trajectory](benchmarks/results/live_gemini_mcp_results.json) |
| Dec 25 | `e2d59f1` | Added operation metadata, stable upstream keys, successful-status matching, test payments, durable restart verification and read-back. Preserved prior failures. | [Stripe verification](STRIPE_VERIFICATION.md), [prior attempts](benchmarks/results/stripe_test_mode_prior_attempts.json) |
| Dec 26 IST | `a69d32a` | Added the side-by-side review, filtered evidence API, offline-only judge control, tests, architecture diagrams and narrated screen recording. | [Viewer](ablate/command_center.html), [evidence checks](ablate/judge_evidence.py), [recording](docs/media/Ablate-Sentinel.mp4) |
| Dec 26 IST | `574f25f` | Added interactive replay, refund charts, a filterable ledger and mobile operator views. Re-recorded the demo with the same narration and refreshed the screenshots. | [Overview](docs/media/refund-review.png), [Stripe cases](docs/media/stripe-cases.png), [operator console](ablate/operator.html) |
| Dec 26 IST | `052ba22` | Added a separate public website, browser-only receipt replay, captioned film player and static deployment package. The local payment runtime stays separate. | [Site guide](docs/PUBLIC_SITE.md), [build](scripts/build_public.py), [tests](tests/guard/test_public_site.py) |
| Dec 26 IST | `816099f` | Connected support requests to the Sentinel fence, local test ledger, approval queue, receipts, saved replies and case history. Both review roles are simulated locally. | [Refund inbox](docs/media/refund-inbox.png), [service](ablate/refund_desk.py), [workflow tests](tests/guard/test_refund_desk.py) |
| Dec 26 IST | `2d3c3bc` | Displayed payment locks and recovery checks in each case. Added exact retry replay, cross-order review, independent receipt comparison and a separate view of recorded experiments. Blocked case closure on verification failures. | [Protection view](ablate/desk/protection.js), [service](ablate/refund_desk.py), [workflow tests](tests/guard/test_refund_desk.py) |
| Dec 26–27 IST | `2d45a76`–`0d52a00` | Documented support workflows and Protection verification, finalized ForgeHacks submission docs and combined workbench, and pointed publication docs to `Sivaguru-2008/ablate-sentinel`. | [Checklist](FINAL_SUBMISSION_CHECKLIST.md), [README](README.md), [Devpost copy](DEVPOST_SUBMISSION.md) |
| Dec 27 IST | `HEAD` | Hardened receipts with `sig_alg`/`key_id` + legacy SQLite migration, added opt-in bounded cursor pagination in reconciliation, added opt-in `sentinel_resource_lock_wait_seconds` for in-flight `EXECUTING` locks, expanded CI (`scripts/` lint, full offline pytest, `ui` build), added `.gitattributes`, and synced submission docs (`133 passed, 2 skipped`). | [Receipts](ablate/guard/receipts.py), [reconcile](ablate/guard/reconcile.py), [fence](ablate/guard/fence.py), [tests](tests/guard/test_improvements.py) |

## How to audit

```sh
git log --format="%h %as %s" a2677c2..HEAD
git diff --stat a2677c2..v0.1-november-baseline
git diff --stat v0.1-november-baseline..HEAD
git diff --exit-code e2d59f1..HEAD -- benchmarks/results
```

The tag names the exact comparison tree. The [offline evaluation](benchmarks/results/p0_eval_results.json) ran it in a separate worktree. The earlier arena used changed seeds, while the later evaluation includes six distinct additional scenarios. These are team-designed scenarios, without independent external validation.

## Eligibility and disclosure

The [rules](https://forgehacks-december-2026.devpost.com/rules) require substantial event-period work and disclosure of pre-existing work. Organizer confirmation has not been received. Check all team members’ eligibility, consent where applicable, and any prior October submission history before filing. AI tools assisted development and release preparation. The live Gemini trajectory is the separate evidence of AI use in the product.

### Organizer message · draft only

Hello ForgeHacks team,

We plan to enter Ablate Sentinel in AI + Cybersecurity. Our November Google Buildathon project handled staged operations across simulated enterprise services. We also treat the original Guard proxy, exact-request matching and basic reconciliation as prior work. During the December event we built payment-level retry protection, evidence-based recovery, execution receipts, a Stripe Test Mode experiment suite and a new dashboard. We have preserved a baseline tag and a commit-by-commit disclosure.

Does this extension qualify under the existing-project rule if we submit only the December contribution for judging? We can provide the diff and test evidence. Thank you.
