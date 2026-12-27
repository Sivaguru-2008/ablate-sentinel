# Ablate Sentinel

> **Copy-paste ready for Devpost (`ForgeHacks December 2026`).** Copy everything from **Project title** through **Submission links** (after inserting your public video URL). Remove the bottom editor checklist before submitting.

---

## Project title

**Ablate Sentinel**

## Tagline (Elevator Pitch)

Stop an AI agent from refunding the same customer twice when a payment confirmation disappears — post-prompt execution safety over MCP.

## Track

**AI + Cybersecurity**

---

## Inspiration

An AI support agent can follow every prompt rule perfectly and still cause a financial incident.

Imagine a customer returning a $15 shirt. The agent calls the refund tool. The payment processor sends the $15, **but the network confirmation disappears**. Seeing a timeout, the agent retries — and the customer receives **$30**. Even worse: if the retry changes by one cent ($15.00 → $15.01), exact-request idempotency treats it as a brand-new action.

Most AI security stops at the **prompt**. Ablate Sentinel protects the **action** after the model has already decided to act.

## The problem and who faces it

- **Support and operations teams** want autonomous AI agents to resolve refunds without escalating every ticket to a human.
- **Payments and security engineers** need verifiable proof of which side effects actually executed — even across timeouts, retries, parameter drift, approval replays, and crashed workers.

A prompt filter inspects *what the agent asked for*. It cannot determine *whether the payment service already moved money*. That gap is a core cybersecurity and integrity failure mode for tool-using AI agents.

## What it does

Ablate Sentinel is a **deterministic execution-safety proxy** that sits between an AI agent and its financial tools over the **Model Context Protocol (MCP)**:

1. **Before a write:** Records the operation in SQLite, checks policy limits and human-approval state, and acquires a **payment-level lock**.
2. **If a confirmation disappears:** Holds the payment in an uncertain (`AMBIGUOUS`) state instead of blindly retrying.
3. **On retry or recovery:** Reads back the provider's authoritative record before allowing any new write. If the original refund already succeeded, Sentinel returns the existing result (`SUPPRESSED_RECONCILED`) with zero duplicate payout.
4. **After every decision:** Produces a structured execution receipt explaining *why* a refund ran, matched, or was blocked — giving support teams and auditors an instant answer to *"Did we already refund this order?"*

The repo ships an interactive **Refund Inbox** (`ablate.refund_desk`) and combined **Agent Workbench** (`ablate.workbench`), plus a **Command Center** (`ablate.sentinel_server`) that replays the lost confirmation side-by-side against recorded **Stripe Test Mode** and **live Gemini** evidence. No API keys or billing account are needed for local judging.

## How we built it

- **MCP Interception Proxy (`ablate/guard/`):** Intercepts tool calls between the agent and financial APIs over MCP using Python 3.12.
- **Two-Layer Defense (Fence + Lock):**
  - *Operation fence* tracks the exact business authorization (`operation_id`).
  - *Payment-level lock* (`resource_locks`) blocks *any* competing mutation on the same `payment_intent` while an outcome is uncertain — catching drifted retries like `$15.00 → $15.01`.
- **Crash-Safe Recovery & Read-Back:** Persists `EXECUTING` state and stable upstream idempotency keys in SQLite *before* calling the provider. A restarted worker enters `AMBIGUOUS` and resolves only from authoritative provider records (`has_more: false`, exact operation metadata, matching amount, `succeeded` status).
- **Stripe Adapter:** Sends a stable idempotency key per operation and stores the business `operation_id` in refund metadata so equal-amount refunds can be distinguished safely.
- **Receipts & Operator Controls:** Generates structured SHA-256 receipts (`UNKEYED_SHA256_CHECKSUM` by default, or `HMAC_SHA256_AUTHENTICATED` when `ABLATE_RECEIPT_SECRET` is configured) with bearer-authenticated operator approvals (`SENTINEL_OPERATOR_TOKEN`) and replay protection (`409`).
- **Interactive Judge Surfaces:** Local Refund Inbox, combined Agent Workbench (`ui/` built with React/Vite/TypeScript), static browser-only walkthrough (`scripts/build_public.py`), and Command Center side-by-side replay.

## What is new (Core Innovation)

Most idempotency tools conflate two separate security questions. **Ablate Sentinel separates them:**

1. **Is this the same business operation?** *(Answered via operation IDs in provider metadata + stable idempotency keys.)*
2. **Is the underlying payment safe to touch right now?** *(Answered via persistent payment-level locks + authoritative read-back.)*

