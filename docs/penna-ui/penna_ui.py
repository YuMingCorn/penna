#!/usr/bin/env python3
"""
penna_ui.py — Minimalist Artisanal Feather Quill Icon & Python Rich UI Kit for `penna`.

Latin `penna` = feather wing & quill pen: Model and Harness writing code as one.
Zero external dependencies beyond `rich` (pip install rich).

Public API:
  - PennaPalette / THEMES  : 4 refined themes ("obsidian", "violet", "aurora", "ivory") + custom dict
  - GLYPHS                 : Refined inline status glyphs (✒ / ◈ / ✦ / ✖)
  - PennaIcon              : Native Rich half-block renderable (8-row standard / 6-row compact)
  - render_quill_text()    : Returns `rich.text.Text`
  - render_header()        : Frontier borderless CLI header (optional `boxed=True`)
  - render_tool_step()     : Clean indented tool-call tree line (Claude Code / Codex style)
  - render_status_bar()    : Crisp 1-line bottom status strip
  - PennaSpinner           : Thread-safe Rich Live 4-state animator
  - export_rich_markup()   : Export Rich markup string
  - export_ansi()          : Export 24-bit TrueColor ANSI string

Quick Start:
  python3 penna_ui.py --demo
  python3 penna_ui.py --theme obsidian --state thinking
  python3 penna_ui.py --theme violet --compact
  python3 penna_ui.py --export-markup
"""

from __future__ import annotations

import argparse
import threading
import time
from dataclasses import dataclass
from typing import Literal, Mapping

from rich.console import Console, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.style import Style
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

__all__ = [
    "StateName",
    "ThemeName",
    "PennaPalette",
    "THEMES",
    "GLYPHS",
    "resolve_palette",
    "create_rich_theme",
    "render_quill_text",
    "PennaIcon",
    "render_header",
    "render_tool_step",
    "render_status_bar",
    "PennaSpinner",
    "export_rich_markup",
    "export_ansi",
]

StateName = Literal["idle", "thinking", "success", "error"]
ThemeName = Literal["obsidian", "violet", "aurora", "ivory"]


@dataclass(frozen=True)
class PennaPalette:
    """Artisanal 12-slot semantic palette for the PENNA feather quill."""

    feather: str = "#3e4a5e"        # Primary plume body
    feather_dark: str = "#263042"   # Deep plume edge / shadow
    feather_light: str = "#7686a0"  # Silky plume rim highlight
    spine: str = "#bac8de"          # Delicate central quill spine
    silver_hi: str = "#ecf2f8"      # Polished platinum ferrule highlight
    silver: str = "#94a3b8"         # Engraved silver filigree
    silver_dark: str = "#4a586e"    # Ferrule shadow
    gold: str = "#facc15"           # Luminous antique gold nib
    brass: str = "#c48408"          # Warm brass nib shadow
    glint: str = "#ffffff"          # Pure specular / sparkle
    ink: str = "#38bdf8"            # Subtle writing ink-flow accent (thinking)
    error: str = "#ef4444"          # Refined crimson halt (error)

    def to_slot_map(self) -> dict[str, str | None]:
        return {
            ".": None,
            "F": self.feather,
            "E": self.feather_dark,
            "H": self.feather_light,
            "Q": self.spine,
            "S": self.silver_hi,
            "M": self.silver,
            "D": self.silver_dark,
            "G": self.gold,
            "A": self.brass,
            "W": self.glint,
            "C": self.ink,
            "R": self.error,
        }


THEMES: dict[ThemeName, PennaPalette] = {
    "obsidian": PennaPalette(),
    "violet": PennaPalette(
        feather="#6d28d9",
        feather_dark="#4c1d95",
        feather_light="#a78bfa",
        spine="#ddd6fe",
        silver_hi="#f1f5f9",
        silver="#94a3b8",
        silver_dark="#475569",
        gold="#fde047",
        brass="#d97706",
        ink="#84f030",
        error="#ef4444",
    ),
    "aurora": PennaPalette(
        feather="#3894e4",
        feather_dark="#2558b0",
        feather_light="#7dd3fc",
        spine="#e0f2fe",
        silver_hi="#f1f5f9",
        silver="#94a3b8",
        silver_dark="#475569",
        gold="#fde047",
        brass="#d97706",
        ink="#34d399",
        error="#f43f5e",
    ),
    "ivory": PennaPalette(
        feather="#cbd5e1",
        feather_dark="#94a3b8",
        feather_light="#f8fafc",
        spine="#ffffff",
        silver_hi="#94a3b8",
        silver="#64748b",
        silver_dark="#334155",
        gold="#facc15",
        brass="#ca8a04",
        ink="#38bdf8",
        error="#ef4444",
    ),
}

