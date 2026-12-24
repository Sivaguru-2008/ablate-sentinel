"""Reconciliation for AMBIGUOUS effects using read-only upstream tools (M3.6).

When an upstream write times out or Guard crashes between send and commit,
the effect enters AMBIGUOUS. On retry, Guard calls the configured read tool
(e.g. `list_refunds(payment_intent)`) to determine whether the effect actually
committed upstream:
- Found -> RECONCILED_COMMITTED (return reconciled result, suppressed)
- Proven absent -> RECONCILED_FAILED (allow a fresh attempt)
- No reconciler or read failure -> UNSURE (fail closed: AMBIGUOUS_NEEDS_REVIEW)
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from mcp import types

from ablate.guard.canonical import canonicalize_value, normalize_field
from ablate.guard.config import ReconcileConfig
from ablate.guard.store.base import EffectRecord

logger = logging.getLogger(__name__)

ReadToolCaller = Callable[[str, dict[str, Any]], Awaitable[types.CallToolResult]]


class ReconcileOutcome(StrEnum):
    COMMITTED = "COMMITTED"
    FAILED = "FAILED"
    UNSURE = "UNSURE"


@dataclass(frozen=True)
class ReconcileResult:
    outcome: ReconcileOutcome
    matched_record: dict[str, Any] | None = None
    reason: str = ""


def _resolve_arg_expr(expr: str, args: dict[str, Any]) -> Any:
    """Resolve `$.args.<field>` expressions or literal values."""
    if expr.startswith("$.args."):
        path = expr[len("$.args.") :].split(".")
        cur: Any = args
        for part in path:
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return None
        return cur
    return expr


def _extract_payload(res: types.CallToolResult) -> Any:
    if res.structured_content is not None:
        return res.structured_content
    for block in res.content:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                continue
    return None


def _extract_list(payload: Any, list_path: str) -> list[dict[str, Any]] | None:
    if payload is None:
        return None
    cur = payload
    if list_path:
        for part in list_path.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return None
    if isinstance(cur, list):
        return [item for item in cur if isinstance(item, dict)]
    return None


async def reconcile_effect(
    record: EffectRecord,
    raw_args: dict[str, Any],
    reconcile_cfg: ReconcileConfig | None,
    call_read_tool: ReadToolCaller | None,
) -> ReconcileResult:
    """Attempt to reconcile an AMBIGUOUS effect via a configured read-only tool."""
    if reconcile_cfg is None or call_read_tool is None:
        return ReconcileResult(
            outcome=ReconcileOutcome.UNSURE,
            reason="No reconciler configured for this tool",
        )

    read_args: dict[str, Any] = {}
    for target_key, expr in reconcile_cfg.args_map.items():
        val = _resolve_arg_expr(expr, raw_args)
        if val is not None:
            read_args[target_key] = val

    try:
        read_res = await call_read_tool(reconcile_cfg.tool, read_args)
    except Exception as exc:
        logger.warning(
            "Reconciliation read tool %s failed for identity %s: %s",
            reconcile_cfg.tool,
            record.identity,
            exc,
        )
        return ReconcileResult(
            outcome=ReconcileOutcome.UNSURE,
            reason=f"Reconciliation lookup {reconcile_cfg.tool!r} failed: {exc}",
        )

    if read_res.is_error:
        return ReconcileResult(
            outcome=ReconcileOutcome.UNSURE,
            reason=f"Reconciliation lookup {reconcile_cfg.tool!r} returned an error",
        )

    payload = _extract_payload(read_res)
    items = _extract_list(payload, reconcile_cfg.list_path)
    if items is None:
        return ReconcileResult(
            outcome=ReconcileOutcome.UNSURE,
            reason=(
                f"Reconciliation lookup {reconcile_cfg.tool!r} did not return a list "
                f"at {reconcile_cfg.list_path!r}"
            ),
        )

    for item in items:
        matched = True
        for item_field, expr in reconcile_cfg.match_fields.items():
            expected = _resolve_arg_expr(expr, raw_args)
            actual = item.get(item_field)
            normalizer = reconcile_cfg.normalize.get(item_field)
            try:
                if normalizer:
                    expected_norm = normalize_field(expected, normalizer)
                    actual_norm = normalize_field(actual, normalizer)
                else:
                    expected_norm = canonicalize_value(expected)
                    actual_norm = canonicalize_value(actual)
            except ValueError:
                matched = False
                break
            if expected_norm != actual_norm:
                matched = False
                break
        if not matched:
            continue

        if reconcile_cfg.created_after_field:
            ts_val = item.get(reconcile_cfg.created_after_field)
            if isinstance(ts_val, (int, float)) and not isinstance(ts_val, bool):
                # Only apply timestamp filter when the upstream clock is comparable
                # (same order of magnitude as the Guard clock).
                if abs(float(ts_val) - record.created_at) < 86400 * 365:
                    if float(ts_val) < record.created_at - reconcile_cfg.clock_skew_seconds:
                        continue

        return ReconcileResult(
            outcome=ReconcileOutcome.COMMITTED,
            matched_record=item,
            reason=f"Matched existing upstream record via {reconcile_cfg.tool}",
        )

    return ReconcileResult(
        outcome=ReconcileOutcome.FAILED,
        reason=f"No matching upstream record found via {reconcile_cfg.tool}",
    )
