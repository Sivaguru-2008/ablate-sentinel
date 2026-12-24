"""M3 unit and property tests for canonical JSON, normalisers, and effect identity."""

from __future__ import annotations

import unicodedata
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from ablate.guard.canonical import canonical_json, normalize_field, parse_duration
from ablate.guard.config import GuardConfig, IdentityConfig, IdentityScope, ToolConfig
from ablate.guard.identity import CallContext, compute_effect_identity


def test_parse_duration_variants() -> None:
    assert parse_duration("500ms") == pytest.approx(0.5)
    assert parse_duration("30s") == pytest.approx(30.0)
    assert parse_duration("10m") == pytest.approx(600.0)
    assert parse_duration("24h") == pytest.approx(86400.0)
    assert parse_duration("7d") == pytest.approx(604800.0)
    assert parse_duration(15) == pytest.approx(15.0)
    with pytest.raises(ValueError):
        parse_duration("0s")
    with pytest.raises(ValueError):
        parse_duration("invalid")


def test_normalize_field_all_normalisers() -> None:
    assert normalize_field(100, "decimal_2") == "100.00"
    assert normalize_field(100.0, "decimal_2") == "100.00"
    assert normalize_field(" 100.000 ", "decimal_2") == "100.00"
    assert normalize_field(Decimal("100.005"), "decimal_2") == "100.01"
    assert normalize_field(-0.0, "decimal_2") == "0.00"

    assert normalize_field("100.00", "decimal") == "100"
    assert normalize_field("100.50", "decimal") == "100.5"
    assert normalize_field("42.0", "int") == 42
    assert normalize_field("  USD  ", "iso_currency") == "usd"
    assert normalize_field("  HeLLo ", "lower") == "hello"
    assert normalize_field("  HeLLo ", "upper") == "HELLO"
    assert normalize_field("  spaced  ", "trim") == "spaced"

    with pytest.raises(ValueError):
        normalize_field("not-a-num", "decimal_2")
    with pytest.raises(ValueError):
        normalize_field(True, "decimal_2")
    with pytest.raises(ValueError):
        normalize_field("12.5", "int")
    with pytest.raises(ValueError):
        normalize_field("x", "no_such_normalizer")


def test_canonical_json_nfc_trim_nulls_and_numbers() -> None:
    nfd = unicodedata.normalize("NFD", "café")
    nfc = unicodedata.normalize("NFC", "café")
    assert nfd != nfc
    a = {"b": 100, "a": f"  {nfd}  ", "c": None}
    b = {"a": nfc, "b": 100.0}
    assert canonical_json(a) == canonical_json(b)
    assert '"c"' not in canonical_json(a)


def test_effect_identity_scopes_and_default_free_text_exclusion() -> None:
    cfg = GuardConfig(
        tools={
            "create_refund": ToolConfig(
                identity=IdentityConfig(
                    keys=["payment_intent", "amount"],
                    normalize={"amount": "decimal_2"},
                    scope=IdentityScope.TENANT,
                    window="24h",
                )
            ),
            "create_credit": ToolConfig(
                identity=IdentityConfig(
                    scope=IdentityScope.RUN,
                    window="1h",
                )
            ),
        }
    )

    # Tenant scope: same identity across different sessions and rephrased reason
    id1 = compute_effect_identity(
        "create_refund",
        {"payment_intent": "pi_0001", "amount": 100, "reason": "duplicate charge"},
        CallContext(tenant="acme", session_id="sess_1"),
        cfg,
    )
    id2 = compute_effect_identity(
        "create_refund",
        {"amount": "100.00", "payment_intent": "pi_0001", "reason": "customer asked twice"},
        CallContext(tenant="acme", session_id="sess_2"),
        cfg,
    )
    assert id1.identity == id2.identity
    assert id1.args_canonical == id2.args_canonical

    # Different tenant -> different identity
    id3 = compute_effect_identity(
        "create_refund",
        {"payment_intent": "pi_0001", "amount": "100.00"},
        CallContext(tenant="other", session_id="sess_1"),
        cfg,
    )
    assert id3.identity != id1.identity

    # Default (no keys) excludes free-text `memo`, `reason`, `description`
    c1 = compute_effect_identity(
        "create_credit",
        {"customer": "cus_0001", "amount": 25, "memo": "sorry"},
        CallContext(tenant="acme", session_id="s1", run_id="run_42"),
        cfg,
    )
    c2 = compute_effect_identity(
        "create_credit",
        {"customer": "cus_0001", "amount": 25.0, "memo": "apology credit"},
        CallContext(tenant="acme", session_id="s2", run_id="run_42"),
        cfg,
    )
    assert c1.identity == c2.identity

    # Default tool (no ToolConfig) uses session scope
    d1 = compute_effect_identity(
        "create_invoice_item",
        {"customer": "cus_0001", "amount": 10, "description": "first"},
        CallContext(tenant="acme", session_id="s1"),
        cfg,
    )
    d2 = compute_effect_identity(
        "create_invoice_item",
        {"customer": "cus_0001", "amount": 10.0, "description": "second"},
        CallContext(tenant="acme", session_id="s1"),
        cfg,
    )
    d3 = compute_effect_identity(
        "create_invoice_item",
        {"customer": "cus_0001", "amount": 10, "description": "first"},
        CallContext(tenant="acme", session_id="s2"),
        cfg,
    )
    assert d1.identity == d2.identity
    assert d1.identity != d3.identity


@settings(max_examples=100, deadline=None)
@given(
    dollars=st.integers(min_value=1, max_value=99999),
    cents=st.integers(min_value=0, max_value=99),
    reason1=st.text(max_size=40),
    reason2=st.text(max_size=40),
)
def test_property_identity_stable_under_reordering_and_number_formatting(
    dollars: int, cents: int, reason1: str, reason2: str
) -> None:
    cfg = GuardConfig(
        tools={
            "create_refund": ToolConfig(
                identity=IdentityConfig(
                    keys=["payment_intent", "amount"],
                    normalize={"amount": "decimal_2"},
                    scope=IdentityScope.TENANT,
                    window="24h",
                )
            )
        }
    )
    dec_amt = Decimal(f"{dollars}.{cents:02d}")
    ctx = CallContext(tenant="t1", session_id="s1")

    variants = [
        {"payment_intent": "pi_0001", "amount": str(dec_amt), "reason": reason1},
        {"amount": float(dec_amt), "payment_intent": " pi_0001 ", "reason": reason2},
        {"reason": None, "amount": f"  {dec_amt}0 ", "payment_intent": "pi_0001"},
    ]
    if cents == 0:
        variants.append({"payment_intent": "pi_0001", "amount": dollars, "reason": reason1})

    ids = {compute_effect_identity("create_refund", v, ctx, cfg).identity for v in variants}
    assert len(ids) == 1
