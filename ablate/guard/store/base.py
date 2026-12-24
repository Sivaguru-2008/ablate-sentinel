"""Store protocol, effect state enum, and record types for the Guard fence."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from ablate.guard.identity import EffectIdentity


class StoreError(RuntimeError):
    """Raised when the backing fence store fails or is unavailable."""


class EffectState(StrEnum):
    PENDING = "PENDING"
    EXECUTING = "EXECUTING"
    COMMITTED = "COMMITTED"
    FAILED = "FAILED"
    AMBIGUOUS = "AMBIGUOUS"
    RECONCILED_COMMITTED = "RECONCILED_COMMITTED"
    RECONCILED_FAILED = "RECONCILED_FAILED"


class AcquireOutcome(StrEnum):
    ACQUIRED = "ACQUIRED"
    DUPLICATE_COMMITTED = "DUPLICATE_COMMITTED"
    IN_FLIGHT = "IN_FLIGHT"
    AMBIGUOUS = "AMBIGUOUS"


@dataclass(frozen=True)
class EffectRecord:
    identity: str
    tool: str
    scope_key: str
    state: EffectState
    attempt: int
    args_canonical: str
    args_hash: str
    result_json: str | None
    error: str | None
    created_at: float
    updated_at: float
    expires_at: float


@dataclass(frozen=True)
class AcquireResult:
    outcome: AcquireOutcome
    record: EffectRecord


class Store(Protocol):
    """Transactional storage interface for Guard's idempotency fence."""

    def initialize(self, now: float) -> None: ...

    def close(self) -> None: ...

    def acquire_effect(
        self,
        effect_id: EffectIdentity,
        now: float,
        inflight_wait_seconds: float,
    ) -> AcquireResult: ...

    def get_effect(self, identity: str) -> EffectRecord | None: ...

    def mark_executing(self, identity: str, attempt: int, now: float) -> EffectRecord: ...

    def mark_committed(
        self,
        identity: str,
        attempt: int,
        result_json: str,
        now: float,
        expires_at: float,
    ) -> EffectRecord: ...

    def mark_failed(
        self,
        identity: str,
        attempt: int,
        error: str,
        now: float,
    ) -> EffectRecord: ...

    def mark_ambiguous(
        self,
        identity: str,
        attempt: int,
        error: str,
        now: float,
    ) -> EffectRecord: ...

    def mark_reconciled_committed(
        self,
        identity: str,
        result_json: str,
        now: float,
        expires_at: float,
    ) -> EffectRecord: ...

    def mark_reconciled_failed(
        self,
        identity: str,
        error: str,
        now: float,
    ) -> EffectRecord: ...

    def recover_stale_executing(
        self,
        now: float,
        inflight_wait_seconds: float,
    ) -> int: ...

    def list_committed_effects(
        self,
        *,
        tool: str | None = None,
        since: float = 0.0,
    ) -> list[EffectRecord]: ...
