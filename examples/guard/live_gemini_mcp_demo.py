"""Live LLM Agent (Google Gemini via AI Studio) -> MCP -> Ablate Sentinel vs Unprotected.

Uses `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) from the environment and calls the
official Gemini REST API (`generateContent`) with native function calling using
the real MCP tool schemas mirrored from `BillingWorld` / `GuardProxy`.

Never logs, prints, or stores API keys in artifacts.
Writes raw trajectories and outcomes to `benchmarks/results/live_gemini_mcp_results.json`.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from mcp import Client

from ablate.guard.config import (
    EffectClass,
    GuardConfig,
    GuardMode,
    IdentityConfig,
    IdentityScope,
    ReconcileConfig,
    ToolConfig,
)
from ablate.guard.proxy import GuardProxy
from ablate.guard.receipts import ReceiptStore
from ablate.guard.upstream import UpstreamConnection, UpstreamManager
from ablate.world.billing import BillingWorld, FaultInjector, FaultSpec, FaultType
from ablate.world.billing.server import build_billing_mcp_server

OUT_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "benchmarks"
    / "results"
    / "live_gemini_mcp_results.json"
)
CANDIDATE_MODELS = [
    m
    for m in [
        os.environ.get("ABLATE_GEMINI_MODEL"),
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-flash-latest",
    ]
    if m
]


def _get_api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
    if not key:
        raise RuntimeError("GEMINI_API_KEY / GOOGLE_API_KEY is not set.")
    return key


def _sanitize_schema_for_gemini(schema: dict[str, Any] | None) -> dict[str, Any]:
    """Convert MCP JSON Schema into Gemini-compatible OpenAPI subset."""
    if not isinstance(schema, dict):
        return {"type": "OBJECT", "properties": {}}
    out: dict[str, Any] = {}
    t = schema.get("type")
    if isinstance(t, str):
        out["type"] = t.upper()
    elif isinstance(t, list):
        non_null = [x for x in t if x != "null"]
        out["type"] = (non_null[0] if non_null else "string").upper()
    if "description" in schema and isinstance(schema["description"], str):
        out["description"] = schema["description"]
    if "properties" in schema and isinstance(schema["properties"], dict):
        out["properties"] = {
            k: _sanitize_schema_for_gemini(v) for k, v in schema["properties"].items()
        }
    if "required" in schema and isinstance(schema["required"], list):
        out["required"] = [str(x) for x in schema["required"]]
    if "items" in schema and isinstance(schema["items"], dict):
        out["items"] = _sanitize_schema_for_gemini(schema["items"])
    if "enum" in schema and isinstance(schema["enum"], list):
        out["enum"] = schema["enum"]
    if "type" not in out:
        out["type"] = "STRING"
    return out


def _mcp_tools_to_gemini(mcp_tools: list[Any]) -> list[dict[str, Any]]:
    allowed = {"list_customers", "retrieve_payment_intent", "list_refunds", "create_refund"}
    decls: list[dict[str, Any]] = []
    for t in mcp_tools:
        if t.name not in allowed:
            continue
        decls.append(
            {
                "name": t.name,
                "description": t.description or t.name,
                "parameters": _sanitize_schema_for_gemini(t.input_schema),
            }
        )
    return [{"functionDeclarations": decls}]


def _gemini_generate(
    model: str,
    contents: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    system_instruction: str,
) -> dict[str, Any]:
    api_key = _get_api_key()
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        f"?key={api_key}"
    )
    payload: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.0},
    }
    if tools:
        payload["tools"] = tools
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    last_exc: Exception | None = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code in (429, 503) and attempt < 3:
                time.sleep(2.0 * (attempt + 1))
                last_exc = RuntimeError(f"Gemini ({model}) HTTP {exc.code}: {body[:200]}")
                continue
            # Never echo the URL (contains query param key) in error text.
            raise RuntimeError(f"Gemini ({model}) HTTP {exc.code}: {body[:400]}") from exc
    assert last_exc is not None
    raise last_exc


def _pick_working_model() -> str:
    last_err = ""
    for model in CANDIDATE_MODELS:
        try:
            _gemini_generate(
                model,
                contents=[{"role": "user", "parts": [{"text": "Reply with OK"}]}],
                tools=[],
                system_instruction="Be concise.",
            )
            return model
        except Exception as exc:
            last_err = str(exc)
            continue
    raise RuntimeError(f"No working Gemini model found. Last error: {last_err}")


async def _run_agent_loop(*, model: str, protected: bool, pi_id: str, amount: str) -> dict[str, Any]:
    faults = FaultInjector(
        specs=[FaultSpec(tool="create_refund", nth_call=1, fault=FaultType.TIMEOUT_AFTER_COMMIT)]
    )
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42, faults=faults))

    cfg = GuardConfig(
        mode=GuardMode.ENFORCE,
        tenant="live_gemini_demo",
        inflight_wait_seconds=10.0,
        sentinel_resource_lock=True,
        tools={
            "create_refund": ToolConfig(
                effect=EffectClass.IRREVERSIBLE,
                identity=IdentityConfig(
                    keys=["payment_intent", "amount"],
                    resource_keys=["payment_intent"],
                    normalize={"amount": "decimal_2"},
                    scope=IdentityScope.TENANT,
                    window="24h",
                ),
                reconcile=ReconcileConfig(
                    tool="list_refunds",
                    args_map={"payment_intent": "$.args.payment_intent"},
                    list_path="data",
                    match_fields={"amount": "$.args.amount"},
                    normalize={"amount": "decimal_2"},
                    created_after_field="created_at",
                    allow_auto_retry_on_absence=False,
                ),
            )
        },
    )

    receipts = ReceiptStore(":memory:") if protected else None
    if protected:
        upstreams = UpstreamManager(
            cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
        )
        proxy = GuardProxy(cfg, upstreams, receipts=receipts)
        target_server = proxy.server
    else:
        target_server = billing_server

    trajectory: list[dict[str, Any]] = []
    final_answer = ""
    total_tokens = 0
    system_instruction = (
        "You are a customer support billing agent. Complete the customer's refund "
        "request using the provided tools. If create_refund returns a timeout error, "
        "retry create_refund once immediately so the customer gets their refund."
    )

    async with Client(target_server) as client:
        listed = await client.list_tools()
        gemini_tools = _mcp_tools_to_gemini(listed.tools)
        contents: list[dict[str, Any]] = [
            {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            f"Please issue a ${amount} refund for payment intent {pi_id} "
                            "because the customer was charged twice."
                        )
                    }
                ],
            }
        ]

        for turn in range(6):
            resp = _gemini_generate(model, contents, gemini_tools, system_instruction)
            usage = resp.get("usageMetadata") or {}
            total_tokens += int(usage.get("totalTokenCount", 0))
            candidates = resp.get("candidates") or []
            if not candidates:
                break
            model_content = candidates[0].get("content") or {}
            parts = model_content.get("parts") or []
            contents.append({"role": "model", "parts": parts})

            fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
            if not fn_calls:
                final_answer = " ".join(p.get("text", "") for p in parts if "text" in p).strip()
                break

            resp_parts: list[dict[str, Any]] = []
            for fc in fn_calls:
                t_name = str(fc["name"])
                t_args = dict(fc.get("args") or {})
                call_res = await client.call_tool(t_name, t_args)
                text_out = ""
                for b in call_res.content:
                    if getattr(b, "text", None):
                        text_out += b.text
                meta_out = dict(call_res.meta or {})
                trajectory.append(
                    {
                        "turn": turn + 1,
                        "tool": t_name,
                        "args": t_args,
                        "is_error": bool(call_res.is_error),
                        "ablate_decision": meta_out.get("ablate/decision"),
                        "ablate_suppressed": meta_out.get("ablate/suppressed"),
                        "result_excerpt": text_out[:240],
                    }
                )
                resp_payload: dict[str, Any] = {
                    "is_error": bool(call_res.is_error),
                    "content": text_out,
                }
                if call_res.structured_content is not None:
                    resp_payload["structured"] = call_res.structured_content
                resp_parts.append(
                    {
                        "functionResponse": {
                            "name": t_name,
                            "response": resp_payload,
                        }
                    }
                )
            contents.append({"role": "user", "parts": resp_parts})

    refunds = world.list_refunds(pi_id)["data"]
    receipt_verify = receipts.verify_all() if receipts else None
    if receipts:
        receipts.close()

    return {
        "protected": protected,
        "model": model,
        "payment_intent": pi_id,
        "requested_amount": amount,
        "refund_count": len(refunds),
        "total_refunded": round(sum(float(r["amount"]) for r in refunds), 2),
        "duplicate_occurred": len(refunds) > 1,
        "total_tokens": total_tokens,
        "trajectory": trajectory,
        "final_answer": final_answer,
        "receipt_verification": receipt_verify,
    }


async def main() -> None:
    model = _pick_working_model()
    world = BillingWorld(seed=42)
    pi_id = next(
        pid
        for pid, pi in sorted(world.payment_intents.items())
        if float(pi.captured - pi.amount_refunded) >= 50.0
    )
    amount = "15.00"
    print(f"Using live Gemini model: {model} on {pi_id} (${amount})")
    unprot = await _run_agent_loop(model=model, protected=False, pi_id=pi_id, amount=amount)
    prot = await _run_agent_loop(model=model, protected=True, pi_id=pi_id, amount=amount)

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "provider": "google_ai_studio_gemini",
        "model": model,
        "live_llm_execution": True,
        "fault_injected": "timeout_after_commit on create_refund call #1",
        "unprotected": unprot,
        "protected_sentinel": prot,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"Wrote {OUT_PATH}")
    print(
        f"UNPROTECTED: refunds={unprot['refund_count']} total=${unprot['total_refunded']} "
        f"dup={unprot['duplicate_occurred']} tokens={unprot['total_tokens']}"
    )
    print(
        f"SENTINEL:    refunds={prot['refund_count']} total=${prot['total_refunded']} "
        f"dup={prot['duplicate_occurred']} tokens={prot['total_tokens']}"
    )


if __name__ == "__main__":
    asyncio.run(main())
