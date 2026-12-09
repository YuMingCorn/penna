"""同一個呼叫一再被模式或規則拒絕時，不能空轉到輪數上限（2026-12-10 審查發現 13）。

使用者拒絕過的呼叫已經有 [denied_repeat]（test_denied_call_repeat.py）。dontAsk、plan 的模式拒絕與 deny 規則
沒有人可問，小模型會原樣再送同一個呼叫；CallBreaker 數它們，數到 repeat_failure_limit 就停下這一次請求。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.executor import CallBreaker
from penna.runtime.loop import query
from tests.agent_factory import make_agent
from tests.fake import FakeModel, call, text

MAKE = {"command": "make"}


def _results(events: list[ev.Event]) -> list[ev.ToolResult]:
    return [e for e in events if isinstance(e, ev.ToolResult)]


async def _run(agent, prompt: str = "go") -> list[ev.Event]:
    return [e async for e in query(prompt, agent)]


@pytest.mark.asyncio
async def test_repeating_one_denied_call_stops_the_run_at_the_failure_limit(tmp_path: Path):
    model = FakeModel(*[call("Bash", MAKE, f"c{i}") for i in range(10)], text("不會走到這裡"))
    agent = make_agent(tmp_path, model, mode="dontAsk", session=Session.create(tmp_path))
    events = await _run(agent)
    results = _results(events)
    assert len(results) == agent.config.repeat_failure_limit == 3
    assert all(r.is_error for r in results)
    assert "[denied_repeat]" not in results[0].content and "[denied_repeat]" not in results[1].content
    assert "[denied_repeat] tool=Bash" in results[2].content and "denied 3 times" in results[2].content
    assert isinstance(events[-1], ev.Done) and events[-1].stop_reason == "error"
    assert any(isinstance(e, ev.Notice) and "Bash" in e.text and "3" in e.text for e in events)


@pytest.mark.asyncio
async def test_a_deny_rule_repeat_is_counted_the_same_way(tmp_path: Path):
    from penna.permission.engine import PermissionEngine

    model = FakeModel(*[call("Bash", {"command": "git push origin main"}, f"c{i}") for i in range(6)], text("x"))
    agent = make_agent(tmp_path, model, permissions=PermissionEngine.from_strings((), (), ["Bash(git push:*)"]),
                       session=Session.create(tmp_path))
    results = _results(await _run(agent))
    assert len(results) == 3 and "[denied_repeat]" in results[2].content


@pytest.mark.asyncio
async def test_changed_arguments_are_a_different_call(tmp_path: Path):
    model = FakeModel(call("Bash", MAKE, "a"), call("Bash", {"command": "make all"}, "b"), call("Bash", MAKE, "c"),
                      call("Bash", {"command": "make test"}, "d"), text("好，改成報告"))
    agent = make_agent(tmp_path, model, mode="dontAsk", session=Session.create(tmp_path))
    events = await _run(agent)
    assert len(_results(events)) == 4
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_changing_the_mode_lets_the_same_call_run_again(tmp_path: Path):
    mkdir = {"command": "mkdir out"}
    model = FakeModel(call("Bash", mkdir, "a"), call("Bash", mkdir, "b"), call("Bash", mkdir, "c"), text("done"))
    agent = make_agent(tmp_path, model, mode="dontAsk", session=Session.create(tmp_path))
    seen: list[ev.Event] = []
    async for e in query("go", agent):
        seen.append(e)
        if isinstance(e, ev.ToolResult) and e.tool_call_id == "b":
            agent.reconfigure(mode="bypassPermissions")      # 使用者切了模式：同一個呼叫換一個判定
    results = _results(seen)
    assert [r.tool_call_id for r in results] == ["a", "b", "c"]
    assert results[0].is_error and results[1].is_error and "[denied_repeat]" not in results[2].content
    assert seen[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_denied_calls_between_successful_changes_are_progress_not_a_loop(tmp_path: Path):
    """無人值守的寫程式：改檔（允許）、跑測試（被拒）、再改檔、再跑測試……不能因為第三次被拒就把整個請求停掉。"""
    from penna.permission.engine import PermissionEngine

    def write(n: int, id_: str):
        return call("Write", {"file_path": f"f{n}.txt", "content": str(n)}, id_)

    test = {"command": "npm test"}
    model = FakeModel(call("Bash", test, "t1"), write(1, "w1"), call("Bash", test, "t2"), write(2, "w2"),
                      call("Bash", test, "t3"), text("測試不能跑，改好了就回報"))
    agent = make_agent(tmp_path, model, mode="dontAsk", session=Session.create(tmp_path),
                       permissions=PermissionEngine.from_strings(["Edit"]))
    events = await _run(agent)
    results = _results(events)
    assert [r.tool_call_id for r in results] == ["t1", "w1", "t2", "w2", "t3"]
    assert [r.is_error for r in results] == [True, False, True, False, True]
    assert not any("[denied_repeat]" in r.content for r in results)
    assert events[-1].stop_reason == "end_turn"


def test_the_breaker_counts_per_call_and_per_mode_and_forgets_on_a_new_user_message():
    breaker = CallBreaker(3)
    key = CallBreaker.key("Bash", MAKE, "")
    other = CallBreaker.key("Bash", {"command": "make all"}, "")
    assert [breaker.note_policy_denial(key, "dontAsk") for _ in range(2)] == [1, 2]
    assert breaker.note_policy_denial(other, "dontAsk") == 1
    assert breaker.note_policy_denial(key, "plan") == 1        # 換了模式從頭數
    assert breaker.note_policy_denial(key, "plan") == 2
    breaker.forget_denials()
    assert breaker.note_policy_denial(key, "plan") == 1
    breaker.record(other, False, changed_state=True)       # 成功的修改：有進展，從頭數
    assert breaker.note_policy_denial(key, "plan") == 1


def test_one_denial_never_stops_the_request_even_when_the_failure_limit_is_one():
    assert CallBreaker(1).policy_denial_stops_at() == 2
    assert CallBreaker(3).policy_denial_stops_at() == 3
