# Ablate Sentinel refund verification

**25 December 2026 · Stripe Test Mode passed 6/6.** After a lost response,
the unprotected control refunded $30 against a $15 request. Sentinel held the
refund to $15. A second read of Stripe confirmed all six charge totals, nine
successful test refunds and eight verified Sentinel receipts. All payments
and charges were in test mode. **Zero production transactions.**

## Evidence boundaries

| Source | What was measured |
|---|---|
| [Offline billing simulation](benchmarks/results/p0_eval_results.json) | Prior policy evaluation against a simulated ledger and the frozen November baseline. Sentinel passed 5/5 core and 5/6 out-of-distribution scenarios. The concurrent legitimate operation remains a limitation. |
| [Stripe contract mock](benchmarks/results/contract_test_mock_stripe_results.json) | Fresh loopback HTTP run with synthetic credentials, a local refund ledger, the Sentinel fence, durable SQLite and a separate worker process. |
| [Live Gemini through MCP](benchmarks/results/live_gemini_mcp_results.json) | Existing 24 December recording. The model was live. [BillingWorld](examples/guard/live_gemini_mcp_demo.py) simulated the payments. The agent produced $30 unprotected and $15 protected. No new Gemini run was requested or counted here. |
| [Stripe Test Mode](benchmarks/results/stripe_test_mode_results.json) | **6/6 passed** against Stripe HTTPS with a deterministic runner. [Read-back](benchmarks/results/stripe_test_mode_readback.json) independently checked the PaymentIntents, charges and refund lists. The Gemini run was separate. |

## Protected versus unprotected

Stripe run `25a4b548800b4242986fa2f5383fa79e` and local mock run
`00553abf7c87473eac3a7fd5305a5758` produced the following observations.
Each case began with a separate $100 USD payment and an empty refund list.
Counts include all refund records on that payment. Totals include only
`succeeded` refunds. Stripe refund ID suffixes below identify the corresponding
full records in the [sanitized report](benchmarks/results/stripe_test_mode_results.json).

| Case | Authorized | Mock | Stripe Test Mode | Stripe evidence |
|---|---:|---:|---:|---|
| A · Unprotected lost response | 1 × $15 | 2 / $30 | 2 / $30 | One operation produced `RLH8Cg` and `BC6DSi`. The second refund was the expected control failure. |
| B · Sentinel lost response | 1 × $15 | 1 / $15 | 1 / $15 | `SUPPRESSED_RECONCILED` matched `2pEfjm`. The subsequent same-key probe returned that ID again. |
| C · Retry changed to $15.01 | 1 × $15 | 1 / $15 | 1 / $15 | `BLOCKED_RESOURCE_LOCK` prevented the changed request. The original operation matched `pQCnnV`. |
| D · Same-amount history | 2 × $15 | 2 / $30 | 2 / $30 | The historical refund ended in `llotqC`. The new receipt matched `UjdLe0`. |
| E · Two separate approvals | 2 × $15 | 2 / $30 | 2 / $30 | Two operation IDs and two distinct keys produced `DHun5D` and `ut7CYX`. |
| Restart · Interrupted worker | 1 × $15 | 1 / $15 | 1 / $15 | SQLite held `EXECUTING` after worker exit 73. Recovery moved through `AMBIGUOUS` to `RECONCILED_COMMITTED` against `FqCMTM`. |

**Protected outcomes.** Across B–E and restart, Stripe recorded seven authorized
refunds totaling $105 and no extra refund. The $30 control brings the aggregate
to $135 of test refunds across $600 of test payments.
The tests also checked pending, failed, canceled and action-required responses
both with and without injected loss. None counted as successful. Missing or
pending evidence left the operation open for review with no additional POST.
These status checks used controlled mock responses only. The sequential
approvals in E do not establish safety for concurrent legitimate requests.

## How to reproduce

Run in PowerShell from the repository root with the project virtual environment.

```powershell
.\.venv\Scripts\python.exe -m pytest tests/guard -q -rs -m "not live"
.\.venv\Scripts\python.exe -m benchmarks.run_stripe_test_mode --mock
```

For the external run, inject an authorized Stripe **test** secret into the
runner environment. The harness prefers `STRIPE_TEST_KEY` and accepts
`STRIPE_SECRET_KEY` when the first is unset. A non-test credential blocks the
run. The key needs permission to create and read PaymentIntents and create
and list refunds. Keep secrets out of command arguments, reports and chat.
For the local, Git-ignored `.env` with a single unquoted `STRIPE_TEST_KEY`
entry, use a dedicated PowerShell session and load only that variable.

```powershell
$entry = Get-Content -LiteralPath .env | Where-Object { $_ -cmatch '^STRIPE_TEST_KEY=(sk|rk)_test_[A-Za-z0-9_]+$' }
if (@($entry).Count -ne 1) { throw 'Expected a single test key in .env' }
$env:STRIPE_TEST_KEY = ($entry -split '=', 2)[1]
try {
    .\.venv\Scripts\python.exe -m benchmarks.run_stripe_test_mode
} finally {
    Remove-Item Env:STRIPE_TEST_KEY
    Remove-Variable entry
}
```

