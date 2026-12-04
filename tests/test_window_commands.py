"""換節點、換模型、新增節點、/config set、/model ctx：每一條改變「哪個節點在用」的路徑都要重新探測，
壓縮門檻、狀態列分母、/context 跟著新節點的視窗走。用假的 Ollama 與 vLLM（httpx.MockTransport），不連網。"""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from rich.console import Console

from penna.cli.commands import App, dispatch
from penna.cli.render import Renderer
from penna.cli.views import effective_window
from penna.context.compact import CompactionConfig
from penna.context.config import DEFAULT_CONTEXT_TOKENS, Config
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.context.state import STATE
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.permission.engine import PermissionEngine
from penna.runtime import events as ev
from penna.runtime.loop import AgentContext

from .test_window_fact import MODEL, URL, FakeOllama, run_query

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
    ctx = AgentContext(workdir=tmp_path, model=lead, model_pool=pool, memory_select=False,
                       permissions=PermissionEngine.from_strings(tmp_path, "default"),
                       compaction=CompactionConfig.for_window(DEFAULT_CONTEXT_TOKENS, 64_000, 100_000))
    ctx.use_project(ProjectContext.load(tmp_path))
    cfg = Config.from_env()
    cfg.workdir = tmp_path
    console = Console(force_terminal=False, width=200, file=io.StringIO())
    return App(console=console, ctx=ctx, session=Session.create(tmp_path, persist=False),
               renderer=Renderer(console, window=lambda: effective_window(ctx, cfg)), cfg=cfg, input_layer=input_layer)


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
    await app.ctx.model_pool.settle(lead=lead)
    return app


# ---- /model 切到另一個節點：門檻、狀態列分母、/context 都跟著 -----------------------------------------

@pytest.mark.asyncio
async def test_switching_to_a_node_whose_engine_reports_another_window_updates_thresholds_and_denominator(tmp_path):
    app = await started(tmp_path, FakeOllama(loaded=4096), ("big", FakeOllama(loaded=16384), BIG_URL))
    ctx = app.ctx
    assert (effective_window(ctx), ctx.effective_compaction().summarize_at, app.renderer.window) == (4096, 3276, 4096)

    await dispatch("/model big", app)
    assert ctx.model is ctx.model_pool.models["big"]
    assert (effective_window(ctx), app.renderer.window) == (16384, 16384)
    assert (ctx.effective_compaction().clear_at, ctx.effective_compaction().summarize_at) == (8192, 13107)
    assert "已切換模型" in out(app) and "上下文視窗 16,384 tokens（引擎回報）" in out(app)
    assert STATE.context_tokens == 16384

    clear(app)
    await dispatch("/context", app)
    assert "視窗 16,384 tokens（引擎回報）" in out(app)

    await dispatch("/model main", app)                     # 切回去：4096 又回來了
    assert (effective_window(ctx), ctx.effective_compaction().summarize_at) == (4096, 3276)


@pytest.mark.asyncio
async def test_switching_the_model_name_on_a_node_reprobes_because_the_window_belongs_to_the_model(tmp_path):
    engine = FakeOllama(loaded=4096)
    app = await started(tmp_path, engine)
    engine.model, engine.loaded = "gemma3:4b", 8192        # 同一個伺服器上換一個模型，視窗不同
    await dispatch("/model gemma3:4b", app)
    assert app.ctx.model.name == "gemma3:4b" and app.ctx.window_tokens() == 8192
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
    child = app.ctx.spawn_child("sub1", model=app.ctx.model_pool.for_role("subagent"))
    assert (child.window_tokens(), app.ctx.window_tokens()) == (16384, 4096)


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
    side = app.ctx.model_pool.models["side"]
    assert side.window.tokens == 2048 and side.window.source == "engine"
    assert "上下文視窗 2,048 tokens（引擎回報）" in out(app)


@pytest.mark.asyncio
async def test_a_failed_reprobe_after_switching_is_reported_not_silent(tmp_path):
    app = await started(tmp_path, FakeOllama(loaded=4096), ("dead", FakeOllama(down=httpx.ConnectError("refused")),
                                                            "http://dead.test:11434/v1"))
    clear(app)
    await dispatch("/model dead", app)
    assert "無法探測 http://dead.test:11434/v1" in out(app) and "refused" in out(app)
    assert app.ctx.window_tokens() == DEFAULT_CONTEXT_TOKENS


# ---- /config set context_tokens：使用者的設定，不是視窗本身 ----------------------------------------------

