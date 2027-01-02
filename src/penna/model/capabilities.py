"""Single source of truth for per-provider/dialect decoding parameter capabilities and effort levels."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field

from penna.model.client import OPENAI_EFFORT_LEVELS
from penna.model.dialect import EngineProbe
from penna.model.providers.anthropic import AnthropicModel
from penna.model.providers.codex import CodexModel
from penna.model.providers.gemini import GeminiModel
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


@dataclass(frozen=True)
class ServerCapabilities:
    supported_decoding_params: frozenset[str]
    effort_levels: tuple[str, ...]
    server_defaults: dict[str, object] = field(default_factory=dict)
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
        supported, effort_levels = AnthropicModel.capabilities_for(model_name)
    elif prov == "gemini":
        supported, effort_levels = GeminiModel.capabilities_for(model_name)
    elif prov == "codex":
        supported, effort_levels = CodexModel.capabilities_for(model_name)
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
