"""SQLite (WAL mode) transactional implementation of `Store`."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from ablate.guard.identity import EffectIdentity
from ablate.guard.store.base import (
    AcquireOutcome,
    AcquireResult,
    EffectRecord,
    EffectState,
    StoreError,
)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _row_to_record(row: sqlite3.Row) -> EffectRecord:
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


class SqliteStore:
    """SQLite-backed transactional fence store (WAL mode, `BEGIN IMMEDIATE`)."""

    def __init__(self, path: str | Path = ":memory:", *, busy_timeout_ms: int = 5000) -> None:
        self.path = str(path)
        self._busy_timeout_ms = busy_timeout_ms
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        try:
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                self.path,
                timeout=self._busy_timeout_ms / 1000.0,
                isolation_level=None,  # explicit BEGIN IMMEDIATE / COMMIT
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}")
            if self.path != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
            self._conn = conn
            return conn
        except sqlite3.Error as exc:
            raise StoreError(f"Failed to open SQLite store at {self.path!r}: {exc}") from exc

    def initialize(self, now: float) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        applied_at DOUBLE PRECISION NOT NULL
                    )
                    """
                )
                applied = {
                    int(r["version"])
                    for r in conn.execute("SELECT version FROM schema_migrations").fetchall()
                }
                for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
                    version = int(sql_file.name.split("_", 1)[0])
                    if version in applied:
                        continue
                    sql = sql_file.read_text(encoding="utf-8")
                    for stmt in sql.split(";"):
                        cleaned = stmt.strip()
                        if cleaned:
                            conn.execute(cleaned)
                    conn.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                        (version, now),
                    )
                conn.execute("COMMIT")
            except sqlite3.Error as exc:
                self._rollback_quietly(conn)
                raise StoreError(f"Failed to initialize SQLite schema: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @staticmethod
    def _rollback_quietly(conn: sqlite3.Connection) -> None:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _select_by_identity(
        self, conn: sqlite3.Connection, identity: str
    ) -> EffectRecord | None:
        row = conn.execute(
            "SELECT * FROM effects WHERE identity = ?", (identity,)
        ).fetchone()
        return _row_to_record(row) if row is not None else None

    def get_effect(self, identity: str) -> EffectRecord | None:
        with self._lock:
            conn = self._connect()
            try:
                return self._select_by_identity(conn, identity)
            except sqlite3.Error as exc:
                raise StoreError(f"Failed to read effect {identity}: {exc}") from exc

    def acquire_effect(
        self,
        effect_id: EffectIdentity,
        now: float,
        inflight_wait_seconds: float,
    ) -> AcquireResult:
        with self._lock:
            conn = self._connect()
            expires_at = now + effect_id.window_seconds
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = self._select_by_identity(conn, effect_id.identity)

                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO effects (
                            identity, tool, scope_key, state, attempt,
                            args_canonical, args_hash, result_json, error,
                            created_at, updated_at, expires_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?)
                        """,
                        (
                            effect_id.identity,
                            effect_id.tool,
                            effect_id.scope_key,
                            EffectState.PENDING.value,
                            1,
                            effect_id.args_canonical,
                            effect_id.args_hash,
                            now,
                            now,
                            expires_at,
                        ),
                    )
                    rec = self._select_by_identity(conn, effect_id.identity)
                    assert rec is not None
                    conn.execute("COMMIT")
                    return AcquireResult(AcquireOutcome.ACQUIRED, rec)

                if existing.state in (
                    EffectState.COMMITTED,
                    EffectState.RECONCILED_COMMITTED,
                ):
                    if existing.expires_at > now:
                        conn.execute("COMMIT")
                        return AcquireResult(AcquireOutcome.DUPLICATE_COMMITTED, existing)
                    # Window expired -> start a fresh attempt under the same identity.
                    new_attempt = existing.attempt + 1
                    conn.execute(
                        """
                        UPDATE effects
                        SET state = ?, attempt = ?, args_canonical = ?, args_hash = ?,
                            result_json = NULL, error = NULL,
                            created_at = ?, updated_at = ?, expires_at = ?
                        WHERE identity = ?
                        """,
                        (
                            EffectState.PENDING.value,
                            new_attempt,
                            effect_id.args_canonical,
                            effect_id.args_hash,
                            now,
                            now,
                            expires_at,
                            effect_id.identity,
                        ),
                    )
                    rec = self._select_by_identity(conn, effect_id.identity)
                    assert rec is not None
                    conn.execute("COMMIT")
                    return AcquireResult(AcquireOutcome.ACQUIRED, rec)

                if existing.state in (EffectState.PENDING, EffectState.EXECUTING):
                    # Stale in-flight row (e.g. crashed Guard process) -> AMBIGUOUS.
                    if existing.updated_at + inflight_wait_seconds <= now:
                        conn.execute(
                            """
                            UPDATE effects
                            SET state = ?, error = ?, updated_at = ?
                            WHERE identity = ?
                            """,
                            (
                                EffectState.AMBIGUOUS.value,
                                "Stale in-flight effect exceeded inflight_wait",
                                now,
                                effect_id.identity,
                            ),
                        )
                        rec = self._select_by_identity(conn, effect_id.identity)
                        assert rec is not None
                        conn.execute("COMMIT")
                        return AcquireResult(AcquireOutcome.AMBIGUOUS, rec)
                    conn.execute("COMMIT")
                    return AcquireResult(AcquireOutcome.IN_FLIGHT, existing)

                if existing.state in (EffectState.FAILED, EffectState.RECONCILED_FAILED):
                    new_attempt = existing.attempt + 1
                    conn.execute(
                        """
                        UPDATE effects
                        SET state = ?, attempt = ?, args_canonical = ?, args_hash = ?,
                            result_json = NULL, error = NULL,
                            updated_at = ?, expires_at = ?
                        WHERE identity = ?
                        """,
                        (
                            EffectState.PENDING.value,
                            new_attempt,
                            effect_id.args_canonical,
                            effect_id.args_hash,
                            now,
                            expires_at,
                            effect_id.identity,
                        ),
                    )
                    rec = self._select_by_identity(conn, effect_id.identity)
                    assert rec is not None
                    conn.execute("COMMIT")
                    return AcquireResult(AcquireOutcome.ACQUIRED, rec)

                # AMBIGUOUS
                conn.execute("COMMIT")
                return AcquireResult(AcquireOutcome.AMBIGUOUS, existing)
            except sqlite3.Error as exc:
                self._rollback_quietly(conn)
                raise StoreError(
                    f"SQLite error acquiring effect {effect_id.identity}: {exc}"
                ) from exc

    def mark_executing(self, identity: str, attempt: int, now: float) -> EffectRecord:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE effects
                    SET state = ?, updated_at = ?
                    WHERE identity = ? AND attempt = ? AND state = ?
                    """,
                    (
                        EffectState.EXECUTING.value,
                        now,
                        identity,
                        attempt,
                        EffectState.PENDING.value,
                    ),
                )
                if cur.rowcount != 1:
                    raise StoreError(
                        f"Invalid transition to EXECUTING for {identity} attempt {attempt}"
                    )
                rec = self._select_by_identity(conn, identity)
                assert rec is not None
                conn.execute("COMMIT")
                return rec
            except sqlite3.Error as exc:
                self._rollback_quietly(conn)
                raise StoreError(f"SQLite error marking EXECUTING: {exc}") from exc

    def mark_committed(
        self,
        identity: str,
        attempt: int,
        result_json: str,
        now: float,
        expires_at: float,
    ) -> EffectRecord:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE effects
                    SET state = ?, result_json = ?, error = NULL, updated_at = ?, expires_at = ?
                    WHERE identity = ? AND attempt = ?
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
                if cur.rowcount != 1:
                    raise StoreError(
                        f"Invalid transition to COMMITTED for {identity} attempt {attempt}"
                    )
                rec = self._select_by_identity(conn, identity)
                assert rec is not None
                conn.execute("COMMIT")
                return rec
            except sqlite3.Error as exc:
                self._rollback_quietly(conn)
                raise StoreError(f"SQLite error marking COMMITTED: {exc}") from exc

    def mark_failed(
        self,
        identity: str,
        attempt: int,
        error: str,
        now: float,
    ) -> EffectRecord:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE effects
                    SET state = ?, error = ?, updated_at = ?
                    WHERE identity = ? AND attempt = ?
                    """,
                    (EffectState.FAILED.value, error, now, identity, attempt),
                )
                if cur.rowcount != 1:
                    raise StoreError(
                        f"Invalid transition to FAILED for {identity} attempt {attempt}"
                    )
                rec = self._select_by_identity(conn, identity)
                assert rec is not None
                conn.execute("COMMIT")
                return rec
            except sqlite3.Error as exc:
                self._rollback_quietly(conn)
                raise StoreError(f"SQLite error marking FAILED: {exc}") from exc

    def mark_ambiguous(
        self,
        identity: str,
        attempt: int,
        error: str,
        now: float,
    ) -> EffectRecord:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE effects
                    SET state = ?, error = ?, updated_at = ?
                    WHERE identity = ? AND attempt = ?
                    """,
                    (EffectState.AMBIGUOUS.value, error, now, identity, attempt),
                )
                if cur.rowcount != 1:
                    raise StoreError(
                        f"Invalid transition to AMBIGUOUS for {identity} attempt {attempt}"
                    )
                rec = self._select_by_identity(conn, identity)
                assert rec is not None
                conn.execute("COMMIT")
                return rec
            except sqlite3.Error as exc:
                self._rollback_quietly(conn)
                raise StoreError(f"SQLite error marking AMBIGUOUS: {exc}") from exc

    def mark_reconciled_committed(
        self,
        identity: str,
        result_json: str,
        now: float,
        expires_at: float,
    ) -> EffectRecord:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE effects
                    SET state = ?, result_json = ?, error = NULL, updated_at = ?, expires_at = ?
                    WHERE identity = ? AND state = ?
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
                if cur.rowcount != 1:
                    raise StoreError(
                        f"Invalid transition to RECONCILED_COMMITTED for {identity}"
                    )
                rec = self._select_by_identity(conn, identity)
                assert rec is not None
                conn.execute("COMMIT")
                return rec
            except sqlite3.Error as exc:
                self._rollback_quietly(conn)
                raise StoreError(f"SQLite error marking RECONCILED_COMMITTED: {exc}") from exc

    def mark_reconciled_failed(
        self,
        identity: str,
        error: str,
        now: float,
    ) -> EffectRecord:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE effects
                    SET state = ?, error = ?, updated_at = ?
                    WHERE identity = ? AND state = ?
                    """,
                    (
                        EffectState.RECONCILED_FAILED.value,
                        error,
                        now,
                        identity,
                        EffectState.AMBIGUOUS.value,
                    ),
                )
                if cur.rowcount != 1:
                    raise StoreError(f"Invalid transition to RECONCILED_FAILED for {identity}")
                rec = self._select_by_identity(conn, identity)
                assert rec is not None
                conn.execute("COMMIT")
                return rec
            except sqlite3.Error as exc:
                self._rollback_quietly(conn)
                raise StoreError(f"SQLite error marking RECONCILED_FAILED: {exc}") from exc

    def recover_stale_executing(
        self,
        now: float,
        inflight_wait_seconds: float,
    ) -> int:
        cutoff = now - inflight_wait_seconds
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE effects
                    SET state = ?, error = ?, updated_at = ?
                    WHERE state IN (?, ?) AND updated_at <= ?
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
                count = int(cur.rowcount)
                conn.execute("COMMIT")
                return count
            except sqlite3.Error as exc:
                self._rollback_quietly(conn)
                raise StoreError(f"SQLite error recovering stale effects: {exc}") from exc

    def list_committed_effects(
        self,
        *,
        tool: str | None = None,
        since: float = 0.0,
    ) -> list[EffectRecord]:
        with self._lock:
            conn = self._connect()
            try:
                states = (
                    EffectState.COMMITTED.value,
                    EffectState.RECONCILED_COMMITTED.value,
                )
                if tool is not None:
                    rows = conn.execute(
                        """
                        SELECT * FROM effects
                        WHERE state IN (?, ?) AND tool = ? AND updated_at >= ?
                        ORDER BY updated_at ASC
                        """,
                        (states[0], states[1], tool, since),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM effects
                        WHERE state IN (?, ?) AND updated_at >= ?
                        ORDER BY updated_at ASC
                        """,
                        (states[0], states[1], since),
                    ).fetchall()
                return [_row_to_record(r) for r in rows]
            except sqlite3.Error as exc:
                raise StoreError(f"SQLite error listing committed effects: {exc}") from exc
