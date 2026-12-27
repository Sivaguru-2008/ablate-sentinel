# Ablate Sentinel

**A customer authorizes a $15 refund. The payment succeeds. The reply disappears. Should the AI agent try again?**

Sentinel checks the payment record before a retry can move money again. Support teams get a decision and a receipt they can explain to the customer. Prompt filters can check the request’s wording. They cannot tell whether a payment service already acted on it.

**Track:** `AI + Cybersecurity` · **Post-prompt execution safety for tool-using AI agents**

| Proof point | Result |
|---|---|
| **Stripe Test Mode** | **6/6 scenarios** · Unprotected **2 refunds / $30** vs. Protected **1 refund / $15** · 7 authorized refunds ($105), 0 extras, **8 verified receipts** · [Read-back](STRIPE_VERIFICATION.md) |
| **Live Gemini via MCP** | Unprotected **2 refunds ($30)** vs. Protected **1 refund ($15)** · Simulated billing · [Trajectory](benchmarks/results/live_gemini_mcp_results.json) |
| **Frozen Baseline vs. Sentinel** | Core **4/5 → 5/5** · OOD **3/6 → 5/6** (1 honest concurrency trade-off) · [Comparison](BENCHMARK_RESULTS.md) |
| **Tests & Build** | **133 passed, 2 skipped** (`71.54s`) · `ruff` clean · `ui` build clean · [Checklist](FINAL_SUBMISSION_CHECKLIST.md) |

