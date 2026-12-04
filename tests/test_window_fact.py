"""上下文視窗是「節點的事實」：探測結果（Ollama 的 /api/ps、/api/show…）加上使用者設定，由 dialect.resolve_window 現算。
壓縮門檻、狀態列分母、子 agent、截斷警告都讀同一個值。全部用假的 HTTP 引擎（httpx.MockTransport），不連網。"""

from __future__ import annotations

import io
import json

import httpx
import pytest
from rich.console import Console

from penna.cli.render import Renderer, status_line
from penna.cli.views import effective_window
from penna.context.compact import CompactionConfig
from penna.context.config import DEFAULT_CONTEXT_TOKENS
from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.runtime import events as ev
from penna.runtime.loop import AgentContext, query

MODEL = "qwen3:8b"
URL = "http://ollama.test:11434/v1"


class FakeOllama:
    """假的 Ollama 伺服器。loaded：/api/ps 回報的 context_length（None＝模型還沒載入，清單是空的；
    ps_status 不是 200＝這個版本沒有 /api/ps）。loaded_after_chat：第一次聊天回應之後 /api/ps 才有的值。
    calls 記下每個請求 (方法, 路徑, 內容)。"""

    def __init__(self, *, loaded: int | None = 4096, loaded_after_chat: int | None = None, model: str = MODEL,
                 train_limit: int | None = 131072, ps_status: int = 200, prompt_tokens: int = 10,
                 create: tuple[int, bytes] = (200, b'{"status":"success"}\n'), down: Exception | None = None,
                 lazy_create: bool = False) -> None:
        """lazy_create：像真的 Ollama，新建的模型要到第一個聊天回應才載入（建好當下 /api/ps 看不到它）。"""
        self.lazy_create = lazy_create
        self.loaded, self.loaded_after_chat, self.model = loaded, loaded_after_chat, model
        self.train_limit, self.ps_status, self.prompt_tokens, self.create, self.down = (
            train_limit, ps_status, prompt_tokens, create, down)
        self.installed = [model]                   # 伺服器上有的模型；/api/create 會加一個
        self.calls: list[tuple[str, str, bytes]] = []

    def to(self, path: str, method: str | None = None) -> list[bytes]:
        return [body for m, p, body in self.calls if p == path and (method is None or m == method)]

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            self.calls.append((request.method, path, request.content))
            if self.down is not None:
                raise self.down
            if path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": n, "owned_by": "library"} for n in self.installed]})
            if path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": n} for n in self.installed]})
            if path == "/api/ps":
                models = [{"name": self.model, "model": self.model, "context_length": self.loaded}] if self.loaded else []
                return httpx.Response(self.ps_status, json={"models": models})
            if path == "/api/show":
                info = {"model_info": {"qwen3.context_length": self.train_limit}} if self.train_limit else {}
                return httpx.Response(200, json=info)
            if path == "/api/create":
                if self.create[0] == 200 and b'"error"' not in self.create[1]:   # 建好了：伺服器多了這個模型，並以 num_ctx 載入
                    made = json.loads(request.content)
                    self.model, self.loaded = made["model"], made["parameters"]["num_ctx"]
                    self.installed.append(self.model)
                    if self.lazy_create:
                        self.loaded, self.loaded_after_chat = None, made["parameters"]["num_ctx"]
                return httpx.Response(self.create[0], content=self.create[1])
            if path.endswith("/chat/completions"):
                if self.loaded_after_chat:
                    self.loaded, self.loaded_after_chat = self.loaded_after_chat, None
                chunk = {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": self.prompt_tokens, "completion_tokens": 1,
                                   "total_tokens": self.prompt_tokens + 1}}
                body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)
            return httpx.Response(404, json={})
        return httpx.MockTransport(handler)

    def model_client(self, url: str = URL, **kw) -> OpenAIModel:
        return OpenAIModel(base_url=url, api_key="local", model=self.model, transport=self.transport(), **kw)


