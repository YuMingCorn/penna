"""中途指示（steering）：使用者在模型還在跑時打的字，在下一輪開始時注入。

注入走的是跟背景工作通知、團隊信箱同一個槽位（上一輪 tool results 之後、這一輪請求之前），
所以這裡用假模型驗證送給模型的訊息順序，不碰真實終端機。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from rich.console import Console

from penna.runtime import events as ev
from penna.cli.app import InputRouter
from penna.runtime.loop import query
from penna.context.session import Session

from .fake import FakeModel, call, text
from .agent_factory import make_agent, scoped_engine


def make(tmp_path: Path, model: FakeModel, steer=None):
    perms = scoped_engine(tmp_path, "bypass", (), (), ())
    ctx = make_agent(tmp_path, model, mode="bypass", permissions=perms, steer=steer, session=Session.create(tmp_path))
    return ctx, ctx.scope.session


def once(lines: list[str]):
    """回傳一個只給一次內容的 steer callable（之後都回空）。"""
    state = {"n": 0}

    def f() -> list[str]:
        if state["n"]:
            return []
        state["n"] = 1
        return list(lines)
    return f


def users(messages: list[dict]) -> list[str]:
    return [m["content"] for m in messages if m["role"] == "user"]


async def collect(gen) -> list[ev.Event]:
    return [e async for e in gen]


@pytest.mark.asyncio
async def test_steering_injected_after_tool_results(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.txt"}, id_="t1"), text("done"))
    ctx, s = make(tmp_path, model, steer=once(["改用 tab 縮排"]))
    events = await collect(query("幫我改這個檔", ctx))

    # 送出去的第二個請求：tool result 之後、下一輪之前，多了一則帶 <user-steering> 的 user 訊息
    second = model.requests[1]
    assert [m["role"] for m in second][-3:] == ["assistant", "tool", "user"]
    assert "<user-steering>" in second[-1]["content"]
    assert "改用 tab 縮排" in second[-1]["content"]
    # 第一個請求（第 0 輪）不含注入：那時候使用者的話就是 prompt 本身
    assert not any("<user-steering>" in c for c in users(model.requests[0]))

    inj = [e for e in events if isinstance(e, ev.SteeringInjected)]
    assert len(inj) == 1 and inj[0].turn == 1 and inj[0].text == "改用 tab 縮排"
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_multiple_lines_merge_into_one_user_message(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.txt"}, id_="t1"), text("done"))
    ctx, s = make(tmp_path, model, steer=once(["先跑測試", "不要動 README", "  "]))
    await collect(query("go", ctx))
    injected = model.requests[1][-1]["content"]
    assert injected.count("<user-steering>") == 1
    assert "先跑測試\n不要動 README" in injected


@pytest.mark.asyncio
async def test_injection_sits_before_the_next_model_call(tmp_path):
    """注入點在上一輪 tool results 之後、這一輪請求之前：
    位置錯了會插進 tool_use 與 tool_result 中間，`session.repair()` 的前提就破了。"""
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.txt"}, id_="t1"), text("done"))
    ctx, s = make(tmp_path, model, steer=once(["改用 tab"]))
    await collect(query("go", ctx))
    assert [m["role"] for m in s.messages] == ["user", "assistant", "tool", "user", "assistant"]
    assert s.messages[3]["content"].startswith("<user-steering>")


@pytest.mark.asyncio
async def test_no_steer_means_no_injection(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.txt"}, id_="t1"), text("done"))
    ctx, s = make(tmp_path, model)          # 沒掛 steer（-p、非互動都是這樣）
    events = await collect(query("go", ctx))
    assert not any("<user-steering>" in c for r in model.requests for c in users(r))
    assert not [e for e in events if isinstance(e, ev.SteeringInjected)]


@pytest.mark.asyncio
async def test_steer_failure_does_not_break_request(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")

    def boom() -> list[str]:
        raise RuntimeError("輸入層壞了")

    model = FakeModel(call("Read", {"file_path": "a.txt"}, id_="t1"), text("done"))
    ctx, s = make(tmp_path, model, steer=boom)
    events = await collect(query("go", ctx))
    assert events[-1].stop_reason == "end_turn"
    assert not [e for e in events if isinstance(e, ev.SteeringInjected)]


# ---- CLI 的佇列抽取（drain_steer）---------------------------------------

def test_drain_steer_keeps_eof_marker():
    r = InputRouter(Console(quiet=True))
    r._deliver("先跑測試")
    r.prompts.put_nowait(None)          # Ctrl-D
    assert r.drain_steer() == ["先跑測試"]
    assert r.prompts.qsize() == 1 and r.prompts.get_nowait() is None   # EOF 記號不能被吞掉


def test_drain_steer_holds_slash_commands():
    r = InputRouter(Console(quiet=True))
    for line in ("/usage", "繼續", "", "  /exit  "):
        r._deliver(line)
    assert r.drain_steer() == ["繼續"]          # 斜線指令不注入模型
    assert r.take_held() == ["/usage", "/exit"]
    assert r.take_held() == []                  # 取完就空


def test_drain_steer_is_non_blocking():
    assert InputRouter(Console(quiet=True)).drain_steer() == []


def test_drain_pending_on_interrupt_clears_prompts_and_held_in_submission_order_keeping_eof():
    r = InputRouter(Console(quiet=True))
    r._deliver("/early")
    r._deliver("msg1")
    # /early 進 _held，msg1 被取出後又 return_steers
    steers = r.drain_steer()
    assert steers == ["msg1"]
    r._deliver("!git diff")
    r.prompts.put_nowait(None)  # EOF
    r.return_steers(steers)

    drained = r.drain_pending_on_interrupt()
    assert drained == ["/early", "msg1", "!git diff"]
    assert r.waiting() == ([], [])
    assert r.take_held() == []
    assert r.prompts.qsize() == 1 and r.prompts.get_nowait() is None

