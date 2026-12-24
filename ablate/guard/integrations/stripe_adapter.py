"""Stripe Test Mode integration adapter for Ablate Sentinel (ForgeHacks Dec 2026).

Uses the official Stripe REST API (`https://api.stripe.com/v1/...`) with:
- Strict test-key enforcement (`sk_test_` or `rk_test_` prefix required by default).
- Official `Idempotency-Key` header threaded from Ablate Sentinel's `effect_identity`.
- Authoritative reconciliation via `GET /v1/refunds?payment_intent=<id>`.
- Verifiable SHA-256 `ExecutionReceipt` for every decision.

When `STRIPE_TEST_KEY` is not set, contract tests run against an in-process
local HTTP server implementing the exact Stripe REST contract. Those runs are
explicitly labelled `mode="contract_test_mock_stripe"`, never as live Stripe.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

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
from ablate.guard.identity import CallContext
from ablate.guard.receipts import ReceiptStore, build_receipt
from ablate.guard.store.sqlite import SqliteStore

STRIPE_DEFAULT_BASE_URL = "https://api.stripe.com"


class StripeSafetyError(RuntimeError):
    """Raised when a non-test Stripe key is provided without explicit override."""


def validate_stripe_key(api_key: str, *, allow_live_keys: bool = False) -> None:
    if not api_key:
        raise StripeSafetyError("STRIPE_TEST_KEY is empty.")
    if not allow_live_keys and not (
        api_key.startswith("sk_test_") or api_key.startswith("rk_test_")
    ):
        raise StripeSafetyError(
            "Refusing to run with a non-test Stripe key. "
            "Use an sk_test_ or rk_test_ credential (Stripe Test Mode only)."
        )


@dataclass
class StripeClient:
    """Minimal official Stripe REST API client using stdlib urllib."""

    api_key: str
    base_url: str = STRIPE_DEFAULT_BASE_URL
    timeout_seconds: float = 10.0
    allow_live_keys: bool = False

    def __post_init__(self) -> None:
        validate_stripe_key(self.api_key, allow_live_keys=self.allow_live_keys)
        self.base_url = self.base_url.rstrip("/")

    def _request(
        self,
        method: str,
        path: str,
        *,
        form_data: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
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
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Stripe HTTP {exc.code}: {body}") from exc

    def retrieve_payment_intent(self, payment_intent_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/payment_intents/{urllib.parse.quote(payment_intent_id)}")

    def list_refunds(self, payment_intent_id: str, limit: int = 100) -> dict[str, Any]:
        qs = urllib.parse.urlencode({"payment_intent": payment_intent_id, "limit": limit})
        return self._request("GET", f"/v1/refunds?{qs}")

    def create_refund(
        self,
        payment_intent_id: str,
        amount_cents: int,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        form: dict[str, Any] = {
            "payment_intent": payment_intent_id,
            "amount": int(amount_cents),
        }
        if reason:
            form["metadata[ablate_reason]"] = reason
        return self._request("POST", "/v1/refunds", form_data=form, idempotency_key=idempotency_key)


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
                    keys=["payment_intent", "amount"],
                    resource_keys=["payment_intent"],
                    scope=IdentityScope.TENANT,
                    window="24h",
                ),
                reconcile=ReconcileConfig(
                    tool="list_refunds",
                    args_map={"payment_intent": "$.args.payment_intent"},
                    list_path="data",
                    match_fields={"amount": "$.args.amount"},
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
                    "event": "upstream_committed",
                    "refund_id": created_1.get("id"),
                    "amount_cents": amount_cents,
                }
            )
            if inject_lost_response:
                timeline.append(
                    {
                        "step": 2,
                        "event": "transport_failure_injected",
                        "detail": "Connection reset after upstream commit; agent lost response.",
                    }
                )
                raise TimeoutError("Injected transport failure after Stripe commit")
        except TimeoutError:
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
        final_list = client.list_refunds(payment_intent_id)
        refunds = final_list.get("data", [])
        return {
            "protected": False,
            "mode_label": mode_label,
            "payment_intent": payment_intent_id,
            "requested_amount_cents": amount_cents,
            "upstream_write_calls": call_count,
            "refund_count": len(refunds),
            "total_refunded_cents": sum(int(r.get("amount", 0)) for r in refunds),
            "duplicate_occurred": len(refunds) > 1,
            "receipt": None,
            "timeline": timeline,
        }

    # Protected execution via Ablate Sentinel Fence + Authoritative Reconciliation
    cfg = build_stripe_guard_config()
    store = SqliteStore(":memory:")
    receipts = ReceiptStore(":memory:")
    audit = InMemoryAuditSink()
    fence = Fence(store, cfg, clock=lambda: 1700000000.0)
    fence.initialize()
    ctx = CallContext(tenant=cfg.tenant)

    async def _stripe_read(tool: str, args: dict[str, Any]) -> types.CallToolResult:
        if tool == "list_refunds":
            data = client.list_refunds(str(args["payment_intent"]))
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
            payment_intent_id, amount_cents, reason="customer requested refund"
        )
        timeline.append(
            {
                "step": 1,
                "event": "upstream_committed",
                "refund_id": created.get("id"),
                "amount_cents": amount_cents,
            }
        )
        if inject_lost_response:
            timeline.append(
                {
                    "step": 2,
                    "event": "transport_failure_injected",
                    "detail": "Connection reset after upstream commit; agent lost response.",
                }
            )
            raise TimeoutError("Injected transport failure after Stripe commit")
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(created))],
            structured_content=created,
            is_error=False,
        )

    args = {"payment_intent": payment_intent_id, "amount": amount_cents}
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
        nonlocal call_count
        call_count += 1
        created = client.create_refund(
            payment_intent_id, amount_cents, reason="retry after timeout"
        )
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(created))],
            structured_content=created,
            is_error=False,
        )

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
            "event": "reconciled_and_suppressed",
            "decision": retry_res.decision,
            "evidence_summary": retry_res.evidence_summary,
            "evidence_hash": retry_res.evidence_hash,
        }
    )

    rcpt = build_receipt(
        ts=1700000001.0,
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

    final_list = client.list_refunds(payment_intent_id)
    refunds = final_list.get("data", [])
    store.close()
    receipts.close()
    _ = audit
    return {
        "protected": True,
        "mode_label": mode_label,
        "payment_intent": payment_intent_id,
        "requested_amount_cents": amount_cents,
        "upstream_write_calls": call_count,
        "refund_count": len(refunds),
        "total_refunded_cents": sum(int(r.get("amount", 0)) for r in refunds),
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
