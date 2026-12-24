"""M2 exit tests: transparent MCP proxy contract test, config, classification,
tool prefixes, timeouts, resource passthrough, and tools/list_changed refresh.
"""

from __future__ import annotations

import statistics
import time
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, types
from mcp.server import MCPServer
from pydantic import ValidationError

from ablate.guard.audit import InMemoryAuditSink
from ablate.guard.classify import ClassificationSource, classify_tool
from ablate.guard.config import EffectClass, GuardConfig, GuardMode, ToolConfig, load_config
from ablate.guard.proxy import GuardProxy
from ablate.guard.upstream import UpstreamConnection, UpstreamManager
from ablate.world.billing import BillingWorld, FaultInjector, FaultSpec, FaultType
from ablate.world.billing.server import build_billing_mcp_server

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_config_loads_example_and_rejects_unknown_keys() -> None:
    cfg = load_config(REPO_ROOT / "examples" / "guard" / "ablate-guard.fake.yaml")
    assert cfg.mode == GuardMode.SHADOW
    assert cfg.default_timeout_seconds == 30.0
    assert len(cfg.upstreams) == 1
    assert cfg.tools["create_refund"].effect == EffectClass.IRREVERSIBLE

    with pytest.raises(ValidationError):
        GuardConfig.model_validate({"unknown_top_level_key": True})

    with pytest.raises(ValidationError):
        GuardConfig.model_validate(
            {
                "upstreams": [
                    {"name": "bad", "transport": "stdio"}  # missing command
                ]
            }
        )

    with pytest.raises(ValidationError):
        GuardConfig.model_validate(
            {
                "upstreams": [
                    {"name": "dup", "transport": "streamable_http", "url": "http://localhost:1"},
                    {"name": "dup", "transport": "streamable_http", "url": "http://localhost:2"},
                ]
            }
        )


def test_classification_precedence_and_logging(caplog: pytest.LogCaptureFixture) -> None:
    cfg = GuardConfig(
        default_effect=EffectClass.IRREVERSIBLE,
        tools={"locked_tool": ToolConfig(effect=EffectClass.READ)},
    )
    destructive_tool = types.Tool(
        name="locked_tool",
        input_schema={"type": "object"},
        annotations=types.ToolAnnotations(destructive_hint=True),
    )
    # 1. Config overrides annotations
    c1 = classify_tool("locked_tool", destructive_tool, cfg)
    assert c1.effect == EffectClass.READ
    assert c1.source == ClassificationSource.CONFIG

    # 2. Annotations used when not in config (and logged)
    read_tool = types.Tool(
        name="annotated_read",
        input_schema={"type": "object"},
        annotations=types.ToolAnnotations(read_only_hint=True),
    )
    with caplog.at_level("INFO", logger="ablate.guard.classify"):
        c2 = classify_tool("annotated_read", read_tool, cfg)
    assert c2.effect == EffectClass.READ
    assert c2.source == ClassificationSource.ANNOTATIONS
    assert "annotated_read" in caplog.text

    # 3. Default fallback (fail closed -> IRREVERSIBLE)
    plain_tool = types.Tool(name="plain_tool", input_schema={"type": "object"})
    c3 = classify_tool("plain_tool", plain_tool, cfg)
    assert c3.effect == EffectClass.IRREVERSIBLE
    assert c3.source == ClassificationSource.DEFAULT


