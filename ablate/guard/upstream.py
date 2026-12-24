"""Upstream MCP client connections and tool/resource/prompt mirroring.

Supports connecting to one or more upstream MCP servers over stdio,
Streamable HTTP, or in-memory `MCPServer`/`Server` instances (for tests).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

from mcp import Client, StdioServerParameters, types
from mcp.client import IncomingMessage
from mcp.server import MCPServer
from mcp.server.lowlevel import Server

from ablate.guard.config import GuardConfig, UpstreamConfig, UpstreamTransport

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MirroredTool:
    exposed_name: str
    upstream_name: str
    upstream_tool_name: str
    tool: types.Tool
    timeout_seconds: float | None


class UpstreamConnection:
    """Single upstream MCP connection with mirrored tools and change handling."""

    def __init__(
        self,
        *,
        name: str,
        target: Server[Any] | MCPServer | StdioServerParameters | str,
        tool_prefix: str | None = None,
        timeout_seconds: float | None = None,
        on_tools_changed: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.name = name
        self.target = target
        self.tool_prefix = tool_prefix
        self.timeout_seconds = timeout_seconds
        self._on_tools_changed = on_tools_changed
        self._client: Client | None = None
        self._tools: list[MirroredTool] = []
        self._refresh_lock = asyncio.Lock()

    @classmethod
    def from_config(
        cls,
        cfg: UpstreamConfig,
        *,
        on_tools_changed: Callable[[], Awaitable[None]] | None = None,
    ) -> UpstreamConnection:
        if cfg.transport == UpstreamTransport.STDIO:
            assert cfg.command is not None
            target: Server[Any] | MCPServer | StdioServerParameters | str = StdioServerParameters(
                command=cfg.command,
                args=list(cfg.args),
                env=cfg.env,
                cwd=cfg.cwd,
            )
        else:
            assert cfg.url is not None
            target = cfg.url
        return cls(
            name=cfg.name,
            target=target,
            tool_prefix=cfg.tool_prefix,
            timeout_seconds=cfg.timeout_seconds,
            on_tools_changed=on_tools_changed,
        )

    @property
    def client(self) -> Client:
        if self._client is None:
            raise RuntimeError(f"Upstream {self.name!r} is not connected")
        return self._client

    @property
    def tools(self) -> list[MirroredTool]:
        return list(self._tools)

    async def _handle_message(self, message: IncomingMessage) -> None:
        if isinstance(message, types.ToolListChangedNotification):
            logger.info("Upstream %s emitted tools/list_changed; refreshing tool list", self.name)
            await self.refresh_tools()
            if self._on_tools_changed is not None:
                await self._on_tools_changed()

    async def connect(self, stack: AsyncExitStack) -> None:
        client = Client(
            self.target,
            message_handler=self._handle_message,
            client_info=types.Implementation(name="ablate-guard", version="0.1.0"),
        )
        self._client = await stack.enter_async_context(client)
        await self.refresh_tools()

    async def refresh_tools(self) -> list[MirroredTool]:
        async with self._refresh_lock:
            result = await self.client.list_tools()
            mirrored: list[MirroredTool] = []
            for tool in result.tools:
                exposed_name = f"{self.tool_prefix}{tool.name}" if self.tool_prefix else tool.name
                exposed_tool = (
                    tool.model_copy(update={"name": exposed_name})
                    if exposed_name != tool.name
                    else tool
                )
                mirrored.append(
                    MirroredTool(
                        exposed_name=exposed_name,
                        upstream_name=self.name,
                        upstream_tool_name=tool.name,
                        tool=exposed_tool,
                        timeout_seconds=self.timeout_seconds,
                    )
                )
            self._tools = mirrored
            return list(self._tools)


class UpstreamManager:
    """Manages one or more `UpstreamConnection`s and routes MCP requests."""

    def __init__(
        self,
        config: GuardConfig,
        *,
        connections: list[UpstreamConnection] | None = None,
    ) -> None:
        self.config = config
        self._stack = AsyncExitStack()
        self._on_tools_changed_callbacks: list[Callable[[], Awaitable[None]]] = []
        if connections is not None:
            self._connections = list(connections)
            for conn in self._connections:
                conn._on_tools_changed = self._notify_tools_changed
        else:
            self._connections = [
                UpstreamConnection.from_config(
                    up, on_tools_changed=self._notify_tools_changed
                )
                for up in config.upstreams
            ]
        self._tool_map: dict[str, tuple[UpstreamConnection, MirroredTool]] = {}
        self._resource_map: dict[str, UpstreamConnection] = {}
        self._prompt_map: dict[str, UpstreamConnection] = {}

    def add_tools_changed_callback(self, cb: Callable[[], Awaitable[None]]) -> None:
        self._on_tools_changed_callbacks.append(cb)

    async def _notify_tools_changed(self) -> None:
        self._rebuild_tool_index()
        for cb in list(self._on_tools_changed_callbacks):
            try:
                await cb()
            except Exception:
                logger.exception("Error in tools_changed callback")

    async def __aenter__(self) -> UpstreamManager:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def start(self) -> None:
        for conn in self._connections:
            await conn.connect(self._stack)
        self._rebuild_tool_index()

    async def close(self) -> None:
        await self._stack.aclose()

    def _rebuild_tool_index(self) -> None:
        index: dict[str, tuple[UpstreamConnection, MirroredTool]] = {}
        for conn in self._connections:
            for item in conn.tools:
                if item.exposed_name in index:
                    other = index[item.exposed_name][0].name
                    raise ValueError(
                        f"Tool name collision for {item.exposed_name!r} between upstreams "
                        f"{other!r} and {conn.name!r}; set 'tool_prefix' on at least one upstream."
                    )
                index[item.exposed_name] = (conn, item)
        self._tool_map = index

    async def refresh_all_tools(self) -> list[types.Tool]:
        for conn in self._connections:
            await conn.refresh_tools()
        self._rebuild_tool_index()
        return self.list_mirrored_tools()

    def list_mirrored_tools(self) -> list[types.Tool]:
        return [item.tool for (_conn, item) in self._tool_map.values()]

    def resolve_tool(self, exposed_name: str) -> tuple[UpstreamConnection, MirroredTool] | None:
        return self._tool_map.get(exposed_name)

    async def call_tool(
        self,
        exposed_name: str,
        arguments: dict[str, Any] | None,
        *,
        timeout_seconds: float | None = None,
    ) -> types.CallToolResult:
        resolved = self._tool_map.get(exposed_name)
        if resolved is None:
            raise KeyError(f"Unknown tool: {exposed_name}")
        conn, mirrored = resolved
        effective_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else self.config.timeout_for_tool(exposed_name, mirrored.timeout_seconds)
        )
        # DECISION: Never auto-retry upstream tool calls inside UpstreamManager;
        # Guard must never retry IRREVERSIBLE calls on its own (Section M2.5).
        return await asyncio.wait_for(
            conn.client.call_tool(
                mirrored.upstream_tool_name,
                arguments=arguments or {},
                read_timeout_seconds=effective_timeout,
            ),
            timeout=effective_timeout,
        )

    # ------------------------------------------------------------------
    # Read-only passthrough for resources and prompts (no fence)
    # ------------------------------------------------------------------

    async def list_resources(self) -> types.ListResourcesResult:
        resources: list[types.Resource] = []
        self._resource_map.clear()
        for conn in self._connections:
            caps = conn.client.server_capabilities
            if caps is None or caps.resources is None:
                continue
            res = await conn.client.list_resources()
            for r in res.resources:
                resources.append(r)
                self._resource_map[str(r.uri)] = conn
        return types.ListResourcesResult(resources=resources)

    async def list_resource_templates(self) -> types.ListResourceTemplatesResult:
        templates: list[types.ResourceTemplate] = []
        for conn in self._connections:
            caps = conn.client.server_capabilities
            if caps is None or caps.resources is None:
                continue
            res = await conn.client.list_resource_templates()
            templates.extend(res.resource_templates)
        return types.ListResourceTemplatesResult(resource_templates=templates)

    async def read_resource(self, uri: str) -> types.ReadResourceResult:
        conn = self._resource_map.get(uri)
        if conn is None:
            await self.list_resources()
            conn = self._resource_map.get(uri)
        if conn is None and len(self._connections) == 1:
            conn = self._connections[0]
        if conn is None:
            raise KeyError(f"Resource not found on any upstream: {uri}")
        return await conn.client.read_resource(uri)

    async def list_prompts(self) -> types.ListPromptsResult:
        prompts: list[types.Prompt] = []
        self._prompt_map.clear()
        for conn in self._connections:
            caps = conn.client.server_capabilities
            if caps is None or caps.prompts is None:
                continue
            res = await conn.client.list_prompts()
            for p in res.prompts:
                prompts.append(p)
                self._prompt_map[p.name] = conn
        return types.ListPromptsResult(prompts=prompts)

    async def get_prompt(
        self, name: str, arguments: dict[str, str] | None = None
    ) -> types.GetPromptResult:
        conn = self._prompt_map.get(name)
        if conn is None:
            await self.list_prompts()
            conn = self._prompt_map.get(name)
        if conn is None and len(self._connections) == 1:
            conn = self._connections[0]
        if conn is None:
            raise KeyError(f"Prompt not found on any upstream: {name}")
        return await conn.client.get_prompt(name, arguments=arguments)
