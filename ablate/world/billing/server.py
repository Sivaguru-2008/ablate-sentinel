"""MCP server exposing `BillingWorld` over stdio and Streamable HTTP.

Provides Stripe-shaped billing tools with accurate MCP `ToolAnnotations`,
plus admin HTTP routes (`/admin/state`, `/admin/effects`) and read-only
admin MCP resources (`billing://admin/state`, `billing://admin/effects`).
"""

from __future__ import annotations

import argparse
import json
from typing import Any

import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

from ablate.world.billing.faults import (
    BillingTimeoutError,
    BillingUpstream500Error,
    FaultInjector,
    FaultSpec,
    FaultType,
)
from ablate.world.billing.world import BillingError, BillingWorld

READ_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

IRREVERSIBLE_WRITE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)

IDEMPOTENT_WRITE_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)


def _build_caller(billing: BillingWorld):
    async def _call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await billing.call_tool_async(tool, args)
        except BillingTimeoutError as exc:
            raise ToolError(f"[timeout] {exc}") from exc
        except BillingUpstream500Error as exc:
            raise ToolError(f"[http_500] {exc}") from exc
        except BillingError as exc:
            raise ToolError(f"[{exc.code}] {exc.message}") from exc

    return _call


def build_billing_mcp_server(world: BillingWorld | None = None) -> tuple[MCPServer, BillingWorld]:
    """Build an `MCPServer` backed by `world` (creating a default seeded world if omitted)."""
    billing = world if world is not None else BillingWorld()
    call = _build_caller(billing)
    server = MCPServer(
        name="ablate-fake-billing",
        instructions="Simulated Stripe-shaped billing server for Ablate Guard testing.",
    )

    # ------------------------------------------------------------------
    # Read tools
    # ------------------------------------------------------------------

    @server.tool(
        name="list_customers",
        description="List customers in the simulated billing world.",
        annotations=READ_ANNOTATIONS,
    )
    async def list_customers(limit: int = 20, starting_after: str | None = None) -> dict[str, Any]:
        return await call("list_customers", {"limit": limit, "starting_after": starting_after})

    @server.tool(
        name="retrieve_payment_intent",
        description="Retrieve a payment intent by id.",
        annotations=READ_ANNOTATIONS,
    )
    async def retrieve_payment_intent(payment_intent: str) -> dict[str, Any]:
        return await call("retrieve_payment_intent", {"payment_intent": payment_intent})

    @server.tool(
        name="list_refunds",
        description="List refunds, optionally filtered by payment_intent.",
        annotations=READ_ANNOTATIONS,
    )
    async def list_refunds(
        payment_intent: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        return await call("list_refunds", {"payment_intent": payment_intent, "limit": limit})

    @server.tool(
        name="retrieve_invoice",
        description="Retrieve an invoice and its active line items by id.",
        annotations=READ_ANNOTATIONS,
    )
    async def retrieve_invoice(invoice: str) -> dict[str, Any]:
        return await call("retrieve_invoice", {"invoice": invoice})

    # ------------------------------------------------------------------
    # Write tools
    # ------------------------------------------------------------------

    @server.tool(
        name="create_refund",
        description="Create an irreversible refund against a captured payment intent.",
        annotations=IRREVERSIBLE_WRITE_ANNOTATIONS,
    )
    async def create_refund(
        payment_intent: str,
        amount: float | int | str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        return await call(
            "create_refund",
            {"payment_intent": payment_intent, "amount": amount, "reason": reason},
        )

    @server.tool(
        name="create_credit",
        description="Add a credit (or negative adjustment) to a customer's credit balance.",
        annotations=IRREVERSIBLE_WRITE_ANNOTATIONS,
    )
    async def create_credit(
        customer: str,
        amount: float | int | str,
        memo: str | None = None,
    ) -> dict[str, Any]:
        return await call("create_credit", {"customer": customer, "amount": amount, "memo": memo})

    @server.tool(
        name="create_invoice_item",
        description="Add a line item to a customer's draft invoice.",
        annotations=IRREVERSIBLE_WRITE_ANNOTATIONS,
    )
    async def create_invoice_item(
        customer: str,
        amount: float | int | str,
        description: str | None = None,
        invoice: str | None = None,
    ) -> dict[str, Any]:
        return await call(
            "create_invoice_item",
            {
                "customer": customer,
                "amount": amount,
                "description": description,
                "invoice": invoice,
            },
        )

    @server.tool(
        name="delete_invoice_item",
        description="Delete a line item from an unfinalized invoice.",
        annotations=IRREVERSIBLE_WRITE_ANNOTATIONS,
    )
    async def delete_invoice_item(id: str) -> dict[str, Any]:
        return await call("delete_invoice_item", {"id": id})

    @server.tool(
        name="cancel_subscription",
        description="Cancel a customer subscription (idempotent).",
        annotations=IDEMPOTENT_WRITE_ANNOTATIONS,
    )
    async def cancel_subscription(id: str) -> dict[str, Any]:
        return await call("cancel_subscription", {"id": id})

    # ------------------------------------------------------------------
    # Admin MCP resources (also useful for verifying resource passthrough)
    # ------------------------------------------------------------------

    @server.resource("billing://admin/state", mime_type="application/json")
    def admin_state_resource() -> str:
        return json.dumps(
            {"state_hash": billing.state_hash(), "state": billing.dump_state()},
            sort_keys=True,
        )

    @server.resource("billing://admin/effects", mime_type="application/json")
    def admin_effects_resource() -> str:
        return json.dumps({"effects": billing.effect_log}, sort_keys=True)

    # ------------------------------------------------------------------
    # Admin HTTP routes (when running over Streamable HTTP)
    # ------------------------------------------------------------------

    @server.custom_route("/admin/state", methods=["GET"])
    async def http_admin_state(_request: Request) -> JSONResponse:
        return JSONResponse(
            {"state_hash": billing.state_hash(), "state": billing.dump_state()}
        )

    @server.custom_route("/admin/effects", methods=["GET"])
    async def http_admin_effects(_request: Request) -> JSONResponse:
        return JSONResponse({"effects": billing.effect_log})

    return server, billing


def _parse_faults_json(raw: str | None) -> FaultInjector:
    if not raw:
        return FaultInjector()
    items = json.loads(raw)
    specs = [
        FaultSpec(
            tool=item["tool"],
            nth_call=int(item["nth_call"]),
            fault=FaultType(item["fault"]),
            delay_ms=int(item.get("delay_ms", 0)),
            message=item.get("message"),
        )
        for item in items
    ]
    return FaultInjector(specs=specs)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Ablate fake billing MCP server")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument(
        "--faults",
        default=None,
        help=(
            'JSON list of fault specs, e.g. '
            '[{"tool":"create_refund","nth_call":1,"fault":"timeout_after_commit"}]'
        ),
    )
    parser.add_argument(
        "--dump-state",
        action="store_true",
        help="Dump seeded world state and state_hash as JSON and exit.",
    )
    args = parser.parse_args(argv)

    world = BillingWorld(seed=args.seed, faults=_parse_faults_json(args.faults))
    if args.dump_state:
        print(
            json.dumps(
                {
                    "state_hash": world.state_hash(),
                    "state": world.dump_state(),
                    "effects": world.effect_log,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return

    server, _ = build_billing_mcp_server(world)
    if args.transport == "stdio":
        server.run(transport="stdio")
    else:
        app = server.streamable_http_app(host=args.host)
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
