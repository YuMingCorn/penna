"""備援與斷路器（Phase 1c）：每個角色的模型都有備援（子 agent、分類器、壓縮、成員），每個節點有斷路器。
用假節點與可注入的時鐘，不連網、不睡覺。"""

from __future__ import annotations

import asyncio
import io

import httpx
import pytest
from rich.console import Console

from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.model.pool import FailoverModel, ModelNodeConfig, ModelPool, RoleRouting
from penna.runtime import events as ev
from penna.runtime.loop import query

from .fake import FakeModel, text
from .agent_factory import make_agent
from penna.config.defaults import float_constant, int_constant

BREAKER_COOLDOWN_S = float_constant("MODEL_BREAKER_COOLDOWN_S")
BREAKER_FAILURES = int_constant("MODEL_BREAKER_FAILURES")



class Http400(RuntimeError):
    status_code = 400


class Node:
    """假節點。script 的每一項是 "ok"、"empty"、"half"（先吐一個事件再斷線）或要丟的例外；用完最後一項一直重複。
    gate：給了就在第一個事件之前等它（測試並行請求與取消）。"""

    def __init__(self, name: str, *script, gate: asyncio.Event | None = None) -> None:
        self.name, self.script, self.gate, self.calls = name, list(script), gate, 0
        self.sampling_seen: list = []

    async def stream(self, messages, tools, *, sampling=None):
        self.calls += 1
        self.sampling_seen.append(sampling)
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if self.gate is not None:
            await self.gate.wait()
        if isinstance(step, BaseException):
            raise step
        if step == "empty":
            return
        yield ev.TextDelta(text=f"from {self.name}")
        if step == "half":
            raise httpx.ConnectError("dropped mid-stream")
        yield ev.Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2)


def down() -> httpx.ConnectError:
    return httpx.ConnectError("connection refused")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def pool_of(*nodes: Node, routing: RoleRouting | None = None, fallback: list[str] | None = None,
            clock: Clock | None = None, retries: int | None = None, **kw) -> ModelPool:
    """假節點組成的池。退避不真的睡，等待的秒數記在 pool.slept。retries=0：一次請求只送一次（只看斷路器的測試用）。"""
    configs = {n.name: ModelNodeConfig(n.name, f"http://{n.name}.test/v1", model=n.name) for n in nodes}
    pool = ModelPool(configs, routing or RoleRouting(lead=nodes[0].name), fallback_order=fallback or [],
                     instances={n.name: n for n in nodes}, **kw)
    if clock is not None:
        pool.clock = clock
    if retries is not None:
        pool.stream_retries = retries
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    pool.sleep = fake_sleep
    pool.slept = slept
    return pool


async def run(pool: ModelPool, model=None) -> list[ev.Event]:
    return [e async for e in pool.stream_with_fallback(model or pool.for_role("lead"), [], [], role="lead")]


def texts(events) -> list[str]:
    return [e.text for e in events if isinstance(e, ev.TextDelta)]


def notices(events) -> list[str]:
    return [e.text for e in events if isinstance(e, ev.Notice)]


async def query_events(ctx: Agent, tmp_path, prompt: str = "hi") -> list[ev.Event]:
    return [e async for e in query(prompt, ctx)]


# ---- 6：每個角色的模型都有備援 ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_subagent_fails_over_to_the_next_node_through_the_agent_loop(tmp_path):
    a, b = Node("a", down()), Node("b", "ok")
    pool = pool_of(a, b, routing=RoleRouting(lead="b", subagent="a"), fallback=["b"])
    lead = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False)
    child = lead.spawn_child("child", model=pool.for_role("subagent"))
    events = await query_events(child, tmp_path)
    assert any("自動切換至備援節點 b" in n for n in notices(events))
    assert "from b" in "".join(texts(events)) and a.calls == 1 and b.calls == 1


