"""Tamper-evident, hash-chained append-only audit log for Ablate Guard (M6).

Hash chain formula:
    hash = sha256(prev_hash + "|" + canonical_json(row_without_hash))

Because `seq`, `prev_hash`, and every audit column are hashed inside a single
`BEGIN IMMEDIATE` transaction, any single-field mutation, row deletion, or row
reordering breaks verification and pinpoints the exact first broken `seq`.
Optional file anchoring (`anchor_to`) also detects full-table rewrites or tail
truncation.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ablate.guard.canonical import canonical_json

GENESIS_HASH = "0" * 64


@dataclass(frozen=True)
class AuditRecord:
    ts: float
    tool: str
    effect_class: str
    classification_source: str
    decision: str
    mode: str
    upstream_status: str
    latency_ms: float
    is_error: bool
    identity: str | None = None
    rule_ids: list[str] = field(default_factory=list)
    would_have: str | None = None
    tenant: str = "default"
    session: str = "default"
    run_id: str | None = None
    args_redacted: str | None = None
    result_redacted: str | None = None
    approver: str | None = None
    seq: int | None = None
    prev_hash: str = ""
    row_hash: str = ""

    def to_export_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "tenant": self.tenant,
            "session": self.session,
            "run_id": self.run_id,
            "tool": self.tool,
            "effect_class": self.effect_class,
            "classification_source": self.classification_source,
            "identity": self.identity,
            "decision": self.decision,
            "would_have": self.would_have,
            "rule_ids": self.rule_ids,
            "mode": self.mode,
            "upstream_status": self.upstream_status,
            "latency_ms": self.latency_ms,
            "is_error": self.is_error,
            "args_redacted": self.args_redacted,
            "result_redacted": self.result_redacted,
            "approver": self.approver,
            "prev_hash": self.prev_hash,
            "hash": self.row_hash,
        }


@dataclass(frozen=True)
class AuditVerifyResult:
    valid: bool
    rows_checked: int
    head_seq: int | None
    head_hash: str | None
    first_broken_seq: int | None = None
    reason: str | None = None


def compute_row_hash(row_without_hash: dict[str, Any], prev_hash: str) -> str:
    """Compute `sha256(prev_hash || canonical(row without hash))`."""
    # Canonicalize using exact JSON encoding (do not drop None or trim strings
    # so any single-character whitespace mutation in any field is detected).
    payload = json.dumps(
        row_without_hash, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    preimage = f"{prev_hash}|{payload}".encode()
    return hashlib.sha256(preimage).hexdigest()


def _row_dict_for_hash(
    *,
    seq: int,
    ts: float,
    tenant: str,
    session: str,
    run_id: str | None,
    tool: str,
    effect_class: str,
    classification_source: str,
    identity: str | None,
    decision: str,
    would_have: str | None,
    rule_ids_json: str,
    mode: str,
    upstream_status: str,
    latency_ms: float,
    is_error: int,
    args_redacted: str | None,
    result_redacted: str | None,
    approver: str | None,
    prev_hash: str,
) -> dict[str, Any]:
    return {
        "seq": seq,
        "ts": ts,
        "tenant": tenant,
        "session": session,
        "run_id": run_id,
        "tool": tool,
        "effect_class": effect_class,
        "classification_source": classification_source,
        "identity": identity,
        "decision": decision,
        "would_have": would_have,
        "rule_ids": rule_ids_json,
        "mode": mode,
        "upstream_status": upstream_status,
        "latency_ms": latency_ms,
        "is_error": is_error,
        "args_redacted": args_redacted,
        "result_redacted": result_redacted,
        "approver": approver,
        "prev_hash": prev_hash,
    }


class AuditSink(Protocol):
    async def record(self, entry: AuditRecord) -> None: ...


class InMemoryAuditSink:
    """Append-only in-memory audit sink for tests."""

    def __init__(self) -> None:
        self.records: list[AuditRecord] = []

    async def record(self, entry: AuditRecord) -> None:
        self.records.append(entry)

    def query_since(self, since_ts: float) -> list[AuditRecord]:
        return [r for r in self.records if r.ts >= since_ts]


class SqliteAuditSink:
    """Hash-chained SQLite-backed append-only audit log with optional file anchoring."""

    def __init__(
        self,
        path: str | Path,
        *,
        anchor_to: str | Path | None = None,
    ) -> None:
        self.path = str(path)
        self.anchor_to = Path(anchor_to) if anchor_to is not None else None
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._head_seq: int | None = None
        self._head_hash: str | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.path,
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        if self.path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit (
                seq INTEGER PRIMARY KEY,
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
            )
            """
        )
        self._conn = conn
        return conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self._head_seq = None
            self._head_hash = None

    async def record(self, entry: AuditRecord) -> None:
        self.record_sync(entry)

    def _write_anchor(self, seq: int, row_hash: str, ts: float) -> None:
        if self.anchor_to is None:
            return
        self.anchor_to.parent.mkdir(parents=True, exist_ok=True)
        payload = canonical_json({"seq": seq, "hash": row_hash, "ts": ts})
        self.anchor_to.write_text(payload + "\n", encoding="utf-8")

    def record_sync(self, entry: AuditRecord) -> AuditRecord:
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                if self._head_seq is None or self._head_hash is None:
                    last = conn.execute(
                        "SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1"
                    ).fetchone()
                    if last is None:
                        self._head_seq = 0
                        self._head_hash = GENESIS_HASH
                    else:
                        self._head_seq = int(last["seq"])
                        self._head_hash = str(last["hash"])
                next_seq = self._head_seq + 1
                prev_hash = self._head_hash

                rule_ids_json = json.dumps(entry.rule_ids, separators=(",", ":"))
                is_err_int = 1 if entry.is_error else 0
                row_for_hash = _row_dict_for_hash(
                    seq=next_seq,
                    ts=float(entry.ts),
                    tenant=entry.tenant,
                    session=entry.session,
                    run_id=entry.run_id,
                    tool=entry.tool,
                    effect_class=entry.effect_class,
                    classification_source=entry.classification_source,
                    identity=entry.identity,
                    decision=entry.decision,
                    would_have=entry.would_have,
                    rule_ids_json=rule_ids_json,
                    mode=entry.mode,
                    upstream_status=entry.upstream_status,
                    latency_ms=float(entry.latency_ms),
                    is_error=is_err_int,
                    args_redacted=entry.args_redacted,
                    result_redacted=entry.result_redacted,
                    approver=entry.approver,
                    prev_hash=prev_hash,
                )
                row_hash = compute_row_hash(row_for_hash, prev_hash)

                conn.execute(
                    """
                    INSERT INTO audit (
                        seq, ts, tenant, session, run_id, tool, effect_class,
                        classification_source, identity, decision, would_have,
                        rule_ids, mode, upstream_status, latency_ms, is_error,
                        args_redacted, result_redacted, approver, prev_hash, hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        next_seq,
                        float(entry.ts),
                        entry.tenant,
                        entry.session,
                        entry.run_id,
                        entry.tool,
                        entry.effect_class,
                        entry.classification_source,
                        entry.identity,
                        entry.decision,
                        entry.would_have,
                        rule_ids_json,
                        entry.mode,
                        entry.upstream_status,
                        float(entry.latency_ms),
                        is_err_int,
                        entry.args_redacted,
                        entry.result_redacted,
                        entry.approver,
                        prev_hash,
                        row_hash,
                    ),
                )
                conn.execute("COMMIT")
                self._head_seq = next_seq
                self._head_hash = row_hash
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            self._write_anchor(next_seq, row_hash, float(entry.ts))
            return AuditRecord(
                seq=next_seq,
                ts=float(entry.ts),
                tenant=entry.tenant,
                session=entry.session,
                run_id=entry.run_id,
                tool=entry.tool,
                effect_class=entry.effect_class,
                classification_source=entry.classification_source,
                identity=entry.identity,
                decision=entry.decision,
                would_have=entry.would_have,
                rule_ids=list(entry.rule_ids),
                mode=entry.mode,
                upstream_status=entry.upstream_status,
                latency_ms=float(entry.latency_ms),
                is_error=entry.is_error,
                args_redacted=entry.args_redacted,
                result_redacted=entry.result_redacted,
                approver=entry.approver,
                prev_hash=prev_hash,
                row_hash=row_hash,
            )

    @staticmethod
    def _row_to_record(r: sqlite3.Row) -> AuditRecord:
        return AuditRecord(
            seq=int(r["seq"]),
            ts=float(r["ts"]),
            tenant=r["tenant"],
            session=r["session"],
            run_id=r["run_id"],
            tool=r["tool"],
            effect_class=r["effect_class"],
            classification_source=r["classification_source"],
            identity=r["identity"],
            decision=r["decision"],
            would_have=r["would_have"],
            rule_ids=json.loads(r["rule_ids"]),
            mode=r["mode"],
            upstream_status=r["upstream_status"],
            latency_ms=float(r["latency_ms"]),
            is_error=bool(r["is_error"]),
            args_redacted=r["args_redacted"],
            result_redacted=r["result_redacted"],
            approver=r["approver"],
            prev_hash=r["prev_hash"],
            row_hash=r["hash"],
        )

    def query_since(self, since_ts: float = 0.0) -> list[AuditRecord]:
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT * FROM audit WHERE ts >= ? ORDER BY seq ASC",
                (since_ts,),
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def tail(self, limit: int = 20) -> list[AuditRecord]:
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT * FROM audit ORDER BY seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._row_to_record(r) for r in reversed(rows)]

    def verify_chain(self, *, anchor_path: str | Path | None = None) -> AuditVerifyResult:
        """Verify sequential numbering, `prev_hash` linkage, every row's SHA-256 hash,
        and optional external anchor file. Names the exact first broken `seq` on failure.
        """
        anchor = Path(anchor_path) if anchor_path is not None else self.anchor_to
        with self._lock:
            conn = self._connect()
            rows = conn.execute("SELECT * FROM audit ORDER BY rowid ASC").fetchall()

        expected_seq = 1
        expected_prev = GENESIS_HASH
        head_seq: int | None = None
        head_hash: str | None = None

        for r in rows:
            seq = int(r["seq"])
            if seq != expected_seq:
                return AuditVerifyResult(
                    valid=False,
                    rows_checked=expected_seq - 1,
                    head_seq=head_seq,
                    head_hash=head_hash,
                    first_broken_seq=expected_seq,
                    reason=(
                        f"Sequence gap or reorder at seq {expected_seq} "
                        f"(found seq {seq})"
                    ),
                )
            if str(r["prev_hash"]) != expected_prev:
                return AuditVerifyResult(
                    valid=False,
                    rows_checked=seq - 1,
                    head_seq=head_seq,
                    head_hash=head_hash,
                    first_broken_seq=seq,
                    reason=f"prev_hash mismatch at seq {seq}",
                )

            row_for_hash = _row_dict_for_hash(
                seq=seq,
                ts=float(r["ts"]),
                tenant=r["tenant"],
                session=r["session"],
                run_id=r["run_id"],
                tool=r["tool"],
                effect_class=r["effect_class"],
                classification_source=r["classification_source"],
                identity=r["identity"],
                decision=r["decision"],
                would_have=r["would_have"],
                rule_ids_json=str(r["rule_ids"]),
                mode=r["mode"],
                upstream_status=r["upstream_status"],
                latency_ms=float(r["latency_ms"]),
                is_error=int(r["is_error"]),
                args_redacted=r["args_redacted"],
                result_redacted=r["result_redacted"],
                approver=r["approver"],
                prev_hash=str(r["prev_hash"]),
            )
            recomputed = compute_row_hash(row_for_hash, expected_prev)
            if recomputed != str(r["hash"]):
                return AuditVerifyResult(
                    valid=False,
                    rows_checked=seq - 1,
                    head_seq=head_seq,
                    head_hash=head_hash,
                    first_broken_seq=seq,
                    reason=f"Hash mismatch at seq {seq} (row content tampered)",
                )

            expected_prev = recomputed
            head_seq = seq
            head_hash = recomputed
            expected_seq += 1

        if anchor is not None and anchor.exists():
            anchor_data = json.loads(anchor.read_text(encoding="utf-8"))
            a_seq = int(anchor_data["seq"])
            a_hash = str(anchor_data["hash"])
            if head_seq is None or head_seq < a_seq:
                return AuditVerifyResult(
                    valid=False,
                    rows_checked=len(rows),
                    head_seq=head_seq,
                    head_hash=head_hash,
                    first_broken_seq=(head_seq or 0) + 1,
                    reason=(
                        f"Audit log truncated below anchor (head seq={head_seq}, "
                        f"anchor seq={a_seq})"
                    ),
                )
            # Verify the anchored seq matches the anchored hash
            with self._lock:
                anchored_row = self._connect().execute(
                    "SELECT hash FROM audit WHERE seq = ?", (a_seq,)
                ).fetchone()
            if anchored_row is None or str(anchored_row["hash"]) != a_hash:
                return AuditVerifyResult(
                    valid=False,
                    rows_checked=len(rows),
                    head_seq=head_seq,
                    head_hash=head_hash,
                    first_broken_seq=a_seq,
                    reason=f"Anchor hash mismatch at seq {a_seq} (table rewritten)",
                )

        return AuditVerifyResult(
            valid=True,
            rows_checked=len(rows),
            head_seq=head_seq,
            head_hash=head_hash,
        )


def export_records(records: list[AuditRecord], fmt: str) -> str:
    """Serialize audit records to JSONL or CSV."""
    if fmt == "jsonl":
        return "\n".join(json.dumps(r.to_export_dict(), sort_keys=True) for r in records) + (
            "\n" if records else ""
        )
    if fmt == "csv":
        fieldnames = [
            "seq",
            "ts",
            "tenant",
            "session",
            "run_id",
            "tool",
            "effect_class",
            "classification_source",
            "identity",
            "decision",
            "would_have",
            "rule_ids",
            "mode",
            "upstream_status",
            "latency_ms",
            "is_error",
            "args_redacted",
            "result_redacted",
            "approver",
            "prev_hash",
            "hash",
        ]
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        for r in records:
            d = r.to_export_dict()
            d["rule_ids"] = json.dumps(d["rule_ids"])
            writer.writerow(d)
        return buf.getvalue()
    raise ValueError(f"Unsupported export format: {fmt!r}")