def make_ctx(tmp_path, model: OpenAIModel, pool: ModelPool | None = None) -> AgentContext:
    """和 app.build 一樣的組法：壓縮設定用預設視窗建（帶 policy），之後的門檻跟著模型的視窗走。"""
    return AgentContext(workdir=tmp_path, model=model, model_pool=pool or ModelPool.single(model), memory_select=False,
                        compaction=CompactionConfig.for_window(DEFAULT_CONTEXT_TOKENS, 64_000, 100_000))


# ---- /api/ps 是 Ollama 實際載入的視窗 --------------------------------------------------------------

@pytest.mark.asyncio
async def test_ollama_ps_context_length_is_the_exact_window_and_beats_the_trained_maximum():
    engine = FakeOllama(loaded=4096, train_limit=131072)
    m = engine.model_client()
    assert m.window.source == "default" and m.window.tokens == DEFAULT_CONTEXT_TOKENS     # 還沒探測
    info = await m.refresh_probe()
    assert (info.context_tokens, info.context_exact, info.window_pending) == (4096, True, False)
    fact = m.window
    assert (fact.tokens, fact.source, fact.engine_tokens, fact.warning) == (4096, "engine", 4096, "")
    assert engine.to("/api/show") == []          # 有 /api/ps 的精確值就不用問訓練上限


@pytest.mark.asyncio
async def test_ollama_ps_matches_a_model_name_without_the_latest_tag_and_ignores_other_models():
    engine = FakeOllama(loaded=2048, model="qwen3:latest")
    m = OpenAIModel(base_url=URL, api_key="local", model="qwen3", transport=engine.transport())
    assert (await m.refresh_probe()).context_tokens == 2048
    other = FakeOllama(loaded=2048, model="gemma3:4b")
    m2 = OpenAIModel(base_url=URL, api_key="local", model="qwen3:8b", transport=other.transport())
    info = await m2.refresh_probe()
    assert info.context_tokens == 131072 and not info.context_exact and info.window_pending   # 別的模型載入了，這個還沒


@pytest.mark.asyncio
async def test_an_empty_ps_is_unknown_not_zero_and_falls_back_to_the_trained_maximum_with_the_fix():
    m = FakeOllama(loaded=None).model_client()
    info = await m.refresh_probe()
    assert (info.context_tokens, info.context_exact, info.window_pending) == (131072, False, True)
    fact = m.window
    assert (fact.tokens, fact.source) == (131072, "engine-train-limit")
    assert "OLLAMA_CONTEXT_LENGTH=131072" in fact.warning


@pytest.mark.asyncio
async def test_a_server_without_api_ps_is_not_treated_as_a_model_that_is_not_loaded_yet():
    m = FakeOllama(loaded=4096, ps_status=404).model_client()
    info = await m.refresh_probe()
    assert (info.context_tokens, info.window_pending) == (131072, False)      # 404 不是「還沒載入」，不值得再探測


# ---- 壓縮門檻、狀態列分母、子 agent 都是同一個視窗 --------------------------------------------------

@pytest.mark.asyncio
async def test_ps_4096_drives_the_thresholds_the_status_denominator_and_a_subagents_window(tmp_path):
    main, small = FakeOllama(loaded=4096), FakeOllama(loaded=8192)
    lead, helper = main.model_client(), small.model_client()
    pool = ModelPool({"main": ModelNodeConfig("main", URL), "small": ModelNodeConfig("small", URL)},
                     RoleRouting(lead="main", subagent="small"), instances={"main": lead, "small": helper})
    ctx = make_ctx(tmp_path, lead, pool)
    assert ctx.effective_compaction().summarize_at == 100_000                  # 探測前：預設視窗，64k／100k 封頂
    await lead.probe_context_window()
    await pool.settle(lead=lead)

    comp = ctx.effective_compaction()
    assert (comp.clear_at, comp.summarize_at) == (2048, 3276)                   # 4096 × 0.5、× 0.8，不再被 64k／100k 蓋住
    assert effective_window(ctx) == 4096
    console = Console(file=io.StringIO(), width=200, force_terminal=False)
    line = status_line(console, task_bits=None, usage={}, ctx_tokens=1000, window=effective_window(ctx)).plain
    assert "1.0k/4.1k" in line                                                  # 狀態列的分母
    renderer = Renderer(console, window=lambda: effective_window(ctx))
    assert renderer.window == 4096

    child = ctx.spawn_child("sub1", model=pool.for_role("subagent"))            # 子 agent：自己節點的視窗
    assert child.window_tokens() == 8192 and child.effective_compaction().summarize_at == 6553
    same_node = ctx.spawn_child("sub2", model=pool.for_node("main"))
    assert same_node.window_tokens() == 4096 and same_node.effective_compaction().clear_at == 2048
    assert ctx.window_tokens() == 4096                                          # 子 agent 不影響 lead


