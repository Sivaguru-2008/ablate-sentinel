CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts DOUBLE PRECISION NOT NULL,
    tenant TEXT NOT NULL,
    session TEXT NOT NULL,
    run_id TEXT,
    tool TEXT NOT NULL,
    effect_class TEXT NOT NULL,
    classification_source TEXT NOT NULL,
    identity TEXT,
    decision TEXT NOT NULL,
    would_have TEXT,
    rule_ids TEXT NOT NULL,
    mode TEXT NOT NULL,
    upstream_status TEXT NOT NULL,
    latency_ms DOUBLE PRECISION NOT NULL,
    is_error INTEGER NOT NULL,
    args_redacted TEXT,
    result_redacted TEXT,
    approver TEXT,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit (ts);
CREATE INDEX IF NOT EXISTS idx_audit_tool ON audit (tool);
CREATE INDEX IF NOT EXISTS idx_audit_decision ON audit (decision);
