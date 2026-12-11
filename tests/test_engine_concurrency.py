"""每個端點各自的並發上限：沒有寫死的 2。優先序（高到低）：
  節點設定的 max_concurrency > 明確設了的 AGENT_MAX_CONCURRENT_MODEL_CALLS > 引擎回報的值（llama.cpp /props 的 total_slots）
  > 方言的預設值。指向同一個 base_url 的節點共用一個 semaphore（伺服器的槽位是共用的）。
全部用假的 httpx 傳輸層，不連網。"""

from __future__ import annotations

import asyncio
import io

import httpx
import pytest
from rich.console import Console

from penna.context.config import Config
from penna.context.settings import Settings
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.context.config import LoadedEnv

EDGE = "http://edge.test:8080/v1"
MAIN = "http://main.test:8000/v1"

SSE = (b'data: {"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
       b"data: [DONE]\n\n")


def cfg_with(monkeypatch, **env: str) -> Config:
    for key in ("AGENT_MAX_CONCURRENT_MODEL_CALLS", "AGENT_ENGINE", "AGENT_CONTEXT_TOKENS", "OPENAI_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, val in env.items():
        monkeypatch.setenv(key, val)
    return Config.from_env()


def pool_from(cfg: Config, nodes: dict | None = None, routing: dict | None = None) -> ModelPool:
    settings = Settings()
    settings.nodes = nodes or {}
    settings.routing = routing or {}
    return ModelPool.from_settings(settings, cfg)


def probe(**kw):
    from penna.model.dialect import EngineProbe

    return EngineProbe(**kw)


# ---- 可調整上限的 semaphore ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_semaphore_never_lets_more_than_the_limit_in():
    from penna.model.endpoint import ResizableSemaphore

    sem, active, peak = ResizableSemaphore(2), 0, 0

    async def worker():
        nonlocal active, peak
        async with sem:
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(*(worker() for _ in range(7)))
    assert peak == 2 and sem.limit == 2


@pytest.mark.asyncio
async def test_raising_the_limit_wakes_a_waiter_without_a_release():
    from penna.model.endpoint import ResizableSemaphore

    sem = ResizableSemaphore(1)
    await sem.acquire()
    waiter = asyncio.ensure_future(sem.acquire())
    await asyncio.sleep(0.01)
    assert not waiter.done()
    sem.set_limit(2)
    await asyncio.wait_for(waiter, 0.5)


@pytest.mark.asyncio
async def test_lowering_the_limit_keeps_running_calls_and_blocks_new_ones():
    from penna.model.endpoint import ResizableSemaphore

    sem = ResizableSemaphore(3)
    for _ in range(3):
        await sem.acquire()
    sem.set_limit(1)
    waiter = asyncio.ensure_future(sem.acquire())
    for _ in range(2):
        sem.release()
    await asyncio.sleep(0.01)
    assert not waiter.done()           # 還有 1 個在跑，上限是 1
    sem.release()
    await asyncio.wait_for(waiter, 0.5)


@pytest.mark.asyncio
async def test_a_cancelled_waiter_does_not_leak_a_slot():
    from penna.model.endpoint import ResizableSemaphore

    sem = ResizableSemaphore(1)
    await sem.acquire()
    waiter = asyncio.ensure_future(sem.acquire())
    await asyncio.sleep(0.01)
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    sem.release()
    await asyncio.wait_for(sem.acquire(), 0.5)       # 槽位完整還回來


@pytest.mark.asyncio
async def test_cancelling_right_after_the_grant_does_not_leak_a_slot():
    from penna.model.endpoint import ResizableSemaphore

    sem = ResizableSemaphore(1)
    await sem.acquire()
    waiter = asyncio.ensure_future(sem.acquire())
    await asyncio.sleep(0.01)
    sem.release()                                    # 槽位已交給 waiter，但它還沒醒來
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    await asyncio.wait_for(sem.acquire(), 0.5)


# ---- 優先序 --------------------------------------------------------------------------------

def test_config_leaves_the_concurrency_unset_unless_the_environment_sets_it(monkeypatch):
    assert cfg_with(monkeypatch).max_concurrent_model_calls is None
    assert cfg_with(monkeypatch, AGENT_MAX_CONCURRENT_MODEL_CALLS="3").max_concurrent_model_calls == 3
    assert cfg_with(monkeypatch, AGENT_MAX_CONCURRENT_MODEL_CALLS="0").max_concurrent_model_calls is None
    assert cfg_with(monkeypatch, AGENT_MAX_CONCURRENT_MODEL_CALLS="many").max_concurrent_model_calls is None


@pytest.mark.parametrize("node,env,slots,engine,want", [
    (5, "3", 8, "llamacpp", 5),        # 節點設定勝過環境變數與探測值
    (None, "3", 8, "llamacpp", 3),     # 明確設了的環境變數勝過探測值
    (None, None, 8, "llamacpp", 8),    # 引擎回報的槽位數勝過方言預設值
    (None, None, None, "llamacpp", None),
    (None, None, None, "vllm", None),
    (None, None, None, "ollama", None),
    (None, None, None, "generic", 2),
    (None, None, None, "auto", 2),     # 還沒偵測出來：保守的 generic
])
def test_precedence_node_setting_then_environment_then_probed_then_dialect_default(
        monkeypatch, node, env, slots, engine, want):
    from penna.model.dialect import DIALECTS

    cfg = cfg_with(monkeypatch, **({"AGENT_MAX_CONCURRENT_MODEL_CALLS": env} if env else {}))
    entry = {"base_url": EDGE, "engine": engine, **({"max_concurrency": node} if node else {})}
    pool = pool_from(cfg, {"edge": entry})
    edge = pool.for_node("edge")
    if slots is not None:
        edge.apply_probe(probe(dialect=engine, source="setting", slots=slots))
    expected = want if want is not None else DIALECTS[engine].default_concurrency
    assert edge.max_concurrency == expected == edge.semaphore.limit


def test_the_default_node_follows_the_environment_when_it_is_set(monkeypatch):
    pool = pool_from(cfg_with(monkeypatch, OPENAI_BASE_URL=MAIN, AGENT_MAX_CONCURRENT_MODEL_CALLS="5"))
    assert pool.for_node("default").max_concurrency == 5
    assert pool_from(cfg_with(monkeypatch, OPENAI_BASE_URL=MAIN)).for_node("default").max_concurrency == 2


def test_a_directly_built_model_honours_its_explicit_limit():
    assert OpenAIModel(base_url=EDGE, api_key="local", max_concurrency=1).semaphore.limit == 1
    assert OpenAIModel(base_url=EDGE, api_key="local").semaphore.limit == 2


def test_a_node_named_default_in_settings_configures_the_default_model(monkeypatch):
    cfg = cfg_with(monkeypatch)
    pool = pool_from(cfg, {"default": {"base_url": MAIN, "engine": "ollama", "max_concurrency": 3}})
    default = pool.for_node("default")
    assert (default.dialect.name, default.max_concurrency) == ("ollama", 3)


@pytest.mark.parametrize("node,env,want", [(5, "3", 5), (2, "5", 2), (None, "3", 3), (None, None, 2)])
def test_a_node_setting_beats_the_environment_even_on_a_shared_server(monkeypatch, node, env, want):
    """節點設定與全域的環境變數分開記：lead 與 side 在同一個伺服器上，side 設了 5、環境變數是 3，結果是 5（不是 min）。"""
    cfg = cfg_with(monkeypatch, OPENAI_BASE_URL=MAIN, **({"AGENT_MAX_CONCURRENT_MODEL_CALLS": env} if env else {}))
    entry = {"base_url": cfg.base_url, **({"max_concurrency": node} if node else {})}
    pool = pool_from(cfg, {"side": entry})
    assert pool.for_node("default").max_concurrency == pool.for_node("side").max_concurrency == want
    assert pool.configs["side"].max_concurrency == node                  # 環境變數的值不會被當成節點自己的設定存起來


def test_nodes_added_later_follow_the_environment_too(monkeypatch):
    pool = pool_from(cfg_with(monkeypatch, AGENT_MAX_CONCURRENT_MODEL_CALLS="3"))
    added = pool.add_node(ModelNodeConfig("edge", EDGE, model="x"))
    assert added.max_concurrency == 3 and pool.configs["edge"].to_dict().get("max_concurrency") is None


# ---- 同一個 base_url 共用一個 semaphore ----------------------------------------------------

def test_nodes_with_the_same_base_url_share_one_semaphore(monkeypatch):
    cfg = cfg_with(monkeypatch, OPENAI_BASE_URL="http://lead.test:8080/v1")
    pool = pool_from(cfg, {"a": {"base_url": EDGE}, "b": {"base_url": "http://EDGE.test:8080/v1/"},
                           "c": {"base_url": MAIN}},
                     routing={"compact": "a", "classifier": "b"})
    assert pool.for_node("a").semaphore is pool.for_node("b").semaphore
    assert pool.for_node("a").semaphore is not pool.for_node("c").semaphore
    assert pool.for_node("a").semaphore is not pool.for_node("default").semaphore
    assert pool.for_role("compact").semaphore is pool.for_role("classifier").semaphore


def test_compact_and_classifier_share_the_lead_semaphore_on_the_same_endpoint(monkeypatch):
    cfg = cfg_with(monkeypatch, OPENAI_BASE_URL=MAIN)
    pool = pool_from(cfg, {"side": {"base_url": cfg.base_url, "model": "small"}},
                     routing={"compact": "side", "classifier": "side"})
    lead = pool.for_role("lead").semaphore
    assert pool.for_role("compact").semaphore is lead and pool.for_role("classifier").semaphore is lead


def test_a_model_attached_to_the_pool_joins_the_semaphore_of_its_endpoint(monkeypatch):
    cfg = cfg_with(monkeypatch, OPENAI_BASE_URL=EDGE)
    pool = pool_from(cfg)
    extra = OpenAIModel(base_url=cfg.base_url, api_key="local", model="classifier-model", max_concurrency=1)
    pool.attach(extra)
    assert extra.semaphore is pool.for_role("lead").semaphore
    elsewhere = OpenAIModel(base_url=MAIN, api_key="local")
    pool.attach(elsewhere)
    assert elsewhere.semaphore is not pool.for_role("lead").semaphore


@pytest.mark.parametrize("a,b,want", [(4, 2, 2), (2, 4, 2), (4, None, 4), (None, 3, 3), (None, None, 2)])
def test_conflicting_settings_on_one_endpoint_take_the_stricter_explicit_limit(monkeypatch, a, b, want):
    """兩個節點指向同一個伺服器、各自設了不同的上限：伺服器的槽位只有一份，取較小的明確值；
    沒設的節點不參與（預設值不會把別人的明確設定壓低）。"""
    cfg = cfg_with(monkeypatch)
    nodes = {n: {"base_url": EDGE, **({"max_concurrency": v} if v else {})} for n, v in (("a", a), ("b", b))}
    pool = pool_from(cfg, nodes)
    assert pool.for_node("a").max_concurrency == pool.for_node("b").max_concurrency == want


# ---- 探測值與熱切換 ------------------------------------------------------------------------

def transport_for(routes: dict, on_chat=None) -> httpx.MockTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/chat/completions"):
            if on_chat is not None:
                await on_chat()
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=SSE)
        status, body = routes.get((request.method, request.url.path), (404, {}))
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_the_startup_probe_sets_the_limit_for_every_node_on_that_endpoint(monkeypatch):
    cfg = cfg_with(monkeypatch, OPENAI_BASE_URL=MAIN)
    pool = pool_from(cfg, {"side": {"base_url": cfg.base_url, "model": "small"}})
    routes = {("GET", "/props"): (200, {"default_generation_settings": {"n_ctx": 8192}, "total_slots": 6}),
              ("GET", "/v1/models"): (200, {"data": [{"id": "m"}]})}
    pool.for_node("default").transport = transport_for(routes)
    assert pool.for_node("side").max_concurrency == 2
    await pool.for_node("default").probe_context_window()
    assert pool.for_node("default").max_concurrency == pool.for_node("side").max_concurrency == 6
    assert pool.for_node("side").dialect.name == "llamacpp"          # 偵測結果也是伺服器共有的


