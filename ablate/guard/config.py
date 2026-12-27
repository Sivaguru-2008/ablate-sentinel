"""Pydantic configuration models for `ablate-guard.yaml`.

Unknown keys are rejected (`extra="forbid"`) per Section 2.1 of the build plan.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ablate.guard.canonical import parse_duration


class EffectClass(StrEnum):
    READ = "READ"
    IDEMPOTENT = "IDEMPOTENT"
    IRREVERSIBLE = "IRREVERSIBLE"


class GuardMode(StrEnum):
    SHADOW = "shadow"
    ENFORCE = "enforce"


class UpstreamTransport(StrEnum):
    STDIO = "stdio"
    STREAMABLE_HTTP = "streamable_http"


class IdentityScope(StrEnum):
    TENANT = "tenant"
    SESSION = "session"
    RUN = "run"


class PolicyRuleType(StrEnum):
    MAX_AMOUNT = "max_amount"
    REQUIRE_APPROVAL_OVER = "require_approval_over"
    PER_CUSTOMER_LIMIT = "per_customer_limit"
    REFUND_WITHIN_REFUNDABLE = "refund_within_refundable"
    ALLOWED_CURRENCIES = "allowed_currencies"
    DENY_TOOL = "deny_tool"
    ALLOW_ONLY_TOOLS = "allow_only_tools"
    REPEAT_REQUIRES_APPROVAL = "repeat_requires_approval"
    BUSINESS_HOURS_ONLY = "business_hours_only"
    PROVENANCE_GUARD = "provenance_guard"


class PolicyRuleConfig(BaseModel):
    """Declarative YAML policy rule (Section M4.1–M4.2)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    type: PolicyRuleType
    tools: list[str] | None = None
    mode: GuardMode | None = None

    # Amount / currency rules (`max_amount`, `require_approval_over`, `allowed_currencies`)
    limit: float | None = Field(default=None, ge=0)
    limits_by_currency: dict[str, float] = Field(default_factory=dict)
    threshold: float | None = Field(default=None, ge=0)
    thresholds_by_currency: dict[str, float] = Field(default_factory=dict)
    currencies: list[str] = Field(default_factory=list)
    amount_field: str = "amount"
    currency_field: str = "currency"
    default_currency: str = "usd"

    # Lookup-assisted rules (`refund_within_refundable`, currency/customer resolution)
    lookup_tool: str | None = None
    payment_intent_field: str = "payment_intent"

    # Per-customer rolling window rules (`per_customer_limit`)
    window: str = "24h"
    max_count: int | None = Field(default=None, ge=1)
    max_sum: float | None = Field(default=None, ge=0)
    customer_field: str = "customer"

    # Business hours rules (`business_hours_only`)
    timezone: str = "UTC"
    start_hour: int = Field(default=9, ge=0, le=23)
    end_hour: int = Field(default=17, ge=1, le=24)
    weekdays_only: bool = True
    action: Literal["DENY", "HOLD"] = "HOLD"

    # Proxy-native provenance rules (`provenance_guard`)
    protected_fields: list[str] = Field(default_factory=list)
    allow_if_in_trusted_read: bool = True

    @field_validator("window")
    @classmethod
    def _validate_rule_window(cls, v: str) -> str:
        parse_duration(v)
        return v

    @model_validator(mode="after")
    def _validate_rule_fields(self) -> PolicyRuleConfig:
        if self.type == PolicyRuleType.MAX_AMOUNT:
            if self.limit is None and not self.limits_by_currency:
                raise ValueError(
                    f"Rule {self.id!r} (max_amount) requires 'limit' or 'limits_by_currency'"
                )
        elif self.type == PolicyRuleType.REQUIRE_APPROVAL_OVER:
            if self.threshold is None and not self.thresholds_by_currency:
                raise ValueError(
                    f"Rule {self.id!r} (require_approval_over) requires "
                    "'threshold' or 'thresholds_by_currency'"
                )
        elif self.type == PolicyRuleType.PER_CUSTOMER_LIMIT:
            if self.max_count is None and self.max_sum is None:
                raise ValueError(
                    f"Rule {self.id!r} (per_customer_limit) requires 'max_count' or 'max_sum'"
                )
        elif self.type == PolicyRuleType.ALLOWED_CURRENCIES:
            if not self.currencies:
                raise ValueError(
                    f"Rule {self.id!r} (allowed_currencies) requires non-empty 'currencies'"
                )
        elif self.type in (PolicyRuleType.DENY_TOOL, PolicyRuleType.ALLOW_ONLY_TOOLS):
            if not self.tools:
                raise ValueError(
                    f"Rule {self.id!r} ({self.type.value}) requires non-empty 'tools'"
                )
        elif self.type == PolicyRuleType.BUSINESS_HOURS_ONLY:
            if self.start_hour >= self.end_hour:
                raise ValueError(
                    f"Rule {self.id!r} (business_hours_only) requires start_hour < end_hour"
                )
        return self

    @property
    def window_seconds(self) -> float:
        return parse_duration(self.window)


class IdentityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keys: list[str] | None = None
    resource_keys: list[str] | None = None
    normalize: dict[str, str] = Field(default_factory=dict)
    scope: IdentityScope = IdentityScope.SESSION
    window: str = "10m"

    @field_validator("window")
    @classmethod
    def _validate_window(cls, v: str) -> str:
        parse_duration(v)
        return v

    @property
    def window_seconds(self) -> float:
        return parse_duration(self.window)


