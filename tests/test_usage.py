"""token 帳本（UsageTracker）測試：每輪的 turn() 記錄、request() 的耗時、reset() 的清理，
以及端到端（FakeModel 跑一次 query）驗證 last_turn／TurnEnd／Done 的 token 與 duration_s。

帳本本身是純資料，不需要模型；端到端那幾條用 tests/fake.py 的腳本化假模型，
不連任何真實服務。
"""

from __future__ import annotations

import pytest

from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.context.session import Session
from penna.runtime.usage import UsageTracker

from .fake import FakeModel, call, text
from .agent_factory import make_agent, scoped_engine

# 這個檔混了純同步（帳本本體）與端到端（query()）兩類測試，
# 所以不用 pytestmark 全標 asyncio，只在 async 測試上標。


# ---- 帳本本體 -----------------------------------------------------------

def test_turn_records_the_latest_turn():
    """turn() 寫 last_turn：turn 欄是 0-based（= turns - 1），其餘照傳進來的值。"""
    u = UsageTracker()
    u.turn({"prompt_tokens": 1200, "completion_tokens": 300}, turns=3, tool_calls=2,
           duration_s=3.4, stop_reason="tool_use")
    assert u.last_turn == {
        "agent": "lead",
        "turn": 2,
        "prompt_tokens": 1200,
        "completion_tokens": 300,
        "tool_calls": 2,
        "duration_s": 3.4,
        "stop_reason": "tool_use",
    }


def test_turn_keeps_only_the_last_round():
    """多輪呼叫只留最後一輪（渲染每輪都覆寫同一個欄位）。"""
    u = UsageTracker()
    u.turn({"prompt_tokens": 10, "completion_tokens": 1}, turns=1, tool_calls=0,
           duration_s=0.1, stop_reason="tool_use")
    u.turn({"prompt_tokens": 20, "completion_tokens": 2}, turns=2, tool_calls=5,
           duration_s=0.2, stop_reason="end_turn")
    u.child("sub1").turn({"prompt_tokens": 30, "completion_tokens": 3}, turns=1, tool_calls=0,
                         duration_s=0.3, stop_reason="end_turn")
    assert u.last_turn["agent"] == "lead" and u.last_turn["turn"] == 1               # 每個 agent 自己的最後一輪
    assert u.last_turn["prompt_tokens"] == 20 and u.last_turn["stop_reason"] == "end_turn"
    assert u.child("sub1").last_turn["agent"] == "sub1" and u.child("sub1").last_turn["prompt_tokens"] == 30


def test_turn_missing_usage_keys_become_zero():
    """伺服器沒回報 usage 時該輪 token 為 0（渲染會省略 token 那段）。"""
    u = UsageTracker()
    u.turn({}, turns=1, tool_calls=0, duration_s=0.5, stop_reason="end_turn")
    assert u.last_turn["prompt_tokens"] == 0 and u.last_turn["completion_tokens"] == 0
    assert u.last_turn["duration_s"] == 0.5


def test_turn_does_not_accumulate_into_totals():
    """turn() 只記「最近一輪」，不累計：累計由 call()／tools()／request() 負責，
    否則 /usage 的總量會把同一批 token 算兩次。"""
    u = UsageTracker()
    u.call(1200, 300)
    u.turn({"prompt_tokens": 1200, "completion_tokens": 300}, turns=1, tool_calls=1,
           duration_s=1.0, stop_reason="tool_use")
    t = u.totals()
    assert t["prompt_tokens"] == 1200 and t["completion_tokens"] == 300
    assert t["turns"] == 0 and t["tool_calls"] == 0


def test_request_keeps_duration_s():
    u = UsageTracker()
    u.request({"prompt_tokens": 100, "completion_tokens": 20, "last_prompt_tokens": 100},
              2, "end_turn", duration_s=4.25)
    assert u.last_request["duration_s"] == 4.25
    assert u.last_request["stop_reason"] == "end_turn" and u.last_request["turns"] == 2


def test_request_duration_s_defaults_to_zero():
    """不傳 duration_s 時為 0.0（舊呼叫端不給耗時也能用）。"""
    u = UsageTracker()
    u.request({"prompt_tokens": 1}, 1, "end_turn")
    assert u.last_request["duration_s"] == 0.0


