# Known Limitations (Honest Disclosure)

1. **Stripe live credentials unavailable in this environment.**
   `STRIPE_TEST_KEY` was not configured during this build session. The Stripe
   adapter (`ablate/guard/integrations/stripe_adapter.py`) targets the official
   Stripe REST API (`/v1/refunds`) and enforces `sk_test_`/`rk_test_`, but its
   automated verification in CI/local ran against a local HTTP mock server
   speaking the Stripe REST contract (`mode_label="contract_test_mock_stripe"`).
   The opt-in live smoke test skips cleanly when `STRIPE_TEST_KEY` is unset.

2. **Adversarial Arena uses a simulated billing world.**
   All benchmark metrics in `BENCHMARK_RESULTS.md` come from deterministic
   runs against `BillingWorld` (offline). They demonstrate execution-layer
   semantics, not production traffic distributions.

3. **Exact-once boundary.**
   When sitting in front of a third-party MCP server that does not accept
   per-call idempotency keys, exactly-once relies on Sentinel's fence,
   `resource_locks` drift shield, and authoritative read-tool reconciliation.

4. **Approval record schema.**
   The existing `approvals` table in SQLite does not yet store a separate
   `tenant` or `args_hash` column (it binds via the SHA-256 `identity` key).
   Adding explicit `tenant` + `args_hash` columns is recommended before
   multi-tenant production exposure.

5. **Demo video artifact.**
   No `.mp4` was freshly recorded during this headless session; a timed
   3-minute winning demo script is provided in `SUBMISSION_READINESS.md`
   matching the live Command Center buttons.