This command creates six fresh test payments when authorized. Case A
intentionally exercises an unprotected duplicate. The harness accepts no
external payment ID, card details or custom Stripe host from the command line.
The default uses Stripe HTTPS. Mock mode uses a synthetic credential only.

Exit code 0 means all six cases passed in the named mode, 1 means failure and
2 means a credential blocker. Inspect every case and its final refund list.
The latest reports are separate for each mode. Per-run reports and SQLite
files stay locally under `benchmarks/results/stripe_runs/<run_id>/`. A new
invocation starts a fresh run. Review unresolved operations in their original
run before drawing conclusions. Do not repeat them to clear uncertainty.

## Verification method

1. The [harness](benchmarks/run_stripe_test_mode.py) creates and confirms a
   card-only PaymentIntent with `pm_card_visa`, then independently retrieves
   it. It requires the run marker, USD 10,000 cents received, `succeeded`,
   `livemode=false` and an empty baseline before refunding.
   [Stripe testing](https://docs.stripe.com/testing) · [Create](https://docs.stripe.com/api/payment_intents/create) · [Retrieve](https://docs.stripe.com/api/payment_intents/retrieve)
2. The [adapter](ablate/guard/integrations/stripe_adapter.py) binds payment,
   amount and business operation to the protected key. It transmits the
   operation in refund metadata. Reconciliation inspects a complete list for
   the same payment, operation, amount and success status. Truncation fails
   verification. A genuine timeout never triggers the deliberate control retry.
   [Create refunds](https://docs.stripe.com/api/refunds/create) · [List refunds](https://docs.stripe.com/api/refunds/list) · [Refund status](https://docs.stripe.com/api/refunds/object)
3. The protected retry has no write path. B separately tests upstream key
   reuse only after successful reconciliation and a matching read. This probe
   must return the original refund and leave the count at one.
   [Stripe idempotent requests](https://docs.stripe.com/api/idempotent_requests)
4. Restart persists the authorization and key before sending. A separate
   process exits inside the executor immediately after success. The parent
   opens SQLite, checks the interrupted state, waits for the configured
   in-flight deadline and starts a fresh fence. Only read-back can resolve it.
5. The export contains test transaction IDs, amounts, statuses, operation
   identifiers, idempotency keys, selected reconciliation fields and receipts.
   It excludes API credentials, payment client secrets and raw response bodies.
   All eight saved Stripe receipts and all eight mock receipts verified. Recomputed hashes matched the
   recorded evidence for each commit and reconciliation. The drift denial
   records the lock conflict. Without a signing secret, receipt hashes are
   checksums and provide no independent Stripe attestation.

6. After the run, a separate read-only check retrieved each PaymentIntent and
   its latest charge and listed the payment's refunds again. It checked the run
   marker, test flags, paid state, refund IDs, statuses and totals against
   `amount_refunded`. The [read-back file](benchmarks/results/stripe_test_mode_readback.json)
   is specific to the recorded run. Compare run IDs before using it after a rerun.

## Test history

The [prior attempts](benchmarks/results/stripe_test_mode_prior_attempts.json)
retain two missing-credential runs, a sandbox connection failure and six
HTTP 400 responses during PaymentIntent creation. Stripe rejected the old
`payment_method_types` request parameter. The adapter and mock now use
[`allowed_payment_method_types`](https://docs.stripe.com/api/payment_intents/create)
with `card`. No refund was attempted in those earlier runs. The successful
run used fresh identifiers and the original acceptance criteria.

| Stage | Outcome |
|---|---|
| Supplied patch | `git apply --check`, application and diff inspection completed. |
| First repository-wide run | 86 passed, 2 skipped, **12 setup errors**. The separate legacy integration tests required a running backend on localhost. |
| Guard suite immediately after patch | **86 passed, 2 skipped** in 22.96 seconds. |
| Full suite with isolated backend | **98 passed, 2 skipped** in 55.98 seconds before adding harness tests. |
| Stripe-specific tests with added safeguards | **22 passed, 1 skipped**. |
| Full offline suite after Stripe API correction | **112 passed, 2 skipped** in 71.44 seconds. PostgreSQL and the read-only Stripe smoke check lacked environment variables in this isolated run. |
| Separate Stripe connectivity check | **1 passed** with the test credential. The six financial experiments provide the refund evidence. |
| Release regression at `a69d32a` | **118 passed, 2 skipped** in 74.48 seconds with six additional judge-view checks. The original Stripe artifacts stayed unchanged. See [release checklist](FINAL_SUBMISSION_CHECKLIST.md). |

The full run used `run_all.py` on a private loopback port with a temporary
`ABLATE_DATA_DIR`, matching `ABLATE_API_URL` and `ABLATE_MCP_URL`,
`USE_GEMINI_CACHE=1` and `ABLATE_ALLOW_FALLBACK=0`. No existing service
databases were reset. The [additional tests](tests/guard/test_stripe_verification.py)
check actual HTTP call counts, key reuse, failure handling, receipt integrity
and secret exclusion. The original acceptance thresholds remain unchanged.