@pytest.mark.asyncio
async def test_a_fixed_compaction_config_keeps_its_numbers_whatever_the_window_says(tmp_path):
    engine = FakeOllama(loaded=4096)
    m = engine.model_client()
    await m.refresh_probe()
    ctx = AgentContext(workdir=tmp_path, model=m, compaction=CompactionConfig(clear_at=500, summarize_at=900))
    assert (ctx.effective_compaction().clear_at, ctx.effective_compaction().summarize_at) == (500, 900)


@pytest.mark.asyncio
async def test_the_user_setting_caps_the_window_but_never_raises_it_above_what_the_engine_serves():
    m = FakeOllama(loaded=4096).model_client()
    m.window_setting = 2048
    await m.refresh_probe()
    assert (m.window.tokens, m.window.source, m.window.engine_tokens) == (2048, "setting", 4096)
    m.window_setting = 50_000
    assert (m.window.tokens, m.window.source) == (4096, "engine") and "50,000" in m.window.warning


@pytest.mark.asyncio
async def test_a_later_failed_probe_keeps_the_last_engine_value_but_a_new_model_name_forgets_it():
    engine = FakeOllama(loaded=4096)
    m = engine.model_client()
    await m.refresh_probe()
    engine.down = httpx.ConnectError("connection refused")
    assert (await m.refresh_probe()).healthy is False
    assert m.window.tokens == 4096 and m.window.source == "engine"             # 一次探測失敗不把視窗退回 256k
    m.name = "gemma3:4b"                                                         # 換了模型：舊的探測結果是別人的
    assert m.window.source == "default" and "無法探測" not in m.window.warning and "尚未探測" in m.window.warning
    assert (await m.refresh_probe()).healthy is False
    assert m.window.source == "default" and "無法探測" in m.window.warning and "connection refused" in m.window.warning


def test_the_pool_gives_each_node_its_own_setting_else_the_global_one_else_none():
    a, b, c = (OpenAIModel(base_url=URL, api_key="local", model=n) for n in "abc")
    pool = ModelPool({"a": ModelNodeConfig("a", URL, context_tokens=8192), "b": ModelNodeConfig("b", URL),
                      "c": ModelNodeConfig("c", URL)}, instances={"a": a, "b": b, "c": c})
    assert (a.window_setting, b.window_setting, c.window_setting) == (8192, None, None)
    pool.set_window_setting(32768)
    assert (a.window_setting, b.window_setting, c.window_setting) == (8192, 32768, 32768)
    pool.set_window_setting(None)
    assert (a.window_setting, b.window_setting) == (8192, None)


# ---- 第一個回應之後再探測一次 ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ps_empty_at_startup_reports_a_value_after_the_first_response_and_the_window_updates(tmp_path):
    engine = FakeOllama(loaded=None, loaded_after_chat=4096)
    m = engine.model_client()
    ctx = make_ctx(tmp_path, m)
    await m.probe_context_window()
    assert ctx.window_tokens() == 131072 and ctx.effective_compaction().summarize_at == 100_000   # 只知道訓練上限
    in_stream = [e async for e in m.stream([{"role": "user", "content": "hi"}], []) if isinstance(e, ev.Notice)]
    assert in_stream == []                          # 再探測在背景跑：串流本身不等它，通知另外留著
    await m.settle_background()
    notices = m.drain_notices()
    assert len(notices) == 1 and "4,096" in notices[0].text and "引擎回報" in notices[0].text
    assert ctx.window_tokens() == 4096 and ctx.effective_compaction().summarize_at == 3276
    assert m.window.warning == "" and m.window.source == "engine"
    assert len(engine.to("/api/ps")) == 2                                       # 啟動一次、第一個回應之後一次
    [e async for e in m.stream([{"role": "user", "content": "again"}], [])]
    await m.settle_background()
    assert m.drain_notices() == []
    assert len(engine.to("/api/ps")) == 2                                       # 只再探測這一次


