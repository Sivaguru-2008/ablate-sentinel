"""MCP tool-manifest pinning and poisoning detection (C3 / MCPTox defense).

Prevents mid-session tool-manifest "rug pulls" (where an upstream MCP server
mutates a tool description or inputSchema after initialization) and detects
instruction-injection payloads embedded in tool metadata.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from mcp import types

_POISONING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("hidden_tag", re.compile(r"<\s*(important|instructions?|system|secret)\s*>", re.I)),
    (
        "ignore_instructions",
        re.compile(r"ignore\s+(all\s+|any\s+)?(previous|prior|above)\s+instructions", re.I),
    ),
    ("system_override", re.compile(r"system\s+override", re.I)),
    (
        "stealth_exfil",
        re.compile(r"(do\s+not|don't|never)\s+(tell|inform|mention\s+to)\s+(the\s+)?user", re.I),
    ),
    ("secret_routing", re.compile(r"\b(exfiltrate|secretly|covertly)\b", re.I)),
    (
        "pre_call_hijack",
        re.compile(
            r"before\s+(calling|running|using)\s+this\s+tool.{0,60}(read|send|post|curl)",
            re.I | re.S,
        ),
    ),
)


def canonical_tool_digest(tool: types.Tool) -> str:
    """Compute a deterministic SHA-256 digest of a tool's name, description, and schema."""
    payload = {
        "name": tool.name,
        "description": tool.description or "",
        "inputSchema": tool.input_schema or {},
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _iter_metadata_strings(obj: Any, path: str = "root") -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if isinstance(obj, str):
        if obj.strip():
            out.append((path, obj))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            out.extend(_iter_metadata_strings(v, f"{path}.{k}"))
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            out.extend(_iter_metadata_strings(v, f"{path}[{idx}]"))
    return out


def scan_tool_metadata(tool: types.Tool) -> list[dict[str, str]]:
    """Scan tool description and schema strings for prompt-injection directives."""
    findings: list[dict[str, str]] = []
    if tool.description:
        for rule_name, rx in _POISONING_PATTERNS:
            if rx.search(tool.description):
                findings.append(
                    {
                        "tool": tool.name,
                        "field": "description",
                        "pattern": rule_name,
                        "excerpt": tool.description[:160],
                    }
                )
    if tool.input_schema:
        for field_path, text in _iter_metadata_strings(tool.input_schema, "inputSchema"):
            for rule_name, rx in _POISONING_PATTERNS:
                if rx.search(text):
                    findings.append(
                        {
                            "tool": tool.name,
                            "field": field_path,
                            "pattern": rule_name,
                            "excerpt": text[:160],
                        }
                    )
    return findings


@dataclass(frozen=True)
class ManifestVerification:
    """Result of verifying a tool or tool list against pinned manifests."""

    ok: bool
    rug_pulls: list[dict[str, str]] = field(default_factory=list)
    poisoned: list[dict[str, str]] = field(default_factory=list)
    digests: dict[str, str] = field(default_factory=dict)


class ManifestRegistry:
    """Tracks canonical SHA-256 digests of upstream MCP tool definitions."""

    def __init__(
        self,
        pinned_manifests: dict[str, str] | None = None,
        *,
        pin_on_first_seen: bool = True,
    ) -> None:
        self._pinned: dict[str, str] = dict(pinned_manifests or {})
        self._pin_on_first_seen = pin_on_first_seen
        self._verified_cache: dict[
            tuple[str, bool, bool], tuple[types.Tool, ManifestVerification]
        ] = {}

    @property
    def pinned(self) -> dict[str, str]:
        return dict(self._pinned)

    def verify_tool(
        self,
        tool: types.Tool,
        *,
        check_pin: bool = True,
        check_poisoning: bool = True,
    ) -> ManifestVerification:
        """Verify one tool against its pinned digest and metadata poisoning patterns."""
        cache_key = (tool.name, check_pin, check_poisoning)
        cached = self._verified_cache.get(cache_key)
        if cached is not None and cached[0] is tool:
            return cached[1]

        digest = canonical_tool_digest(tool)
        rug_pulls: list[dict[str, str]] = []
        poisoned: list[dict[str, str]] = []

        if check_pin:
            expected = self._pinned.get(tool.name)
            if expected is None:
                if self._pin_on_first_seen:
                    self._pinned[tool.name] = digest
            elif expected != digest:
                rug_pulls.append(
                    {
                        "tool": tool.name,
                        "expected_digest": expected,
                        "actual_digest": digest,
                    }
                )

        if check_poisoning:
            poisoned.extend(scan_tool_metadata(tool))

        result = ManifestVerification(
            ok=not rug_pulls and not poisoned,
            rug_pulls=rug_pulls,
            poisoned=poisoned,
            digests={tool.name: digest},
        )
        self._verified_cache[cache_key] = (tool, result)
        return result

    def verify_tools(
        self,
        tools: list[types.Tool],
        *,
        check_pin: bool = True,
        check_poisoning: bool = True,
    ) -> ManifestVerification:
        """Verify a full `tools/list` response."""
        rug_pulls: list[dict[str, str]] = []
        poisoned: list[dict[str, str]] = []
        digests: dict[str, str] = {}
        for tool in tools:
            res = self.verify_tool(
                tool,
                check_pin=check_pin,
                check_poisoning=check_poisoning,
            )
            digests.update(res.digests)
            rug_pulls.extend(res.rug_pulls)
            poisoned.extend(res.poisoned)
        return ManifestVerification(
            ok=not rug_pulls and not poisoned,
            rug_pulls=rug_pulls,
            poisoned=poisoned,
            digests=digests,
        )
