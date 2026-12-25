# Security & Reliability Review

The judge viewer at `/` reads selected fields from saved records. Its run button
uses two isolated billing simulators. The legacy `/operator` screen and
`/api/state` include local operational details. Run this server on loopback
with a fresh demonstration database. Do not expose the development server
directly to the internet. Only use synthetic inputs in the operator console.

The local simulator starts with an ambiguous first attempt. Stripe evidence
comes from separate, explicitly executed Test Mode scripts. Test identifiers
in the archived reports are for cross-checking only. The judge view shows
suffixes. Keep real credentials, runtime databases and per-run working files
out of commits, build contexts, screenshots and recordings.

## Controls Validated

| Area | Mechanism | Status |
|---|---|---|
| Tenant & session isolation | Scope keys (`tenant:<id>`, `session:<t>:<s>`, `run:<t>:<r>`) on every `effect_identity` and `resource_key`. | Verified |
| Secret management | The Stripe adapter rejects live keys. The local server no longer prints temporary tokens. A release scan found no credential values in the reviewed files. | Scoped release checks |
| Fail-closed on store errors | `IRREVERSIBLE` calls return `DENIED_STORE_ERROR` if fence store fails in enforce mode. | Verified |
| Argument-drift protection | `resource_locks` blocks concurrent and modified-arg retries against any `PENDING`/`EXECUTING`/`AMBIGUOUS` target resource. | Verified |
| Ambiguous outcome safety | `AMBIGUOUS` resource locks never auto-expire; truncated/paginated reconciliation responses (`has_more=true`) return `UNSURE`. | Verified |
| Audit completeness | Fixed November gap: `TimeoutError`, `MCPError`, and `ERROR_UNKNOWN_TOOL` audit rows now include `tenant`, `session`, `run_id`, `args_redacted`. | Verified |
| Unknown tool handling | Fixed MCP SDK v2 `MCPError(code=..., message=...)` crash in `proxy.py`. | Verified |
| Receipt integrity | Every non-READ decision emits an `ExecutionReceipt`. **Honest distinction:** without `ABLATE_RECEIPT_SECRET`, it is an **`UNKEYED_SHA256_CHECKSUM`** (detects accidental corruption, NOT authenticated against an attacker who can recompute hashes). With `ABLATE_RECEIPT_SECRET`, it is **`HMAC_SHA256_AUTHENTICATED`**. | Verified |
| Command Center authentication | Mutating endpoints (`/api/approvals/<id>/approve|reject`, `/api/locks/release`) require `Authorization: Bearer <SENTINEL_OPERATOR_TOKEN>` (constant-time `secrets.compare_digest`). Auto-generates an ephemeral CSPRNG token if env var is unset. | Verified (`401` tested) |
| Approval replay protection | Re-deciding any non-`PENDING` approval returns `409 Conflict`. Expired approvals return `409 approval_expired`. | Verified (`409` tested) |
| Emergency lock release | `/api/locks/release` requires Bearer auth, `emergency_override: true`, and `reason` (≥ 10 chars), and logs a `MANUAL_LOCK_RELEASE` receipt. | Verified (`400`/`200` tested) |
| Crash recovery | Stale `PENDING`/`EXECUTING` rows AND their `resource_locks` transition atomically to `AMBIGUOUS` on startup. | Verified |
| Zero LLM in decision path | All fencing, policy, reconciliation, and receipt verification are deterministic code. | Verified |

## Remaining Security Recommendations for Production

1. Enable `ABLATE_RECEIPT_SECRET` for HMAC-signed receipts in production.
2. Place `sentinel_server.py` behind TLS termination + bearer authentication before exposing beyond `127.0.0.1`.
3. Use PostgreSQL (`POSTGRES_URL`) for multi-replica deployments instead of local SQLite.
4. Bind cryptographic approval fingerprints (`tenant`, `args_hash`) into `approvals` table schema in a future migration.
