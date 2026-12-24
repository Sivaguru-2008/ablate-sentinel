"""PostgreSQL transactional implementation of `Store` (optional `postgres` extra)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ablate.guard.identity import EffectIdentity
from ablate.guard.store.base import (
    AcquireOutcome,
    AcquireResult,
    EffectRecord,
    EffectState,
    StoreError,
)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _row_to_record(row: dict[str, Any]) -> EffectRecord:
    return EffectRecord(
        identity=row["identity"],
        tool=row["tool"],
        scope_key=row["scope_key"],
        state=EffectState(row["state"]),
        attempt=int(row["attempt"]),
        args_canonical=row["args_canonical"],
        args_hash=row["args_hash"],
        result_json=row["result_json"],
        error=row["error"],
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
        expires_at=float(row["expires_at"]),
    )


class PostgresStore:
    """PostgreSQL-backed transactional fence store using `psycopg` v3."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self._conn: Any = None

    def _connect(self) -> Any:
        if self._conn is not None:
            return self._conn
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise StoreError(
                "PostgresStore requires the optional 'postgres' extra: "
                "pip install 'ablate[postgres]'"
            ) from exc
        try:
            self._conn = psycopg.connect(self.dsn, row_factory=dict_row)
            return self._conn
        except Exception as exc:
            raise StoreError(f"Failed to connect to Postgres: {exc}") from exc

    def initialize(self, now: float) -> None:
        conn = self._connect()
        try:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        applied_at DOUBLE PRECISION NOT NULL
                    )
                    """
                )
                cur.execute("SELECT version FROM schema_migrations")
                applied = {int(r["version"]) for r in cur.fetchall()}
                for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
                    version = int(sql_file.name.split("_", 1)[0])
                    if version in applied:
                        continue
                    sql = sql_file.read_text(encoding="utf-8")
                    for stmt in sql.split(";"):
                        cleaned = stmt.strip()
                        if cleaned:
                            cur.execute(cleaned)
                    cur.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES (%s, %s)",
                        (version, now),
                    )
        except Exception as exc:
            raise StoreError(f"Failed to initialize Postgres schema: {exc}") from exc

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def get_effect(self, identity: str) -> EffectRecord | None:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM effects WHERE identity = %s", (identity,))
                row = cur.fetchone()
                return _row_to_record(row) if row is not None else None
        except Exception as exc:
            raise StoreError(f"Postgres error reading effect {identity}: {exc}") from exc

    def acquire_effect(
        self,
        effect_id: EffectIdentity,
        now: float,
        inflight_wait_seconds: float,
    ) -> AcquireResult:
        conn = self._connect()
        expires_at = now + effect_id.window_seconds
        try:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO effects (
                        identity, tool, scope_key, state, attempt,
                        args_canonical, args_hash, result_json, error,
                        created_at, updated_at, expires_at
                    ) VALUES (%s, %s, %s, %s, 1, %s, %s, NULL, NULL, %s, %s, %s)
                    ON CONFLICT (identity) DO NOTHING
                    RETURNING *
                    """,
                    (
                        effect_id.identity,
                        effect_id.tool,
                        effect_id.scope_key,
                        EffectState.PENDING.value,
                        effect_id.args_canonical,
                        effect_id.args_hash,
                        now,
                        now,
                        expires_at,
                    ),
                )
                inserted = cur.fetchone()
                if inserted is not None:
                    return AcquireResult(AcquireOutcome.ACQUIRED, _row_to_record(inserted))

                cur.execute(
                    "SELECT * FROM effects WHERE identity = %s FOR UPDATE",
                    (effect_id.identity,),
                )
                row = cur.fetchone()
                assert row is not None
                existing = _row_to_record(row)

                if existing.state in (EffectState.COMMITTED, EffectState.RECONCILED_COMMITTED):
                    if existing.expires_at > now:
                        return AcquireResult(AcquireOutcome.DUPLICATE_COMMITTED, existing)
                    cur.execute(
                        """
                        UPDATE effects
                        SET state = %s, attempt = %s, args_canonical = %s, args_hash = %s,
                            result_json = NULL, error = NULL,
                            created_at = %s, updated_at = %s, expires_at = %s
                        WHERE identity = %s
                        RETURNING *
                        """,
                        (
                            EffectState.PENDING.value,
                            existing.attempt + 1,
                            effect_id.args_canonical,
                            effect_id.args_hash,
                            now,
                            now,
                            expires_at,
                            effect_id.identity,
                        ),
                    )
                    return AcquireResult(AcquireOutcome.ACQUIRED, _row_to_record(cur.fetchone()))

                if existing.state in (EffectState.PENDING, EffectState.EXECUTING):
                    if existing.updated_at + inflight_wait_seconds <= now:
                        cur.execute(
                            """
                            UPDATE effects
                            SET state = %s, error = %s, updated_at = %s
                            WHERE identity = %s
                            RETURNING *
                            """,
                            (
                                EffectState.AMBIGUOUS.value,
                                "Stale in-flight effect exceeded inflight_wait",
                                now,
                                effect_id.identity,
                            ),
                        )
                        return AcquireResult(
                            AcquireOutcome.AMBIGUOUS, _row_to_record(cur.fetchone())
                        )
                    return AcquireResult(AcquireOutcome.IN_FLIGHT, existing)

                if existing.state in (EffectState.FAILED, EffectState.RECONCILED_FAILED):
                    cur.execute(
                        """
                        UPDATE effects
                        SET state = %s, attempt = %s, args_canonical = %s, args_hash = %s,
                            result_json = NULL, error = NULL,
                            updated_at = %s, expires_at = %s
                        WHERE identity = %s
                        RETURNING *
                        """,
                        (
                            EffectState.PENDING.value,
                            existing.attempt + 1,
                            effect_id.args_canonical,
                            effect_id.args_hash,
                            now,
                            expires_at,
                            effect_id.identity,
                        ),
                    )
                    return AcquireResult(AcquireOutcome.ACQUIRED, _row_to_record(cur.fetchone()))

                return AcquireResult(AcquireOutcome.AMBIGUOUS, existing)
        except Exception as exc:
            raise StoreError(
                f"Postgres error acquiring effect {effect_id.identity}: {exc}"
            ) from exc

    def mark_executing(self, identity: str, attempt: int, now: float) -> EffectRecord:
        conn = self._connect()
        try:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE effects SET state = %s, updated_at = %s
                    WHERE identity = %s AND attempt = %s AND state = %s
                    RETURNING *
                    """,
                    (
                        EffectState.EXECUTING.value,
                        now,
                        identity,
                        attempt,
                        EffectState.PENDING.value,
                    ),
                )
                row = cur.fetchone()
                if row is None:
                    raise StoreError(
                        f"Invalid transition to EXECUTING for {identity} attempt {attempt}"
                    )
                return _row_to_record(row)
        except StoreError:
            raise
        except Exception as exc:
            raise StoreError(f"Postgres error marking EXECUTING: {exc}") from exc

    def mark_committed(
        self,
        identity: str,
        attempt: int,
        result_json: str,
        now: float,
        expires_at: float,
    ) -> EffectRecord:
        conn = self._connect()
        try:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE effects
                    SET state = %s, result_json = %s, error = NULL, updated_at = %s, expires_at = %s
                    WHERE identity = %s AND attempt = %s
                    RETURNING *
                    """,
                    (
                        EffectState.COMMITTED.value,
                        result_json,
                        now,
                        expires_at,
                        identity,
                        attempt,
                    ),
                )
                row = cur.fetchone()
                if row is None:
                    raise StoreError(
                        f"Invalid transition to COMMITTED for {identity} attempt {attempt}"
                    )
                return _row_to_record(row)
        except StoreError:
            raise
        except Exception as exc:
            raise StoreError(f"Postgres error marking COMMITTED: {exc}") from exc

    def mark_failed(
        self, identity: str, attempt: int, error: str, now: float
    ) -> EffectRecord:
        conn = self._connect()
        try:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE effects SET state = %s, error = %s, updated_at = %s
                    WHERE identity = %s AND attempt = %s
                    RETURNING *
                    """,
                    (EffectState.FAILED.value, error, now, identity, attempt),
                )
                row = cur.fetchone()
                if row is None:
                    raise StoreError(
                        f"Invalid transition to FAILED for {identity} attempt {attempt}"
                    )
                return _row_to_record(row)
        except StoreError:
            raise
        except Exception as exc:
            raise StoreError(f"Postgres error marking FAILED: {exc}") from exc

    def mark_ambiguous(
        self, identity: str, attempt: int, error: str, now: float
    ) -> EffectRecord:
        conn = self._connect()
        try:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE effects SET state = %s, error = %s, updated_at = %s
                    WHERE identity = %s AND attempt = %s
                    RETURNING *
                    """,
                    (EffectState.AMBIGUOUS.value, error, now, identity, attempt),
                )
                row = cur.fetchone()
                if row is None:
                    raise StoreError(
                        f"Invalid transition to AMBIGUOUS for {identity} attempt {attempt}"
                    )
                return _row_to_record(row)
        except StoreError:
            raise
        except Exception as exc:
            raise StoreError(f"Postgres error marking AMBIGUOUS: {exc}") from exc

    def mark_reconciled_committed(
        self, identity: str, result_json: str, now: float, expires_at: float
    ) -> EffectRecord:
        conn = self._connect()
        try:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE effects
                    SET state = %s, result_json = %s, error = NULL, updated_at = %s, expires_at = %s
                    WHERE identity = %s AND state = %s
                    RETURNING *
                    """,
                    (
                        EffectState.RECONCILED_COMMITTED.value,
                        result_json,
                        now,
                        expires_at,
                        identity,
                        EffectState.AMBIGUOUS.value,
                    ),
                )
                row = cur.fetchone()
                if row is None:
                    raise StoreError(f"Invalid transition to RECONCILED_COMMITTED for {identity}")
                return _row_to_record(row)
        except StoreError:
            raise
        except Exception as exc:
            raise StoreError(f"Postgres error marking RECONCILED_COMMITTED: {exc}") from exc

    def mark_reconciled_failed(self, identity: str, error: str, now: float) -> EffectRecord:
        conn = self._connect()
        try:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE effects SET state = %s, error = %s, updated_at = %s
                    WHERE identity = %s AND state = %s
                    RETURNING *
                    """,
                    (
                        EffectState.RECONCILED_FAILED.value,
                        error,
                        now,
                        identity,
                        EffectState.AMBIGUOUS.value,
                    ),
                )
                row = cur.fetchone()
                if row is None:
                    raise StoreError(f"Invalid transition to RECONCILED_FAILED for {identity}")
                return _row_to_record(row)
        except StoreError:
            raise
        except Exception as exc:
            raise StoreError(f"Postgres error marking RECONCILED_FAILED: {exc}") from exc

    def recover_stale_executing(self, now: float, inflight_wait_seconds: float) -> int:
        cutoff = now - inflight_wait_seconds
        conn = self._connect()
        try:
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE effects SET state = %s, error = %s, updated_at = %s
                    WHERE state IN (%s, %s) AND updated_at <= %s
                    """,
                    (
                        EffectState.AMBIGUOUS.value,
                        "Recovered stale in-flight effect on startup",
                        now,
                        EffectState.PENDING.value,
                        EffectState.EXECUTING.value,
                        cutoff,
                    ),
                )
                return int(cur.rowcount or 0)
        except Exception as exc:
            raise StoreError(f"Postgres error recovering stale effects: {exc}") from exc

    def list_committed_effects(
        self,
        *,
        tool: str | None = None,
        since: float = 0.0,
    ) -> list[EffectRecord]:
        conn = self._connect()
        try:
            states = (
                EffectState.COMMITTED.value,
                EffectState.RECONCILED_COMMITTED.value,
            )
            with conn.cursor() as cur:
                if tool is not None:
                    cur.execute(
                        """
                        SELECT * FROM effects
                        WHERE state IN (%s, %s) AND tool = %s AND updated_at >= %s
                        ORDER BY updated_at ASC
                        """,
                        (states[0], states[1], tool, since),
                    )
                else:
                    cur.execute(
                        """
                        SELECT * FROM effects
                        WHERE state IN (%s, %s) AND updated_at >= %s
                        ORDER BY updated_at ASC
                        """,
                        (states[0], states[1], since),
                    )
                return [_row_to_record(r) for r in cur.fetchall()]
        except Exception as exc:
            raise StoreError(f"Postgres error listing committed effects: {exc}") from exc
