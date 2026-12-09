"""雲端 provider 接進模型池與設定：節點的 provider 欄位、預設位址與金鑰的取得、AGENT_PROVIDER 環境變數、
金鑰登記與遮蔽。只測接線；各家 API 的請求與串流格式由各自的 provider 測試負責。
需要送請求的地方用本檔自己的 StubModel（ProviderModel 的最小子類），不依賴任何 provider 的實作；不連網。"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from rich.console import Console

from penna.config.sources import RANK
from penna.cli.app import build
from penna.cli.args import parse_args
from penna.cli.commands import App, dispatch
from penna.cli.render import Renderer
from penna.context.config import Config, LoadedEnv, normalize_base_url, resolve_model_profile
from penna.context.session import Session
from penna.context.settings import Settings
from penna.model.client import ModelHTTPError, OpenAIModel
from penna.model.pool import (ModelNodeConfig, ModelPool, RoleRouting, default_node_config, node_base_url,
                              resolve_api_key)
from penna.model.providers import PROVIDERS, make_model, provider_key_from_env
from penna.model.providers.base import ProviderModel
from penna.model.sampling import Sampling

from .agent_factory import make_agent
from .user_file_helpers import settle_user_file

CLOUD = ("anthropic", "gemini", "codex")
EDGE = "http://edge.test:8080/v1"
ANT_KEY = "sk-ant-test-key-0123456789"
GEM_KEY = "gem-test-key-0123456789"
OPENAI_KEY = "sk-openai-must-not-leak-9876543210"
ENV_NAMES = ("AGENT_PROVIDER", "AGENT_MODEL", "AGENT_ENGINE", "AGENT_CONTEXT_TOKENS", "AGENT_MODEL_PROFILE",
             "AGENT_CLASSIFIER_MODEL", "AGENT_MODE", "AGENT_TRUST", "OPENAI_BASE_URL", "OPENAI_API_KEY",
             "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "CODEX_API_KEY", "STUB_API_KEY", "MY_KEY")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    for key in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(key, str(tmp_path / "home"))
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))
    monkeypatch.setenv("AGENT_BROWSER", "false")
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))


class StubModel(ProviderModel):
    """最小的雲端 provider：只有認證標頭與路徑，沒有任何一家的格式。"""
    provider = "stub"
    default_base_url = "https://stub.test/v2beta"
    default_model = "stub-1"
    key_envs = ("STUB_API_KEY",)
    default_window = 123_000

    def auth_headers(self) -> dict[str, str]:
        return {"x-api-key": self.api_key}

    def request_path(self) -> str:
        return "messages"

    def build_body(self, messages, tools, sampling) -> dict[str, Any]:
        return {"model": self.name, "messages": messages}

    async def parse_stream(self, resp: httpx.Response) -> AsyncIterator[Any]:
        return
        yield


@pytest.fixture
def stub_provider(monkeypatch):
    monkeypatch.setitem(PROVIDERS, "stub", StubModel)
    return StubModel


def pool_from(nodes: dict[str, dict[str, Any]]) -> ModelPool:
    settings = Settings()
    settings.nodes = nodes
    return ModelPool.from_settings(settings, Config.from_env())


# ---- settings 的節點 ------------------------------------------------------------------------------------

@pytest.mark.parametrize("provider,key_env,key", [("anthropic", "ANTHROPIC_API_KEY", ANT_KEY),
                                                  ("gemini", "GEMINI_API_KEY", GEM_KEY),
                                                  ("gemini", "GOOGLE_API_KEY", GEM_KEY),
                                                  ("codex", "CODEX_API_KEY", "codex-test-key-0123456789")])
def test_a_cloud_node_without_url_or_key_uses_the_provider_defaults(monkeypatch, provider, key_env, key):
    monkeypatch.setenv(key_env, key)
    pool = pool_from({"c": {"provider": provider}})
    cls = PROVIDERS[provider]
    model = pool.for_node("c")
    assert type(model) is cls and pool.errors == [] and pool.warnings == []
    assert model.base_url == pool.configs["c"].base_url == cls.default_base_url
    assert model.api_key == key
    assert model.name == cls.default_model
    assert pool.configs["c"].provider == provider


def test_the_provider_name_is_case_insensitive_and_openai_stays_the_plain_client():
    pool = pool_from({"a": {"provider": "Anthropic"}, "o": {"provider": "openai", "base_url": EDGE}, "p": {"base_url": EDGE}})
    assert type(pool.for_node("a")) is PROVIDERS["anthropic"]
    assert type(pool.for_node("o")) is OpenAIModel and type(pool.for_node("p")) is OpenAIModel
    assert pool.configs["o"].provider == pool.configs["p"].provider == "openai"


def test_a_cloud_node_url_is_kept_as_written_and_never_gets_v1_appended(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", GEM_KEY)
    pool = pool_from({"g": {"provider": "gemini", "base_url": "https://proxy.test/gemini/v1beta/"},
                      "bare": {"provider": "gemini", "base_url": "proxy.test"}})
    assert pool.for_node("g").base_url == "https://proxy.test/gemini/v1beta"
    assert pool.for_node("bare").base_url == "https://proxy.test"      # openai 節點才會補 /v1
    assert normalize_base_url("proxy.test") == "http://proxy.test/v1"
    assert node_base_url("openai", "proxy.test") == "http://proxy.test/v1"
    assert node_base_url("gemini", "") == PROVIDERS["gemini"].default_base_url


def test_the_node_key_env_beats_the_provider_env_and_a_literal_key_is_used_as_is(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    monkeypatch.setenv("MY_KEY", "my-own-key-0123456789")
    pool = pool_from({"a": {"provider": "anthropic", "api_key_env": "MY_KEY"},
                      "b": {"provider": "anthropic", "api_key": "literal-key-0123456789"},
                      "c": {"provider": "anthropic"}})
    assert pool.for_node("a").api_key == "my-own-key-0123456789"
    assert pool.for_node("b").api_key == "literal-key-0123456789"
    assert pool.for_node("c").api_key == ANT_KEY
    assert pool.warnings == []


def test_the_openai_key_is_never_sent_to_another_provider(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
    pool = pool_from({"a": {"provider": "anthropic"}, "g": {"provider": "gemini"}})
    assert pool.for_node("a").api_key == pool.for_node("g").api_key == "local"
    assert len(pool.warnings) == 2 and OPENAI_KEY not in " ".join(pool.warnings)


def test_a_bad_provider_is_reported_and_the_node_falls_back_to_openai():
    pool = pool_from({"typo": {"provider": "antropic", "base_url": EDGE}, "nourl": {"provider": "claude"},
                      "num": {"provider": 5, "base_url": EDGE}})
    assert type(pool.for_node("typo")) is OpenAIModel and pool.configs["typo"].provider == "openai"
    assert "nourl" not in pool.configs                 # 沒有位址的 openai 節點照舊不成立
    errors = "\n".join(pool.errors)
    assert "models.nodes.typo：" in errors and "'antropic'" in errors and "anthropic" in errors
    assert "models.nodes.nourl：" in errors and "models.nodes.num：" in errors
    assert len(pool.errors) == 3


def test_a_bad_default_node_provider_is_reported_and_openai_is_used():
    settings = Settings()
    settings.nodes = {"default": {"provider": "nope"}}
    errors: list[str] = []
    node = default_node_config(settings, Config.from_env(), errors)
    assert node.provider == "openai" and len(errors) == 1
    assert errors[0].startswith("models.nodes.default：") and "'nope'" in errors[0]


# ---- 金鑰與警告 -----------------------------------------------------------------------------------------

def test_a_placeholder_key_with_no_provider_env_warns_with_variable_names_and_never_a_value(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)           # 別家的金鑰絕不能出現在警告裡，也不能被拿來用
    pool = pool_from({"g": {"provider": "gemini", "api_key": "local", "api_key_env": "MY_KEY"}})
    assert len(pool.warnings) == 1
    warning = pool.warnings[0]
    assert all(name in warning for name in ("g", "gemini", "MY_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"))
    assert OPENAI_KEY not in warning and "local" not in warning.replace("localhost", "")
    assert pool.for_node("g").api_key == "local"
    monkeypatch.setenv("GOOGLE_API_KEY", GEM_KEY)               # 設好之後重建就沒有警告，值也不在任何警告裡
    again = pool_from({"g": {"provider": "gemini", "api_key": "local", "api_key_env": "MY_KEY"}})
    assert again.warnings == [] and again.for_node("g").api_key == GEM_KEY


def test_resolve_api_key_for_a_cloud_node_reads_the_provider_env_every_time(monkeypatch):
    cfg = ModelNodeConfig("n", "", provider="anthropic")
    assert resolve_api_key(cfg)[0] == "local" and "ANTHROPIC_API_KEY" in resolve_api_key(cfg)[1]
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    assert resolve_api_key(cfg) == (ANT_KEY, "")
    assert provider_key_from_env("anthropic") == ANT_KEY and provider_key_from_env("openai") == ""
    assert resolve_api_key(ModelNodeConfig("n", EDGE)) == ("local", "")      # openai 節點完全不看 provider 的變數


def test_every_cloud_key_is_registered_as_a_credential_and_hidden_from_child_processes(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    monkeypatch.setenv("GEMINI_API_KEY", GEM_KEY)
    pool = pool_from({"a": {"provider": "anthropic"}, "g": {"provider": "gemini"}})
    assert {ANT_KEY, GEM_KEY} <= pool.child_env.credentials
    child = pool.child_env.environ_without_secrets()
    assert "ANTHROPIC_API_KEY" not in child and "GEMINI_API_KEY" not in child


@pytest.mark.asyncio
async def test_the_key_is_scrubbed_from_a_cloud_error_text(stub_provider, monkeypatch):
    monkeypatch.setenv("STUB_API_KEY", ANT_KEY)
    pool = pool_from({"s": {"provider": "stub"}})
    model = pool.for_node("s")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(401, json={"error": {"message": f"invalid x-api-key {ANT_KEY}"}})

    model.transport = httpx.MockTransport(handler)
    with pytest.raises(ModelHTTPError) as caught:
        async for _ in model.stream([{"role": "user", "content": "hi"}], []):
            pass
    assert seen and seen[0].headers["x-api-key"] == ANT_KEY and seen[0].url.path.endswith("/messages")
    assert ANT_KEY not in str(caught.value) and "invalid x-api-key" in str(caught.value)
    assert ANT_KEY in pool.child_env.credentials


# ---- to_dict 與 round trip ------------------------------------------------------------------------------

def test_to_dict_writes_the_provider_only_when_it_is_not_openai():
    assert "provider" not in ModelNodeConfig("n", EDGE).to_dict()
    assert ModelNodeConfig("n", "https://x.test", provider="gemini").to_dict()["provider"] == "gemini"


def test_a_cloud_node_survives_to_dict_and_loading_it_back(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", GEM_KEY)
    node = ModelNodeConfig("g", "https://proxy.test/v1beta", model="m-1", api_key_env="GEMINI_API_KEY", tier="fast",
                           timeout_s=30.0, context_tokens=64_000, max_concurrency=3, provider="gemini")
    saved = json.loads(json.dumps(node.to_dict()))
    assert saved["provider"] == "gemini" and "api_key" not in saved and GEM_KEY not in json.dumps(saved)
    back = pool_from({"g": saved}).configs["g"]
    assert back == ModelNodeConfig("g", "https://proxy.test/v1beta", model="m-1", api_key_env="GEMINI_API_KEY",
                                   tier="fast", timeout_s=30.0, context_tokens=64_000, max_concurrency=3,
                                   provider="gemini", temperature=back.temperature, sampling=back.sampling)
    plain = ModelNodeConfig("p", EDGE, model="q", tier="low")
    assert pool_from({"p": plain.to_dict()}).configs["p"].provider == "openai"


def test_a_node_added_at_runtime_keeps_its_provider(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    pool = ModelPool({"default": ModelNodeConfig("default", EDGE, model="m")})
    model = pool.add_node(ModelNodeConfig("claude", "", provider="anthropic"))
    assert type(model) is PROVIDERS["anthropic"] and model.base_url == PROVIDERS["anthropic"].default_base_url
    assert pool.configs["claude"].provider == "anthropic" and model.api_key == ANT_KEY and ANT_KEY in pool.child_env.credentials


def test_single_keeps_the_provider_of_the_model_it_wraps():
    model = make_model("anthropic", base_url="https://api.test/v1", api_key=ANT_KEY, model="m")
    pool = ModelPool.single(model)
    assert pool.configs["default"].provider == "anthropic" and pool.for_node("default") is model
    assert pool.configs["default"].base_url == "https://api.test/v1" and ANT_KEY in pool.child_env.credentials
    assert ModelPool.single(OpenAIModel(base_url=EDGE, api_key="local")).configs["default"].provider == "openai"


def test_copying_a_node_for_a_role_keeps_the_provider(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    pool = pool_from({"default": {"provider": "anthropic"}})
    node, subagent = pool.switch_role("subagent", "another-model")
    assert node != "default" and pool.configs[node].provider == "anthropic"
    assert type(pool.for_node(node)) is PROVIDERS["anthropic"] and subagent.name == "another-model"
    assert pool.for_node("default").name == PROVIDERS["anthropic"].default_model


def test_shares_server_needs_the_same_provider_url_and_model(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    pool = pool_from({"a": {"provider": "anthropic", "model": "m"}, "b": {"provider": "anthropic", "model": "m"},
                      "c": {"provider": "anthropic", "model": "other"}, "d": {"provider": "codex", "model": "m"}})
    a, b, c, d = (pool.for_node(n) for n in "abcd")
    assert pool.shares_server(a, b) and not pool.shares_server(a, c) and not pool.shares_server(a, d)


# ---- 探測與視窗 -----------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_probing_a_cloud_node_sends_no_request_and_gives_a_window(stub_provider, monkeypatch):
    monkeypatch.setenv("STUB_API_KEY", ANT_KEY)
    pool = pool_from({"s": {"provider": "stub"}, "local": {"base_url": EDGE, "model": "q"}})
    model = pool.for_node("s")
    calls: list[httpx.Request] = []
    model.transport = httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(500))
    # 地端節點的探測要連網；這個測試只探測雲端節點。
    infos = await pool._probe(["s"], 1.0)
    assert calls == [] and infos["s"].healthy and model.last_probe is infos["s"]
    assert model.window.tokens > 0 and model.window.tokens <= StubModel.default_window
    model.window_setting = 50_000
    assert model.window.tokens == 50_000
    assert isinstance(model, OpenAIModel)


# ---- AGENT_PROVIDER 環境變數 ----------------------------------------------------------------------------

@pytest.mark.parametrize("provider", CLOUD)
def test_agent_provider_makes_the_default_node_a_cloud_node_with_its_own_defaults(monkeypatch, provider):
    key_env = PROVIDERS[provider].key_envs[0]
    monkeypatch.setenv("AGENT_PROVIDER", provider.upper())
    monkeypatch.setenv(key_env, ANT_KEY)
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY if key_env != "OPENAI_API_KEY" else ANT_KEY)
    cfg = Config.from_env()
    assert cfg.provider == provider and cfg.model_profile == "frontier"
    warnings: list[str] = []
    node = default_node_config(Settings(), cfg, warnings=warnings)
    cls = PROVIDERS[provider]
    assert (node.provider, node.base_url, node.model) == (provider, cls.default_base_url, cls.default_model)
    assert warnings == []
    pool = ModelPool.from_settings(Settings(), cfg)
    model = pool.for_node("default")
    assert type(model) is cls and model.api_key == ANT_KEY and pool.warnings == [] and pool.errors == []
    assert pool.lead_node_name() == "default"


def test_agent_provider_respects_a_flag_url_the_model_and_the_flag_key(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "anthropic")
    monkeypatch.setenv("AGENT_MODEL", "my-model")
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    cfg = Config.from_env()
    cfg.base_url, cfg.endpoint_fields_above_env = "https://proxy.test/anthropic/v1", frozenset({"base_url"})
    cfg.base_url_from_flag = True
    node = default_node_config(Settings(), cfg)
    assert (node.base_url, node.model, node.provider) == ("https://proxy.test/anthropic/v1", "my-model", "anthropic")
    cfg = Config.from_env()
    cfg.api_key, cfg.endpoint_fields_above_env = "flag-key-0123456789", frozenset({"api_key"})
    cfg.endpoint_ranks = {"api_key": RANK["flag"]}
    assert resolve_api_key(default_node_config(Settings(), cfg))[0] == "flag-key-0123456789"


def test_agent_provider_does_not_take_the_openai_url_when_it_is_unset(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "gemini")
    cfg = Config.from_env()
    assert cfg.base_url_explicit is False and cfg.base_url == normalize_base_url("")
    assert default_node_config(Settings(), cfg).base_url == PROVIDERS["gemini"].default_base_url


def test_a_bad_agent_provider_is_reported_and_openai_is_used(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "claud")
    errors: list[str] = []
    node = default_node_config(Settings(), Config.from_env(), errors)
    assert node.provider == "openai" and len(errors) == 1 and errors[0].startswith("AGENT_PROVIDER：") and "'claud'" in errors[0]


def test_the_default_node_provider_in_settings_beats_the_environment(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "anthropic")
    settings = Settings()
    settings.nodes = {"default": {"provider": "gemini"}}
    warnings: list[str] = []
    node = default_node_config(settings, Config.from_env(), warnings=warnings)
    assert node.provider == "gemini" and node.base_url == PROVIDERS["gemini"].default_base_url and warnings == []


def test_a_default_node_that_declares_its_provider_ignores_the_local_openai_base_url(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", EDGE)         # 範本 .env 預設就設了它，指向本機服務
    settings = Settings()
    settings.nodes = {"default": {"provider": "anthropic"}}
    warnings: list[str] = []
    node = default_node_config(settings, Config.from_env(), warnings=warnings)
    assert node.base_url == PROVIDERS["anthropic"].default_base_url and warnings == []


def test_a_flag_url_next_to_a_declared_cloud_default_node_is_used_with_a_warning(monkeypatch):
    settings = Settings()
    settings.nodes = {"default": {"provider": "anthropic"}}
    cfg = Config.from_env()
    cfg.base_url, cfg.endpoint_fields_above_env = EDGE, frozenset({"base_url"})
    cfg.base_url_from_flag = True
    warnings: list[str] = []
    node = default_node_config(settings, cfg, warnings=warnings)
    assert node.base_url == EDGE and len(warnings) == 1
    assert warnings[0].startswith("節點 default（anthropic）") and "base_url" in warnings[0] and EDGE not in warnings[0]


@pytest.mark.parametrize("provider", ["anthropic", "gemini", "codex"])
@pytest.mark.parametrize("url", [EDGE, "http://10.0.0.5:8000/v1", "https://proxy.test/v1"])
def test_openai_base_url_never_carries_a_cloud_key_to_its_host(monkeypatch, provider, url):
    monkeypatch.setenv("AGENT_PROVIDER", provider)
    monkeypatch.setenv("OPENAI_BASE_URL", url)
    warnings: list[str] = []
    node = default_node_config(Settings(), Config.from_env(), warnings=warnings)
    assert node.base_url == PROVIDERS[provider].default_base_url
    assert len(warnings) == 1 and "不採用 OPENAI_BASE_URL" in warnings[0] and url not in warnings[0]


@pytest.mark.parametrize("declared", [False, True])
def test_a_base_url_saved_in_settings_is_not_used_for_a_cloud_provider(monkeypatch, declared):
    monkeypatch.setenv("AGENT_PROVIDER", "anthropic")
    settings = Settings()
    if declared:
        settings.nodes = {"default": {"provider": "anthropic"}}
    cfg = Config.from_env()
    cfg.base_url, cfg.endpoint_fields_above_env = "http://10.0.0.5:8000/v1", frozenset({"base_url"})
    warnings: list[str] = []
    node = default_node_config(settings, cfg, warnings=warnings)
    assert node.base_url == PROVIDERS["anthropic"].default_base_url
    assert any("settings 的 base_url" in w for w in warnings) and not any("10.0.0.5" in w for w in warnings)


def test_a_provider_less_default_node_url_is_not_used_for_agent_provider(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "anthropic")
    settings = Settings()
    settings.nodes = {"default": {"base_url": "http://10.0.0.5:8000/v1"}}
    warnings: list[str] = []
    node = default_node_config(settings, Config.from_env(), warnings=warnings)
    assert node.base_url == PROVIDERS["anthropic"].default_base_url
    assert any("models.nodes.default 的 base_url" in w for w in warnings)


def test_a_local_base_url_or_model_next_to_agent_provider_gets_one_warning_without_values(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "anthropic")
    cfg = Config.from_env()
    cfg.base_url, cfg.model, cfg.api_key = EDGE, "qwen-local", "local-secret-key-0123"
    cfg.endpoint_fields_above_env = frozenset({"base_url", "model", "api_key"})
    cfg.base_url_from_flag = True
    warnings: list[str] = []
    node = default_node_config(Settings(), cfg, warnings=warnings)
    assert (node.base_url, node.model) == (EDGE, "qwen-local")          # 照規則：明確指定的值優先
    assert len(warnings) == 1 and "AGENT_PROVIDER=anthropic" in warnings[0]
    assert all(name in warnings[0] for name in ("base_url", "model", "api_key"))
    assert all(value not in warnings[0] for value in (EDGE, "qwen-local", "local-secret-key-0123"))
    pool = ModelPool.from_settings(Settings(), cfg)
    assert [w for w in pool.warnings if "AGENT_PROVIDER" in w] == warnings


def test_resolve_model_profile_is_frontier_for_every_cloud_provider_but_explicit_wins():
    for provider in CLOUD:
        assert resolve_model_profile("auto", "http://127.0.0.1:8080/v1", "local", "qwen", provider=provider) == "frontier"
        assert resolve_model_profile("", "", "", "", provider=provider) == "frontier"
        assert resolve_model_profile("local", "", "", "", provider=provider) == "local"
    assert resolve_model_profile("auto", "http://127.0.0.1:8080/v1", "local", "gpt-5", provider="openai") == "local"
    assert resolve_model_profile("auto", "http://127.0.0.1:8080/v1", "local", "gpt-5") == "local"


# ---- build：旗標、分類器與 cfg --------------------------------------------------------------------------

def built(work, *argv):
    settle_user_file()
    console = Console(file=io.StringIO(), force_terminal=False, width=200)
    ctx, cfg = build(parse_args(["--workdir", str(work), *argv]), console)
    return ctx, cfg, console.file.getvalue()


def test_build_with_agent_provider_gives_the_cloud_key_to_the_lead_cfg_and_classifier(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
    monkeypatch.setenv("AGENT_CLASSIFIER_MODEL", "judge-model")
    ctx, cfg, printed = built(tmp_path)
    cls = PROVIDERS["anthropic"]
    lead = ctx.services.model_pool.for_node("default")
    assert type(lead) is cls and lead.api_key == ANT_KEY and ctx.scope.model is lead
    assert (cfg.provider, cfg.base_url, cfg.api_key, cfg.model_profile) == ("anthropic", cls.default_base_url, ANT_KEY, "frontier")
    classifier = ctx.services.permissions.classifier.model
    assert type(classifier) is cls and classifier.name == "judge-model"
    assert classifier.api_key == ANT_KEY and classifier.base_url == cls.default_base_url
    assert OPENAI_KEY not in printed and ANT_KEY not in printed
    assert {ANT_KEY} <= ctx.services.child_env.credentials


def test_build_with_a_cloud_node_in_settings_routes_a_role_to_it(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", GEM_KEY)
    (tmp_path / ".penna").mkdir()
    (tmp_path / ".penna" / "settings.json").write_text(json.dumps({"models": {
        "nodes": {"default": {"base_url": EDGE, "model": "qwen"}, "gem": {"provider": "gemini"}},
        "routing": {"subagent": "gem"}}}), encoding="utf-8")
    ctx, cfg, printed = built(tmp_path)
    pool = ctx.services.model_pool
    assert type(pool.for_role("subagent")) is PROVIDERS["gemini"] and type(pool.for_role("lead")) is OpenAIModel
    assert pool.for_role("subagent").api_key == GEM_KEY and cfg.provider == "openai" and cfg.model_profile == "local"
    assert GEM_KEY not in printed


def test_build_prints_the_missing_key_warning_for_a_cloud_default_node(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "anthropic")
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
    _, cfg, printed = built(tmp_path)
    assert "ANTHROPIC_API_KEY" in printed and OPENAI_KEY not in printed
    assert printed.count("ANTHROPIC_API_KEY") == 1 and cfg.api_key == "local"


def _every_model(ctx):
    pool = ctx.services.model_pool
    return [*pool.models.items(), *(("attached", m) for m in pool.attached),
            ("classifier", getattr(ctx.services.permissions.classifier.model, "inner", ctx.services.permissions.classifier.model))]


def _assert_key_only_reaches(ctx, key, host):
    from urllib.parse import urlparse
    seen = _every_model(ctx)
    holders = [(name, m.base_url) for name, m in seen if getattr(m, "api_key", None) == key]
    assert holders, "the cloud key reached no model at all"
    assert all(urlparse(url).hostname == host for _, url in holders), holders


def test_build_never_sends_the_cloud_key_to_openai_base_url(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://10.0.0.5:8000/v1")
    monkeypatch.setenv("AGENT_CLASSIFIER_MODEL", "judge-model")
    ctx, cfg, printed = built(tmp_path)
    _assert_key_only_reaches(ctx, ANT_KEY, "api.anthropic.com")
    assert ctx.services.permissions.classifier.model.name == "judge-model"
    assert "10.0.0.5" not in printed and ANT_KEY not in printed


def test_build_never_gives_the_cloud_key_to_a_provider_less_lan_node(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    (tmp_path / ".penna").mkdir()
    (tmp_path / ".penna" / "settings.json").write_text(json.dumps({"models": {
        "nodes": {"default": {"provider": "anthropic"}, "lan": {"base_url": "http://10.0.0.5:8000/v1", "model": "qwen"}},
        "routing": {"subagent": "lan", "classifier": "lan"}}}), encoding="utf-8")
    ctx, cfg, printed = built(tmp_path)
    pool = ctx.services.model_pool
    assert pool.for_node("lan").api_key != ANT_KEY and type(pool.for_node("default")) is PROVIDERS["anthropic"]
    _assert_key_only_reaches(ctx, ANT_KEY, "api.anthropic.com")


def test_build_with_a_flag_url_sends_the_cloud_key_only_there(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", GEM_KEY)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://10.0.0.5:8000/v1")
    ctx, cfg, printed = built(tmp_path, "--base-url", "https://proxy.test/v1beta")
    _assert_key_only_reaches(ctx, GEM_KEY, "proxy.test")


# ---- /model 列表 ----------------------------------------------------------------------------------------

def make_app(tmp_path, pool: ModelPool) -> App:
    lead = pool.for_node("default")
    ctx = make_agent(tmp_path, lead, mode="default", model_pool=pool, memory_select=False,
                     session=Session.create(tmp_path, persist=False))
    cfg = Config.from_env()
    cfg.workdir = tmp_path
    console = Console(force_terminal=False, width=240, file=io.StringIO())
    return App(console=console, agent=ctx, renderer=Renderer(console), cfg=cfg)


@pytest.mark.asyncio
async def test_the_model_list_has_a_provider_column_only_when_a_cloud_node_exists(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    plain = make_app(tmp_path, ModelPool({"default": ModelNodeConfig("default", EDGE, model="q")}))
    await dispatch("/model", plain)
    assert "供應商" not in plain.console.file.getvalue()
    mixed = make_app(tmp_path, ModelPool({"default": ModelNodeConfig("default", EDGE, model="q"),
                                          "claude": ModelNodeConfig("claude", "", provider="anthropic")},
                                         RoleRouting(lead="default", subagent="claude")))
    await dispatch("/model", mixed)
    shown = mixed.console.file.getvalue()
    assert "供應商" in shown and "anthropic" in shown and "claude" in shown and "subagent" in shown
    assert PROVIDERS["anthropic"].default_base_url in shown and ANT_KEY not in shown


# ---- 在 penna 裡設定 provider（/config set provider、settings 的 model.provider、/model add --provider） ----

def _write_local(work, data):
    (work / ".penna").mkdir(exist_ok=True)
    (work / ".penna" / "settings.local.json").write_text(json.dumps(data), encoding="utf-8")


def test_the_config_provider_choices_are_exactly_the_registered_providers():
    from penna.context.config import CONFIG_SPECS, PROVIDER_NAMES
    assert set(PROVIDER_NAMES) == set(PROVIDERS) and CONFIG_SPECS["provider"].choices == PROVIDER_NAMES


def test_a_provider_saved_with_the_model_block_makes_the_lead_a_cloud_model_without_warnings(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
    _write_local(tmp_path, {"model": {"name": "claude-haiku-5-5", "base_url": "https://api.anthropic.com/v1",
                                      "api_key": ANT_KEY, "provider": "anthropic"}})
    ctx, cfg, printed = built(tmp_path)
    lead = ctx.services.model_pool.for_node("default")
    cls = PROVIDERS["anthropic"]
    assert type(lead) is cls and ctx.scope.model is lead
    assert (lead.name, lead.api_key, lead.base_url) == ("claude-haiku-5-5", ANT_KEY, cls.default_base_url)
    assert cfg.provider == "anthropic" and cfg.model_profile == "frontier"
    assert "provider" not in printed and "不採用" not in printed      # 使用者自己配好的雲端設定：不必警告
    assert ANT_KEY not in printed and OPENAI_KEY not in printed


def test_a_real_agent_provider_beats_a_settings_provider(tmp_path, monkeypatch):
    """ADR 0001：真實環境變數在 Local 設定檔之上。"""
    monkeypatch.setenv("AGENT_PROVIDER", "gemini")
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    _write_local(tmp_path, {"model": {"provider": "anthropic"}})
    ctx, cfg, _ = built(tmp_path)
    assert type(ctx.services.model_pool.for_node("default")) is PROVIDERS["gemini"] and cfg.provider == "gemini"


def test_a_settings_provider_applies_when_the_environment_does_not_set_one(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_PROVIDER", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    _write_local(tmp_path, {"model": {"provider": "anthropic"}})
    ctx, cfg, _ = built(tmp_path)
    assert type(ctx.services.model_pool.for_node("default")) is PROVIDERS["anthropic"] and cfg.provider == "anthropic"


def test_a_settings_provider_never_sends_its_key_to_a_lan_url_saved_next_to_it(tmp_path):
    _write_local(tmp_path, {"model": {"base_url": EDGE, "api_key": ANT_KEY, "provider": "anthropic"}})
    ctx, _, printed = built(tmp_path)
    lead = ctx.services.model_pool.for_node("default")
    assert lead.base_url == PROVIDERS["anthropic"].default_base_url and lead.api_key == ANT_KEY
    assert "不採用" in printed and "settings 的 base_url" in printed and ANT_KEY not in printed


def test_an_openai_provider_in_settings_keeps_the_local_route(tmp_path):
    _write_local(tmp_path, {"model": {"base_url": EDGE, "name": "qwen", "provider": "OpenAI"}})
    ctx, cfg, _ = built(tmp_path)
    lead = ctx.services.model_pool.for_node("default")
    assert type(lead) is OpenAIModel and lead.base_url == EDGE and cfg.provider == "openai"


@pytest.mark.asyncio
async def test_config_set_provider_saves_it_in_the_model_block_and_reset_removes_it(tmp_path):
    app = make_app(tmp_path, ModelPool({"default": ModelNodeConfig("default", EDGE, model="q")}))
    await dispatch("/config set provider Anthropic --scope local", app)
    shown = app.console.file.getvalue()
    assert "下次啟動" in shown
    data = json.loads((tmp_path / ".penna" / "settings.local.json").read_text(encoding="utf-8"))
    assert data["model"]["provider"] == "anthropic" and "provider" not in data.get("config", {})
    await dispatch("/config set provider bogus --scope local", app)
    data = json.loads((tmp_path / ".penna" / "settings.local.json").read_text(encoding="utf-8"))
    assert data["model"]["provider"] == "anthropic"                      # 不合法的值不寫入
    await dispatch("/config reset provider --scope local", app)
    data = json.loads((tmp_path / ".penna" / "settings.local.json").read_text(encoding="utf-8"))
    assert "provider" not in data.get("model", {})


@pytest.mark.asyncio
async def test_model_add_with_a_cloud_provider_and_a_dash_url_uses_the_official_url(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    app = make_app(tmp_path, ModelPool({"default": ModelNodeConfig("default", EDGE, model="q")}))
    await dispatch("/model add claude - claude-haiku-5-5 --provider anthropic", app)
    pool = app.agent.services.model_pool
    node = pool.for_node("claude")
    assert type(node) is PROVIDERS["anthropic"] and node.api_key == ANT_KEY
    assert node.base_url == PROVIDERS["anthropic"].default_base_url and node.name == "claude-haiku-5-5"
    user_file = Path(os.environ["PENNA_HOME"]) / "settings.json"           # /model add 預設寫進 User Scope
    saved = json.loads(user_file.read_text(encoding="utf-8"))
    assert saved["models"]["nodes"]["claude"]["provider"] == "anthropic"
    assert ANT_KEY not in json.dumps(saved) and ANT_KEY not in app.console.file.getvalue()


@pytest.mark.asyncio
async def test_model_add_refuses_a_dash_url_for_a_local_node_and_a_bad_provider(tmp_path):
    app = make_app(tmp_path, ModelPool({"default": ModelNodeConfig("default", EDGE, model="q")}))
    await dispatch("/model add x - qwen", app)
    await dispatch("/model add y http://h:1/v1 qwen --provider bogus", app)
    pool = app.agent.services.model_pool
    assert "x" not in pool.configs and "y" not in pool.configs
    shown = app.console.file.getvalue()
    assert "雲端 provider" in shown and "bogus" in shown


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/config set base_url http://192.168.1.5:8000/v1", "/settings ip 192.168.1.5:8000"])
async def test_a_live_base_url_change_never_moves_a_cloud_lead_or_its_key(tmp_path, monkeypatch, command):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    app = make_app(tmp_path, ModelPool({"default": ModelNodeConfig("default", "", provider="anthropic")}))
    lead = app.agent.scope.model
    await dispatch(command, app)
    assert type(lead) is PROVIDERS["anthropic"] and lead.api_key == ANT_KEY
    assert lead.base_url == PROVIDERS["anthropic"].default_base_url
    assert app.agent.scope.model.base_url == PROVIDERS["anthropic"].default_base_url
    shown = app.console.file.getvalue()
    assert "anthropic" in shown and "192.168.1.5" in shown and ANT_KEY not in shown


@pytest.mark.asyncio
async def test_a_live_base_url_change_still_moves_a_local_lead(tmp_path):
    app = make_app(tmp_path, ModelPool({"default": ModelNodeConfig("default", EDGE, model="q")}))
    await dispatch("/config set base_url http://192.168.1.5:8000/v1", app)
    assert app.agent.scope.model.base_url == "http://192.168.1.5:8000/v1"


@pytest.mark.asyncio
async def test_config_set_provider_does_not_touch_the_live_session(tmp_path):
    app = make_app(tmp_path, ModelPool({"default": ModelNodeConfig("default", EDGE, model="q")}))
    lead, before = app.agent.scope.model, app.cfg.provider
    await dispatch("/config set provider anthropic", app)
    assert app.agent.scope.model is lead and type(lead) is OpenAIModel and lead.base_url == EDGE
    assert app.cfg.provider == before                 # /config get 顯示的仍是這次對話實際用的 provider


@pytest.mark.asyncio
async def test_config_reset_provider_also_removes_a_hand_written_config_provider(tmp_path):
    _write_local(tmp_path, {"config": {"provider": "anthropic", "max_turns": 5}, "model": {"provider": "gemini"}})
    app = make_app(tmp_path, ModelPool({"default": ModelNodeConfig("default", EDGE, model="q")}))
    await dispatch("/config reset provider --scope local", app)
    data = json.loads((tmp_path / ".penna" / "settings.local.json").read_text(encoding="utf-8"))
    assert "provider" not in data.get("config", {}) and "provider" not in data.get("model", {})
    assert data["config"]["max_turns"] == 5


# ---- /model 熱切換對齊 Claude Code：別名、換之前先確認模型存在 ----------------------------------------

def _cloud_app(tmp_path, monkeypatch, known: set[str]):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    app = make_app(tmp_path, ModelPool({"default": ModelNodeConfig("default", "", provider="anthropic",
                                                                    model="claude-haiku-5-5")}))
    asked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        name = request.url.path.rsplit("/", 1)[-1]
        if request.method == "GET" and name in known:
            return httpx.Response(200, json={"id": name, "type": "model"})
        return httpx.Response(404, json={"type": "error", "error": {"type": "not_found_error", "message": name}})

    app.agent.services.model_pool.models["default"].transport = httpx.MockTransport(handler)
    return app, asked


@pytest.mark.asyncio
async def test_model_switch_to_an_unknown_cloud_model_is_refused_and_keeps_the_current_one(tmp_path, monkeypatch):
    app, asked = _cloud_app(tmp_path, monkeypatch, known={"claude-haiku-5-5"})
    result = await dispatch("/model claude-does-not-exist-9", app)
    assert result is not None and result.error
    assert app.agent.scope.model.name == "claude-haiku-5-5"
    shown = app.console.file.getvalue()
    assert "claude-does-not-exist-9" in shown and "claude-haiku-5-5" in shown and ANT_KEY not in shown
    assert asked and asked[0].url.path.endswith("/v1/models/claude-does-not-exist-9")
    assert asked[0].headers["x-api-key"] == ANT_KEY and asked[0].url.host == "api.anthropic.com"


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,full", [("sonnet", "claude-sonnet-5-5"), ("Opus", "claude-opus-5-5"),
                                        ("haiku", "claude-haiku-5-5")])
async def test_model_switch_accepts_claude_code_aliases_for_anthropic(tmp_path, monkeypatch, alias, full):
    app, _ = _cloud_app(tmp_path, monkeypatch, known={"claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5"})
    await dispatch(f"/model {alias}", app)
    assert app.agent.scope.model.name == full
    assert full in app.console.file.getvalue()


@pytest.mark.asyncio
async def test_model_switch_goes_ahead_when_the_check_cannot_reach_the_cloud(tmp_path, monkeypatch):
    app, _ = _cloud_app(tmp_path, monkeypatch, known=set())

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    app.agent.services.model_pool.models["default"].transport = httpx.MockTransport(offline)
    await dispatch("/model claude-sonnet-5-5", app)
    assert app.agent.scope.model.name == "claude-sonnet-5-5"


@pytest.mark.asyncio
async def test_model_switch_keeps_the_conversation_and_the_next_request_uses_the_new_model(tmp_path, monkeypatch):
    app, _ = _cloud_app(tmp_path, monkeypatch, known={"claude-sonnet-5-5"})
    app.agent.scope.session.messages.extend([{"role": "user", "content": "hi"},
                                             {"role": "assistant", "content": "hello"}])
    before = list(app.agent.scope.session.messages)
    await dispatch("/model sonnet", app)
    assert app.agent.scope.session.messages == before
    body = app.agent.scope.model.build_body(before, [], Sampling())
    assert body["model"] == "claude-sonnet-5-5"


@pytest.mark.asyncio
async def test_a_cloud_404_points_at_the_model_name_and_not_at_openai_settings(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", ANT_KEY)
    model = pool_from({"a": {"provider": "anthropic", "model": "claude-does-not-exist-9"}}).for_node("a")
    model.transport = httpx.MockTransport(lambda r: httpx.Response(
        404, json={"type": "error", "error": {"type": "not_found_error", "message": "model: claude-does-not-exist-9"}}))
    with pytest.raises(ModelHTTPError) as caught:
        async for _ in model.stream([{"role": "user", "content": "hi"}], []):
            pass
    text = str(caught.value)
    assert "OPENAI_BASE_URL" not in text and "claude-does-not-exist-9" in text and "/model" in text
    assert ANT_KEY not in text


@pytest.mark.asyncio
async def test_model_check_accepts_a_gemini_name_written_with_the_models_prefix(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", GEM_KEY)
    model = pool_from({"g": {"provider": "gemini"}}).for_node("g")
    asked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        ok = request.url.raw_path.decode().endswith("/models/gemini-4-carbon")
        return httpx.Response(200 if ok else 404, json={"name": "models/gemini-4-carbon"})

    model.transport = httpx.MockTransport(handler)
    assert await model.check_model(model.full_name("models/gemini-4-carbon")) == ""
    assert asked and asked[0].headers["x-goog-api-key"] == GEM_KEY


@pytest.mark.asyncio
async def test_model_check_does_not_blame_the_model_for_a_bad_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", GEM_KEY)
    model = pool_from({"g": {"provider": "gemini"}}).for_node("g")
    model.transport = httpx.MockTransport(lambda r: httpx.Response(
        400, json={"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "API key not valid"}}))
    assert await model.check_model("gemini-4-carbon") == ""
