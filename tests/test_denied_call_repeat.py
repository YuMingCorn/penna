from __future__ import annotations

from pathlib import Path

import pytest

from penna.runtime import events as ev
from penna.runtime.executor import PermissionResult
from penna.runtime.loop import query
from tests.agent_factory import make_agent
from tests.fake import FakeModel, call, text

WRITE = {"file_path": "x.txt", "content": "hi"}


class Asker:
    def __init__(self, *answers: bool, after_answer=None) -> None:
        self.answers = list(answers)
        self.requests: list[ev.PermissionRequest] = []
        self.after_answer = after_answer

    async def __call__(self, request: ev.PermissionRequest) -> PermissionResult:
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else False
        if self.after_answer is not None:
            self.after_answer()
        return PermissionResult(answer)


def _results(events: list[ev.Event]) -> list[ev.ToolResult]:
    return [e for e in events if isinstance(e, ev.ToolResult)]


async def _run(prompt: str, agent, asker: Asker) -> list[ev.Event]:
    return [e async for e in query(prompt, agent, can_use_tool=asker)]


@pytest.mark.asyncio
async def test_an_identical_repeat_of_a_call_the_user_refused_is_refused_without_asking_again(tmp_path: Path):
    model = FakeModel(call("Write", WRITE, "a"), call("Write", WRITE, "b"), text("done"))
    asker = Asker(False)
    results = _results(await _run("go", make_agent(tmp_path, model), asker))
    assert len(asker.requests) == 1
    assert results[0].content.startswith("Permission denied")
    assert results[1].is_error and "[denied_repeat] tool=Write" in results[1].content
    assert "change the arguments" in results[1].content and "ask the user" in results[1].content
    assert not (tmp_path / "x.txt").exists()


@pytest.mark.asyncio
async def test_a_call_with_changed_arguments_still_asks(tmp_path: Path):
    changed = {**WRITE, "content": "different"}
    model = FakeModel(call("Write", WRITE, "a"), call("Write", changed, "b"), text("done"))
    asker = Asker(False, False)
    results = _results(await _run("go", make_agent(tmp_path, model), asker))
    assert len(asker.requests) == 2
    assert all(r.content.startswith("Permission denied") for r in results)


@pytest.mark.asyncio
async def test_two_identical_calls_in_one_reply_ask_once(tmp_path: Path):
    model = FakeModel(call("Write", WRITE, "a", index=0) + call("Write", WRITE, "b", index=1), text("done"))
    asker = Asker(False)
    results = _results(await _run("go", make_agent(tmp_path, model), asker))
    assert len(asker.requests) == 1
    assert results[0].content.startswith("Permission denied")
    assert "[denied_repeat]" in results[1].content


@pytest.mark.asyncio
async def test_a_new_user_request_asks_again_about_the_same_call(tmp_path: Path):
    model = FakeModel(call("Write", WRITE, "a"), text("first done"), call("Write", WRITE, "b"), text("second done"))
    agent = make_agent(tmp_path, model)
    asker = Asker(False, True)
    await _run("one", agent, asker)
    results = _results(await _run("two", agent, asker))
    assert len(asker.requests) == 2
    assert not results[0].is_error
    assert (tmp_path / "x.txt").read_text(encoding="utf-8") == "hi"


@pytest.mark.asyncio
async def test_a_steering_message_lets_the_same_call_ask_again(tmp_path: Path):
    model = FakeModel(call("Write", WRITE, "a"), call("Write", WRITE, "b"), text("done"))
    pending = [["yes, please write it"]]
    agent = make_agent(tmp_path, model, steer=lambda: pending.pop(0) if pending else [])
    asker = Asker(False, True)
    results = _results(await _run("go", agent, asker))
    assert len(asker.requests) == 2
    assert results[0].content.startswith("Permission denied") and not results[1].is_error
    assert (tmp_path / "x.txt").exists()


@pytest.mark.asyncio
async def test_changing_the_permission_mode_lets_the_same_call_run(tmp_path: Path):
    model = FakeModel(call("Write", WRITE, "a"), call("Write", WRITE, "b"), text("done"))
    agent = make_agent(tmp_path, model)
    asker = Asker(False, after_answer=lambda: agent.reconfigure(mode="acceptEdits"))
    results = _results(await _run("go", agent, asker))
    assert len(asker.requests) == 1
    assert results[0].content.startswith("Permission denied") and not results[1].is_error
    assert (tmp_path / "x.txt").exists()


@pytest.mark.asyncio
async def test_a_call_the_user_allowed_is_not_treated_as_refused(tmp_path: Path):
    model = FakeModel(call("Write", WRITE, "a"), call("Write", WRITE, "b"), text("done"))
    asker = Asker(True, True)
    results = _results(await _run("go", make_agent(tmp_path, model), asker))
    assert len(asker.requests) == 2
    assert not any(r.is_error for r in results)


@pytest.mark.asyncio
async def test_changing_the_permission_mode_asks_again_when_the_call_still_needs_an_answer(tmp_path: Path):
    command = {"command": "unknown-tool --flag"}
    model = FakeModel(call("Bash", command, "a"), call("Bash", command, "b"), text("done"))
    agent = make_agent(tmp_path, model)
    asker = Asker(False, False, after_answer=lambda: agent.reconfigure(mode="acceptEdits"))
    results = _results(await _run("go", agent, asker))
    assert len(asker.requests) == 2
    assert all(r.content.startswith("Permission denied") for r in results)


@pytest.mark.asyncio
async def test_an_answer_to_an_ask_user_question_lets_the_refused_call_ask_again(tmp_path: Path):
    question = {"questions": [{"header": "Write?", "question": "May I write x.txt?",
                               "options": [{"label": "Yes"}, {"label": "No"}]}]}

    async def answer(event: ev.UserQuestion):
        return [ev.QuestionAnswer(header="Write?", question="May I write x.txt?", selected=["Yes"])]

    model = FakeModel(call("Write", WRITE, "a"), call("AskUser", question, "q"), call("Write", WRITE, "b"), text("done"))
    agent = make_agent(tmp_path, model, ask_user=answer)
    asker = Asker(False, True)
    results = _results(await _run("go", agent, asker))
    assert len(asker.requests) == 2
    assert results[0].content.startswith("Permission denied") and not results[2].is_error
    assert (tmp_path / "x.txt").exists()