GLYPHS: dict[StateName, str] = {
    "idle": "✒",
    "thinking": "◈",
    "success": "✦",
    "error": "✖",
}

STATUS_LABELS: dict[StateName, str] = {
    "idle": "ready",
    "thinking": "writing...",
    "success": "written",
    "error": "halted",
}

# ── Refined 16x16 (8 terminal rows) Multi-Frame Quill Sprites ────────────────
FRAMES_8R: dict[StateName, list[list[str]]] = {
    "idle": [
        [
            "...........HHFF.",
            ".........HHFFQF.",
            "........HFFQFEE.",
            "........FFQFFEE.",
            ".......HFFQFFEE.",
            "......HFFQFFEE..",
            "......FFQFFE....",
            ".....HFWSFFE....",
            ".....FSMSFE.....",
            "....FSMDE.......",
            "....SMD.........",
            "...SMD..........",
            "...MD...........",
            "..WGA...........",
            ".GGA............",
            ".G..............",
        ],
        [
            "...........HHFF.",
            ".........HHFFQF.",
            "........HFFQFEE.",
            "........FFQFFEE.",
            ".......HFFQFFEE.",
            "......HFFQFFEE..",
            "......FFQFFE....",
            ".....HFSSFFE....",
            ".....FWSWFE.....",
            "....FSMDE.......",
            "....SMD.........",
            "...SMD..........",
            "...MD...........",
            "..GGA...........",
            ".WGA............",
            ".W..............",
        ],
    ],
    "thinking": [
        # Frame 0: Delicate ink-drop starts flowing from nib + lower spine gleams
        [
            "...........HHFF.",
            ".........HHFFQF.",
            "........HFFQFEE.",
            "........FFQFFEE.",
            ".......HFFQFFEE.",
            "......HFFWFFEE..",
            "......FFWFFE....",
            ".....HFWSFFE....",
            ".....FSMSFE.....",
            "....FSMDE.......",
            "....SMD.........",
            "...SMD..........",
            "...MD...........",
            "..WGA...........",
            ".GGA............",
            ".W.C............",
        ],
        # Frame 1: Shimmer glides up mid-spine + ink trail extends
        [
            "...........HHFF.",
            ".........HHFFQF.",
            "........HFFWFEE.",
            "........FFWFFEE.",
            ".......HFFWFFEE.",
            "......HFFQFFEE..",
            "......FFQFFE....",
            ".....HFWSFFE....",
            ".....FSMSFE.....",
            "....FSMDE.......",
            "....SMD.........",
            "...SMD..........",
            "...MD...........",
            "..WGA...........",
            ".GGA............",
            ".G.C.C..........",
        ],
        # Frame 2: Shimmer crowns plume tip + ink calligraphy finishes pulse
        [
            "...........WWQH.",
            ".........HHWWQF.",
            "........HFFQFEE.",
            "........FFQFFEE.",
            ".......HFFQFFEE.",
            "......HFFQFFEE..",
            "......FFQFFE....",
            ".....HFWSFFE....",
            ".....FSMSFE.....",
            "....FSMDE.......",
            "....SMD.........",
            "...SMD..........",
            "...MD...........",
            "..WGA...........",
            ".GGA............",
            ".W..C.C.W.......",
        ],
    ],
    "success": [
        [
            "...........HHFF.",
            ".........HHFFQF.",
            "........HFFQFEE.",
            "........FFQFFEE.",
            ".......HFFQFFEE.",
            "......HFFQFFEE..",
            "......FFQFFE....",
            ".....HFWSFFE....",
            ".....FSMSFE.....",
            "....FSMDE.......",
            "....SMD.........",
            "...SMD..........",
            "...MD...........",
            "..WGA..G........",
            ".GGA..GWG.......",
            ".W.....G........",
        ],
        [
            "...........WWFF.",
            ".........HHWWQF.",
            "........HFFQFEE.",
            "........FFQFFEE.",
            ".......HFFQFFEE.",
            "......HFFQFFEE..",
            "......FFQFFE....",
            ".....HFWSFFE....",
            ".....FSMSFE.....",
            "....FSMDE.......",
            "....SMD.........",
            "...SMD..........",
            "...MD...........",
            "..WGA..W........",
            ".GGA..WGW.......",
            ".G.....W........",
        ],
    ],
    "error": [
        [
            "...........HHFF.",
            ".........HHFFQF.",
            "........HFFQFEE.",
            "........FFQFFEE.",
            ".......HFFQFFEE.",
            "......HFFQFFEE..",
            "......FFQFFE....",
            ".....HFWSFFE....",
            ".....FSMSFE.....",
            "....FSMDE.......",
            "....SMD.........",
            "...SMD..........",
            "...RD...........",
            "..WRA...........",
            ".RRA............",
            ".R..............",
        ],
        [
            "...........HHFF.",
            ".........HHFFQF.",
            "........HFFQFEE.",
            "........FFQFFEE.",
            ".......HFFQFFEE.",
            "......HFFQFFEE..",
            "......FFQFFE....",
            ".....HFWSFFE....",
            ".....FSMSFE.....",
            "....FSMDE.......",
            "....SMD.........",
            "...SMD..........",
            "...WD...........",
            "..RRA...........",
            ".WRA............",
            ".W..............",
        ],
    ],
}

