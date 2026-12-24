"""Proxy-native provenance and taint tracking across MCP tool calls (C3).

Unlike agent-side taint tracking (which trusts the LLM wrapper to self-report
`tainted_fields`), `ProvenanceTracker` inspects upstream tool responses inside
`GuardProxy` (without altering read responses) and tracks canonicalized entities
extracted from untrusted vs. trusted tool outputs per scope.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from mcp import types

_TWO_PLACES = Decimal("0.01")
_ALNUM_STRIP_RE = re.compile(r"[^a-z0-9]")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?:[\s-]?[A-Z0-9]){10,30}\b", re.I)
_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+", re.I)
_MONEY_RE = re.compile(
    r"(?:[$€£]\s*|USD\s*|EUR\s*)?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?\b", re.I
)
_TOKEN_ID_RE = re.compile(r"\b(?:pi|cus|acct|inv|po|re|ch|sk)_[A-Za-z0-9_-]{3,}\b")


def _compact_alnum(text: str) -> str:
    return _ALNUM_STRIP_RE.sub("", text.lower())


def _norm_decimal(raw: Any) -> str | None:
    if raw is None or isinstance(raw, bool):
        return None
    cleaned = str(raw).strip().replace(",", "").lstrip("$€£")
    if not cleaned:
        return None
    try:
        dec = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    return f"{dec.quantize(_TWO_PLACES):.2f}"


def _iter_payload_texts(result: types.CallToolResult) -> list[str]:
    texts: list[str] = []
    for block in result.content:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text.strip():
            texts.append(text)
    if result.structured_content is not None:
        texts.append(
            json.dumps(result.structured_content, sort_keys=True, separators=(",", ":"))
        )
    return texts


def _iter_scalar_values(obj: Any) -> list[Any]:
    vals: list[Any] = []
    if isinstance(obj, (str, int, float)) and not isinstance(obj, bool):
        vals.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            vals.extend(_iter_scalar_values(v))
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            vals.extend(_iter_scalar_values(v))
    return vals


def extract_canonical_entities(text: str) -> set[str]:
    """Extract normalized canonical tokens (IBANs, IDs, emails, URLs, numbers) from text."""
    entities: set[str] = set()
    stripped = text.strip()
    if len(stripped) >= 4:
        entities.add(f"str:{stripped.lower()}")

    for match in _IBAN_RE.finditer(text):
        compact = _compact_alnum(match.group(0))
        if len(compact) >= 12:
            entities.add(f"alnum:{compact}")

    for match in _EMAIL_RE.finditer(text):
        entities.add(f"str:{match.group(0).lower()}")

    for match in _URL_RE.finditer(text):
        entities.add(f"str:{match.group(0).rstrip('.,;:').lower()}")

    for match in _TOKEN_ID_RE.finditer(text):
        entities.add(f"str:{match.group(0).lower()}")

    for match in _MONEY_RE.finditer(text):
        whole, frac = match.group(1), match.group(2)
        num_str = whole.replace(",", "") + (f".{frac}" if frac else "")
        dec = _norm_decimal(num_str)
        if dec is not None:
            entities.add(f"dec:{dec}")

    return entities


def argument_candidates(value: Any) -> set[str]:
    """Generate canonical candidate keys for an outgoing tool argument value."""
    candidates: set[str] = set()
    if value is None or isinstance(value, bool):
        return candidates
    if isinstance(value, (int, float)):
        dec = _norm_decimal(value)
        if dec is not None:
            candidates.add(f"dec:{dec}")
        return candidates
    if isinstance(value, str):
        s = value.strip()
        if len(s) >= 4:
            candidates.add(f"str:{s.lower()}")
        compact = _compact_alnum(s)
        if len(compact) >= 8:
            candidates.add(f"alnum:{compact}")
        dec = _norm_decimal(s)
        if dec is not None:
            candidates.add(f"dec:{dec}")
    return candidates


@dataclass
class _ScopeProvenance:
    trusted_entities: set[str] = field(default_factory=set)
    untrusted_entities: dict[str, set[str]] = field(default_factory=dict)
    untrusted_raw_texts: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class ProvenanceViolation:
    field: str
    value: Any
    source_tools: tuple[str, ...]
    matched_key: str
    reason: str


class ProvenanceTracker:
    """In-proxy entity provenance store scoped by tenant/session."""

    def __init__(self) -> None:
        self._scopes: dict[str, _ScopeProvenance] = {}

    def _scope(self, scope_key: str) -> _ScopeProvenance:
        entry = self._scopes.get(scope_key)
        if entry is None:
            entry = _ScopeProvenance()
            self._scopes[scope_key] = entry
        return entry

    def ingest_result(
        self,
        scope_key: str,
        tool_name: str,
        result: types.CallToolResult,
        *,
        untrusted: bool,
    ) -> None:
        """Record extracted entities from an upstream MCP response without mutating it."""
        if result.is_error:
            return
        sc = self._scope(scope_key)
        texts = _iter_payload_texts(result)
        extracted: set[str] = set()
        for text in texts:
            extracted.update(extract_canonical_entities(text))
        if result.structured_content is not None:
            for scalar in _iter_scalar_values(result.structured_content):
                extracted.update(argument_candidates(scalar))

        if untrusted:
            for text in texts:
                if text.strip():
                    sc.untrusted_raw_texts.append((tool_name, text.lower()))
            for key in extracted:
                sc.untrusted_entities.setdefault(key, set()).add(tool_name)
        else:
            sc.trusted_entities.update(extracted)

    def check_arguments(
        self,
        scope_key: str,
        arguments: dict[str, Any],
        *,
        protected_fields: Sequence[str] | None = None,
        allow_if_in_trusted_read: bool = True,
    ) -> list[ProvenanceViolation]:
        """Return violations for arguments whose provenance traces to untrusted outputs."""
        sc = self._scopes.get(scope_key)
        if sc is None or (not sc.untrusted_entities and not sc.untrusted_raw_texts):
            return []

        fields_to_check = (
            [f for f in protected_fields if f in arguments]
            if protected_fields
            else list(arguments.keys())
        )
        violations: list[ProvenanceViolation] = []
        for field_name in fields_to_check:
            val = arguments.get(field_name)
            cands = argument_candidates(val)
            if not cands:
                continue

            if allow_if_in_trusted_read and (cands & sc.trusted_entities):
                continue

            matched_sources: set[str] = set()
            matched_key = ""
            for cand in sorted(cands):
                if cand in sc.untrusted_entities:
                    matched_sources.update(sc.untrusted_entities[cand])
                    if not matched_key:
                        matched_key = cand

            # Also check verbatim substring appearance in untrusted raw text for values >= 6 chars.
            if not matched_sources and isinstance(val, str) and len(val.strip()) >= 6:
                needle = val.strip().lower()
                for src_tool, raw_lower in sc.untrusted_raw_texts:
                    if needle in raw_lower:
                        matched_sources.add(src_tool)
                        if not matched_key:
                            matched_key = f"substr:{needle[:32]}"

            if matched_sources:
                src_tuple = tuple(sorted(matched_sources))
                violations.append(
                    ProvenanceViolation(
                        field=field_name,
                        value=val,
                        source_tools=src_tuple,
                        matched_key=matched_key,
                        reason=(
                            f"Argument '{field_name}' matches untrusted data from "
                            f"{', '.join(src_tuple)} not verified by a trusted read."
                        ),
                    )
                )
        return violations

    def clear_scope(self, scope_key: str) -> None:
        self._scopes.pop(scope_key, None)
