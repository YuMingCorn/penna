"""Tests for ServerCapabilities, capabilities_for_node, and llama.cpp /props default sampling."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from penna.model.capabilities import (
    DECODING_PARAM_NAMES,
    ServerCapabilities,
    capabilities_for_node,
)
from penna.model.client import OPENAI_EFFORT_LEVELS, OpenAIModel
from penna.model.dialect import EngineProbe, default_sampling_from_props
from penna.model.providers.anthropic import ANTHROPIC_EFFORT_LEVELS, AnthropicModel
from penna.model.providers.codex import CODEX_EFFORT_LEVELS, CodexModel
from penna.model.providers.gemini import (
    GEMINI3_EFFORT_LEVELS,
    GEMINI25_EFFORT_BUDGETS,
    GeminiModel,
)


def test_server_capabilities_is_frozen_and_snapshots_probe():
    probe_defaults = {"temperature": 0.7, "top_p": 0.9}
    probe = EngineProbe(
        dialect="llamacpp",
        source="detected",
        context_tokens=32768,
        context_exact=True,
        slots=4,
        models=("qwen-local",),
        default_sampling=probe_defaults,
    )
    caps = capabilities_for_node("openai", dialect="llamacpp", model_name="qwen-local", probe=probe)

    assert isinstance(caps, ServerCapabilities)
    assert caps.context_ceiling == 32768
    assert caps.probed_slots == 4
    assert caps.probed_models == ("qwen-local",)
    assert caps.server_defaults == {"temperature": 0.7, "top_p": 0.9}

    # Mutating source dict must not mutate captured snapshot.
    probe_defaults["temperature"] = 1.9
    assert caps.server_defaults["temperature"] == 0.7

    with pytest.raises(AttributeError):
        setattr(caps, "context_ceiling", 999)


@pytest.mark.parametrize(
    ("model_name", "expected_params", "expected_effort"),
    [
        (
            "claude-opus-5-5",
            {"max_tokens", "effort"},
            ANTHROPIC_EFFORT_LEVELS,
        ),
        (
            "claude-opus-4-7",
            {"max_tokens", "effort"},
            ANTHROPIC_EFFORT_LEVELS,
        ),
        (
            "claude-opus-4-6",
            {"max_tokens", "temperature", "top_p", "top_k", "effort"},
            ANTHROPIC_EFFORT_LEVELS,
        ),
        (
            "anthropic/claude-sonnet-4-6-20260101",
            {"max_tokens", "temperature", "top_p", "top_k", "effort"},
            ANTHROPIC_EFFORT_LEVELS,
        ),
        (
            "claude-haiku-4-5",
            {"max_tokens", "temperature", "top_p", "top_k"},
            (),
        ),
        (
            "claude-fable-5-2",
            {"max_tokens", "effort"},
            ANTHROPIC_EFFORT_LEVELS,
        ),
        (
            "claude-opus-4-50",
            {"max_tokens"},
            (),
        ),
        (
            "claude-unknown",
            {"max_tokens"},
            (),
        ),
    ],
)
def test_anthropic_capabilities_match_provider(model_name: str, expected_params: set[str], expected_effort: tuple[str, ...]):
    caps = capabilities_for_node("anthropic", model_name=model_name)
    provider = AnthropicModel(base_url="https://api.anthropic.com/v1", api_key="sk-test", model=model_name)

    assert caps.supported_decoding_params == frozenset(expected_params)
    assert caps.effort_levels == expected_effort == provider.effort_levels()
    assert caps.supported_decoding_params <= set(DECODING_PARAM_NAMES)
    for dropped in ("min_p", "presence_penalty", "repetition_penalty", "seed"):
        assert dropped not in caps.supported_decoding_params


@pytest.mark.parametrize(
    ("model_name", "expected_params", "expected_effort"),
    [
        (
            "gemini-4-hydrogen",
            {"max_tokens", "seed", "presence_penalty", "effort"},
            GEMINI3_EFFORT_LEVELS,
        ),
        (
            "models/gemini-3.8-flash",
            {"max_tokens", "seed", "presence_penalty", "effort"},
            GEMINI3_EFFORT_LEVELS,
        ),
        (
            "gemini-3.5-pro",
            {"max_tokens", "seed", "presence_penalty", "temperature", "top_p", "top_k", "effort"},
            GEMINI3_EFFORT_LEVELS,
        ),
        (
            "gemini-2.5-pro",
            {"max_tokens", "seed", "presence_penalty", "temperature", "top_p", "top_k", "effort"},
            tuple(GEMINI25_EFFORT_BUDGETS),
        ),
        (
            "gemini-2.0-flash",
            {"max_tokens", "seed", "presence_penalty", "temperature", "top_p", "top_k"},
            (),
        ),
        (
            "gemma-3-27b-it",
            {"max_tokens", "seed", "presence_penalty", "temperature", "top_p", "top_k"},
            (),
        ),
    ],
)
def test_gemini_capabilities_match_provider(model_name: str, expected_params: set[str], expected_effort: tuple[str, ...]):
    caps = capabilities_for_node("gemini", model_name=model_name)
    provider = GeminiModel(base_url="https://generativelanguage.googleapis.com/v1beta", api_key="gm-test", model=model_name)

    assert caps.supported_decoding_params == frozenset(expected_params)
    assert caps.effort_levels == expected_effort == provider.effort_levels()
    for dropped in ("min_p", "repetition_penalty"):
        assert dropped not in caps.supported_decoding_params


def test_codex_capabilities_match_provider():
    caps = capabilities_for_node("codex", model_name="gpt-6.2-sol")
    provider = CodexModel(base_url="https://api.openai.com/v1", api_key="cx-test", model="gpt-6.2-sol")

    assert caps.supported_decoding_params == frozenset({"max_tokens", "top_p", "effort"})
    assert caps.effort_levels == CODEX_EFFORT_LEVELS == provider.effort_levels()
    for dropped in ("temperature", "top_k", "min_p", "presence_penalty", "repetition_penalty", "seed"):
        assert dropped not in caps.supported_decoding_params


@pytest.mark.parametrize("dialect", ["llamacpp", "vllm", "sglang", "lmstudio", "ollama", "generic"])
def test_local_openai_dialects_support_full_decoding_set(dialect: str):
    caps = capabilities_for_node("openai", dialect=dialect, model_name="local-model")

    assert caps.supported_decoding_params == frozenset(DECODING_PARAM_NAMES)
    assert caps.effort_levels == OPENAI_EFFORT_LEVELS


def test_rejected_params_filtering_and_reasoning_effort_mapping():
    caps = capabilities_for_node(
        "openai",
        dialect="llamacpp",
        model_name="local-model",
        rejected_params={"temperature", "min_p", "reasoning_effort"},
    )
    assert "temperature" not in caps.supported_decoding_params
    assert "min_p" not in caps.supported_decoding_params
    assert "effort" not in caps.supported_decoding_params
    assert caps.effort_levels == ()
    assert "top_p" in caps.supported_decoding_params
    assert "repetition_penalty" in caps.supported_decoding_params

    anthropic_caps = capabilities_for_node(
        "anthropic",
        model_name="claude-opus-4-6",
        rejected_params=["top_p", "effort"],
    )
    assert "top_p" not in anthropic_caps.supported_decoding_params
    assert "effort" not in anthropic_caps.supported_decoding_params
    assert anthropic_caps.effort_levels == ()
    assert "temperature" in anthropic_caps.supported_decoding_params


def test_default_sampling_from_props_nested_params_and_filtering():
    body = {
        "total_slots": 4,
        "default_generation_settings": {
            "n_ctx": 32768,
            "params": {
                "temperature": 0.8,
                "top_p": 0.95,
                "top_k": 40,
                "min_p": 0.05,
                "presence_penalty": 0.2,
                "repeat_penalty": 1.1,
                "seed": 42,
                "ignored_key": 123,
                "stop": ["</s>"],
                "n_predict": -1,
            },
        },
    }
    assert default_sampling_from_props(body) == {
        "temperature": 0.8,
        "top_p": 0.95,
        "top_k": 40,
        "min_p": 0.05,
        "presence_penalty": 0.2,
        "repetition_penalty": 1.1,
        "seed": 42,
    }


def test_default_sampling_from_props_flat_and_invalid_values():
    body = {
        "default_generation_settings": {
            "n_ctx": 8192,
            "temperature": 0.6,
            "top_p": None,
            "top_k": True,
            "min_p": "0.05",
            "presence_penalty": float("nan"),
            "repeat_penalty": float("inf"),
            "seed": [1],
        },
    }
    assert default_sampling_from_props(body) == {"temperature": 0.6}
    assert default_sampling_from_props({}) == {}
    assert default_sampling_from_props({"default_generation_settings": "bad"}) == {}


def test_probe_engine_llamacpp_populates_default_sampling():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3-30b", "owned_by": "llamacpp"}]})
        if request.url.path == "/props":
            return httpx.Response(
                200,
                json={
                    "total_slots": 2,
                    "default_generation_settings": {
                        "n_ctx": 16384,
                        "params": {
                            "temperature": 0.7,
                            "top_p": 0.9,
                            "top_k": 20,
                            "min_p": 0.05,
                            "presence_penalty": 0.0,
                            "repeat_penalty": 1.05,
                            "seed": 7,
                        },
                    },
                },
            )
        return httpx.Response(404)

    async def run() -> EngineProbe:
        model = OpenAIModel(
            base_url="http://localhost:8080/v1",
            api_key="local",
            model="qwen3-30b",
            engine="llamacpp",
            transport=httpx.MockTransport(handler),
        )
        try:
            return await model.probe_engine()
        finally:
            await model.aclose()

    probe = asyncio.run(run())
    assert probe.healthy is True
    assert probe.dialect == "llamacpp"
    assert probe.context_tokens == 16384
    assert probe.slots == 2
    assert probe.default_sampling == {
        "temperature": 0.7,
        "top_p": 0.9,
        "top_k": 20,
        "min_p": 0.05,
        "presence_penalty": 0.0,
        "repetition_penalty": 1.05,
        "seed": 7,
    }

    caps = capabilities_for_node("openai", dialect=probe.dialect, model_name="qwen3-30b", probe=probe)
    assert caps.server_defaults == probe.default_sampling
    assert caps.context_ceiling == 16384
    assert caps.probed_slots == 2
    assert caps.probed_models == ("qwen3-30b",)