@pytest.mark.asyncio
async def test_the_compaction_role_fails_over_and_its_notice_goes_to_the_late_queue():
    from penna.context.compact import summarize

    a, b = Node("a", down()), Node("b", "ok")
    pool = pool_of(a, b, routing=RoleRouting(lead="b", compact="a"), fallback=["b"])
    got = await summarize(pool.failover(pool.for_role("compact"), role="compact"), "sys", [{"role": "user", "content": "x"}])
    assert got == "from b"                                       # 備援節點回的字，通知不混進文字
    assert [n.text for n in pool.drain_notices() if "自動切換至備援節點 b" in n.text]
    assert pool.drain_notices() == []                            # 取走就沒了


@pytest.mark.asyncio
async def test_the_classifier_role_fails_over_too():
    from penna.model.classifier import PermissionClassifier
    from penna.tools.base import Tool, ToolOutput, obj

    async def tool_run(args, tctx):
        return ToolOutput("")

    a, b = Node("a", down()), Node("b", "ok")

    async def verdict(messages, tools, *, sampling=None):
        yield ev.TextDelta(text="ALLOW looks fine")
    b.stream = verdict                                           # 備援節點回判定
    pool = pool_of(a, b, routing=RoleRouting(lead="b", classifier="a"), fallback=["b"])
    classifier = PermissionClassifier(pool.for_role("classifier"), pool=pool)
    tool = Tool(name="Read", description="read", parameters=obj({}), run=tool_run, read_only=True)
    assert (await classifier.classify(tool, {"file_path": "a"}, []))[0] == "allow"
    assert a.calls == 1 and any("自動切換至備援節點 b" in n.text for n in pool.drain_notices())


@pytest.mark.asyncio
async def test_the_late_queue_is_sent_at_the_start_of_the_next_turn(tmp_path):
    pool = ModelPool.single(FakeModel(text("ok")))
    pool.post_notice(ev.Notice(text="late one"))
    ctx = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False)
    events = await query_events(ctx, tmp_path)
    assert notices(events) == ["late one"] and pool.late_notices == []
    first_notice = next(i for i, e in enumerate(events) if isinstance(e, ev.Notice))
    first_text = next(i for i, e in enumerate(events) if isinstance(e, ev.TextDelta))
    assert first_notice < first_text


@pytest.mark.asyncio
async def test_a_subagent_turn_leaves_the_late_queue_for_the_lead(tmp_path):
    pool = ModelPool.single(FakeModel(text("ok")))
    pool.post_notice(ev.Notice(text="for the user"))
    lead = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False)
    child = lead.spawn_child("child", model=pool.for_role("subagent"))
    assert notices(await query_events(child, tmp_path)) == [] and len(pool.late_notices) == 1
    assert notices(await query_events(lead, tmp_path)) == ["for the user"]


@pytest.mark.asyncio
async def test_a_stream_cut_after_output_restarts_on_the_next_node_and_only_failover_errors_retry():
    a, b = Node("a", "half"), Node("b", "ok")
    pool = pool_of(a, b, fallback=["b"])
    got = await run(pool)
    restarts = [e for e in got if isinstance(e, ev.StreamRestart)]
    assert texts(got) == ["from a", "from b"] and b.calls == 1              # 中途斷線：作廢重送，由備援節點接手
    assert [(r.attempt, r.node) for r in restarts] == [(1, "b")] and pool.slept == [0.5]
    assert got.index(restarts[0]) < [i for i, e in enumerate(got) if isinstance(e, ev.TextDelta)][1]

    c, d = Node("c", Http400("bad request")), Node("d", "ok")
    pool2 = pool_of(c, d, fallback=["d"])
    with pytest.raises(Http400):
        await run(pool2)
    assert d.calls == 0                                                      # 不是連線問題：不切換


