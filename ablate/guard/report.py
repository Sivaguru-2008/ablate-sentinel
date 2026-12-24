"""Shadow & enforce summary report builder (`ablate guard report --since 7d`, M5.3).

Designed to be the first artifact design partners see after running Guard in
shadow mode: concise counts of proxied actions, would-be denials, holds,
duplicates caught, per-rule breakdown, and redacted example calls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ablate.guard.audit import AuditRecord


@dataclass(frozen=True)
class RuleSummary:
    rule_id: str
    total_hits: int
    would_deny: int
    would_hold: int
    enforced_deny: int
    enforced_hold: int
    examples: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class GuardReport:
    since_window: str
    total_proxied: int
    reads_proxied: int
    writes_proxied: int
    would_deny: int
    would_hold: int
    would_suppress_duplicates: int
    enforced_deny: int
    enforced_hold: int
    enforced_suppress_duplicates: int
    per_rule: list[RuleSummary] = field(default_factory=list)
    duplicate_examples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "since_window": self.since_window,
            "total_proxied": self.total_proxied,
            "reads_proxied": self.reads_proxied,
            "writes_proxied": self.writes_proxied,
            "would_deny": self.would_deny,
            "would_hold": self.would_hold,
            "would_suppress_duplicates": self.would_suppress_duplicates,
            "enforced_deny": self.enforced_deny,
            "enforced_hold": self.enforced_hold,
            "enforced_suppress_duplicates": self.enforced_suppress_duplicates,
            "per_rule": [
                {
                    "rule_id": r.rule_id,
                    "total_hits": r.total_hits,
                    "would_deny": r.would_deny,
                    "would_hold": r.would_hold,
                    "enforced_deny": r.enforced_deny,
                    "enforced_hold": r.enforced_hold,
                    "examples": r.examples,
                }
                for r in self.per_rule
            ],
            "duplicate_examples": self.duplicate_examples,
        }


def build_report(
    records: list[AuditRecord],
    *,
    since_window: str = "7d",
    max_examples: int = 3,
) -> GuardReport:
    total_proxied = len(records)
    reads_proxied = sum(1 for r in records if r.effect_class == "READ")
    writes_proxied = total_proxied - reads_proxied

    would_deny = 0
    would_hold = 0
    would_suppress = 0
    enforced_deny = 0
    enforced_hold = 0
    enforced_suppress = 0

    rule_buckets: dict[str, dict[str, Any]] = {}
    dup_examples: list[dict[str, Any]] = []

    for rec in records:
        if rec.would_have == "DENY":
            would_deny += 1
        elif rec.would_have == "HOLD":
            would_hold += 1
        elif rec.would_have == "SUPPRESS":
            would_suppress += 1
            if len(dup_examples) < max_examples:
                dup_examples.append(
                    {
                        "tool": rec.tool,
                        "mode": rec.mode,
                        "decision": rec.decision,
                        "args_redacted": rec.args_redacted,
                    }
                )

        if rec.decision == "DENY":
            enforced_deny += 1
        elif rec.decision == "HOLD":
            enforced_hold += 1
        elif rec.decision in ("SUPPRESSED_DUPLICATE", "SUPPRESSED_RECONCILED"):
            enforced_suppress += 1
            if len(dup_examples) < max_examples:
                dup_examples.append(
                    {
                        "tool": rec.tool,
                        "mode": rec.mode,
                        "decision": rec.decision,
                        "args_redacted": rec.args_redacted,
                    }
                )

        for rule_id in rec.rule_ids:
            bucket = rule_buckets.setdefault(
                rule_id,
                {
                    "total_hits": 0,
                    "would_deny": 0,
                    "would_hold": 0,
                    "enforced_deny": 0,
                    "enforced_hold": 0,
                    "examples": [],
                },
            )
            bucket["total_hits"] += 1
            if rec.would_have == "DENY":
                bucket["would_deny"] += 1
            elif rec.would_have == "HOLD":
                bucket["would_hold"] += 1
            elif rec.decision == "DENY":
                bucket["enforced_deny"] += 1
            elif rec.decision == "HOLD":
                bucket["enforced_hold"] += 1

            if len(bucket["examples"]) < max_examples:
                bucket["examples"].append(
                    {
                        "tool": rec.tool,
                        "mode": rec.mode,
                        "decision": rec.decision,
                        "would_have": rec.would_have,
                        "args_redacted": rec.args_redacted,
                    }
                )

    per_rule = [
        RuleSummary(
            rule_id=rid,
            total_hits=b["total_hits"],
            would_deny=b["would_deny"],
            would_hold=b["would_hold"],
            enforced_deny=b["enforced_deny"],
            enforced_hold=b["enforced_hold"],
            examples=b["examples"],
        )
        for rid, b in sorted(rule_buckets.items(), key=lambda kv: (-kv[1]["total_hits"], kv[0]))
    ]

    return GuardReport(
        since_window=since_window,
        total_proxied=total_proxied,
        reads_proxied=reads_proxied,
        writes_proxied=writes_proxied,
        would_deny=would_deny,
        would_hold=would_hold,
        would_suppress_duplicates=would_suppress,
        enforced_deny=enforced_deny,
        enforced_hold=enforced_hold,
        enforced_suppress_duplicates=enforced_suppress,
        per_rule=per_rule,
        duplicate_examples=dup_examples,
    )


def format_report_text(report: GuardReport) -> str:
    """Format a concise, partner-ready summary report."""
    lines = [
        f"Ablate Guard Report (last {report.since_window})",
        "=" * 44,
        f"Actions proxied:   {report.total_proxied} "
        f"(reads: {report.reads_proxied}, writes: {report.writes_proxied})",
        f"Shadow would-be:   denials={report.would_deny}, "
        f"holds={report.would_hold}, duplicates={report.would_suppress_duplicates}",
        f"Enforced actions:  denials={report.enforced_deny}, "
        f"holds={report.enforced_hold}, duplicates={report.enforced_suppress_duplicates}",
    ]
    if report.per_rule:
        lines.append("")
        lines.append("Per-rule breakdown:")
        for r in report.per_rule:
            lines.append(
                f"  - {r.rule_id}: {r.total_hits} hit(s) "
                f"(shadow deny={r.would_deny}, hold={r.would_hold}; "
                f"enforced deny={r.enforced_deny}, hold={r.enforced_hold})"
            )
            for ex in r.examples:
                lines.append(f"      example: {ex['tool']} args={ex['args_redacted']}")
    if report.duplicate_examples:
        lines.append("")
        lines.append("Duplicate examples:")
        for ex in report.duplicate_examples:
            lines.append(
                f"  - {ex['tool']} ({ex['decision']}) args={ex['args_redacted']}"
            )
    return "\n".join(lines)
