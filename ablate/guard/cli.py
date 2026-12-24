"""CLI subcommands for Ablate Guard (`ablate guard ...`)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import click
import uvicorn
import yaml

from ablate.guard.approvals import ApprovalStatus, SqliteApprovalQueue
from ablate.guard.audit import SqliteAuditSink, export_records
from ablate.guard.canonical import parse_duration
from ablate.guard.classify import classify_tool
from ablate.guard.compensate import compensate_identity, compensate_run
from ablate.guard.config import load_config
from ablate.guard.identity import CallContext, compute_effect_identity
from ablate.guard.policy.engine import PolicyEngine
from ablate.guard.policy.lookups import LookupCache
from ablate.guard.policy.rules import EvaluationContext
from ablate.guard.proxy import GuardProxy
from ablate.guard.report import build_report, format_report_text
from ablate.guard.store.sqlite import SqliteStore
from ablate.guard.upstream import UpstreamManager


def _parse_case_now(raw: Any) -> float:
    if raw is None:
        return 1_700_000_000.0
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    raise click.BadParameter(f"Invalid timestamp in cases file: {raw!r}")


@click.group(name="guard")
def guard_cli() -> None:
    """Ablate Guard: runtime MCP safety proxy for money-moving agents."""


@guard_cli.command(name="run")
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=Path("ablate-guard.yaml"),
    show_default=True,
    help="Path to ablate-guard.yaml",
)
def guard_run(config_path: Path) -> None:
    """Run Ablate Guard as a stdio MCP proxy."""
    cfg = load_config(config_path)
    upstreams = UpstreamManager(cfg)
    proxy = GuardProxy(cfg, upstreams)
    asyncio.run(proxy.run_stdio())


@guard_cli.command(name="serve")
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=Path("ablate-guard.yaml"),
    show_default=True,
    help="Path to ablate-guard.yaml",
)
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", type=int, default=8080, show_default=True)
def guard_serve(config_path: Path, host: str, port: int) -> None:
    """Run Ablate Guard as a Streamable HTTP MCP proxy."""
    cfg = load_config(config_path)
    upstreams = UpstreamManager(cfg)
    proxy = GuardProxy(cfg, upstreams)
    app = proxy.streamable_http_app(host=host)
    uvicorn.run(app, host=host, port=port, log_level="info")


@guard_cli.group(name="policy")
def policy_cli() -> None:
    """Policy inspection and offline evaluation commands."""


@policy_cli.command(name="test")
@click.option(
    "--config",
    "config_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Path to ablate-guard.yaml",
)
@click.option(
    "--cases",
    "cases_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Path to YAML test cases file",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON output")
def policy_test(config_path: Path, cases_path: Path, as_json: bool) -> None:
    """Offline evaluation of policy rules against example tool calls."""
    cfg = load_config(config_path)
    raw_cases = yaml.safe_load(cases_path.read_text(encoding="utf-8")) or {}
    default_now = _parse_case_now(raw_cases.get("now"))
    cases = raw_cases.get("cases", [])
    if not isinstance(cases, list):
        raise click.ClickException("'cases' in cases file must be a list")

    engine = PolicyEngine(cfg)

    async def _run_all() -> tuple[list[dict[str, Any]], int]:
        rows: list[dict[str, Any]] = []
        mismatches = 0
        for case in cases:
            name = str(case.get("name", "unnamed"))
            tool = str(case["tool"])
            args = dict(case.get("args") or {})
            now = _parse_case_now(case.get("now")) if "now" in case else default_now
            classification = classify_tool(tool, None, cfg)

            store = SqliteStore(":memory:")
            store.initialize(now)
            for hist in case.get("committed_history") or []:
                h_tool = str(hist["tool"])
                h_args = dict(hist.get("args") or {})
                h_ts = _parse_case_now(hist.get("ts")) if "ts" in hist else now - 60.0
                h_ctx = CallContext(tenant=cfg.tenant, session_id="history")
                eff_id = compute_effect_identity(h_tool, h_args, h_ctx, cfg)
                acq = store.acquire_effect(eff_id, now=h_ts, inflight_wait_seconds=10.0)
                store.mark_executing(eff_id.identity, acq.record.attempt, now=h_ts)
                res_json = json.dumps({"structuredContent": hist.get("result") or {}})
                store.mark_committed(
                    eff_id.identity,
                    acq.record.attempt,
                    result_json=res_json,
                    now=h_ts,
                    expires_at=h_ts + eff_id.window_seconds,
                )

            lookups = LookupCache(
                caller=None,
                timeout_seconds=cfg.lookup_timeout_seconds,
                static_responses=dict(case.get("lookups") or {}),
            )
            call_ctx = CallContext(
                tenant=str(case.get("tenant", cfg.tenant)),
                session_id=str(case.get("session_id", "offline")),
                run_id=case.get("run_id"),
                intent_repeat=bool(case.get("intent_repeat", False)),
            )
            eval_ctx = EvaluationContext(
                tool_name=tool,
                effect_class=classification.effect,
                arguments=args,
                call_ctx=call_ctx,
                now=now,
                store=store,
                lookups=lookups,
                is_repeat_of_committed=bool(case.get("is_repeat_of_committed", False)),
            )
            res = await engine.evaluate(eval_ctx)
            store.close()

            expected = case.get("expect")
            matched = expected is None or str(expected).upper() == res.decision.value
            if not matched:
                mismatches += 1

            rows.append(
                {
                    "name": name,
                    "tool": tool,
                    "decision": res.decision.value,
                    "enforced_decision": res.enforced_decision.value,
                    "rule_ids": res.rule_ids,
                    "message": res.format_agent_message(),
                    "expected": str(expected).upper() if expected is not None else None,
                    "passed": matched,
                }
            )
        return rows, mismatches

    rows, mismatches = asyncio.run(_run_all())

    if as_json:
        click.echo(json.dumps({"cases": rows, "mismatches": mismatches}, indent=2))
    else:
        for r in rows:
            status = "PASS" if r["passed"] else f"FAIL (expected {r['expected']})"
            rules_str = ",".join(r["rule_ids"]) if r["rule_ids"] else "-"
            click.echo(
                f"{status} | {r['name']} | {r['tool']} | {r['decision']} | "
                f"rules={rules_str} | {r['message']}"
            )
        click.echo(f"Summary: {len(rows) - mismatches}/{len(rows)} passed")

    if mismatches > 0:
        raise SystemExit(1)


@guard_cli.command(name="report")
@click.option(
    "--since",
    default="7d",
    show_default=True,
    help="Lookback window (e.g. '24h', '7d', '30d').",
)
@click.option(
    "--db",
    "db_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Path to the Guard SQLite database.",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Optional path to ablate-guard.yaml (used to locate SQLite DB if --db omitted).",
)
@click.option(
    "--now", "now_ts", type=float, default=None, help="Override current timestamp (epoch)."
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON output.")
def guard_report(
    since: str,
    db_path: Path | None,
    config_path: Path | None,
    now_ts: float | None,
    as_json: bool,
) -> None:
    """Summarize proxied actions, would-be denials, holds, and duplicates caught."""
    if db_path is None:
        if config_path is not None:
            cfg = load_config(config_path)
            db_path = Path(cfg.store.sqlite_path)
        else:
            db_path = Path("ablate-guard.db")
    if not db_path.exists():
        raise click.ClickException(f"SQLite audit database not found: {db_path}")

    window_seconds = parse_duration(since)
    ref_now = now_ts if now_ts is not None else time.time()
    since_ts = ref_now - window_seconds

    sink = SqliteAuditSink(db_path)
    try:
        records = sink.query_since(since_ts)
    finally:
        sink.close()

    report = build_report(records, since_window=since)
    if as_json:
        click.echo(json.dumps(report.to_dict(), indent=2))
    else:
        click.echo(format_report_text(report))


def _resolve_db_and_anchor(
    db_path: Path | None, config_path: Path | None, anchor_path: Path | None = None
) -> tuple[Path, Path | None]:
    resolved_anchor = anchor_path
    if db_path is None:
        if config_path is not None:
            cfg = load_config(config_path)
            db_path = Path(cfg.store.sqlite_path)
            if resolved_anchor is None and cfg.audit_anchor_to:
                resolved_anchor = Path(cfg.audit_anchor_to)
        else:
            db_path = Path("ablate-guard.db")
    if not db_path.exists():
        raise click.ClickException(f"SQLite audit database not found: {db_path}")
    return db_path, resolved_anchor


@guard_cli.group(name="audit")
def audit_cli() -> None:
    """Tamper-evident hash-chained audit log commands."""


@audit_cli.command(name="verify")
@click.option(
    "--db",
    "db_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Path to the Guard SQLite database.",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Optional path to ablate-guard.yaml.",
)
@click.option(
    "--anchor",
    "anchor_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Optional path to an external anchor file.",
)
def audit_verify(
    db_path: Path | None,
    config_path: Path | None,
    anchor_path: Path | None,
) -> None:
    """Verify the audit log hash chain and name the first broken row if tampered."""
    resolved_db, resolved_anchor = _resolve_db_and_anchor(db_path, config_path, anchor_path)
    sink = SqliteAuditSink(resolved_db, anchor_to=resolved_anchor)
    try:
        res = sink.verify_chain(anchor_path=resolved_anchor)
    finally:
        sink.close()

    if res.valid:
        head = res.head_hash[:12] if res.head_hash else "empty"
        click.echo(
            f"OK: {res.rows_checked} audit row(s) verified "
            f"(head seq={res.head_seq}, hash={head})"
        )
        return

    click.echo(
        f"FAILED at seq {res.first_broken_seq}: {res.reason}",
        err=True,
    )
    raise SystemExit(1)


@audit_cli.command(name="export")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["jsonl", "csv"], case_sensitive=False),
    default="jsonl",
    show_default=True,
)
@click.option("--since", default=None, help="Optional lookback window (e.g. '24h', '7d').")
@click.option("--now", "now_ts", type=float, default=None, help="Override current timestamp.")
@click.option(
    "--db",
    "db_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
@click.option(
    "--out",
    "out_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write exported output to a file instead of stdout.",
)
def audit_export(
    fmt: str,
    since: str | None,
    now_ts: float | None,
    db_path: Path | None,
    config_path: Path | None,
    out_path: Path | None,
) -> None:
    """Export audit log rows as JSONL or CSV."""
    resolved_db, _ = _resolve_db_and_anchor(db_path, config_path)
    since_ts = 0.0
    if since is not None:
        ref_now = now_ts if now_ts is not None else time.time()
        since_ts = ref_now - parse_duration(since)

    sink = SqliteAuditSink(resolved_db)
    try:
        records = sink.query_since(since_ts)
    finally:
        sink.close()

    rendered = export_records(records, fmt.lower())
    if out_path is not None:
        out_path.write_text(rendered, encoding="utf-8")
    else:
        click.echo(rendered, nl=False)


@audit_cli.command(name="tail")
@click.option("--limit", type=int, default=20, show_default=True)
@click.option(
    "--db",
    "db_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
def audit_tail(
    limit: int,
    db_path: Path | None,
    config_path: Path | None,
) -> None:
    """Show the most recent audit log rows."""
    resolved_db, _ = _resolve_db_and_anchor(db_path, config_path)
    sink = SqliteAuditSink(resolved_db)
    try:
        records = sink.tail(limit=limit)
    finally:
        sink.close()

    for r in records:
        rules = ",".join(r.rule_ids) if r.rule_ids else "-"
        click.echo(
            f"#{r.seq} | {r.tool} | {r.effect_class} | {r.decision} | "
            f"mode={r.mode} | rules={rules} | {r.latency_ms:.2f}ms"
        )


@guard_cli.group(name="approvals")
def approvals_cli() -> None:
    """Inspect and decide held tool approvals (M7)."""


@approvals_cli.command(name="list")
@click.option(
    "--status",
    "status_filter",
    type=click.Choice([s.value for s in ApprovalStatus], case_sensitive=False),
    default=None,
)
@click.option(
    "--db",
    "db_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
def approvals_list(
    status_filter: str | None,
    db_path: Path | None,
    config_path: Path | None,
) -> None:
    """List approval requests from the Guard database."""
    resolved_db, _ = _resolve_db_and_anchor(db_path, config_path)
    queue = SqliteApprovalQueue(resolved_db)
    try:
        st = ApprovalStatus(status_filter.upper()) if status_filter else None
        rows = queue.list_approvals(status=st)
    finally:
        queue.close()

    if not rows:
        click.echo("No approvals found.")
        return
    for r in rows:
        click.echo(f"{r.id} | {r.status.value} | {r.tool} | identity={r.identity[:12]}")


@approvals_cli.command(name="approve")
@click.argument("approval_id")
@click.option("--by", "approver", default="cli-operator", show_default=True)
@click.option(
    "--db",
    "db_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
def approvals_approve(
    approval_id: str,
    approver: str,
    db_path: Path | None,
    config_path: Path | None,
) -> None:
    """Approve a pending held tool call."""
    resolved_db, _ = _resolve_db_and_anchor(db_path, config_path)
    queue = SqliteApprovalQueue(resolved_db)
    try:
        rec = queue.approve(approval_id, approver=approver, now=time.time())
    finally:
        queue.close()
    if rec is None:
        raise click.ClickException(f"Approval {approval_id!r} not found.")
    click.echo(f"{rec.id} -> {rec.status.value} (by {rec.decided_by})")


@approvals_cli.command(name="reject")
@click.argument("approval_id")
@click.option("--by", "approver", default="cli-operator", show_default=True)
@click.option(
    "--db",
    "db_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
def approvals_reject(
    approval_id: str,
    approver: str,
    db_path: Path | None,
    config_path: Path | None,
) -> None:
    """Reject a pending held tool call."""
    resolved_db, _ = _resolve_db_and_anchor(db_path, config_path)
    queue = SqliteApprovalQueue(resolved_db)
    try:
        rec = queue.reject(approval_id, approver=approver, now=time.time())
    finally:
        queue.close()
    if rec is None:
        raise click.ClickException(f"Approval {approval_id!r} not found.")
    click.echo(f"{rec.id} -> {rec.status.value} (by {rec.decided_by})")


@guard_cli.command(name="compensate")
@click.argument("identity", required=False)
@click.option("--run", "run_id", default=None, help="Compensate all effects in a run_id.")
@click.option(
    "--config",
    "config_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
)
@click.option(
    "--db",
    "db_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
)
def guard_compensate(
    identity: str | None,
    run_id: str | None,
    config_path: Path,
    db_path: Path | None,
) -> None:
    """Reverse-compensate a committed identity or run via Guard's MCP pipeline (M8)."""
    if bool(identity) == bool(run_id):
        raise click.ClickException("Specify exactly one of IDENTITY or --run RUN_ID.")
    cfg = load_config(config_path)
    resolved_db = (
        db_path
        if db_path is not None
        else Path(cfg.store.sqlite_path)
    )
    store = SqliteStore(str(resolved_db))
    store.initialize(time.time())
    audit = SqliteAuditSink(resolved_db)
    upstreams = UpstreamManager(cfg)
    proxy = GuardProxy(cfg, upstreams, store=store, audit=audit)

    async def _run_comp() -> dict[str, Any]:
        async with upstreams:
            async def _invoke(tool: str, args: dict[str, Any], ctx: CallContext):
                return await proxy.handle_call_tool(tool, args, call_ctx=ctx)

            if run_id is not None:
                report = await compensate_run(
                    run_id,
                    store=store,
                    audit_records=audit.query_since(0.0),
                    config=cfg,
                    invoke_tool=_invoke,
                )
            else:
                assert identity is not None
                report = await compensate_identity(
                    identity,
                    store=store,
                    config=cfg,
                    invoke_tool=_invoke,
                )
            return report.to_dict()

    try:
        out = asyncio.run(_run_comp())
    finally:
        store.close()
        audit.close()
    click.echo(json.dumps(out, indent=2))
