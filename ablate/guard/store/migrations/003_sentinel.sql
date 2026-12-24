-- ForgeHacks December 2026: Ablate Sentinel durable execution firewall tables.

CREATE TABLE IF NOT EXISTS resource_locks (
    resource_key TEXT PRIMARY KEY,
    tool TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    effect_identity TEXT NOT NULL,
    args_hash TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_resource_locks_state ON resource_locks (state, expires_at);
CREATE INDEX IF NOT EXISTS idx_resource_locks_identity ON resource_locks (effect_identity);

CREATE TABLE IF NOT EXISTS execution_receipts (
    receipt_id TEXT PRIMARY KEY,
    ts DOUBLE PRECISION NOT NULL,
    tenant TEXT NOT NULL,
    session TEXT NOT NULL,
    run_id TEXT,
    tool TEXT NOT NULL,
    effect_class TEXT NOT NULL,
    effect_identity TEXT NOT NULL,
    resource_key TEXT,
    args_hash TEXT NOT NULL,
    state_before TEXT,
    state_after TEXT NOT NULL,
    decision TEXT NOT NULL,
    rule_ids TEXT NOT NULL,
    approver TEXT,
    evidence_hash TEXT,
    evidence_summary TEXT,
    audit_seq INTEGER,
    audit_hash TEXT,
    receipt_hash TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_receipts_identity ON execution_receipts (effect_identity);
CREATE INDEX IF NOT EXISTS idx_receipts_tenant_ts ON execution_receipts (tenant, ts DESC);