@pytest.mark.asyncio
async def test_config_set_context_tokens_is_a_setting_that_caps_but_never_raises_the_engine_window(tmp_path):
    app = await started(tmp_path, FakeOllama(loaded=4096))
    await dispatch("/config set context_tokens 2048", app)
    assert app.cfg.context_tokens == 2048 and app.cfg.context_explicit is True
    assert app.ctx.window_tokens() == 2048 and app.ctx.model.window.source == "setting"
    assert app.ctx.effective_compaction().summarize_at == 1638
    await dispatch("/config set context_tokens 50000", app)
    assert app.ctx.window_tokens() == 4096 and app.ctx.model.window.engine_tokens == 4096
    assert "超過伺服器實際提供的 4,096" in app.ctx.model.window.warning
    await dispatch(f"/config set context_tokens {DEFAULT_CONTEXT_TOKENS}", app)   # 等於預設值＝沒有設定
    assert app.cfg.context_explicit is False and app.ctx.model.window.setting_tokens is None
    assert app.ctx.window_tokens() == 4096


# ---- /model ctx ---------------------------------------------------------------------------------------

CREATED = {"model": "qwen3:8b-8k", "from": "qwen3:8b", "parameters": {"num_ctx": 8192}}


@pytest.mark.asyncio
async def test_model_ctx_on_ollama_declined_sends_no_post(tmp_path):
    engine = FakeOllama(loaded=4096)
    layer = ScriptedInput("n")
    app = await started(tmp_path, engine, input_layer=layer)
    await dispatch("/model ctx 8192", app)
    assert engine.to("/api/create") == []
    assert app.ctx.model.name == MODEL and app.ctx.window_tokens() == 4096
    o = out(app)
    assert "qwen3:8b-8k" in o and "num_ctx  8,192" in o and "qwen3:8b" in o      # 先說明會發生什麼
    assert "已取消，沒有建立任何東西" in o
    assert layer.asked == [("建立衍生模型？", ["y", "n"], "n")]                    # 預設是不建立


@pytest.mark.asyncio
async def test_model_ctx_on_ollama_accepted_posts_the_specified_body_switches_and_reprobes(tmp_path):
    engine = FakeOllama(loaded=4096)
    app = await started(tmp_path, engine, input_layer=ScriptedInput("y"))
    await dispatch("/model ctx 8192", app)
    posts = engine.to("/api/create", "POST")
    assert [json.loads(b) for b in posts] == [CREATED]
    assert app.ctx.model.name == "qwen3:8b-8k"                                    # 節點改用衍生模型
    assert app.ctx.model_pool.configs["main"].model == "qwen3:8b-8k"
    assert app.ctx.window_tokens() == 8192 and app.ctx.model.window.source == "engine"   # 重新探測
    assert app.ctx.effective_compaction().summarize_at == 6553
    assert "已建立 qwen3:8b-8k" in out(app)


@pytest.mark.asyncio
async def test_model_ctx_accepts_k_and_names_a_non_multiple_of_1024_exactly(tmp_path):
    engine = FakeOllama(loaded=4096)
    app = await started(tmp_path, engine, input_layer=ScriptedInput("y", "y"))
    await dispatch("/model ctx 32k", app)
    assert json.loads(engine.to("/api/create")[0]) == {"model": "qwen3:8b-32k", "from": "qwen3:8b",
                                                       "parameters": {"num_ctx": 32768}}
    await dispatch("/model ctx 5000", app)     # 再建一次：從原模型建，不是 qwen3:8b-32k-5000
    assert json.loads(engine.to("/api/create")[1]) == {"model": "qwen3:8b-5000", "from": "qwen3:8b",
                                                       "parameters": {"num_ctx": 5000}}


