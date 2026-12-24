# Ablate Guard: MVP build plan

This file is the complete engineering brief for a coding agent. Read it fully before writing code.
Work milestone by milestone. A milestone is done only when its exit test passes in CI.

Written 2026-11-23. Owner: Sivaguru (founder). Target: v0.1 public release by 2027-01-04.

---

## 0. Read this first

### 0.1 What Ablate is becoming

Ablate is a safety layer between AI agents and money-moving systems. The MVP product is
**Ablate Guard**: an MCP proxy. The agent connects to Guard instead of the billing MCP server.
Guard forwards reads untouched. For every write (refund, credit, invoice change) it:

1. **Deduplicates.** A retried or re-planned refund executes once (exactly-once at the proxy).
2. **Checks.** Deterministic policy rules before commit: amount caps, per-customer limits,
   refund must not exceed what is refundable. No LLM in the decision path.
3. **Holds or blocks.** Over-threshold actions wait for a human approval; rule violations are denied
   with a structured reason the agent can relay.
4. **Records.** Every decision goes to a hash-chained, append-only audit log.
5. **Compensates** where the upstream API allows it, and says plainly where it does not.

It runs in **shadow mode** (decide and log, never block) or **enforce mode**. Shadow mode is how
design partners adopt it with zero risk. It must be excellent.

The wedge is **AI support and ops agents that issue refunds and credits**, starting with Stripe.

### 0.2 What already exists (do not rebuild, do not break)

| Asset | Where | State | Use in this plan |
|---|---|---|---|
| Release gate (culprit finder for agent config regressions) | this repo, `ablate/` | Complete, tested, live-run on Gemini, deployed as a Cloud Run Job | Keep as **Ablate Gate**. Every existing test stays green. Only README restructuring and CLI namespacing touch it. |
| Deterministic world + contracts pattern | `ablate/world/retail/`, `ablate/oracle/contracts.py` | Complete | Copy the pattern (state hash, effect log, seeded world) for the fake billing world in M1. |
| Local console (stdlib HTTP server + static SPA) | `ablate/console/` | Complete | Extend with a Guard view in M9. |
| Cloud Run deploy script | `deploy/cloud_run_job.sh`, `Dockerfile` | Complete for the Job | Add a Cloud Run **service** for Guard in M11. |
| `agent-fence` (TypeScript idempotency fence, SQLite and Postgres adapters, tests) | `github.com/Sivaguru-2008/agent-runtime`, folder `agent-fence/` | v0.1.0, unpublished | **Port its semantics to Python** in M3. Read `agent-fence/src/fence.ts`, `docs/specs/fence-protocol.md` and `docs/specs/fence-state-machine.md` in that repo first. Do not copy code verbatim; reimplement and cite the source in a comment. |

### 0.3 Ground rules for the agent

1. **Never fabricate results.** No invented latency numbers, customer names or test counts in docs.
   Every number in README or docs comes from a command you ran, with the command next to it.
2. **Label honestly.** Anything run against the fake billing world is labelled "simulated". Anything
   against Stripe is labelled "Stripe test mode". Never imply production use.
3. **Tests first for safety logic.** Fence, policy and audit code gets tests before or with the code.
4. **Deterministic core.** Fence, policy and audit decisions are pure functions of (config, request,
   stored state, injected clock). Inject the clock; never read wall time directly in decision code.
5. **Fail closed on money.** For tools classified IRREVERSIBLE, a storage or policy-evaluation error
   denies the call. (agent-fence defaults to fail-open; Guard deliberately differs. Note it with a
   `# DECISION:` comment.)
6. **Keep the existing suite green.** Run `uv run pytest` before every commit.
7. **One milestone per branch and PR.** Conventional commit messages. Update the build status table
   in README (section 9 of this file defines it) when a milestone's exit test passes.
