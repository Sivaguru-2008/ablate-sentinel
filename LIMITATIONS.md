# Known Limitations (Honest Disclosure)

1. **Stripe live Test Mode verification not executed.**
   `STRIPE_TEST_KEY` was unset in this environment. The adapter
   (`ablate/guard/integrations/stripe_adapter.py`) uses the official Stripe REST
   API and enforces `sk_test_`/`rk_test_`, but automated verification ran against
   a local HTTP mock server implementing the Stripe REST contract
   (`contract_test_mock_stripe`).

2. **Live LLM MCP execution not completed (quota exhausted).**
   A real OpenAI MCP agent harness exists at `examples/guard/live_openai_mcp_demo.py`.
   Executing it with `OPENAI_API_KEY` returned `HTTP 429: credit_balance_exhausted`.
   `GEMINI_API_KEY`, `GOOGLE_API_KEY`, and `ANTHROPIC_API_KEY` are unset, and
   `ollama list` showed 0 pulled local models. No scripted run is claimed as a
   live LLM execution.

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

5. **Public GitHub branch, demo video, and organizer eligibility pending.**
   `forgehacks/sentinel-2026` has not yet been pushed to `origin` in this
   session, no fresh `<3 min` demo video has been uploaded/verified, and
   organizer confirmation of the existing-project rule is pending.