# ── Compact 12x12 (6 terminal rows) Quill Sprites ────────────────────────────
FRAMES_6R: dict[StateName, list[list[str]]] = {
    "idle": [
        [
            "........HHF.",
            "......HHFQF.",
            "......FQFFE.",
            ".....HFQFE..",
            "....HFQFE...",
            "....FWSFE...",
            "...FSME.....",
            "...SMD......",
            "..SMD.......",
            "..WGA.......",
            ".GGA........",
            ".G..........",
        ]
    ],
    "thinking": [
        [
            "........HHF.",
            "......HHFQF.",
            "......FQFFE.",
            ".....HFWFE..",
            "....HFWFE...",
            "....FWSFE...",
            "...FSME.....",
            "...SMD......",
            "..SMD.......",
            "..WGA.......",
            ".GGA........",
            ".W.C........",
        ],
        [
            "........WWQ.",
            "......HHWQF.",
            "......FQFFE.",
            ".....HFQFE..",
            "....HFQFE...",
            "....FWSFE...",
            "...FSME.....",
            "...SMD......",
            "..SMD.......",
            "..WGA.......",
            ".GGA........",
            ".G.C.W......",
        ],
    ],
    "success": [
        [
            "........HHF.",
            "......HHFQF.",
            "......FQFFE.",
            ".....HFQFE..",
            "....HFQFE...",
            "....FWSFE...",
            "...FSME.....",
            "...SMD......",
            "..SMD.......",
            "..WGA.G.....",
            ".GGA.GWG....",
            ".W....G.....",
        ]
    ],
    "error": [
        [
            "........HHF.",
            "......HHFQF.",
            "......FQFFE.",
            ".....HFQFE..",
            "....HFQFE...",
            "....FWSFE...",
            "...FSME.....",
            "...SMD......",
            "..RMD.......",
            "..WRA.......",
            ".RRA........",
            ".R..........",
        ]
    ],
}


def resolve_palette(
    theme: ThemeName | PennaPalette | Mapping[str, str] = "obsidian",
) -> PennaPalette:
    if isinstance(theme, PennaPalette):
        return theme
    if isinstance(theme, str):
        return THEMES[theme]
    base = THEMES["obsidian"]
    return PennaPalette(**{f: theme.get(f, getattr(base, f)) for f in base.__dataclass_fields__})


def _state_accent(pal: PennaPalette, state: StateName) -> str:
    return {
        "idle": pal.gold,
        "thinking": pal.ink,
        "success": pal.gold,
        "error": pal.error,
    }[state]


def create_rich_theme(
    theme: ThemeName | PennaPalette | Mapping[str, str] = "obsidian",
) -> Theme:
    pal = resolve_palette(theme)
    return Theme(
        {
            "penna.title": f"bold {pal.silver_hi}",
            "penna.gold": f"bold {pal.gold}",
            "penna.ink": f"bold {pal.ink}",
            "penna.error": f"bold {pal.error}",
            "penna.muted": "#8b949e",
        }
    )


