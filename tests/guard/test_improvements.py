"""Tests for receipt sig_alg/key_id metadata, reconcile pagination, and lock wait."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

from mcp import Client, types

from ablate.guard.config import (
    EffectClass,
    GuardConfig,
    GuardMode,
    IdentityConfig,
    IdentityScope,
    ReconcileConfig,
    ToolConfig,
)
from ablate.guard.proxy import GuardProxy
from ablate.guard.receipts import ReceiptStore, build_receipt
from ablate.guard.reconcile import ReconcileOutcome, reconcile_effect
from ablate.guard.store.base import EffectRecord, EffectState
from ablate.guard.upstream import UpstreamConnection, UpstreamManager
from ablate.world.billing import BillingWorld
from ablate.world.billing.server import build_billing_mcp_server


def test_receipt_sig_alg_key_id_and_migration(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.delenv("ABLATE_RECEIPT_SECRET", raising=False)
    monkeypatch.delenv("ABLATE_RECEIPT_KEY_ID", raising=False)

    # Unkeyed receipt records UNKEYED_SHA256_CHECKSUM and still verifies even when secret set later.
    r_unkeyed = build_receipt(
        ts=1000.0,
        tenant="t1",
        session="s1",
        run_id=None,
        tool="create_refund",
        effect_class="IRREVERSIBLE",
        effect_identity="id_1",
        resource_key="pi_1",
        args_hash="abc",
        state_before=None,
        state_after="COMMITTED",
        decision="EXECUTED",
    )
    assert r_unkeyed.sig_alg == "UNKEYED_SHA256_CHECKSUM"
    assert r_unkeyed.key_id is None
    assert r_unkeyed.verify(signing_key="later-secret") is True

    # Keyed receipt records HMAC_SHA256_AUTHENTICATED and key_id.
    r_keyed = build_receipt(
        ts=1001.0,
        tenant="t1",
        session="s1",
        run_id=None,
        tool="create_refund",
        effect_class="IRREVERSIBLE",
        effect_identity="id_2",
        resource_key="pi_2",
        args_hash="def",
        state_before=None,
        state_after="COMMITTED",
        decision="EXECUTED",
        signing_key="secret-k1",
        key_id="k1",
    )
    assert r_keyed.sig_alg == "HMAC_SHA256_AUTHENTICATED"
    assert r_keyed.key_id == "k1"
    assert r_keyed.verify(signing_key="secret-k1") is True
    assert r_keyed.verify(signing_key="wrong-key") is False

    # Backwards-compatible migration on a legacy DB without sig_alg/key_id columns.
    db = tmp_path / "legacy_receipts.db"
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE execution_receipts (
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
        )
        """
    )
    conn.commit()
    conn.close()

    store = ReceiptStore(db)
    store.append(r_unkeyed)
    store.append(r_keyed)
    loaded = store.get(r_keyed.receipt_id)
    assert loaded is not None
    assert loaded.sig_alg == "HMAC_SHA256_AUTHENTICATED"
    assert loaded.key_id == "k1"
    store.close()


async def test_reconcile_follows_bounded_pagination() -> None:
    record = EffectRecord(
        identity="id_pag",
        tool="create_refund",
        scope_key="t1",
        state=EffectState.AMBIGUOUS,
        attempt=1,
        args_canonical="{}",
        args_hash="h",
        result_json=None,
        error="timeout",
        created_at=100.0,
        updated_at=100.0,
        expires_at=9999.0,
    )
    cfg = ReconcileConfig(
        tool="list_refunds",
        args_map={"payment_intent": "$.args.payment_intent"},
        list_path="data",
        match_fields={"amount": "$.args.amount"},
        normalize={"amount": "decimal_2"},
        created_after_field="created_at",
        allow_auto_retry_on_absence=False,
        cursor_param="cursor",
        max_pages=3,
    )
    calls: list[dict[str, Any]] = []

    async def fake_read(_tool: str, args: dict[str, Any]) -> types.CallToolResult:
        calls.append(dict(args))
        if "cursor" not in args:
            payload = {
                "data": [{"id": "re_old", "amount": "5.00", "created_at": 101.0}],
                "has_more": True,
                "next_cursor": "c2",
            }
        else:
            payload = {
                "data": [{"id": "re_match", "amount": "15.00", "created_at": 102.0}],
                "has_more": False,
                "next_cursor": None,
            }
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(payload))],
            is_error=False,
        )

    res = await reconcile_effect(
        record, {"payment_intent": "pi_1", "amount": "15.00"}, cfg, fake_read
    )
    assert res.outcome == ReconcileOutcome.COMMITTED
    assert res.matched_record is not None and res.matched_record["id"] == "re_match"
    assert len(calls) == 2
    assert calls[1]["cursor"] == "c2"


async def test_sentinel_resource_lock_wait_allows_serialized_partial_refund() -> None:
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=7))
    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        tenant="acme_corp",
        inflight_wait_seconds=5.0,
        sentinel_resource_lock=True,
        sentinel_resource_lock_wait_seconds=1.5,
        tools={
            "create_refund": ToolConfig(
                effect=EffectClass.IRREVERSIBLE,
                identity=IdentityConfig(
                    keys=["payment_intent", "amount"],
                    resource_keys=["payment_intent"],
                    normalize={"amount": "decimal_2"},
                    scope=IdentityScope.TENANT,
                    window="24h",
                ),
            )
        },
    )
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams)

    async with Client(proxy.server) as client:
        r1, r2 = await asyncio.gather(
            client.call_tool("create_refund", {"payment_intent": "pi_0001", "amount": "10.00"}),
            client.call_tool("create_refund", {"payment_intent": "pi_0001", "amount": "12.00"}),
        )
    assert r1.is_error is False
    assert r2.is_error is False
    assert len(world.list_refunds("pi_0001")["data"]) == 2
