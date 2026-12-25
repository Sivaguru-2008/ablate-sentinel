# Ablate Sentinel

**Tagline**

Stop an AI support agent from refunding the same customer twice when a payment confirmation disappears.

**Track**

AI + Cybersecurity

## Inspiration

A support agent can follow policy perfectly and still issue the wrong refund. Imagine returning a shirt. The agent approves $15. The store sends the money, but the confirmation gets lost. The agent sees a timeout and tries again. The customer now has $30, and support has to reconstruct what happened.

## The problem and who faces it

E-commerce support teams want agents to resolve returns without handing every ticket to a human. Payments engineers need to know which actions actually happened. A prompt filter can examine what the agent asked for. It cannot determine whether the first refund reached the payment service.

## What it does

Ablate Sentinel checks the effects of an agent’s actions. If the payment service already issued the refund, Sentinel returns the existing result. If the outcome is uncertain, it holds the payment for reconciliation or review. Operators get a receipt explaining the decision.

The Command Center compares the same request with and without protection. Judges can inspect recorded Stripe test refunds and run the local simulator without credentials.

## How we built it

A Python proxy sits between the agent and its tools using the Model Context Protocol, or MCP. Sentinel records the operation in SQLite before sending it. It checks policy, locks the payment while the outcome is uncertain and consults the provider’s records before resolving a retry. The Stripe adapter sends a stable idempotency key and attaches the business operation ID to each protected refund.

## What is new

We separate two questions. Is this the same business operation? Is the underlying payment safe to touch?

A retry for $15.01 looks different from a $15 request. A payment-level lock still catches it. Two legitimate $15 refunds look identical by amount. Distinct approval IDs let both proceed in sequence and let Sentinel match the correct refund after a lost reply.

## How we used AI

Google Gemini chose and retried a refund tool through MCP. We injected a timeout after the simulated billing service had committed the first refund. Gemini made two calls on each path. The unprotected path refunded $30. Sentinel reconciled the first call and kept the total at $15. Deterministic checks made the execution decision. A separate scripted runner exercised the Stripe API in Test Mode.

## What we measured

| Trial | Result |
|---|---|
| Stripe Test Mode | 6/6 scenarios met their expected outcomes, including the deliberately unsafe control. All six charge totals were checked again. |
| Protected Stripe cases | Seven authorized refunds across five cases, zero additional refunds, eight verified receipt checksums, zero production transactions. |
| Recovery | A worker exited after Stripe accepted the refund. A fresh process read the saved authorization and confirmed one $15 refund. |
| Offline comparison | The frozen baseline passed 4/5 core and 3/6 additional cases. Sentinel passed 5/5 and 5/6. |
| Regression tests | 118 passed, 2 optional checks skipped. |

## Challenges and accomplishments

The hardest part was deciding when absence of evidence could justify another write. We kept the operation unresolved when records were incomplete and tested non-success statuses with a local HTTP mock. In Stripe Test Mode we verified that a receipt selected the new refund even when an older refund had the same amount.

## Real-world impact

In the demonstrated failure, Sentinel prevented a second $15 payout. For a support team, the receipt also gives a practical answer to “Did we already refund this order?” We have not measured production savings or customer adoption.

## Limitations and next steps

One of six additional offline cases failed. A simultaneous legitimate partial refund had to wait behind another operation on the same payment. We want to test a queue that preserves separate approvals and measure how often operators must intervene. We would also validate authenticated receipts and recovery across multiple service instances before a production pilot.

## Existing work and December contribution

November’s Google Buildathon project handled staged transactions across simulated enterprise services. We also count the earlier Guard proxy, exact-request matching and basic reconciliation as prior work. During ForgeHacks we added payment-level locking, stricter recovery, receipt verification, the Stripe Test Mode experiments, the Gemini tool-use comparison and the judge-facing Command Center. The frozen comparison snapshot is tagged `v0.1-november-baseline` at `a6d6024`. The repository includes a dated contribution record.

## Built with

Python 3.12, Google Gemini, MCP, SQLite, Stripe Test Mode, HTTP, JavaScript, HTML, CSS and pytest. AI coding assistance supported implementation, testing and release preparation. The walkthrough uses synthesized narration.

## Submission links

- GitHub target — [Vishant-1001/Ablate · forgehacks/sentinel-2026](https://github.com/Vishant-1001/Ablate/tree/forgehacks/sentinel-2026). Publish and verify this branch before submitting.
- Demo video URL — pending an authorized public upload. [Local MP4](docs/media/Ablate-Sentinel.mp4) and [captions](docs/media/Ablate-Sentinel.srt).
- Optional deployment — none. The [README](README.md) contains the local demo instructions.
- Suggested gallery — [refund comparison](docs/media/refund-review.png), [Stripe cases](docs/media/stripe-cases.png), [architecture](docs/architecture.svg) and [failure sequence](docs/lost-response.svg).

**Submission editor note** — Replace the video placeholder and verify the branch in a signed-out browser. Remove this note and the publication instructions before posting. List all team members in Devpost.