def _get_grid(state: StateName, frame: int, compact: bool) -> list[str]:
    bank = FRAMES_6R if compact else FRAMES_8R
    frames = bank[state]
    return frames[frame % len(frames)]


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def render_quill_text(
    state: StateName = "idle",
    frame: int = 0,
    theme: ThemeName | PennaPalette | Mapping[str, str] = "obsidian",
    compact: bool = False,
) -> Text:
    """Render the refined PENNA feather quill as a native `rich.text.Text`."""
    grid = _get_grid(state, frame, compact)
    slots = resolve_palette(theme).to_slot_map()
    text = Text(no_wrap=True)

    for y in range(0, len(grid), 2):
        top_row = grid[y]
        bot_row = grid[y + 1] if y + 1 < len(grid) else "." * len(top_row)
        for tc, bc in zip(top_row, bot_row):
            t_col = slots.get(tc)
            b_col = slots.get(bc)
            if t_col is None and b_col is None:
                text.append(" ")
            elif t_col is not None and b_col is None:
                text.append("▀", style=Style(color=t_col))
            elif t_col is None and b_col is not None:
                text.append("▄", style=Style(color=b_col))
            elif t_col == b_col:
                text.append("█", style=Style(color=t_col))
            else:
                text.append("▀", style=Style(color=t_col, bgcolor=b_col))
        if y + 2 < len(grid):
            text.append("\n")
    return text


def export_rich_markup(
    state: StateName = "idle",
    frame: int = 0,
    theme: ThemeName | PennaPalette | Mapping[str, str] = "obsidian",
    compact: bool = False,
) -> str:
    grid = _get_grid(state, frame, compact)
    slots = resolve_palette(theme).to_slot_map()
    lines: list[str] = []
    for y in range(0, len(grid), 2):
        top_row = grid[y]
        bot_row = grid[y + 1] if y + 1 < len(grid) else "." * len(top_row)
        parts: list[str] = []
        for tc, bc in zip(top_row, bot_row):
            t_col = slots.get(tc)
            b_col = slots.get(bc)
            if t_col is None and b_col is None:
                parts.append(" ")
            elif t_col is not None and b_col is None:
                parts.append(f"[{t_col}]▀[/]")
            elif t_col is None and b_col is not None:
                parts.append(f"[{b_col}]▄[/]")
            elif t_col == b_col:
                parts.append(f"[{t_col}]█[/]")
            else:
                parts.append(f"[{t_col} on {b_col}]▀[/]")
        lines.append("".join(parts))
    return "\n".join(lines)


def export_ansi(
    state: StateName = "idle",
    frame: int = 0,
    theme: ThemeName | PennaPalette | Mapping[str, str] = "obsidian",
    compact: bool = False,
) -> str:
    grid = _get_grid(state, frame, compact)
    slots = resolve_palette(theme).to_slot_map()
    rst = "\033[0m"
    lines: list[str] = []
    for y in range(0, len(grid), 2):
        top_row = grid[y]
        bot_row = grid[y + 1] if y + 1 < len(grid) else "." * len(top_row)
        parts: list[str] = []
        for tc, bc in zip(top_row, bot_row):
            t_col = slots.get(tc)
            b_col = slots.get(bc)
            if t_col is None and b_col is None:
                parts.append(f"{rst} ")
            elif t_col is not None and b_col is None:
                r, g, b = _hex_to_rgb(t_col)
                parts.append(f"{rst}\033[38;2;{r};{g};{b}m▀")
            elif t_col is None and b_col is not None:
                r, g, b = _hex_to_rgb(b_col)
                parts.append(f"{rst}\033[38;2;{r};{g};{b}m▄")
            elif t_col == b_col:
                r, g, b = _hex_to_rgb(t_col)
                parts.append(f"{rst}\033[38;2;{r};{g};{b}m█")
            else:
                tr, tg, tb = _hex_to_rgb(t_col)
                br, bg_, bb = _hex_to_rgb(b_col)
                parts.append(f"\033[38;2;{tr};{tg};{tb}m\033[48;2;{br};{bg_};{bb}m▀")
        lines.append("".join(parts) + rst)
    return "\n".join(lines)


