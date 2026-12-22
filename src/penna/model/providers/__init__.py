"""Provider dispatch table mapping provider names to ModelClient classes.

模型 provider 的分派表：一個名稱對應一個 ModelClient 類別。

openai 是既有的 OpenAI 相容端點（地端 llama.cpp、vLLM、Ollama、SGLang，或任何相容服務）；
anthropic、gemini、codex 是各家的原生 API。全部都收 OpenAI 格式的訊息、輸出 penna 的事件。
"""
from __future__ import annotations

from typing import Any

from penna.config.primitives import env_str
from penna.model.client import OpenAIModel
from penna.model.providers.anthropic import AnthropicModel
from penna.model.providers.codex import CodexModel
from penna.model.providers.gemini import GeminiModel

PROVIDERS: dict[str, type[OpenAIModel]] = {
    "openai": OpenAIModel,
    "anthropic": AnthropicModel,
    "gemini": GeminiModel,
    "codex": CodexModel,
}
DEFAULT_PROVIDER = "openai"


def validated_provider(name: str) -> str:
    key = (name or DEFAULT_PROVIDER).strip().lower()
    if key not in PROVIDERS:
        raise ValueError(f"provider 必須是 {'、'.join(PROVIDERS)} 之一，收到 {name!r}")
    return key


def provider_key_from_env(provider: str) -> str:
    """這個 provider 慣用的金鑰環境變數（例如 ANTHROPIC_API_KEY）；openai 回空字串，由既有設定處理。"""
    cls = PROVIDERS[validated_provider(provider)]
    for env in getattr(cls, "key_envs", ()):
        value = env_str(env)
        if value:
            return value
    return ""


def make_model(provider: str, **kwargs: Any) -> OpenAIModel:
    return PROVIDERS[validated_provider(provider)](**kwargs)


__all__ = [
    "DEFAULT_PROVIDER",
    "PROVIDERS",
    "AnthropicModel",
    "CodexModel",
    "GeminiModel",
    "make_model",
    "provider_key_from_env",
    "validated_provider",
]
