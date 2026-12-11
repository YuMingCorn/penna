"""Behavioral tests for TUI Interaction Spec P0 (ADR 0010):
1. Pre-execution impact preview (Edit/Write bounded diff, full Bash command) & option order/default focus/guard.
2. Non-stealing Background Subagent Permission Queue when composer has a non-empty draft.
3. Keymap & slash command updates (Esc never clears draft, Ctrl+A start-of-line, Ctrl+Shift+A select-all, /select, /bg, /approve).
"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from penna.cli.app import make_permission_prompt
from penna.cli.commands import App, dispatch
from penna.cli.render import Renderer, render_approval_preview
from penna.cli.screen import CHOICE_GUARD_S, SHORTCUTS
from penna.runtime import events as ev
from penna.tools.files import _compute_edit, preview_file_change

from .helpers.input_layer import FakeInputLayer, make_app, make_console
from .helpers.screen import Harness, rule_text, until


def _plain(frags) -> str:
    return "".join(t for _, t in frags)


# ---- 1. Pre-execution impact preview (Edit / Write / Bash) -----------------


def test_preview_file_change_edit_is_readonly_and_bounded(tmp_path: Path):
    target = tmp_path / "sample.py"
    original = "\n".join(f"line_{i} = {i}" for i in range(1, 30)) + "\n"
    target.write_text(original, encoding="utf-8")

    old_block = "\n".join(f"line_{i} = {i}" for i in range(5, 25))
    new_block = "\n".join(f"line_{i} = {i * 10}" for i in range(5, 25))

    preview = preview_file_change(
        "Edit",
        {"file_path": "sample.py", "old_string": old_block, "new_string": new_block},
        tmp_path,
        max_lines=8,
    )
    assert preview is not None
    diff_text, omitted = preview
    lines = diff_text.splitlines()
    assert len(lines) == 8
    assert omitted > 0
    assert any(ln.startswith("@@") for ln in lines)
    assert any(ln.startswith("-line_5 = 5") for ln in lines)
    # Strictly read-only: file on disk is untouched
    assert target.read_text(encoding="utf-8") == original


def test_compute_edit_matches_exact_and_replace_all():
    res = _compute_edit("a = 1\na = 1\n", "a = 1", "a = 2", "x.py", replace_all=True)
    assert isinstance(res, tuple)
    edited, n_rep, _note = res
    assert edited == "a = 2\na = 2\n"
    assert n_rep == 2

    err = _compute_edit("a = 1\na = 1\n", "a = 1", "a = 2", "x.py", replace_all=False)
    assert isinstance(err, str) and err.startswith("Error:")


def test_preview_file_change_write_existing_new_and_delete(tmp_path: Path):
    # Delete memory
    deleted = preview_file_change("Write", {"file_path": "prefs.md", "delete": True}, tmp_path)
    assert deleted == ("刪除記憶檔：prefs.md", 0)

    # New file (does not exist yet)
    new_content = "\n".join(f"row {i}" for i in range(1, 20))
    new_preview = preview_file_change(
        "Write",
        {"file_path": "created.txt", "content": new_content},
        tmp_path,
        max_lines=5,
    )
    assert new_preview is not None
    text, omitted = new_preview
    assert text.splitlines() == [f"+row {i}" for i in range(1, 6)]
    assert omitted == 14
    assert not (tmp_path / "created.txt").exists()

    # Existing UTF-8 file
    existing = tmp_path / "existing.txt"
    existing.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    upd_preview = preview_file_change(
        "Write",
        {"file_path": "existing.txt", "content": "alpha\nBETA\ngamma\n"},
        tmp_path,
        max_lines=12,
    )
    assert upd_preview is not None
    diff_text, omitted2 = upd_preview
    assert "-beta" in diff_text and "+BETA" in diff_text
    assert omitted2 == 0
    assert existing.read_text(encoding="utf-8") == "alpha\nbeta\ngamma\n"


def test_render_approval_preview_edit_colored_and_omitted_and_fallback(tmp_path: Path):
    target = tmp_path / "app.py"
    target.write_text("\n".join(f"x{i} = {i}" for i in range(1, 30)) + "\n", encoding="utf-8")

    buf = io.StringIO()
    console = Console(file=buf, force_terminal=True, color_system="truecolor", width=120, highlight=False)
    req = ev.PermissionRequest(
        tool_call_id="e1",
        tool="Edit",
        args={
            "file_path": "app.py",
            "old_string": "\n".join(f"x{i} = {i}" for i in range(2, 24)),
            "new_string": "\n".join(f"x{i} = {i + 100}" for i in range(2, 24)),
        },
        reason="edit",
    )
    render_approval_preview(console, req, workdir=tmp_path)
    raw = buf.getvalue()
    assert "Edit(app.py)" in raw
    assert "@@" in raw
    assert "-x2 = 2" in raw
    assert "另 " in raw and "行" in raw
    assert "\x1b[" in raw  # ANSI colors applied

    # Fallback to fmt_args when old_string does not match
    buf2 = io.StringIO()
    console2 = Console(file=buf2, force_terminal=False, width=120, highlight=False)
    bad_req = ev.PermissionRequest(
        tool_call_id="e2",
        tool="Edit",
        args={"file_path": "missing.py", "old_string": "nope", "new_string": "yes"},
        reason="edit",
    )
    render_approval_preview(console2, bad_req, workdir=tmp_path)
    assert "Edit(" in buf2.getvalue() and "missing.py" in buf2.getvalue()


def test_render_approval_preview_bash_never_truncates_over_80_chars():
    long_cmd = (
        "python -m pytest tests/test_alpha.py tests/test_beta.py "
        "--maxfail=1 --tb=short -k 'very_long_test_selector_name_for_verification_beyond_eighty_chars_end_marker'"
    )
    assert len(long_cmd) > 120
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=100, highlight=False)
    req = ev.PermissionRequest(
        tool_call_id="b1",
        tool="Bash",
        args={"command": long_cmd, "cwd": "/repo/sub"},
        reason="run tests",
    )
    render_approval_preview(console, req)
    out = buf.getvalue()
    assert "Bash" in out
    assert "end_marker" in out
    assert long_cmd in out
    assert "cwd: /repo/sub" in out


def test_render_approval_preview_bash_falls_back_to_workdir_when_cwd_absent(tmp_path: Path):
    cmd = "python -m pytest tests/test_tui_p0.py -k 'bash_workdir_fallback_full_command_check'"
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=120, highlight=False)
    req = ev.PermissionRequest(
        tool_call_id="b2",
        tool="Bash",
        args={"command": cmd},
        reason="run tests",
    )
    render_approval_preview(console, req, workdir=tmp_path)
    out = buf.getvalue()
    assert cmd in out
    assert f"cwd: {tmp_path}" in out


# ---- 2. Permission choice order, default focus on 1. [y], guard ------------


@pytest.mark.asyncio
async def test_permission_prompt_order_and_default_focus_on_allow_never_always(tmp_path: Path):
    console, buf = make_console()
    fake = FakeInputLayer(choices=["y", "a"])
    req_with_sugg = ev.PermissionRequest(
        tool="Edit",
        tool_call_id="p1",
        args={"file_path": "a.txt", "old_string": "x", "new_string": "y"},
        reason="edit",
        suggestion=["Edit(./**)"],
        persist=True,
    )
    (tmp_path / "a.txt").write_text("x\n", encoding="utf-8")

    can_use_tool = make_permission_prompt(console, Renderer(console), fake, workdir=tmp_path)
    res1 = await can_use_tool(req_with_sugg)
    assert res1.allow is True and res1.remember is False

    _prompt, choices, default, allow_free = fake.choice_calls[0]
    assert [c.key for c in choices] == ["y", "a", "n"]
    assert choices[0].label == "允許"
    assert choices[1].label.startswith("一律允許")
    assert choices[2].label == "拒絕並輸入替代指示"
    assert default == "y"
    assert allow_free is True
    assert "-x" in buf.getvalue() and "+y" in buf.getvalue()

    # Protected / no-suggestion request omits [a] and still defaults to "y"
    req_no_sugg = ev.PermissionRequest(
        tool="Bash",
        tool_call_id="p2",
        args={"command": "rm -rf /tmp/demo"},
        reason="shell",
        suggestion=[],
    )
    fake2 = FakeInputLayer(choices=["y"])
    res2 = await make_permission_prompt(console, Renderer(console), fake2, workdir=tmp_path)(req_no_sugg)
    assert res2.allow is True
    _, choices2, default2, _ = fake2.choice_calls[0]
    assert [c.key for c in choices2] == ["y", "n"]
    assert default2 == "y"


@pytest.mark.asyncio
async def test_fullscreen_choice_numbering_default_focus_and_typeahead_guard(tmp_path: Path):
    now = [100.0]

    async with Harness(tmp_path, guard_s=CHOICE_GUARD_S, clock=lambda: now[0]) as h:
        console = Console(file=io.StringIO(), width=100)
        can_use_tool = make_permission_prompt(console, Renderer(console), h.router, workdir=tmp_path)
        req = ev.PermissionRequest(
            tool_call_id="g1",
            tool="Bash",
            args={"command": "echo hi"},
            reason="shell",
            suggestion=["Bash(echo *)"],
        )
        task = asyncio.create_task(can_use_tool(req))
        await until(lambda: h.screen.question is not None)

        # Default focus is on index 0 ("y"), never "a"
        assert h.screen.question.index == 0
        assert h.screen.question.choices[0].key == "y"

        # Numbered rows rendered in _choice_fragments
        rendered_menu = _plain(h.screen._choice_fragments())
        assert "1. [y] 允許" in rendered_menu
        assert "2. [a] 一律允許" in rendered_menu
        assert "3. [n] 拒絕並輸入替代指示" in rendered_menu

        # Typeahead guard: Enter before 0.5s is ignored
        now[0] += 0.1
        h.keys("\r")
        await asyncio.sleep(0.05)
        assert not task.done()

        # After 0.5s guard window, Enter confirms 1. [y] 允許
        now[0] += CHOICE_GUARD_S + 0.1
        h.keys("\r")
        res = await asyncio.wait_for(task, 5)
        assert res.allow is True and res.remember is False


# ---- 3. Non-stealing Background Subagent Permission Queue ------------------


@pytest.mark.asyncio
async def test_background_permission_defers_while_drafting_and_opens_on_clear(tmp_path: Path):
    async with Harness(tmp_path) as h:
        interrupts: list[int] = []
        h.router.on_interrupt = lambda: interrupts.append(1) or True
        console = Console(file=io.StringIO(), width=100)
        bg_prompt = make_permission_prompt(
            console, Renderer(console), h.router,
            interrupt_on_cancel=False, workdir=tmp_path, defer_when_drafting=True,
        )

        # User starts typing a draft
        h.keys("draft in progress")
        await until(lambda: h.screen.input_area.text == "draft in progress")

        # Background permission arrives: must NOT steal focus
        req = ev.PermissionRequest(
            agent="worker-1", tool_call_id="bg1", tool="Bash",
            args={"command": "pytest -q"}, reason="bg",
        )
        task = asyncio.create_task(bg_prompt(req))
        await until(lambda: h.screen.ui.store.get().pending_approvals == 1)

        assert h.screen.question is None
        assert not task.done()
        assert "待核准 1 (Alt+A)" in _plain(h.screen._status_fragments())
        assert "待核准 1 件（清空輸入或按 Alt+A 處理）" in rule_text(h.screen)

        # User can keep typing without losing characters
        h.keys(" more")
        await until(lambda: h.screen.input_area.text == "draft in progress more")
        assert h.screen.question is None

        # Clearing draft via Ctrl+C automatically opens the deferred approval
        h.keys("\x03")
        await until(lambda: h.screen.question is not None)
        assert h.screen.ui.store.get().pending_approvals == 0

        # Esc cancels only this background approval, does NOT interrupt foreground
        h.keys("\x1b")
        res = await asyncio.wait_for(task, 5)
        assert res.allow is False
        assert interrupts == []


@pytest.mark.asyncio
async def test_alt_a_opens_one_deferred_approval_and_preserves_draft(tmp_path: Path):
    async with Harness(tmp_path) as h:
        console = Console(file=io.StringIO(), width=100)
        lock = asyncio.Lock()
        bg_prompt = make_permission_prompt(
            console, Renderer(console), h.router, lock,
            interrupt_on_cancel=False, workdir=tmp_path, defer_when_drafting=True,
        )

        # Alt+A when none pending shows dim notice
        h.keys("\x1ba")
        await until(lambda: "沒有待核准" in h.screen.notice)

        # User types draft
        h.keys("keep my draft")
        await until(lambda: h.screen.input_area.text == "keep my draft")

        # Two background approvals arrive while drafting
        req1 = ev.PermissionRequest(agent="w1", tool_call_id="b1", tool="Bash", args={"command": "echo 1"}, reason="r")
        req2 = ev.PermissionRequest(agent="w2", tool_call_id="b2", tool="Bash", args={"command": "echo 2"}, reason="r")
        t1 = asyncio.create_task(bg_prompt(req1))
        t2 = asyncio.create_task(bg_prompt(req2))
        await until(lambda: h.screen.ui.store.get().pending_approvals == 2)
        assert h.screen.question is None

        # Alt+A opens ONLY the first one; second stays deferred while draft is preserved
        h.keys("\x1ba")
        await until(lambda: h.screen.question is not None)
        assert h.screen.ui.store.get().pending_approvals == 1

        # Approve first with "1"
        h.keys("1")
        r1 = await asyncio.wait_for(t1, 5)
        assert r1.allow is True

        # Draft is restored intact; second approval is STILL deferred and did not steal focus
        await until(lambda: h.screen.input_area.text == "keep my draft")
        await asyncio.sleep(0.05)
        assert h.screen.question is None
        assert not t2.done()
        assert h.screen.ui.store.get().pending_approvals == 1

        # Alt+A again opens the second approval
        h.keys("\x1ba")
        await until(lambda: h.screen.question is not None)
        h.keys("y")
        r2 = await asyncio.wait_for(t2, 5)
        assert r2.allow is True
        await until(lambda: h.screen.input_area.text == "keep my draft")
        assert h.screen.ui.store.get().pending_approvals == 0


# ---- 4. Keymap updates: Esc never clears draft, Ctrl+A start-of-line -------


@pytest.mark.asyncio
async def test_esc_never_clears_draft_and_ctrl_a_moves_to_line_start(tmp_path: Path):
    async with Harness(tmp_path) as h:
        h.keys("hello world")
        await until(lambda: h.screen.input_area.text == "hello world")

        # Single and double Esc must NEVER clear typed draft
        h.keys("\x1b")
        await asyncio.sleep(0.15)
        h.keys("\x1b")
        await asyncio.sleep(0.15)
        assert h.screen.input_area.text == "hello world"
        assert "清空輸入" not in h.screen.notice

        # Ctrl+A moves cursor to beginning of line without deleting text
        h.keys("\x01")
        await until(lambda: h.screen.input_area.buffer.cursor_position == 0)
        assert h.screen.input_area.text == "hello world"
        h.keys("say ")
        await until(lambda: h.screen.input_area.text == "say hello world")

        # Ctrl+Shift+A (kitty CSI u) still selects all text
        h.keys("\x1b[97;6u\x7f")
        await until(lambda: h.screen.input_area.text == "")

    keys_map = dict(SHORTCUTS)
    assert "按兩次清空" not in keys_map["Esc"]
    assert "Alt+A" in keys_map
    assert any("Ctrl+A" in k and "行首" in d for k, d in SHORTCUTS)
    assert any("Ctrl+Shift+A" in k and "全選" in d for k, d in SHORTCUTS)


# ---- 5. Slash commands: /select, /bg, /approve -----------------------------


@pytest.mark.asyncio
async def test_slash_commands_select_bg_and_approve(tmp_path: Path):
    app, buf = make_app(tmp_path)

    # Without a screen: graceful notices
    await dispatch("/select", app)
    assert "全螢幕" in buf.getvalue()
    buf.truncate(0)
    buf.seek(0)

    await dispatch("/approve", app)
    assert "沒有待核准" in buf.getvalue()
    buf.truncate(0)
    buf.seek(0)

    # /bg delegates to agent.background_foreground_subagents()
    app.agent.background_foreground_subagents = lambda: ["sub_1", "sub_2"]  # type: ignore[method-assign]
    await dispatch("/bg", app)
    assert "sub_1" in buf.getvalue() and "sub_2" in buf.getvalue()
    buf.truncate(0)
    buf.seek(0)

    app.agent.background_foreground_subagents = lambda: []  # type: ignore[method-assign]
    await dispatch("/bg", app)
    assert "沒有執行中的前景子代理" in buf.getvalue()
    buf.truncate(0)
    buf.seek(0)

    # With a real FullScreen attached via input_layer
    async with Harness(tmp_path) as h:
        app_with_screen = App(
            console=app.console,
            agent=app.agent,
            renderer=app.renderer,
            cfg=app.cfg,
            input_layer=h.router,
        )

        # /select toggles select mode on and back off
        assert h.screen.select_mode is False
        await dispatch("/select", app_with_screen)
        assert h.screen.select_mode is True
        await dispatch("/select", app_with_screen)
        assert h.screen.select_mode is False

        # /approve wakes a deferred background approval even while draft is non-empty
        console = Console(file=io.StringIO(), width=100)
        bg_prompt = make_permission_prompt(
            console, Renderer(console), h.router,
            interrupt_on_cancel=False, workdir=tmp_path, defer_when_drafting=True,
        )
        h.keys("my draft")
        await until(lambda: h.screen.input_area.text == "my draft")
        req = ev.PermissionRequest(agent="w1", tool_call_id="a1", tool="Bash", args={"command": "echo ok"}, reason="r")
        task = asyncio.create_task(bg_prompt(req))
        await until(lambda: h.screen.ui.store.get().pending_approvals == 1)

        await dispatch("/approve", app_with_screen)
        await until(lambda: h.screen.question is not None)
        h.keys("y")
        res = await asyncio.wait_for(task, 5)
        assert res.allow is True
        await until(lambda: h.screen.input_area.text == "my draft")
