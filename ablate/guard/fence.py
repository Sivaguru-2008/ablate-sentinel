"""Exactly-once execution fence for Ablate Guard (M3).

Ports the state-machine semantics of `agent-fence`
(`github.com/Sivaguru-2008/agent-runtime`, `agent-fence/src/fence.ts`,
`docs/specs/fence-protocol.md`, `docs/specs/fence-state-machine.md`) to Python,
with one deliberate safety difference:

# DECISION: Unlike `agent-fence` (which defaults to fail-open on storage errors),
# Ablate Guard fails CLOSED for tools classified IRREVERSIBLE (Section 0.3 rule 5).
# A fence store error on an IRREVERSIBLE call denies execution rather than risking
# duplicate money movement.

State machine (Section 2.3):
    PENDING -> EXECUTING -> COMMITTED | FAILED | AMBIGUOUS
    AMBIGUOUS -> RECONCILED_COMMITTED | RECONCILED_FAILED
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from mcp import MCPError, types

from ablate.guard.approvals import ApprovalQueue, ApprovalRecord, ApprovalStatus
from ablate.guard.config import EffectClass, GuardConfig, GuardMode
from ablate.guard.identity import CallContext, EffectIdentity, compute_effect_identity
from ablate.guard.policy.engine import PolicyResult
from ablate.guard.policy.rules import PolicyDecision
from ablate.guard.reconcile import ReadToolCaller, ReconcileOutcome, reconcile_effect
from ablate.guard.redact import redact_payload
from ablate.guard.store.base import (
    AcquireOutcome,
    EffectRecord,
    EffectState,
    Store,
    StoreError,
)

logger = logging.getLogger(__name__)

UpstreamExecutor = Callable[[], Awaitable[types.CallToolResult]]
PolicyEvaluator = Callable[[bool], Awaitable[PolicyResult]]


@dataclass(frozen=True)
class FenceResult:
    call_result: types.CallToolResult
    decision: str
    identity: EffectIdentity
    suppressed: bool = False
    would_have: str | None = None
    rule_ids: tuple[str, ...] = ()
    approver: str | None = None
    state_before: str | None = None
    state_after: str | None = None
    evidence_hash: str | None = None
    evidence_summary: str | None = None


def _serialize_call_result(res: types.CallToolResult) -> str:
    return res.model_dump_json(by_alias=True)


def _deserialize_call_result(raw: str) -> types.CallToolResult:
    return types.CallToolResult.model_validate_json(raw)


def _result_from_reconciled_record(record: dict[str, Any]) -> types.CallToolResult:
    text = json.dumps(record, sort_keys=True)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=record,
        is_error=False,
    )


_AMBIGUOUS_ERROR_MARKERS = (
    "timeout",
    "timed out",
    "error executing tool",
    "connection reset",
    "502",
    "503",
    "504",
)


def _is_ambiguous_tool_error(res: types.CallToolResult) -> bool:
    """Detect upstream timeout or opaque server errors whose commit outcome is unknown."""
    if not res.is_error:
        return False
    for block in res.content:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            lowered = text.lower()
            if any(marker in lowered for marker in _AMBIGUOUS_ERROR_MARKERS):
                return True
    return False


class Fence:
    """Transactional idempotency fence with concurrency wait and reconciliation."""

    def __init__(
        self,
        store: Store,
        config: GuardConfig,
        *,
        approvals: ApprovalQueue | None = None,
        clock: Callable[[], float] | None = None,
        poll_interval_seconds: float = 0.02,
    ) -> None:
        self.store = store
        self.config = config
        self.approvals = approvals
        self._clock = clock if clock is not None else time.time
        self._poll_interval = poll_interval_seconds

    def initialize(self) -> None:
        now = self._clock()
        self.store.initialize(now)
        recovered = self.store.recover_stale_executing(now, self.config.inflight_wait_seconds)
        if recovered:
            logger.warning(
                "Recovered %d stale in-flight effect(s) to AMBIGUOUS on startup", recovered
            )

    def _resource_lock_enabled(self, effect_class: EffectClass, effect_id: EffectIdentity) -> bool:
        return (
            self.config.sentinel_resource_lock
            and effect_class == EffectClass.IRREVERSIBLE
            and effect_id.resource_key is not None
            and hasattr(self.store, "acquire_resource_lock")
            and hasattr(self.store, "update_resource_lock")
        )

    def _update_lock_safe(
        self,
        effect_class: EffectClass,
        effect_id: EffectIdentity,
        state: EffectState,
        now: float,
        note: str | None = None,
    ) -> None:
        if not self._resource_lock_enabled(effect_class, effect_id):
            return
        try:
            self.store.update_resource_lock(  # type: ignore[attr-defined]
                resource_key=effect_id.resource_key,
                effect_identity=effect_id.identity,
                state=state,
                now=now,
                note=note,
            )
        except StoreError:
            logger.warning(
                "Failed updating resource lock %s to %s", effect_id.resource_key, state.value
            )

    def _resource_locked_result(
        self,
        tool_name: str,
        effect_id: EffectIdentity,
        conflict: dict[str, Any],
    ) -> FenceResult:
        conflict_state = str(conflict.get("state", "AMBIGUOUS"))
        conflict_id = str(conflict.get("effect_identity", "unknown"))
        msg = (
            f"Ablate Sentinel blocked '{tool_name}' because target resource already has an "
            f"unresolved {conflict_state} operation (effect={conflict_id[:12]}...). "
            "Argument-drifted or concurrent retries are blocked until reconciliation or "
            "human review completes."
        )
        res = types.CallToolResult(
            content=[types.TextContent(type="text", text=msg)],
            is_error=True,
            meta={
                "ablate/decision": "BLOCKED_RESOURCE_LOCK",
                "ablate/error": "RESOURCE_LOCK_CONFLICT",
                "ablate/identity": effect_id.identity,
                "ablate/resource_key": effect_id.resource_key,
                "ablate/conflict_identity": conflict_id,
                "ablate/conflict_state": conflict_state,
            },
        )
        return FenceResult(
            call_result=res,
            decision="BLOCKED_RESOURCE_LOCK",
            identity=effect_id,
            state_before=conflict_state,
            state_after=conflict_state,
            evidence_summary=f"resource_lock conflict with {conflict_id[:12]} ({conflict_state})",
        )

    async def execute(
        self,
        *,
        tool_name: str,
        effect_class: EffectClass,
        arguments: dict[str, Any] | None,
        ctx: CallContext,
        executor: UpstreamExecutor,
        read_caller: ReadToolCaller | None = None,
        policy_evaluator: PolicyEvaluator | None = None,
    ) -> FenceResult:
        """Run a non-READ tool call through the transactional idempotency fence."""
        raw_args = dict(arguments or {})
        effect_id = compute_effect_identity(tool_name, raw_args, ctx, self.config)
        mode = self.config.mode_for_tool(tool_name)
        suppress_in_shadow = self.config.shadow_still_suppress_duplicates

        try:
            acquired = self.store.acquire_effect(
                effect_id,
                now=self._clock(),
                inflight_wait_seconds=self.config.inflight_wait_seconds,
            )
        except StoreError as exc:
            return await self._handle_store_error(
                exc=exc,
                tool_name=tool_name,
                effect_class=effect_class,
                effect_id=effect_id,
                mode=mode,
                executor=executor,
            )

        if acquired.outcome == AcquireOutcome.DUPLICATE_COMMITTED:
            if ctx.intent_repeat and policy_evaluator is not None:
                repeat_policy = await policy_evaluator(True)
                if repeat_policy.enforced_decision == PolicyDecision.DENY:
                    return self._policy_blocked_result(repeat_policy, effect_id)
                if repeat_policy.enforced_decision == PolicyDecision.HOLD:
                    approved, blocked, approver = await self._resolve_hold_approval(
                        policy_res=repeat_policy,
                        effect_id=effect_id,
                        tool_name=tool_name,
                        raw_args=raw_args,
                    )
                    if not approved:
                        assert blocked is not None
                        return blocked
                    # Approved intentional repeat -> transition COMMITTED -> PENDING(attempt+1)
                    # before executing (fixes November StoreError bug).
                    repeat_record = acquired.record
                    if hasattr(self.store, "prepare_intentional_repeat"):
                        now = self._clock()
                        repeat_record = self.store.prepare_intentional_repeat(  # type: ignore[attr-defined]
                            effect_id.identity,
                            now=now,
                            expires_at=now + effect_id.window_seconds,
                        )
                    exec_res = await self._execute_acquired(
                        record=repeat_record,
                        tool_name=tool_name,
                        effect_class=effect_class,
                        effect_id=effect_id,
                        executor=executor,
                    )
                    return FenceResult(
                        call_result=exec_res.call_result,
                        decision=exec_res.decision,
                        identity=exec_res.identity,
                        suppressed=exec_res.suppressed,
                        would_have=exec_res.would_have,
                        rule_ids=tuple(repeat_policy.rule_ids),
                        approver=approver,
                        state_before=EffectState.COMMITTED.value,
                        state_after=exec_res.state_after,
                    )
            return await self._handle_duplicate(
                record=acquired.record,
                effect_id=effect_id,
                mode=mode,
                suppress_in_shadow=suppress_in_shadow,
                executor=executor,
            )

        if acquired.outcome == AcquireOutcome.IN_FLIGHT:
            waited = await self._wait_for_inflight(effect_id.identity)
            if waited is None:
                return self._inflight_timeout_result(tool_name, effect_id)
            if waited.state in (EffectState.COMMITTED, EffectState.RECONCILED_COMMITTED):
                return await self._handle_duplicate(
                    record=waited,
                    effect_id=effect_id,
                    mode=mode,
                    suppress_in_shadow=suppress_in_shadow,
                    executor=executor,
                )
            if waited.state in (EffectState.FAILED, EffectState.RECONCILED_FAILED):
                # Previous attempt definitely failed -> re-enter acquire for a fresh attempt.
                return await self.execute(
                    tool_name=tool_name,
                    effect_class=effect_class,
                    arguments=raw_args,
                    ctx=ctx,
                    executor=executor,
                    read_caller=read_caller,
                    policy_evaluator=policy_evaluator,
                )
            # Still AMBIGUOUS after wait -> fall through to reconciliation.
            acquired_record = waited
            outcome = AcquireOutcome.AMBIGUOUS
        else:
            acquired_record = acquired.record
            outcome = acquired.outcome

        if outcome == AcquireOutcome.AMBIGUOUS:
            return await self._handle_ambiguous(
                record=acquired_record,
                tool_name=tool_name,
                effect_class=effect_class,
                raw_args=raw_args,
                effect_id=effect_id,
                ctx=ctx,
                mode=mode,
                suppress_in_shadow=suppress_in_shadow,
                executor=executor,
                read_caller=read_caller,
                policy_evaluator=policy_evaluator,
            )

        # ACQUIRED (PENDING) -> evaluate policy before executing upstream.
        return await self._evaluate_and_execute_acquired(
            record=acquired_record,
            tool_name=tool_name,
            effect_class=effect_class,
            raw_args=raw_args,
            effect_id=effect_id,
            executor=executor,
            policy_evaluator=policy_evaluator,
        )

    def _policy_blocked_result(
        self,
        policy_res: PolicyResult,
        effect_id: EffectIdentity,
        *,
        approval_id: str | None = None,
    ) -> FenceResult:
        is_deny = policy_res.enforced_decision == PolicyDecision.DENY
        decision_str = "DENY" if is_deny else "HOLD"
        msg = policy_res.format_agent_message()
        if not is_deny and approval_id is not None:
            msg = f"{msg} (approval_id={approval_id})"
        structured = (
            None
            if is_deny
            else {
                "status": "pending_approval",
                "decision": "HOLD",
                "approval_id": approval_id,
                "rule_ids": policy_res.rule_ids,
                "message": msg,
                "identity": effect_id.identity,
            }
        )
        res = types.CallToolResult(
            content=[types.TextContent(type="text", text=msg)],
            structured_content=structured,
            is_error=is_deny,
            meta={
                "ablate/decision": decision_str,
                "ablate/rule_ids": policy_res.rule_ids,
                "ablate/findings": [f.to_dict() for f in policy_res.findings],
                "ablate/identity": effect_id.identity,
                **({"ablate/approval_id": approval_id} if approval_id is not None else {}),
            },
        )
        return FenceResult(
            call_result=res,
            decision=decision_str,
            identity=effect_id,
            rule_ids=tuple(policy_res.rule_ids),
        )

    def _approval_denied_result(
        self,
        rec: ApprovalRecord,
        effect_id: EffectIdentity,
        rule_ids: tuple[str, ...] = (),
    ) -> FenceResult:
        reason = (
            f"Approval '{rec.id}' for '{rec.tool}' was {rec.status.value.lower()} "
            f"(by {rec.decided_by or 'system'})."
        )
        res = types.CallToolResult(
            content=[types.TextContent(type="text", text=reason)],
            is_error=True,
            meta={
                "ablate/decision": "DENY",
                "ablate/approval_id": rec.id,
                "ablate/approval_status": rec.status.value,
                "ablate/identity": effect_id.identity,
            },
        )
        return FenceResult(
            call_result=res,
            decision="DENY",
            identity=effect_id,
            rule_ids=rule_ids,
            approver=rec.decided_by,
        )

    async def _resolve_hold_approval(
        self,
        *,
        policy_res: PolicyResult,
        effect_id: EffectIdentity,
        tool_name: str,
        raw_args: dict[str, Any],
    ) -> tuple[bool, FenceResult | None, str | None]:
        if self.approvals is None:
            return False, self._policy_blocked_result(policy_res, effect_id), None

        now = self._clock()
        approved, existing = self.approvals.consume_if_approved(effect_id.identity, now=now)
        if approved:
            return True, None, existing.decided_by if existing else None
        if existing is not None and existing.status in (
            ApprovalStatus.REJECTED,
            ApprovalStatus.EXPIRED,
        ):
            return (
                False,
                self._approval_denied_result(existing, effect_id, tuple(policy_res.rule_ids)),
                existing.decided_by,
            )

        args_redacted = json.dumps(
            redact_payload(raw_args, self.config.redact_fields),
            sort_keys=True,
        )
        rec = self.approvals.enqueue_or_get(
            identity=effect_id.identity,
            tool=tool_name,
            args_redacted=args_redacted,
            reasons=[f.reason for f in policy_res.findings],
            now=now,
            ttl_seconds=self.config.approval_ttl_seconds,
        )
        if rec.status in (ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED):
            return (
                False,
                self._approval_denied_result(rec, effect_id, tuple(policy_res.rule_ids)),
                rec.decided_by,
            )

        if self.config.approval_wait_seconds > 0:
            deadline = time.monotonic() + self.config.approval_wait_seconds
            while time.monotonic() < deadline:
                sleep_for = min(self._poll_interval, max(0.0, deadline - time.monotonic()))
                if sleep_for > 0:
                    await asyncio.sleep(sleep_for)
                approved2, rec2 = self.approvals.consume_if_approved(
                    effect_id.identity, now=self._clock()
                )
                if approved2:
                    return True, None, rec2.decided_by if rec2 else None
                if rec2 is not None and rec2.status in (
                    ApprovalStatus.REJECTED,
                    ApprovalStatus.EXPIRED,
                ):
                    return (
                        False,
                        self._approval_denied_result(rec2, effect_id, tuple(policy_res.rule_ids)),
                        rec2.decided_by,
                    )

        return (
            False,
            self._policy_blocked_result(policy_res, effect_id, approval_id=rec.id),
            None,
        )

    async def _evaluate_and_execute_acquired(
        self,
        *,
        record: EffectRecord,
        tool_name: str,
        effect_class: EffectClass,
        raw_args: dict[str, Any],
        effect_id: EffectIdentity,
        executor: UpstreamExecutor,
        policy_evaluator: PolicyEvaluator | None,
    ) -> FenceResult:
        would_have: str | None = None
        rule_ids: tuple[str, ...] = ()
        approver: str | None = None
        # Sentinel Drift Shield: acquire resource-level lock before policy/upstream
        # so an argument-drifted or concurrent retry against an unresolved resource
        # cannot slip past the exact-identity fence.
        if (
            self._resource_lock_enabled(effect_class, effect_id)
            and self.config.mode_for_tool(tool_name) == GuardMode.ENFORCE
        ):
            now_lock = self._clock()
            lock_deadline = now_lock + self.config.sentinel_resource_lock_wait_seconds
            lock_ok = False
            conflict: dict[str, Any] | None = None
            while True:
                now_lock = self._clock()
                try:
                    lock_ok, conflict = self.store.acquire_resource_lock(  # type: ignore[attr-defined]
                        resource_key=effect_id.resource_key,
                        tool=tool_name,
                        scope_key=effect_id.scope_key,
                        effect_identity=effect_id.identity,
                        args_hash=effect_id.args_hash,
                        now=now_lock,
                        expires_at=now_lock + max(self.config.inflight_wait_seconds * 2.0, 30.0),
                    )
                except StoreError as exc:
                    return await self._handle_store_error(
                        exc=exc,
                        tool_name=tool_name,
                        effect_class=effect_class,
                        effect_id=effect_id,
                        mode=self.config.mode_for_tool(tool_name),
                        executor=executor,
                    )
                if lock_ok or conflict is None:
                    break
                # Only wait for in-flight EXECUTING locks when caller explicitly opts in.
                # AMBIGUOUS locks always fail closed immediately.
                if (
                    conflict.get("state") == "EXECUTING"
                    and self.config.sentinel_resource_lock_wait_seconds > 0
                    and self._clock() < lock_deadline
                ):
                    await asyncio.sleep(0.05)
                    continue
                break
            if not lock_ok and conflict is not None:
                # Release our pending effect row as FAILED so it never sticks as stale.
                self.store.mark_failed(
                    effect_id.identity,
                    record.attempt,
                    error=f"Blocked by Sentinel resource lock ({conflict.get('state')})",
                    now=now_lock,
                )
                return self._resource_locked_result(tool_name, effect_id, conflict)

        if policy_evaluator is not None:
            policy_res = await policy_evaluator(False)
            rule_ids = tuple(policy_res.rule_ids)
            would_have = policy_res.would_have
            if policy_res.enforced_decision == PolicyDecision.DENY:
                now_fail = self._clock()
                self.store.mark_failed(
                    effect_id.identity,
                    record.attempt,
                    error=f"Policy DENY: {','.join(rule_ids)}",
                    now=now_fail,
                )
                self._update_lock_safe(
                    effect_class, effect_id, EffectState.FAILED, now_fail, note="Policy DENY"
                )
                return self._policy_blocked_result(policy_res, effect_id)
            if policy_res.enforced_decision == PolicyDecision.HOLD:
                approved, blocked_res, approver = await self._resolve_hold_approval(
                    policy_res=policy_res,
                    effect_id=effect_id,
                    tool_name=tool_name,
                    raw_args=raw_args,
                )
                if not approved:
                    assert blocked_res is not None
                    now_fail = self._clock()
                    self.store.mark_failed(
                        effect_id.identity,
                        record.attempt,
                        error=f"Policy {blocked_res.decision}: {','.join(rule_ids)}",
                        now=now_fail,
                    )
                    self._update_lock_safe(
                        effect_class,
                        effect_id,
                        EffectState.FAILED,
                        now_fail,
                        note=f"Policy {blocked_res.decision}",
                    )
                    return blocked_res

        exec_res = await self._execute_acquired(
            record=record,
            tool_name=tool_name,
            effect_class=effect_class,
            effect_id=effect_id,
            executor=executor,
        )
        if would_have is not None or rule_ids or approver is not None:
            return FenceResult(
                call_result=exec_res.call_result,
                decision=exec_res.decision,
                identity=exec_res.identity,
                suppressed=exec_res.suppressed,
                would_have=would_have or exec_res.would_have,
                rule_ids=rule_ids,
                approver=approver,
            )
        return exec_res

    async def _handle_store_error(
        self,
        *,
        exc: StoreError,
        tool_name: str,
        effect_class: EffectClass,
        effect_id: EffectIdentity,
        mode: GuardMode,
        executor: UpstreamExecutor,
    ) -> FenceResult:
        logger.error("Fence store error on %s (%s): %s", tool_name, effect_class.value, exc)
        # DECISION: Fail closed on IRREVERSIBLE calls in enforce mode (Section 0.3 rule 5).
        if effect_class == EffectClass.IRREVERSIBLE and mode == GuardMode.ENFORCE:
            err_res = types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=(
                            f"Ablate Guard denied irreversible call '{tool_name}' because the "
                            "fence store is unavailable (fail-closed safety policy)."
                        ),
                    )
                ],
                is_error=True,
                meta={
                    "ablate/decision": "DENIED_STORE_ERROR",
                    "ablate/error": "FENCE_STORE_ERROR",
                    "ablate/identity": effect_id.identity,
                },
            )
            return FenceResult(
                call_result=err_res,
                decision="DENIED_STORE_ERROR",
                identity=effect_id,
            )
        # Non-irreversible or shadow mode: forward upstream.
        upstream_res = await executor()
        return FenceResult(
            call_result=upstream_res,
            decision="FORWARDED_STORE_DEGRADED",
            identity=effect_id,
            would_have="DENY" if effect_class == EffectClass.IRREVERSIBLE else None,
        )

    async def _handle_duplicate(
        self,
        *,
        record: EffectRecord,
        effect_id: EffectIdentity,
        mode: GuardMode,
        suppress_in_shadow: bool,
        executor: UpstreamExecutor,
    ) -> FenceResult:
        if mode == GuardMode.SHADOW and not suppress_in_shadow:
            upstream_res = await executor()
            return FenceResult(
                call_result=upstream_res,
                decision="SHADOW_WOULD_SUPPRESS",
                identity=effect_id,
                suppressed=False,
                would_have="SUPPRESS",
            )

        assert record.result_json is not None
        stored = _deserialize_call_result(record.result_json)
        merged_meta = dict(stored.meta or {})
        merged_meta["ablate/suppressed"] = True
        merged_meta["ablate/decision"] = "SUPPRESSED_DUPLICATE"
        merged_meta["ablate/identity"] = effect_id.identity
        merged_meta["ablate/attempt"] = record.attempt
        return FenceResult(
            call_result=stored.model_copy(update={"meta": merged_meta}),
            decision="SUPPRESSED_DUPLICATE",
            identity=effect_id,
            suppressed=True,
        )

    async def _wait_for_inflight(self, identity: str) -> EffectRecord | None:
        deadline = time.monotonic() + self.config.inflight_wait_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(self._poll_interval)
            rec = self.store.get_effect(identity)
            if rec is None:
                return None
            if rec.state not in (EffectState.PENDING, EffectState.EXECUTING):
                return rec
        return None

    def _inflight_timeout_result(
        self, tool_name: str, effect_id: EffectIdentity
    ) -> FenceResult:
        res = types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=(
                        f"An identical call to '{tool_name}' is already in flight and did not "
                        "finish within inflight_wait. Retry later; Ablate Guard prevented "
                        "duplicate execution."
                    ),
                )
            ],
            is_error=True,
            meta={
                "ablate/decision": "INFLIGHT_TIMEOUT",
                "ablate/error": "inflight_timeout",
                "ablate/retryable": True,
                "ablate/identity": effect_id.identity,
            },
        )
        return FenceResult(
            call_result=res,
            decision="INFLIGHT_TIMEOUT",
            identity=effect_id,
        )

    async def _handle_ambiguous(
        self,
        *,
        record: EffectRecord,
        tool_name: str,
        effect_class: EffectClass,
        raw_args: dict[str, Any],
        effect_id: EffectIdentity,
        ctx: CallContext,
        mode: GuardMode,
        suppress_in_shadow: bool,
        executor: UpstreamExecutor,
        read_caller: ReadToolCaller | None,
        policy_evaluator: PolicyEvaluator | None = None,
    ) -> FenceResult:
        tool_cfg = self.config.tools.get(tool_name)
        reconcile_cfg = tool_cfg.reconcile if tool_cfg is not None else None
        rec_result = await reconcile_effect(
            record, raw_args, reconcile_cfg, read_caller, now=self._clock()
        )

        if rec_result.outcome == ReconcileOutcome.COMMITTED and rec_result.matched_record:
            reconciled_call_res = _result_from_reconciled_record(rec_result.matched_record)
            now = self._clock()
            self.store.mark_reconciled_committed(
                effect_id.identity,
                _serialize_call_result(reconciled_call_res),
                now=now,
                expires_at=now + effect_id.window_seconds,
            )
            self._update_lock_safe(
                effect_class,
                effect_id,
                EffectState.RECONCILED_COMMITTED,
                now,
                note=rec_result.evidence_summary,
            )
            if mode == GuardMode.SHADOW and not suppress_in_shadow:
                upstream_res = await executor()
                return FenceResult(
                    call_result=upstream_res,
                    decision="SHADOW_WOULD_SUPPRESS",
                    identity=effect_id,
                    suppressed=False,
                    would_have="SUPPRESS",
                    state_before=EffectState.AMBIGUOUS.value,
                    state_after=EffectState.RECONCILED_COMMITTED.value,
                    evidence_hash=rec_result.evidence_hash,
                    evidence_summary=rec_result.evidence_summary,
                )
            merged_meta = dict(reconciled_call_res.meta or {})
            merged_meta["ablate/suppressed"] = True
            merged_meta["ablate/reconciled"] = True
            merged_meta["ablate/decision"] = "SUPPRESSED_RECONCILED"
            merged_meta["ablate/identity"] = effect_id.identity
            if rec_result.evidence_hash:
                merged_meta["ablate/evidence_hash"] = rec_result.evidence_hash
            return FenceResult(
                call_result=reconciled_call_res.model_copy(update={"meta": merged_meta}),
                decision="SUPPRESSED_RECONCILED",
                identity=effect_id,
                suppressed=True,
                state_before=EffectState.AMBIGUOUS.value,
                state_after=EffectState.RECONCILED_COMMITTED.value,
                evidence_hash=rec_result.evidence_hash,
                evidence_summary=rec_result.evidence_summary,
            )

        if rec_result.outcome == ReconcileOutcome.FAILED:
            now_fail = self._clock()
            self.store.mark_reconciled_failed(
                effect_id.identity,
                error=rec_result.reason,
                now=now_fail,
            )
            self._update_lock_safe(
                effect_class,
                effect_id,
                EffectState.RECONCILED_FAILED,
                now_fail,
                note=rec_result.evidence_summary,
            )
            # Proven absent upstream (and allowed by policy) -> acquire fresh attempt and execute.
            reacquired = self.store.acquire_effect(
                effect_id,
                now=self._clock(),
                inflight_wait_seconds=self.config.inflight_wait_seconds,
            )
            if reacquired.outcome == AcquireOutcome.ACQUIRED:
                return await self._evaluate_and_execute_acquired(
                    record=reacquired.record,
                    tool_name=tool_name,
                    effect_class=effect_class,
                    raw_args=raw_args,
                    effect_id=effect_id,
                    executor=executor,
                    policy_evaluator=policy_evaluator,
                )

        # UNSURE -> fail closed in enforce mode; log would_have in shadow mode.
        if mode == GuardMode.SHADOW and not suppress_in_shadow:
            upstream_res = await executor()
            return FenceResult(
                call_result=upstream_res,
                decision="SHADOW_WOULD_DENY_AMBIGUOUS",
                identity=effect_id,
                would_have="DENY",
            )

        res = types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=(
                        f"Previous attempt for '{tool_name}' ended in an ambiguous state "
                        f"and could not be reconciled ({rec_result.reason}). "
                        "Human review is required before retrying."
                    ),
                )
            ],
            is_error=True,
            meta={
                "ablate/decision": "AMBIGUOUS_NEEDS_REVIEW",
                "ablate/error": "AMBIGUOUS_NEEDS_REVIEW",
                "ablate/identity": effect_id.identity,
            },
        )
        return FenceResult(
            call_result=res,
            decision="AMBIGUOUS_NEEDS_REVIEW",
            identity=effect_id,
        )

    async def _execute_acquired(
        self,
        *,
        record: EffectRecord,
        tool_name: str,
        effect_class: EffectClass,
        effect_id: EffectIdentity,
        executor: UpstreamExecutor,
    ) -> FenceResult:
        now_exec = self._clock()
        try:
            self.store.mark_executing(effect_id.identity, record.attempt, now=now_exec)
        except StoreError as exc:
            return await self._handle_store_error(
                exc=exc,
                tool_name=tool_name,
                effect_class=effect_class,
                effect_id=effect_id,
                mode=self.config.mode_for_tool(tool_name),
                executor=executor,
            )
        self._update_lock_safe(effect_class, effect_id, EffectState.EXECUTING, now_exec)

        try:
            upstream_res = await executor()
        except TimeoutError as exc:
            now_amb = self._clock()
            self.store.mark_ambiguous(
                effect_id.identity,
                record.attempt,
                error=f"Upstream timeout: {exc}",
                now=now_amb,
            )
            self._update_lock_safe(
                effect_class, effect_id, EffectState.AMBIGUOUS, now_amb,
                note=f"Upstream timeout: {exc}"
            )
            raise
        except MCPError as exc:
            # Definite JSON-RPC error returned by upstream -> FAILED (allows retry).
            now_fail = self._clock()
            self.store.mark_failed(
                effect_id.identity,
                record.attempt,
                error=f"JSON-RPC error {exc.error.code}: {exc.error.message}",
                now=now_fail,
            )
            self._update_lock_safe(effect_class, effect_id, EffectState.FAILED, now_fail)
            raise
        except Exception as exc:
            # Unknown transport/runtime failure after send -> AMBIGUOUS (safe default).
            now_amb = self._clock()
            self.store.mark_ambiguous(
                effect_id.identity,
                record.attempt,
                error=f"Unexpected upstream error: {exc}",
                now=now_amb,
            )
            self._update_lock_safe(
                effect_class, effect_id, EffectState.AMBIGUOUS, now_amb, note=str(exc)
            )
            raise

        now = self._clock()
        if _is_ambiguous_tool_error(upstream_res):
            # Upstream returned a timeout error inside the tool result (e.g.
            # fake billing server's `timeout_after_commit` fault) -> AMBIGUOUS!
            self.store.mark_ambiguous(
                effect_id.identity,
                record.attempt,
                error="Upstream tool returned timeout error",
                now=now,
            )
            self._update_lock_safe(
                effect_class,
                effect_id,
                EffectState.AMBIGUOUS,
                now,
                note="Upstream tool returned timeout error",
            )
            merged_meta = dict(upstream_res.meta or {})
            merged_meta["ablate/decision"] = "AMBIGUOUS_TIMEOUT"
            merged_meta["ablate/identity"] = effect_id.identity
            return FenceResult(
                call_result=upstream_res.model_copy(update={"meta": merged_meta}),
                decision="AMBIGUOUS_TIMEOUT",
                identity=effect_id,
                state_before=EffectState.EXECUTING.value,
                state_after=EffectState.AMBIGUOUS.value,
            )

        if upstream_res.is_error:
            self.store.mark_failed(
                effect_id.identity,
                record.attempt,
                error="Upstream tool returned domain error",
                now=now,
            )
            self._update_lock_safe(effect_class, effect_id, EffectState.FAILED, now)
            return FenceResult(
                call_result=upstream_res,
                decision="UPSTREAM_FAILED",
                identity=effect_id,
                state_before=EffectState.EXECUTING.value,
                state_after=EffectState.FAILED.value,
            )

        self.store.mark_committed(
            effect_id.identity,
            record.attempt,
            result_json=_serialize_call_result(upstream_res),
            now=now,
            expires_at=now + effect_id.window_seconds,
        )
        self._update_lock_safe(effect_class, effect_id, EffectState.COMMITTED, now)
        return FenceResult(
            call_result=upstream_res,
            decision="COMMITTED",
            identity=effect_id,
            state_before=EffectState.EXECUTING.value,
            state_after=EffectState.COMMITTED.value,
        )
