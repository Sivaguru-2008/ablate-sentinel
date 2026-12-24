"""Deterministic injectable faults for the fake billing world.

Faults are keyed by `(tool_name, nth_call)` (1-indexed) so scenario runs are
100% reproducible across test runs and chaos tests.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from enum import StrEnum


class FaultType(StrEnum):
    TIMEOUT_AFTER_COMMIT = "timeout_after_commit"
    TIMEOUT_BEFORE_COMMIT = "timeout_before_commit"
    HTTP_500_BEFORE_COMMIT = "http_500_before_commit"
    LATENCY_MS = "latency_ms"


class BillingFaultError(RuntimeError):
    """Base error raised when an injected fault fires."""

    def __init__(self, fault: FaultType, tool: str, call_number: int, message: str) -> None:
        super().__init__(message)
        self.fault = fault
        self.tool = tool
        self.call_number = call_number


class BillingTimeoutError(BillingFaultError):
    """Simulated upstream timeout (before or after state commit)."""


class BillingUpstream500Error(BillingFaultError):
    """Simulated upstream HTTP 500 error before state commit."""


@dataclass(frozen=True)
class FaultSpec:
    """Single fault rule triggered on the `nth_call` (1-indexed) to `tool`."""

    tool: str
    nth_call: int
    fault: FaultType
    delay_ms: int = 0
    message: str | None = None

    def __post_init__(self) -> None:
        if self.nth_call < 1:
            raise ValueError("nth_call must be >= 1 (1-indexed)")
        if self.delay_ms < 0:
            raise ValueError("delay_ms must be >= 0")


@dataclass
class FaultInjector:
    """Tracks per-tool call counts and fires configured faults deterministically."""

    specs: list[FaultSpec] = field(default_factory=list)
    _counts: dict[str, int] = field(default_factory=dict, init=False, repr=False)

    def reset(self) -> None:
        self._counts.clear()

    def next_call(self, tool: str) -> tuple[int, list[FaultSpec]]:
        """Increment and return `(call_number, matching_specs)` for `tool`."""
        n = self._counts.get(tool, 0) + 1
        self._counts[tool] = n
        matched = [s for s in self.specs if s.tool == tool and s.nth_call == n]
        return n, matched

    def check_before_commit(self, tool: str, call_number: int, matched: list[FaultSpec]) -> None:
        """Apply synchronous pre-commit faults (latency, timeout_before_commit, http_500)."""
        for spec in matched:
            if spec.fault == FaultType.LATENCY_MS and spec.delay_ms > 0:
                time.sleep(spec.delay_ms / 1000.0)
            elif spec.fault == FaultType.TIMEOUT_BEFORE_COMMIT:
                if spec.delay_ms > 0:
                    time.sleep(spec.delay_ms / 1000.0)
                msg = (
                    spec.message
                    or f"Simulated timeout before commit on {tool} call #{call_number}"
                )
                raise BillingTimeoutError(spec.fault, tool, call_number, msg)
            elif spec.fault == FaultType.HTTP_500_BEFORE_COMMIT:
                msg = (
                    spec.message
                    or f"Simulated HTTP 500 before commit on {tool} call #{call_number}"
                )
                raise BillingUpstream500Error(spec.fault, tool, call_number, msg)

    def check_after_commit(self, tool: str, call_number: int, matched: list[FaultSpec]) -> None:
        """Apply synchronous post-commit faults (timeout_after_commit)."""
        for spec in matched:
            if spec.fault == FaultType.TIMEOUT_AFTER_COMMIT:
                if spec.delay_ms > 0:
                    time.sleep(spec.delay_ms / 1000.0)
                msg = (
                    spec.message
                    or f"Simulated timeout after commit on {tool} call #{call_number}"
                )
                raise BillingTimeoutError(spec.fault, tool, call_number, msg)

    async def check_before_commit_async(
        self, tool: str, call_number: int, matched: list[FaultSpec]
    ) -> None:
        """Async variant of `check_before_commit` (uses `asyncio.sleep`)."""
        for spec in matched:
            if spec.fault == FaultType.LATENCY_MS and spec.delay_ms > 0:
                await asyncio.sleep(spec.delay_ms / 1000.0)
            elif spec.fault == FaultType.TIMEOUT_BEFORE_COMMIT:
                if spec.delay_ms > 0:
                    await asyncio.sleep(spec.delay_ms / 1000.0)
                msg = (
                    spec.message
                    or f"Simulated timeout before commit on {tool} call #{call_number}"
                )
                raise BillingTimeoutError(spec.fault, tool, call_number, msg)
            elif spec.fault == FaultType.HTTP_500_BEFORE_COMMIT:
                msg = (
                    spec.message
                    or f"Simulated HTTP 500 before commit on {tool} call #{call_number}"
                )
                raise BillingUpstream500Error(spec.fault, tool, call_number, msg)

    async def check_after_commit_async(
        self, tool: str, call_number: int, matched: list[FaultSpec]
    ) -> None:
        """Async variant of `check_after_commit` (uses `asyncio.sleep`)."""
        for spec in matched:
            if spec.fault == FaultType.TIMEOUT_AFTER_COMMIT:
                if spec.delay_ms > 0:
                    await asyncio.sleep(spec.delay_ms / 1000.0)
                msg = (
                    spec.message
                    or f"Simulated timeout after commit on {tool} call #{call_number}"
                )
                raise BillingTimeoutError(spec.fault, tool, call_number, msg)