@pytest.mark.asyncio
async def test_the_order_is_the_roles_node_then_fallback_order_without_duplicates():
    a, b, c = Node("a", down()), Node("b", down()), Node("c", "ok")
    pool = pool_of(a, b, c, routing=RoleRouting(lead="c", subagent="b"), fallback=["a", "b", "c", "a"])
    events = await run(pool, pool.for_role("subagent"))
    assert texts(events) == ["from c"] and (b.calls, a.calls, c.calls) == (1, 1, 1)
    assert [n for n in notices(events) if "自動切換" in n] == ["節點 b 連線異常，自動切換至備援節點 a",
                                                                "節點 a 連線異常，自動切換至備援節點 c"]


@pytest.mark.asyncio
async def test_a_model_outside_the_node_table_streams_directly_without_fallback():
    a, b = Node("a", "ok"), Node("b", "ok")
    pool = pool_of(a, b, fallback=["b"])
    stranger = Node("stranger", down())
    assert pool.failover(stranger, role="classifier") is stranger and pool.node_of(stranger) is None
    with pytest.raises(httpx.ConnectError):
        await run(pool, stranger)
    assert isinstance(pool.failover(pool.for_role("lead"), role="lead"), FailoverModel)


@pytest.mark.asyncio
async def test_the_role_sampling_override_follows_the_request_to_the_fallback_node():
    from penna.model.sampling import Sampling

    a, b = Node("a", down()), Node("b", "ok")
    pool = pool_of(a, b, fallback=["b"], role_sampling={"lead": Sampling(top_p=0.5)})
    await run(pool)
    assert a.sampling_seen[0] == b.sampling_seen[0] == Sampling(top_p=0.5)


# ---- 7：每個節點的斷路器 ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_two_consecutive_failover_errors_open_the_circuit_and_an_open_node_is_skipped_for_60_seconds():
    clock, a, b = Clock(), Node("a", down()), Node("b", "ok")
    pool = pool_of(a, b, fallback=["b"], clock=clock)
    first = await run(pool)
    assert pool.breaker("a").state() == "closed" and not any("暫停" in n for n in notices(first))
    second = await run(pool)
    assert pool.breaker("a").state() == "open"
    assert any(f"節點 a 連續 {BREAKER_FAILURES} 次連線失敗，暫停使用 60 秒" in n for n in notices(second))
    third = await run(pool)
    assert a.calls == 2 and texts(third) == ["from b"]                       # 暫停中：不再試 a
    assert not any("自動切換" in n for n in notices(third))
    clock.now += BREAKER_COOLDOWN_S - 1
    await run(pool)
    assert a.calls == 2                                                      # 冷卻還沒過
    assert pool.circuit_label("a").startswith("暫停") and pool.circuit_label("b") == "正常"


@pytest.mark.asyncio
async def test_after_the_cooldown_one_trial_is_allowed_and_a_failed_trial_reopens_the_circuit():
    clock, a, b = Clock(), Node("a", down()), Node("b", "ok")
    pool = pool_of(a, b, fallback=["b"], clock=clock)
    await run(pool), await run(pool)
    clock.now += BREAKER_COOLDOWN_S
    assert pool.breaker("a").state() == "half-open" and pool.circuit_label("a") == "試探中"
    events = await run(pool)
    assert a.calls == 3 and texts(events) == ["from b"]                      # 試探 a 失敗，這次照樣備援
    assert pool.breaker("a").state() == "open"
    assert not any("連續" in n for n in notices(events))                     # 重新開啟不再報一次
    clock.now += BREAKER_COOLDOWN_S - 1
    await run(pool)
    assert a.calls == 3                                                      # 冷卻從試探失敗那刻重算
    clock.now += 1
    await run(pool)
    assert a.calls == 4


