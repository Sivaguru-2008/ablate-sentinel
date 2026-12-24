"""Human-in-the-loop approval queue for HOLD policy decisions (M7)."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol


class ApprovalStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    CONSUMED = "CONSUMED"


@dataclass(frozen=True)
class ApprovalRecord:
    id: str
    identity: str
    tool: str
    args_redacted: str
    reasons: tuple[str, ...]
    status: ApprovalStatus
    requested_at: float
    expires_at: float
    decided_at: float | None = None
    decided_by: str | None = None


class ApprovalQueue(Protocol):
    """Persistence interface for Guard's approval hold queue."""

    def enqueue_or_get(
        self,
        *,
        identity: str,
        tool: str,
        args_redacted: str,
        reasons: list[str],
        now: float,
        ttl_seconds: float,
    ) -> ApprovalRecord: ...

    def get(self, approval_id_or_identity: str) -> ApprovalRecord | None: ...

    def list_approvals(self, *, status: ApprovalStatus | None = None) -> list[ApprovalRecord]: ...

    def approve(
        self, approval_id_or_identity: str, *, approver: str, now: float
    ) -> ApprovalRecord | None: ...

    def reject(
        self, approval_id_or_identity: str, *, approver: str, now: float
    ) -> ApprovalRecord | None: ...

    def check_status(self, identity: str, *, now: float) -> ApprovalRecord | None: ...

    def consume_if_approved(
        self, identity: str, *, now: float
    ) -> tuple[bool, ApprovalRecord | None]: ...


