"""Provider dispatch table mapping provider names to ModelClient classes.

模型 provider 的分派表：一個名稱對應一個 ModelClient 類別。

openai 是既有的 OpenAI 相容端點（地端 llama.cpp、vLLM、Ollama、SGLang，或任何相容服務）；
anthropic、gemini、codex 是各家的原生 API。全部都收 OpenAI 格式的訊息、輸出 penna 的事件。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from penna.config.primitives import FALLBACK_MODEL, env_str
from penna.model.client import OpenAIModel
from penna.model.dialect import AUTO
from penna.model.providers.anthropic import AnthropicModel
from penna.model.providers.base import ProviderModel
from penna.model.providers.codex import CodexModel
from penna.model.providers.gemini import GeminiModel

if TYPE_CHECKING:
    import httpx

    from penna.model.client import RetryCallback
    from penna.model.repetition import RepetitionConfig
    from penna.model.sampling import Sampling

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
    if issubclass(cls, ProviderModel):
        for env in cls.key_envs:
            value = env_str(env)
            if value:
                return value
    return ""


def make_model(
    provider: str,
    *,
    base_url: str = "",
    api_key: str = "",
    model: str = "",
    temperature: float = 0.0,
    max_concurrency: int | None = None,
    fallback_model: str = FALLBACK_MODEL,
    engine: str = AUTO,
    repetition_config: RepetitionConfig | None = None,
    sampling: Sampling | None = None,
    inline_tool_calls: bool | None = None,
    timeout_s: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    on_retry: RetryCallback | None = None,
) -> OpenAIModel:
    cls = PROVIDERS[validated_provider(provider)]
    effective_inline = (cls is OpenAIModel) if inline_tool_calls is None else inline_tool_calls
    return cls(
        base_url=base_url,
        api_key=api_key,
        model=model,
        temperature=temperature,
        max_concurrency=max_concurrency,
        fallback_model=fallback_model,
        engine=engine,
        repetition_config=repetition_config,
        sampling=sampling,
        inline_tool_calls=effective_inline,
        timeout_s=timeout_s,
        transport=transport,
        on_retry=on_retry,
    )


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
