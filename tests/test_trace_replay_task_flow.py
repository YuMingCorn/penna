"""Replays of two real llm-wiki traces (2026-12-09, penna 0.0.291).

Trace A seq 1360-1580: the model edited files, ran lint and pytest with exit 0, then marked its task
completed. The harness refused the completion.
Trace C seq 1388-1400: a new request only asked a question. The model answered it, and the harness
held the answer back because a task from an earlier request was still in_progress.

In both cases the harness must let the model finish.

The WIP limit on in_progress tasks is a reminder in the TaskUpdate result, never a refusal.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.task.store import TaskStore
from penna.tools.base import Tool, ToolOutput, obj
from penna.tools.files import file_tools

from .agent_factory import make_agent
from .fake import FakeModel, call, text

LINT_AND_TESTS = ('cd /d/vscode_project/llm-wiki && uv run python -I tools/lint.py > /dev/null && echo "PASS lint exit=0"'
                  ' && uv run pytest -q --ignore=tests/test_slides.py 2>&1 | tail -1 && echo "PASS pytest exit=0"')


@pytest.fixture(autouse=True)
def _home(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path_factory.mktemp("penna-home")))


async def _bash_exit_0(args: dict[str, Any], _tctx) -> ToolOutput:
    return ToolOutput("PASS lint exit=0\n508 passed in 9.1s\nPASS pytest exit=0", is_error=False, exit_code=0)


def _agent(tmp_path: Path, model: FakeModel):
    session = Session.create(tmp_path, persist=False)
    agent = make_agent(tmp_path, model, mode="bypassPermissions", max_turns=30, session=session,
                       tools=file_tools())
    agent.scope.tools.add(Tool("Bash", "run bash", obj({"command": {"type": "string"}}, ["command"]),
                               _bash_exit_0, kind="bash"))
    store = TaskStore.for_workdir(tmp_path)
    agent.use_tasks(store, reminder_every=0)
    return agent, store


async def _run(agent, prompt: str) -> list[ev.Event]:
    return [e async for e in query(prompt, agent)]


def _done(events: list[ev.Event]) -> ev.Done:
    return [e for e in events if isinstance(e, ev.Done)][-1]


@pytest.mark.asyncio
async def test_trace_a_completing_a_task_after_edits_and_a_passing_lint_run_is_accepted(tmp_path: Path) -> None:
    overview = tmp_path / "wiki" / "overview.md"
    overview.parent.mkdir(parents=True)
    overview.write_text("old\n", encoding="utf-8")
    model = FakeModel(
        call("Write", {"file_path": str(overview), "content": "new\n"}, id_="w1"),
        call("Bash", {"command": f"sed -i 's/new/newer/' {overview.as_posix()}"}, id_="b1"),
        call("Bash", {"command": LINT_AND_TESTS}, id_="b2"),
        call("TaskUpdate", {"taskId": "1", "status": "completed",
                            "verification_evidence": "lint exit 0; 508 passed"}, id_="t1"),
        text("第 3 次 lint 的問題都修好了。"),
    )
    agent, store = _agent(tmp_path, model)
    task = store.create("修第三次 lint 所有問題")
    store.update(task.id, agent=agent.scope.name, status="in_progress")

    events = await _run(agent, "修第三次 lint 所有問題")

    update = [e for e in events if isinstance(e, ev.ToolResult) and e.name == "TaskUpdate"]
    assert update and not update[0].is_error, update[0].content if update else "TaskUpdate never ran"
    assert store.get(task.id).status == "completed"
    done = _done(events)
    assert done.stop_reason == "end_turn"
    assert done.final_text == "第 3 次 lint 的問題都修好了。"
    assert "UNVERIFIED" not in done.final_text


@pytest.mark.asyncio
async def test_trace_c_a_question_request_is_answered_even_with_an_older_task_in_progress(tmp_path: Path) -> None:
    answer = "目前的上下文：13k token，任務 #1 仍在進行中。"
    model = FakeModel(text(answer))   # one scripted turn: any extra model call is a gate retry
    agent, store = _agent(tmp_path, model)
    task = store.create("修第三次 lint：系統檢查（第 1–19 項）")
    store.update(task.id, agent=agent.scope.name, status="in_progress")

    events = await _run(agent, "你可以輸出上下文資訊嗎?")

    done = _done(events)
    assert done.final_text == answer
    assert done.stop_reason == "end_turn"
    assert len(model.requests) == 1
    assert not [e for e in events if isinstance(e, ev.Notice) and "Gate" in e.text]


@pytest.mark.asyncio
async def test_claiming_past_the_wip_limit_succeeds_with_a_one_line_reminder(tmp_path: Path) -> None:
    model = FakeModel(call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, id_="t1"),
                      call("TaskUpdate", {"taskId": "2", "status": "in_progress"}, id_="t2"),
                      text("兩項都開始了。"))
    agent, store = _agent(tmp_path, model)
    agent.reconfigure(max_concurrent_in_progress_tasks=1)
    first, second = store.create("第一項"), store.create("第二項")

    events = await _run(agent, "兩項一起做")

    results = [e for e in events if isinstance(e, ev.ToolResult) and e.name == "TaskUpdate"]
    assert [r.is_error for r in results] == [False, False]
    assert "提醒" not in results[0].content
    assert "提醒" in results[1].content and f"#{first.id}" in results[1].content
    assert store.get(first.id).status == store.get(second.id).status == "in_progress"
    assert _done(events).stop_reason == "end_turn"