@pytest.mark.asyncio
async def test_pool_probe_all_applies_what_it_finds_to_every_node(monkeypatch):
    cfg = cfg_with(monkeypatch, OPENAI_BASE_URL=MAIN)
    pool = pool_from(cfg, {"edge": {"base_url": EDGE}})
    routes = {("GET", "/props"): (200, {"default_generation_settings": {"n_ctx": 4096}, "total_slots": 3})}
    for name in ("edge", "default"):
        pool.for_node(name).transport = transport_for(routes)
    infos = await pool.probe_all()
    assert set(infos) == {"edge", "default"}
    assert pool.for_node("edge").max_concurrency == pool.for_node("default").max_concurrency == 3


@pytest.mark.asyncio
async def test_settle_probes_every_node_but_the_lead_because_a_window_belongs_to_a_node(monkeypatch):
    """視窗是節點的事實（同一個伺服器上不同模型的視窗可以不同），所以不再「每個伺服器只問一個節點」：
    lead 以外的每個節點各問一次；lead 自己由呼叫端探測。伺服器共有的資訊（槽位數、並發上限）照舊共用。"""
    cfg = cfg_with(monkeypatch, OPENAI_BASE_URL=MAIN)
    pool = pool_from(cfg, {"e1": {"base_url": EDGE}, "e2": {"base_url": EDGE, "model": "other"},
                           "side": {"base_url": cfg.base_url, "model": "small"}},
                     routing={"lead": "default"})
    asked: list[str] = []
    props = {"default_generation_settings": {"n_ctx": 4096}, "total_slots": 3}

    def counting(node: str) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            asked.append(f"{node}{request.url.path}")
            return httpx.Response(200, json=props) if request.url.path == "/props" else httpx.Response(404, json={})
        return httpx.MockTransport(handler)

    for name in ("e1", "e2", "default", "side"):
        pool.for_node(name).transport = counting(name)
    infos = await pool.probe_non_lead(lead=pool.for_role("lead"))
    assert sorted(infos) == ["e1", "e2", "side"]
    assert not [a for a in asked if a.startswith("default")]      # lead 由呼叫端自己探測
    assert {a.split("/")[0] for a in asked} == {"e1", "e2", "side"}
    assert pool.for_node("e1").max_concurrency == pool.for_node("e2").max_concurrency == 3
    assert pool.for_node("default").max_concurrency == 3          # side 在 lead 的伺服器上：槽位數是伺服器共有的
    assert pool.for_node("e1").window.engine_tokens == pool.for_node("e2").window.engine_tokens == 4096