8. **Mark decisions.** Every non-obvious choice gets a `# DECISION:` comment, as the repo already does.
9. **No secrets in the repo, logs or audit log.** Stripe keys come from env or Secret Manager.
10. **When this plan is wrong, stop and write the conflict in `docs/plan-deviations.md`** with the
    reason, then proceed with the smallest safe deviation. Do not silently diverge.

---

## 1. Definition of done for the MVP

The MVP is done when **all ten checks below pass**, scripted in `scripts/mvp_acceptance.sh` and
run in CI (checks 9 and 10 run only when `STRIPE_TEST_KEY` / a model key is set).

| # | Check | How it is verified |
|---|---|---|
| 1 | Install in under 10 minutes on a clean machine | `uvx ablate guard init` then `ablate guard run`; timed manually once, documented with the date |
| 2 | Reads pass through unchanged | Contract test: every read tool's response through Guard is byte-identical to direct |
| 3 | A retried refund executes once | Fake world: agent calls refund, upstream times out after committing, agent retries; world shows exactly 1 refund; second call returns the original result with `suppressed: true` |
| 4 | A rephrased duplicate executes once | Same refund with reordered/renamed-equivalent args (e.g. amount `100` vs `100.00`, different `reason` text) within the identity window is suppressed |
| 5 | Policy denies an over-limit refund | Refund above `max_amount` returns a structured tool error with rule id and reason; world unchanged |
| 6 | Approval flow works | Refund above `require_approval_over` is held; approve in dashboard; the held call (or its retry) executes once |
| 7 | Shadow mode never blocks | Same scenarios as 3 to 6 in shadow mode: all upstream calls execute, every would-be decision is logged |
| 8 | Audit log is tamper-evident | `ablate guard audit verify` passes; editing any row makes it fail and name the first broken row |
| 9 | Works with real Stripe (test mode) | Guard in front of Stripe's official MCP server with a test key; a duplicate refund attempt is suppressed; Stripe test dashboard shows one refund |
| 10 | Works with a real LLM agent | An ADK agent on Gemini (or any MCP client) handles a scripted support conversation through Guard; induced timeout plus retry yields one refund |

---

## 2. Architecture

```
 Agent (Claude Desktop, Cursor, ADK, LangGraph, any MCP client)
        |  MCP (stdio or Streamable HTTP)
        v
 +---------------------------- Ablate Guard ----------------------------+
 |  MCP server face  -->  pipeline per tools/call  -->  MCP client face |
 |                                                                      |
 |  1 classify     READ | IDEMPOTENT | IRREVERSIBLE (config, then       |
 |                 annotations hints, then default)                     |
 |  2 identify     effect identity = f(run scope, tool, identity keys)  |
 |  3 fence        NEW | DUPLICATE_COMMITTED | IN_FLIGHT | AMBIGUOUS    |
 |  4 policy       ALLOW | DENY(rule) | HOLD(rule)                      |
 |  5 mode         enforce: act on decision; shadow: log, then execute  |
 |  6 execute      forward upstream (timeouts, retries off by default)  |
 |  7 commit       record result, transition fence state                |
 |  8 audit        append hash-chained record (always, every path)      |
 |                                                                      |
 |  Store: SQLite (default) or Postgres  |  Dashboard + approvals API   |
 +----------------------------------------------------------------------+
        |  MCP
        v
 Upstream MCP servers (Stripe official MCP, fake billing server, others)
```

### 2.1 Key design decisions (implement exactly; deviations go to `docs/plan-deviations.md`)

- **Language and location.** Python 3.11+, inside this repo as `ablate/guard/`. One CLI: `ablate gate ...`
  (existing commands, aliased so old names keep working) and `ablate guard ...`.
- **MCP SDK.** Official `mcp` Python SDK, v2 line (`mcp>=2.0,<3`). v2 renamed `FastMCP` to `MCPServer`
  and added a first-class `Client`. Verify every API you use against https://py.sdk.modelcontextprotocol.io
  before writing it; do not code from v1 examples.