@pytest.mark.asyncio
async def test_a_successful_trial_closes_the_circuit_and_says_so():
    clock, a, b = Clock(), Node("a", down(), down(), "ok"), Node("b", "ok")
    pool = pool_of(a, b, fallback=["b"], clock=clock)
    await run(pool), await run(pool)
    clock.now += BREAKER_COOLDOWN_S
    events = await run(pool)
    assert texts(events) == ["from a"] and "節點 a 已恢復，繼續使用" in notices(events)
    assert pool.breaker("a").state() == "closed" and pool.circuit_label("a") == "正常"
    again = await run(pool)
    assert texts(again) == ["from a"] and notices(again) == []


@pytest.mark.asyncio
async def test_the_only_node_is_still_tried_while_its_circuit_is_open():
    clock, a = Clock(), Node("a", down())
    pool = pool_of(a, clock=clock, retries=0)                                           # 沒有備援，單一節點
    for _ in range(3):
        with pytest.raises(httpx.ConnectError):
            await run(pool)
    assert a.calls == 3 and pool.breaker("a").state() == "open"              # 斷路了還是照試，不是沒試就失敗


@pytest.mark.asyncio
async def test_when_every_node_is_open_they_are_all_tried_in_order():
    clock, a, b = Clock(), Node("a", down()), Node("b", down())
    pool = pool_of(a, b, fallback=["b"], clock=clock, retries=0)
    for _ in range(2):
        with pytest.raises(httpx.ConnectError):
            await run(pool)
    assert pool.breaker("a").state() == pool.breaker("b").state() == "open"
    before = (a.calls, b.calls)
    with pytest.raises(httpx.ConnectError):
        await run(pool)
    assert (a.calls, b.calls) == (before[0] + 1, before[1] + 1)


@pytest.mark.asyncio
async def test_a_success_in_between_resets_the_count_and_non_failover_errors_do_not_count():
    clock = Clock()
    a, b = Node("a", down(), "ok", down(), Http400("bad"), down()), Node("b", "ok")
    pool = pool_of(a, b, fallback=["b"], clock=clock)
    await run(pool)                                  # 失敗 1
    await run(pool)                                  # 成功：歸零
    await run(pool)                                  # 失敗 1
    with pytest.raises(Http400):
        await run(pool)                              # 不是連線問題：不算
    assert pool.breaker("a").state() == "closed"
    await run(pool)                                  # 失敗 2（連續）→ 斷路
    assert pool.breaker("a").state() == "open"


@pytest.mark.asyncio
async def test_only_one_trial_runs_at_a_time_and_a_cancelled_trial_gives_its_slot_back():
    clock, gate = Clock(), asyncio.Event()
    a, b = Node("a", down(), down(), "ok"), Node("b", "ok")
    pool = pool_of(a, b, fallback=["b"], clock=clock)
    await run(pool), await run(pool)
    clock.now += BREAKER_COOLDOWN_S
    a.gate = gate                                                            # 試探請求會卡在 gate
    trial = asyncio.create_task(run(pool))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert pool.breaker("a").trial_in_flight is True
    other = await run(pool)                                                  # 另一個請求：試探名額被佔了，直接用備援
    assert texts(other) == ["from b"] and a.calls == 3
    trial.cancel()
    with pytest.raises(asyncio.CancelledError):
        await trial
    assert pool.breaker("a").trial_in_flight is False and pool.breaker("a").state() == "half-open"
    a.gate = None
    events = await run(pool)                                                 # 名額還回來了：下一個請求可以試探
    assert texts(events) == ["from a"] and pool.breaker("a").state() == "closed"


@pytest.mark.asyncio
async def test_an_error_after_output_counts_and_releases_the_trial():
    clock, a, b = Clock(), Node("a", down(), down(), "half"), Node("b", "ok")
    pool = pool_of(a, b, fallback=["b"], clock=clock, retries=0)
    await run(pool), await run(pool)
    clock.now += BREAKER_COOLDOWN_S
    with pytest.raises(httpx.ConnectError):
        await run(pool)
    assert pool.breaker("a").trial_in_flight is False and pool.breaker("a").state() == "open"   # 試探中途斷線：重新斷路