def test_reconfiguring_the_base_url_leaves_the_old_group_and_forgets_the_detection(monkeypatch):
    cfg = cfg_with(monkeypatch)
    pool = pool_from(cfg, {"a": {"base_url": EDGE}, "b": {"base_url": EDGE}})
    a, b = pool.for_node("a"), pool.for_node("b")
    a.apply_probe(probe(dialect="llamacpp", source="detected", slots=6))
    assert b.max_concurrency == 6 and b.dialect.name == "llamacpp"
    a.reconfigure(base_url=MAIN)
    pool.wire()
    assert a.semaphore is not b.semaphore
    assert a.dialect.name == "generic" and a.max_concurrency == 2          # 新伺服器：偵測與槽位數都重來
    assert b.dialect.name == "llamacpp" and b.max_concurrency == 6
    a.reconfigure(base_url=EDGE)
    pool.wire()
    assert a.semaphore is b.semaphore


def test_config_set_base_url_moves_the_model_to_the_semaphore_of_its_new_server(tmp_path, monkeypatch):
    from penna.cli.commands import App, apply_config
    from penna.cli.render import Renderer
    from penna.context.session import Session

    ctx, cfg, _ = build_app(tmp_path, monkeypatch)
    pool = ctx.services.model_pool
    pool.add_node(ModelNodeConfig("side", cfg.base_url, model="small"))
    pool.add_node(ModelNodeConfig("far", MAIN, model="far-model"))
    lead, side, far = pool.for_node("default"), pool.for_node("side"), pool.for_node("far")
    assert lead.semaphore is side.semaphore and lead.semaphore is not far.semaphore
    console = Console(file=io.StringIO())
    app = App(console=console, agent=ctx, renderer=Renderer(console), cfg=cfg)
    apply_config(app, "base_url", MAIN)          # /config set base_url：lead 搬到另一個伺服器
    assert lead.semaphore is far.semaphore and lead.semaphore is not side.semaphore