- **Storage.** SQLite (WAL mode) by default, Postgres optional behind the same `Store` interface.
  All fence transitions happen inside a transaction with a unique constraint on the effect identity,
  so two concurrent identical calls cannot both execute.
- **No LLM anywhere in Guard's decision path.**
- **Config.** One YAML file, `ablate-guard.yaml`, validated with pydantic. Unknown keys are errors.
- **Upstream idempotency keys.** Where Guard talks to an API directly and the API supports an
  idempotency header (Stripe does), thread the effect identity into it. Through a third-party MCP
  server Guard cannot set headers; there, exactly-once rests on Guard's fence plus reconciliation (M3.6).
  State this limit in the docs.

### 2.2 Effect identity (the core idea; get this right)

A retry rarely has byte-identical arguments: the model rephrases `reason`, sends `100` vs `100.0`,
reorders keys, or a crashed agent restarts in a new MCP session. Hashing raw args misses these.

Identity is **schema-determined**, configured per tool:

```yaml
tools:
  create_refund:
    effect: IRREVERSIBLE
    identity:
      keys: [payment_intent, amount]   # the fields that make two refunds "the same refund"
      normalize: {amount: decimal_2}   # canonical forms per field
      scope: tenant                    # tenant | session | run
      window: 24h                      # same identity within this window = duplicate
```

- Default when no `identity` block exists: canonical JSON of all args, scope `session`, window `10m`.
- Canonicalisation: sorted keys, NFC strings, trimmed, numbers via `decimal` normalisation, nulls
  dropped. Free-text fields (reason, memo, description) are excluded from default identity.
- `scope: tenant` catches the crashed-agent-restarts-in-new-session case. It can also suppress a
  legitimate second identical refund; therefore a duplicate under `scope: tenant` with a prior
  COMMITTED effect returns the original result **and** the `_meta` field says so, and the policy can
  route "intentional repeat" to approval (rule `repeat_requires_approval`).
- `run` scope uses an explicit run id from `_meta["ablate/run_id"]` or the `X-Ablate-Run-Id` header
  when the client sends one.

### 2.3 Fence states (port of agent-fence's state machine, simplified for v0.1)

`PENDING -> EXECUTING -> COMMITTED | FAILED | AMBIGUOUS`; `AMBIGUOUS -> RECONCILED_COMMITTED | RECONCILED_FAILED`.

| Incoming call finds | Guard does |
|---|---|
| no row | insert PENDING (unique), evaluate policy, execute, commit |
| COMMITTED within window | return stored result, `suppressed: true`, audit `SUPPRESSED_DUPLICATE` |
| EXECUTING (concurrent identical call) | wait up to `inflight_wait` (default 10 s) for the first to finish, then behave as above; on timeout return a retryable tool error, never execute twice |
| FAILED (upstream returned a definite error) | allow a fresh attempt (new attempt number, same identity) |
| AMBIGUOUS (timeout or crash after send, outcome unknown) | do **not** execute; run reconciliation (M3.6); if it cannot decide, deny with `AMBIGUOUS_NEEDS_REVIEW` and put it in the approvals queue |

---

## 3. Repository layout after the MVP

