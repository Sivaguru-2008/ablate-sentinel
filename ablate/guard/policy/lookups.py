"""Per-call cached read-only upstream lookups for policy rules (M4.3)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from mcp import types

from ablate.guard.canonical import canonical_json
from ablate.guard.reconcile import ReadToolCaller


class PolicyLookupError(RuntimeError):
    """Raised when a read-only upstream lookup required by a policy fails."""

    def __init__(self, tool: str, reason: str) -> None:
        super().__init__(f"Policy lookup '{tool}' failed: {reason}")
        self.tool = tool
        self.reason = reason


def _extract_dict(res: types.CallToolResult) -> dict[str, Any] | None:
    if isinstance(res.structured_content, dict):
        return res.structured_content
    for block in res.content:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


class LookupCache:
    """Per-call cache for read-only upstream lookups with timeout enforcement."""

    def __init__(
        self,
        caller: ReadToolCaller | None,
        *,
        timeout_seconds: float = 5.0,
        static_responses: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._caller = caller
        self._timeout = timeout_seconds
        self._static = dict(static_responses or {})
        self._cache: dict[str, dict[str, Any]] = {}

    async def lookup(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        cache_key = f"{tool}|{canonical_json(arguments)}"
        if cache_key in self._cache:
            return self._cache[cache_key]

        # Support offline `ablate guard policy test` via static mock responses.
        if cache_key in self._static:
            self._cache[cache_key] = self._static[cache_key]
            return self._static[cache_key]
        if tool in self._static:
            self._cache[cache_key] = self._static[tool]
            return self._static[tool]

        if self._caller is None:
            raise PolicyLookupError(tool, "No upstream read caller available")

        try:
            res = await asyncio.wait_for(
                self._caller(tool, arguments),
                timeout=self._timeout,
            )
        except TimeoutError as exc:
            raise PolicyLookupError(tool, f"timed out after {self._timeout:.1f}s") from exc
        except Exception as exc:
            raise PolicyLookupError(tool, str(exc)) from exc

        if res.is_error:
            msg = "upstream returned tool error"
            for block in res.content:
                text = getattr(block, "text", None)
                if isinstance(text, str) and text.strip():
                    msg = text.strip()
                    break
            raise PolicyLookupError(tool, msg)

        data = _extract_dict(res)
        if data is None:
            raise PolicyLookupError(tool, "upstream did not return a JSON object")

        self._cache[cache_key] = data
        return data
