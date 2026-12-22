"""Single source of truth for per-provider/dialect decoding parameter capabilities and effort levels."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

from penna.model.client import OPENAI_EFFORT_LEVELS
from penna.model.dialect import EngineProbe
from penna.model.providers.anthropic import ANTHROPIC_EFFORT_LEVELS
from penna.model.providers.codex import CODEX_EFFORT_LEVELS
from penna.model.providers.gemini import GEMINI3_EFFORT_LEVELS, GEMINI25_EFFORT_BUDGETS
from penna.model.structured import has_structured_rejection

DECODING_PARAM_NAMES: tuple[str, ...] = (
    "effort",
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "presence_penalty",
    "repetition_penalty",
    "max_tokens",
    "seed",
)

_ALL_DECODING_PARAMS: frozenset[str] = frozenset(DECODING_PARAM_NAMES)
_LOCAL_DIALECT_PARAMS: dict[str, frozenset[str]] = {
    "llamacpp": _ALL_DECODING_PARAMS,
    "vllm": _ALL_DECODING_PARAMS,
    "sglang": _ALL_DECODING_PARAMS,
    "lmstudio": _ALL_DECODING_PARAMS,
    "ollama": _ALL_DECODING_PARAMS,
    "generic": _ALL_DECODING_PARAMS,
}

# Matches src/penna/model/providers/anthropic.py prefix rules.
_ANTHROPIC_SAMPLING_PREFIXES: tuple[str, ...] = (
    "claude-opus-4-5",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-haiku-4-5",
)
_ANTHROPIC_EFFORT_PREFIXES: tuple[str, ...] = (
    "claude-fable",
    "claude-mythos",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-haiku-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-opus-4-5",
)

# Matches src/penna/model/providers/gemini.py version rules.
_GEMINI_VERSION_RX = re.compile(r"gemini-(\d+)(?:\.(\d+))?")

_CODEX_PARAMS: frozenset[str] = frozenset({"max_tokens", "top_p", "effort"})


def _anthropic_has_prefix(model_name: str, prefixes: tuple[str, ...]) -> bool:
    key = model_name.rsplit("/", 1)[-1].strip().lower()
    return any(key == p or key.startswith(p + "-") for p in prefixes)


def _gemini_bare_name(model_name: str) -> str:
    name = model_name.strip()
    return name[len("models/"):] if name.startswith("models/") else name


def _gemini_ignores_sampling(model_name: str) -> bool:
    match = _GEMINI_VERSION_RX.match(_gemini_bare_name(model_name))
    if match is None:
        return False
    major, minor = int(match[1]), int(match[2] or 0)
    return major >= 4 or (major == 3 and minor >= 6)


def _gemini_supports_thinking(model_name: str) -> bool:
    name = _gemini_bare_name(model_name)
    if not name.startswith("gemini"):
        return False
    match = _GEMINI_VERSION_RX.match(name)
    return match is None or (int(match[1]), int(match[2] or 0)) >= (2, 5)


def _gemini_uses_thinking_level(model_name: str) -> bool:
    if not _gemini_supports_thinking(model_name):
        return False
    match = _GEMINI_VERSION_RX.match(_gemini_bare_name(model_name))
    return match is None or int(match[1]) >= 3


@dataclass(frozen=True)
class ServerCapabilities:
    supported_decoding_params: frozenset[str]
    effort_levels: tuple[str, ...]
    server_defaults: dict[str, Any] = field(default_factory=dict)
    context_ceiling: int | None = None
    probed_slots: int | None = None
    probed_models: tuple[str, ...] = ()
    supports_structured_outputs: bool = True


def capabilities_for_node(
    provider: str,
    dialect: str = "generic",
    model_name: str = "",
    probe: EngineProbe | None = None,
    rejected_params: Collection[str] = (),
) -> ServerCapabilities:
    """Return decoding parameter capabilities and probed facts for a model node."""
    prov = (provider or "openai").strip().lower()
    dial = (dialect or "generic").strip().lower()
    rejected = {str(p).strip() for p in rejected_params if p}
    if "reasoning_effort" in rejected:
        rejected.add("effort")

    if prov == "anthropic":
        params = {"max_tokens"}
        if _anthropic_has_prefix(model_name, _ANTHROPIC_SAMPLING_PREFIXES):
            params.update(("temperature", "top_p", "top_k"))
        if _anthropic_has_prefix(model_name, _ANTHROPIC_EFFORT_PREFIXES):
            effort_levels: tuple[str, ...] = ANTHROPIC_EFFORT_LEVELS
            params.add("effort")
        else:
            effort_levels = ()
        supported = frozenset(params)
    elif prov == "gemini":
        params = {"max_tokens", "seed", "presence_penalty"}
        if not _gemini_ignores_sampling(model_name):
            params.update(("temperature", "top_p", "top_k"))
        if _gemini_supports_thinking(model_name):
            effort_levels = (
                GEMINI3_EFFORT_LEVELS
                if _gemini_uses_thinking_level(model_name)
                else tuple(GEMINI25_EFFORT_BUDGETS)
            )
            params.add("effort")
        else:
            effort_levels = ()
        supported = frozenset(params)
    elif prov == "codex":
        supported = _CODEX_PARAMS
        effort_levels = CODEX_EFFORT_LEVELS
    else:
        supported = _LOCAL_DIALECT_PARAMS.get(dial, _ALL_DECODING_PARAMS)
        effort_levels = OPENAI_EFFORT_LEVELS

    if rejected:
        supported = supported - rejected
        if "effort" not in supported:
            effort_levels = ()

    supports_structured = prov != "anthropic" and not has_structured_rejection(rejected)

    return ServerCapabilities(
        supported_decoding_params=supported,
        effort_levels=effort_levels,
        server_defaults=dict(probe.default_sampling) if probe is not None else {},
        context_ceiling=probe.context_tokens if probe is not None else None,
        probed_slots=probe.slots if probe is not None else None,
        probed_models=tuple(probe.models) if probe is not None else (),
        supports_structured_outputs=supports_structured,
    )