def _build_200_contract_calls() -> list[tuple[str, dict[str, Any], bool]]:
    """Deterministic sequence of 200 mixed read/write/error calls.

    Returns list of `(tool_name, arguments, is_read)`.
    """
    calls: list[tuple[str, dict[str, Any], bool]] = []
    # 120 read calls (valid + not-found errors)
    for i in range(1, 31):
        calls.append(("list_customers", {"limit": (i % 10) + 1}, True))
        calls.append(("retrieve_payment_intent", {"payment_intent": f"pi_{i:04d}"}, True))
        calls.append(("list_refunds", {"payment_intent": f"pi_{i:04d}"}, True))
        inv_id = f"in_{((i - 1) % 20) + 1:04d}"
        calls.append(("retrieve_invoice", {"invoice": inv_id}, True))

    # 80 write calls (valid refunds, credits, invoice items, cancellations, plus domain errors)
    for i in range(1, 21):
        # Small refund on pi_0001..pi_0020 (pi_0015 has captured=0 -> tests error passthrough!)
        calls.append(
            (
                "create_refund",
                {"payment_intent": f"pi_{i:04d}", "amount": "5.00", "reason": f"req-{i}"},
                False,
            )
        )
        calls.append(
            (
                "create_credit",
                {"customer": f"cus_{i:04d}", "amount": "12.50", "memo": f"credit-{i}"},
                False,
            )
        )
        calls.append(
            (
                "create_invoice_item",
                {"customer": f"cus_{i:04d}", "amount": "7.25", "description": f"item-{i}"},
                False,
            )
        )
        calls.append(("cancel_subscription", {"id": f"sub_{i:04d}"}, False))

    assert len(calls) == 200
    return calls


async def test_contract_200_calls_direct_vs_guard_byte_identical() -> None:
    """M2 exit test: 200 identical calls direct vs through Guard."""
    direct_server, direct_world = build_billing_mcp_server(BillingWorld(seed=42))
    proxied_server, proxied_world = build_billing_mcp_server(BillingWorld(seed=42))

    cfg = GuardConfig(mode=GuardMode.SHADOW)
    audit = InMemoryAuditSink()
    upstreams = UpstreamManager(
        cfg,
        connections=[UpstreamConnection(name="billing", target=proxied_server)],
    )
    proxy = GuardProxy(cfg, upstreams, audit=audit)

    calls = _build_200_contract_calls()
    direct_latencies_ms: list[float] = []
    proxied_latencies_ms: list[float] = []

    async with Client(direct_server) as direct_client, Client(proxy.server) as guard_client:
        # Tool lists must match exactly
        direct_tools = await direct_client.list_tools()
        guard_tools = await guard_client.list_tools()
        assert [t.model_dump(by_alias=True) for t in direct_tools.tools] == [
            t.model_dump(by_alias=True) for t in guard_tools.tools
        ]

        for tool_name, arguments, is_read in calls:
            t0 = time.perf_counter()
            d_res = await direct_client.call_tool(tool_name, arguments)
            direct_latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            t1 = time.perf_counter()
            g_res = await guard_client.call_tool(tool_name, arguments)
            proxied_latencies_ms.append((time.perf_counter() - t1) * 1000.0)

            if is_read:
                # Reads must be strictly byte-identical
                assert d_res.model_dump_json(by_alias=True) == g_res.model_dump_json(
                    by_alias=True
                ), f"Read response diverged on {tool_name}({arguments})"
            else:
                # Writes must be identical apart from `_meta`
                assert d_res.is_error == g_res.is_error
                assert d_res.content == g_res.content
                assert d_res.structured_content == g_res.structured_content
                assert g_res.meta is not None
                assert "ablate/effect_class" in g_res.meta
                assert "ablate/mode" in g_res.meta

        # Resource passthrough must also be byte-identical
        d_state = await direct_client.read_resource("billing://admin/state")
        g_state = await guard_client.read_resource("billing://admin/state")
        assert d_state.model_dump_json(by_alias=True) == g_state.model_dump_json(by_alias=True)

    # Both worlds must end in the exact same state
    assert direct_world.state_hash() == proxied_world.state_hash()
    assert len(audit.records) == 200

    p50_direct = statistics.median(direct_latencies_ms)
    p50_proxied = statistics.median(proxied_latencies_ms)
    p50_added = max(0.0, p50_proxied - p50_direct)
    print(
        f"\n[M2 benchmark] 200 calls: direct p50={p50_direct:.3f}ms, "
        f"proxied p50={p50_proxied:.3f}ms, added p50={p50_added:.3f}ms"
    )


