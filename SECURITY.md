# Security & Reliability Review

## Controls Validated

| Area | Mechanism | Status |
|---|---|---|
| Tenant & session isolation | Scope keys (`tenant:<id>`, `session:<t>:<s>`, `run:<t>:<r>`) on every `effect_identity` and `resource_key`. | Verified |
| Secret management | `STRIPE_TEST_KEY` enforced to start with `sk_test_` or `rk_test_`; live keys rejected by default. No secrets stored in repo/logs/audit. | Verified |
| Fail-closed on store errors | `IRREVERSIBLE` calls return `DENIED_STORE_ERROR` if fence store fails in enforce mode. | Verified |
| Argument-drift protection | `resource_locks` blocks concurrent and modified-arg retries against any `PENDING`/`EXECUTING`/`AMBIGUOUS` target resource. | Verified |
| Ambiguous outcome safety | `AMBIGUOUS` resource locks never auto-expire; truncated/paginated reconciliation responses (`has_more=true`) return `UNSURE`. | Verified |
| Audit completeness | Fixed November gap: `TimeoutError`, `MCPError`, and `ERROR_UNKNOWN_TOOL` audit rows now include `tenant`, `session`, `run_id`, `args_redacted`. | Verified |
| Unknown tool handling | Fixed MCP SDK v2 `MCPError(code=..., message=...)` crash in `proxy.py`. | Verified |
| Receipt integrity | Every non-READ decision emits a SHA-256 (or HMAC-SHA256 via `ABLATE_RECEIPT_SECRET`) `ExecutionReceipt`; tampering fails `verify()`. | Verified |
| Crash recovery | Stale `PENDING`/`EXECUTING` rows AND their `resource_locks` transition atomically to `AMBIGUOUS` on startup. | Verified |
| Zero LLM in decision path | All fencing, policy, reconciliation, and receipt verification are deterministic code. | Verified |

## Remaining Security Recommendations for Production

1. Enable `ABLATE_RECEIPT_SECRET` for HMAC-signed receipts in production.
2. Place `sentinel_server.py` behind TLS termination + bearer authentication before exposing beyond `127.0.0.1`.
3. Use PostgreSQL (`POSTGRES_URL`) for multi-replica deployments instead of local SQLite.
4. Bind cryptographic approval fingerprints (`tenant`, `args_hash`) into `approvals` table schema in a future migration.
