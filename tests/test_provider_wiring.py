"""雲端 provider 接進模型池與設定：節點的 provider 欄位、預設位址與金鑰的取得、AGENT_PROVIDER 環境變數、
金鑰登記與遮蔽。只測接線；各家 API 的請求與串流格式由各自的 provider 測試負責。
需要送請求的地方用本檔自己的 StubModel（ProviderModel 的最小子類），不依賴任何 provider 的實作；不連網。"""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from rich.console import Console

from penna.cli.app import build
from penna.cli.args import parse_args
from penna.context.config import Config, LoadedEnv
from penna.context.settings import Settings
from penna.model.client import ModelHTTPError
from penna.model.pool import ModelPool, default_node_config
from penna.model.providers import PROVIDERS
from penna.model.providers.base import ProviderModel

from .user_file_helpers import settle_user_file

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


def test_the_openai_key_is_never_sent_to_another_provider(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
    pool = pool_from({"a": {"provider": "anthropic"}, "g": {"provider": "gemini"}})
    assert pool.for_node("a").api_key == pool.for_node("g").api_key == "local"
    assert len(pool.warnings) == 2 and OPENAI_KEY not in " ".join(pool.warnings)


# ---- 金鑰與警告 -----------------------------------------------------------------------------------------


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


# ---- 探測與視窗 -----------------------------------------------------------------------------------------


# ---- AGENT_PROVIDER 環境變數 ----------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["anthropic", "gemini", "codex"])
@pytest.mark.parametrize("url", [EDGE, "http://10.0.0.5:8000/v1", "https://proxy.test/v1"])
def test_openai_base_url_never_carries_a_cloud_key_to_its_host(monkeypatch, provider, url):
    monkeypatch.setenv("AGENT_PROVIDER", provider)
    monkeypatch.setenv("OPENAI_BASE_URL", url)
    warnings: list[str] = []
    node = default_node_config(Settings(), Config.from_env(), warnings=warnings)
    assert node.base_url == PROVIDERS[provider].default_base_url
    assert len(warnings) == 1 and "不採用 OPENAI_BASE_URL" in warnings[0] and url not in warnings[0]


# ---- build：旗標、分類器與 cfg --------------------------------------------------------------------------

def built(work, *argv):
    settle_user_file()
    console = Console(file=io.StringIO(), force_terminal=False, width=200)
    ctx, cfg = build(parse_args(["--workdir", str(work), *argv]), console)
    return ctx, cfg, console.file.getvalue()


def _every_model(ctx):
    pool = ctx.services.model_pool
    out = [*pool.models.items(), *(("attached", m) for m in pool.attached)]
    if ctx.services.permissions.classifier is not None:
        m = ctx.services.permissions.classifier.model
        out.append(("classifier", getattr(m, "inner", m)))
    return out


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
    import json, os
    from pathlib import Path
    settle_user_file()
    user_settings = Path(os.environ["PENNA_HOME"]) / "settings.json"
    user_settings.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(user_settings.read_text(encoding="utf-8")) if user_settings.is_file() else {}
    data["llmJudgesEnabled"] = True
    user_settings.write_text(json.dumps(data), encoding="utf-8")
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


# ---- /model 列表 ----------------------------------------------------------------------------------------


# ---- 在 penna 裡設定 provider（/config set provider、settings 的 model.provider、/model add --provider） ----


# ---- /model 熱切換對齊 Claude Code：別名、換之前先確認模型存在 ----------------------------------------