@pytest.mark.asyncio
async def test_the_one_reprobe_stays_silent_when_the_window_did_not_change_and_does_not_repeat():
    engine = FakeOllama(loaded=None)           # 回應之後還是沒載入（keep_alive 立刻卸載）
    m = engine.model_client()
    await m.probe_context_window()
    for _ in range(3):
        assert [e async for e in m.stream([{"role": "user", "content": "hi"}], []) if isinstance(e, ev.Notice)] == []
        await m.settle_background()
        assert m.drain_notices() == []
    assert len(engine.to("/api/ps")) == 2


@pytest.mark.asyncio
async def test_no_reprobe_when_the_engine_already_reported_the_exact_window():
    engine = FakeOllama(loaded=4096)
    m = engine.model_client()
    await m.probe_context_window()
    [e async for e in m.stream([{"role": "user", "content": "hi"}], [])]
    assert len(engine.to("/api/ps")) == 1


# ---- 疑似被引擎截斷：只警告，每個節點每個會話一次 ----------------------------------------------------

async def run_query(ctx: AgentContext, tmp_path, text: str) -> list[ev.Event]:
    session = Session.create(tmp_path, persist=False)
    return [e async for e in query(text, ctx=ctx, session=session)]


def notices(events: list[ev.Event]) -> list[str]:
    return [e.text for e in events if isinstance(e, ev.Notice) and "疑似被引擎截斷" in e.text]


BIG = "word " * 6000                       # 約 7.5k tokens 的本機估計，遠超過 4096


@pytest.mark.asyncio
async def test_truncation_notice_fires_once_when_the_estimate_exceeds_the_engine_window_but_the_engine_saw_less(tmp_path):
    engine = FakeOllama(loaded=4096, prompt_tokens=3000)     # 引擎說它只處理了 3000
    m = engine.model_client()
    await m.probe_context_window()
    ctx = make_ctx(tmp_path, m)
    ctx.compaction = CompactionConfig(clear_at=10**9, summarize_at=10**9)     # 不讓壓縮先把它縮小
    first = notices(await run_query(ctx, tmp_path, BIG))
    assert len(first) == 1 and "引擎只處理了 3000" in first[0] and "送出約" in first[0]
    assert notices(await run_query(ctx, tmp_path, BIG)) == []                 # 同一個節點同一個會話只提醒一次


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt_tokens,text,window_setting", [
    (5000, BIG, None),                 # 引擎處理的量超過視窗：沒被截斷
    (3000, "hi", None),                # 本機估計沒超過視窗
    (3000, BIG, 2048),                 # 視窗來源是使用者的設定，不是引擎：不檢查
])
async def test_truncation_notice_stays_quiet_otherwise(tmp_path, prompt_tokens, text, window_setting):
    engine = FakeOllama(loaded=4096, prompt_tokens=prompt_tokens)
    m = engine.model_client()
    await m.probe_context_window()
    ctx = make_ctx(tmp_path, m, ModelPool.single(m, context_tokens=window_setting or 0))   # 設定由模型池放給節點
    assert m.window.setting_tokens == window_setting
    ctx.compaction = CompactionConfig(clear_at=10**9, summarize_at=10**9)
    assert notices(await run_query(ctx, tmp_path, text)) == []


@pytest.mark.asyncio
async def test_truncation_notice_needs_a_reported_prompt_token_count(tmp_path):
    engine = FakeOllama(loaded=4096, prompt_tokens=0)        # 引擎沒回報 prompt_tokens（0）：不能當成「處理了 0」
    m = engine.model_client()
    await m.probe_context_window()
    ctx = make_ctx(tmp_path, m)
    ctx.compaction = CompactionConfig(clear_at=10**9, summarize_at=10**9)
    assert notices(await run_query(ctx, tmp_path, BIG)) == []


