"""Tool effect classification: READ | IDEMPOTENT | IRREVERSIBLE.

Precedence:
1. Explicit config in `ablate-guard.yaml` (`tools.<name>.effect`)
2. Upstream MCP tool annotations (`readOnlyHint` -> READ,
   `idempotentHint` -> IDEMPOTENT, `destructiveHint` -> IRREVERSIBLE)
3. `config.default_effect` (defaults to IRREVERSIBLE — fail closed on money)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum

from mcp import types

from ablate.guard.config import EffectClass, GuardConfig

logger = logging.getLogger(__name__)


class ClassificationSource(StrEnum):
    CONFIG = "config"
    ANNOTATIONS = "annotations"
    DEFAULT = "default"


@dataclass(frozen=True)
class Classification:
    effect: EffectClass
    source: ClassificationSource


def classify_tool(
    tool_name: str,
    tool: types.Tool | None,
    config: GuardConfig,
) -> Classification:
    """Classify a tool deterministically from config, annotations, or default."""
    tool_cfg = config.tools.get(tool_name)
    if tool_cfg is not None and tool_cfg.effect is not None:
        return Classification(effect=tool_cfg.effect, source=ClassificationSource.CONFIG)

    if tool is not None and tool.annotations is not None:
        ann = tool.annotations
        if ann.read_only_hint is True:
            effect = EffectClass.READ
        elif ann.idempotent_hint is True:
            effect = EffectClass.IDEMPOTENT
        elif ann.destructive_hint is True:
            effect = EffectClass.IRREVERSIBLE
        else:
            effect = None

        if effect is not None:
            logger.info(
                "Classified tool %s as %s from upstream annotations (override in config to lock)",
                tool_name,
                effect.value,
            )
            return Classification(effect=effect, source=ClassificationSource.ANNOTATIONS)

    return Classification(effect=config.default_effect, source=ClassificationSource.DEFAULT)
