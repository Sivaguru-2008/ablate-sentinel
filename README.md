# Ablate Sentinel

**A customer authorizes a $15 refund. The payment succeeds. The reply disappears. Should the AI agent try again?**

Sentinel checks the payment record before a retry can move money again. Support teams get a decision and a receipt they can explain to the customer. Prompt filters can check the request’s wording. They cannot tell whether a payment service already acted on it.

**Stripe Test Mode** · Unprotected **2 refunds / $30** · Protected **1 refund / $15** · [6/6 scenarios and 8 receipts](STRIPE_VERIFICATION.md)

[Watch the 2:54.52 demo](docs/media/Ablate-Sentinel.mp4) · [English captions](docs/media/Ablate-Sentinel.srt) · [December contributions](FORGEHACKS_CONTRIBUTIONS.md) · [Evidence](#evidence)

## Public website and local demo

For the public walkthrough, install the dependencies below and run `python -m scripts.preview_public` from the activated environment. Open [the public preview](http://127.0.0.1:18852/). Run `python -m scripts.build_public` to create the static site ZIP. The [website guide](docs/PUBLIC_SITE.md) covers hosting, caching and traffic estimates.

The commands below start the separate local Command Center for running simulations. Keep it on loopback.

From a checkout of `forgehacks/sentinel-2026`, use Python 3.12 in the repository root. No API keys, Node.js or billing account are required.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-demo.txt
.\.venv\Scripts\python.exe -m ablate.sentinel_server --port 8080
```

On macOS or Linux, use `python3.12` and `.venv/bin/python`. Open [the Command Center](http://127.0.0.1:8080). Click **Replay** to follow the lost confirmation. Compare the $30 and $15 totals, then open **View refunds** and **View receipt** to inspect the recorded evidence. Choose **Run local simulation** to create fresh records in an isolated billing simulator.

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
