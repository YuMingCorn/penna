"""Helpers for the full-screen UI scenarios (tests/e2e/test_tui_*.py).

Everything here reads the screen the way a user sees it: text per row, the foreground color of a cell, the
history counter in the rule line. The pyte screen buffer is private to `TerminalSession`, so `cell_fg` is the only
place that touches it. Nothing here knows how penna draws; a scenario fails when what the user sees is wrong.

`TuiModelServer` is a `ScriptedModelServer` that can stream slowly, keep one reply open (to press Esc while the
model is still talking), and end a reply with another finish reason ("length").
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from wcwidth import wcwidth

from ..terminal.driver import TerminalSession
from ..terminal.penna_app import prompt_text
from .harness import API_KEY, RecordedRequest, ScriptedModelServer, Turn, isolated_env

HISTORY_TALLY = re.compile(r"(\d[\d,]*)/(\d[\d,]*) history")


# ---- starting the program -----------------------------------------------------------------------------------------

def _screen_lines(term: TerminalSession) -> list[str]:
    """`TerminalSession.screen_lines()` without pyte's crash. When penna draws a narrow character over one half of a
    Chinese (two cell) character, pyte leaves an empty cell behind and its `display` raises IndexError on every
    later read, until that cell is drawn again. Here an empty cell is skipped, as the second half of a wide one is."""
    with term._lock:
        screen = term._screen
        rows = []
        for y in range(screen.lines):
            cells, text, skip = screen.buffer[y], [], False
            for x in range(screen.columns):
                data = cells[x].data
                if skip or data == "":
                    skip = False
                    continue
                text.append(data)
                skip = wcwidth(data[0]) == 2
            rows.append("".join(text).rstrip())
        return rows


def open_tui(workdir: Path, server: ScriptedModelServer, *, home: Path | None = None, timeout: float = 60.0) -> TerminalSession:
    """Start the full-screen penna in a pseudo terminal against `server`, like `harness.start_tui`, and return when the
    welcome banner and an empty prompt show. The session reads its rows with `_screen_lines` from the start."""
    home = home or workdir.with_name(workdir.name + "-home")
    workdir.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-m", "penna", "--trust", "--workdir", str(workdir), "--base-url", server.base_url,
            "--api-key", API_KEY, "--model", server.model]
    term = TerminalSession.start(argv, isolated_env(home, server, tui=True), workdir)
    term.screen_lines = types.MethodType(_screen_lines, term)          # type: ignore[method-assign]
    try:
        term.wait_for("Welcome to penna", timeout)
        term.wait_until(lambda: prompt_text(term) == "", timeout, "an empty prompt line")
        term.wait_stable(0.5)                   # the prompt is drawn before prompt_toolkit starts reading keys
    except BaseException:
        term.close()
        raise
    return term


# ---- reading the screen -------------------------------------------------------------------------------------------

def _cell_columns(term: TerminalSession, row: int) -> list[int]:
    """Screen column of each character of the row string. A wide character (Chinese) fills two cells but shows once
    in `screen_lines()`, so a string index is not a cell column after the first wide character."""
    with term._lock:
        cells = term._screen.buffer[row]
        columns, skip = [], False
        for x in range(term._screen.columns):
            data = cells[x].data
            if skip or data == "":
                skip = False
                continue
            columns.append(x)
            skip = wcwidth(data[0]) == 2
        return columns


def locate(term: TerminalSession, text: str, *, last: bool = False) -> tuple[int, int] | None:
    """(row, cell column) of the first (or, with `last`, the lowest) place `text` shows on the screen, or None."""
    lines = term.screen_lines()
    for row in (range(len(lines) - 1, -1, -1) if last else range(len(lines))):
        index = lines[row].find(text)
        if index >= 0:
            return row, _cell_columns(term, row)[index]
    return None


def cell_style(term: TerminalSession, row: int, column: int) -> tuple[str, str, bool, bool]:
    """(foreground, background, reverse, bold) of one screen cell. A color is 'rrggbb' for a true color or a name."""
    with term._lock:
        cell = term._screen.buffer[row][column]
        return str(cell.fg), str(cell.bg), bool(cell.reverse), bool(cell.bold)


def cell_fg(term: TerminalSession, row: int, column: int) -> str:
    return cell_style(term, row, column)[0]


def text_fg(term: TerminalSession, text: str, *, last: bool = False) -> str:
    """Foreground color of the first character of `text`, where it shows on screen."""
    at = locate(term, text, last=last)
    if at is None:
        raise LookupError(f"{text!r} is not on the screen\n{term.dump()}")
    return cell_fg(term, *at)


def rule_row(term: TerminalSession) -> int:
    """Row of the horizontal rule above the prompt (the one with the history counter at its right end)."""
    lines = term.screen_lines()
    for row in range(len(lines) - 1, -1, -1):
        if "history" in lines[row] and "─" in lines[row]:
            return row
    raise LookupError(f"no rule row with a history counter on the screen\n{term.dump()}")


def chrome_colors(term: TerminalSession) -> dict[str, str]:
    """Foreground colors of the parts of the screen that are drawn again on every frame: the rule above the prompt,
    the `>` of the prompt line, and the dot at the start of the status bar (the last row)."""
    rule = rule_row(term)
    lines = term.screen_lines()
    prompt = next(row for row in range(rule + 1, len(lines)) if lines[row].startswith(">"))
    return {"rule": cell_fg(term, rule, 3), "prompt": cell_fg(term, prompt, 0), "status": cell_fg(term, len(lines) - 1, 0)}


_MODE_SEQUENCE = re.compile(r"\x1b\[\?([\d;]+)([hl])")
MOUSE_MODES = frozenset({9, 1000, 1001, 1002, 1003})


def mouse_reporting_modes(raw: str) -> list[int]:
    """DEC private mouse modes (1000, 1002, 1003, ...) that the program has switched on and not off again."""
    on: set[int] = set()
    for found in _MODE_SEQUENCE.finditer(raw):
        modes = {int(mode) for mode in found.group(1).split(";")} & MOUSE_MODES
        on = on | modes if found.group(2) == "h" else on - modes
    return sorted(on)


def history_tally(term: TerminalSession) -> str | None:
    """The counter at the right end of the rule above the prompt, for example '12/100 history'."""
    for line in term.screen_lines():
        found = HISTORY_TALLY.search(line)
        if found:
            return found.group(0)
    return None


def submit(term: TerminalSession, text: str, *, echo: bool = True, timeout: float = 10.0) -> None:
    """Type `text` into the prompt, wait until the prompt line holds exactly that, press Enter, then (when `echo`)
    wait until the transcript shows the submitted line (`▎> text`). `/clear` removes its own echo: use echo=False."""
    term.send(text)
    term.wait_until(lambda: prompt_text(term) == text, timeout, f"{text!r} on the prompt line")
    term.send("\r")
    if echo:
        term.wait_for(f"▎> {text}", timeout)


def rows_after(term: TerminalSession, text: str) -> list[str]:
    """The screen rows below the last echo of the submitted line `text`. When the echo has scrolled off the top
    (a long reply), nothing from an earlier request is on screen either, so all rows count."""
    rows = term.screen_lines()
    at = locate(term, f"▎> {text}", last=True)
    return rows if at is None else rows[at[0] + 1:]


def wait_answered(term: TerminalSession, text: str, timeout: float = 30.0) -> None:
    """After `submit(term, text)` of a model prompt: wait for the `完成 ·` summary line that ends that request."""
    term.wait_until(lambda: any("完成 ·" in row for row in rows_after(term, text)), timeout, f"the answer to {text!r}")


def ask(term: TerminalSession, text: str, timeout: float = 30.0) -> None:
    """Submit a prompt for the model and wait until its request is finished."""
    submit(term, text)
    wait_answered(term, text, timeout)


def run_command(term: TerminalSession, command: str, done: str, *, echo: bool = True, timeout: float = 30.0) -> None:
    """Submit a slash command and wait until `done` shows below its echo."""
    submit(term, command, echo=echo)
    term.wait_until(lambda: any(done in row for row in rows_after(term, command)), timeout, f"{done!r} after {command}")


def compact(term: TerminalSession, timeout: float = 30.0) -> None:
    """Run `/compact` with the standard choice, and wait until the compaction result line shows."""
    submit(term, "/compact")
    term.wait_until(lambda: any("Enter 確認" in row for row in term.screen_lines()[-3:]), 10,
                    "the choice list (its hint row)")
    time.sleep(0.8)                      # the choice list ignores keys for 0.5 s so a typed key cannot pick by accident
    term.send("\r")
    term.wait_until(lambda: any("上下文已壓縮" in row for row in rows_after(term, "/compact")), timeout,
                    "the compaction result line")


def seed_history(home: Path, entries: list[str]) -> None:
    """Write the ↑ history file of the isolated PENNA_HOME (`<home>/.penna/input_history.jsonl`), oldest first."""
    folder = home / ".penna"
    folder.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"ts": 1_700_000_000.0 + i, "text": text}, ensure_ascii=False) for i, text in enumerate(entries)]
    (folder / "input_history.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---- a model server for the terminal scenarios ---------------------------------------------------------------------

class TuiModelServer(ScriptedModelServer):
    """A `ScriptedModelServer` with two more controls, both keyed by chat request number (1 is the first request).

    - `finish={3: "length"}`: that reply ends with this finish reason instead of "stop" (a reply cut at the output limit).
    - `hold=(2,)`: that reply stops before its finish chunk and stays open for up to `hold_for` seconds, so the reply is
      still streaming while the test presses Esc. `close()` ends a held reply at once.

    `pause` is the time between two streamed chunks; it makes the text appear over a moment, as a real model does.
    """

    def __init__(self, script: list[Turn], *, finish: dict[int, str] | None = None, hold: tuple[int, ...] = (),
                 pause: float = 0.0, hold_for: float = 25.0, **kwargs: Any) -> None:
        super().__init__(script, **kwargs)
        self.finish, self.hold, self.pause, self.hold_for = dict(finish or {}), hold, pause, hold_for
        self._release = threading.Event()

    def close(self) -> None:
        self._release.set()
        super().close()

    def _chunks(self, turn: Turn, number: int, request: RecordedRequest) -> Iterator[dict[str, Any]]:
        chunks = super()._chunks(turn, number, request)
        if number in self.finish:
            chunks[-2]["choices"][0]["finish_reason"] = self.finish[number]      # the chunk before the usage chunk

        def paced() -> Iterator[dict[str, Any]]:
            for index, chunk in enumerate(chunks):
                if number in self.hold and index == len(chunks) - 2:
                    self._release.wait(self.hold_for)
                    return
                if self.pause:
                    time.sleep(self.pause)
                yield chunk
        return paced()