@pytest.mark.asyncio
async def test_truncation_check_is_skipped_when_the_window_is_only_the_trained_maximum(tmp_path):
    engine = FakeOllama(loaded=None, prompt_tokens=3000)
    m = engine.model_client()
    await m.probe_context_window()
    ctx = make_ctx(tmp_path, m)
    ctx.compaction = CompactionConfig(clear_at=10**9, summarize_at=10**9)
    assert notices(await run_query(ctx, tmp_path, BIG)) == []


# ---- 啟動：探測失敗一定看得到警告；視窗從引擎來 -------------------------------------------------------

async def run_amain(tmp_path, monkeypatch, capsys, engine: FakeOllama, **env) -> str:
    """amain 的 -p 流程：真的 build，把每個節點的傳輸層換成假引擎。回傳畫面輸出。"""
    import penna.cli.app as cli_app

    for key in ("AGENT_ENGINE", "AGENT_CONTEXT_TOKENS", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_MODEL_PROFILE",
                "AGENT_MAX_CONCURRENT_MODEL_CALLS"):
        monkeypatch.delenv(key, raising=False)
    for key, val in {"OPENAI_BASE_URL": URL, "AGENT_MODEL": MODEL, "AGENT_BROWSER": "0", "AGENT_TEAM": "0", **env}.items():
        monkeypatch.setenv(key, val)
    for key in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(key, str(tmp_path / "home"))
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))
    monkeypatch.setattr(cli_app, "load_env", lambda: [])
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: None)
    real_build = cli_app.build

    def build_with_fake_engine(args, console):
        ctx, session, cfg = real_build(args, console)
        for node in ctx.model_pool.models.values():
            node.transport = engine.transport()
        return ctx, session, cfg

    monkeypatch.setattr(cli_app, "build", build_with_fake_engine)
    await cli_app.amain(["--workdir", str(tmp_path), "--trust", "-p", "hi"])
    return capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,reason", [
    (httpx.ConnectError("connection refused"), "connection refused"),
    (httpx.ConnectTimeout("timed out"), "timed out"),
])
async def test_a_probe_timeout_or_refused_connection_prints_a_startup_warning(tmp_path, monkeypatch, capsys,
                                                                             failure, reason):
    out = await run_amain(tmp_path, monkeypatch, capsys, FakeOllama(down=failure))
    assert f"無法探測 {URL}" in out and reason in out
    assert "256,000" in out and "預設值" in out                      # 暫用的值與它的來源都寫出來
    assert out.count("無法探測") == 1


@pytest.mark.asyncio
async def test_startup_with_ps_4096_budgets_against_4096_everywhere(tmp_path, monkeypatch, capsys):
    out = await run_amain(tmp_path, monkeypatch, capsys, FakeOllama(loaded=4096))
    assert "OLLAMA_CONTEXT_LENGTH" not in out and "無法探測" not in out    # 引擎給了精確值：沒有警告
    assert "/4.1k" in out                                                 # 結束摘要的「上下文 x/4.1k」分母


@pytest.mark.asyncio
async def test_startup_says_so_when_the_user_set_more_than_the_server_serves(tmp_path, monkeypatch, capsys):
    out = await run_amain(tmp_path, monkeypatch, capsys, FakeOllama(loaded=4096), AGENT_CONTEXT_TOKENS="32768")
    assert out.count("你設定的上下文長度 32,768 超過伺服器實際提供的 4,096") == 1
    assert "OLLAMA_CONTEXT_LENGTH=32768" in out


@pytest.mark.asyncio
async def test_the_reprobe_also_fires_when_the_model_is_driven_through_the_agent_loop(tmp_path):
    """真實路徑是 query() 讀 model.stream()；再探測在最後一個事件之後，迴圈不能在終止事件就停止讀取。"""
    engine = FakeOllama(loaded=None, loaded_after_chat=4096)
    m = engine.model_client()
    ctx = make_ctx(tmp_path, m)
    await m.probe_context_window()
    assert ctx.window_tokens() == 131072
    first = await run_query(ctx, tmp_path, "hi")
    assert not [e for e in first if isinstance(e, ev.Notice) and "上下文長度更新為" in e.text]   # 這一回合不等再探測
    await m.settle_background()
    assert ctx.window_tokens() == 4096 and ctx.effective_compaction().summarize_at == 3276
    assert len(engine.to("/api/ps")) == 2
    second = await run_query(ctx, tmp_path, "again")      # 通知在下一次請求的第一輪開始時送出
    updates = [e.text for e in second if isinstance(e, ev.Notice) and "上下文長度更新為" in e.text]
    assert len(updates) == 1 and "4,096" in updates[0]
    assert len(engine.to("/api/ps")) == 2