```
ablate/
  gate/                      # existing release gate code moves here only if trivially safe; otherwise
                             # leave modules in place and just namespace the CLI (see M0)
  guard/
    __init__.py
    config.py                # pydantic models for ablate-guard.yaml
    canonical.py             # canonical JSON, field normalisers
    identity.py              # effect identity from config + args + scope
    classify.py              # READ / IDEMPOTENT / IRREVERSIBLE
    store/
      base.py                # Store protocol, transactions
      sqlite.py
      postgres.py
    fence.py                 # state machine, port of agent-fence semantics
    policy/
      engine.py              # rule evaluation, decision + reasons
      rules.py               # built-in rule types
      lookups.py             # read-only upstream lookups policies may use
    reconcile.py             # resolve AMBIGUOUS via read tools
    approvals.py             # hold queue, approve/reject, expiry
    compensate.py            # compensating actions, reverse-saga per run
    audit.py                 # hash-chained append-only log, verify, export
    redact.py                # field redaction before storage/logs
    proxy.py                 # MCP server face + upstream client face, the pipeline
    upstream.py              # upstream connections (stdio, streamable HTTP), tool mirror
    notify.py                # Slack incoming webhook notifications
    metrics.py               # counters and latency histograms
    cli.py                   # `ablate guard ...` subcommands
  world/billing/             # deterministic fake billing world
    world.py
    server.py                # fake billing MCP server (stdio + HTTP)
    faults.py                # injectable faults
  console/                   # extended with Guard views
examples/
  guard/
    ablate-guard.stripe.yaml
    ablate-guard.fake.yaml
    claude_desktop_config.json
    adk_agent_through_guard.py
tests/guard/                 # unit, property, integration, chaos tests
scripts/mvp_acceptance.sh
docs/guard/                  # quickstart, config reference, threat model, limits
```

---

## 4. Milestones

Each milestone lists tasks, then the **exit test**. Do them in order; M2 to M4 are the heart.

### M0. Repo foundation (0.5 day)

1. Add GitHub Actions CI: `uv sync`, `uv run ruff check`, `uv run pytest` on Python 3.11 and 3.12.
   Mark live tests with `@pytest.mark.live` and skip them unless the needed env var is set.
2. Add `ruff` to dev dependencies with a minimal config; fix only new code, don't reformat old files.
3. CLI namespacing: `ablate gate <cmd>` runs the existing commands; existing top-level commands keep
   working as aliases (print nothing extra). `ablate guard` subcommand group exists (empty).
4. README: restructure into "Ablate Guard (runtime)" first, "Ablate Gate (release testing)" second.
   Move the current README body under the Gate heading unchanged.
5. Add `mcp>=2.0,<3` and `aiosqlite` (or use `sqlite3` in a thread) to dependencies; Postgres driver
   (`psycopg[binary]>=3`) as an optional extra `postgres`.

**Exit test:** CI green on a PR; `ablate gate check --out runs/demo` (scripted) still returns exit 1 (BLOCK)
as before; `ablate guard --help` lists the group.

### M1. Fake billing world and its MCP server (1.5 days)

Deterministic test bed for everything after. Copy the RetailWorld pattern (seeded state, state hash,
effect log).

1. `world/billing/world.py`: customers, payment intents (amount, currency, captured, amount_refunded),
   refunds, customer credit balance, invoices with line items. Seed 20 customers, 60 payment intents.
