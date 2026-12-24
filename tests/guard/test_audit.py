"""M6 exit tests: acceptance check 8, tamper-detection property test (mutation,
deletion, reorder), anchor rewrite detection, redaction, and audit CLI commands.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from pathlib import Path

from click.testing import CliRunner
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp import Client

from ablate.cli import main
from ablate.guard.audit import AuditRecord, SqliteAuditSink
from ablate.guard.config import (
    EffectClass,
    GuardConfig,
    GuardMode,
    PolicyRuleConfig,
    PolicyRuleType,
    StoreConfig,
    ToolConfig,
)
from ablate.guard.proxy import GuardProxy
from ablate.guard.redact import redact_payload
from ablate.guard.upstream import UpstreamConnection, UpstreamManager
from ablate.world.billing import BillingWorld
from ablate.world.billing.server import build_billing_mcp_server


def _seed_chain(db_path: Path, n: int, *, anchor_path: Path | None = None) -> SqliteAuditSink:
    sink = SqliteAuditSink(db_path, anchor_to=anchor_path)
    for i in range(1, n + 1):
        sink.record_sync(
            AuditRecord(
                ts=1_700_000_000.0 + i,
                tool="create_refund" if i % 2 == 0 else "retrieve_payment_intent",
                effect_class="IRREVERSIBLE" if i % 2 == 0 else "READ",
                classification_source="config",
                decision="COMMITTED" if i % 2 == 0 else "FORWARDED",
                mode="enforce",
                upstream_status="ok",
                latency_ms=1.25 + i * 0.1,
                is_error=False,
                identity=f"id_{i}" if i % 2 == 0 else None,
                rule_ids=[] if i % 3 else ["refund_max_200"],
                would_have=None,
                tenant="acme",
                session="sess_1",
                run_id=f"run_{i}",
                args_redacted=json.dumps({"amount": f"{i}.00"}),
                result_redacted=json.dumps({"ok": True}),
            )
        )
    return sink


async def test_acceptance_check_8_audit_verify_passes_and_detects_tamper(
    tmp_path: Path,
) -> None:
    """Acceptance check 8: `ablate guard audit verify` passes on real proxy run;
    editing any row makes it fail and name the first broken row.
    """
    db_path = tmp_path / "audit.db"
    anchor_path = tmp_path / "audit.anchor"
    billing_server, _world = build_billing_mcp_server(BillingWorld(seed=42))
    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        store=StoreConfig(backend="sqlite", sqlite_path=str(db_path)),
        audit_anchor_to=str(anchor_path),
        tools={"create_refund": ToolConfig(effect=EffectClass.IRREVERSIBLE)},
        policies=[
            PolicyRuleConfig(
                id="cap_100",
                type=PolicyRuleType.MAX_AMOUNT,
                tools=["create_refund"],
                limit=100.0,
            )
        ],
    )
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams)

    async with Client(proxy.server) as client:
        await client.call_tool("retrieve_payment_intent", {"payment_intent": "pi_0001"})
        await client.call_tool(
            "create_refund", {"payment_intent": "pi_0001", "amount": "10.00"}
        )
        await client.call_tool(
            "create_refund", {"payment_intent": "pi_0002", "amount": "250.00"}
        )

    runner = CliRunner()
    ok_res = runner.invoke(
        main, ["guard", "audit", "verify", "--db", str(db_path), "--anchor", str(anchor_path)]
    )
    assert ok_res.exit_code == 0, ok_res.output
    assert "OK: 3 audit row(s) verified" in ok_res.output

    # Tamper with row 2 directly in SQLite
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE audit SET decision = 'ALLOW_HACKED' WHERE seq = 2")
    conn.commit()
    conn.close()

    bad_res = runner.invoke(
        main, ["guard", "audit", "verify", "--db", str(db_path), "--anchor", str(anchor_path)]
    )
    assert bad_res.exit_code == 1
    assert "seq 2" in bad_res.output


_MUTABLE_COLUMNS = [
    ("ts", 9999999.0),
    ("tenant", "evil"),
    ("session", "hijacked"),
    ("tool", "other_tool"),
    ("effect_class", "TAMPERED_CLASS"),
    ("decision", "TAMPERED"),
    ("mode", "shadow"),
    ("upstream_status", "fake"),
    ("latency_ms", 0.0),
    ("is_error", 1),
    ("args_redacted", '{"amount":"0.01"}'),
    ("result_redacted", '{"ok":false}'),
    ("approver", "fake_admin"),
]


@settings(max_examples=40, deadline=None)
@given(
    n=st.integers(min_value=3, max_value=10),
    tamper_kind=st.sampled_from(["mutate", "delete", "reorder"]),
    target_frac=st.floats(min_value=0.0, max_value=0.999),
    col_idx=st.integers(min_value=0, max_value=len(_MUTABLE_COLUMNS) - 1),
)
def test_property_any_mutation_deletion_or_reorder_detected(
    tmp_path_factory: object,
    n: int,
    tamper_kind: str,
    target_frac: float,
    col_idx: int,
) -> None:
    tmp_dir: Path = tmp_path_factory.mktemp("audit_prop")  # type: ignore[attr-defined]
    db_path = tmp_dir / "audit.db"
    anchor_path = tmp_dir / "anchor.json"
    sink = _seed_chain(db_path, n, anchor_path=anchor_path)
    assert sink.verify_chain().valid is True
    sink.close()

    target_seq = int(target_frac * n) + 1
    conn = sqlite3.connect(db_path)

    if tamper_kind == "mutate":
        col, val = _MUTABLE_COLUMNS[col_idx]
        conn.execute(f"UPDATE audit SET {col} = ? WHERE seq = ?", (val, target_seq))
        expected_broken = target_seq
    elif tamper_kind == "delete":
        conn.execute("DELETE FROM audit WHERE seq = ?", (target_seq,))
        expected_broken = target_seq
    else:
        # Swap two adjacent rows (seq a and b)
        a = min(target_seq, n - 1)
        b = a + 1
        row_a = conn.execute("SELECT * FROM audit WHERE seq = ?", (a,)).fetchone()
        row_b = conn.execute("SELECT * FROM audit WHERE seq = ?", (b,)).fetchone()
        assert row_a is not None and row_b is not None
        # Swap their payloads while keeping primary keys a and b
        cols = [d[0] for d in conn.execute("SELECT * FROM audit LIMIT 0").description]
        non_pk_cols = [c for c in cols if c != "seq"]
        set_clause = ", ".join(f"{c} = ?" for c in non_pk_cols)
        vals_a = [row_a[cols.index(c)] for c in non_pk_cols]
        vals_b = [row_b[cols.index(c)] for c in non_pk_cols]
        conn.execute(f"UPDATE audit SET {set_clause} WHERE seq = ?", (*vals_b, a))
        conn.execute(f"UPDATE audit SET {set_clause} WHERE seq = ?", (*vals_a, b))
        expected_broken = a

    conn.commit()
    conn.close()

    verifier = SqliteAuditSink(db_path, anchor_to=anchor_path)
    res = verifier.verify_chain()
    verifier.close()

    assert res.valid is False
    assert res.first_broken_seq == expected_broken


def test_anchor_detects_full_table_rewrite(tmp_path: Path) -> None:
    db_path = tmp_path / "audit.db"
    anchor_path = tmp_path / "audit.anchor"
    sink = _seed_chain(db_path, 5, anchor_path=anchor_path)
    assert sink.verify_chain().valid is True
    sink.close()

    # Attacker wipes the audit table and writes a brand-new internally valid chain of 5 rows
    db_path.unlink()
    rewritten = SqliteAuditSink(db_path)
    for i in range(1, 6):
        rewritten.record_sync(
            AuditRecord(
                ts=1_800_000_000.0 + i,
                tool="innocent_read",
                effect_class="READ",
                classification_source="config",
                decision="FORWARDED",
                mode="enforce",
                upstream_status="ok",
                latency_ms=0.5,
                is_error=False,
            )
        )
    # Without anchor, chain looks internally consistent; WITH anchor, rewrite is caught!
    assert rewritten.verify_chain().valid is True
    anchored_res = rewritten.verify_chain(anchor_path=anchor_path)
    assert anchored_res.valid is False
    assert anchored_res.first_broken_seq == 5
    assert "Anchor hash mismatch" in (anchored_res.reason or "")
    rewritten.close()


def test_redaction_configured_paths_and_default_patterns() -> None:
    payload = {
        "customer_email": "jane.doe@example.com",
        "card_number": "4111 1111 1111 1111",
        "note": "Contact user@corp.io or card 4242-4242-4242-4242",
        "nested": {"ssn": "123-45-6789", "ok": "visible"},
        "amount": "50.00",
    }
    redacted = redact_payload(payload, redact_paths=["nested.ssn"])
    assert redacted["customer_email"].startswith("[redacted:sha256:")
    assert redacted["card_number"].startswith("[redacted:sha256:")
    assert redacted["nested"]["ssn"].startswith("[redacted:sha256:")
    assert redacted["nested"]["ok"] == "visible"
    assert redacted["amount"] == "50.00"
    assert "jane.doe@example.com" not in json.dumps(redacted)
    assert "4111" not in json.dumps(redacted)
    assert "123-45-6789" not in json.dumps(redacted)


def test_audit_export_jsonl_csv_and_tail_cli(tmp_path: Path) -> None:
    db_path = tmp_path / "audit.db"
    sink = _seed_chain(db_path, 4)
    sink.close()

    runner = CliRunner()

    # JSONL export
    r_jsonl = runner.invoke(
        main, ["guard", "audit", "export", "--format", "jsonl", "--db", str(db_path)]
    )
    assert r_jsonl.exit_code == 0, r_jsonl.output
    lines = [json.loads(line) for line in r_jsonl.output.strip().splitlines()]
    assert len(lines) == 4
    assert [row["seq"] for row in lines] == [1, 2, 3, 4]
    assert all(len(row["hash"]) == 64 for row in lines)

    # CSV export
    r_csv = runner.invoke(
        main, ["guard", "audit", "export", "--format", "csv", "--db", str(db_path)]
    )
    assert r_csv.exit_code == 0, r_csv.output
    reader = list(csv.DictReader(io.StringIO(r_csv.output)))
    assert len(reader) == 4
    assert reader[0]["seq"] == "1"

    # Tail
    r_tail = runner.invoke(
        main, ["guard", "audit", "tail", "--limit", "2", "--db", str(db_path)]
    )
    assert r_tail.exit_code == 0, r_tail.output
    tail_lines = r_tail.output.strip().splitlines()
    assert len(tail_lines) == 2
    assert tail_lines[0].startswith("#3 |")
    assert tail_lines[1].startswith("#4 |")
