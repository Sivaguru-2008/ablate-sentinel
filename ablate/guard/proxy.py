"""Ablate Guard MCP proxy server (M2 transparent proxy + M3 idempotency fence).

Exposes an MCP server (stdio or Streamable HTTP) that mirrors upstream tools,
resources, and prompts. `tools/call` runs:
    classify -> identify -> fence -> execute (no auto-retry) -> commit -> audit.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

from mcp import MCPError, stdio_server, types
from mcp.server.lowlevel import Server
from mcp.server.session import ServerSession
from starlette.applications import Starlette

from ablate.guard.approvals import (
    ApprovalQueue,
    InMemoryApprovalQueue,
    SqliteApprovalQueue,
)
from ablate.guard.audit import AuditRecord, AuditSink, InMemoryAuditSink, SqliteAuditSink
from ablate.guard.classify import classify_tool
from ablate.guard.config import EffectClass, GuardConfig, PolicyRuleType
from ablate.guard.fence import Fence
from ablate.guard.identity import CallContext
from ablate.guard.manifest import ManifestRegistry
from ablate.guard.policy.engine import PolicyEngine, PolicyResult
from ablate.guard.policy.lookups import LookupCache
from ablate.guard.policy.rules import EvaluationContext
from ablate.guard.provenance import ProvenanceTracker
from ablate.guard.receipts import ReceiptStore, build_receipt
from ablate.guard.redact import redact_payload
from ablate.guard.store.base import Store
from ablate.guard.store.postgres import PostgresStore
from ablate.guard.store.sqlite import SqliteStore
from ablate.guard.upstream import UpstreamManager

logger = logging.getLogger(__name__)


def _build_store_from_config(config: GuardConfig) -> Store:
    if config.store.backend == "postgres":
        assert config.store.postgres_url is not None
        return PostgresStore(config.store.postgres_url)
    return SqliteStore(config.store.sqlite_path)


class GuardProxy:
    """MCP proxy wrapping one or more upstream MCP servers."""

    def __init__(
        self,
        config: GuardConfig,
        upstreams: UpstreamManager,
        *,
        store: Store | None = None,
        audit: AuditSink | None = None,
        approvals: ApprovalQueue | None = None,
        receipts: ReceiptStore | None = None,
        clock: Callable[[], float] | None = None,
        manage_upstreams_in_lifespan: bool = True,
    ) -> None:
        self.config = config
        self.upstreams = upstreams
        self._owns_audit = audit is None
        if audit is not None:
            self.audit: AuditSink = audit
        elif config.store.backend == "sqlite" and config.store.sqlite_path != ":memory:":
            self.audit = SqliteAuditSink(
                config.store.sqlite_path, anchor_to=config.audit_anchor_to
            )
        else:
            self.audit = InMemoryAuditSink()
        self._owns_approvals = approvals is None
        if approvals is not None:
            self.approvals: ApprovalQueue = approvals
        elif config.store.backend == "sqlite" and config.store.sqlite_path != ":memory:":
            self.approvals = SqliteApprovalQueue(config.store.sqlite_path)
        else:
            self.approvals = InMemoryApprovalQueue()
        self._owns_receipts = receipts is None
        if receipts is not None:
            self.receipts = receipts
        elif config.store.backend == "sqlite" and config.store.sqlite_path != ":memory:":
            self.receipts = ReceiptStore(config.store.sqlite_path)
        else:
            self.receipts = ReceiptStore(":memory:")
        self._clock = clock if clock is not None else time.time
        self._manage_upstreams = manage_upstreams_in_lifespan
        self._owns_store = store is None
        self.store: Store = store if store is not None else _build_store_from_config(config)
        self.fence = Fence(
            self.store,
            config,
            approvals=self.approvals,
            clock=self._clock,
        )
        self.policy_engine = PolicyEngine(config)
        self.manifests = ManifestRegistry(config.pinned_manifests)
        self.provenance = ProvenanceTracker()
        self._active_sessions: set[ServerSession] = set()
        self._session_ids: dict[int, str] = {}
        self.upstreams.add_tools_changed_callback(self._broadcast_tools_changed)
        self.server = self._build_server()

    def _provenance_active(self) -> bool:
        return self.config.provenance_enabled or any(
            r.type == PolicyRuleType.PROVENANCE_GUARD for r in self.config.policies
        )

    def _is_untrusted_tool(self, tool_name: str) -> bool:
        tool_cfg = self.config.tools.get(tool_name)
        return bool(tool_cfg.untrusted_output) if tool_cfg is not None else False

    def _redact_json(self, value: Any) -> str:
        redacted = redact_payload(value, self.config.redact_fields)
        return json.dumps(redacted, sort_keys=True, separators=(",", ":"))

    def _session_id_for(self, session: ServerSession) -> str:
        key = id(session)
        sid = self._session_ids.get(key)
        if sid is None:
            sid = f"sess_{uuid.uuid4().hex[:12]}"
            self._session_ids[key] = sid
        return sid

    async def _broadcast_tools_changed(self) -> None:
        for session in list(self._active_sessions):
            try:
                await session.send_tool_list_changed()
            except Exception:
                logger.debug("Failed sending tools/list_changed to a closed session", exc_info=True)

    def _build_server(self) -> Server[Any]:
        @asynccontextmanager
        async def _lifespan(_server: Server[Any]):
            self.fence.initialize()
            try:
                if self._manage_upstreams:
                    async with self.upstreams:
                        yield self.upstreams
                else:
                    yield self.upstreams
            finally:
                if self._owns_store:
                    self.store.close()
                if self._owns_audit and isinstance(self.audit, SqliteAuditSink):
                    self.audit.close()
                if self._owns_approvals and isinstance(self.approvals, SqliteApprovalQueue):
                    self.approvals.close()
                if self._owns_receipts:
                    self.receipts.close()

        async def _on_list_tools(
            ctx: Any, _params: types.PaginatedRequestParams | None
        ) -> types.ListToolsResult:
            self._active_sessions.add(ctx.session)
            tools = self.upstreams.list_mirrored_tools()
            if self.config.manifest_pinning or self.config.block_poisoned_manifests:
                mres = self.manifests.verify_tools(
                    tools,
                    check_pin=self.config.manifest_pinning,
                    check_poisoning=self.config.block_poisoned_manifests,
                )
                if not mres.ok:
                    blocked = {r["tool"] for r in mres.rug_pulls} | {
                        p["tool"] for p in mres.poisoned
                    }
                    await self.audit.record(
                        AuditRecord(
                            ts=self._clock(),
                            tool="tools/list",
                            effect_class=EffectClass.READ.value,
                            classification_source="manifest",
                            decision="MANIFEST_VIOLATION",
                            mode=self.config.mode.value,
                            upstream_status="blocked",
                            latency_ms=0.0,
                            is_error=True,
                            tenant=self.config.tenant,
                            session=self._session_id_for(ctx.session),
                            result_redacted=self._redact_json(
                                {"rug_pulls": mres.rug_pulls, "poisoned": mres.poisoned}
                            ),
                        )
                    )
                    tools = [t for t in tools if t.name not in blocked]
            return types.ListToolsResult(tools=tools)

        async def _on_call_tool(
            ctx: Any, params: types.CallToolRequestParams
        ) -> types.CallToolResult:
            self._active_sessions.add(ctx.session)
            if params.meta is None:
                meta: dict[str, Any] = {}
            elif isinstance(params.meta, dict):
                meta = dict(params.meta)
            else:
                meta = params.meta.model_dump()
            run_id = meta.get("ablate/run_id")
            call_ctx = CallContext(
                tenant=self.config.tenant,
                session_id=self._session_id_for(ctx.session),
                run_id=str(run_id) if run_id else None,
                intent_repeat=bool(meta.get("ablate/intent_repeat", False)),
            )
            return await self.handle_call_tool(params.name, params.arguments, call_ctx=call_ctx)

        async def _on_list_resources(
            ctx: Any, _params: types.PaginatedRequestParams | None
        ) -> types.ListResourcesResult:
            self._active_sessions.add(ctx.session)
            return await self.upstreams.list_resources()

        async def _on_list_resource_templates(
            ctx: Any, _params: types.PaginatedRequestParams | None
        ) -> types.ListResourceTemplatesResult:
            self._active_sessions.add(ctx.session)
            return await self.upstreams.list_resource_templates()

        async def _on_read_resource(
            ctx: Any, params: types.ReadResourceRequestParams
        ) -> types.ReadResourceResult:
            self._active_sessions.add(ctx.session)
            try:
                return await self.upstreams.read_resource(str(params.uri))
            except KeyError as exc:
                raise MCPError(
                    types.ErrorData(code=types.INVALID_PARAMS, message=str(exc))
                ) from exc

        async def _on_list_prompts(
            ctx: Any, _params: types.PaginatedRequestParams | None
        ) -> types.ListPromptsResult:
            self._active_sessions.add(ctx.session)
            return await self.upstreams.list_prompts()

        async def _on_get_prompt(
            ctx: Any, params: types.GetPromptRequestParams
        ) -> types.GetPromptResult:
            self._active_sessions.add(ctx.session)
            try:
                return await self.upstreams.get_prompt(params.name, arguments=params.arguments)
            except KeyError as exc:
                raise MCPError(
                    types.ErrorData(code=types.INVALID_PARAMS, message=str(exc))
                ) from exc

        return Server(
            name="ablate-guard",
            version="0.1.0",
            instructions="Ablate Guard MCP safety proxy.",
            lifespan=_lifespan,
            on_list_tools=_on_list_tools,
            on_call_tool=_on_call_tool,
            on_list_resources=_on_list_resources,
            on_list_resource_templates=_on_list_resource_templates,
            on_read_resource=_on_read_resource,
            on_list_prompts=_on_list_prompts,
            on_get_prompt=_on_get_prompt,
        )

    async def handle_call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        *,
        call_ctx: CallContext | None = None,
    ) -> types.CallToolResult:
        """Execute the pipeline: classify -> identify -> fence -> execute -> audit."""
        t0 = time.perf_counter()
        resolved = self.upstreams.resolve_tool(tool_name)
        tool_obj = resolved[1].tool if resolved is not None else None
        classification = classify_tool(tool_name, tool_obj, self.config)
        mode = self.config.mode_for_tool(tool_name)
        ctx = call_ctx if call_ctx is not None else CallContext(tenant=self.config.tenant)

        if resolved is None:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            await self.audit.record(
                AuditRecord(
                    ts=self._clock(),
                    tool=tool_name,
                    effect_class=classification.effect.value,
                    classification_source=classification.source.value,
                    decision="ERROR_UNKNOWN_TOOL",
                    mode=mode.value,
                    upstream_status="not_found",
                    latency_ms=latency_ms,
                    is_error=True,
                    tenant=ctx.tenant,
                    session=ctx.session_id,
                    run_id=ctx.run_id,
                    args_redacted=self._redact_json(arguments or {}),
                )
            )
            raise MCPError(code=types.INVALID_PARAMS, message=f"Unknown tool: {tool_name}")

        if self.config.manifest_pinning or self.config.block_poisoned_manifests:
            mres = self.manifests.verify_tool(
                resolved[1].tool,
                check_pin=self.config.manifest_pinning,
                check_poisoning=self.config.block_poisoned_manifests,
            )
            if not mres.ok:
                latency_ms = (time.perf_counter() - t0) * 1000.0
                reason = (
                    f"Manifest rug-pull detected for '{tool_name}'."
                    if mres.rug_pulls
                    else f"Poisoned metadata detected in tool '{tool_name}'."
                )
                await self.audit.record(
                    AuditRecord(
                        ts=self._clock(),
                        tool=tool_name,
                        effect_class=classification.effect.value,
                        classification_source="manifest",
                        decision="MANIFEST_VIOLATION",
                        mode=mode.value,
                        upstream_status="blocked",
                        latency_ms=latency_ms,
                        is_error=True,
                        tenant=ctx.tenant,
                        session=ctx.session_id,
                        run_id=ctx.run_id,
                        result_redacted=self._redact_json(
                            {"rug_pulls": mres.rug_pulls, "poisoned": mres.poisoned}
                        ),
                    )
                )
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=reason)],
                    is_error=True,
                    meta={
                        "ablate/decision": "DENY",
                        "ablate/error": "manifest_violation",
                    },
                )

        # READ calls bypass the fence and return verbatim (byte-identical to direct).
        if classification.effect == EffectClass.READ:
            return await self._forward_read(tool_name, arguments, ctx, classification, mode, t0)

        async def _exec_upstream() -> types.CallToolResult:
            return await self.upstreams.call_tool(tool_name, arguments)

        async def _call_read(read_tool: str, read_args: dict[str, Any]) -> types.CallToolResult:
            return await self.upstreams.call_tool(read_tool, read_args)

        lookups = LookupCache(
            _call_read,
            timeout_seconds=self.config.lookup_timeout_seconds,
        )

        async def _eval_policy(is_repeat: bool) -> PolicyResult:
            eval_ctx = EvaluationContext(
                tool_name=tool_name,
                effect_class=classification.effect,
                arguments=dict(arguments or {}),
                call_ctx=ctx,
                now=self._clock(),
                store=self.store,
                lookups=lookups,
                is_repeat_of_committed=is_repeat,
                provenance=self.provenance,
            )
            return await self.policy_engine.evaluate(eval_ctx)

        try:
            fence_res = await self.fence.execute(
                tool_name=tool_name,
                effect_class=classification.effect,
                arguments=arguments,
                ctx=ctx,
                executor=_exec_upstream,
                read_caller=_call_read,
                policy_evaluator=_eval_policy if self.config.policies else None,
            )
        except TimeoutError:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            timeout_s = self.config.timeout_for_tool(tool_name, resolved[1].timeout_seconds)
            args_redacted = self._redact_json(arguments or {})
            await self.audit.record(
                AuditRecord(
                    ts=self._clock(),
                    tool=tool_name,
                    effect_class=classification.effect.value,
                    classification_source=classification.source.value,
                    decision="UPSTREAM_TIMEOUT",
                    mode=mode.value,
                    upstream_status="timeout",
                    latency_ms=latency_ms,
                    is_error=True,
                    tenant=ctx.tenant,
                    session=ctx.session_id,
                    run_id=ctx.run_id,
                    args_redacted=args_redacted,
                )
            )
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=(
                            f"Upstream tool '{tool_name}' timed out after {timeout_s:.1f}s. "
                            "Ablate Guard did not automatically retry the call."
                        ),
                    )
                ],
                is_error=True,
                meta={
                    "ablate/effect_class": classification.effect.value,
                    "ablate/classification_source": classification.source.value,
                    "ablate/mode": mode.value,
                    "ablate/error": "upstream_timeout",
                },
            )
        except MCPError as exc:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            args_redacted = self._redact_json(arguments or {})
            await self.audit.record(
                AuditRecord(
                    ts=self._clock(),
                    tool=tool_name,
                    effect_class=classification.effect.value,
                    classification_source=classification.source.value,
                    decision="UPSTREAM_JSONRPC_ERROR",
                    mode=mode.value,
                    upstream_status=f"jsonrpc_error:{exc.error.code}",
                    latency_ms=latency_ms,
                    is_error=True,
                    tenant=ctx.tenant,
                    session=ctx.session_id,
                    run_id=ctx.run_id,
                    args_redacted=args_redacted,
                )
            )
            raise

        latency_ms = (time.perf_counter() - t0) * 1000.0
        result = fence_res.call_result
        args_redacted = self._redact_json(arguments or {})
        result_payload = (
            result.structured_content
            if result.structured_content is not None
            else [getattr(b, "text", str(b)) for b in result.content]
        )
        result_redacted = self._redact_json(result_payload)
        now_ts = self._clock()
        audit_entry = AuditRecord(
            ts=now_ts,
            tool=tool_name,
            effect_class=classification.effect.value,
            classification_source=classification.source.value,
            decision=fence_res.decision,
            mode=mode.value,
            upstream_status="suppressed"
            if fence_res.suppressed
            else (
                "blocked"
                if fence_res.decision
                in ("DENY", "HOLD", "DENIED_STORE_ERROR", "BLOCKED_RESOURCE_LOCK")
                else ("tool_error" if result.is_error else "ok")
            ),
            latency_ms=latency_ms,
            is_error=bool(result.is_error),
            identity=fence_res.identity.identity,
            rule_ids=list(fence_res.rule_ids),
            would_have=fence_res.would_have,
            tenant=ctx.tenant,
            session=ctx.session_id,
            run_id=ctx.run_id,
            args_redacted=args_redacted,
            result_redacted=result_redacted,
            approver=fence_res.approver,
        )
        await self.audit.record(audit_entry)
        receipt = build_receipt(
            ts=now_ts,
            tenant=ctx.tenant,
            session=ctx.session_id,
            run_id=ctx.run_id,
            tool=tool_name,
            effect_class=classification.effect.value,
            effect_identity=fence_res.identity.identity,
            resource_key=fence_res.identity.resource_key,
            args_hash=fence_res.identity.args_hash,
            state_before=fence_res.state_before,
            state_after=fence_res.state_after or fence_res.decision,
            decision=fence_res.decision,
            rule_ids=fence_res.rule_ids,
            approver=fence_res.approver,
            evidence_hash=fence_res.evidence_hash,
            evidence_summary=fence_res.evidence_summary,
        )
        self.receipts.append(receipt)

        merged_meta = dict(result.meta or {})
        merged_meta["ablate/effect_class"] = classification.effect.value
        merged_meta["ablate/classification_source"] = classification.source.value
        merged_meta["ablate/mode"] = mode.value
        merged_meta.setdefault("ablate/identity", fence_res.identity.identity)
        merged_meta["ablate/receipt_id"] = receipt.receipt_id
        merged_meta["ablate/receipt_hash"] = receipt.receipt_hash
        if fence_res.identity.resource_key:
            merged_meta.setdefault("ablate/resource_key", fence_res.identity.resource_key)
        if fence_res.rule_ids:
            merged_meta.setdefault("ablate/rule_ids", list(fence_res.rule_ids))
        if fence_res.suppressed:
            merged_meta["ablate/suppressed"] = True
        if fence_res.would_have is not None:
            merged_meta["ablate/would_have"] = fence_res.would_have
        return result.model_copy(update={"meta": merged_meta})

    async def _forward_read(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        ctx: CallContext,
        classification: Any,
        mode: Any,
        t0: float,
    ) -> types.CallToolResult:
        args_redacted = self._redact_json(arguments or {})
        try:
            upstream_result = await self.upstreams.call_tool(tool_name, arguments)
        except TimeoutError:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            await self.audit.record(
                AuditRecord(
                    ts=self._clock(),
                    tool=tool_name,
                    effect_class=classification.effect.value,
                    classification_source=classification.source.value,
                    decision="UPSTREAM_TIMEOUT",
                    mode=mode.value,
                    upstream_status="timeout",
                    latency_ms=latency_ms,
                    is_error=True,
                    tenant=ctx.tenant,
                    session=ctx.session_id,
                    run_id=ctx.run_id,
                    args_redacted=args_redacted,
                )
            )
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=f"Upstream read tool '{tool_name}' timed out.",
                    )
                ],
                is_error=True,
            )
        except MCPError as exc:
            latency_ms = (time.perf_counter() - t0) * 1000.0
            await self.audit.record(
                AuditRecord(
                    ts=self._clock(),
                    tool=tool_name,
                    effect_class=classification.effect.value,
                    classification_source=classification.source.value,
                    decision="UPSTREAM_JSONRPC_ERROR",
                    mode=mode.value,
                    upstream_status=f"jsonrpc_error:{exc.error.code}",
                    latency_ms=latency_ms,
                    is_error=True,
                    tenant=ctx.tenant,
                    session=ctx.session_id,
                    run_id=ctx.run_id,
                    args_redacted=args_redacted,
                )
            )
            raise

        latency_ms = (time.perf_counter() - t0) * 1000.0
        if self._provenance_active() and not upstream_result.is_error:
            prov_scope = (
                f"run:{ctx.tenant}:{ctx.run_id}" if ctx.run_id else f"tenant:{ctx.tenant}"
            )
            self.provenance.ingest_result(
                prov_scope,
                tool_name,
                upstream_result,
                untrusted=self._is_untrusted_tool(tool_name),
            )
        await self.audit.record(
            AuditRecord(
                ts=self._clock(),
                tool=tool_name,
                effect_class=classification.effect.value,
                classification_source=classification.source.value,
                decision="FORWARDED",
                mode=mode.value,
                upstream_status="tool_error" if upstream_result.is_error else "ok",
                latency_ms=latency_ms,
                is_error=bool(upstream_result.is_error),
                tenant=ctx.tenant,
                session=ctx.session_id,
                run_id=ctx.run_id,
                args_redacted=args_redacted,
            )
        )
        return upstream_result

    async def run_stdio(self) -> None:
        """Run Guard as a stdio MCP server."""
        async with stdio_server() as (read_stream, write_stream):
            init_opts = self.server.create_initialization_options()
            await self.server.run(read_stream, write_stream, init_opts)

    def streamable_http_app(
        self, *, host: str = "127.0.0.1", streamable_http_path: str = "/mcp"
    ) -> Starlette:
        """Return a Starlette ASGI app serving Guard over Streamable HTTP."""
        return self.server.streamable_http_app(
            host=host, streamable_http_path=streamable_http_path
        )