@pytest.mark.asyncio
async def test_model_ctx_without_an_interactive_layer_creates_nothing(tmp_path):
    engine = FakeOllama(loaded=4096)
    app = await started(tmp_path, engine)          # 沒有輸入層：沒辦法確認，就當作拒絕
    await dispatch("/model ctx 8192", app)
    assert engine.to("/api/create") == [] and "沒有建立任何東西" in out(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("create", [(500, b'{"error":"boom"}'), (200, b'{"status":"pulling"}\n{"error":"disk full"}\n')])
async def test_model_ctx_reports_a_failed_create_and_keeps_the_old_model(tmp_path, create):
    engine = FakeOllama(loaded=4096, create=create)
    app = await started(tmp_path, engine, input_layer=ScriptedInput("y"))
    result = await dispatch("/model ctx 8192", app)
    assert result.error and "建立衍生模型失敗" in out(app)
    assert app.ctx.model.name == MODEL and app.ctx.window_tokens() == 4096


@pytest.mark.asyncio
@pytest.mark.parametrize("arg", ["", "abc", "512", "8192 extra", "-5"])
async def test_model_ctx_rejects_bad_arguments_before_asking_anything(tmp_path, arg):
    engine = FakeOllama(loaded=4096)
    layer = ScriptedInput()
    app = await started(tmp_path, engine, input_layer=layer)
    await dispatch(f"/model ctx {arg}".strip(), app)
    assert "用法：/model ctx" in out(app) and layer.asked == [] and engine.to("/api/create") == []
    assert app.ctx.model.name == MODEL            # 沒有被當成模型名稱


@pytest.mark.asyncio
async def test_model_ctx_on_other_engines_creates_nothing_prints_the_how_to_and_reprobes(tmp_path):
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "m", "owned_by": "vllm", "max_model_len": 32768}]})
        return httpx.Response(404, json={})

    lead = OpenAIModel(base_url="http://vllm.test:8000/v1", api_key="local", model="m",
                       transport=httpx.MockTransport(handler))
    layer = ScriptedInput()
    app = make_app(tmp_path, lead, input_layer=layer)
    await lead.probe_context_window()
    seen.clear()
    await dispatch("/model ctx 65536", app)
    assert "--max-model-len 65536" in out(app) and "penna 不會代勞" in out(app)
    assert not [s for s in seen if s[0] == "POST"] and layer.asked == []      # 什麼都沒建立、沒有確認
    assert ("GET", "/v1/models") in seen                                       # 重新探測了
    assert app.ctx.window_tokens() == 32768
    for name, flag in (("llamacpp", "-c 65536"), ("sglang", "--context-length 65536")):
        from penna.model.dialect import DIALECTS

        assert flag in DIALECTS[name].context_fix.format(n=65536)


@pytest.mark.asyncio
async def test_model_ctx_on_an_engine_with_a_fake_model_without_probing_is_a_polite_no(tmp_path):
    from .fake import FakeModel

    ctx = AgentContext(workdir=tmp_path, model=FakeModel(), permissions=PermissionEngine.from_strings(tmp_path, "default"))
    console = Console(force_terminal=False, width=120, file=io.StringIO())
    app = App(console=console, ctx=ctx, session=Session.create(tmp_path, persist=False), renderer=Renderer(console),
              cfg=SimpleNamespace(context_tokens=0))
    await dispatch("/model ctx 8192", app)
    assert "不支援" in out(app)


@pytest.mark.asyncio
async def test_model_ctx_on_a_server_that_loads_lazily_does_not_mislead_and_the_next_response_corrects_the_window(tmp_path):
    """真的 Ollama 要到第一個聊天回應才載入新建的模型：建好當下 /api/ps 看不到它。
    這個節點在這之前已經用掉它的那一次再探測（啟動時是空的、第一個回應之後有了），換模型必須讓它重新生效。"""
    engine = FakeOllama(loaded=None, loaded_after_chat=4096, lazy_create=True)
    app = await started(tmp_path, engine, input_layer=ScriptedInput("y"))
    ctx = app.ctx
    await run_query(ctx, tmp_path, "hi")                       # 用掉那一次再探測（在背景做）
    await ctx.model_pool.settle_background()
    assert ctx.window_tokens() == 4096 and len(engine.to("/api/ps")) == 2

    clear(app)
    await dispatch("/model ctx 8192", app)
    o = out(app)
    assert json.loads(engine.to("/api/create")[0])["parameters"] == {"num_ctx": 8192}
    assert "OLLAMA_CONTEXT_LENGTH" not in o                    # 使用者剛要求 8192，不能叫他去設訓練上限
    assert "新模型還沒載入" in o and "預期 8,192 tokens" in o

    await run_query(ctx, tmp_path, "again")
    await ctx.model_pool.settle_background()
    assert ctx.window_tokens() == 8192 and ctx.effective_compaction().summarize_at == 6553
    events = await run_query(ctx, tmp_path, "third")           # 通知在下一次請求的第一輪送出；換模型之前留下的 4,096 通知已經作廢
    updates = [e.text for e in events if isinstance(e, ev.Notice) and "上下文長度更新為" in e.text]
    assert len(updates) == 1 and "8,192" in updates[0]


@pytest.mark.asyncio
async def test_switching_the_model_on_a_node_that_spent_its_reprobe_re_arms_it(tmp_path):
    engine = FakeOllama(loaded=None, loaded_after_chat=4096)
    app = await started(tmp_path, engine)
    await run_query(app.ctx, tmp_path, "hi")
    await app.ctx.model_pool.settle_background()
    assert app.ctx.window_tokens() == 4096
    engine.model, engine.loaded, engine.loaded_after_chat = "gemma3:4b", None, 2048      # 新模型：還沒載入
    engine.installed.append("gemma3:4b")
    await dispatch("/model gemma3:4b", app)
    assert app.ctx.model.name == "gemma3:4b" and app.ctx.window_tokens() == 131072      # 暫時只知道訓練上限
    await run_query(app.ctx, tmp_path, "again")
    await app.ctx.model_pool.settle_background()
    assert app.ctx.window_tokens() == 2048