2. Tools (names and argument shapes deliberately close to Stripe's MCP tools so configs transfer):
   reads `list_customers`, `retrieve_payment_intent`, `list_refunds` (by payment_intent),
   `retrieve_invoice`; writes `create_refund` (payment_intent, amount, reason),
   `create_credit` (customer, amount, memo), `create_invoice_item` (customer, amount, description),
   `delete_invoice_item` (id), `cancel_subscription` (id).
3. World rules mirror reality: refund amount ≤ captured − already refunded; deleting an invoice item
   only before finalisation; refunds cannot be undone.
4. `faults.py`: per-call injectable faults keyed by (tool, nth call): `timeout_after_commit`,
   `timeout_before_commit`, `http_500_before_commit`, `latency_ms`. Faults are part of the scenario
   config so runs are reproducible.
5. `server.py`: expose the world as an MCP server over stdio and Streamable HTTP, with tool
   annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`) set correctly.
6. Admin endpoint/CLI to dump world state and effect log (for assertions).

**Exit test:** `tests/guard/test_billing_world.py` passes: invariants hold under 1,000 random valid
and invalid calls (property test with `hypothesis`); `timeout_after_commit` leaves the refund in
state but returns a timeout to the caller; same seed gives the same state hash.

### M2. Transparent proxy (2 days)

1. `upstream.py`: connect to one or more upstream MCP servers from config (stdio command or URL).
   On start, list tools and mirror them (name, description, input schema, annotations). Optional
   per-upstream tool-name prefix to avoid collisions.
2. `proxy.py`: Guard exposes an MCP server (stdio for Claude Desktop/Cursor; Streamable HTTP for
   hosted use). `tools/list` returns the mirrored tools. `tools/call` runs the pipeline; in M2 the
   pipeline is just classify → forward → audit stub.
3. Pass through resources and prompts if the upstream offers them (read-only, no fence).
4. Error mapping: upstream JSON-RPC errors and tool errors are returned to the agent unchanged in
   content; Guard adds `_meta["ablate/..."]` fields only.
5. Upstream timeout per tool (config, default 30 s). Guard never retries an IRREVERSIBLE call on its
   own.
6. Refresh the mirrored tool list on upstream `tools/list_changed` notifications.

**Exit test:** contract test drives the fake server directly and through Guard with the same 200
calls; read results are byte-identical; write results identical apart from `_meta`; p50 added
latency measured and printed (no target asserted yet, just recorded in `docs/guard/benchmarks.md`
with the command used).

### M3. Fence: exactly-once at the proxy (3 days)

1. `classify.py`: effect class from config; else from annotations (`readOnlyHint` → READ;
   `idempotentHint` → IDEMPOTENT; `destructiveHint` or unknown write → IRREVERSIBLE); else
   `default_effect` (default IRREVERSIBLE). Log when annotations were the source, since annotations
   are often missing or wrong in real servers.
2. `canonical.py` and `identity.py` per section 2.2, with exhaustive unit tests of normalisers.
3. `store/`: schema `effects(identity PK, tool, scope_key, state, attempt, args_canonical,
   args_hash, result_json, error, created_at, updated_at, expires_at)`; migrations as plain SQL files
   with a version table. Same tests run against SQLite and (when `POSTGRES_URL` set) Postgres.
4. `fence.py`: the state table in section 2.3, every transition in one transaction, injected clock,
   window expiry via `expires_at`.
5. Concurrency: two simultaneous identical calls → exactly one upstream execution (test with
   asyncio tasks and with two Guard processes on one SQLite file).
6. `reconcile.py`: for AMBIGUOUS effects, a per-tool reconciler from config, e.g. for
   `create_refund` call `list_refunds(payment_intent)` and look for a refund created after the
   attempt with the same amount. Found → RECONCILED_COMMITTED (return it, suppressed); proven absent
   → RECONCILED_FAILED (allow a new attempt); unsure → hold for review.
7. Crash safety: kill Guard (SIGKILL) between upstream send and commit; on restart, EXECUTING rows
   older than `inflight_wait` become AMBIGUOUS and are reconciled on next touch.

**Exit test:** acceptance checks 3 and 4 pass on the fake world; concurrency test shows 1 execution
across 100 runs; chaos test (SIGKILL at a random point in 200 runs) ends with zero duplicate refunds
in world state and zero lost refunds that the agent was told succeeded.

### M4. Policy engine (2 days)

1. Rules are declarative YAML, evaluated in order, all evaluated (collect every violation), with a
   deterministic final decision: any DENY → DENY; else any HOLD → HOLD; else ALLOW.
2. Built-in rule types (enough for the wedge; resist adding more):
   - `max_amount` (per tool, currency-aware)
   - `require_approval_over` (amount threshold)
   - `per_customer_limit` (count and/or sum per rolling window, computed from Guard's own committed
     effects, so it works even if upstream has no such API)
   - `refund_within_refundable` (lookup: `retrieve_payment_intent`; deny if amount > captured −
     refunded)
   - `allowed_currencies`
   - `deny_tool` and `allow_only_tools`
   - `repeat_requires_approval` (identity matched a committed effect but caller marked intent to repeat)
   - `business_hours_only` (optional, with timezone)
3. `lookups.py`: policies may call **read** tools upstream, cached per call, with a timeout. A lookup
   failure on an IRREVERSIBLE call → DENY with `LOOKUP_FAILED` (fail closed).
4. Every decision carries `rule_id`, `reason` (plain English), and the evidence values used.
5. Denied calls return an MCP tool error whose text is written for the agent to relay to the user,
   e.g. "Refund of $250.00 exceeds the $200.00 limit for automated refunds. A human must approve it."
6. `ablate guard policy test --config X --cases cases.yaml`: offline evaluation of example calls
   (lets customers test rules before deploying).

**Exit test:** acceptance check 5; table-driven tests cover every rule type at, below and above
thresholds; `policy test` command output matches golden files.

### M5. Shadow and enforce modes (1 day)

1. Global `mode: shadow | enforce`, overridable per rule and per tool.
2. Shadow: the fence still records identities and outcomes, policy still evaluates, but the call is
   always forwarded. Audit records `would_have: DENY/HOLD/SUPPRESS`. Exception: configurable
   `shadow_still_suppress_duplicates` (default **false**, so shadow truly changes nothing).
3. `ablate guard report --since 7d`: summary of actions proxied, would-be denials, holds,
   duplicates caught, per rule, with example calls (redacted). This report is what design partners
   see first; make it clear and short.

**Exit test:** acceptance check 7; the report on a seeded fake-world run lists the exact counts the
test planted.

### M6. Audit log (1.5 days)

1. Append-only table `audit(seq, ts, tenant, session, run_id, tool, effect_class, identity, decision,
   rule_ids, mode, upstream_status, latency_ms, args_redacted, result_redacted, approver, prev_hash,
   hash)`. `hash = sha256(prev_hash || canonical(row without hash))`.
2. Every pipeline path writes exactly one audit row per call, including errors and Guard failures.
3. `redact.py`: configured field paths are replaced by `"[redacted:sha256:<first 8>]"` before
   storage. Defaults redact card-like and email-like fields.
4. CLI: `ablate guard audit verify` (names the first broken seq), `audit export --format jsonl|csv
   --since`, `audit tail`.
5. Optional periodic anchoring: write the latest hash to a file or GCS object (`anchor_to`) so a
   rewrite of the whole table is also detectable.

**Exit test:** acceptance check 8; property test: any single-field mutation, deletion or reorder of
rows is detected.

### M7. Approvals (2 days)

1. HOLD puts the call in `approvals(id, identity, tool, args_redacted, reasons, status, requested_at,
   decided_at, decided_by, expires_at)`.
2. Agent experience: Guard holds the call open up to `approval_wait` (default 60 s). Approved in
   time → execute and return the result. Not in time → return a tool result (not an error) saying the
   action is pending approval with its id; a later identical call (same identity) executes if approved,
   returns "still pending" if pending, and returns the denial if rejected.
3. Approve/reject via dashboard (M9), CLI (`ablate guard approvals list|approve|reject`) and HTTP API
   (token-protected).
4. Slack: incoming-webhook notification with the summary and a dashboard link. (Interactive Slack
   buttons are out of scope for v0.1.)
5. Expiry: pending approvals expire (default 24 h) → treated as rejected.

**Exit test:** acceptance check 6, both paths (approve within wait; approve after wait then retry).

### M8. Compensation (1 day, keep it small and honest)

1. Config maps a tool to its compensating tool and argument mapping, e.g.
   `create_invoice_item -> delete_invoice_item(id: $.result.id)`, `create_credit -> create_credit(amount: -$.args.amount)`.
   Tools with no mapping are `compensable: false` (refunds are not compensable; say so).
2. `ablate guard compensate <identity>` and `ablate guard compensate --run <run_id>` (reverse order,
   stop at the first failure, report what was and was not undone).
3. Compensations go through the full pipeline (fenced, audited, approvals apply).

**Exit test:** a run that creates two invoice items and one credit is fully compensated; a run
containing a refund reports the refund as not compensable and compensates the rest.

### M9. Dashboard (2 days)

Extend `ablate/console/` (stdlib server + static SPA; keep zero new frontend build tooling).

1. Views: **Live feed** (newest first: tool, decision, mode, latency, rule), **Caught** (denials,
   holds, duplicates, with the evidence), **Approvals** (approve/reject buttons), **Audit** (verify
   status, export), **Settings** (read-only view of the loaded config).
2. Metrics tiles: actions proxied, duplicates suppressed, denials, holds, p50/p95 Guard overhead.
3. Auth: localhost-only by default; remote access needs `ABLATE_GUARD_TOKEN` (bearer) and HTTPS
   termination in front.
4. Existing Releases/Assurance views of Gate keep working.

**Exit test:** `tests/test_console.py` extended: every Guard API endpoint returns correct JSON for a
seeded store; approve button flow covered by an HTTP-level test.

### M10. Real integrations (2 days)

1. **Stripe test mode.** Run Stripe's official MCP server locally over stdio
   (`npx -y @stripe/mcp --tools=all --api-key=$STRIPE_TEST_KEY`) or connect to Stripe's hosted MCP
   server, behind Guard. Tool names differ between versions (e.g. `create_refund` vs `refunds.create`):
   map them in `examples/guard/ablate-guard.stripe.yaml`. Refuse to start if the key does not begin
   with `sk_test_` or `rk_test_` unless `allow_live_keys: true`.
2. Live test (`@pytest.mark.live`, needs `STRIPE_TEST_KEY`): create a test payment, ask for a
   refund twice through Guard with a forced client-side timeout on the first; assert Stripe lists
   exactly one refund.
3. **Real agent.** `examples/guard/adk_agent_through_guard.py`: an ADK agent on Gemini (the repo
   already has ADK and Gemini wiring in `ablate/agents/adk_agent.py`) runs a support conversation
   ("I was charged twice, please refund one") against the fake world through Guard, with an
   injected `timeout_after_commit`. Assert one refund. Also document Claude Desktop and Cursor setup
   with a config file.

**Exit test:** acceptance checks 9 and 10 pass when keys are present; both are recorded in
`docs/guard/live-results.md` with date, versions and exact commands (no numbers without commands).

### M11. Packaging and deploy (1.5 days)

1. `uvx ablate guard init` writes a commented `ablate-guard.yaml` for the fake world or Stripe
   (interactive prompt, or `--template stripe|fake`).
2. `ablate guard run` (stdio) and `ablate guard serve --http :8080` (Streamable HTTP + dashboard).
3. Docker image for Guard; `deploy/cloud_run_guard.sh` deploys it as a Cloud Run **service** with
   Postgres (Cloud SQL) or SQLite on a mounted volume, secrets from Secret Manager. Keep the existing
   Job script untouched.
4. Publish to PyPI as `ablate` (check the name is free first; if not, `ablate-guard`) via a tagged
   GitHub Actions workflow with trusted publishing.
5. Docs: `docs/guard/quickstart.md` (10 minutes, copy-paste), `config-reference.md` (generated from
   the pydantic models), `limits.md` (what Guard does not promise), `threat-model.md`.

**Exit test:** acceptance check 1 on a fresh container: from `uvx` to a suppressed duplicate in the
fake world, following only the quickstart.

### M12. Hardening (2 days)

1. Load test: 50 concurrent sessions, 10,000 mixed calls against the fake world; record p50/p95/p99
   overhead and error rate in `docs/guard/benchmarks.md` with the command. Fix anything above 25 ms
   p95 overhead on SQLite locally (target, not a claim).
2. Chaos suite in CI (nightly): random SIGKILLs, upstream faults, store locked/unavailable; invariants:
   no duplicate irreversible effects, no success reported for a non-executed effect, audit chain valid.
3. Security pass: no secrets in logs (test greps logs for key patterns), config file permission
   warning, dependency audit (`pip-audit`), input size limits.
4. Self-observability: structured JSON logs; OpenTelemetry spans optional behind an extra.

**Exit test:** nightly chaos workflow green 3 nights in a row; `scripts/mvp_acceptance.sh` passes
all ten checks.

---

## 5. Order, effort and calendar

| Milestones | Effort (focused days) | Target date | Roadmap link |
|---|---|---|---|
| M0 to M2 | 4 | 2026-12-06 | Phase 1, build |
| M3 to M5 | 6 | 2026-12-20 | Shadow mode ready for design partners |
| M6 to M8 | 4.5 | 2026-12-28 | |
| M9 to M10 | 4 | 2027-01-02 | Demo for launch post |
| M11 | 1.5 | 2027-01-04 | **v0.1 public release** |
| M12 | 2 | 2027-01-15 | Before partners move to enforce mode |

If a design partner is ready earlier, ship them a shadow-mode build after M5 (fake world tests green,
Stripe untested) and do M10's Stripe check with them in the loop.

---

## 6. Test matrix (minimum)

| Layer | Tests |
|---|---|
| Unit | canonicalisers, identity, classify, every rule type, audit hashing, redaction, config validation errors |
| Property (`hypothesis`) | billing world invariants; identity stable under arg reordering and number formatting; audit tamper detection |
| Integration | proxy vs direct contract test; full pipeline per acceptance check on the fake world; SQLite and Postgres store suites |
| Concurrency | identical concurrent calls (tasks and processes) execute once |
| Chaos (nightly) | SIGKILL at random points; upstream faults; store unavailable |
| Live (opt-in) | Stripe test mode; ADK + Gemini agent |
| Regression | the entire existing Gate suite stays green |

---

## 7. Out of scope for the MVP (write them down, do not build them)

Multi-tenant SaaS control plane and billing; SSO; interactive Slack buttons; a second billing
integration beyond Stripe (Razorpay comes next, driven by partner demand); ERP and inventory tools;
LLM-based anomaly detection; SOC 2 work; a hosted cloud offering. Using Gate scenarios to test Guard
policies is a good later feature, not v0.1.

---

## 8. Known limits to state in `docs/guard/limits.md`

1. Exactly-once holds at the Guard boundary. Through a third-party MCP server, Guard cannot pass an
   idempotency key upstream; if Guard itself crashes after the upstream executed and before commit,
   correctness depends on the reconciler for that tool.
2. Identity windows trade off: a too-wide window can suppress a legitimate repeat; a too-narrow one
   can miss a slow retry. Defaults and the approval route for intentional repeats are documented.
3. Refunds and most payments cannot be undone; compensation covers only mapped tools.
4. Tool annotations from upstream servers are hints and are often missing; config overrides them.
5. Shadow mode adds latency and storage but never changes upstream behaviour (unless
   `shadow_still_suppress_duplicates` is turned on).

---

## 9. README build status table (keep it updated)

| Milestone | Exit test | Status |
|---|---|---|
| M0 Foundation | CI green, Gate unchanged | not started |
| M1 Fake billing world | invariants + faults reproducible | not started |
| M2 Transparent proxy | contract test byte-identical | not started |
| M3 Fence | checks 3, 4; concurrency; chaos 200 runs | not started |
| M4 Policy | check 5; rule tables; golden `policy test` | not started |
| M5 Modes | check 7; shadow report counts | not started |
| M6 Audit | check 8; tamper property test | not started |
| M7 Approvals | check 6 both paths | not started |
| M8 Compensation | invoice/credit run undone; refund reported | not started |
| M9 Dashboard | API + approve flow tests | not started |
| M10 Integrations | checks 9, 10 (live, opt-in) | not started |
| M11 Packaging | check 1 from a fresh container | not started |
| M12 Hardening | nightly chaos x3; acceptance script | not started |

Status values: `not started`, `in progress`, `passes` (with the command), `passes live` (with date).
