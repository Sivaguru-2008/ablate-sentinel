CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS effects (
    identity TEXT PRIMARY KEY,
    tool TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    state TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    args_canonical TEXT NOT NULL,
    args_hash TEXT NOT NULL,
    result_json TEXT,
    error TEXT,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_effects_tool_scope ON effects (tool, scope_key);
CREATE INDEX IF NOT EXISTS idx_effects_state_updated ON effects (state, updated_at);