That separation solves both directions of the problem:
- **Drifted retry ($15.00 → $15.01):** Exact-request hashing misses it. Sentinel's payment lock blocks it.
- **Two legitimate $15.00 refunds:** Amount-only matching confuses them. Distinct operation IDs let both succeed in sequence and let recovery match the exact refund after a lost reply — even when an older $15.00 refund already exists on the same payment.

## How we used AI

- **AI in the product (live Gemini MCP verification):** We ran **Google Gemini (`gemini-flash-lite-latest`)** calling a refund tool over MCP against a simulated billing service (`examples/guard/live_gemini_mcp_demo.py`). We injected a timeout *after* the first $15 refund committed. Gemini made two tool calls on each path:
  - **Unprotected:** 2 refunds (**$30.00**)
  - **With Sentinel:** 1 refund (**$15.00**, `SUPPRESSED_RECONCILED`)
- **Deliberate security boundary:** In cybersecurity, the model proposes actions — it must never be the final guard on money movement. Sentinel's execution lock, reconciliation, and receipt checks are **100% deterministic code** (0 LLM tokens used for enforcement).
- **Separate Stripe verification:** A deterministic scripted runner exercised the real **Stripe API in Test Mode** (6/6 scenarios). The Gemini run and Stripe run were kept separate and documented transparently.
- **AI coding tools disclosure:** AI coding assistants supported implementation, testing, documentation, and release preparation. The demo walkthrough uses local synthesized narration.

## What we measured

Every benchmark artifact is checked into `benchmarks/results/` and reproducible locally:

| Experiment / Suite | Result | Key Detail |
|---|---|---|
| **Stripe Test Mode** (HTTPS, scripted) | **6/6 passed** | Control reproduced 2 refunds ($30). Protected cases B–E + restart: **7 authorized refunds ($105), 0 extras, 8 verified receipt checksums, 0 production transactions**. Independent charge read-back confirmed all 6 totals. |
| **Crash / Restart Recovery** | **PASS** (1 refund / $15) | Worker terminated (exit 73) *after* Stripe accepted the refund. Fresh process read durable SQLite state (`EXECUTING → AMBIGUOUS → RECONCILED_COMMITTED`) and prevented a duplicate write. |
| **Live Gemini via MCP** (simulated billing) | **$30 → $15** | Gemini made 2 calls per path after an injected timeout. Sentinel reconciled the first refund (`re_0001`). |
| **Frozen Baseline vs. Sentinel** (offline) | **Core 4/5 → 5/5 · OOD 3/6 → 5/6** | True isolated git worktree comparison against `v0.1-november-baseline` (`a6d6024`). Core duplicates: `1/3 → 0/3`. OOD duplicates: `2/3 → 0/3`. |
| **Local Stripe HTTP Contract Mock** | **6/6 passed** | Also verifies `pending`, `failed`, `canceled`, and `action_required` responses never count as successful writes. |
| **Automated Regression Suite** | **133 passed, 2 skipped** | Full offline pytest suite (`verify_release.py`, `71.54s`). Optional PostgreSQL and live read-only Stripe smoke tests skip when env vars are unset. `ruff check ablate tests/guard scripts` and `ui` build pass cleanly. |

## Challenges and accomplishments

The hardest security question was deciding **when absence of evidence justifies another write**. In early baselines, truncated provider listings (`has_more: true`) or non-success statuses could trick recovery into firing a duplicate refund. We hardened reconciliation so incomplete or ambiguous evidence *never* triggers a retry — it holds for review instead.

In real **Stripe Test Mode**, we also verified Case D: when a payment already had an older $15.00 refund, Sentinel's receipt matched the *new* refund by `operation_id` metadata rather than grabbing the older identical amount.

## Real-world impact

- **Direct loss prevention:** In the demonstrated timeout failure, Sentinel cut an accidental payout in half (**$30 → $15**).
- **Faster incident resolution:** Support and security teams receive a structured receipt linking each decision to the exact payment, operation ID, and reconciliation checks.
- **Honest scope:** We have not yet run a merchant production pilot or measured field loss rates; all financial evidence is from Stripe Test Mode and local deterministic simulations.

## Limitations and next steps