@pytest.mark.asyncio
async def test_two_nodes_on_one_endpoint_never_exceed_the_shared_limit(monkeypatch):
    cfg = cfg_with(monkeypatch)
    active = peak = 0

    async def on_chat():
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1

    pool = pool_from(cfg, {"a": {"base_url": EDGE, "model": "m", "max_concurrency": 2},
                           "b": {"base_url": EDGE, "model": "other"}})
    for name in ("a", "b"):
        pool.for_node(name).transport = transport_for({}, on_chat)

    async def one(name: str):
        return [e async for e in pool.for_node(name).stream([{"role": "user", "content": "hi"}], [])]

    await asyncio.gather(*(one("a" if i % 2 else "b") for i in range(8)))
    assert peak == 2


# ---- 不把預設值存成明確設定 ----------------------------------------------------------------

def test_a_saved_node_does_not_pin_the_defaults():
    plain = ModelNodeConfig("x", EDGE).to_dict()
    assert "max_concurrency" not in plain and "engine" not in plain and "backend" not in plain
    pinned = ModelNodeConfig("x", EDGE, engine="vllm", max_concurrency=4).to_dict()
    assert pinned["engine"] == "vllm" and pinned["max_concurrency"] == 4 and "backend" not in pinned


# ---- 設定檔的邊界：舊的 backend 鍵與值 -----------------------------------------------------

