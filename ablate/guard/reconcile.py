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
from ablate.guard.receipts import compute_evidence_hash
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
    evidence_hash: str | None = None
    evidence_summary: str | None = None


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
    *,
    now: float | None = None,
) -> ReconcileResult:
    """Attempt to reconcile an AMBIGUOUS effect via a configured read-only tool.

    Sentinel authoritative reconciliation rules (ForgeHacks Dec 2026):
    1. If a matching record is found upstream -> COMMITTED (with evidence_hash).
    2. Never conclude FAILED from a truncated/paginated response (`has_more: true`
       or `next_cursor`), from an unsettled record (< `min_age_seconds`), or when
       `allow_auto_retry_on_absence` is False.
    """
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

    max_pages = reconcile_cfg.max_pages if reconcile_cfg.cursor_param else 1
    current_args = dict(read_args)
    all_items: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    pages_payloads: list[Any] = []
    truncated = False
    has_more: Any = False

    for page_idx in range(max_pages):
        try:
            read_res = await call_read_tool(reconcile_cfg.tool, current_args)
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
        page_items = _extract_list(payload, reconcile_cfg.list_path)
        if page_items is None:
            return ReconcileResult(
                outcome=ReconcileOutcome.UNSURE,
                reason=(
                    f"Reconciliation lookup {reconcile_cfg.tool!r} did not return a list "
                    f"at {reconcile_cfg.list_path!r}"
                ),
            )

        pages_payloads.append(payload)
        all_items.extend(page_items)

        has_more = False
        next_cursor: Any = None
        if isinstance(payload, dict):
            has_more = payload.get(reconcile_cfg.pagination_flag_field)
            next_cursor = payload.get("next_cursor")

        more_available = bool(has_more) or (next_cursor is not None and next_cursor != "")
        if not more_available:
            truncated = False
            break

        if (
            reconcile_cfg.cursor_param
            and next_cursor not in (None, "")
            and str(next_cursor) not in seen_cursors
            and page_idx + 1 < max_pages
        ):
            seen_cursors.add(str(next_cursor))
            current_args = dict(read_args)
            current_args[reconcile_cfg.cursor_param] = next_cursor
            continue

        truncated = True
        break

    ev_input: Any = pages_payloads[0] if len(pages_payloads) == 1 else pages_payloads
    ev_hash = compute_evidence_hash(ev_input)
    items = all_items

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

        item_id = item.get("id", "unknown")
        return ReconcileResult(
            outcome=ReconcileOutcome.COMMITTED,
            matched_record=item,
            reason=f"Matched existing upstream record via {reconcile_cfg.tool}",
            evidence_hash=ev_hash,
            evidence_summary=f"{reconcile_cfg.tool}"
                f" matched record id={item_id} ({len(items)} inspected)",
        )

    # Sentinel safety gate 1: never conclude absence from a paginated/truncated list.
    if truncated:
        return ReconcileResult(
            outcome=ReconcileOutcome.UNSURE,
            reason=(
                f"Reconciliation lookup {reconcile_cfg.tool!r} returned a truncated/"
                "paginated response; refusing to auto-retry irreversible effect."
            ),
            evidence_hash=ev_hash,
            evidence_summary=f"{reconcile_cfg.tool}"
                f" truncated (has_more={has_more}, {len(items)} inspected)",
        )

    # Sentinel safety gate 2: respect eventual-consistency settle grace period.
    if now is not None and reconcile_cfg.min_age_seconds > 0:
        age = max(0.0, now - record.updated_at)
        if age < reconcile_cfg.min_age_seconds:
            return ReconcileResult(
                outcome=ReconcileOutcome.UNSURE,
                reason=(
                    f"Ambiguous effect age ({age:.1f}s) is below settle grace period "
                    f"({reconcile_cfg.min_age_seconds:.1f}s); refusing to auto-retry."
                ),
                evidence_hash=ev_hash,
                evidence_summary=f"{reconcile_cfg.tool} empty but unsettled"
                    f" ({age:.1f}s < {reconcile_cfg.min_age_seconds:.1f}s)",
            )

    # Sentinel safety gate 3: require explicit opt-in for auto-retry on absence.
    if not reconcile_cfg.allow_auto_retry_on_absence:
        return ReconcileResult(
            outcome=ReconcileOutcome.UNSURE,
            reason=(
                f"No matching record found via {reconcile_cfg.tool}, but "
                "allow_auto_retry_on_absence is false; human review required."
            ),
            evidence_hash=ev_hash,
            evidence_summary=f"{reconcile_cfg.tool}"
                f" returned {len(items)} records; auto-retry disabled",
        )

    return ReconcileResult(
        outcome=ReconcileOutcome.FAILED,
        reason=f"No matching upstream record found via {reconcile_cfg.tool}",
        evidence_hash=ev_hash,
        evidence_summary=f"{reconcile_cfg.tool} confirmed absent ({len(items)} inspected)",
    )
