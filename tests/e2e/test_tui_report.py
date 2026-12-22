"""The terminal UI problems from the user's test report, one real-pseudo-terminal scenario per item.

Each scenario runs the real penna against a scripted model server and checks what a user sees (screen cells and rows)
and what the model server received. A scenario that finds a problem that exists today is `xfail(strict=True)`: it
fails now, and when the problem is fixed pytest reports it, so the marker is removed. Scenarios that pass today are
regression guards. Item numbers: 1 history counter, 2 /clear, 3 /theme, 4 copying text, 5 colors of tool calls and
Task markers, 6 compaction keeps the earlier summary, 7 a summary cut at the output limit.

An xfail test has exactly one plain `assert`, the one that states the problem. Setup steps raise `TerminalTimeout` or
`LookupError`, not `AssertionError`, so xfail does not hide a broken harness. (A script mismatch of the model server is an
`AssertionError` when its `with` block ends; the fixtures that share one server with a guard test still show it there.)
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from penna.cli.theme import THEMES

from ..terminal.keys import CTRL_D, DOWN, ESC, UP
from ..terminal.penna_app import prompt_text
from .harness import RecordedRequest, Turn, message_text, say, use
from .tui_support import (
    TuiModelServer,
    ask,
    cell_fg,
    cell_style,
    chrome_colors,
    compact,
    history_tally,
    locate,
    mouse_reporting_modes,
    open_tui,
    rule_row,
    run_command,
    seed_history,
    submit,
)

pytestmark = pytest.mark.terminal

PGUP, CTRL_O = "\x1b[5~", "\x0f"
ALT_SCREEN_OFF = "\x1b[?1049l"
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def hex_of(color: str) -> str:
    return color.lstrip("#").lower()


def squeezed(term_rows: list[str]) -> str:
    """The screen text without any white space: a long line that wraps at the screen edge reads as one line again."""
    return re.sub(r"\s+", "", "".join(term_rows))


# ---- item 1: the ↑ history counter ---------------------------------------------------------------------------------

def test_history_counter_reflects_the_position_or_the_real_count_beyond_100_prompts(tmp_path):
    home = tmp_path / "home"
    seed_history(home, [f"old prompt {i:03d}" for i in range(150)])          # 150 submitted prompts, oldest first
    with TuiModelServer([]) as server:
        with open_tui(tmp_path / "work", server, home=home) as term:
            at_rest = history_tally(term)
            assert at_rest == "100/100 history", term.dump()
            first_up: str | None = None
            for step in range(1, 6):                                       # ↑ five times: entries 149 ... 145
                term.send(UP)
                term.wait_until(lambda: prompt_text(term) == f"old prompt {150 - step:03d}", 10,
                                f"↑ x{step} to show the {step}th newest prompt")
                if step == 1:
                    first_up = history_tally(term)
            browsing = history_tally(term)

            assert first_up == "↑ 100/100 history", term.dump()            # newest of the 100 loaded
            assert browsing == "↑ 96/100 history", term.dump()             # 5th newest of the 100 loaded


# ---- item 2: /clear ------------------------------------------------------------------------------------------------

def test_clear_leaves_no_old_transcript_card_or_scrollback_on_screen_or_in_the_exit_replay(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "notes.txt").write_text("alpha\nbeta\n" * 12, encoding="utf-8")
    long_reply = "\n".join(f"ALPHA line {i:02d} of the long reply" for i in range(60))      # taller than the screen
    old_text = ("ALPHA", "Read(", "go read it", "已載入")

    def assert_old_content_is_gone(term, when: str) -> None:
        screen = term.screen_text()
        leftovers = [piece for piece in old_text if piece in screen]
        assert not leftovers, f"{when}: {leftovers} still on screen\n{term.dump()}"

    with TuiModelServer([use("Read", {"file_path": "notes.txt"}), say(long_reply), say("Fresh start.")]) as server:
        # Disable background memory extraction so /clear's session_end boundary does not consume scripted turns.
        with open_tui(work, server, memory_extraction=False) as term:
            ask(term, "go read it")                                        # a tool card, then a long reply
            term.send(PGUP)
            term.send(PGUP)
            term.wait_until(lambda: any("↑ 第" in row for row in term.screen_lines()), 10, "the view scrolled up")

            run_command(term, "/clear", "已清空畫面與對話上下文", echo=False)       # typed while the view is scrolled up
            term.wait_stable(0.5)
            assert_old_content_is_gone(term, "right after /clear")
            assert "Welcome to penna" in term.screen_text(), f"welcome banner missing right after /clear\n{term.dump()}"
            assert not any("↑ 第" in row for row in term.screen_lines()), "the view is still scrolled"
            term.send(CTRL_O)                                              # Ctrl+O would draw old cards again
            term.send(PGUP)
            term.wait_stable(0.5)
            assert_old_content_is_gone(term, "after Ctrl+O and PgUp")
            assert "Welcome to penna" in term.screen_text(), f"welcome banner missing after Ctrl+O/PgUp\n{term.dump()}"

            ask(term, "second question")
            assert locate(term, "Fresh start.") is not None, term.dump()
            assert [m["role"] for m in server.requests[-1].messages] == ["system", "user"], "the model still got the old context"

            term.send(CTRL_D * 2)
            assert term.wait_exit(30) == 0
            replay = ANSI.sub("", term.raw[term.raw.rfind(ALT_SCREEN_OFF):])
            assert "Welcome to penna" in replay
            assert "Fresh start." in replay
            assert not [piece for piece in old_text if piece in replay], "the exit replay prints the cleared transcript"


# ---- item 3: /theme ------------------------------------------------------------------------------------------------

@dataclass
class ThemeRun:
    before: dict[str, str]
    after: dict[str, str]
    banner_before: str
    banner_after: str
    reply_color: str
    screen: str


@pytest.fixture(scope="module")
def theme_run(tmp_path_factory) -> ThemeRun:
    base = tmp_path_factory.mktemp("theme")
    with TuiModelServer([]) as server:
        # Force 24-bit color: POSIX Vt100_Output ignores COLORTERM and defaults to 256 colors.
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("PROMPT_TOOLKIT_COLOR_DEPTH", "DEPTH_24_BIT")
            with open_tui(base / "work", server) as term:
                before = chrome_colors(term)
                banner = locate(term, "✻")
                if banner is None:
                    raise LookupError(f"no welcome banner on the screen\n{term.dump()}")
                banner_before = cell_fg(term, *banner)
                run_command(term, "/theme sunset", "已切換 TUI 主題為 sunset")
                term.wait_stable(0.5)
                banner = locate(term, "✻")
                reply = locate(term, "已切換 TUI 主題為 sunset")
                if banner is None or reply is None:
                    raise LookupError(f"banner {banner} or confirmation line {reply} not on the screen\n{term.dump()}")
                return ThemeRun(before, chrome_colors(term), banner_before, cell_fg(term, *banner), cell_fg(term, *reply),
                                term.dump())


def test_theme_command_recolors_the_rule_prompt_status_bar_and_new_output_at_once(theme_run):
    nebula, sunset = THEMES["nebula"], THEMES["sunset"]
    assert theme_run.before == {"rule": hex_of(nebula.rule), "prompt": hex_of(nebula.accent),
                                "status": hex_of(nebula.highlight_fg)}, theme_run.screen
    assert theme_run.after == {"rule": hex_of(sunset.rule), "prompt": hex_of(sunset.accent),
                               "status": hex_of(sunset.highlight_fg)}, theme_run.screen
    assert theme_run.reply_color == hex_of(sunset.accent)          # the confirmation line is drawn in the new theme
    assert theme_run.banner_before == hex_of(nebula.highlight_fg)  # the welcome mark is read from the right cell


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="item 3 (judgment call: it asks for more than the chrome): text printed before /theme, such "
                          "as the welcome banner, keeps the old theme's colors because it is stored as colored text")
def test_theme_command_also_recolors_what_was_already_on_screen(theme_run):
    assert theme_run.banner_after == hex_of(THEMES["sunset"].highlight_fg), (
        f"banner border was {theme_run.banner_before!r}, is still {theme_run.banner_after!r} after /theme sunset")


def test_theme_picker_previews_each_theme_while_moving_and_esc_puts_the_old_one_back(tmp_path):
    with TuiModelServer([]) as server:
        # Force 24-bit color: in 256-color mode both sunset.rule and forest.rule collapse to #303030.
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("PROMPT_TOOLKIT_COLOR_DEPTH", "DEPTH_24_BIT")
            with open_tui(tmp_path / "work", server) as term:
                start = chrome_colors(term)
                submit(term, "/theme")
                term.wait_for("選擇 TUI 主題", 10)
                time.sleep(0.8)                                                # the choice list ignores keys for 0.5 s
                for key, name in ((DOWN, "sunset"), (DOWN, "forest")):
                    term.send(key)
                    term.wait_until(lambda: cell_fg(term, rule_row(term), 3) == hex_of(THEMES[name].rule), 10,
                                    f"the rule in the {name} color while the picker is on {name}")
                term.send(ESC)
                term.wait_until(lambda: prompt_text(term) == "", 10, "the prompt back after Esc")
                assert chrome_colors(term) == start, term.dump()


# ---- item 4: copying text from the transcript ----------------------------------------------------------------------

@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="item 4: the full-screen UI turns mouse reporting on (CSI ?1000h and others), which stops the "
                          "terminal's own click-drag selection, and a drag over text in the transcript is not handled "
                          "by penna either (no highlight, no clipboard copy)")
def test_text_in_the_transcript_can_be_selected_and_copied_with_the_mouse(tmp_path):
    long_reply = "\n".join(f"ALPHA line {i:02d} of the long reply" for i in range(60))
    with TuiModelServer([say(long_reply)]) as server:
        with open_tui(tmp_path / "work", server) as term:
            ask(term, "go")
            reporting = mouse_reporting_modes(term.raw)       # modes that tell the terminal to send mouse events to penna
            highlighted = copied = False
            if reporting:                                     # the terminal no longer selects text by itself: try penna's
                term.send("\x1b[<64;20;10M")                  # wheel up: proves that mouse events reach penna
                term.wait_until(lambda: any("↑ 第" in row for row in term.screen_lines()), 10,
                                "the wheel scrolled the view")
                at = locate(term, "ALPHA line")
                if at is None:
                    raise LookupError(f"no reply text on the screen to drag over\n{term.dump()}")
                row, column = at
                span = range(column, column + 20)
                before = [cell_style(term, row, x) for x in span]
                raw_before = len(term.raw)

                term.send(f"\x1b[<0;{column + 1};{row + 1}M")               # press at the start of the line
                time.sleep(0.2)
                term.send(f"\x1b[<32;{column + 12};{row + 1}M")             # drag to the right
                time.sleep(0.2)
                term.send(f"\x1b[<0;{column + 20};{row + 1}m")              # release
                time.sleep(0.6)
                highlighted = [cell_style(term, row, x) for x in span] != before
                copied = "\x1b]52;" in term.raw[raw_before:]                # OSC 52: the program sets the clipboard

            assert highlighted or copied or not reporting, (
                f"mouse reporting {reporting} is on, so the terminal does not select text by itself; "
                f"a drag over the text highlighted nothing (highlight={highlighted}) and copied nothing (osc52={copied})")


# ---- item 5: colors of tool calls and Task markers -----------------------------------------------------------------

@pytest.fixture(scope="module")
def head_colors(tmp_path_factory) -> dict[str, str]:
    """Foreground color of each head line of one session that calls Read, Write, TaskCreate and Agent (a sub-agent)."""
    base = tmp_path_factory.mktemp("colors")
    work = base / "work"
    work.mkdir()
    (work / "notes.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    script = [use("Read", {"file_path": "notes.txt"}),
              use("Write", {"file_path": "out.txt", "content": "hello"}),
              use("TaskCreate", {"subject": "Squeeze the lemons"}),
              use("Agent", {"description": "count the lemons", "prompt": "Count the lemons in notes.txt.", "background": False}),
              say("There are no lemons in notes.txt."),                      # the sub-agent's own reply
              use("Agent", {"action": "status"}),
              say("Everything is done.")]
    with TuiModelServer(script) as server:
        with open_tui(work, server) as term:
            run_command(term, "/mode acceptEdits", "acceptEdits")
            ask(term, "do all of it")
            heads = {"Read": "Read(", "Write": "Write(", "TaskCreate": "TaskCreate(", "Agent": "Agent(",
                     "task marker": "新增任務", "sub-agent marker": "General(count the lemons)"}
            found = {name: locate(term, text) for name, text in heads.items()}
            missing = [name for name, at in found.items() if at is None]
            if missing:
                raise LookupError(f"{missing} not on the screen\n{term.dump()}")
            return {name: cell_fg(term, *at) for name, at in found.items() if at is not None}


def test_tool_calls_and_task_markers_render_in_different_colors(head_colors):
    tool_calls = {head_colors["Read"], head_colors["Write"]}
    task_markers = {head_colors["Agent"], head_colors["task marker"], head_colors["sub-agent marker"]}
    assert not tool_calls & task_markers, head_colors


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="item 5: a TaskCreate call is drawn in the same purple as Write and Edit calls "
                          "(render.py tool_style tests 'create' and 'update' before 'task')")
def test_a_task_tool_call_does_not_look_like_a_file_edit_call(head_colors):
    assert head_colors["TaskCreate"] != head_colors["Write"], head_colors


# ---- items 6 and 7: compaction -------------------------------------------------------------------------------------

SUMMARY_ONE = "SUMMARY-ONE alpha-7731: the user asked about lemons and we agreed on citrus."
SUMMARY_TWO = "SUMMARY-TWO beta-4412: still carrying alpha-7731 forward; then limes, kiwis and figs."
SUMMARY_ASK = "## Context Compaction"               # the instruction every summary request ends with


def filler(tag: str) -> str:
    """A reply of about 1500 characters; a conversation of such replies is long enough for a summary to shorten it."""
    return f"{tag}: " + " ".join(f"{tag}{i % 97}x" for i in range(1500 // 7))


@dataclass
class Compactions:
    requests: list[RecordedRequest]
    screen_after_second: str
    final_screen: str
    final_status: str
    top_of_transcript: str

    @property
    def summary_requests(self) -> list[RecordedRequest]:
        return [r for r in self.requests if SUMMARY_ASK in message_text(r.messages[-1])]

    @property
    def last_text(self) -> str:
        return "\n".join(message_text(m) for m in self.requests[-1].messages)


def run_two_compactions(base: Path, second_summary: list[Turn], finish: dict[int, str]) -> Compactions:
    """One session: a task, four prompts, /compact (summary one), three prompts, /compact (the second summary), a last
    prompt. `second_summary` are the scripted replies to the second /compact; `finish` sets finish reasons by request."""
    script = [use("TaskCreate", {"subject": "Squeeze the lemons"}), *(say(filler(f"R{i}")) for i in (1, 2, 3, 4)),
              say(SUMMARY_ONE), *(say(filler(f"R{i}")) for i in (5, 6, 7)), *second_summary, say("Reply FINAL.")]
    with TuiModelServer(script, finish=finish) as server:
        # Disable automatic background memory extraction so its auxiliary requests do not consume scripted compaction turns.
        with open_tui(base / "work", server, memory_extraction=False) as term:
            for text in ("question one about lemons", "question two about oranges", "question three about pears",
                         "question four about plums"):
                ask(term, text)
            compact(term)
            for text in ("question five about limes", "question six about kiwis", "question seven about figs"):
                ask(term, text)
            compact(term)
            after_second = term.dump()
            ask(term, "final question")
            final, final_status = term.dump(), term.screen_lines()[-1]
            for _ in range(15):                                            # read the transcript from its top
                if any("第 1 /" in row for row in term.screen_lines()):
                    break
                term.send(PGUP)
                term.wait_stable(0.3)
            return Compactions(list(server.requests), after_second, final, final_status, term.dump())


@pytest.fixture(scope="module")
def good_compactions(tmp_path_factory) -> Compactions:
    return run_two_compactions(tmp_path_factory.mktemp("two-good"), [say(SUMMARY_TWO)], {})


@pytest.fixture(scope="module")
def cut_second_summary(tmp_path_factory) -> Compactions:
    """The second summary hits the output length limit, in the request that reuses the conversation (request 10) and in
    the plain retry after it (request 11): both replies end with finish_reason "length"."""
    cut = [say("SECOND-SUMMARY-CUT " + "word " * 40), say("SECOND-SUMMARY-RETRY-CUT " + "word " * 40)]
    return run_two_compactions(tmp_path_factory.mktemp("two-cut"), cut, {10: "length", 11: "length"})


def test_two_compactions_keep_the_first_summary_the_task_and_the_earlier_transcript(good_compactions):
    first, second = good_compactions.summary_requests
    assert "alpha-7731" not in "\n".join(message_text(m) for m in first.messages[:-1])      # nothing summarized before it
    assert "alpha-7731" in "\n".join(message_text(m) for m in second.messages), "summary one is not in summary request two"

    after = good_compactions.last_text
    assert "beta-4412" in after                                             # summary two replaced the conversation
    assert "<current-tasks>" in after and "Squeeze the lemons" in after     # the open task survives both compactions

    assert "1 待辦" in good_compactions.final_status, good_compactions.final_status        # the status bar kept the task
    assert "question one about lemons" in good_compactions.top_of_transcript, "the earliest prompt left the screen"
    assert "Reply FINAL." in good_compactions.final_screen


def test_a_summary_cut_at_the_output_limit_leaves_a_usable_session_and_says_so(cut_second_summary):
    shown = squeezed(cut_second_summary.screen_after_second.splitlines())
    for part in ("摘要失敗", "摘要被截斷", "(length)"):
        assert part in shown, f"{part!r} is not in the message after the second /compact\n{cut_second_summary.screen_after_second}"
    assert "Reply FINAL." in cut_second_summary.final_screen              # the next prompt got an answer
    assert "Squeeze the lemons" in cut_second_summary.last_text           # the open task was kept
    assert SUMMARY_ASK not in cut_second_summary.last_text


def test_a_cut_second_summary_does_not_throw_away_the_first_summary(cut_second_summary):
    assert "alpha-7731" in cut_second_summary.last_text, "summary one is gone from the request after the failed compaction"
