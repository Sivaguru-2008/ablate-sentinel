"""Tamper-evident, verifiable execution receipts for Ablate Sentinel.

Every non-READ execution decision produces a deterministic `ExecutionReceipt`
cryptographically binding the caller scope, effect identity, resource lock key,
argument hash, state transition, authoritative upstream evidence hash, and
audit log anchor into a single SHA-256 `receipt_hash` (optionally HMAC-signed
when `ABLATE_RECEIPT_SECRET` is configured).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def compute_evidence_hash(evidence: Any) -> str:
    """Compute a deterministic SHA-256 digest of upstream reconciliation evidence."""
    payload = json.dumps(
        evidence, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_receipt_hash(
    fields: dict[str, Any], *, signing_key: str | None = None
) -> str:
    """Compute SHA-256 (or HMAC-SHA256 when key is provided) over receipt fields."""
    canonical = json.dumps(
        fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    if signing_key:
        return hmac.new(
            signing_key.encode("utf-8"), canonical, hashlib.sha256
        ).hexdigest()
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class ExecutionReceipt:
    receipt_id: str
    ts: float
    tenant: str
    session: str
    run_id: str | None
    tool: str
    effect_class: str
    effect_identity: str
    resource_key: str | None
    args_hash: str
    state_before: str | None
    state_after: str
    decision: str
    rule_ids: tuple[str, ...] = field(default_factory=tuple)
    approver: str | None = None
    evidence_hash: str | None = None
    evidence_summary: str | None = None
    audit_seq: int | None = None
    audit_hash: str | None = None
    receipt_hash: str = ""
    sig_alg: str = "UNKEYED_SHA256_CHECKSUM"
    key_id: str | None = None

    def hash_payload(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "ts": self.ts,
            "tenant": self.tenant,
            "session": self.session,
            "run_id": self.run_id,
            "tool": self.tool,
            "effect_class": self.effect_class,
            "effect_identity": self.effect_identity,
            "resource_key": self.resource_key,
            "args_hash": self.args_hash,
            "state_before": self.state_before,
            "state_after": self.state_after,
            "decision": self.decision,
            "rule_ids": list(self.rule_ids),
            "approver": self.approver,
            "evidence_hash": self.evidence_hash,
            "evidence_summary": self.evidence_summary,
            "audit_seq": self.audit_seq,
            "audit_hash": self.audit_hash,
        }

    def verify(self, *, signing_key: str | None = None) -> bool:
        key = signing_key if signing_key is not None else os.environ.get("ABLATE_RECEIPT_SECRET")
        if self.sig_alg == "UNKEYED_SHA256_CHECKSUM":
            expected = compute_receipt_hash(self.hash_payload(), signing_key=None)
        else:
            expected = compute_receipt_hash(self.hash_payload(), signing_key=key or None)
        return hmac.compare_digest(self.receipt_hash, expected)

    def to_dict(self) -> dict[str, Any]:
        data = self.hash_payload()
        data["receipt_hash"] = self.receipt_hash
        data["sig_alg"] = self.sig_alg
        data["key_id"] = self.key_id
        return data


def build_receipt(
    *,
    ts: float,
    tenant: str,
    session: str,
    run_id: str | None,
    tool: str,
    effect_class: str,
    effect_identity: str,
    resource_key: str | None,
    args_hash: str,
    state_before: str | None,
    state_after: str,
    decision: str,
    rule_ids: tuple[str, ...] | list[str] = (),
    approver: str | None = None,
    evidence_hash: str | None = None,
    evidence_summary: str | None = None,
    audit_seq: int | None = None,
    audit_hash: str | None = None,
    signing_key: str | None = None,
    key_id: str | None = None,
) -> ExecutionReceipt:
    """Create a sealed `ExecutionReceipt` with a verifiable digest."""
    receipt_id = f"rcpt_{uuid.uuid4().hex[:16]}"
    key = signing_key if signing_key is not None else os.environ.get("ABLATE_RECEIPT_SECRET")
    sig_alg = "HMAC_SHA256_AUTHENTICATED" if key else "UNKEYED_SHA256_CHECKSUM"
    resolved_key_id = (
        key_id if key_id is not None else (os.environ.get("ABLATE_RECEIPT_KEY_ID") if key else None)
    )
    draft = ExecutionReceipt(
        receipt_id=receipt_id,
        ts=ts,
        tenant=tenant,
        session=session,
        run_id=run_id,
        tool=tool,
        effect_class=effect_class,
        effect_identity=effect_identity,
        resource_key=resource_key,
        args_hash=args_hash,
        state_before=state_before,
        state_after=state_after,
        decision=decision,
        rule_ids=tuple(rule_ids),
        approver=approver,
        evidence_hash=evidence_hash,
        evidence_summary=evidence_summary,
        audit_seq=audit_seq,
        audit_hash=audit_hash,
        sig_alg=sig_alg,
        key_id=resolved_key_id,
    )
    digest = compute_receipt_hash(draft.hash_payload(), signing_key=key or None)
    return ExecutionReceipt(**{**draft.__dict__, "receipt_hash": digest})


class ReceiptStore:
    """Thread-safe SQLite-backed store for `ExecutionReceipt` records."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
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
                receipt_hash TEXT NOT NULL,
                sig_alg TEXT NOT NULL DEFAULT 'UNKEYED_SHA256_CHECKSUM',
                key_id TEXT
            )
            """
        )
        # Backwards-compatible migration for pre-existing receipt databases.
        existing_cols = {
            str(r["name"]) for r in conn.execute("PRAGMA table_info(execution_receipts)").fetchall()
        }
        if "sig_alg" not in existing_cols:
            conn.execute(
                "ALTER TABLE execution_receipts "
                "ADD COLUMN sig_alg TEXT NOT NULL DEFAULT 'UNKEYED_SHA256_CHECKSUM'"
            )
        if "key_id" not in existing_cols:
            conn.execute("ALTER TABLE execution_receipts ADD COLUMN key_id TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_receipts_identity"
            " ON execution_receipts (effect_identity)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_receipts_tenant_ts"
            " ON execution_receipts (tenant, ts DESC)"
        )
        self._conn = conn
        return conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def append(self, receipt: ExecutionReceipt) -> None:
        with self._lock:
            conn = self._connect()
            conn.execute(
                """
                INSERT OR REPLACE INTO execution_receipts (
                    receipt_id, ts, tenant, session, run_id, tool, effect_class,
                    effect_identity, resource_key, args_hash, state_before, state_after,
                    decision, rule_ids, approver, evidence_hash, evidence_summary,
                    audit_seq, audit_hash, receipt_hash, sig_alg, key_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.ts,
                    receipt.tenant,
                    receipt.session,
                    receipt.run_id,
                    receipt.tool,
                    receipt.effect_class,
                    receipt.effect_identity,
                    receipt.resource_key,
                    receipt.args_hash,
                    receipt.state_before,
                    receipt.state_after,
                    receipt.decision,
                    json.dumps(list(receipt.rule_ids)),
                    receipt.approver,
                    receipt.evidence_hash,
                    receipt.evidence_summary,
                    receipt.audit_seq,
                    receipt.audit_hash,
                    receipt.receipt_hash,
                    receipt.sig_alg,
                    receipt.key_id,
                ),
            )

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> ExecutionReceipt:
        return ExecutionReceipt(
            receipt_id=str(row["receipt_id"]),
            ts=float(row["ts"]),
            tenant=str(row["tenant"]),
            session=str(row["session"]),
            run_id=str(row["run_id"]) if row["run_id"] is not None else None,
            tool=str(row["tool"]),
            effect_class=str(row["effect_class"]),
            effect_identity=str(row["effect_identity"]),
            resource_key=str(row["resource_key"]) if row["resource_key"] is not None else None,
            args_hash=str(row["args_hash"]),
            state_before=str(row["state_before"]) if row["state_before"] is not None else None,
            state_after=str(row["state_after"]),
            decision=str(row["decision"]),
            rule_ids=tuple(json.loads(str(row["rule_ids"]))),
            approver=str(row["approver"]) if row["approver"] is not None else None,
            evidence_hash=str(row["evidence_hash"]) if row["evidence_hash"] is not None else None,
            evidence_summary=(
                str(row["evidence_summary"]) if row["evidence_summary"] is not None else None
            ),
            audit_seq=int(row["audit_seq"]) if row["audit_seq"] is not None else None,
            audit_hash=str(row["audit_hash"]) if row["audit_hash"] is not None else None,
            receipt_hash=str(row["receipt_hash"]),
            sig_alg=(
                str(row["sig_alg"]) if row["sig_alg"] is not None else "UNKEYED_SHA256_CHECKSUM"
            ),
            key_id=str(row["key_id"]) if row["key_id"] is not None else None,
        )

    def list_receipts(
        self, *, tenant: str | None = None, limit: int = 100
    ) -> list[ExecutionReceipt]:
        with self._lock:
            conn = self._connect()
            if tenant is not None:
                rows = conn.execute(
                    "SELECT * FROM execution_receipts WHERE tenant = ? ORDER BY ts DESC LIMIT ?",
                    (tenant, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM execution_receipts ORDER BY ts DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_receipt(r) for r in rows]

    def get(self, receipt_id: str) -> ExecutionReceipt | None:
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT * FROM execution_receipts WHERE receipt_id = ?", (receipt_id,)
            ).fetchone()
            return self._row_to_receipt(row) if row is not None else None

    def verify_all(
        self, *, tenant: str | None = None, signing_key: str | None = None
    ) -> dict[str, Any]:
        key = signing_key if signing_key is not None else os.environ.get("ABLATE_RECEIPT_SECRET")
        integrity_mode = "HMAC_SHA256_AUTHENTICATED" if key else "UNKEYED_SHA256_CHECKSUM"
        receipts = self.list_receipts(tenant=tenant, limit=10000)
        invalid: list[str] = []
        for r in receipts:
            if not r.verify(signing_key=key):
                invalid.append(r.receipt_id)
        return {
            "valid": len(invalid) == 0,
            "checked": len(receipts),
            "invalid_ids": invalid,
            "integrity_mode": integrity_mode,
            "authenticated": bool(key),
        }
