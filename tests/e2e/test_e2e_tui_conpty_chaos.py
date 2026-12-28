"""Real ConPTY full-screen TUI E2E & chaos tests (ADR 0016).

Every test spawns a real full-screen `penna` inside a real pseudo-terminal (Windows ConPTY / POSIX pty)
against a real loopback `TuiModelServer`, reading rendered screen cells through pyte.
All tests in this module are marked `@pytest.mark.e2e_tui`.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from ..terminal.keys import BACKSPACE, DOWN, ESC, LEFT, RIGHT, UNKNOWN_CSI, UP
from ..terminal.penna_app import prompt_text
from .harness import API_KEY, Turn, fail, message_text, say, use
from .tui_support import (
    TuiModelServer,
    ask,
    compact,
    history_tally,
    locate,
    open_tui,
    rows_after,
    run_command,
    seed_history,
    submit,
    wait_answered,
)

pytestmark = [pytest.mark.e2e_tui, pytest.mark.terminal]

SHIFT_TAB = "\x1b[Z"
TAB = "\t"


# ---- Helpers -------------------------------------------------------------------------------------------------------

def _make_pack(
    root: Path,
    *,
    name: str,
    skills: dict[str, tuple[str, str]] | None = None,
    with_hooks: bool = False,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin").mkdir(exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0", "description": f"{name} pack"}),
        encoding="utf-8",
    )
    for sname, (sdesc, sbody) in (skills or {}).items():
        sdir = root / "skills" / sname
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(f"---\nname: {sname}\ndescription: {sdesc}\n---\n\n{sbody}\n", encoding="utf-8")
    if with_hooks:
        (root / "hooks").mkdir(exist_ok=True)
        (root / "hooks" / "hooks.json").write_text(
            json.dumps({"hooks": {"PreToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": "echo hi"}]}]}}),
            encoding="utf-8",
        )
    return root


def _make_local_marketplace(root: Path, mkt_name: str, pack_name: str) -> Path:
    _make_pack(root / "packs" / pack_name, name=pack_name, skills={"check": ("Check skill", "Check body.")})
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": mkt_name,
            "plugins": [{"name": pack_name, "version": "1.0.0", "description": "Demo entry", "source": f"packs/{pack_name}"}],
        }),
        encoding="utf-8",
    )
    return root


def _submit_long(term, text: str, timeout: float = 10.0) -> None:
    """Send a command that may wrap across prompt rows or change the prompt badge (e.g. `!Shell`), then press Enter."""
    term.send(text)
    tail = text[-20:] if len(text) > 20 else text
    term.wait_until(lambda: tail in "".join(term.screen_lines()[-6:]), timeout, f"tail {tail!r} in prompt area")
    term.send("\r")


def _status_bar(term) -> str:
    return term.screen_lines()[-1]


def _wait_idle_status(term, timeout: float = 15.0) -> None:
    term.wait_until(
        lambda: ("閒置" in _status_bar(term) or "idle" in _status_bar(term))
        and "處理中" not in _status_bar(term)
        and "回覆中" not in term.screen_text(),
        timeout,
        "status bar returning to idle",
    )


# ====================================================================================================================
# Section 1: Core slash commands & 40-row viewport geometry (14 cases)
# ====================================================================================================================

def test_tui_help_renders_and_scrolls_across_40_row_viewport(tmp_path: Path):
    with TuiModelServer([]) as server:
        with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
            run_command(term, "/help", "輸入框空白時離開", echo=False)
            bottom_screen = term.screen_text()
            assert "輸入框空白時離開" in bottom_screen, term.dump()
            for cmd in ("/mode", "/plugins"):
                assert cmd in bottom_screen, f"{cmd} missing from bottom of /help\n{term.dump()}"
            # Scroll up through the 69-line /help output to verify top header & middle commands render cleanly
            seen = [bottom_screen]
            for _ in range(4):
                term.send("\x1b[5~")  # PageUp
                time.sleep(0.15)
                seen.append(term.screen_text())
            combined = "\n".join(seen)
            assert "指令：" in combined, f"/help header unreachable via PageUp!\n{term.dump()}"
            for cmd in ("/clear", "/compact", "/mode", "/plugins", "/skills", "/tasks", "/context", "/recap"):
                assert cmd in combined, f"{cmd} missing from /help\n{term.dump()}"


@pytest.mark.parametrize("case", ["lists_project_skill", "show_single_skill_body", "unknown_skill_recovers"])
def test_tui_skills_command_matrix(tmp_path: Path, case: str):
    work = tmp_path / "work"
    sk = work / ".penna" / "skills" / "house-style"
    sk.mkdir(parents=True)
    (sk / "SKILL.md").write_text("---\nname: house-style\ndescription: House style rules\n---\nHOUSE-STYLE-SECRET-LINE\n", encoding="utf-8")

    with TuiModelServer([say("ALIVE-AFTER-SKILLS")] if case == "unknown_skill_recovers" else []) as server:
        with open_tui(work, server, memory_extraction=False) as term:
            if case == "lists_project_skill":
                run_command(term, "/skills", "house-style", echo=False)
            elif case == "show_single_skill_body":
                run_command(term, "/skills house-style", "HOUSE-STYLE-SECRET-LINE", echo=False)
            else:
                run_command(term, "/skills no-such-skill-xyz", "找不到 Skill", echo=False)
                ask(term, "still alive?")
                assert locate(term, "ALIVE-AFTER-SKILLS") is not None, term.dump()


@pytest.mark.parametrize("case", ["mode_plan", "mode_accept_edits", "mode_bypass", "mode_invalid_recovers", "shift_tab_cycles_mode"])
def test_tui_mode_command_and_shift_tab_cycling(tmp_path: Path, case: str):
    with TuiModelServer([say("MODE-OK")] if case == "mode_invalid_recovers" else []) as server:
        with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
            if case == "mode_plan":
                run_command(term, "/mode plan", "plan", echo=True)
                term.wait_until(lambda: "plan" in _status_bar(term), 10, "plan in status bar")
            elif case == "mode_accept_edits":
                run_command(term, "/mode acceptEdits", "acceptEdits", echo=True)
                term.wait_until(lambda: "acceptEdits" in _status_bar(term), 10, "acceptEdits in status bar")
            elif case == "mode_bypass":
                run_command(term, "/mode bypassPermissions", "bypassPermissions", echo=True)
                term.wait_until(lambda: "bypassPermissions" in _status_bar(term), 10, "bypassPermissions in status bar")
            elif case == "mode_invalid_recovers":
                submit(term, "/mode bogus_mode_999", echo=True)
                term.wait_for("模式", 10)
                ask(term, "check recovery")
                assert locate(term, "MODE-OK") is not None, term.dump()
            else:
                before = _status_bar(term)
                term.send(SHIFT_TAB)
                term.wait_until(lambda: _status_bar(term) != before, 10, "Shift+Tab to cycle mode in status bar")
                after = _status_bar(term)
                assert any(m in after for m in ("acceptEdits", "plan", "auto", "bypassPermissions", "default")), term.dump()


@pytest.mark.parametrize("case", ["context_breakdown", "recap_empty_conversation", "recap_after_turn", "tasks_seeded_list"])
def test_tui_context_recap_tasks_and_clear_commands(tmp_path: Path, case: str):
    from .agent_helpers import task_dir

    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    if case == "tasks_seeded_list":
        tdir = task_dir(work, home=home)
        tdir.mkdir(parents=True)
        (tdir / "1.json").write_text(json.dumps({"id": "1", "subject": "Seeded TUI Task", "status": "pending"}), encoding="utf-8")

    script = (
        [say("First turn answer."), say("## 目標與主題\n- 測試摘要\n## 已完成的動作\n- 無\n## 決策與修改的檔案\n- 無\n## 未完成任務\n- 無\n## 下一步\n- 無")]
        if case == "recap_after_turn"
        else []
    )
    with TuiModelServer(script) as server:
        with open_tui(work, server, home=home, memory_extraction=False) as term:
            if case == "context_breakdown":
                run_command(term, "/context", "系統提示", echo=False)
            elif case == "recap_empty_conversation":
                run_command(term, "/recap", "還沒有對話可以摘要", echo=False)
            elif case == "recap_after_turn":
                ask(term, "hello recap")
                run_command(term, "/recap", "對話摘要（Recap）", echo=False)
                assert locate(term, "測試摘要") is not None, term.dump()
            else:
                run_command(term, "/tasks", "Seeded TUI Task", echo=False)


# ====================================================================================================================
# Section 2: /plugins interactive 4-tab panel & subcommands (12 cases)
# ====================================================================================================================

@pytest.mark.parametrize(
    ("right_steps", "expected_marker", "expected_body"),
    [
        (0, "[Installed]", "navpack"),
        (1, "[Discover]", "Marketplace"),
        (2, "[Marketplaces]", "尚未加入任何 Marketplace"),
        (3, "[Errors]", None),
    ],
    ids=["tab-1-installed", "tab-2-discover", "tab-3-marketplaces", "tab-4-errors"],
)
def test_tui_plugins_panel_4_tab_navigation_and_esc_close(
    tmp_path: Path, right_steps: int, expected_marker: str, expected_body: str | None
):
    home = tmp_path / "home"
    _make_pack(home / ".penna" / "plugins" / "navpack", name="navpack", skills={"s": ("S desc", "body")}, with_hooks=True)

    with TuiModelServer([]) as server:
        with open_tui(tmp_path / "work", server, home=home, memory_extraction=False) as term:
            submit(term, "/plugins", echo=False)
            term.wait_for("[Installed]", 15)
            term.wait_for("[檢視] [停用] [授權] [更新] [移除]", 10)
            assert locate(term, "navpack") is not None, term.dump()

            # Move focus from body -> toolbar -> tabs via pure D-pad
            term.send(UP + UP)
            term.wait_until(
                lambda: any(line.startswith("❯") and "Plugin Packs" in line for line in term.screen_lines()),
                10,
                "tabs zone focused",
            )
            if right_steps:
                term.send(RIGHT * right_steps)
            term.wait_for(expected_marker, 10)
            if expected_body is not None:
                term.wait_for(expected_body, 10)
            else:
                term.wait_until(
                    lambda: "無警告或錯誤" in term.screen_text() or any(line.startswith("  [") for line in term.screen_lines()),
                    10,
                    "errors tab body content",
                )
            term.wait_stable(0.3)

            # Under ADR 0012, Esc closes directly from any tab without a silent tab jump
            term.send(ESC)
            term.wait_until(
                lambda: locate(term, "Plugin Packs") is None and locate(term, "[重新整理]") is None,
                10,
                "plugins panel to close",
            )


@pytest.mark.parametrize("action", ["trust_confirm_y", "trust_cancel_n", "toggle_disable_enter", "detail_tab_and_esc"])
def test_tui_plugins_panel_trust_toggle_and_detail_navigation(tmp_path: Path, action: str):
    home = tmp_path / "home"
    _make_pack(home / ".penna" / "plugins" / "actpack", name="actpack", skills={"run": ("Run skill", "body")}, with_hooks=True)

    with TuiModelServer([]) as server:
        with open_tui(tmp_path / "work", server, home=home, memory_extraction=False) as term:
            submit(term, "/plugins", echo=False)
            strip = "[檢視] [停用] [授權] [更新] [移除]"
            term.wait_for(strip, 15)
            term.wait_stable(0.3)

            if action == "trust_confirm_y":
                term.send(RIGHT * 2 + "\r")                             # focus [授權], open in-place confirm pair
                term.wait_for("[確認授權] [取消]", 10)
                term.send(LEFT + "\r")                                  # default is [取消]; Left -> [確認授權]
                term.wait_for("已授權啟用", 10)
                term.send(ESC)
                term.wait_until(lambda: locate(term, "Plugin Packs") is None, 10, "panel close")
                saved = json.loads((home / ".penna" / "settings.json").read_text(encoding="utf-8"))
                assert "actpack" in saved.get("approvedPluginExec", [])
            elif action == "trust_cancel_n":
                term.send(RIGHT * 2 + "\r")                             # focus [授權], open in-place confirm pair
                term.wait_for("[確認授權] [取消]", 10)
                term.send("\r")                                         # default focus is [取消] -> cancels safely
                term.wait_for("已取消授權變更", 10)
                term.wait_for(strip, 10)
                term.send(ESC)
                term.wait_until(lambda: locate(term, "Plugin Packs") is None, 10, "panel close")
                saved = json.loads((home / ".penna" / "settings.json").read_text(encoding="utf-8"))
                assert "actpack" not in saved.get("approvedPluginExec", [])
            elif action == "toggle_disable_enter":
                term.send(RIGHT + "\r")                                 # focus [停用], toggle immediately
                term.wait_for("已停用 Plugin Pack actpack", 10)
                term.send(ESC)
                term.wait_until(lambda: locate(term, "Plugin Packs") is None, 10, "panel close")
                saved = json.loads((home / ".penna" / "settings.json").read_text(encoding="utf-8"))
                assert "actpack" in saved.get("disabledPlugins", [])
            else:
                term.send("\r")                                         # default focus is [檢視] -> open detail view
                term.wait_for("詳情：actpack", 10)
                term.send(ESC)                                          # Esc returns from detail view to list
                term.wait_for(strip, 10)
                term.send(ESC)                                          # second Esc closes panel
                term.wait_until(lambda: locate(term, "Plugin Packs") is None, 10, "panel close")


@pytest.mark.parametrize("case", ["plugins_list", "plugins_trust_and_untrust", "plugins_install_project_scope", "plugins_marketplace_add_and_list"])
def test_tui_plugins_slash_subcommands_install_trust_marketplace(tmp_path: Path, case: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    src_pack = _make_pack(tmp_path / "src_pack", name="tuiplug", skills={"go": ("Go skill", "GO-BODY")}, with_hooks=True)
    mkt_dir = _make_local_marketplace(tmp_path / "mkt_src", "tui-mkt", "mktplug")

    if case in ("plugins_list", "plugins_trust_and_untrust"):
        _make_pack(home / ".penna" / "plugins" / "tuiplug", name="tuiplug", skills={"go": ("Go skill", "GO-BODY")}, with_hooks=True)

    with TuiModelServer([]) as server:
        with open_tui(work, server, home=home, memory_extraction=False) as term:
            if case == "plugins_list":
                run_command(term, "/plugins list", "tuiplug", echo=False)
            elif case == "plugins_trust_and_untrust":
                run_command(term, "/plugins trust tuiplug", "已授權啟用", echo=False)
                saved = json.loads((home / ".penna" / "settings.json").read_text(encoding="utf-8"))
                assert "tuiplug" in saved.get("approvedPluginExec", [])
                run_command(term, "/plugins untrust tuiplug", "已撤銷授權", echo=False)
                saved2 = json.loads((home / ".penna" / "settings.json").read_text(encoding="utf-8"))
                assert "tuiplug" not in saved2.get("approvedPluginExec", [])
            elif case == "plugins_install_project_scope":
                _submit_long(term, f"/plugins install \"{src_pack.as_posix()}\" --scope project")
                term.wait_for("已安裝 Plugin Pack tuiplug", 15)
                assert (work / ".penna" / "plugins" / "tuiplug" / "skills" / "go" / "SKILL.md").is_file()
            else:
                _submit_long(term, f"/plugins marketplace add \"{mkt_dir.as_posix()}\"")
                term.wait_for("已加入 Marketplace tui-mkt", 15)
                run_command(term, "/plugins marketplace list", "tui-mkt", echo=False)


# ====================================================================================================================
# Section 3: Compaction, /clear, history & persistence (6 cases)
# ====================================================================================================================

@pytest.mark.parametrize("case", ["compact_picker_succeeds", "clear_resets_transcript_and_context"])
def test_tui_compact_picker_and_clear_reset(tmp_path: Path, case: str):
    if case == "compact_picker_succeeds":
        long_reply = "\n".join(f"Detailed line {i:03d}: " + ("alpha beta gamma delta " * 4) for i in range(60))
        script = [
            say(long_reply),
            say("COMPACT-SUMMARY-OK: concise summary."),
            say("After compact OK."),
        ]
        with TuiModelServer(script) as server:
            with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
                ask(term, "tell me a detailed answer")
                compact(term)
                ask(term, "continue")
                assert locate(term, "After compact OK.") is not None, term.dump()
                assert "COMPACT-SUMMARY-OK" in message_text(server.requests[-1].messages[1])
    else:
        with TuiModelServer([say("OLD-REPLY-MARKER"), say("FRESH-REPLY-MARKER")]) as server:
            with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
                ask(term, "old question")
                assert locate(term, "OLD-REPLY-MARKER") is not None
                run_command(term, "/clear", "Welcome to penna", echo=False)
                assert locate(term, "OLD-REPLY-MARKER") is None, term.dump()
                ask(term, "new question")
                assert locate(term, "FRESH-REPLY-MARKER") is not None
                assert [m["role"] for m in server.requests[-1].messages] == ["system", "user"]


@pytest.mark.parametrize("case", ["history_tally_increments", "up_arrow_recalls_seeded_history", "emoji_special_chars_prompt", "session_command_shows_jsonl"])
def test_tui_session_history_and_mode_recovery(tmp_path: Path, case: str):
    home = tmp_path / "home"
    if case == "up_arrow_recalls_seeded_history":
        seed_history(home, ["older prompt one", "latest prompt two"])
        with TuiModelServer([]) as server:
            with open_tui(tmp_path / "work", server, home=home, memory_extraction=False) as term:
                assert history_tally(term) == "2/2 history", term.dump()
                term.send(UP)
                term.wait_until(lambda: prompt_text(term) == "latest prompt two", 10, "up arrow recalls latest")
                term.send(UP)
                term.wait_until(lambda: prompt_text(term) == "older prompt one", 10, "second up recalls older")
        return

    if case == "session_command_shows_jsonl":
        with TuiModelServer([say("saved")]) as server:
            with open_tui(tmp_path / "work", server, home=home, memory_extraction=False) as term:
                ask(term, "create session file")
                run_command(term, "/session", ".jsonl", echo=False)
        return

    if case == "history_tally_increments":
        with TuiModelServer([say("R1"), say("R2")]) as server:
            with open_tui(tmp_path / "work", server, home=home, memory_extraction=False) as term:
                assert history_tally(term) == "0/0 history"
                ask(term, "first msg")
                assert history_tally(term) == "1/1 history"
                ask(term, "second msg")
                assert history_tally(term) == "2/2 history"
    else:
        tricky = "Test 'single' \"double\" <x> \\y/ ★ 繁體"
        with TuiModelServer([say("ECHO-OK ★")]) as server:
            with open_tui(tmp_path / "work", server, home=home, memory_extraction=False) as term:
                ask(term, tricky)
                assert locate(term, "ECHO-OK") is not None, term.dump()
                assert message_text(server.requests[0].messages_of("user")[-1]).endswith(tricky)


# ====================================================================================================================
# Section 4: Destructive ConPTY chaos & concurrency (10 cases)
# ====================================================================================================================

@pytest.mark.parametrize("double_esc", [False, True], ids=["single-esc-mid-stream", "double-esc-mid-stream"])
def test_tui_mid_stream_esc_interrupt_flips_busy_back_to_idle_and_recovers(tmp_path: Path, double_esc: bool):
    script = [
        say("Streaming slowly word by word so Esc catches it right in the middle of output."),
        say("RECOVERED-AFTER-ESC"),
    ]
    with TuiModelServer(script, hold=(1,), pause=0.02) as server:
        with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
            submit(term, "start slow stream")
            term.wait_for("Streaming slowly", 25)
            term.wait_until(
                lambda: "回覆中" in term.screen_text() or "處理中" in _status_bar(term),
                10,
                "busy indicator during stream",
            )

            term.send(ESC)
            if double_esc:
                time.sleep(0.08)
                term.send(ESC)
            term.wait_until(lambda: any(row.startswith("· 已中斷") for row in term.screen_lines()), 10, "interrupt line")
            _wait_idle_status(term, 10)
            term.wait_stable(0.4)

            ask(term, "next prompt after esc")
            assert locate(term, "RECOVERED-AFTER-ESC") is not None, term.dump()
            _wait_idle_status(term, 10)


def test_tui_mid_tool_bash_esc_interrupt_cancels_and_recovers(tmp_path: Path):
    py = Path(sys.executable).as_posix()
    script = [
        use("Bash", {"command": f'"{py}" -c "import time; time.sleep(25)"'}),
        say("AFTER-TOOL-ESC"),
    ]
    with TuiModelServer(script, strict=False) as server:
        with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
            run_command(term, "/mode bypassPermissions", "bypassPermissions", echo=False)
            submit(term, "run long bash")
            term.wait_until(
                lambda: "Bash" in term.screen_text() or "處理中" in _status_bar(term),
                15,
                "Bash tool executing",
            )
            time.sleep(0.6)
            term.send(ESC)
            term.wait_until(lambda: any(row.startswith("· 已中斷") for row in term.screen_lines()), 15, "interrupt line")
            _wait_idle_status(term, 10)

            run_command(term, "/help", "輸入框空白時離開", echo=False)


@pytest.mark.parametrize("chaos_kind", ["shift_tab_spam", "arrow_key_spam", "unknown_csi_and_esc_burst", "rapid_triple_clear"])
def test_tui_rapid_shift_tab_and_arrow_key_spam_chaos(tmp_path: Path, chaos_kind: str):
    with TuiModelServer([say("SURVIVED-CHAOS")]) as server:
        with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
            if chaos_kind == "shift_tab_spam":
                for _ in range(12):
                    term.send(SHIFT_TAB)
                    time.sleep(0.02)
            elif chaos_kind == "arrow_key_spam":
                seq = (UP, DOWN, LEFT, RIGHT) * 5
                for k in seq:
                    term.send(k)
                    time.sleep(0.01)
            elif chaos_kind == "unknown_csi_and_esc_burst":
                for _ in range(8):
                    term.send(UNKNOWN_CSI + ESC + BACKSPACE)
                    time.sleep(0.02)
            else:
                for _ in range(3):
                    run_command(term, "/clear", "Welcome to penna", echo=False)

            term.wait_stable(0.4)
            ask(term, "are you still responsive?")
            assert locate(term, "SURVIVED-CHAOS") is not None, term.dump()


def test_tui_three_simultaneous_instances_sharing_heavy_memory_and_stale_lock(tmp_path: Path):
    work = tmp_path / "shared_work"
    home = tmp_path / "shared_home"
    mem_dir = tmp_path / "shared_memory"
    work.mkdir(parents=True)
    mem_dir.mkdir(parents=True)

    # Seed heavy memory directory (30 topic files) + stale .index.lock file
    for i in range(30):
        (mem_dir / f"topic_{i:02d}.md").write_text(
            f"---\nname: topic {i:02d}\ndescription: Heavy memory item {i:02d}\ntype: project\n---\nDetail line {i:02d}\n",
            encoding="utf-8",
        )
    (mem_dir / ".index.lock").write_text("stale-lock-payload\n", encoding="utf-8")
    (home / ".penna").mkdir(parents=True, exist_ok=True)
    (home / ".penna" / "settings.json").write_text(
        json.dumps({
            "autoMemoryDirectory": str(mem_dir),
            "config": {"memory_extraction": False, "memory_recall": "keyword"},
        }),
        encoding="utf-8",
    )

    barrier = threading.Barrier(3)

    def _launch_one(idx: int) -> tuple[int, bool]:
        with TuiModelServer([say(f"INST-{idx}-OK")]) as srv:
            barrier.wait(timeout=15)
            with open_tui(work, srv, home=home, memory_extraction=False, timeout=45.0) as term:
                ask(term, f"ping {idx}", timeout=30.0)
                ok = locate(term, f"INST-{idx}-OK") is not None
                term.send("/exit\r")
                rc = term.wait_exit(20)
                return rc, ok

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(_launch_one, (1, 2, 3)))

    assert all(rc == 0 and ok for rc, ok in results), f"3-instance chaos failed: {results}"


@pytest.mark.parametrize("case", ["http_400_recovers", "unknown_slash_cmd_recovers"])
def test_tui_error_recovery_after_http_400_and_malformed_slash(tmp_path: Path, case: str):
    if case == "http_400_recovers":
        script = [fail(400, "simulated 400 error"), say("RECOVERED-400")]
        with TuiModelServer(script) as server:
            with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
                submit(term, "trigger error")
                term.wait_until(
                    lambda: "400" in term.screen_text() or "錯誤" in term.screen_text() or "error" in term.screen_text().lower(),
                    20,
                    "400 error shown",
                )
                _wait_idle_status(term, 10)
                ask(term, "try again")
                assert locate(term, "RECOVERED-400") is not None, term.dump()
    else:
        with TuiModelServer([say("RECOVERED-SLASH")]) as server:
            with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
                run_command(term, "/not_a_real_command_xyz", "未知指令", echo=False)
                ask(term, "still works")
                assert locate(term, "RECOVERED-SLASH") is not None, term.dump()


# ====================================================================================================================
# Section 5: Inline shell escape `!` & slash completion colon-split ranking (10 cases)
# ====================================================================================================================

@pytest.mark.parametrize(
    "case",
    ["echo_injects_context", "bare_bang_prints_usage", "nonzero_exit_displays_and_recovers", "quotes_and_unicode_shell", "secret_redacted_in_shell_context"],
)
def test_tui_inline_shell_escape_matrix(tmp_path: Path, case: str):
    py = Path(sys.executable).as_posix()

    if case == "echo_injects_context":
        with TuiModelServer([say("SAW-SHELL-OUTPUT")]) as server:
            with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
                _submit_long(term, "!echo SHELL-ESCAPE-TOKEN-88")
                term.wait_for("SHELL-ESCAPE-TOKEN-88", 15)
                _wait_idle_status(term, 10)
                ask(term, "what did shell print?")
                assert locate(term, "SAW-SHELL-OUTPUT") is not None, term.dump()
                user_msgs = "\n".join(message_text(m) for m in server.requests[0].messages_of("user"))
                assert "<user-shell-command>" in user_msgs and "SHELL-ESCAPE-TOKEN-88" in user_msgs
    elif case == "bare_bang_prints_usage":
        with TuiModelServer([]) as server:
            with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
                _submit_long(term, "!")
                term.wait_for("用法：!<指令>", 10)
    elif case == "nonzero_exit_displays_and_recovers":
        with TuiModelServer([say("OK-AFTER-FAIL")]) as server:
            with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
                _submit_long(term, f'!"{py}" -c "import sys; print(\'BOOM-4\'); sys.exit(4)"')
                term.wait_for("[exit code 4]", 15)
                _wait_idle_status(term, 10)
                ask(term, "continue after fail")
                assert locate(term, "OK-AFTER-FAIL") is not None, term.dump()
    elif case == "quotes_and_unicode_shell":
        with TuiModelServer([]) as server:
            with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
                _submit_long(term, f'!"{py}" -c "print(\'SHELL-UTF8-OK\')"')
                term.wait_for("SHELL-UTF8-OK", 15)
    else:
        with TuiModelServer([say("CLEAN")]) as server:
            with open_tui(tmp_path / "work", server, memory_extraction=False) as term:
                _submit_long(term, "!echo OPENAI_API_KEY=sk-secretvalue1234567890")
                term.wait_for("!Shell", 15)
                _wait_idle_status(term, 10)
                ask(term, "check redacted")
                user_msgs = "\n".join(message_text(m) for m in server.requests[0].messages_of("user"))
                assert "sk-secretvalue1234567890" not in user_msgs


@pytest.mark.parametrize(
    ("typed", "expected_in_menu", "tab_completes_to"),
    [
        ("/hel", "/help", "/help"),
        ("/rev", "/alpha:review", "/alpha:review"),
        ("/mod", "/mode", "/mode"),
        ("/skil", "/skills", "/skills"),
        ("/zzzz_nomatch", None, None),
    ],
    ids=["complete-help", "colon-split-leaf-review", "complete-mode", "complete-skills", "no-match-backspace-recovery"],
)
def test_tui_slash_completion_and_colon_split_prefix_ranking(
    tmp_path: Path, typed: str, expected_in_menu: str | None, tab_completes_to: str | None
):
    home = tmp_path / "home"
    _make_pack(
        home / ".penna" / "plugins" / "alpha",
        name="alpha",
        skills={"review": ("Review code diffs", "REVIEW-BODY"), "audit": ("Audit security", "AUDIT-BODY")},
    )

    with TuiModelServer([]) as server:
        with open_tui(tmp_path / "work", server, home=home, memory_extraction=False) as term:
            term.send(typed)
            term.wait_until(lambda: prompt_text(term) == typed, 10, f"prompt shows {typed!r}")
            if expected_in_menu is not None:
                term.wait_for(expected_in_menu, 10)
                term.send(TAB)
                term.wait_until(
                    lambda: prompt_text(term).startswith(tab_completes_to or ""),
                    10,
                    f"Tab completion to {tab_completes_to!r}",
                )
            else:
                term.wait_stable(0.3)
                term.send(BACKSPACE * len(typed))
                term.wait_until(lambda: prompt_text(term) == "", 10, "prompt cleared by Backspace")
                run_command(term, "/help", "輸入框空白時離開", echo=False)