async def test_multi_upstream_tool_prefix_and_collision_detection() -> None:
    s1, _ = build_billing_mcp_server(BillingWorld(seed=1))
    s2, _ = build_billing_mcp_server(BillingWorld(seed=2))
    cfg = GuardConfig()

    # Without prefix -> collision error
    bad_upstreams = UpstreamManager(
        cfg,
        connections=[
            UpstreamConnection(name="u1", target=s1),
            UpstreamConnection(name="u2", target=s2),
        ],
    )
    with pytest.raises(ValueError, match="Tool name collision"):
        async with bad_upstreams:
            pass

    # With prefixes -> both sets of tools exposed cleanly
    good_upstreams = UpstreamManager(
        cfg,
        connections=[
            UpstreamConnection(name="u1", target=s1, tool_prefix="us_"),
            UpstreamConnection(name="u2", target=s2, tool_prefix="eu_"),
        ],
    )
    proxy = GuardProxy(cfg, good_upstreams)
    async with Client(proxy.server) as client:
        tools = await client.list_tools()
        names = {t.name for t in tools.tools}
        assert "us_retrieve_payment_intent" in names
        assert "eu_retrieve_payment_intent" in names
        res = await client.call_tool("us_retrieve_payment_intent", {"payment_intent": "pi_0001"})
        assert not res.is_error


async def test_upstream_timeout_returns_error_and_never_retries_irreversible() -> None:
    faults = FaultInjector(
        specs=[
            FaultSpec(
                tool="create_refund",
                nth_call=1,
                fault=FaultType.LATENCY_MS,
                delay_ms=250,
            )
        ]
    )
    billing_server, world = build_billing_mcp_server(BillingWorld(seed=42, faults=faults))
    cfg = GuardConfig(
        tools={"create_refund": ToolConfig(effect=EffectClass.IRREVERSIBLE, timeout_seconds=0.05)}
    )
    audit = InMemoryAuditSink()
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="billing", target=billing_server)]
    )
    proxy = GuardProxy(cfg, upstreams, audit=audit)

    async with Client(proxy.server) as client:
        res = await client.call_tool(
            "create_refund", {"payment_intent": "pi_0001", "amount": "10.00"}
        )
        assert res.is_error is True
        assert res.meta is not None
        assert res.meta["ablate/error"] == "upstream_timeout"

    # Guard must have attempted upstream at most once (no automatic retry)
    assert world.faults._counts.get("create_refund", 0) == 1
    assert len(audit.records) == 1
    assert audit.records[0].decision == "UPSTREAM_TIMEOUT"


async def test_tools_list_changed_refreshes_mirrored_tools() -> None:
    dynamic_server = MCPServer("dynamic-upstream")

    @dynamic_server.tool(name="ping")
    async def ping() -> str:
        return "pong"

    cfg = GuardConfig()
    upstreams = UpstreamManager(
        cfg, connections=[UpstreamConnection(name="dyn", target=dynamic_server)]
    )
    proxy = GuardProxy(cfg, upstreams)

    async with Client(proxy.server) as client:
        initial = await client.list_tools()
        assert [t.name for t in initial.tools] == ["ping"]

        # Register a new tool on the upstream and trigger a tools/list_changed notification
        @dynamic_server.tool(name="extra_tool")
        async def extra_tool() -> str:
            return "extra"

        # Simulate upstream emitting ToolListChangedNotification to Guard's client
        await upstreams._connections[0]._handle_message(types.ToolListChangedNotification())

        updated = await client.list_tools()
        assert sorted(t.name for t in updated.tools) == ["extra_tool", "ping"]
        res = await client.call_tool("extra_tool", {})
        assert not res.is_error
