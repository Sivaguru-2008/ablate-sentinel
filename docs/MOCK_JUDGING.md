# Mock panel review

Review of the local release on 26 December IST. This is a simulated judge assessment by the release assistant, without organizer or independent human scores. Each criterion carries 20 points under the [published rules](https://forgehacks-december-2026.devpost.com/rules).

| Criterion | Score | Evidence and principal deduction |
|---|---:|---|
| Real-world impact and relevance | 17/20 | Support teams can see the extra $15 and show the correct receipt. No merchant pilot, observed incident rate or measured support time savings. |
| Technical implementation and AI use | 18/20 | Two real Gemini tool trajectories, separate Stripe execution, charge read-back, a killed worker and eight verified checksums. No combined model-to-Stripe run or multi-replica recovery evidence. |
| Innovation and creativity | 17/20 | A payment lock catches a one-cent change. Operation IDs distinguish equal refunds, and a prior implementation supplies a useful comparison. The mechanisms rely on established payment and distributed systems techniques. |
| Execution and completeness | 17/20 | Clean local startup, 133 passes (2 skipped), 6/6 Stripe cases and 5/6 additional offline cases. Added opt-in bounded wait for in-flight locks, bounded pagination in reconciliation, and `sig_alg`/`key_id` receipts. GitHub repo is published; hosted video URL still outstanding. |
| Presentation and communication | 18/20 | The opening comparison explains the failure before introducing MCP. The recorded receipt and architecture drawings show why the outcomes differ. Small receipt hashes are best inspected interactively. |
| **Total** | **87/100** | Local assessment only. Missing hosted video URL can prevent judging regardless of this score. |

## First-time viewer test

Within the first 20 seconds, a viewer can name the authorized amount, the lost reply and the duplicate risk. At 0:20 the trace explains the agent’s retry. At 0:40 the source switches to Stripe Test Mode. At 0:50 a button runs a local simulation. The source label changes with it. At 1:25 the changed amount illustrates the value of a payment lock. At 1:55 the restart case gives the reviewer a concrete reliability check.

The README opens with a customer problem, the two totals and a one-command startup after installation. The evidence table separates live Gemini, recorded Stripe, HTTP mock and offline billing. The recorded control intentionally duplicates a refund. A passing control means the test reproduced the failure.

## Corrections made during review

- Put the authorized amount and both totals above the fold on desktop. Use text labels as well as color.
- Keep the customer scenario consistent at $15. Make the local action explicit and show the data source on every evidence screen.
- Retain the 5/6 result and the simultaneous-refund trade-off beside the comparison.
- Link a captioned local video and use a branch-specific GitHub target. Check both external links before submitting.
