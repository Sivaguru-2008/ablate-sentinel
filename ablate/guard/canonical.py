"""Canonical JSON serialization, field normalisers, and duration parsing.

All functions in this module are pure and deterministic so effect identities
are stable across key reordering, whitespace/Unicode variations, and numeric
formatting differences (e.g. `100` vs `100.0` vs `"100.00"`).
"""

from __future__ import annotations

import json
import re
import unicodedata
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

TWO_PLACES = Decimal("0.01")

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)\s*$", re.IGNORECASE)
_DURATION_MULTIPLIERS = {
    "ms": 0.001,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
}


def parse_duration(spec: str | int | float) -> float:
    """Parse a duration string like `'10m'`, `'24h'`, `'30s'`, `'7d'` into seconds."""
    if isinstance(spec, (int, float)) and not isinstance(spec, bool):
        if spec <= 0:
            raise ValueError(f"Duration must be > 0, got {spec}")
        return float(spec)
    if not isinstance(spec, str):
        raise ValueError(f"Invalid duration: {spec!r}")
    match = _DURATION_RE.match(spec)
    if not match:
        raise ValueError(
            f"Invalid duration {spec!r}; expected e.g. '500ms', '30s', '10m', '24h', '7d'"
        )
    value = float(match.group(1))
    unit = match.group(2).lower()
    if value <= 0:
        raise ValueError(f"Duration must be > 0, got {spec!r}")
    return value * _DURATION_MULTIPLIERS[unit]


def _parse_decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Cannot normalize {value!r} as decimal")
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Cannot normalize {value!r} as decimal") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite decimal: {value!r}")
    return dec


def _format_plain_decimal(dec: Decimal) -> str:
    """Format a Decimal without scientific notation and without trailing zeros."""
    normalized = dec.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def normalize_field(value: Any, normalizer: str) -> Any:
    """Apply a named canonical normaliser to a single field value."""
    if value is None:
        return None
    if normalizer == "decimal_2":
        dec = _parse_decimal(value).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        if dec == Decimal("0.00"):
            dec = Decimal("0.00")  # avoid -0.00
        return f"{dec:.2f}"
    if normalizer == "decimal":
        return _format_plain_decimal(_parse_decimal(value))
    if normalizer == "int":
        dec = _parse_decimal(value)
        if dec != dec.to_integral_value():
            raise ValueError(f"Value {value!r} is not an exact integer")
        return int(dec)
    if normalizer == "lower":
        return unicodedata.normalize("NFC", str(value)).strip().lower()
    if normalizer == "upper":
        return unicodedata.normalize("NFC", str(value)).strip().upper()
    if normalizer == "trim":
        return unicodedata.normalize("NFC", str(value)).strip()
    if normalizer == "iso_currency":
        return unicodedata.normalize("NFC", str(value)).strip().lower()
    raise ValueError(f"Unknown normalizer: {normalizer!r}")


def canonicalize_value(value: Any) -> Any:
    """Recursively canonicalize a JSON-like value.

    Rules (Section 2.2):
    - Dicts: keys sorted, keys with `None` values dropped.
    - Strings: Unicode NFC normalized and whitespace-trimmed.
    - Numbers (int/float/Decimal, excluding bool): normalized via Decimal so
      `100` and `100.0` produce identical representations.
    - Lists/tuples: elements recursively canonicalized in order.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value).strip()
    if isinstance(value, (int, float, Decimal)):
        return _format_plain_decimal(_parse_decimal(value))
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k in sorted(value.keys(), key=str):
            v = value[k]
            if v is None:
                continue
            out[unicodedata.normalize("NFC", str(k)).strip()] = canonicalize_value(v)
        return out
    if isinstance(value, (list, tuple)):
        return [canonicalize_value(v) for v in value]
    return unicodedata.normalize("NFC", str(value)).strip()


def canonical_json(value: Any) -> str:
    """Serialize `value` to deterministic canonical JSON."""
    return json.dumps(
        canonicalize_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