class PennaIcon:
    """Native Rich renderable for the PENNA feather quill."""

    def __init__(
        self,
        state: StateName = "idle",
        frame: int = 0,
        theme: ThemeName | PennaPalette | Mapping[str, str] = "obsidian",
        compact: bool = False,
    ) -> None:
        self.state = state
        self.frame = frame
        self.theme = theme
        self.compact = compact

    def __rich__(self) -> Text:
        return render_quill_text(
            state=self.state,
            frame=self.frame,
            theme=self.theme,
            compact=self.compact,
        )


def render_header(
    name: str = "penna",
    version: str = "v0.1",
    state: StateName = "idle",
    frame: int = 0,
    theme: ThemeName | PennaPalette | Mapping[str, str] = "obsidian",
    compact: bool = False,
    boxed: bool = False,
    meta: Mapping[str, str] | None = None,
    message: str | None = None,
    elapsed: float | None = None,
) -> RenderableType:
    """Render the minimalist `penna` startup/status header (borderless by default)."""
    pal = resolve_palette(theme)
    accent = _state_accent(pal, state)
    glyph = GLYPHS[state]

    grid = Table.grid(padding=(0, 2))
    grid.add_column(justify="center", vertical="middle")
    grid.add_column(justify="left", vertical="middle")

    quill = render_quill_text(state=state, frame=frame, theme=pal, compact=compact)

    info = Text()
    if name:
        info.append(name, style=f"bold {pal.silver_hi}")
        if version:
            info.append(f" {version}", style="dim")
        info.append(f"  {glyph} ", style=f"bold {accent}")
        info.append(STATUS_LABELS[state], style=accent)
    else:
        info.append(f"{glyph} ", style=f"bold {accent}")
        info.append(STATUS_LABELS[state], style=f"bold {accent}")

    if elapsed is not None:
        info.append(f" ({elapsed:.1f}s)", style="dim")

    if meta:
        info.append("\n" + " · ".join(f"{k}: {v}" for k, v in meta.items()), style="#94a3b8")

    if message:
        info.append("\n❯ ", style=f"bold {accent}")
        info.append(message, style="#e2e8f0")
    else:
        info.append("\n❯ ", style=f"bold {accent}")
        info.append("/plan  /theme  /help", style="dim")

    grid.add_row(quill, info)

    if boxed:
        border = pal.silver_dark if state == "idle" else accent
        return Panel(grid, border_style=border, padding=(0, 2), expand=False)
    return grid


def render_tool_step(
    tool: str,
    target: str = "",
    detail: str | None = None,
    state: StateName = "thinking",
    theme: ThemeName | PennaPalette | Mapping[str, str] = "obsidian",
) -> Text:
    """Render a frontier-style compact tool-call tree entry (`● Read(path)` / `⎿ ...`)."""
    pal = resolve_palette(theme)
    accent = _state_accent(pal, state)
    dot = "●" if state in ("idle", "success") else ("◈" if state == "thinking" else "✖")
    t = Text()
    t.append(f"{dot} ", style=f"bold {accent}")
    t.append(tool, style="bold #f8fafc")
    if target:
        t.append(f"({target})", style="#94a3b8")
    if detail:
        t.append("\n  ⎿ ", style="#475569")
        t.append(detail, style="#94a3b8")
    return t


def render_status_bar(
    state: StateName = "idle",
    model: str = "default",
    branch: str = "main",
    context_pct: int | None = None,
    theme: ThemeName | PennaPalette | Mapping[str, str] = "obsidian",
) -> Text:
    """Render a minimalist 1-line bottom status strip."""
    pal = resolve_palette(theme)
    accent = _state_accent(pal, state)
    t = Text()
    t.append(f"{GLYPHS[state]} ", style=f"bold {accent}")
    t.append(STATUS_LABELS[state], style=accent)
    t.append("  │  ", style="#334155")
    t.append(model, style="#cbd5e1")
    t.append("  │  ", style="#334155")
    t.append(f"git:{branch}", style="#94a3b8")
    if context_pct is not None:
        t.append("  │  ", style="#334155")
        t.append(f"ctx {context_pct}%", style="#94a3b8")
    return t


