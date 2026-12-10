from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from penna.cli.idle_wake import MAX_AUTO_WAKES, IdleWake
from penna.cli.input_layer import InputRouter
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.task.runner import BackgroundTaskRunner
from penna.tools.bash import JobNotice

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, text

pytestmark = pytest.mark.asyncio


class Ui:
    """What the REPL knows while idle: whether notices wait, whether the input box has text, the lines the user sent."""

    def __init__(self) -> None:
        self.notices = False
        self.draft = False
        self.said: list[str] = []
        self.router = InputRouter(None, force_fallback=True)
        self.wake = IdleWake(has_notices=lambda: self.notices, has_draft=lambda: self.draft,
                             notify=self.said.append, poll_s=0.01)

    async def idle(self, timeout: float = 5):
        return await asyncio.wait_for(self.wake.next_line(self.router.next_prompt), timeout)


async def test_notices_wake_an_idle_repl():
    ui = Ui()
    waiting = asyncio.ensure_future(ui.idle())
    await asyncio.sleep(0.05)
    assert not waiting.done()           # nothing waits yet: the REPL stays idle
    ui.notices = True
    assert await waiting is None
    assert ui.wake.streak == 1


async def test_a_line_that_is_already_queued_wins_over_the_wake():
    ui = Ui()
    ui.notices = True
    ui.router._deliver("hello")
    assert await ui.idle() == "hello"
    assert ui.wake.streak == 0


async def test_the_wake_waits_while_the_user_has_typed_text():
    ui = Ui()
    ui.notices = ui.draft = True
    waiting = asyncio.ensure_future(ui.idle())
    await asyncio.sleep(0.1)
    assert not waiting.done()
    ui.draft = False                    # the box is empty again: the notices wake the REPL now
    assert await waiting is None


async def test_a_submitted_line_is_returned_even_while_notices_wait():
    ui = Ui()
    ui.notices = ui.draft = True
    waiting = asyncio.ensure_future(ui.idle())
    await asyncio.sleep(0.05)
    ui.router._deliver("typed text")    # the notices ride along with this line in the next turn, as before
    assert await waiting == "typed text"


async def test_waking_stops_after_five_in_a_row_until_the_user_types():
    ui = Ui()
    ui.notices = True
    for _ in range(MAX_AUTO_WAKES):
        assert await ui.idle() is None
    with pytest.raises(TimeoutError):
        await ui.idle(timeout=0.3)      # the sixth wake does not happen
    assert len(ui.said) == 1 and str(MAX_AUTO_WAKES) in ui.said[0]
    ui.router._deliver("go on")
    assert await ui.idle() == "go on"
    assert ui.wake.streak == 0
    assert await ui.idle() is None      # a real message re-arms the wake
    assert len(ui.said) == 1


async def test_a_blank_line_does_not_re_arm_the_wake():
    ui = Ui()
    ui.notices = True
    for _ in range(MAX_AUTO_WAKES):
        assert await ui.idle() is None
    ui.router._deliver("  ")
    assert (await ui.idle()).strip() == ""
    assert ui.wake.streak == MAX_AUTO_WAKES


async def test_end_of_input_reaches_the_caller_and_cancelling_leaves_no_task_behind():
    ui = Ui()
    ui.router._deliver(None)
    with pytest.raises(EOFError):
        await ui.idle()
    ui = Ui()
    waiting = asyncio.ensure_future(ui.idle())
    await asyncio.sleep(0.05)
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    await asyncio.sleep(0.02)
    assert [t for t in asyncio.all_tasks() if t is not asyncio.current_task()] == []


async def test_a_turn_woken_by_a_notice_sends_the_model_only_the_notices(tmp_path: Path):
    model = FakeModel(text("收到"))
    perms = scoped_engine(tmp_path, "default")
    ctx = make_agent(tmp_path, model, mode="default", permissions=perms, session=Session.create(tmp_path))
    ctx.services.jobs.notices.append(JobNotice("bg_1", "tail -f log", None, "lead", "ERROR boom", monitor="log errors"))
    events = [e async for e in query("", ctx)]
    sent = [m for m in model.requests[0] if m["role"] == "user"]
    assert [m["content"] for m in sent] == ['<monitor-event id="bg_1" description="log errors">\nERROR boom\n'
                                            '</monitor-event>']
    assert [e.lines for e in events if isinstance(e, ev.MonitorEvent)] == [["ERROR boom"]]
    assert not ctx.services.jobs.has_notices("lead")


async def test_a_finished_background_task_is_a_notice_for_its_owner_only():
    runner = BackgroundTaskRunner()

    async def work() -> str:
        return "done"

    rec = await runner.submit("t", work, owner="lead")
    for _ in range(100):
        if runner.has_notices("lead"):
            break
        await asyncio.sleep(0.01)
    assert runner.has_notices("lead") and not runner.has_notices("sub1")
    assert [r.id for r in runner.drain("lead")] == [rec.id] and not runner.has_notices("lead")



@pytest.mark.asyncio
async def test_a_wake_turn_does_not_run_the_user_prompt_hook(tmp_path: Path):
    model = FakeModel(text("收到"), text("好"))
    perms = scoped_engine(tmp_path, "default")
    ctx = make_agent(tmp_path, model, mode="default", permissions=perms, session=Session.create(tmp_path))
    seen: list[str] = []
    ctx.services.hooks.add("user_prompt_submit", lambda p: seen.append(p["prompt"]))
    ctx.services.jobs.notices.append(JobNotice("bg_1", "make", 0, "lead", "done"))
    [e async for e in query("", ctx)]
    assert seen == [] and len(model.requests) == 1
    [e async for e in query("hi", ctx)]
    assert seen == ["hi"]