@pytest.mark.parametrize("entry,want", [
    ({"backend": "llamacpp"}, "llamacpp"), ({"backend": "ollama"}, "ollama"),
    ({"backend": "generic"}, "generic"), ({"backend": "auto"}, "auto"), ({"engine": "vllm"}, "vllm"),
    ({"engine": "sglang", "backend": "ollama"}, "sglang"),       # 新鍵勝過舊鍵
    ({}, "auto"),
])
def test_settings_accept_the_old_backend_key_and_values_at_the_boundary(monkeypatch, entry, want):
    pool = pool_from(cfg_with(monkeypatch), {"n": {"base_url": EDGE, **entry}})
    assert pool.errors == []
    assert pool.configs["n"].engine == want and pool.for_node("n").engine == want
    assert not hasattr(pool.configs["n"], "backend")


def test_an_unknown_engine_in_settings_is_reported_and_falls_back_to_auto(monkeypatch):
    pool = pool_from(cfg_with(monkeypatch), {"n": {"base_url": EDGE, "engine": "lmstudio"}})
    assert len(pool.errors) == 1 and "models.nodes.n" in pool.errors[0] and "lmstudio" in pool.errors[0]
    assert pool.configs["n"].engine == "auto"


# ---- app.build：環境變數與分類器 ------------------------------------------------------------

def build_app(tmp_path, monkeypatch, **env: str):
    from penna.cli.app import build
    from penna.cli.args import parse_args

    from .user_file_helpers import settle_user_file

    for key in ("AGENT_MODEL_PROFILE", "OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_ENGINE",
                "AGENT_CLASSIFIER_MODEL", "AGENT_MAX_CONCURRENT_MODEL_CALLS", "AGENT_CONTEXT_TOKENS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", EDGE)
    for key, val in env.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    for key in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(key, str(tmp_path / "home"))
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))
    settle_user_file()
    out = io.StringIO()
    ctx, cfg = build(parse_args(["--workdir", str(tmp_path)]), Console(file=out, width=200))
    session = ctx.scope.session
    return ctx, cfg, out.getvalue()


def test_the_engine_environment_variable_picks_the_dialect(tmp_path, monkeypatch):
    for raw, want in (("vllm", "vllm"), ("LlamaCpp", "llamacpp"), ("", "auto")):
        ctx, cfg, printed = build_app(tmp_path, monkeypatch, AGENT_ENGINE=raw)
        assert cfg.engine == want and ctx.scope.model.engine == want and printed == ""
    ctx, cfg, _ = build_app(tmp_path, monkeypatch, AGENT_ENGINE="sglang")
    assert (ctx.scope.model.dialect.name, ctx.scope.model.engine_source) == ("sglang", "setting")


def test_an_unknown_engine_environment_variable_is_reported_and_ignored(tmp_path, monkeypatch):
    ctx, cfg, printed = build_app(tmp_path, monkeypatch, AGENT_ENGINE="lmstudio")
    assert "AGENT_ENGINE" in printed and "lmstudio" in printed
    assert cfg.engine == "auto" and ctx.scope.model.engine == "auto"


def test_the_classifier_model_shares_the_semaphore_of_the_lead_endpoint(tmp_path, monkeypatch):
    ctx, cfg, _ = build_app(tmp_path, monkeypatch, AGENT_CLASSIFIER_MODEL="small-judge", AGENT_MODEL="big",
                            AGENT_MAX_CONCURRENT_MODEL_CALLS="3")
    classifier = ctx.services.permissions.classifier.model
    assert classifier is not ctx.scope.model and classifier.name == "small-judge"
    assert classifier.semaphore is ctx.scope.model.semaphore and ctx.scope.model.semaphore.limit == 3
    assert classifier.engine == ctx.scope.model.engine
