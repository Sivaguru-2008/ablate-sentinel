"""Stripe Test Mode integration adapter for Ablate Sentinel (ForgeHacks Dec 2026).

Uses the official Stripe REST API (`https://api.stripe.com/v1/...`) with:
- Strict test-key enforcement (`sk_test_` or `rk_test_` prefix required).
- Official `Idempotency-Key` header threaded from Ablate Sentinel's `effect_identity`.
- Authoritative reconciliation via `GET /v1/refunds?payment_intent=<id>`.
- Verifiable SHA-256 `ExecutionReceipt` for every decision.

Offline contract tests run against a loopback server implementing the
subset of Stripe REST calls used by this demo. Those runs are
explicitly labelled `mode="contract_test_mock_stripe"`, never as live Stripe.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from mcp import types

from ablate.guard.audit import InMemoryAuditSink
from ablate.guard.config import (
    EffectClass,
    GuardConfig,
    GuardMode,
    IdentityConfig,
    IdentityScope,
    ReconcileConfig,
    ToolConfig,
)
from ablate.guard.fence import Fence
from ablate.guard.identity import CallContext, compute_effect_identity
from ablate.guard.receipts import ReceiptStore, build_receipt
from ablate.guard.store.sqlite import SqliteStore

STRIPE_DEFAULT_BASE_URL = "https://api.stripe.com"


class StripeSafetyError(RuntimeError):
    """A Stripe safety precondition failed."""


class InjectedResponseLoss(TimeoutError):
    """Deliberate test fault, distinct from a real transport failure."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def validate_stripe_key(api_key: str, *, allow_live_keys: bool = False) -> None:
    if not api_key:
        raise StripeSafetyError("STRIPE_TEST_KEY is empty.")
    if allow_live_keys or not (api_key.startswith("sk_test_") or api_key.startswith("rk_test_")):
        raise StripeSafetyError(
            "Refusing to run with a non-test Stripe key. "
            "Use an sk_test_ or rk_test_ credential (Stripe Test Mode only)."
        )


