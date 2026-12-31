"""Tests for Wave 3A CLI/TUI Session Inbox convergence, strict FIFO, Priority Mailbox, and idle rendering."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from prompt_toolkit.buffer import Buffer
from rich.console import Console

from penna.cli.bootstrap import BootstrapState
from penna.cli.commands.registry import App
from penna.cli.commands.session_cmd import _switch_session
from penna.cli.idle_wake import IdleWake
from penna.cli.inbox_wiring import (
    build_idle_wake,
    cancel_tree_and_dequeue,
    restore_recovered_inbox,
)
from penna.cli.input_layer import InputRouter, QueueItem
from penna.cli.interactive import (
    build_status_line,
    create_session_router,
    drain_held_commands,
    run_interactive_loop,
)
from penna.cli.lifecycle import RequestInterrupter
from penna.cli.panels.activity import (
    ActivityItem,
    ActivityPanel,
    _display_status,
    _glyph,
    _matches_filter,
)
from penna.cli.panels.agent import FooterHysteresis, _activity, agent_panel_lines
from penna.cli.render.renderer import Renderer
from penna.cli.screen.fullscreen import FullScreen
from penna.cli.screen.overlays import apply_restore_draft
from penna.cli.tui_state import AgentCard
from penna.context.config import Config
from penna.context.session import Session
from penna.context.session_inbox import InboxItem
from penna.model.pool import ModelPool
from penna.runtime.agent.agent import Agent, RunConfig, RuntimeServices
from penna.runtime.subagent.registry import IDLE, AgentRow
from penna.task.runner import BackgroundTaskRunner, NoticePriority
from penna.utils import events as ev
from penna.utils.attachments import PromptInput, UserAttachment, load_image_bytes

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class _DummyModel:
    name = "dummy-model"

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> AsyncIterator[ev.Event]:
        _ = (messages, tools)
        yield ev.TextDelta(text="ok")
        yield ev.StreamDone(finish_reason="stop")


class _StubScreen(FullScreen):
    def __init__(self, on_restore: list[QueueItem] | None = None, *, buf: Buffer | None = None, attached: list[UserAttachment] | None = None) -> None:
        self._on_restore = on_restore
        self._buf = buf
        self._attached = attached

    def invalidate_status(self) -> None:
        return None

    def reset_cancel_state(self) -> None:
        return None

    def restore_draft_or_notice(self, drained: Sequence[QueueItem]) -> None:
        if self._on_restore is not None:
            self._on_restore.extend(drained)
        if self._buf is not None:
            items: list[str | PromptInput] = [d for d in drained if isinstance(d, (str, PromptInput))]
            def _attach(atts: Sequence[UserAttachment]) -> list[str]:
                if self._attached is not None:
                    self._attached.extend(atts)
                return [f"[圖片 #{i + 1}]" for i in range(len(atts))]

            apply_restore_draft(
                self._buf,
                items,
                lambda s: s,
                lambda _v: None,
                lambda _b: None,
                attach_fn=_attach,
            )


def _make_config(workdir: Path, *, context_tokens: int = 8192) -> Config:
    return Config(
        base_url="http://localhost:11434/v1",
        api_key="test",
        model="dummy-model",
        temperature=0.0,
        mode="default",
        workdir=workdir,
        context_tokens=context_tokens,
        max_turns=10,
        max_concurrent_model_calls=None,
    )


def _make_image(name: str = "shot.png") -> UserAttachment:
    return load_image_bytes(_PNG_1X1, name=name)


def _make_session(tmp_path: Path) -> Session:
    return Session.create(tmp_path, persist=True)


def _make_agent(tmp_path: Path, session: Session | None = None) -> Agent:
    sess = session if session is not None else _make_session(tmp_path)
    model = _DummyModel()
    services = RuntimeServices.minimal(tmp_path, model)
    return Agent.create(tmp_path, model, sess, config=RunConfig(mode="default"), services=services)


def test_strict_fifo_blocks_plain_text_behind_attachment(tmp_path: Path) -> None:
    session = _make_session(tmp_path)
    router = InputRouter(None, workdir=tmp_path, session=session, force_fallback=True)
    img = _make_image("block.png")
    att_prompt = PromptInput(text="inspect this", attachments=(img,))

    router._deliver(att_prompt)
    router._deliver("later plain text")

    assert router.drain_steer() == []
    assert router.drain_steer() == []
    assert [it.text for it in session.pending_inbox()] == ["inspect this", "later plain text"]

    held = router.take_held()
    assert held == [att_prompt]
    assert session.inbox_committed_offset == 0
    assert router.ack_held() == 1
    assert session.inbox_committed_offset == 1
    assert router.drain_steer() == ["later plain text"]


@pytest.mark.parametrize("cmd", ["/help", "!echo hi"])
def test_strict_fifo_blocks_plain_text_behind_commands_and_never_writes_cmd_to_wal(
    tmp_path: Path, cmd: str
) -> None:
    session = _make_session(tmp_path)
    router = InputRouter(None, workdir=tmp_path, session=session, force_fallback=True)

    router._deliver(cmd)
    router._deliver("after cmd")

    assert router.drain_steer() == []
    assert router.drain_steer() == []
    assert [it.text for it in session.pending_inbox()] == ["after cmd"]
    assert router.take_held() == [cmd]
    assert router.drain_steer() == ["after cmd"]


def test_contiguous_head_batch_steer_ack_and_return_preserve_inbox_order(tmp_path: Path) -> None:
    session = _make_session(tmp_path)
    router = InputRouter(None, workdir=tmp_path, session=session, force_fallback=True)

    router._deliver("first")
    router._deliver("second")
    router._deliver("/status")
    router._deliver("trailing")

    steered = router.drain_steer()
    assert steered == ["first", "second"]
    assert router.drain_steer() == []

    router.return_steers(steered)
    pending_after_return = session.pending_inbox()
    assert [it.text for it in pending_after_return] == ["first", "second", "trailing"]
    assert all(it.state == "pending" for it in pending_after_return)

    steered_again = router.drain_steer()
    assert steered_again == ["first", "second"]
    router.ack_steers(steered_again)
    assert [it.text for it in session.pending_inbox()] == ["trailing"]
    assert router.take_held() == ["/status"]
    assert router.drain_steer() == ["trailing"]


def test_interrupt_dequeue_preserves_attachments_and_cancels_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _make_session(tmp_path)
    router = InputRouter(None, workdir=tmp_path, session=session, force_fallback=True)
    img = _make_image("keep.png")
    att_prompt = PromptInput(text="keep me", attachments=(img,))
    router._deliver("first text")
    router._deliver(att_prompt)

    tree_calls: list[str] = []

    async def _cancel_tree(*, reason: str = "user_cancelled") -> tuple[InboxItem, ...]:
        tree_calls.append(reason)
        return ()

    agent = _make_agent(tmp_path, session)
    monkeypatch.setattr(agent, "cancel_supervision_tree", _cancel_tree)
    restored_items: list[QueueItem] = []

    try:
        drained = asyncio.run(
            cancel_tree_and_dequeue(agent, router, _StubScreen(on_restore=restored_items), reason="user_interrupted")
        )
        assert tree_calls == ["user_interrupted"]
        assert session.pending_inbox() == ()
        assert len(drained) == 2
        assert isinstance(drained[-1], PromptInput)
        assert drained[-1].text == "keep me"
        assert len(drained[-1].attachments) == 1
        assert restored_items == drained
    finally:
        session.close()


def test_apply_restore_draft_reattaches_without_losing_attachments() -> None:
    img = _make_image("draft.png")
    prompt = PromptInput(text="explain image", attachments=(img,))
    buf = Buffer()
    attached: list[UserAttachment] = []

    def _attach_fn(items: Sequence[UserAttachment]) -> list[str]:
        attached.extend(items)
        return [f"[圖片 #{i + 1}: {a.display_name()}]" for i, a in enumerate(items)]

    notice = apply_restore_draft(
        buf,
        ["older", prompt],
        lambda s: s,
        lambda _v: None,
        lambda _b: None,
        attach_fn=_attach_fn,
    )
    assert attached == [img]
    assert "explain image" in buf.text
    assert "[圖片 #1: draft.png]" in buf.text
    assert notice is not None and "2" in notice


def test_resume_recovery_restores_inbox_to_draft_without_auto_execute(tmp_path: Path) -> None:
    session = _make_session(tmp_path)
    img = _make_image("recover.png")
    session.enqueue_inbox("recover first")
    session.enqueue_inbox("recover second", attachments=(img,))
    session.close()

    reloaded = Session.load(tmp_path, session.id)
    try:
        assert len(reloaded.recovery.recovered_inbox) == 2
        assert reloaded.pending_inbox() == ()

        router = InputRouter(None, workdir=tmp_path, session=reloaded, force_fallback=True)
        buf = Buffer()
        attached: list[UserAttachment] = []
        console = Console(record=True, width=100)
        count = restore_recovered_inbox(reloaded, router, _StubScreen(buf=buf, attached=attached), console, emit_notices=False)
        assert count == 2
        assert len(attached) == 1
        assert "recover second" in buf.text
        assert "[圖片 #1]" in buf.text
        assert reloaded.pending_inbox(include_recovered=True) == ()
    finally:
        reloaded.close()

    reloaded_again = Session.load(tmp_path, session.id)
    try:
        assert reloaded_again.recovery.recovered_inbox == ()
    finally:
        reloaded_again.close()


def test_switch_session_rebinds_router_and_restores_recovered_draft(tmp_path: Path) -> None:
    old = _make_session(tmp_path)
    new = _make_session(tmp_path)
    new.enqueue_inbox("unsent after crash")
    new.close()
    loaded = Session.load(tmp_path, new.id)
    router = InputRouter(None, workdir=tmp_path, session=old, force_fallback=True)
    console = Console(record=True, width=100)
    agent = _make_agent(tmp_path, old)
    renderer = Renderer(console)
    cfg = _make_config(tmp_path)
    app = App(console=console, agent=agent, renderer=renderer, cfg=cfg, input_layer=router)
    try:
        asyncio.run(_switch_session(app, loaded))
        assert agent.scope.session is loaded
        assert router._session is loaded
        assert router._steer.draft_text == "unsent after crash"
        assert loaded.pending_inbox(include_recovered=True) == ()
    finally:
        old.close()
        loaded.close()


def test_interactive_loop_drains_held_after_slash_and_shell_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import penna.cli.interactive as interactive_mod

    executed: list[str] = []

    async def _fake_slash(text: str, **_kw: object) -> tuple[bool, bool]:
        executed.append(f"slash:{text}")
        return False, False

    async def _fake_shell(text: str, **_kw: object) -> bool:
        executed.append(f"shell:{text}")
        return False

    async def _fake_turn(text: str, **_kw: object) -> bool:
        executed.append(f"turn:{text}")
        return False

    monkeypatch.setattr(interactive_mod, "run_slash_command", _fake_slash)
    monkeypatch.setattr(interactive_mod, "run_shell_escape_command", _fake_shell)
    monkeypatch.setattr(interactive_mod, "run_prompt_turn", _fake_turn)

    router = InputRouter(None, workdir=tmp_path, force_fallback=True)
    router._deliver("/help")
    from penna.cli.input_layer import _HeldItem

    router._held.append(_HeldItem(seq=2, line="/status"))
    router.prompts.put_with_seq("!echo 1", 3)
    router.prompts.put_with_seq(None, None)

    session = _make_session(tmp_path)
    agent = _make_agent(tmp_path, session)
    console = Console(record=True, width=100)
    renderer = Renderer(console)
    cfg = _make_config(tmp_path)
    app = App(console=console, agent=agent, renderer=renderer, cfg=cfg, input_layer=router)
    boot = BootstrapState()
    interrupter = RequestInterrupter()

    try:
        asyncio.run(
            run_interactive_loop(
                app,
                console,
                agent,
                renderer,
                router,
                None,
                interrupter,
                None,
                boot,
                None,
                interactive_tty=False,
                invalidate_tasks=None,
                mark_tasks_turn_boundary=None,
            )
        )
        assert executed == ["slash:/help", "slash:/status", "shell:!echo 1"]
    finally:
        session.close()


def test_idle_wake_priority_mailbox_and_barrier_suppression() -> None:
    notices: list[str] = []
    prio_state: list[NoticePriority | None] = [NoticePriority.P3_COMPLETION]

    wake = IdleWake(
        has_notices=lambda: prio_state[0] is not None,
        has_draft=lambda: False,
        notify=notices.append,
        limit=1,
        poll_s=0.005,
        notice_priority=lambda: prio_state[0],
    )

    async def _hang() -> str:
        await asyncio.sleep(5)
        return "never"

    async def _run() -> None:
        assert await wake.next_line(_hang) is None
        assert wake.streak == 1

        prio_state[0] = NoticePriority.P2_QUESTION
        assert await wake.next_line(_hang) is None
        assert wake.streak == 1

        prio_state[0] = NoticePriority.P3_COMPLETION
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(wake.next_line(_hang), timeout=0.05)

    asyncio.run(_run())

    runner = BackgroundTaskRunner()
    runner.register_barrier("lead", ("t1",))
    assert runner.highest_notice_priority("lead") is None

    runner.enqueue_question("lead", "t1", "sub1", "need approval")
    assert runner.highest_notice_priority("lead") == NoticePriority.P2_QUESTION


def test_build_idle_wake_uses_background_runner_priority(tmp_path: Path) -> None:
    session = _make_session(tmp_path)
    agent = _make_agent(tmp_path, session)
    try:
        agent.services.background_tasks.enqueue_question("lead", "t1", "sub1", "question")
        router = InputRouter(None, workdir=tmp_path, force_fallback=True)
        wake = build_idle_wake(agent, router, Console(record=True), None)
        assert wake._current_priority() == NoticePriority.P2_QUESTION
    finally:
        session.close()


def test_idle_status_rendering_in_activity_agent_and_renderer(tmp_path: Path) -> None:
    idle_item = ActivityItem(id="sub-1", kind="agent", title="worker", status=IDLE, idle_reason="turn_complete")
    q_item = ActivityItem(id="sub-2", kind="agent", title="helper", status=IDLE, idle_reason="question")

    assert _display_status(idle_item)[0] == "待機中"
    assert _display_status(q_item)[0] == "等待回覆"
    assert _glyph(idle_item)[0] == "◇"
    assert _glyph(q_item)[0] == "◇"
    assert _matches_filter(idle_item, "active") is True

    panel = ActivityPanel(
        fetch_items=lambda: [idle_item, q_item],
        stop_item=lambda _id: (True, "stopped"),
        clear_item=lambda _id: (True, "cleared"),
    )
    assert panel._can_stop(idle_item) is True
    assert panel._can_clear(idle_item) is False

    main_row = AgentRow(
        id="main", name="main", title="main", description="", model="m",
        background=False, status="running", activity="", since_wall=0.0,
        elapsed_s=1.0, prompt_tokens=0, completion_tokens=0, stoppable=False, kind="main",
    )
    idle_row = AgentRow(
        id="sub-1", name="sub-1", title="worker", description="", model="m",
        background=True, status=IDLE, activity="", since_wall=0.0,
        elapsed_s=2.0, prompt_tokens=0, completion_tokens=0, stoppable=True, kind="agent",
        idle_reason="question",
    )
    assert _activity(idle_row, 0) == "等待主代理回覆"
    hyst = FooterHysteresis()
    vis = hyst.visible_rows([main_row, idle_row], now=10.0)
    assert [r.name for r in vis] == ["main", "sub-1"]
    lines = agent_panel_lines(vis, 80)
    assert any("◇" in ln.plain for ln in lines)

    console = Console(record=True, width=120)
    cfg = _make_config(tmp_path, context_tokens=8192)
    session = _make_session(tmp_path)
    agent = _make_agent(tmp_path, session)
    try:
        status = build_status_line(console, cfg, agent, RequestInterrupter(), None, None, [main_row, idle_row])
        assert status is not None
        assert "背景執行中" not in status.plain
    finally:
        session.close()

    cards: list[tuple[str, str]] = []
    r_console = Console(record=True, width=120)
    renderer = Renderer(r_console)
    renderer.card_sink = lambda cid, txt: cards.append((cid, txt.plain))
    renderer._agent_cards["sub-1"] = "a1"
    renderer._set_card(AgentCard("a1", "sub-1", "worker", "m", True, title="worker", activity="思考中"))

    renderer.handle(ev.SubagentIdle(name="sub-1", reason="turn_complete", turns=3, worktree_id="wt1"))
    renderer.handle(ev.SubagentQuestion(name="sub-1", question="Need guidance?", question_id="q1"))
    renderer.handle(ev.BarrierRegistered(barrier_id="b1", targets=("sub-1",)))
    renderer.handle(ev.BarrierResolved(barrier_id="b1", targets=("sub-1",), summary="done"))
    renderer.handle(ev.InboxUpdated(pending_count=1, action="enqueued", seq=1))

    out = r_console.export_text()
    assert "◇ 子 agent sub-1 待機中" in out
    assert "? 子 agent sub-1 提問：Need guidance?" in out
    assert "等待屏障已建立：b1" in out
    assert "等待屏障 b1 已完成" in out
    card = renderer._agent_card("sub-1")
    assert card is not None and card.activity == "等待主代理回覆"


def test_drain_steer_stop_before_scans_all_remaining_items_past_unmapped(tmp_path: Path) -> None:
    session = _make_session(tmp_path)
    try:
        router = InputRouter(None, workdir=tmp_path, session=session, force_fallback=True)
        router._deliver("unmapped-local")
        del router._inbox_seq_by_queue_seq[1]
        router._deliver("mapped-steer")
        router._deliver("/status")
        router._deliver("after-status")

        steered = router.drain_steer()
        assert steered == ["unmapped-local", "mapped-steer"]
        assert [it.text for it in session.pending_inbox()] == ["after-status"]
    finally:
        session.close()


def test_create_session_router_sets_session_before_attach_screen(tmp_path: Path) -> None:
    order: list[str] = []

    class _RecordingRouter(InputRouter):
        def set_session(self, session: Session | None) -> None:
            order.append("set_session")
            super().set_session(session)

        def attach_screen(self, screen: FullScreen) -> None:
            order.append("attach_screen")
            _ = screen

    session = _make_session(tmp_path)
    agent = _make_agent(tmp_path, session)
    try:
        console = Console(record=True, width=100)
        create_session_router(
            console,
            agent,
            router_cls=_RecordingRouter,
            screen=_StubScreen(),
            interrupter=RequestInterrupter(),
        )
        assert order == ["set_session", "attach_screen"]
    finally:
        session.close()


def test_return_steers_partial_and_multi_batch_leave_zero_claimed_items(tmp_path: Path) -> None:
    session = _make_session(tmp_path)
    try:
        router = InputRouter(None, workdir=tmp_path, session=session, force_fallback=True)
        router._deliver("first")
        router._deliver("second")
        router._deliver("third")

        batch = router.drain_steer()
        assert batch == ["first", "second", "third"]

        # Partial return must keep unmatched metadata for "first" so ack_steers still acks it.
        router.return_steers(["second", "third"])
        router.ack_steers(["first"])
        assert session.inbox_committed_offset == 1
        assert [it.text for it in session.pending_inbox()] == ["second", "third"]

        # Multi-batch drain: return batch 2, then ack batch 1; neither batch may leak claimed items.
        b1 = router.drain_steer()
        assert b1 == ["second", "third"]
        router._deliver("fourth")
        router._deliver("fifth")
        b2 = router.drain_steer()
        assert b2 == ["fourth", "fifth"]

        router.return_steers(b2)
        router.ack_steers(b1)
        assert session.inbox_committed_offset == 3
        assert [it.text for it in session.pending_inbox()] == ["fourth", "fifth"]
    finally:
        session.close()

    reloaded = Session.load(tmp_path, session.id)
    try:
        assert [it.text for it in reloaded.recovery.recovered_inbox] == ["fourth", "fifth"]
    finally:
        reloaded.close()


def test_restore_recovered_inbox_is_strictly_idempotent_across_repeat_calls(tmp_path: Path) -> None:
    session = _make_session(tmp_path)
    img = _make_image("idempotent.png")
    session.enqueue_inbox("first recovered")
    session.enqueue_inbox("second recovered", attachments=(img,))
    session.close()

    reloaded = Session.load(tmp_path, session.id)
    try:
        router = InputRouter(None, workdir=tmp_path, session=reloaded, force_fallback=True)
        restored_calls: list[QueueItem] = []
        buf = Buffer()
        attached: list[UserAttachment] = []
        screen = _StubScreen(on_restore=restored_calls, buf=buf, attached=attached)
        console = Console(record=True, width=100)

        first_count = restore_recovered_inbox(reloaded, router, screen, console, emit_notices=True)
        second_count = restore_recovered_inbox(reloaded, router, screen, console, emit_notices=True)

        assert first_count == 2
        assert second_count == 0
        assert len(restored_calls) == 2
        assert len(attached) == 1
        assert reloaded.pending_inbox(include_recovered=True) == ()
    finally:
        reloaded.close()


def test_held_attachment_ack_deferred_until_turn_commit_and_released_on_abort(tmp_path: Path) -> None:
    # 1. Pre-commit rejection (no model configured): held attachment must stay uncommitted in WAL.
    session_abort = _make_session(tmp_path)
    img = _make_image("defer.png")
    att_prompt = PromptInput(text="inspect deferred", attachments=(img,))
    router_abort = InputRouter(None, workdir=tmp_path, session=session_abort, force_fallback=True)
    router_abort._deliver(att_prompt)
    assert router_abort.drain_steer() == []

    agent_abort = _make_agent(tmp_path, session_abort)
    agent_abort.scope.model = None
    agent_abort.services.model_pool = ModelPool()
    console = Console(record=True, width=100)
    renderer = Renderer(console)
    cfg = _make_config(tmp_path)
    app_abort = App(console=console, agent=agent_abort, renderer=renderer, cfg=cfg, input_layer=router_abort)

    try:
        asyncio.run(
            drain_held_commands(
                app=app_abort,
                console=console,
                agent=agent_abort,
                renderer=renderer,
                router=router_abort,
                screen=None,
                interrupter=RequestInterrupter(),
                can_use_tool=None,
            )
        )
        assert session_abort.inbox_committed_offset == 0
        assert [it.text for it in session_abort.pending_inbox()] == ["inspect deferred"]
    finally:
        session_abort.close()

    recovered_abort = Session.load(tmp_path, session_abort.id)
    try:
        assert [it.text for it in recovered_abort.recovery.recovered_inbox] == ["inspect deferred"]
    finally:
        recovered_abort.close()

    # 2. Pre-commit interrupt (cancelled while waiting on probe_task): cancelled & restored to draft with attachment.
    session_cancel = _make_session(tmp_path)
    router_cancel = InputRouter(None, workdir=tmp_path, session=session_cancel, force_fallback=True)
    router_cancel._deliver(att_prompt)
    assert router_cancel.drain_steer() == []
    agent_cancel = _make_agent(tmp_path, session_cancel)
    app_cancel = App(console=console, agent=agent_cancel, renderer=renderer, cfg=cfg, input_layer=router_cancel)
    restored_on_cancel: list[QueueItem] = []

    async def _run_precommit_cancel() -> None:
        gate = asyncio.Event()
        probe = asyncio.create_task(gate.wait())
        interrupter = RequestInterrupter()
        drain_task = asyncio.create_task(
            drain_held_commands(
                app=app_cancel,
                console=console,
                agent=agent_cancel,
                renderer=renderer,
                router=router_cancel,
                screen=_StubScreen(on_restore=restored_on_cancel),
                interrupter=interrupter,
                can_use_tool=None,
                probe_task=probe,
            )
        )
        for _ in range(50):
            if interrupter.request is not None:
                break
            await asyncio.sleep(0.005)
        interrupter.interrupt()
        await drain_task
        probe.cancel()
        await asyncio.gather(probe, return_exceptions=True)

    try:
        asyncio.run(_run_precommit_cancel())
        assert session_cancel.pending_inbox() == ()
        assert len(restored_on_cancel) == 1
        assert isinstance(restored_on_cancel[0], PromptInput)
        assert restored_on_cancel[0].text == "inspect deferred"
        assert len(restored_on_cancel[0].attachments) == 1
    finally:
        session_cancel.close()

    # 3. Happy path commit: held attachment is acked once the prompt turn commits.
    session_ok = _make_session(tmp_path)
    router_ok = InputRouter(None, workdir=tmp_path, session=session_ok, force_fallback=True)
    router_ok._deliver(att_prompt)
    assert router_ok.drain_steer() == []
    agent_ok = _make_agent(tmp_path, session_ok)
    app_ok = App(console=console, agent=agent_ok, renderer=renderer, cfg=cfg, input_layer=router_ok)

    try:
        asyncio.run(
            drain_held_commands(
                app=app_ok,
                console=console,
                agent=agent_ok,
                renderer=renderer,
                router=router_ok,
                screen=None,
                interrupter=RequestInterrupter(),
                can_use_tool=None,
            )
        )
        assert session_ok.inbox_committed_offset == 1
        assert session_ok.pending_inbox() == ()
    finally:
        session_ok.close()

    reloaded_ok = Session.load(tmp_path, session_ok.id)
    try:
        assert reloaded_ok.recovery.recovered_inbox == ()
    finally:
        reloaded_ok.close()
