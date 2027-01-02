"""Per-model token cost estimation in USD from a read-only pricing table.

依模型名稱估算 token 費用（美元）。純函式，表格是唯讀的 MappingProxyType。"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class ModelPricing:
    input_per_mtok: float
    output_per_mtok: float
    cached_input_per_mtok: float = 0.0


PRICES = MappingProxyType({
    "claude-opus-4-8": ModelPricing(5.0, 25.0, 0.5),
    "claude-opus-4-7": ModelPricing(5.0, 25.0, 0.5),
    "claude-opus-4-6": ModelPricing(5.0, 25.0, 0.5),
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
    "deepseek-r1": ModelPricing(0.55, 2.19, 0.14),
    "deepseek-chat": ModelPricing(0.27, 1.1, 0.07),
    "deepseek-v3": ModelPricing(0.27, 1.1, 0.07),
    "qwen-max": ModelPricing(1.6, 6.4, 0.0),
    "qwen-plus": ModelPricing(0.4, 1.2, 0.0),
    "qwen-turbo": ModelPricing(0.05, 0.2, 0.0),
    "qwen3-coder": ModelPricing(0.3, 1.2, 0.0),
    "qwen3.5": ModelPricing(0.15, 0.6, 0.0),
    "qwen3": ModelPricing(0.2, 0.8, 0.0),
    "llama-4-maverick": ModelPricing(0.2, 0.6, 0.0),
    "llama-4-scout": ModelPricing(0.1, 0.3, 0.0),
    "llama-3.3": ModelPricing(0.12, 0.3, 0.0),
    "glm-4": ModelPricing(0.3, 1.2, 0.0),
    "kimi-k2": ModelPricing(0.6, 2.5, 0.15),
    "minimax": ModelPricing(0.3, 1.2, 0.0),
})
LOCAL_MARKERS = ("local", "ollama", "llama.cpp", "llamacpp", "lmstudio", "gguf", "vllm", "localhost", "127.0.0.1")


def _is_local_model(name: str) -> bool:
    return any(m in name for m in LOCAL_MARKERS)


def lookup_pricing(model_name: str) -> ModelPricing | None:
    """依模型名稱查出最長前綴／子字串匹配的每百萬 token 價格；本機或未收錄回 None。"""
    name = (model_name or "").lower()
    if _is_local_model(name):
        return None
    hits = [k for k in PRICES if k in name]
    if not hits:
        return None
    return PRICES[max(hits, key=len)]


def format_rate_per_mtok(model_name: str) -> str:
    """格式化模型單價（每百萬 token 美元），供 /usage 顯示。"""
    name = (model_name or "").lower()
    if _is_local_model(name):
        return "$0 / 1M tokens (local)"
    price = lookup_pricing(model_name)
    if price is None:
        return "未收錄定價"
    base = f"${price.input_per_mtok:g} / ${price.output_per_mtok:g} per 1M tokens (in/out)"
    if price.cached_input_per_mtok > 0:
        return f"{base} · cache ${price.cached_input_per_mtok:g}"
    return base


def estimate_cost_usd(model_name: str, prompt_tokens: int, completion_tokens: int,
                      cached_tokens: int = 0) -> float | None:
    """cached_tokens 是 prompt_tokens 裡命中快取的部分。本機模型回 0.0，認不得的模型回 None。
    價格表裡最長、且是模型名稱子字串的鍵勝出。"""
    name = (model_name or "").lower()
    if _is_local_model(name):
        return 0.0
    price = lookup_pricing(model_name)
    if price is None:
        return None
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