[Watch the 2:54.52 demo](docs/media/Ablate-Sentinel.mp4) · [English captions](docs/media/Ablate-Sentinel.srt) · [Devpost copy](DEVPOST_SUBMISSION.md) · [December contributions](FORGEHACKS_CONTRIBUTIONS.md) · [Evidence](#evidence)

## Open the full workbench

Use the combined workbench to try Sentinel refunds and Ablate order recovery in one local sandbox. From a checkout with Python 3.12, a virtual environment and Node.js installed, run the following commands in the repository root.

```powershell
.\.venv\Scripts\python.exe -m pip install -e .
npm.cmd --prefix ui ci
npm.cmd --prefix ui run build
.\.venv\Scripts\python.exe -m ablate.workbench
```

Open [Agent workbench](http://127.0.0.1:18856/workbench) and choose **Review order**. Check the payment, inspect the evidence and close the request with a saved reply. **Workbench** returns to the next case. Under **Order safeguards**, run the same billing failure with and without protection, inspect a suspicious transfer or see how a manager’s edit survives recovery.

The workbench stores sample refunds in `workbench-refunds.db` and order data in `.workbench-orders`. Each order test restores the sample order and policy settings. Order receipts last for the server session. The agent replays recorded calls where available and otherwise runs a script. The standalone inbox below uses a separate database.

## Start the refund inbox

From a checkout of `forgehacks/sentinel-2026`, use Python 3.12 in the repository root. No API keys, Node.js or billing account are required.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-demo.txt
.\.venv\Scripts\python.exe -m ablate.refund_desk
```

On macOS or Linux, use `python3.12` and `.venv/bin/python`. Open [Refund inbox](http://127.0.0.1:18854/). Use fictional information only.

1. Open Maya’s request. Select **Why paused?** to see why billing is paused, then close the dialog and select **Check payment**. Open **View match** for the seven checks. **Test exact retry** replays the request so you can verify that the refund ID stays the same. Inspect the receipt, edit the reply and select **Save reply & close**.
2. Use **New** to create a sample order. Enter a partial or full refund, review the amount and confirm. Select **Simulate a lost confirmation** to practice recovery.
3. Open **Approvals** to review a refund above $75. The sandbox lets you perform both roles. Sentinel blocks amounts above $200. **Activity** shows the history for each request.
4. Open [Protection](http://127.0.0.1:18854/#protection) to find open locks, approvals and failed checks. Select a customer to resume work or a decision to inspect its receipt. **Recorded tests** shows the separate Stripe Test Mode runs, Gemini tool calls with simulated billing and offline benchmark results.

The inbox compares receipts with the stored copies and confirmed refunds with the local ledger. A mismatch blocks closing the case. Without a signing key, receipt checksums detect changes but cannot authenticate the sender.

![Refund inbox with a customer request, payment check, order and activity](docs/media/refund-inbox.png)

The desk runs the local Sentinel fence, approval queue, policy engine and receipt checks against a simulated payment ledger. Each test order supports one refund. A browser cookie selects a local workspace for 30 days. Clearing it starts a new workspace. Records persist in `refund_desk.db`. No payment, model or email service is contacted. Run one process on loopback only. Public multi-user deployment requires authentication, separate reviewer permissions and a scalable storage design.

## Recorded evidence and comparisons

Run `python -m scripts.preview_public` in the activated environment to view the [static walkthrough](http://127.0.0.1:18852/). Its [hosting package](docs/PUBLIC_SITE.md) contains only the walkthrough.

Run `python -m ablate.sentinel_server --port 8080` for the [Command Center](http://127.0.0.1:8080) shown in the video. Click **Replay** to follow the lost confirmation. Compare the $30 and $15 totals, then open **View refunds** and **View receipt** to inspect the recorded evidence.

![Side-by-side refund review showing the same authorization and two different totals](docs/media/refund-review.png)

## Why changing one cent matters

A new amount can give the same retry a different identity. Sentinel tracks both the **operation** and the **payment**. Until the first outcome is known, another refund on that payment must wait. A genuine second approval can proceed after the first is resolved.

![Unprotected retries create a second refund. Sentinel looks up the successful first refund.](docs/lost-response.svg)

## Evidence

| Evidence source | What happened | What it establishes |
|---|---|---|
| [Recorded Gemini run](benchmarks/results/live_gemini_mcp_results.json) | Two tool calls per path. Unprotected $30, protected $15. | A live model retried a legitimate tool call through MCP against simulated billing. |
| [Recorded Stripe Test Mode](benchmarks/results/stripe_test_mode_results.json) | 6/6 cases passed, including the control. Seven authorized refunds in five protected cases, zero extras. | A separate scripted runner used Stripe’s test API. [Charge read-back](benchmarks/results/stripe_test_mode_readback.json) confirmed all six totals. |
| [Local Stripe contract mock](benchmarks/results/contract_test_mock_stripe_results.json) | 6/6 local cases. Additional tests cover pending, failed, canceled and action-required responses. | Controlled HTTP responses exercise failure handling without an account. |
| [Offline billing evaluation](BENCHMARK_RESULTS.md) | Core 4/5 → 5/5. Six different scenarios 3/6 → 5/6. | The frozen baseline and Sentinel ran on the same cases. One concurrent legitimate refund was blocked. |

The Gemini and Stripe runs were separate. No production payments were made. Small, designed trials do not estimate real-world loss rates.

## Architecture

The Model Context Protocol (MCP) gives an AI agent a standard way to call tools. Sentinel sits between the agent and tools that can change financial records. Its decisions use deterministic code. For the Stripe adapter, a stable idempotency key protects a single operation, while an operation ID in payment-provider metadata distinguishes equal amounts.

![Agent, MCP, Sentinel checks, financial API and read-back path](docs/architecture.svg)

If an upstream response disappears, Sentinel preserves the uncertain state. A matching successful record allows it to suppress the retry. Missing or inconclusive evidence requires review. Read the [state machine](ARCHITECTURE.md) and [security boundaries](SECURITY.md).

## Reproduce the engineering checks

Use a separate developer environment for the full dependency set. The release script starts the legacy backend on loopback with temporary databases and disables external test credentials.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe scripts/verify_release.py
.\.venv\Scripts\python.exe -m ruff check ablate tests/guard scripts
```

[Release checks](FINAL_SUBMISSION_CHECKLIST.md) cover the original 112 passes and the expanded suite. For the [frozen comparison](BENCHMARK_RESULTS.md) or [Stripe harness](STRIPE_VERIFICATION.md), use a disposable checkout. Reruns write new result files. The Stripe command without `--mock` creates test payments and refunds.

## Scope and provenance

- **November** brought the transactional Buildathon proxy and earlier Guard mechanisms. The comparison snapshot was frozen on December 24 as `v0.1-november-baseline` at `a6d6024`.
- **December** added payment-level protection, stricter reconciliation, execution receipts, Stripe fault and restart testing, the Gemini comparison and this Command Center. [Inspect the changes](FORGEHACKS_CONTRIBUTIONS.md).
- The demo reads saved test evidence and uses a local simulator. It has no payment execution control. Keep the server on loopback. The separate [operator console](http://127.0.0.1:8080/operator) requires bearer authorization for approvals and manual releases. Read endpoints are local demo facilities.
- A checksum can detect accidental corruption. It cannot authenticate a receipt against someone who can recompute it. See [limitations](LIMITATIONS.md) for concurrent operations and deployment constraints.