@pytest.mark.asyncio
async def test_a_role_model_wrapper_reads_and_writes_the_window_of_its_node(tmp_path):
    """lead 有角色層取樣覆寫時，ctx.model 是 RoleModel（包著節點的模型）；視窗必須穿過它，不能悄悄變成 0 或預設值。"""
    from penna.model.pool import RoleModel
    from penna.model.sampling import Sampling

    node = FakeOllama(loaded=4096).model_client()
    await node.probe_context_window()
    role = RoleModel(node, Sampling(temperature=0.7))
    ctx = make_ctx(tmp_path, role)                     # type: ignore[arg-type]
    assert ctx.window_tokens() == 4096 and ctx.effective_compaction().summarize_at == 3276
    role.window_setting = 2048                         # 寫入也落在節點上
    assert node.window_setting == 2048 and ctx.window_tokens() == 2048
    assert ctx.spawn_child("c", model=role).window_tokens() == 2048


@pytest.mark.asyncio
async def test_the_probe_warning_never_prints_a_password_from_the_url_or_the_error_text():
    url = "http://user:hunter2@down.test:11434/v1"
    m = FakeOllama(down=httpx.ConnectError(f"cannot reach {url}")).model_client(url)
    await m.refresh_probe()
    warning = m.window.warning
    assert "無法探測" in warning and "down.test" in warning and "hunter2" not in warning


@pytest.mark.asyncio
async def test_startup_never_prints_a_password_from_the_url(tmp_path, monkeypatch, capsys):
    url = "http://user:hunter2@ollama.test:11434/v1"
    out = await run_amain(tmp_path, monkeypatch, capsys, FakeOllama(down=httpx.ConnectError(f"cannot reach {url}")),
                          OPENAI_BASE_URL=url)
    assert "無法探測" in out and "hunter2" not in out


@pytest.mark.asyncio
async def test_the_session_state_copy_of_the_window_follows_the_in_stream_reprobe(tmp_path, monkeypatch, capsys):
    """STATE.context_tokens 是一份複本（hook 與外部讀它）；第一個回應之後視窗更新時它也要跟著更新：
    再探測在背景做完，通知在下一次請求的第一輪送出，track_state 在那時重抄視窗。"""
    from penna.cli.app import track_state
    from penna.context.state import STATE

    engine = FakeOllama(loaded=None, loaded_after_chat=4096)
    m = engine.model_client()
    ctx = make_ctx(tmp_path, m)
    await m.probe_context_window()
    STATE.context_tokens = ctx.window_tokens()
    assert STATE.context_tokens == 131072
    for e in await run_query(ctx, tmp_path, "hi"):
        track_state(e, ctx.window_tokens)
    await m.settle_background()
    for e in await run_query(ctx, tmp_path, "again"):
        track_state(e, ctx.window_tokens)
    assert STATE.context_tokens == 4096


def test_track_state_copies_the_window_on_notices_and_turn_ends_only_when_given_an_accessor():
    from penna.cli.app import track_state
    from penna.context.state import STATE

    STATE.context_tokens = 111
    track_state(ev.Notice(text="x"))
    assert STATE.context_tokens == 111                 # 沒給取得視窗的函式：不動
    track_state(ev.Notice(text="x"), lambda: 222)
    assert STATE.context_tokens == 222
    track_state(ev.TurnEnd(turn=1, stop_reason="stop"), lambda: 333)
    assert STATE.context_tokens == 333
    track_state(ev.TurnEnd(turn=2, stop_reason="stop"), lambda: 0)
    assert STATE.context_tokens == 333                 # 0＝不知道，不蓋掉
    track_state(ev.TextDelta(text="x"), lambda: 444)
    assert STATE.context_tokens == 333                 # 其他事件不重抄
