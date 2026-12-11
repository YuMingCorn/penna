"""Tests for P1b Unified Rewind (ADR 0010 / docs/tui-interaction-spec.md):
1. Session.rewind() WAL durability, /resume (Session.load) exact replay, pairing integrity, preserved checkpoints.
2. Checkpoint.msg_index serialization/backward compatibility and StreamingToolExecutor recording.
3. FullScreen idle empty double-Esc triggers rewind while non-empty draft Esc never clears or rewinds.
4. Interactive /rewind across scopes (both `b`, conversation-only `c`, files-only `f`), undo checkpoint, and draft prefill.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from penna.cli.commands import App, dispatch
from penna.cli.screen import SECOND_PRESS_S, SHORTCUTS
from penna.context.session import DURABLE_KINDS, Session, _unanswered
from penna.permission.checkpoint import Checkpoint, CheckpointManager
from penna.runtime.loop import query
from penna.tools import default_tools

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, text
from .helpers.cov_cli_commands import git_repo
from .helpers.input_layer import FakeInputLayer, make_app
from .helpers.screen import Harness, until


def _undo_id(text: str) -> int:
    found = re.search(r"回溯前的狀態已存成檢查點 #(\d+)", text)
    assert found, text
    return int(found.group(1))


# ---- 1. Session.rewind() WAL durability & /resume replay -------------------


def test_session_rewind_wal_durability_resume_and_checkpoints(tmp_path: Path):
    assert "rewind" in DURABLE_KINDS

    s = Session.create(tmp_path, persist=True)
    # Turn 0 (index 0)
    s.append({"role": "user", "content": "first task\nwith two lines"})
    s.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "Read", "arguments": '{"path":"a.py"}'}}],
    })
    s.append({"role": "tool", "tool_call_id": "tc1", "content": "print(1)"})
    s.append({"role": "assistant", "content": "done first"})
    # Synthetic internal recovery notice (must be skipped by user_turn_points)
    s.append({
        "role": "user",
        "content": "<session-recovered>\nThe previous run ended.\n</session-recovered>",
    })
    s.append({"role": "assistant", "content": "noted"})
    # Turn 1 (index 6) wrapped in <user-steering>
    turn1_idx = len(s.messages)
    s.append({"role": "user", "content": "<user-steering>\nsecond task\n</user-steering>"})
    cp_rec = Checkpoint(id=1, tree_sha="a" * 40, label="second task", turn=1, msg_index=turn1_idx).record()
    s.log("checkpoint", **cp_rec)
    s.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "tc2", "type": "function", "function": {"name": "Edit", "arguments": "{}"}}],
    })
    s.append({"role": "tool", "tool_call_id": "tc2", "content": "ok"})
    s.append({"role": "assistant", "content": "done second"})

    assert s.user_turn_points() == [
        (0, "first task with two lines"),
        (turn1_idx, "second task"),
    ]

    with pytest.raises(ValueError):
        s.rewind(-1)
    with pytest.raises(ValueError):
        s.rewind(len(s.messages) + 1)
    with pytest.raises(ValueError):
        s.rewind(True)  # type: ignore[arg-type]

    restored = s.rewind(turn1_idx)
    assert restored == "second task"
    assert len(s.messages) == turn1_idx
    assert _unanswered(s.messages) == []
    assert s.checkpoint_records() == [cp_rec]

    # WAL contains durable rewind record
    wal_kinds = [json.loads(line)["kind"] for line in s.path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert "rewind" in wal_kinds

    # /resume (Session.load) replays exact messages, zero unanswered tool calls, preserved checkpoints
    reloaded = Session.load(tmp_path, s.id)
    assert reloaded.messages == s.messages
    assert _unanswered(reloaded.messages) == []
    assert reloaded.recovery.crashed is False
    assert reloaded.recovery.cut_off is False
    assert reloaded.checkpoint_records() == [cp_rec]

    # Rewind to index 0 preserves multi-line prompt text for composer prefill
    restored0 = reloaded.rewind(0)
    assert restored0 == "first task\nwith two lines"
    assert reloaded.messages == []
    reloaded2 = Session.load(tmp_path, s.id)
    assert reloaded2.messages == []
    assert reloaded2.checkpoint_records() == [cp_rec]


def test_session_rewind_strips_memory_extracted_and_hook_xml_blocks(tmp_path: Path):
    s = Session.create(tmp_path, persist=True)
    raw_turn0 = (
        "<memory-extracted>\nUser prefers concise diffs.\n</memory-extracted>\n\n"
        "<session-start-hook>\nLoaded workspace env.\n</session-start-hook>\n\n"
        "<user-prompt-submit-hook>\nCheck lint rules first.\n</user-prompt-submit-hook>\n\n"
        "fix the parser bug"
    )
    s.append({"role": "user", "content": raw_turn0})
    s.append({"role": "assistant", "content": "done"})

    assert s.user_turn_points() == [(0, "fix the parser bug")]
    restored = s.rewind(0)
    assert restored == "fix the parser bug"
    for leaked in ("<memory-extracted>", "<session-start-hook>", "<user-prompt-submit-hook>"):
        assert leaked not in restored


def test_session_rewind_repairs_mid_tool_call_boundary(tmp_path: Path):
    s = Session.create(tmp_path, persist=True)
    s.append({"role": "user", "content": "do edit"})
    s.append({
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "tc_open", "type": "function", "function": {"name": "Write", "arguments": "{}"}}],
    })
    s.append({"role": "tool", "tool_call_id": "tc_open", "content": "ok"})

    # Cutting right after the assistant tool_calls message (index 2) leaves tc_open unanswered until repaired
    restored = s.rewind(2)
    assert restored == ""
    assert _unanswered(s.messages) == []
    assert any(m.get("role") == "tool" and m.get("tool_call_id") == "tc_open" for m in s.messages)

    reloaded = Session.load(tmp_path, s.id)
    assert reloaded.messages == s.messages
    assert _unanswered(reloaded.messages) == []
    assert reloaded.recovery.cut_off is False


# ---- 2. Checkpoint.msg_index & StreamingToolExecutor recording -------------


def test_checkpoint_msg_index_backward_compat(tmp_path: Path):
    repo = git_repo(tmp_path)
    mgr = CheckpointManager(repo)

    cp_none = Checkpoint(id=1, tree_sha="1" * 40, label="legacy", turn=2)
    rec_none = cp_none.record()
    assert "msg_index" not in rec_none

    cp_zero = Checkpoint(id=2, tree_sha="2" * 40, label="turn0", turn=1, msg_index=0)
    rec_zero = cp_zero.record()
    assert rec_zero["msg_index"] == 0

    mgr.adopt([rec_none, rec_zero])
    adopted = mgr.list()
    assert [c.id for c in adopted] == [1, 2]
    assert adopted[0].msg_index is None
    assert adopted[1].msg_index == 0


@pytest.mark.asyncio
async def test_executor_checkpoint_records_current_user_msg_index(tmp_path: Path):
    repo = git_repo(tmp_path)
    mgr = CheckpointManager(repo)
    session = Session.create(repo, persist=True)
    session.append({"role": "user", "content": "read only turn"})
    session.append({"role": "assistant", "content": "read done"})

    model = FakeModel(
        call("Write", {"file_path": "a.txt", "content": "mutated\n"}, id_="tc_w"),
        text("written"),
    )
    agent = make_agent(
        repo,
        model,
        mode="acceptEdits",
        permissions=scoped_engine(repo, "acceptEdits"),
        session=session,
        registry=default_tools(),
    )
    agent.services.checkpoints = mgr

    async for _ in query("edit a.txt", agent):
        pass

    cps = mgr.list()
    assert len(cps) == 1
    assert cps[0].msg_index == 2  # user turn index of "edit a.txt"
    assert cps[0].turn == 1
    assert session.checkpoint_records()[-1]["msg_index"] == 2


# ---- 3. FullScreen idle empty double-Esc & prefill_draft -------------------


@pytest.mark.asyncio
async def test_fullscreen_double_esc_rewinds_only_when_idle_and_empty(tmp_path: Path):
    assert dict(SHORTCUTS)["Esc"] == "關補全 · 中斷 · 空白連按兩下回溯"

    now = [100.0]
    rewinds: list[int] = []
    interrupts: list[int] = []

    async with Harness(tmp_path, clock=lambda: now[0]) as h:
        h.screen.on_rewind = lambda: rewinds.append(1)
        h.screen.on_interrupt = lambda: interrupts.append(1) or True

        # Non-empty draft: single and double Esc NEVER clear draft or trigger rewind
        h.keys("keep this draft")
        await until(lambda: h.screen.input_area.text == "keep this draft")
        h.keys("\x1b")
        await asyncio.sleep(0.15)
        now[0] += 0.2
        h.keys("\x1b")
        await asyncio.sleep(0.15)
        h.keys("\x1b\x1b")
        await asyncio.sleep(0.15)
        assert h.screen.input_area.text == "keep this draft"
        assert rewinds == []

        # Clear draft with Ctrl+C
        h.keys("\x03")
        await until(lambda: h.screen.input_area.text == "")

        # While running: Esc interrupts instead of triggering rewind
        h.screen.is_idle = lambda: False
        h.keys("\x1b")
        await until(lambda: len(interrupts) == 1)
        assert rewinds == []

        # Back to idle + empty composer
        h.screen.is_idle = lambda: True

        # First Esc arms escape and shows hint notice
        h.keys("\x1b")
        await until(lambda: h.screen.notice == "再按一次 Esc 進入回溯")
        assert rewinds == []

        # Exceeding window re-arms instead of triggering rewind
        now[0] += SECOND_PRESS_S["escape"] + 0.2
        h.keys("\x1b")
        await asyncio.sleep(0.15)
        assert rewinds == []
        assert h.screen.notice == "再按一次 Esc 進入回溯"

        # Second Esc within window triggers on_rewind and clears notice
        now[0] += 0.2
        h.keys("\x1b")
        await until(lambda: len(rewinds) == 1)
        assert h.screen.notice == ""

        # Rapid double-Esc (<50ms) also triggers rewind
        h.keys("\x1b\x1b")
        await until(lambda: len(rewinds) == 2)

        # Fallback when on_rewind is None delivers "/rewind" to router
        h.screen.on_rewind = None
        h.keys("\x1b\x1b")
        delivered = await asyncio.wait_for(h.router.next_prompt(), 3)
        assert delivered == "/rewind"

        # prefill_draft sets composer text without triggering submit
        submitted: list[str | None] = []
        h.screen.on_submit = submitted.append
        h.screen.prefill_draft("rewound prompt text")
        assert h.screen.input_area.text == "rewound prompt text"
        assert h.screen.input_area.buffer.cursor_position == len("rewound prompt text")
        assert submitted == []


# ---- 4. Interactive /rewind across all 3 scopes & composer prefill ---------


class _FakeScreen:
    def __init__(self) -> None:
        self.prefilled: list[str] = []

    def prefill_draft(self, text: str) -> None:
        self.prefilled.append(text)


def _setup_rewind_repo_app(tmp_path: Path, fake_input: FakeInputLayer, fake_screen: _FakeScreen | None = None):
    repo = git_repo(tmp_path)
    app, buf = make_app(repo, input_layer=fake_input)
    if fake_screen is not None:
        fake_input.screen = fake_screen  # type: ignore[attr-defined]
    app.agent.scope.session = Session.create(repo, persist=True)
    app.agent.services.checkpoints = CheckpointManager(repo)
    return repo, app, buf


@pytest.mark.asyncio
async def test_interactive_rewind_empty_and_cancel(tmp_path: Path):
    fake = FakeInputLayer(choices=[])
    repo, app, buf = _setup_rewind_repo_app(tmp_path, fake)

    await dispatch("/rewind", app)
    assert "目前沒有可回溯的對話回合或檢查點快照" in buf.getvalue()

    # Add a turn and cancel step 1 with Esc (EOFError)
    app.agent.scope.session.append({"role": "user", "content": "turn one"})
    app.agent.scope.session.append({"role": "assistant", "content": "reply one"})
    fake._choices = [EOFError()]
    await dispatch("/rewind", app)
    assert len(app.agent.scope.session.messages) == 2


@pytest.mark.asyncio
async def test_interactive_rewind_scopes_files_only_conv_only_and_both_with_prefill(tmp_path: Path):
    fake = FakeInputLayer(choices=[])
    screen = _FakeScreen()
    repo, app, buf = _setup_rewind_repo_app(tmp_path, fake, screen)
    session = app.agent.scope.session
    mgr = app.agent.services.checkpoints
    assert mgr is not None

    # Turn 0 (index 0): edits a.txt from "one\n" -> "v2\n"
    session.append({"role": "user", "content": "edit to v2"})
    cp1 = mgr.snapshot("edit to v2", turn=1, msg_index=0)
    assert cp1 is not None
    session.log("checkpoint", **cp1.record())
    (repo / "a.txt").write_text("v2\n", encoding="utf-8")
    session.append({"role": "assistant", "content": "updated to v2"})

    # Turn 1 (index 2): edits a.txt from "v2\n" -> "v3\n"
    session.append({"role": "user", "content": "edit to v3"})
    cp2 = mgr.snapshot("edit to v3", turn=1, msg_index=2)
    assert cp2 is not None
    session.log("checkpoint", **cp2.record())
    (repo / "a.txt").write_text("v3\n", encoding="utf-8")
    session.append({"role": "assistant", "content": "updated to v3"})

    # Turn 2 (index 4): read-only turn (no checkpoint at or after index 4)
    session.append({"role": "user", "content": "explain changes"})
    session.append({"role": "assistant", "content": "changed a.txt"})

    # --- Scope (f): files-only on Turn 1 (choice #2 since newest first: [Turn 2, Turn 1, Turn 0]) ---
    fake._choices = ["2", "f"]
    await dispatch("/rewind", app)
    assert (repo / "a.txt").read_text(encoding="utf-8") == "v2\n"
    assert len(session.messages) == 6  # conversation untouched
    assert screen.prefilled == []      # no prefill for files-only
    step1_prompt, step1_choices, step1_default, _ = fake.choice_calls[0]
    assert step1_prompt == "選擇要回溯的回合"
    assert step1_default == "1"
    assert [c.label for c in step1_choices] == ["explain changes", "edit to v3", "edit to v2"]
    step2_prompt, step2_choices, step2_default, _ = fake.choice_calls[1]
    assert step2_prompt == "選擇回溯範圍"
    assert [c.key for c in step2_choices] == ["b", "c", "f"]
    assert step2_default == "b"
    undo_f = _undo_id(buf.getvalue())
    assert any(cp.id == undo_f and cp.undo for cp in mgr.list())

    # Restore v3 via undo checkpoint to prepare for next test
    await dispatch(f"/rewind {undo_f}", app)
    assert (repo / "a.txt").read_text(encoding="utf-8") == "v3\n"

    # --- Scope (c): conversation-only on Turn 2 (read-only turn -> only [c] offered, default "c") ---
    buf.truncate(0)
    buf.seek(0)
    fake.choice_calls.clear()
    fake._choices = ["1", "c"]
    await dispatch("/rewind", app)
    assert (repo / "a.txt").read_text(encoding="utf-8") == "v3\n"  # files untouched
    assert len(session.messages) == 4  # truncated before Turn 2 (index 4)
    assert screen.prefilled == ["explain changes"]
    _, ro_scopes, ro_default, _ = fake.choice_calls[1]
    assert [c.key for c in ro_scopes] == ["c"]
    assert ro_default == "c"

    # --- Scope (b): both conversation and files on Turn 1 (now choice #1) ---
    buf.truncate(0)
    buf.seek(0)
    fake.choice_calls.clear()
    fake._choices = ["1", "b"]
    await dispatch("/rewind", app)
    assert (repo / "a.txt").read_text(encoding="utf-8") == "v2\n"  # files restored to cp2
    assert len(session.messages) == 2  # conversation truncated before Turn 1 (index 2)
    assert screen.prefilled[-1] == "edit to v3"
    undo_b = _undo_id(buf.getvalue())
    assert any(cp.id == undo_b and cp.undo for cp in mgr.list())

    # Session.load (/resume) replays the rewound conversation AND preserves the undo checkpoint
    reloaded = Session.load(repo, session.id)
    assert len(reloaded.messages) == 2
    assert _unanswered(reloaded.messages) == []
    assert any(r["id"] == undo_b and r["undo"] is True for r in reloaded.checkpoint_records())


@pytest.mark.asyncio
async def test_interactive_rewind_standalone_checkpoint_when_no_user_turns(tmp_path: Path):
    fake = FakeInputLayer(choices=["1", "f"])
    repo, app, buf = _setup_rewind_repo_app(tmp_path, fake)
    mgr = app.agent.services.checkpoints
    assert mgr is not None

    cp = mgr.snapshot("pre-build", turn=0)
    assert cp is not None
    (repo / "a.txt").write_text("modified\n", encoding="utf-8")

    await dispatch("/rewind", app)
    assert (repo / "a.txt").read_text(encoding="utf-8") == "one\n"
    _, scope_choices, scope_default, _ = fake.choice_calls[1]
    assert [c.key for c in scope_choices] == ["f"]
    assert scope_default == "f"
    assert _undo_id(buf.getvalue()) > cp.id


@pytest.mark.asyncio
async def test_fullscreen_end_to_end_interactive_rewind_and_prefill(tmp_path: Path):
    repo = git_repo(tmp_path)
    async with Harness(repo) as h:
        app, buf = make_app(repo, input_layer=h.router)
        session = Session.create(repo, persist=True)
        mgr = CheckpointManager(repo)
        app.agent.scope.session = session
        app.agent.services.checkpoints = mgr

        session.append({"role": "user", "content": "first question"})
        session.append({"role": "assistant", "content": "first answer"})
        session.append({"role": "user", "content": "modify a.txt"})
        cp = mgr.snapshot("modify a.txt", turn=1, msg_index=2)
        assert cp is not None
        session.log("checkpoint", **cp.record())
        (repo / "a.txt").write_text("changed\n", encoding="utf-8")
        session.append({"role": "assistant", "content": "done"})

        task = asyncio.create_task(dispatch("/rewind", app))
        await until(lambda: h.screen.question is not None and h.screen.question.prompt == "選擇要回溯的回合")
        # Confirm default (1 = newest turn "modify a.txt")
        h.keys("\r")
        await until(lambda: h.screen.question is not None and h.screen.question.prompt == "選擇回溯範圍")
        # Confirm default ("b" = both conversation and files)
        h.keys("\r")
        await asyncio.wait_for(task, 5)

        assert (repo / "a.txt").read_text(encoding="utf-8") == "one\n"
        assert len(session.messages) == 2
        assert h.screen.input_area.text == "modify a.txt"
        assert _undo_id(buf.getvalue()) > cp.id
