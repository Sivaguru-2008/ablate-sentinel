"""Deterministic policy evaluation engine (M4.1).

Evaluates every configured rule in order (collecting all violations) and
computes the final decision:
    any DENY -> DENY
    else any HOLD -> HOLD
    else ALLOW
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ablate.guard.config import EffectClass, GuardConfig, GuardMode
from ablate.guard.policy.lookups import PolicyLookupError
from ablate.guard.policy.rules import (
    EvaluationContext,
    PolicyDecision,
    RuleFinding,
    evaluate_rule,
)

logger = logging.getLogger(__name__)


def _aggregate(findings: list[RuleFinding]) -> PolicyDecision:
    if any(f.decision == PolicyDecision.DENY for f in findings):
        return PolicyDecision.DENY
    if any(f.decision == PolicyDecision.HOLD for f in findings):
        return PolicyDecision.HOLD
    return PolicyDecision.ALLOW


@dataclass(frozen=True)
class PolicyResult:
    """Outcome of evaluating all policy rules for a single tool call."""

    decision: PolicyDecision
    enforced_decision: PolicyDecision
    findings: list[RuleFinding] = field(default_factory=list)

    @property
    def rule_ids(self) -> list[str]:
        return [f.rule_id for f in self.findings]

    @property
    def would_have(self) -> str | None:
        if self.enforced_decision == PolicyDecision.ALLOW and self.decision != PolicyDecision.ALLOW:
            return self.decision.value
        return None

    def format_agent_message(self) -> str:
        """Human- and agent-friendly explanation of all violated rules."""
        if not self.findings:
            return "Allowed."
        if len(self.findings) == 1:
            f = self.findings[0]
            return f"[{f.rule_id}] {f.reason}"
        lines = [f"- [{f.rule_id}] {f.reason}" for f in self.findings]
        return "Policy prevented execution:\n" + "\n".join(lines)


class PolicyEngine:
    """Evaluates declarative YAML policy rules against an `EvaluationContext`."""

    def __init__(self, config: GuardConfig) -> None:
        self.config = config

    async def evaluate(self, ctx: EvaluationContext) -> PolicyResult:
        """Evaluate all rules in order; collect every violation."""
        tool_mode = self.config.mode_for_tool(ctx.tool_name)
        all_findings: list[RuleFinding] = []
        enforced_findings: list[RuleFinding] = []

        for rule in self.config.policies:
            effective_mode = rule.mode if rule.mode is not None else tool_mode
            try:
                finding = await evaluate_rule(rule, ctx, effective_mode)
            except PolicyLookupError as exc:
                # DECISION: Fail closed on IRREVERSIBLE calls when a policy lookup fails
                # (Section 0.3 rule 5 & M4.3).
                if ctx.effect_class == EffectClass.IRREVERSIBLE:
                    finding = RuleFinding(
                        rule_id="LOOKUP_FAILED",
                        rule_type=rule.type.value,
                        decision=PolicyDecision.DENY,
                        reason=(
                            f"Could not verify policy rule '{rule.id}' because upstream lookup "
                            f"'{exc.tool}' failed ({exc.reason}). Denying irreversible call."
                        ),
                        evidence={
                            "failed_rule_id": rule.id,
                            "lookup_tool": exc.tool,
                            "error": exc.reason,
                        },
                        mode=effective_mode,
                    )
                else:
                    logger.warning(
                        "Policy lookup failed for non-irreversible tool %s (rule %s): %s",
                        ctx.tool_name,
                        rule.id,
                        exc,
                    )
                    finding = None
            except Exception as exc:
                # Fail closed on unexpected policy evaluation errors for IRREVERSIBLE calls.
                logger.exception("Policy evaluation error on rule %s", rule.id)
                if ctx.effect_class == EffectClass.IRREVERSIBLE:
                    finding = RuleFinding(
                        rule_id="POLICY_EVAL_ERROR",
                        rule_type=rule.type.value,
                        decision=PolicyDecision.DENY,
                        reason=(
                            f"Policy evaluation error on rule '{rule.id}'; denying irreversible "
                            "call (fail-closed safety policy)."
                        ),
                        evidence={"failed_rule_id": rule.id, "error": str(exc)},
                        mode=effective_mode,
                    )
                else:
                    finding = None

            if finding is not None:
                all_findings.append(finding)
                if effective_mode == GuardMode.ENFORCE:
                    enforced_findings.append(finding)

        return PolicyResult(
            decision=_aggregate(all_findings),
            enforced_decision=_aggregate(enforced_findings),
            findings=all_findings,
        )
