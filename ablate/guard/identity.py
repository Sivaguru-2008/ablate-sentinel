"""Schema-determined effect identity computation (Section 2.2).

Computes a deterministic effect identity from `(scope, tool, normalized args)`
so rephrased retries (`100` vs `100.00`, reordered keys, rephrased `reason`)
resolve to the exact same identity within the configured window.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from ablate.guard.canonical import canonical_json, normalize_field
from ablate.guard.config import GuardConfig, IdentityConfig, IdentityScope

# Free-text fields excluded from default identity when no explicit `keys` list is given.
DEFAULT_EXCLUDED_FREE_TEXT_FIELDS: frozenset[str] = frozenset(
    {"reason", "memo", "description"}
)

# Canonical resource identifier fields used by Ablate Sentinel's drift shield
# when an explicit `resource_keys` list is not configured on a tool.
DEFAULT_RESOURCE_KEY_FIELDS: tuple[str, ...] = (
    "payment_intent",
    "payment_intent_id",
    "charge",
    "charge_id",
    "invoice",
    "invoice_id",
    "subscription",
    "subscription_id",
    "order_id",
    "transfer_group",
)


@dataclass(frozen=True)
class CallContext:
    """Caller context for scoping effect identities."""

    tenant: str = "default"
    session_id: str = "default"
    run_id: str | None = None
    intent_repeat: bool = False


@dataclass(frozen=True)
class EffectIdentity:
    identity: str
    tool: str
    scope_key: str
    args_canonical: str
    args_hash: str
    window_seconds: float
    resource_key: str | None = None


def _resolve_scope_key(scope: IdentityScope, ctx: CallContext) -> str:
    if scope == IdentityScope.TENANT:
        return f"tenant:{ctx.tenant}"
    if scope == IdentityScope.RUN:
        run_part = ctx.run_id if ctx.run_id else ctx.session_id
        return f"run:{ctx.tenant}:{run_part}"
    return f"session:{ctx.tenant}:{ctx.session_id}"


def compute_resource_key(
    tool_name: str,
    raw_args: dict[str, Any],
    scope_key: str,
    id_cfg: IdentityConfig,
) -> str | None:
    """Compute a resource-level lock key (e.g. scope + tool + payment_intent).

    Unlike `identity`, this deliberately excludes amount/currency/reason so that
    an agent retry with *drifted arguments* against an IN_FLIGHT or AMBIGUOUS
    irreversible transaction still collides with the unresolved lock.
    """
    selected: dict[str, Any] = {}
    if id_cfg.resource_keys is not None:
        for key in id_cfg.resource_keys:
            if key in raw_args and raw_args[key] is not None:
                selected[key] = raw_args[key]
    else:
        for key in DEFAULT_RESOURCE_KEY_FIELDS:
            if key in raw_args and raw_args[key] is not None:
                selected[key] = raw_args[key]
                break
    if not selected:
        return None
    resource_canonical = canonical_json(selected)
    preimage = f"res|{scope_key}|{tool_name}|{resource_canonical}".encode()
    return hashlib.sha256(preimage).hexdigest()


def compute_effect_identity(
    tool_name: str,
    arguments: dict[str, Any] | None,
    ctx: CallContext,
    config: GuardConfig,
) -> EffectIdentity:
    """Compute a deterministic `EffectIdentity` for a tool call."""
    raw_args = dict(arguments or {})
    tool_cfg = config.tools.get(tool_name)
    id_cfg = (
        tool_cfg.identity
        if tool_cfg is not None and tool_cfg.identity is not None
        else IdentityConfig()
    )

    if id_cfg.keys is not None:
        selected: dict[str, Any] = {}
        for key in id_cfg.keys:
            if key in raw_args and raw_args[key] is not None:
                val = raw_args[key]
                if key in id_cfg.normalize:
                    val = normalize_field(val, id_cfg.normalize[key])
                selected[key] = val
    else:
        selected = {}
        for key, val in raw_args.items():
            if key in DEFAULT_EXCLUDED_FREE_TEXT_FIELDS or val is None:
                continue
            if key in id_cfg.normalize:
                val = normalize_field(val, id_cfg.normalize[key])
            selected[key] = val

    scope_key = _resolve_scope_key(id_cfg.scope, ctx)
    args_canonical = canonical_json(selected)
    args_hash = hashlib.sha256(args_canonical.encode()).hexdigest()
    preimage = f"{scope_key}|{tool_name}|{args_canonical}".encode()
    identity = hashlib.sha256(preimage).hexdigest()
    resource_key = compute_resource_key(tool_name, raw_args, scope_key, id_cfg)

    return EffectIdentity(
        identity=identity,
        tool=tool_name,
        scope_key=scope_key,
        args_canonical=args_canonical,
        args_hash=args_hash,
        window_seconds=id_cfg.window_seconds,
        resource_key=resource_key,
    )