We disclose one deliberate failure openly:
- **Safety-vs-concurrency trade-off (`5/6` OOD):** In `ood_concurrent_legit_same_resource`, a *simultaneous* legitimate partial refund on the same `payment_intent` was blocked (`BLOCKED_RESOURCE_LOCK`) while another refund was in flight. We kept this as an honest failure rather than weakening the lock.
- **Receipt signing:** Without `ABLATE_RECEIPT_SECRET`, receipts use an unkeyed SHA-256 checksum (detects accidental corruption, not forged hashes). Receipts now record explicit `sig_alg` and optional `key_id` metadata for safe key rotation; production requires HMAC/KMS attestation.
- **Opt-in enhancements & next steps:** Added opt-in bounded wait (`sentinel_resource_lock_wait_seconds`) for in-flight `EXECUTING` locks and bounded cursor pagination (`cursor_param`, `max_pages`) in reconciliation while keeping default fail-closed `5/6` benchmark behavior intact. Remaining steps: combine live Gemini tool calls directly with Stripe Test Mode end-to-end, and test multi-replica distributed locking before any production pilot.

## Existing work and December contribution

In compliance with ForgeHacks' originality and existing-project rules:

- **Prior work (excluded from December claim):** The November Google Buildathon project staged multi-service enterprise changes with invariant checks and compensating rollbacks (Mission Control at `a2677c2`). We also conservatively count the entire `v0.1-november-baseline` snapshot (`a6d6024`, tagged Dec 24) — including the initial MCP proxy, exact-operation fence, basic read-back, policy engine, approval queue, billing simulator, and initial Guard tests — as prior work.
- **New December ForgeHacks work (submitted for judging):**
  - Payment-level locking across drifted arguments (`resource_locks`)
  - Stricter authoritative reconciliation (incomplete/truncated lists & non-success statuses fail closed)
  - Approved-repeat handling & replay-protected operator controls (`401`/`409`)
  - Execution receipts with checksum / HMAC verification
  - Stripe Test Mode adapter & 6/6 verified experiment suite + independent charge read-back + crash/restart recovery worker test
  - Live Google Gemini MCP vs. Sentinel comparison
  - Judge-facing Command Center, Refund Inbox (`ablate.refund_desk`), combined Agent Workbench (`ablate.workbench`), static public walkthrough, diagrams, and narrated demo video

Full commit-by-commit audit trail: [`FORGEHACKS_CONTRIBUTIONS.md`](FORGEHACKS_CONTRIBUTIONS.md).

## Built with

`Python 3.12` · `Google Gemini` · `MCP (Model Context Protocol)` · `SQLite` · `Stripe Test Mode` · `React` · `TypeScript` · `Vite` · `JavaScript` · `HTML/CSS` · `pytest` · `ruff`

## Submission links

- **GitHub Repository:** `https://github.com/Sivaguru-2008/ablate-sentinel` (default branch `main` matches `forgehacks/sentinel-2026`)
- **Baseline Comparison Tag:** `v0.1-november-baseline` (`a6d6024`)
- **Demo Video (YouTube / Vimeo — public, 2:54.52):** `<INSERT_PUBLIC_VIDEO_URL_BEFORE_SUBMITTING>`
- **Local video & captions:** `docs/media/Ablate-Sentinel.mp4` · `docs/media/Ablate-Sentinel.srt`
- **Suggested Devpost Gallery Images:**
  1. `docs/media/refund-inbox.png` — Interactive Refund Inbox & payment checks
  2. `docs/media/refund-review.png` — Side-by-side $30 unprotected vs. $15 protected review
  3. `docs/media/stripe-cases.png` — Stripe Test Mode 6/6 evidence breakdown
  4. `docs/architecture.svg` — MCP proxy, fence, lock, and read-back architecture
  5. `docs/lost-response.svg` — Lost-confirmation failure & reconciliation sequence

---

### Editor checklist *(remove this section before pasting into Devpost)*

- [x] Release branch `forgehacks/sentinel-2026` (also default `main`) and tag `v0.1-november-baseline` pushed to `Sivaguru-2008/ablate-sentinel` (verify signed-out access).
- [ ] Upload `docs/media/Ablate-Sentinel.mp4` + `docs/media/Ablate-Sentinel.srt` publicly (YouTube/Vimeo) and replace `<INSERT_PUBLIC_VIDEO_URL_BEFORE_SUBMITTING>`.
- [ ] Confirm track is set to **AI + Cybersecurity**.
- [ ] Verify all team members (1–4 students) are added on Devpost and eligible under ForgeHacks rules.
- [ ] Attach the 5 suggested gallery images above.
- [ ] Submit before **27 December 2026, 10:30 PM IST**.