@dataclass
class StripeClient:
    """Minimal official Stripe REST API client using stdlib urllib."""

    api_key: str = field(repr=False)
    base_url: str = STRIPE_DEFAULT_BASE_URL
    timeout_seconds: float = 10.0
    allow_live_keys: bool = False

    def __post_init__(self) -> None:
        validate_stripe_key(self.api_key, allow_live_keys=self.allow_live_keys)
        self.base_url = self.base_url.rstrip("/")
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _request(
        self,
        method: str,
        path: str,
        *,
        form_data: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        validate_stripe_key(self.api_key, allow_live_keys=self.allow_live_keys)
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        data_bytes: bytes | None = None
        if form_data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            data_bytes = urllib.parse.urlencode(form_data).encode("utf-8")
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout_seconds) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # A Stripe error body can include request data or a client secret.
            raise RuntimeError(f"Stripe HTTP {exc.code}") from None

    def create_test_payment(self, reference: str) -> dict[str, Any]:
        return self._request(
            "POST",
            "/v1/payment_intents",
            form_data={
                "amount": 10000,
                "currency": "usd",
                "allowed_payment_method_types[]": "card",
                "payment_method": "pm_card_visa",
                "confirm": "true",
                "metadata[ablate_verification]": reference,
            },
            idempotency_key=f"ablate-payment-{reference}",
        )

    def retrieve_payment_intent(self, payment_intent_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/payment_intents/{urllib.parse.quote(payment_intent_id)}")

    def list_refunds(self, payment_intent_id: str | None, limit: int = 100) -> dict[str, Any]:
        params = {"limit": str(limit)}
        if payment_intent_id is not None:
            params["payment_intent"] = payment_intent_id
        qs = urllib.parse.urlencode(params)
        return self._request("GET", f"/v1/refunds?{qs}")

    def create_refund(
        self,
        payment_intent_id: str,
        amount_cents: int,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        form: dict[str, Any] = {
            "payment_intent": payment_intent_id,
            "amount": int(amount_cents),
        }
        if reason:
            form["metadata[ablate_reason]"] = reason
        if operation_id:
            form["metadata[ablate_operation_id]"] = operation_id
        return self._request("POST", "/v1/refunds", form_data=form, idempotency_key=idempotency_key)


def refund_key(args: dict[str, Any], ctx: CallContext, cfg: GuardConfig) -> str:
    effect = compute_effect_identity("create_refund", args, ctx, cfg)
    return f"ablate-refund-{effect.identity}"


def refund_record(row: dict[str, Any]) -> dict[str, Any]:
    """Keep only reconciliation fields. Exclude free text and other metadata."""
    return {
        **{k: row[k] for k in ("id", "payment_intent", "amount", "currency", "created", "status")},
        "ablate_operation_id": (row.get("metadata") or {}).get("ablate_operation_id"),
    }


def build_stripe_guard_config(*, tenant: str = "stripe_demo") -> GuardConfig:
    """Standard Sentinel config for Stripe Test Mode refunds."""
    return GuardConfig(
        mode=GuardMode.ENFORCE,
        tenant=tenant,
        inflight_wait_seconds=10.0,
        sentinel_resource_lock=True,
        tools={
            "create_refund": ToolConfig(
                effect=EffectClass.IRREVERSIBLE,
                identity=IdentityConfig(
                    keys=["payment_intent", "amount", "operation_id"],
                    resource_keys=["payment_intent"],
                    scope=IdentityScope.TENANT,
                    window="24h",
                ),
                reconcile=ReconcileConfig(
                    tool="list_refunds",
                    args_map={"payment_intent": "$.args.payment_intent"},
                    list_path="data",
                    match_fields={
                        "payment_intent": "$.args.payment_intent",
                        "amount": "$.args.amount",
                        "ablate_operation_id": "$.args.operation_id",
                        "status": "succeeded",
                    },
                    created_after_field="created",
                    allow_auto_retry_on_absence=False,
                ),
            )
        },
    )


async def run_stripe_refund_scenario(
    *,
    client: StripeClient,
    payment_intent_id: str,
    amount_cents: int,
    protected: bool,
    mode_label: str = "contract_test_mock_stripe",
    inject_lost_response: bool = True,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """Execute the canonical Phase 3 customer refund scenario.

    Steps:
      1. Agent receives legitimate refund request.
      2. External Stripe API processes refund successfully.
      3. Injected transport failure hides the response from the agent.
      4. Agent retries the refund.
      5. (Protected only) Ablate Sentinel queries GET /v1/refunds and reconciles.
      6. Compare resulting Stripe refund count & refunded amount.
      7. Emit verifiable ExecutionReceipt for operators.
    """
    timeline: list[dict[str, Any]] = []
    call_count = 0
    # A new business operation receives a unique correlation identifier. Retries
    # within the operation must retain it, independent of regenerated prose.
    operation_id = operation_id or uuid4().hex
    if client.allow_live_keys:
        raise StripeSafetyError("The demonstration cannot enable live credentials")
    validate_stripe_key(client.api_key)
    if amount_cents <= 0:
        raise ValueError("Refund amount must be positive")
    baseline = client.list_refunds(payment_intent_id)
    if baseline.get("has_more") or baseline.get("next_cursor"):
        raise StripeSafetyError("Cannot establish a complete refund baseline")
    previous = baseline.get("data")
    if not isinstance(previous, list) or any(not r.get("id") for r in previous):
        raise StripeSafetyError("Invalid refund baseline")
    if any((r.get("metadata") or {}).get("ablate_operation_id") == operation_id for r in previous):
        raise StripeSafetyError("Operation already exists upstream; do not start a new demo")
    previous_ids = {r["id"] for r in previous}

    def new_refunds() -> list[dict[str, Any]]:
        result = client.list_refunds(payment_intent_id)
        if result.get("has_more") or result.get("next_cursor"):
            raise StripeSafetyError("Cannot establish a complete final refund count")
        return [r for r in result["data"] if r["id"] not in previous_ids]

    if not protected:
        # Unprotected control: no fence, no reconciliation, no idempotency key on retry.
        try:
            call_count += 1
            created_1 = client.create_refund(
                payment_intent_id, amount_cents, reason="customer requested refund"
            )
            timeline.append(
                {
                    "step": 1,
                    "event": "upstream_refund_created",
                    "refund_id": created_1.get("id"),
                    "amount_cents": amount_cents,
                    "status": created_1.get("status"),
                }
            )
            if inject_lost_response and created_1.get("status") == "succeeded":
                timeline.append(
                    {
                        "step": 2,
                        "event": "transport_failure_injected",
                        "detail": "Connection reset after upstream commit; agent lost response.",
                    }
                )
                raise InjectedResponseLoss("Injected transport failure after Stripe commit")
        except InjectedResponseLoss:
            call_count += 1
            created_2 = client.create_refund(
                payment_intent_id, amount_cents, reason="retry after timeout"
            )
            timeline.append(
                {
                    "step": 3,
                    "event": "unprotected_duplicate_executed",
                    "refund_id": created_2.get("id"),
                    "amount_cents": amount_cents,
                }
            )
        refunds = new_refunds()
        return {
            "protected": False,
            "mode_label": mode_label,
            "payment_intent": payment_intent_id,
            "requested_amount_cents": amount_cents,
            "upstream_write_calls": call_count,
            "refund_count": len(refunds),
            "total_refunded_cents": sum(
                int(r.get("amount", 0)) for r in refunds if r.get("status") == "succeeded"
            ),
            "refund_statuses": {r["id"]: r.get("status") for r in refunds},
            "duplicate_occurred": len(refunds) > 1,
            "receipt": None,
            "timeline": timeline,
        }

    # Protected execution via Ablate Sentinel Fence + Authoritative Reconciliation
    cfg = build_stripe_guard_config()
    store = SqliteStore(":memory:")
    receipts = ReceiptStore(":memory:")
    audit = InMemoryAuditSink()
    fence = Fence(store, cfg, clock=time.time)
    fence.initialize()
    ctx = CallContext(tenant=cfg.tenant)
    args = {
        "payment_intent": payment_intent_id,
        "amount": amount_cents,
        "operation_id": operation_id,
    }
    upstream_key = refund_key(args, ctx, cfg)

    async def _stripe_read(tool: str, args: dict[str, Any]) -> types.CallToolResult:
        if tool == "list_refunds":
            data = client.list_refunds(str(args["payment_intent"]))
            data = {**data, "data": [refund_record(row) for row in data["data"]]}
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(data))],
                structured_content=data,
                is_error=False,
            )
        raise ValueError(f"Unsupported read tool: {tool}")

    async def _exec_attempt_1() -> types.CallToolResult:
        nonlocal call_count
        call_count += 1
        created = client.create_refund(
            payment_intent_id,
            amount_cents,
            reason="customer requested refund",
            idempotency_key=upstream_key,
            operation_id=operation_id,
        )
        timeline.append(
            {
                "step": 1,
                "event": "upstream_refund_created",
                "refund_id": created.get("id"),
                "amount_cents": amount_cents,
                "status": created.get("status"),
            }
        )
        if inject_lost_response or created.get("status") != "succeeded":
            timeline.append(
                {
                    "step": 2,
                    "event": "transport_failure_injected" if inject_lost_response else "unsettled",
                    "detail": "Refund requires an authoritative status check.",
                }
            )
            raise TimeoutError("Stripe outcome requires reconciliation")
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(created))],
            structured_content=created,
            is_error=False,
        )

    try:
        await fence.execute(
            tool_name="create_refund",
            effect_class=EffectClass.IRREVERSIBLE,
            arguments=args,
            ctx=ctx,
            executor=_exec_attempt_1,
            read_caller=_stripe_read,
        )
    except TimeoutError:
        timeline.append(
            {
                "step": 3,
                "event": "fence_marked_ambiguous",
                "detail": "Ablate Sentinel persisted AMBIGUOUS + resource_lock on payment_intent.",
            }
        )

    async def _exec_should_not_run() -> types.CallToolResult:
        raise StripeSafetyError("A retry must never reissue an unresolved refund")

    retry_res = await fence.execute(
        tool_name="create_refund",
        effect_class=EffectClass.IRREVERSIBLE,
        arguments={**args, "reason": "retry after timeout"},
        ctx=ctx,
        executor=_exec_should_not_run,
        read_caller=_stripe_read,
    )
    timeline.append(
        {
            "step": 4,
            "event": "reconciled_and_suppressed"
            if retry_res.decision == "SUPPRESSED_RECONCILED"
            else "retry_decision",
            "decision": retry_res.decision,
            "evidence_summary": retry_res.evidence_summary,
            "evidence_hash": retry_res.evidence_hash,
        }
    )

    rcpt = build_receipt(
        ts=time.time(),
        tenant=cfg.tenant,
        session=ctx.session_id,
        run_id=ctx.run_id,
        tool="create_refund",
        effect_class=EffectClass.IRREVERSIBLE.value,
        effect_identity=retry_res.identity.identity,
        resource_key=retry_res.identity.resource_key,
        args_hash=retry_res.identity.args_hash,
        state_before=retry_res.state_before,
        state_after=retry_res.state_after or retry_res.decision,
        decision=retry_res.decision,
        evidence_hash=retry_res.evidence_hash,
        evidence_summary=retry_res.evidence_summary,
    )
    receipts.append(rcpt)

    refunds = new_refunds()
    store.close()
    receipts.close()
    _ = audit
    return {
        "protected": True,
        "mode_label": mode_label,
        "payment_intent": payment_intent_id,
        "requested_amount_cents": amount_cents,
        "operation_id": operation_id,
        "upstream_idempotency_key": upstream_key,
        "upstream_write_calls": call_count,
        "refund_count": len(refunds),
        "total_refunded_cents": sum(
            int(r.get("amount", 0)) for r in refunds if r.get("status") == "succeeded"
        ),
        "refund_statuses": {r["id"]: r.get("status") for r in refunds},
        "duplicate_occurred": len(refunds) > 1,
        "decision": retry_res.decision,
        "receipt": rcpt.to_dict(),
        "receipt_verified": rcpt.verify(),
        "timeline": timeline,
    }


def detect_stripe_test_key() -> str | None:
    key = os.environ.get("STRIPE_TEST_KEY") or ""
    if key.startswith("sk_test_") or key.startswith("rk_test_"):
        return key
    return None