@pytest.mark.asyncio
async def test_streams_that_die_after_output_are_consecutive_failures_too():
    a = Node("a", "half")                            # 每次都先吐一個事件再斷線：不能切換，但節點明顯有問題
    pool = pool_of(a, clock=Clock())
    for _ in range(BREAKER_FAILURES):
        with pytest.raises(httpx.ConnectError):
            await run(pool)
    assert pool.breaker("a").state() == "open"


@pytest.mark.asyncio
async def test_the_agent_loop_reads_each_stream_to_its_end_so_success_resets_the_count_and_closes_a_trial(tmp_path):
    """真實的消費者（query）不能提早離開串流，否則「乾淨結束才算成功」永遠記不到：失敗、成功、失敗要留在關閉狀態，
    暫停後的試探成功要關閉斷路器並在這一輪的事件裡說「已恢復」。"""
    clock = Clock()
    a = Node("a", down(), "ok", down(), down(), "ok")
    pool = pool_of(a, clock=clock, retries=0)   # 只看斷路器：一次請求只送一次
    ctx = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False)
    for _ in range(3):                                   # 失敗、成功、失敗：中間的成功把連續失敗歸零
        await query_events(ctx, tmp_path)
    assert pool.breaker("a").state() == "closed"
    await query_events(ctx, tmp_path)                    # 第二次連續失敗：斷路
    assert pool.breaker("a").state() == "open"
    clock.now += BREAKER_COOLDOWN_S
    events = await query_events(ctx, tmp_path)           # 試探成功
    assert pool.breaker("a").state() == "closed" and "節點 a 已恢復，繼續使用" in notices(events)


@pytest.mark.asyncio
async def test_a_single_node_pool_is_tracked_and_reports_the_circuit_through_the_agent_loop(tmp_path):
    pool = pool_of(Node("a", down()), clock=Clock(), retries=0)   # 只看斷路器：一次請求只送一次
    ctx = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False)
    first, second = await query_events(ctx, tmp_path), await query_events(ctx, tmp_path)
    assert not any("暫停" in n for n in notices(first))
    assert any("暫停使用 60 秒" in n for n in notices(second))               # 單一節點也追蹤，並通知使用者
    assert any(isinstance(e, ev.Error) for e in second)


@pytest.mark.asyncio
async def test_the_model_listing_shows_each_nodes_circuit_state(tmp_path):
    from penna.cli.commands import App, dispatch
    from penna.cli.render import Renderer
    from penna.context.config import Config
    from penna.permission.engine import PermissionEngine

    main, side = "http://main.test/v1", "http://side.test/v1"
    pool = ModelPool({"main": ModelNodeConfig("main", main, model="m"), "side": ModelNodeConfig("side", side, model="s")},
                     RoleRouting(lead="main"))
    clock = Clock()
    pool.clock = clock
    pool.breaker("side").failure(), pool.breaker("side").failure()
    ctx = make_agent(tmp_path, pool.for_role("lead"), mode="default", model_pool=pool, memory_select=False, session=Session.create(tmp_path, persist=False))
    console = Console(force_terminal=False, width=240, file=io.StringIO())
    cfg = Config.from_env()
    cfg.workdir = tmp_path
    app = App(console=console, agent=ctx, renderer=Renderer(console), cfg=cfg)
    await dispatch("/model", app)
    listing = console.file.getvalue()
    assert "狀態" in listing and "正常" in listing and "暫停（60 秒後試探）" in listing
    console.file.seek(0), console.file.truncate()
    clock.now += BREAKER_COOLDOWN_S
    await dispatch("/model", app)
    assert "試探中" in console.file.getvalue()


def test_the_pool_uses_the_real_monotonic_clock_by_default():
    import time

    pool = ModelPool({"a": ModelNodeConfig("a", "http://a.test/v1")})
    assert pool.clock is time.monotonic
    assert isinstance(pool.models["a"], OpenAIModel)
