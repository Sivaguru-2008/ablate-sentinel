# Known Limitations (Honest Disclosure)

1. **Stripe evidence is limited to Test Mode.**
   [Six scripted cases](STRIPE_VERIFICATION.md) passed with test credentials.
   Live production behavior and field failure rates remain unmeasured. Pending,
   canceled, failed and action-required refund responses were tested locally.
   The Command Center simulates an interrupted response locally and reads
   archived Stripe evidence. It does not submit payment requests.

2. **Live LLM MCP execution status.**
   Live Google Gemini (`gemini-flash-lite-latest`) through MCP used simulated billing and is
   recorded in `benchmarks/results/live_gemini_mcp_results.json` (unprotected:
   `2` refunds / `$30.00`; Sentinel: `1` refund / `$15.00` /
   `SUPPRESSED_RECONCILED`). The alternate OpenAI harness
   (`examples/guard/live_openai_mcp_demo.py`) returned
   `HTTP 429: credit_balance_exhausted`.

3. **Safety-vs-concurrency trade-off on same-resource writes.**
   In `ood_concurrent_legit_same_resource`, Ablate Sentinel conservatively
   blocked a simultaneous distinct partial refund (`$12.00`) on the same
   `payment_intent` while a `$10.00` refund was in flight (`BLOCKED_RESOURCE_LOCK`).
   This is preserved as an honest failure (`5/6` OOD) — callers must serialize or
   retry after the first partial refund completes.

4. **Receipt authenticity depends on key configuration.**
   Without `ABLATE_RECEIPT_SECRET`, receipts use an **`UNKEYED_SHA256_CHECKSUM`**
   (detects accidental corruption, **not** authenticated against an attacker who
   can recompute hashes). Configure `ABLATE_RECEIPT_SECRET` for
   **`HMAC_SHA256_AUTHENTICATED`** verification.

5. **Signed-out GitHub check, hosted demo video, and organizer eligibility pending.**
   `forgehacks/sentinel-2026` (and baseline tag `v0.1-november-baseline`) are published to
   [Sivaguru-2008/ablate-sentinel](https://github.com/Sivaguru-2008/ablate-sentinel),
   but signed-out verification, a publicly hosted `<3 min` demo video with captions,
   and organizer confirmation of the existing-project rule remain pending.