class ReconcileConfig(BaseModel):
    """Per-tool reconciliation config for resolving AMBIGUOUS effects (M3.6 + Sentinel)."""

    model_config = ConfigDict(extra="forbid")

    tool: str = Field(..., min_length=1)
    args_map: dict[str, str] = Field(default_factory=dict)
    list_path: str = "data"
    match_fields: dict[str, str] = Field(default_factory=dict)
    normalize: dict[str, str] = Field(default_factory=dict)
    created_after_field: str | None = "created_at"
    clock_skew_seconds: float = Field(default=5.0, ge=0)
    # Sentinel authoritative reconciliation guards (ForgeHacks Dec 2026)
    min_age_seconds: float = Field(default=0.0, ge=0)
    allow_auto_retry_on_absence: bool = True
    pagination_flag_field: str = "has_more"
    cursor_param: str | None = None
    max_pages: int = Field(default=1, ge=1, le=20)


class StoreConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backend: Literal["sqlite", "postgres"] = "sqlite"
    sqlite_path: str = ":memory:"
    postgres_url: str | None = None

    @model_validator(mode="after")
    def _validate_backend(self) -> StoreConfig:
        if self.backend == "postgres" and not self.postgres_url:
            raise ValueError("Store backend 'postgres' requires 'postgres_url'")
        return self


class UpstreamConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1)
    transport: UpstreamTransport
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] | None = None
    cwd: str | None = None
    url: str | None = None
    tool_prefix: str | None = None
    timeout_seconds: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _validate_transport_fields(self) -> UpstreamConfig:
        if self.transport == UpstreamTransport.STDIO:
            if not self.command:
                raise ValueError(f"Upstream {self.name!r} with stdio transport requires 'command'")
            if self.url is not None:
                raise ValueError(f"Upstream {self.name!r} with stdio transport must not set 'url'")
        elif self.transport == UpstreamTransport.STREAMABLE_HTTP:
            if not self.url:
                raise ValueError(
                    f"Upstream {self.name!r} with streamable_http transport requires 'url'"
                )
            if self.command is not None:
                raise ValueError(
                    f"Upstream {self.name!r} with streamable_http transport must not set 'command'"
                )
        return self


class CompensateConfig(BaseModel):
    """Per-tool compensation mapping for reverse-order rollback (M8)."""

    model_config = ConfigDict(extra="forbid")

    tool: str | None = None
    args_map: dict[str, Any] = Field(default_factory=dict)
    compensable: bool = True


class ToolConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    effect: EffectClass | None = None
    timeout_seconds: float | None = Field(default=None, gt=0)
    mode: GuardMode | None = None
    identity: IdentityConfig | None = None
    reconcile: ReconcileConfig | None = None
    compensate: CompensateConfig | None = None
    untrusted_output: bool = False


class GuardConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    tenant: str = "default"
    mode: GuardMode = GuardMode.SHADOW
    default_effect: EffectClass = EffectClass.IRREVERSIBLE
    default_timeout_seconds: float = Field(default=30.0, gt=0)
    lookup_timeout_seconds: float = Field(default=5.0, gt=0)
    inflight_wait_seconds: float = Field(default=10.0, gt=0)
    approval_wait_seconds: float = Field(default=0.0, ge=0)
    approval_ttl_seconds: float = Field(default=86400.0, gt=0)
    shadow_still_suppress_duplicates: bool = False
    redact_fields: list[str] = Field(default_factory=list)
    audit_anchor_to: str | None = None
    manifest_pinning: bool = False
    block_poisoned_manifests: bool = False
    pinned_manifests: dict[str, str] = Field(default_factory=dict)
    provenance_enabled: bool = False
    # Sentinel drift shield: block concurrent/drifted retries on an unresolved resource
    sentinel_resource_lock: bool = True
    sentinel_resource_lock_wait_seconds: float = Field(default=0.0, ge=0.0)
    store: StoreConfig = Field(default_factory=StoreConfig)
    upstreams: list[UpstreamConfig] = Field(default_factory=list)
    tools: dict[str, ToolConfig] = Field(default_factory=dict)
    policies: list[PolicyRuleConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_unique_upstreams(self) -> GuardConfig:
        seen: set[str] = set()
        for up in self.upstreams:
            if up.name in seen:
                raise ValueError(f"Duplicate upstream name: {up.name!r}")
            seen.add(up.name)
        seen_rules: set[str] = set()
        for rule in self.policies:
            if rule.id in seen_rules:
                raise ValueError(f"Duplicate policy rule id: {rule.id!r}")
            seen_rules.add(rule.id)
        return self

    def timeout_for_tool(self, tool_name: str, upstream_timeout: float | None = None) -> float:
        tool_cfg = self.tools.get(tool_name)
        if tool_cfg is not None and tool_cfg.timeout_seconds is not None:
            return tool_cfg.timeout_seconds
        if upstream_timeout is not None:
            return upstream_timeout
        return self.default_timeout_seconds

    def mode_for_tool(self, tool_name: str) -> GuardMode:
        tool_cfg = self.tools.get(tool_name)
        if tool_cfg is not None and tool_cfg.mode is not None:
            return tool_cfg.mode
        return self.mode


def load_config(path: str | Path) -> GuardConfig:
    """Load and validate an `ablate-guard.yaml` file."""
    raw_text = Path(path).read_text(encoding="utf-8")
    data: Any = yaml.safe_load(raw_text)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"Guard config at {path} must be a YAML mapping")
    return GuardConfig.model_validate(data)
