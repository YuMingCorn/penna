"""換節點、換模型、新增節點、/config set：每一條改變「哪個節點在用」的路徑都要重新探測，
壓縮門檻、狀態列分母、/context 跟著新節點的視窗走。用假的 Ollama 與 vLLM（httpx.MockTransport），不連網。"""

from __future__ import annotations

import io
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from penna.cli.commands import App, dispatch
from penna.cli.render import Renderer
from penna.cli.views import effective_window
from penna.context.compact import CompactionConfig, compute_compaction_thresholds
from penna.context.config import Config
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting

from .helpers.window_fact import URL, FakeOllama, run_query
from .agent_factory import make_agent
from penna.config.defaults import int_constant

DEFAULT_CONTEXT_TOKENS = int_constant("DEFAULT_CONTEXT_WINDOW")


BIG_URL = "http://big.test:11434/v1"


class ScriptedInput:
    """假的輸入層：ask_choice 依序回答，並記下被問的題目。"""

    is_interactive_tty = True

    def __init__(self, *answers: str) -> None:
        self.answers, self.asked = list(answers), []

    async def ask_choice(self, prompt, choices, *, default=None, allow_free_text=False) -> str:
        self.asked.append((prompt, [c.key for c in choices], default))
        return self.answers.pop(0)


def make_app(tmp_path: Path, lead: OpenAIModel, *others: tuple[str, OpenAIModel], input_layer=None) -> App:
    nodes = {"main": ModelNodeConfig("main", lead.base_url, model=lead.name)}
    instances = {"main": lead}
    for name, m in others:
        nodes[name] = ModelNodeConfig(name, m.base_url, model=m.name)
        instances[name] = m
    pool = ModelPool(nodes, RoleRouting(lead="main"), instances=instances)
    ctx = make_agent(tmp_path, lead, mode="default", model_pool=pool, memory_select=False, compaction=CompactionConfig.for_window(DEFAULT_CONTEXT_TOKENS, 64_000, 100_000), session=Session.create(tmp_path, persist=False))
    ctx.use_project(ProjectContext.load(tmp_path))
    cfg = Config.from_env()
    cfg.workdir = tmp_path
    console = Console(force_terminal=False, width=200, file=io.StringIO())
    return App(console=console, agent=ctx, renderer=Renderer(console, window=lambda: effective_window(ctx, cfg)), cfg=cfg, input_layer=input_layer)


def out(app: App) -> str:
    return app.console.file.getvalue()


def clear(app: App) -> None:
    app.console.file.seek(0)
    app.console.file.truncate()


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    for key in ("AGENT_CONTEXT_TOKENS", "AGENT_ENGINE", "AGENT_MODEL", "OPENAI_BASE_URL", "AGENT_MODEL_PROFILE"):
        monkeypatch.delenv(key, raising=False)
    for key in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(key, str(tmp_path / "home"))
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))
    monkeypatch.setenv("AGENT_BROWSER", "0")


async def started(tmp_path, lead_engine: FakeOllama, *others: tuple[str, FakeOllama, str], **kw) -> App:
    """像啟動時一樣：lead 與其他節點都探測過。others：(節點名稱, 假引擎, 位址)。"""
    lead = lead_engine.model_client()
    nodes = [(name, e.model_client(url)) for name, e, url in others]
    app = make_app(tmp_path, lead, *nodes, **kw)
    await lead.probe_context_window()
    await app.agent.services.model_pool.probe_non_lead(lead=lead)
    return app


# ---- /model 切到另一個節點：門檻、狀態列分母、/context 都跟著 -----------------------------------------

@pytest.mark.asyncio
async def test_switching_to_a_node_whose_engine_reports_another_window_updates_thresholds_and_denominator(tmp_path):
    app = await started(tmp_path, FakeOllama(loaded=4096), ("big", FakeOllama(loaded=16384), BIG_URL))
    ctx = app.agent
    assert (effective_window(ctx), ctx.effective_compaction().summarize_at, app.renderer.window) == (
        4096, compute_compaction_thresholds(4096)[1], 4096)

    await dispatch("/model big", app)
    assert ctx.scope.model is ctx.services.model_pool.models["big"]
    assert (effective_window(ctx), app.renderer.window) == (16384, 16384)
    assert (ctx.effective_compaction().clear_at, ctx.effective_compaction().summarize_at) == compute_compaction_thresholds(16384)
    assert "已切換模型" in out(app) and "上下文視窗 16,384 tokens（引擎回報）" in out(app)

    clear(app)
    await dispatch("/context", app)
    assert "視窗 16,384 tokens（引擎回報）" in out(app)

    await dispatch("/model main", app)                     # 切回去：4096 又回來了
    assert (effective_window(ctx), ctx.effective_compaction().summarize_at) == (
        4096, compute_compaction_thresholds(4096)[1])


