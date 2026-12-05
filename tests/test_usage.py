"""token 帳本（UsageTracker）測試：request() 的耗時、reset() 的清理，
以及端到端（FakeModel 跑一次 query）驗證 TurnEnd／Done 的 token 與 duration_s。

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


def test_reset_clears_the_ledger():
    """reset() 要把帳本清乾淨，否則 /usage 會顯示上一段對話的用量。"""
    u = UsageTracker()
    u.call(10, 5)
    u.request({"prompt_tokens": 10}, 1, "end_turn", duration_s=1.0)
    u.compaction()
    u.reset()
    assert u.last_request == {}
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
