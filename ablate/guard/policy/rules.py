"""Built-in deterministic policy rule evaluators (M4.2).

All rules are pure functions of `(rule_config, EvaluationContext)` using the
injected clock and read-only lookups — never wall time, never an LLM.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ablate.guard.config import EffectClass, GuardMode, PolicyRuleConfig, PolicyRuleType
from ablate.guard.identity import CallContext
from ablate.guard.policy.lookups import LookupCache
from ablate.guard.provenance import ProvenanceTracker
from ablate.guard.store.base import Store

TWO_PLACES = Decimal("0.01")
_CURRENCY_SYMBOLS = {"usd": "$", "eur": "€", "gbp": "£"}
_UTC_OFFSET_RE = re.compile(r"^UTC([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)


class PolicyDecision(StrEnum):
    ALLOW = "ALLOW"
    HOLD = "HOLD"
    DENY = "DENY"


@dataclass(frozen=True)
class RuleFinding:
    rule_id: str
    rule_type: str
    decision: PolicyDecision
    reason: str
    evidence: dict[str, Any] = field(default_factory=dict)
    mode: GuardMode = GuardMode.ENFORCE

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_type": self.rule_type,
            "decision": self.decision.value,
            "reason": self.reason,
            "evidence": self.evidence,
            "mode": self.mode.value,
        }


@dataclass(frozen=True)
class EvaluationContext:
    tool_name: str
    effect_class: EffectClass
    arguments: dict[str, Any]
    call_ctx: CallContext
    now: float
    store: Store | None = None
    lookups: LookupCache | None = None
    is_repeat_of_committed: bool = False
    provenance: ProvenanceTracker | None = None


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        dec = Decimal(str(val).strip())
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    return dec.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _fmt_money(amount: Decimal, currency: str) -> str:
    cur = currency.lower()
    sym = _CURRENCY_SYMBOLS.get(cur)
    if sym:
        return f"{sym}{amount:.2f}"
    return f"{amount:.2f} {cur.upper()}"


def _resolve_tz(tz_name: str) -> tzinfo:
    if tz_name.upper() in ("UTC", "Z"):
        return UTC
    match = _UTC_OFFSET_RE.match(tz_name.strip())
    if match:
        sign = 1 if match.group(1) == "+" else -1
        hours = int(match.group(2))
        minutes = int(match.group(3) or "0")
        return timezone(timedelta(minutes=sign * (hours * 60 + minutes)))
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(
            f"Timezone {tz_name!r} is unavailable on this host (install tzdata or use UTC±HH:MM)"
        ) from exc


def _rule_applies_to_tool(rule: PolicyRuleConfig, tool_name: str) -> bool:
    if rule.type in (PolicyRuleType.DENY_TOOL, PolicyRuleType.ALLOW_ONLY_TOOLS):
        return True
    if rule.tools is None:
        return True
    return tool_name in rule.tools


async def _resolve_currency(
    rule: PolicyRuleConfig, ctx: EvaluationContext
) -> str:
    raw = ctx.arguments.get(rule.currency_field)
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    if rule.lookup_tool and ctx.lookups is not None:
        pi_id = ctx.arguments.get(rule.payment_intent_field)
        if pi_id is not None:
            data = await ctx.lookups.lookup(rule.lookup_tool, {rule.payment_intent_field: pi_id})
            cur = data.get("currency")
            if isinstance(cur, str) and cur.strip():
                return cur.strip().lower()
    return rule.default_currency.lower()


async def _resolve_customer(
    rule: PolicyRuleConfig, ctx: EvaluationContext
) -> str | None:
    raw = ctx.arguments.get(rule.customer_field)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if rule.lookup_tool and ctx.lookups is not None:
        pi_id = ctx.arguments.get(rule.payment_intent_field)
        if pi_id is not None:
            data = await ctx.lookups.lookup(rule.lookup_tool, {rule.payment_intent_field: pi_id})
            cust = data.get("customer")
            if isinstance(cust, str) and cust.strip():
                return cust.strip()
    return None


def _extract_committed_customer_and_amount(
    args_canonical: str,
    result_json: str | None,
    customer_field: str,
    amount_field: str,
) -> tuple[str | None, Decimal]:
    customer: str | None = None
    amount = Decimal("0.00")

    try:
        args_obj = json.loads(args_canonical)
        if isinstance(args_obj, dict):
            if isinstance(args_obj.get(customer_field), str):
                customer = args_obj[customer_field]
            dec = _to_decimal(args_obj.get(amount_field))
            if dec is not None:
                amount = dec
    except json.JSONDecodeError:
        pass

    if result_json:
        try:
            res_obj = json.loads(result_json)
            structured = res_obj.get("structuredContent") or res_obj.get("structured_content")
            if isinstance(structured, dict):
                if customer is None and isinstance(structured.get("customer"), str):
                    customer = structured["customer"]
                if amount == Decimal("0.00"):
                    dec = _to_decimal(structured.get("amount"))
                    if dec is not None:
                        amount = dec
        except json.JSONDecodeError:
            pass

    return customer, amount


async def evaluate_rule(
    rule: PolicyRuleConfig,
    ctx: EvaluationContext,
    effective_mode: GuardMode,
) -> RuleFinding | None:
    """Evaluate a single rule and return a `RuleFinding` if violated, else `None`."""
    if not _rule_applies_to_tool(rule, ctx.tool_name):
        return None

    if rule.type == PolicyRuleType.DENY_TOOL:
        if rule.tools and ctx.tool_name in rule.tools:
            return RuleFinding(
                rule_id=rule.id,
                rule_type=rule.type.value,
                decision=PolicyDecision.DENY,
                reason=f"Tool '{ctx.tool_name}' is denied by policy.",
                evidence={"tool": ctx.tool_name},
                mode=effective_mode,
            )
        return None

    if rule.type == PolicyRuleType.ALLOW_ONLY_TOOLS:
        if rule.tools and ctx.tool_name not in rule.tools:
            return RuleFinding(
                rule_id=rule.id,
                rule_type=rule.type.value,
                decision=PolicyDecision.DENY,
                reason=f"Tool '{ctx.tool_name}' is not in the allowed tools list.",
                evidence={"tool": ctx.tool_name, "allowed_tools": list(rule.tools)},
                mode=effective_mode,
            )
        return None

    if rule.type == PolicyRuleType.MAX_AMOUNT:
        amount = _to_decimal(ctx.arguments.get(rule.amount_field))
        if amount is None:
            return None
        currency = await _resolve_currency(rule, ctx)
        limits_lower = {k.lower(): v for k, v in rule.limits_by_currency.items()}
        raw_limit = limits_lower.get(currency, rule.limit)
        if raw_limit is None:
            return None
        limit = _to_decimal(raw_limit)
        assert limit is not None
        if amount > limit:
            return RuleFinding(
                rule_id=rule.id,
                rule_type=rule.type.value,
                decision=PolicyDecision.DENY,
                reason=(
                    f"{ctx.tool_name} of {_fmt_money(amount, currency)} exceeds the "
                    f"{_fmt_money(limit, currency)} automated limit."
                ),
                evidence={
                    "amount": str(amount),
                    "limit": str(limit),
                    "currency": currency,
                },
                mode=effective_mode,
            )
        return None

    if rule.type == PolicyRuleType.REQUIRE_APPROVAL_OVER:
        amount = _to_decimal(ctx.arguments.get(rule.amount_field))
        if amount is None:
            return None
        currency = await _resolve_currency(rule, ctx)
        thresh_lower = {k.lower(): v for k, v in rule.thresholds_by_currency.items()}
        raw_thresh = thresh_lower.get(currency, rule.threshold)
        if raw_thresh is None:
            return None
        threshold = _to_decimal(raw_thresh)
        assert threshold is not None
        if amount > threshold:
            return RuleFinding(
                rule_id=rule.id,
                rule_type=rule.type.value,
                decision=PolicyDecision.HOLD,
                reason=(
                    f"{ctx.tool_name} of {_fmt_money(amount, currency)} exceeds the "
                    f"{_fmt_money(threshold, currency)} approval threshold. "
                    "A human must approve it."
                ),
                evidence={
                    "amount": str(amount),
                    "threshold": str(threshold),
                    "currency": currency,
                },
                mode=effective_mode,
            )
        return None

    if rule.type == PolicyRuleType.ALLOWED_CURRENCIES:
        currency = await _resolve_currency(rule, ctx)
        allowed = [c.lower() for c in rule.currencies]
        if currency not in allowed:
            return RuleFinding(
                rule_id=rule.id,
                rule_type=rule.type.value,
                decision=PolicyDecision.DENY,
                reason=(
                    f"Currency '{currency.upper()}' is not allowed for '{ctx.tool_name}'. "
                    f"Allowed currencies: {', '.join(c.upper() for c in allowed)}."
                ),
                evidence={"currency": currency, "allowed_currencies": allowed},
                mode=effective_mode,
            )
        return None

    if rule.type == PolicyRuleType.REFUND_WITHIN_REFUNDABLE:
        amount = _to_decimal(ctx.arguments.get(rule.amount_field))
        pi_id = ctx.arguments.get(rule.payment_intent_field)
        if amount is None or pi_id is None or ctx.lookups is None:
            return None
        lookup_tool = rule.lookup_tool or "retrieve_payment_intent"
        pi = await ctx.lookups.lookup(lookup_tool, {rule.payment_intent_field: pi_id})
        captured = _to_decimal(pi.get("captured")) or Decimal("0.00")
        already_refunded = _to_decimal(pi.get("amount_refunded")) or Decimal("0.00")
        currency = str(pi.get("currency") or rule.default_currency).lower()
        refundable = (captured - already_refunded).quantize(TWO_PLACES)
        if amount > refundable:
            return RuleFinding(
                rule_id=rule.id,
                rule_type=rule.type.value,
                decision=PolicyDecision.DENY,
                reason=(
                    f"Refund of {_fmt_money(amount, currency)} exceeds the remaining "
                    f"refundable balance of {_fmt_money(refundable, currency)} "
                    f"on {pi_id}."
                ),
                evidence={
                    "payment_intent": pi_id,
                    "amount": str(amount),
                    "captured": str(captured),
                    "amount_refunded": str(already_refunded),
                    "refundable": str(refundable),
                    "currency": currency,
                },
                mode=effective_mode,
            )
        return None

    if rule.type == PolicyRuleType.PER_CUSTOMER_LIMIT:
        if ctx.store is None:
            return None
        customer = await _resolve_customer(rule, ctx)
        if not customer:
            return None
        since = ctx.now - rule.window_seconds
        committed = ctx.store.list_committed_effects(tool=ctx.tool_name, since=since)
        prior_count = 0
        prior_sum = Decimal("0.00")
        for rec in committed:
            rec_cust, rec_amt = _extract_committed_customer_and_amount(
                rec.args_canonical,
                rec.result_json,
                rule.customer_field,
                rule.amount_field,
            )
            if rec_cust == customer:
                prior_count += 1
                prior_sum += rec_amt

        current_amount = _to_decimal(ctx.arguments.get(rule.amount_field)) or Decimal("0.00")
        projected_count = prior_count + 1
        projected_sum = (prior_sum + current_amount).quantize(TWO_PLACES)

        if rule.max_count is not None and projected_count > rule.max_count:
            return RuleFinding(
                rule_id=rule.id,
                rule_type=rule.type.value,
                decision=PolicyDecision.DENY,
                reason=(
                    f"Customer {customer} would reach {projected_count} '{ctx.tool_name}' "
                    f"actions within {rule.window}, exceeding the limit of {rule.max_count}."
                ),
                evidence={
                    "customer": customer,
                    "prior_count": prior_count,
                    "projected_count": projected_count,
                    "max_count": rule.max_count,
                    "window": rule.window,
                },
                mode=effective_mode,
            )
        if rule.max_sum is not None:
            max_sum_dec = _to_decimal(rule.max_sum)
            assert max_sum_dec is not None
            if projected_sum > max_sum_dec:
                return RuleFinding(
                    rule_id=rule.id,
                    rule_type=rule.type.value,
                    decision=PolicyDecision.DENY,
                    reason=(
                        f"Customer {customer} would reach ${projected_sum:.2f} total for "
                        f"'{ctx.tool_name}' within {rule.window}, exceeding the "
                        f"${max_sum_dec:.2f} limit."
                    ),
                    evidence={
                        "customer": customer,
                        "prior_sum": str(prior_sum),
                        "projected_sum": str(projected_sum),
                        "max_sum": str(max_sum_dec),
                        "window": rule.window,
                    },
                    mode=effective_mode,
                )
        return None

    if rule.type == PolicyRuleType.REPEAT_REQUIRES_APPROVAL:
        if ctx.is_repeat_of_committed and ctx.call_ctx.intent_repeat:
            return RuleFinding(
                rule_id=rule.id,
                rule_type=rule.type.value,
                decision=PolicyDecision.HOLD,
                reason=(
                    f"Intentional repeat of '{ctx.tool_name}' matches a previously committed "
                    "action within the identity window and requires human approval."
                ),
                evidence={"tool": ctx.tool_name, "intent_repeat": True},
                mode=effective_mode,
            )
        return None

    if rule.type == PolicyRuleType.BUSINESS_HOURS_ONLY:
        tz = _resolve_tz(rule.timezone)
        dt = datetime.fromtimestamp(ctx.now, tz=tz)
        is_weekday = dt.weekday() < 5
        in_hours = rule.start_hour <= dt.hour < rule.end_hour
        allowed_now = in_hours and (is_weekday if rule.weekdays_only else True)
        if not allowed_now:
            decision = PolicyDecision(rule.action)
            return RuleFinding(
                rule_id=rule.id,
                rule_type=rule.type.value,
                decision=decision,
                reason=(
                    f"'{ctx.tool_name}' is only permitted automatically during business hours "
                    f"({rule.start_hour:02d}:00–{rule.end_hour:02d}:00 {rule.timezone})."
                ),
                evidence={
                    "local_time": dt.isoformat(),
                    "timezone": rule.timezone,
                    "start_hour": rule.start_hour,
                    "end_hour": rule.end_hour,
                    "weekdays_only": rule.weekdays_only,
                },
                mode=effective_mode,
            )
        return None

    if rule.type == PolicyRuleType.PROVENANCE_GUARD:
        if ctx.provenance is None:
            return None
        scope_key = (
            f"run:{ctx.call_ctx.tenant}:{ctx.call_ctx.run_id}"
            if ctx.call_ctx.run_id
            else f"tenant:{ctx.call_ctx.tenant}"
        )
        violations = ctx.provenance.check_arguments(
            scope_key,
            ctx.arguments,
            protected_fields=rule.protected_fields or None,
            allow_if_in_trusted_read=rule.allow_if_in_trusted_read,
        )
        if violations:
            v0 = violations[0]
            return RuleFinding(
                rule_id=rule.id,
                rule_type=rule.type.value,
                decision=PolicyDecision.DENY,
                reason=v0.reason,
                evidence={
                    "violations": [
                        {
                            "field": v.field,
                            "source_tools": list(v.source_tools),
                            "matched_key": v.matched_key,
                        }
                        for v in violations
                    ]
                },
                mode=effective_mode,
            )
        return None

    return None