class InMemoryApprovalQueue:
    """Thread-safe in-memory approval queue (used with `:memory:` stores/tests)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._records: dict[str, ApprovalRecord] = {}
        self._by_identity: dict[str, str] = {}

    def _expire_if_needed(self, rec: ApprovalRecord, now: float) -> ApprovalRecord:
        if rec.status == ApprovalStatus.PENDING and now >= rec.expires_at:
            expired = ApprovalRecord(
                id=rec.id,
                identity=rec.identity,
                tool=rec.tool,
                args_redacted=rec.args_redacted,
                reasons=rec.reasons,
                status=ApprovalStatus.EXPIRED,
                requested_at=rec.requested_at,
                expires_at=rec.expires_at,
                decided_at=now,
                decided_by="system:expired",
            )
            self._records[rec.id] = expired
            return expired
        return rec

    def enqueue_or_get(
        self,
        *,
        identity: str,
        tool: str,
        args_redacted: str,
        reasons: list[str],
        now: float,
        ttl_seconds: float,
    ) -> ApprovalRecord:
        with self._lock:
            existing_id = self._by_identity.get(identity)
            if existing_id is not None and existing_id in self._records:
                rec = self._expire_if_needed(self._records[existing_id], now)
                if rec.status in (
                    ApprovalStatus.PENDING,
                    ApprovalStatus.APPROVED,
                    ApprovalStatus.REJECTED,
                ):
                    return rec

            apr_id = f"apr_{uuid.uuid4().hex[:12]}"
            rec = ApprovalRecord(
                id=apr_id,
                identity=identity,
                tool=tool,
                args_redacted=args_redacted,
                reasons=tuple(reasons),
                status=ApprovalStatus.PENDING,
                requested_at=now,
                expires_at=now + ttl_seconds,
            )
            self._records[apr_id] = rec
            self._by_identity[identity] = apr_id
            return rec

    def get(self, approval_id_or_identity: str) -> ApprovalRecord | None:
        with self._lock:
            if approval_id_or_identity in self._records:
                return self._records[approval_id_or_identity]
            apr_id = self._by_identity.get(approval_id_or_identity)
            return self._records.get(apr_id) if apr_id else None

    def list_approvals(self, *, status: ApprovalStatus | None = None) -> list[ApprovalRecord]:
        with self._lock:
            vals = list(self._records.values())
            if status is not None:
                vals = [r for r in vals if r.status == status]
            return sorted(vals, key=lambda r: r.requested_at, reverse=True)

    def approve(
        self, approval_id_or_identity: str, *, approver: str, now: float
    ) -> ApprovalRecord | None:
        with self._lock:
            rec = self.get(approval_id_or_identity)
            if rec is None:
                return None
            rec = self._expire_if_needed(rec, now)
            if rec.status != ApprovalStatus.PENDING:
                return rec
            updated = ApprovalRecord(
                id=rec.id,
                identity=rec.identity,
                tool=rec.tool,
                args_redacted=rec.args_redacted,
                reasons=rec.reasons,
                status=ApprovalStatus.APPROVED,
                requested_at=rec.requested_at,
                expires_at=rec.expires_at,
                decided_at=now,
                decided_by=approver,
            )
            self._records[rec.id] = updated
            return updated

    def reject(
        self, approval_id_or_identity: str, *, approver: str, now: float
    ) -> ApprovalRecord | None:
        with self._lock:
            rec = self.get(approval_id_or_identity)
            if rec is None:
                return None
            rec = self._expire_if_needed(rec, now)
            if rec.status != ApprovalStatus.PENDING:
                return rec
            updated = ApprovalRecord(
                id=rec.id,
                identity=rec.identity,
                tool=rec.tool,
                args_redacted=rec.args_redacted,
                reasons=rec.reasons,
                status=ApprovalStatus.REJECTED,
                requested_at=rec.requested_at,
                expires_at=rec.expires_at,
                decided_at=now,
                decided_by=approver,
            )
            self._records[rec.id] = updated
            return updated

    def check_status(self, identity: str, *, now: float) -> ApprovalRecord | None:
        with self._lock:
            rec = self.get(identity)
            if rec is None:
                return None
            return self._expire_if_needed(rec, now)

    def consume_if_approved(
        self, identity: str, *, now: float
    ) -> tuple[bool, ApprovalRecord | None]:
        with self._lock:
            rec = self.get(identity)
            if rec is None:
                return False, None
            rec = self._expire_if_needed(rec, now)
            if rec.status == ApprovalStatus.APPROVED:
                if now >= rec.expires_at:
                    expired = ApprovalRecord(
                        id=rec.id,
                        identity=rec.identity,
                        tool=rec.tool,
                        args_redacted=rec.args_redacted,
                        reasons=rec.reasons,
                        status=ApprovalStatus.EXPIRED,
                        requested_at=rec.requested_at,
                        expires_at=rec.expires_at,
                        decided_at=now,
                        decided_by="system:expired",
                    )
                    self._records[rec.id] = expired
                    return False, expired
                consumed = ApprovalRecord(
                    id=rec.id,
                    identity=rec.identity,
                    tool=rec.tool,
                    args_redacted=rec.args_redacted,
                    reasons=rec.reasons,
                    status=ApprovalStatus.CONSUMED,
                    requested_at=rec.requested_at,
                    expires_at=rec.expires_at,
                    decided_at=rec.decided_at,
                    decided_by=rec.decided_by,
                )
                self._records[rec.id] = consumed
                return True, consumed
            return False, rec


class SqliteApprovalQueue:
    """SQLite-backed persistent approval queue (`approvals` table)."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.db_path,
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        if self.db_path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS approvals (
                id TEXT PRIMARY KEY,
                identity TEXT NOT NULL,
                tool TEXT NOT NULL,
                args_redacted TEXT NOT NULL,
                reasons TEXT NOT NULL,
                status TEXT NOT NULL,
                requested_at DOUBLE PRECISION NOT NULL,
                decided_at DOUBLE PRECISION,
                decided_by TEXT,
                expires_at DOUBLE PRECISION NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_approvals_identity ON approvals (identity)"
        )
        self._conn = conn
        return conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> ApprovalRecord:
        return ApprovalRecord(
            id=str(row["id"]),
            identity=str(row["identity"]),
            tool=str(row["tool"]),
            args_redacted=str(row["args_redacted"]),
            reasons=tuple(json.loads(str(row["reasons"]))),
            status=ApprovalStatus(str(row["status"])),
            requested_at=float(row["requested_at"]),
            expires_at=float(row["expires_at"]),
            decided_at=float(row["decided_at"]) if row["decided_at"] is not None else None,
            decided_by=str(row["decided_by"]) if row["decided_by"] is not None else None,
        )

    def _fetch_one(self, conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT * FROM approvals
            WHERE id = ? OR identity = ?
            ORDER BY requested_at DESC LIMIT 1
            """,
            (key, key),
        ).fetchone()

    def enqueue_or_get(
        self,
        *,
        identity: str,
        tool: str,
        args_redacted: str,
        reasons: list[str],
        now: float,
        ttl_seconds: float,
    ) -> ApprovalRecord:
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch_one(conn, identity)
                if row is not None:
                    rec = self._row_to_record(row)
                    if rec.status == ApprovalStatus.PENDING and now >= rec.expires_at:
                        conn.execute(
                            "UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE id=?",
                            (ApprovalStatus.EXPIRED.value, now, "system:expired", rec.id),
                        )
                    elif rec.status in (
                        ApprovalStatus.PENDING,
                        ApprovalStatus.APPROVED,
                        ApprovalStatus.REJECTED,
                    ):
                        conn.execute("COMMIT")
                        return rec

                apr_id = f"apr_{uuid.uuid4().hex[:12]}"
                expires_at = now + ttl_seconds
                conn.execute(
                    """
                    INSERT INTO approvals (
                        id, identity, tool, args_redacted, reasons,
                        status, requested_at, decided_at, decided_by, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
                    """,
                    (
                        apr_id,
                        identity,
                        tool,
                        args_redacted,
                        json.dumps(reasons),
                        ApprovalStatus.PENDING.value,
                        now,
                        expires_at,
                    ),
                )
                conn.execute("COMMIT")
                return ApprovalRecord(
                    id=apr_id,
                    identity=identity,
                    tool=tool,
                    args_redacted=args_redacted,
                    reasons=tuple(reasons),
                    status=ApprovalStatus.PENDING,
                    requested_at=now,
                    expires_at=expires_at,
                )
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def get(self, approval_id_or_identity: str) -> ApprovalRecord | None:
        with self._lock:
            conn = self._connect()
            row = self._fetch_one(conn, approval_id_or_identity)
            return self._row_to_record(row) if row is not None else None

    def list_approvals(self, *, status: ApprovalStatus | None = None) -> list[ApprovalRecord]:
        with self._lock:
            conn = self._connect()
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM approvals WHERE status = ? ORDER BY requested_at DESC",
                    (status.value,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM approvals ORDER BY requested_at DESC"
                ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def _decide(
        self,
        approval_id_or_identity: str,
        *,
        target_status: ApprovalStatus,
        approver: str,
        now: float,
    ) -> ApprovalRecord | None:
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch_one(conn, approval_id_or_identity)
                if row is None:
                    conn.execute("COMMIT")
                    return None
                rec = self._row_to_record(row)
                if rec.status == ApprovalStatus.PENDING and now >= rec.expires_at:
                    conn.execute(
                        "UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE id=?",
                        (ApprovalStatus.EXPIRED.value, now, "system:expired", rec.id),
                    )
                    updated = self._fetch_one(conn, rec.id)
                    conn.execute("COMMIT")
                    return self._row_to_record(updated) if updated else None
                if rec.status != ApprovalStatus.PENDING:
                    conn.execute("COMMIT")
                    return rec
                conn.execute(
                    "UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE id=?",
                    (target_status.value, now, approver, rec.id),
                )
                updated = self._fetch_one(conn, rec.id)
                conn.execute("COMMIT")
                return self._row_to_record(updated) if updated else None
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def approve(
        self, approval_id_or_identity: str, *, approver: str, now: float
    ) -> ApprovalRecord | None:
        return self._decide(
            approval_id_or_identity,
            target_status=ApprovalStatus.APPROVED,
            approver=approver,
            now=now,
        )

    def reject(
        self, approval_id_or_identity: str, *, approver: str, now: float
    ) -> ApprovalRecord | None:
        return self._decide(
            approval_id_or_identity,
            target_status=ApprovalStatus.REJECTED,
            approver=approver,
            now=now,
        )

    def check_status(self, identity: str, *, now: float) -> ApprovalRecord | None:
        with self._lock:
            conn = self._connect()
            row = self._fetch_one(conn, identity)
            if row is None:
                return None
            rec = self._row_to_record(row)
            if rec.status == ApprovalStatus.PENDING and now >= rec.expires_at:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        "UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE id=?",
                        (ApprovalStatus.EXPIRED.value, now, "system:expired", rec.id),
                    )
                    conn.execute("COMMIT")
                    row2 = self._fetch_one(conn, rec.id)
                    return self._row_to_record(row2) if row2 else None
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            return rec

    def consume_if_approved(
        self, identity: str, *, now: float
    ) -> tuple[bool, ApprovalRecord | None]:
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch_one(conn, identity)
                if row is None:
                    conn.execute("COMMIT")
                    return False, None
                rec = self._row_to_record(row)
                if rec.status == ApprovalStatus.PENDING and now >= rec.expires_at:
                    conn.execute(
                        "UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE id=?",
                        (ApprovalStatus.EXPIRED.value, now, "system:expired", rec.id),
                    )
                    updated = self._fetch_one(conn, rec.id)
                    conn.execute("COMMIT")
                    return False, self._row_to_record(updated) if updated else None
                if rec.status == ApprovalStatus.APPROVED:
                    if now >= rec.expires_at:
                        conn.execute(
                            "UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE id=?",
                            (ApprovalStatus.EXPIRED.value, now, "system:expired", rec.id),
                        )
                        updated = self._fetch_one(conn, rec.id)
                        conn.execute("COMMIT")
                        return False, self._row_to_record(updated) if updated else None
                    conn.execute(
                        "UPDATE approvals SET status=? WHERE id=?",
                        (ApprovalStatus.CONSUMED.value, rec.id),
                    )
                    updated = self._fetch_one(conn, rec.id)
                    conn.execute("COMMIT")
                    return True, self._row_to_record(updated) if updated else None
                conn.execute("COMMIT")
                return False, rec
            except Exception:
                conn.execute("ROLLBACK")
                raise
