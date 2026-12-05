"""每一種請求結束狀態（Terminal）的契約：Done、對話存檔尾端與 trace 結尾三者一致。

每個案例用假模型觸發一種停止原因，然後檢查：
  1. 最後送出的事件（中斷時是存檔裡最後一筆事件）是 Done，stop_reason 與 terminal 變體一致；
  2. 對話存檔重新載入後的尾端訊息符合該停止原因，而且沒有沒回答的工具呼叫；
  3. trace 的 events.jsonl 最後一筆是同一個 Done。

重構迴圈時，這個表先失敗。建立 agent 與設定停止條件的寫法集中在最上面幾個函式，API 改了只改那裡。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Callable

import pytest

from penna.context.session import Session
from penna.runtime import events as ev
from penna.tools.base import Tool, obj

from .agent_factory import add_hook, make_agent, run_query
from .fake import FakeModel, call, text

STARTED = "slow tool started"


def _slow_tool(started: asyncio.Event) -> Tool:
    async def run(args: dict, tctx: Any) -> str:
        started.set()
        await asyncio.sleep(3600)
        return "never"
    return Tool("Slow", "never finishes", obj({}), run, read_only=True)


class _BoomModel:
    name = "boom"

    async def stream(self, messages: list[dict], tools: list[dict]):
        raise RuntimeError("boom")
        yield  # pragma: no cover  讓這個函式成為 async generator


def _events_file(workdir: Path) -> Path:
    files = sorted((workdir / ".agent" / "traces").glob("*/events.jsonl"))
    assert len(files) == 1, files
    return files[0]


def _trace_records(workdir: Path) -> list[dict]:
    return [json.loads(line) for line in _events_file(workdir).read_text(encoding="utf-8").splitlines() if line.strip()]


def _session_records(session: Session) -> list[dict]:
    return [json.loads(line) for line in Path(session.path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _dangling_tool_calls(messages: list[dict]) -> list[str]:
    answered = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
    return [tc["id"] for m in messages if m.get("role") == "assistant"
            for tc in m.get("tool_calls") or [] if tc["id"] not in answered]


# ---- 每個案例：怎麼觸發，以及尾端訊息長什麼樣子 ---------------------------------------

def _completed(tmp: Path):
    return make_agent(tmp, FakeModel(text("done"))), None


def _max_turns(tmp: Path):
    return make_agent(tmp, FakeModel(call("Glob", {"pattern": "*"}), text("never")), max_turns=1), None


def _token_budget(tmp: Path):
    usage = [ev.Usage(prompt_tokens=40, completion_tokens=5, total_tokens=45)]
    return make_agent(tmp, FakeModel(usage + call("Glob", {"pattern": "*"}), text("never")), token_budget=10), None


def _hook_stop(tmp: Path):
    agent = make_agent(tmp, FakeModel(call("Glob", {"pattern": "*"}), text("never")))
    add_hook(agent, "after_tool", {"continue": False, "stopReason": "enough"})
    return agent, None


def _stop_blocked(tmp: Path):
    agent = make_agent(tmp, FakeModel(*[text(f"r{i}") for i in range(10)]))
    add_hook(agent, "on_stop", {"decision": "block", "reason": "again"})
    return agent, None


def _blocked(tmp: Path):
    agent = make_agent(tmp, FakeModel())
    add_hook(agent, "user_prompt_submit", {"decision": "block", "reason": "no"})
    return agent, None


def _error(tmp: Path):
    return make_agent(tmp, _BoomModel()), None


def _interrupted(tmp: Path):
    started = asyncio.Event()
    agent = make_agent(tmp, FakeModel(call("Slow", {}), text("never")), tools=[_slow_tool(started)])
    return agent, started


Tail = Callable[[list[dict]], bool]

CASES: dict[str, tuple[Callable[[Path], tuple[Any, asyncio.Event | None]], type, Tail]] = {
    "end_turn": (_completed, ev.TerminalCompleted,
                 lambda ms: ms[-1]["role"] == "assistant" and ms[-1]["content"] == "done" and not ms[-1].get("tool_calls")),
    "max_turns": (_max_turns, ev.TerminalMaxTurns,
                  lambda ms: ms[-1]["role"] == "tool" and ms[-1]["tool_call_id"] == "c1"),
    "token_budget": (_token_budget, ev.TerminalTokenBudget,
                     lambda ms: ms[-1]["role"] == "tool" and ms[-1]["tool_call_id"] == "c1"),
    "hook_stop": (_hook_stop, ev.TerminalHookStop,
                  lambda ms: ms[-1]["role"] == "tool" and ms[-1]["tool_call_id"] == "c1"),
    "stop_blocked": (_stop_blocked, ev.TerminalStopBlocked,
                     lambda ms: ms[-1]["role"] == "assistant" and ms[-1]["content"] == "r3"),
    "blocked": (_blocked, ev.TerminalBlocked, lambda ms: ms == []),
    "error": (_error, ev.TerminalError,
              lambda ms: ms[-1]["role"] == "user" and "x" in ms[-1]["content"]),
    "interrupted": (_interrupted, ev.TerminalInterrupted,
                    lambda ms: len(ms) >= 2 and ms[-2]["role"] == "tool" and ms[-2]["tool_call_id"] == "c1"
                    and ms[-1]["role"] == "assistant" and "Interrupted" in ms[-1]["content"]),
}


def test_every_terminal_variant_has_a_case():
    variants = {t.__name__ for t in ev.Terminal.__args__}
    covered = {cls.__name__ for _, cls, _ in CASES.values()}
    assert covered == variants, f"沒有案例的 Terminal 變體：{variants - covered}"


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", list(CASES))
async def test_terminal_contract(tmp_path, stop_reason):
    build, terminal_cls, tail_ok = CASES[stop_reason]
    agent, started = build(tmp_path)
    session = Session.create(tmp_path)

    if started is None:
        events = [e async for e in run_query("x", agent, session)]
        done = events[-1]
    else:   # 中斷：工具開始後取消請求；Done 只寫進存檔與 trace（產生器已被取消，送不出去）
        task = asyncio.ensure_future(_drain(run_query("x", agent, session)))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        done_records = [r["event"] for r in _session_records(session)
                        if r["kind"] == "event" and r["event"]["type"] == "done"]
        done = ev.Done(final_text=done_records[-1]["final_text"], stop_reason=done_records[-1]["stop_reason"],
                       turns=done_records[-1]["turns"])

    assert isinstance(done, ev.Done)
    assert done.stop_reason == stop_reason
    assert isinstance(done.terminal, terminal_cls)
    assert done.terminal.stop_reason == stop_reason

    last_event = [r for r in _session_records(session) if r["kind"] == "event"][-1]["event"]
    assert last_event["type"] == "done" and last_event["stop_reason"] == stop_reason

    reloaded = Session.load(tmp_path, session.id).messages
    assert tail_ok(reloaded), reloaded[-3:]
    assert _dangling_tool_calls(reloaded) == []

    trace_end = _trace_records(tmp_path)[-1]
    assert trace_end["type"] == "done" and trace_end["stop_reason"] == stop_reason and trace_end["agent"] == "lead"


async def _drain(gen) -> None:
    async for _ in gen:
        pass
