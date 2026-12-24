"""Reverse-order compensation engine for committed Guard effects (M8)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from mcp import types

from ablate.guard.audit import AuditRecord
from ablate.guard.config import CompensateConfig, GuardConfig
from ablate.guard.identity import CallContext
from ablate.guard.store.base import EffectRecord, Store

ToolInvoker = Callable[[str, dict[str, Any], CallContext], Awaitable[types.CallToolResult]]


@dataclass(frozen=True)
class CompensationItem:
    identity: str
    tool: str
    status: str  # "COMPENSATED" | "NOT_COMPENSABLE" | "FAILED" | "SKIPPED"
    compensator_tool: str | None = None
    compensator_args: dict[str, Any] = field(default_factory=dict)
    reason: str = ""


@dataclass(frozen=True)
class CompensationReport:
    target: str
    items: list[CompensationItem] = field(default_factory=list)

    @property
    def all_reversible_compensated(self) -> bool:
        return not any(it.status in ("FAILED", "SKIPPED") for it in self.items)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "items": [
                {
                    "identity": it.identity,
                    "tool": it.tool,
                    "status": it.status,
                    "compensator_tool": it.compensator_tool,
                    "compensator_args": it.compensator_args,
                    "reason": it.reason,
                }
                for it in self.items
            ],
        }


def _resolve_expr(expr: Any, args: dict[str, Any], result: dict[str, Any]) -> Any:
    if not isinstance(expr, str):
        return expr
    negate = False
    raw = expr
    if raw.startswith("-$."):
        negate = True
        raw = raw[1:]
    if not raw.startswith("$."):
        return expr

    parts = raw[2:].split(".")
    if parts[0] == "args":
        cur: Any = args
        path = parts[1:]
    elif parts[0] == "result":
        cur = result
        path = parts[1:]
    else:
        return None

    for p in path:
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            return None

    if negate:
        if isinstance(cur, (int, float)) and not isinstance(cur, bool):
            return -cur
        if isinstance(cur, str):
            try:
                dec = -Decimal(cur.strip())
                return f"{dec}"
            except (InvalidOperation, ValueError):
                return None
        return None
    return cur


def _extract_result_dict(result_json: str | None) -> dict[str, Any]:
    if not result_json:
        return {}
    try:
        parsed = json.loads(result_json)
    except json.JSONDecodeError:
        return {}
    if isinstance(parsed, dict):
        sc = parsed.get("structuredContent") or parsed.get("structured_content")
        if isinstance(sc, dict):
            return sc
        for block in parsed.get("content") or []:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                try:
                    inner = json.loads(block["text"])
                    if isinstance(inner, dict):
                        return inner
                except json.JSONDecodeError:
                    continue
        return parsed
    return {}


def build_compensation_args(
    comp_cfg: CompensateConfig,
    rec: EffectRecord,
) -> dict[str, Any]:
    """Resolve compensating tool arguments from the original committed `EffectRecord`."""
    try:
        orig_args = json.loads(rec.args_canonical)
        if not isinstance(orig_args, dict):
            orig_args = {}
    except json.JSONDecodeError:
        orig_args = {}
    orig_res = _extract_result_dict(rec.result_json)
    out: dict[str, Any] = {}
    for target_key, expr in comp_cfg.args_map.items():
        val = _resolve_expr(expr, orig_args, orig_res)
        if val is not None:
            out[target_key] = val
    return out


async def _compensate_records(
    *,
    target: str,
    records: list[EffectRecord],
    config: GuardConfig,
    invoke_tool: ToolInvoker,
    call_ctx: CallContext,
) -> CompensationReport:
    items: list[CompensationItem] = []
    aborted = False

    for rec in records:
        if aborted:
            items.append(
                CompensationItem(
                    identity=rec.identity,
                    tool=rec.tool,
                    status="SKIPPED",
                    reason="Stopped after earlier compensation failure.",
                )
            )
            continue

        tool_cfg = config.tools.get(rec.tool)
        comp_cfg = tool_cfg.compensate if tool_cfg is not None else None
        if comp_cfg is None or not comp_cfg.compensable or not comp_cfg.tool:
            items.append(
                CompensationItem(
                    identity=rec.identity,
                    tool=rec.tool,
                    status="NOT_COMPENSABLE",
                    reason=f"Tool '{rec.tool}' has no compensating action configured.",
                )
            )
            continue

        comp_args = build_compensation_args(comp_cfg, rec)
        comp_ctx = CallContext(
            tenant=call_ctx.tenant,
            session_id=call_ctx.session_id,
            run_id=call_ctx.run_id,
            intent_repeat=True,
        )
        try:
            res = await invoke_tool(comp_cfg.tool, comp_args, comp_ctx)
        except Exception as exc:
            items.append(
                CompensationItem(
                    identity=rec.identity,
                    tool=rec.tool,
                    status="FAILED",
                    compensator_tool=comp_cfg.tool,
                    compensator_args=comp_args,
                    reason=str(exc),
                )
            )
            aborted = True
            continue

        if res.is_error:
            err_msg = ""
            for block in res.content:
                txt = getattr(block, "text", None)
                if isinstance(txt, str):
                    err_msg = txt
                    break
            items.append(
                CompensationItem(
                    identity=rec.identity,
                    tool=rec.tool,
                    status="FAILED",
                    compensator_tool=comp_cfg.tool,
                    compensator_args=comp_args,
                    reason=err_msg or "Compensator returned an error.",
                )
            )
            aborted = True
        else:
            items.append(
                CompensationItem(
                    identity=rec.identity,
                    tool=rec.tool,
                    status="COMPENSATED",
                    compensator_tool=comp_cfg.tool,
                    compensator_args=comp_args,
                    reason="Compensated via Guard pipeline.",
                )
            )

    return CompensationReport(target=target, items=items)


async def compensate_identity(
    identity: str,
    *,
    store: Store,
    config: GuardConfig,
    invoke_tool: ToolInvoker,
    call_ctx: CallContext | None = None,
) -> CompensationReport:
    """Compensate a single committed effect identity."""
    rec = store.get_effect(identity)
    if rec is None:
        return CompensationReport(
            target=identity,
            items=[
                CompensationItem(
                    identity=identity,
                    tool="unknown",
                    status="FAILED",
                    reason=f"Unknown effect identity '{identity}'.",
                )
            ],
        )
    ctx = call_ctx or CallContext(tenant=config.tenant)
    return await _compensate_records(
        target=identity,
        records=[rec],
        config=config,
        invoke_tool=invoke_tool,
        call_ctx=ctx,
    )


async def compensate_run(
    run_id: str,
    *,
    store: Store,
    audit_records: list[AuditRecord],
    config: GuardConfig,
    invoke_tool: ToolInvoker,
    call_ctx: CallContext | None = None,
) -> CompensationReport:
    """Compensate all committed effects for a `run_id` in reverse chronological order."""
    run_identities: list[str] = []
    seen: set[str] = set()
    for aud in reversed(audit_records):
        if (
            aud.run_id == run_id
            and aud.identity
            and aud.decision in ("COMMITTED", "RECONCILED_COMMITTED")
            and aud.identity not in seen
        ):
            seen.add(aud.identity)
            run_identities.append(aud.identity)

    records: list[EffectRecord] = []
    for ident in run_identities:
        rec = store.get_effect(ident)
        if rec is not None:
            records.append(rec)

    ctx = call_ctx or CallContext(tenant=config.tenant, run_id=run_id)
    return await _compensate_records(
        target=f"run:{run_id}",
        records=records,
        config=config,
        invoke_tool=invoke_tool,
        call_ctx=ctx,
    )