class PennaSpinner:
    """Thread-safe Rich Live animator for `penna` agent turns."""

    def __init__(
        self,
        console: Console | None = None,
        name: str = "penna",
        version: str = "v0.1",
        theme: ThemeName | PennaPalette | Mapping[str, str] = "obsidian",
        compact: bool = False,
        boxed: bool = False,
        message: str = "writing...",
        meta: Mapping[str, str] | None = None,
        fps: float = 3.0,
        transient: bool = False,
    ) -> None:
        self.console = console or Console(theme=create_rich_theme(theme))
        self.name = name
        self.version = version
        self.theme = theme
        self.compact = compact
        self.boxed = boxed
        self.meta = meta
        self.fps = fps
        self.transient = transient
        self._state: StateName = "thinking"
        self._message = message
        self._frame = 0
        self._start = 0.0
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._live: Live | None = None
        self._lock = threading.Lock()

    def update(self, message: str) -> None:
        with self._lock:
            self._message = message
            if self._live is not None:
                self._live.update(self._render())

    def set_state(self, state: StateName, message: str | None = None) -> None:
        with self._lock:
            self._state = state
            if message is not None:
                self._message = message
            self._frame = 0
            if self._live is not None:
                self._live.update(self._render())

    def _render(self) -> RenderableType:
        return render_header(
            name=self.name,
            version=self.version,
            state=self._state,
            frame=self._frame,
            theme=self.theme,
            compact=self.compact,
            boxed=self.boxed,
            meta=self.meta,
            message=self._message,
            elapsed=time.monotonic() - self._start,
        )

    def _loop(self) -> None:
        interval = 1.0 / max(self.fps, 1.0)
        while not self._stop_evt.wait(interval):
            with self._lock:
                self._frame += 1
                if self._live is not None:
                    self._live.update(self._render())

    def __enter__(self) -> "PennaSpinner":
        self._start = time.monotonic()
        self._stop_evt.clear()
        self._live = Live(
            self._render(),
            console=self.console,
            refresh_per_second=max(int(self.fps) * 2, 6),
            transient=self.transient,
        )
        self._live.__enter__()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if exc_type is not None:
            self.set_state("error", str(exc_val))
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        if self._live is not None:
            self._live.update(self._render())
            self._live.__exit__(exc_type, exc_val, exc_tb)


def main() -> None:
    parser = argparse.ArgumentParser(description="penna — Minimalist Artisanal Quill Rich UI")
    parser.add_argument("--name", default="penna")
    parser.add_argument("--theme", choices=["obsidian", "violet", "aurora", "ivory"], default="obsidian")
    parser.add_argument("--state", choices=["idle", "thinking", "success", "error"], default="idle")
    parser.add_argument("--compact", action="store_true", help="6-row compact quill")
    parser.add_argument("--boxed", action="store_true", help="Wrap in subtle thin Panel")
    parser.add_argument("--demo", action="store_true", help="Run 4-state live animation demo")
    parser.add_argument("--export-markup", action="store_true")
    parser.add_argument("--export-ansi", action="store_true")
    args = parser.parse_args()

    if args.export_markup:
        print(export_rich_markup(state=args.state, theme=args.theme, compact=args.compact))
        return
    if args.export_ansi:
        print(export_ansi(state=args.state, theme=args.theme, compact=args.compact))
        return

    console = Console(theme=create_rich_theme(args.theme))
    if args.demo:
        with PennaSpinner(
            console,
            name=args.name,
            theme=args.theme,
            compact=args.compact,
            boxed=args.boxed,
            meta={"model": "default", "cwd": "~/project"},
        ) as sp:
            sp.set_state("idle", "ready")
            time.sleep(1.3)
            sp.set_state("thinking", "editing src/runner.py...")
            time.sleep(2.4)
            sp.set_state("success", "12 tests passed · clean diff")
            time.sleep(1.5)
            sp.set_state("error", "halted — awaiting confirmation")
            time.sleep(1.4)
        return

    console.print(
        render_header(
            name=args.name,
            state=args.state,
            theme=args.theme,
            compact=args.compact,
            boxed=args.boxed,
            meta={"model": "default", "cwd": "~/project"},
        )
    )
    console.print(render_tool_step("Read", "src/agent.py", "142 lines loaded", state="success", theme=args.theme))
    console.print(render_status_bar(state=args.state, model="default", branch="main", context_pct=18, theme=args.theme))


if __name__ == "__main__":
    main()
