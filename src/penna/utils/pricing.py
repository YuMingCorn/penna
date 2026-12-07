"""依模型名稱估算 token 費用（美元）。純函式，表格是唯讀的 MappingProxyType。"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class ModelPricing:
    input_per_mtok: float
    output_per_mtok: float
    cached_input_per_mtok: float = 0.0


PRICES = MappingProxyType({
    "claude-opus-4-5": ModelPricing(5.0, 25.0, 0.5),
    "claude-opus-5": ModelPricing(5.0, 25.0, 0.5),
    "claude-opus": ModelPricing(15.0, 75.0, 1.5),
    "claude-sonnet": ModelPricing(3.0, 15.0, 0.3),
    "claude-haiku": ModelPricing(1.0, 5.0, 0.1),
    "claude-fable": ModelPricing(5.0, 25.0, 0.5),
    "gpt-4o-mini": ModelPricing(0.15, 0.6, 0.075),
    "gpt-4o": ModelPricing(2.5, 10.0, 1.25),
    "gpt-5-nano": ModelPricing(0.05, 0.4, 0.005),
    "gpt-5-mini": ModelPricing(0.25, 2.0, 0.025),
    "gpt-5": ModelPricing(1.25, 10.0, 0.125),
    "o3-mini": ModelPricing(1.1, 4.4, 0.55),
    "o3": ModelPricing(2.0, 8.0, 0.5),
    "o4-mini": ModelPricing(1.1, 4.4, 0.275),
    "gemini-2.5-flash-lite": ModelPricing(0.1, 0.4, 0.01),
    "gemini-2.5-flash": ModelPricing(0.3, 2.5, 0.03),
    "gemini-2.5-pro": ModelPricing(1.25, 10.0, 0.125),
    "gemini-3-flash": ModelPricing(0.5, 3.0, 0.05),
    "gemini-3-pro": ModelPricing(2.0, 12.0, 0.2),
    "deepseek-reasoner": ModelPricing(0.55, 2.19, 0.14),
    "deepseek-chat": ModelPricing(0.27, 1.1, 0.07),
    "qwen-max": ModelPricing(1.6, 6.4, 0.0),
    "qwen-plus": ModelPricing(0.4, 1.2, 0.0),
    "qwen-turbo": ModelPricing(0.05, 0.2, 0.0),
})
LOCAL_MARKERS = ("local", "ollama", "llama.cpp", "llamacpp", "lmstudio", "gguf", "vllm", "localhost", "127.0.0.1")


def pricing_for(model_name: str) -> ModelPricing | None:
    """最長的表格鍵是模型名稱的子字串者勝；認不得回 None。"""
    name = (model_name or "").lower()
    hits = [k for k in PRICES if k in name]
    return PRICES[max(hits, key=len)] if hits else None


def is_local(model_name: str) -> bool:
    name = (model_name or "").lower()
    return any(m in name for m in LOCAL_MARKERS)


def estimate_cost_usd(model_name: str, prompt_tokens: int, completion_tokens: int,
                      cached_tokens: int = 0) -> float | None:
    """cached_tokens 是 prompt_tokens 裡命中快取的部分。本機模型回 0.0，認不得的模型回 None。"""
    price = pricing_for(model_name)
    if price is None:
        return 0.0 if is_local(model_name) else None
    cached = max(0, min(cached_tokens or 0, prompt_tokens or 0))
    fresh = max(0, (prompt_tokens or 0) - cached)
    return (fresh * price.input_per_mtok + cached * price.cached_input_per_mtok
            + max(0, completion_tokens or 0) * price.output_per_mtok) / 1_000_000


def format_cost_usd(cost: float | None) -> str:
    if cost is None:
        return "cost n/a"
    if cost == 0:
        return "$0.0000 (local)"
    return f"${cost:.4f}"
