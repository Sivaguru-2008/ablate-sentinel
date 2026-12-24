"""Field redaction before storing args/results in audit logs or reports.

Replaces configured field paths and default sensitive patterns (email-like and
card-like strings) with `"[redacted:sha256:<first 8>]"` (M5.3 & M6.3).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_CARD_RE = re.compile(r"^(?:\d[ -]*?){13,19}$")
_SENSITIVE_KEY_SUBSTRINGS = ("card", "cvv", "cvc", "pan", "secret", "token", "api_key", "password")


def _redacted_marker(raw: Any) -> str:
    digest = hashlib.sha256(str(raw).encode()).hexdigest()[:8]
    return f"[redacted:sha256:{digest}]"


def _is_sensitive_string(val: str) -> bool:
    stripped = val.strip()
    if _EMAIL_RE.match(stripped):
        return True
    if _CARD_RE.match(stripped):
        return True
    return False


def _redact_node(
    value: Any,
    path: str,
    redact_paths: frozenset[str],
) -> Any:
    if path and path in redact_paths:
        return _redacted_marker(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            child_path = f"{path}.{key_str}" if path else key_str
            lowered = key_str.lower()
            if child_path in redact_paths or key_str in redact_paths:
                out[key_str] = _redacted_marker(v) if v is not None else None
            elif any(tok in lowered for tok in _SENSITIVE_KEY_SUBSTRINGS) and v is not None:
                out[key_str] = _redacted_marker(v)
            else:
                out[key_str] = _redact_node(v, child_path, redact_paths)
        return out
    if isinstance(value, list):
        return [_redact_node(item, path, redact_paths) for item in value]
    if isinstance(value, str) and _is_sensitive_string(value):
        return _redacted_marker(value)
    return value


def redact_payload(
    value: Any,
    redact_paths: list[str] | set[str] | frozenset[str] | None = None,
) -> Any:
    """Return a deep-redacted copy of `value` safe for storage, logs, and reports."""
    paths = frozenset(redact_paths or ())
    return _redact_node(value, "", paths)