@pytest.mark.asyncio
async def test_switching_the_model_name_on_a_node_reprobes_because_the_window_belongs_to_the_model(tmp_path):
    engine = FakeOllama(loaded=4096)
    app = await started(tmp_path, engine)
    engine.model, engine.loaded = "gemma3:4b", 8192        # 同一個伺服器上換一個模型，視窗不同
    await dispatch("/model gemma3:4b", app)
    assert app.agent.scope.model.name == "gemma3:4b" and app.agent.window_tokens() == 8192
    assert len(engine.to("/api/ps")) == 2


@pytest.mark.asyncio
async def test_routing_a_role_to_a_node_probes_that_node_so_the_role_uses_its_own_window(tmp_path):
    big = FakeOllama(loaded=16384)
    lead = FakeOllama(loaded=4096).model_client()
    helper = big.model_client(BIG_URL)
    app = make_app(tmp_path, lead, ("big", helper))
    await lead.probe_context_window()
    assert helper.window.source == "default"               # 還沒有人探測過它
    await dispatch("/model route subagent big", app)
    assert helper.window.tokens == 16384 and "上下文視窗 16,384 tokens" in out(app)
    child = app.agent.spawn_child("sub1", model=app.agent.services.model_pool.for_role("subagent"))
    assert (child.window_tokens(), app.agent.window_tokens()) == (16384, 4096)


@pytest.mark.asyncio
async def test_adding_a_node_probes_it_and_says_what_it_found(tmp_path, monkeypatch):
    engine = FakeOllama(loaded=2048)
    app = await started(tmp_path, FakeOllama(loaded=4096))
    real_build = ModelPool._build_model

    def build_with_fake_engine(self, cfg):
        m = real_build(self, cfg)
        m.transport = engine.transport()
        return m

    monkeypatch.setattr(ModelPool, "_build_model", build_with_fake_engine)
    await dispatch("/model add side http://side.test:11434/v1 qwen3:8b fast", app)
    side = app.agent.services.model_pool.models["side"]
    assert side.window.tokens == 2048 and side.window.source == "engine"
    assert "上下文視窗 2,048 tokens（引擎回報）" in out(app)


@pytest.mark.asyncio
async def test_a_failed_reprobe_after_switching_is_reported_not_silent(tmp_path):
    app = await started(tmp_path, FakeOllama(loaded=4096), ("dead", FakeOllama(down=httpx.ConnectError("refused")),
                                                            "http://dead.test:11434/v1"))
    clear(app)
    await dispatch("/model dead", app)
    assert "無法探測 http://dead.test:11434/v1" in out(app) and "refused" in out(app)
    assert app.agent.window_tokens() == DEFAULT_CONTEXT_TOKENS


# ---- /config set context_tokens：使用者的設定，不是視窗本身 ----------------------------------------------

@pytest.mark.asyncio
async def test_config_set_context_tokens_is_a_setting_that_caps_but_never_raises_the_engine_window(tmp_path):
    app = await started(tmp_path, FakeOllama(loaded=4096))
    await dispatch("/config set context_tokens 2048", app)
    assert app.cfg.context_tokens == 2048 and app.cfg.context_explicit is True
    assert app.agent.window_tokens() == 2048 and app.agent.scope.model.window.source == "setting"
    assert app.agent.effective_compaction().summarize_at == compute_compaction_thresholds(2048)[1]
    await dispatch("/config set context_tokens 50000", app)
    assert app.agent.window_tokens() == 4096 and app.agent.scope.model.window.engine_tokens == 4096
    assert "超過伺服器實際提供的 4,096" in app.agent.scope.model.window.warning
    await dispatch(f"/config set context_tokens {DEFAULT_CONTEXT_TOKENS}", app)   # 等於預設值＝沒有設定
    assert app.cfg.context_explicit is False and app.agent.scope.model.window.setting_tokens is None
    assert app.agent.window_tokens() == 4096


@pytest.mark.asyncio
async def test_switching_the_model_on_a_node_that_spent_its_reprobe_re_arms_it(tmp_path):
    engine = FakeOllama(loaded=None, loaded_after_chat=4096)
    app = await started(tmp_path, engine)
    await run_query(app.agent, tmp_path, "hi")
    await app.agent.services.model_pool.settle_background()
    assert app.agent.window_tokens() == 4096
    engine.model, engine.loaded, engine.loaded_after_chat = "gemma3:4b", None, 2048      # 新模型：還沒載入
    engine.installed.append("gemma3:4b")
    await dispatch("/model gemma3:4b", app)
    assert app.agent.scope.model.name == "gemma3:4b" and app.agent.window_tokens() == 131072      # 暫時只知道訓練上限
    await run_query(app.agent, tmp_path, "again")
    await app.agent.services.model_pool.settle_background()
    assert app.agent.window_tokens() == 2048