def test_reset_clears_last_turn_too():
    """reset() 要連 last_turn 一起清掉：那是新增欄位，漏清會讓 /usage 顯示上一段對話的輪次。"""
    u = UsageTracker()
    u.call(10, 5)
    u.request({"prompt_tokens": 10}, 1, "end_turn", duration_s=1.0)
    u.turn({"prompt_tokens": 10, "completion_tokens": 5}, turns=1, tool_calls=0,
           duration_s=1.0, stop_reason="end_turn")
    u.compaction()
    u.reset()
    assert u.last_turn == {} and u.last_request == {}
    assert u.children == {} and u.last_prompt_tokens == 0 and u.compactions == 0
    assert u.totals()["total_tokens"] == 0


# ---- 端到端：query() 每輪寫帳本 ----------------------------------------

def make(tmp_path, model: FakeModel):
    perms = scoped_engine(tmp_path, "default")
    ctx = make_agent(tmp_path, model, mode="default", permissions=perms, session=Session.create(tmp_path, persist=False))
    return ctx, ctx.scope.session


async def collect(gen) -> list[ev.Event]:
    return [e async for e in gen]


@pytest.mark.asyncio
async def test_query_records_last_turn_of_the_request(tmp_path):
    """跑完一次 query()：last_turn 是最後一輪（0-based），stop_reason 是 end_turn。"""
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.txt"}, id_="t1"), text("內容是 hello"))
    ctx, s = make(tmp_path, model)
    await collect(query("讀 a.txt", ctx))
    assert ctx.scope.usage.last_turn, "query() 應該為每一輪寫 last_turn"
    assert ctx.scope.usage.last_turn["agent"] == "lead"
    assert ctx.scope.usage.last_turn["turn"] == 1          # 共 2 輪 → 最後一輪 index 1
    assert ctx.scope.usage.last_turn["stop_reason"] == "end_turn"
    assert ctx.scope.usage.last_turn["tool_calls"] == 0


@pytest.mark.asyncio
async def test_query_last_turn_without_server_usage_is_zero_but_timed(tmp_path):
    """假模型不回報 usage 時 token 為 0，但耗時照記（渲染只剩耗時那段）。"""
    model = FakeModel(text("你好"))
    ctx, s = make(tmp_path, model)
    await collect(query("hi", ctx))
    t = ctx.scope.usage.last_turn
    assert t["prompt_tokens"] == 0 and t["completion_tokens"] == 0
    assert t["duration_s"] > 0


@pytest.mark.asyncio
async def test_query_turn_end_events_carry_tokens_and_duration(tmp_path):
    """事件流的 TurnEnd 帶這一輪的 token 增量與耗時（每輪 token 是增量，不是累計）。"""
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    model = FakeModel(
        [ev.Usage(prompt_tokens=100, completion_tokens=10, total_tokens=110)] +
        call("Read", {"file_path": "a.txt"}, id_="t1"),
        [ev.TextDelta(text="done"), ev.Usage(prompt_tokens=140, completion_tokens=20, total_tokens=160)],
    )
    ctx, s = make(tmp_path, model)
    events = await collect(query("讀 a.txt", ctx))
    ends = [e for e in events if isinstance(e, ev.TurnEnd)]
    assert len(ends) == 2
    assert [e.turn for e in ends] == [0, 1]
    assert ends[0].stop_reason == "tool_use" and ends[0].tool_calls == 1
    assert ends[0].prompt_tokens == 100 and ends[0].completion_tokens == 10
    assert ends[1].stop_reason == "end_turn" and ends[1].tool_calls == 0
    assert ends[1].prompt_tokens == 140 and ends[1].completion_tokens == 20   # 增量，不是 240
    for e in ends:
        assert e.duration_s > 0
    # 帳本的最後一輪與最後一個 TurnEnd 一致
    assert ctx.scope.usage.last_turn["prompt_tokens"] == 140
    assert ctx.scope.usage.last_turn["turn"] == ends[-1].turn


@pytest.mark.asyncio
async def test_query_done_and_last_request_carry_request_duration(tmp_path):
    """Done 與 last_request 都帶整次請求的耗時（結束摘要靠它印「· 3.1s」）。"""
    model = FakeModel([ev.TextDelta(text="好"),
                       ev.Usage(prompt_tokens=50, completion_tokens=5, total_tokens=55)])
    ctx, s = make(tmp_path, model)
    events = await collect(query("hi", ctx))
    done = events[-1]
    assert isinstance(done, ev.Done) and done.duration_s > 0
    assert ctx.scope.usage.last_request["duration_s"] == pytest.approx(done.duration_s, abs=1e-6)
    assert ctx.scope.usage.last_request["prompt_tokens"] == 50
