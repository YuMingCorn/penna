#!/usr/bin/env python3
"""Deterministic TUI Visual Storybook for Penna's real FullScreen interface.

Drives Penna's real FullScreen, Renderer, banner, activity_panel, and status_line
through a Vt100_Output -> pyte virtual terminal bridge, renders exact cell grids
to self-contained HTML, and captures crisp 2x PNG screenshots via local headless
Chromium with zero extra pip dependencies.
"""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import difflib
import html as html_lib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, NamedTuple

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _REPO_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

import pyte
from pyte import graphics as pyte_graphics
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.utils import get_cwidth
from rich.text import Text

from penna import __version__ as PENNA_VERSION
from penna.cli.panels.activity import ActivityItem, ActivityPanel
from penna.cli.panels.agent import FooterHysteresis
from penna.cli.banner import print_welcome
from penna.cli.input_layer import Choice
from penna.cli.render import Renderer as EventRenderer
from penna.cli.render import render_approval_preview, status_line
from penna.cli.screen import FullScreen
from penna.cli.theme import set_theme
from penna.runtime import events as ev
from penna.runtime.agent_registry import DONE, MAIN, RUNNING, AgentRow

# ---------------------------------------------------------------------------
# Constants & Dark Terminal Palette
# ---------------------------------------------------------------------------

DEFAULT_BG = "#0d1117"
DEFAULT_FG = "#e6edf3"
CURSOR_BG = "#e6edf3"
CURSOR_FG = "#0d1117"

CELL_W_PX = 8
CELL_H_PX = 18
FONT_SIZE_PX = 14.5
FRAME_PAD_PX = 10

FIXED_WORKDIR = "D:\\Projects\\agent_harness"
FIXED_SESSION_ID = "20261216-140000-story"
FIXED_MODEL = "qwen3-coder-32b"
FIXED_BASE_URL = "http://127.0.0.1:8080/v1"
FIXED_WINDOW = 131072

ANSI_NAMED_COLORS: dict[str, str] = {
    "black": "#161b22",
    "red": "#f85149",
    "green": "#3fb950",
    "brown": "#d29922",
    "yellow": "#d29922",
    "blue": "#58a6ff",
    "magenta": "#bc8cff",
    "cyan": "#39c5cf",
    "white": "#c9d1d9",
    "brightblack": "#6e7681",
    "brightred": "#ff7b72",
    "brightgreen": "#56d364",
    "brightbrown": "#e3b341",
    "brightyellow": "#e3b341",
    "brightblue": "#79c0ff",
    "brightmagenta": "#d2a8ff",
    "brightcyan": "#56d4dd",
    "brightwhite": "#f0f6fc",
}

_ANSI_16_BY_INDEX: tuple[str, ...] = (
    ANSI_NAMED_COLORS["black"],
    ANSI_NAMED_COLORS["red"],
    ANSI_NAMED_COLORS["green"],
    ANSI_NAMED_COLORS["yellow"],
    ANSI_NAMED_COLORS["blue"],
    ANSI_NAMED_COLORS["magenta"],
    ANSI_NAMED_COLORS["cyan"],
    ANSI_NAMED_COLORS["white"],
    ANSI_NAMED_COLORS["brightblack"],
    ANSI_NAMED_COLORS["brightred"],
    ANSI_NAMED_COLORS["brightgreen"],
    ANSI_NAMED_COLORS["brightyellow"],
    ANSI_NAMED_COLORS["brightblue"],
    ANSI_NAMED_COLORS["brightmagenta"],
    ANSI_NAMED_COLORS["brightcyan"],
    ANSI_NAMED_COLORS["brightwhite"],
)


def _xterm_256_hex(idx: int) -> str:
    if 0 <= idx < 16:
        return _ANSI_16_BY_INDEX[idx]
    if 16 <= idx <= 231:
        n = idx - 16
        r = n // 36
        g = (n // 6) % 6
        b = n % 6
        levels = (0, 95, 135, 175, 215, 255)
        return f"#{levels[r]:02x}{levels[g]:02x}{levels[b]:02x}"
    if 232 <= idx <= 255:
        v = 8 + (idx - 232) * 10
        return f"#{v:02x}{v:02x}{v:02x}"
    return DEFAULT_FG


def resolve_pyte_color(value: str | int | None, *, default: str) -> str:
    if value is None or value == "" or value == "default":
        return default
    if isinstance(value, int):
        return _xterm_256_hex(value)
    raw = str(value).strip().lower()
    if raw == "default":
        return default
    if raw in ANSI_NAMED_COLORS:
        return ANSI_NAMED_COLORS[raw]
    if raw.startswith("#") and len(raw) == 7:
        return raw
    if len(raw) == 6 and all(ch in "0123456789abcdef" for ch in raw):
        return f"#{raw}"
    if raw.isdigit():
        return _xterm_256_hex(int(raw))
    return default


# ---------------------------------------------------------------------------
# Domain Data Shapes (table-driven per Model the Domain)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CellSpec:
    char: str
    fg: str
    bg: str
    bold: bool
    dim: bool
    italics: bool
    reverse: bool
    width: int


@dataclass
class CapturedFrame:
    scene: str
    title: str
    description: str
    width: int
    height: int
    cursor_x: int
    cursor_y: int
    cells: list[list[CellSpec]]
    plain_text: str


@dataclass
class StoryContext:
    screen: FullScreen
    renderer: EventRenderer
    pipe_input: Any
    width: int
    height: int
    clock_box: list[float]
    tasks: list[asyncio.Task[Any]] = field(default_factory=list)
    fixed_spin: int | None = None

    def set_time(self, t: float) -> None:
        self.clock_box[0] = t

    def advance_clock(self, dt: float) -> None:
        self.clock_box[0] += dt

    def spawn(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    async def send_keys(self, text: str, *, settle_s: float = 0.03) -> None:
        self.pipe_input.send_text(text)
        await asyncio.sleep(settle_s)

    async def wait_until(self, cond: Callable[[], bool], *, timeout: float = 3.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not cond():
            if loop.time() > deadline:
                raise TimeoutError("Timed out waiting for TUI state condition")
            await asyncio.sleep(0.01)


@dataclass(frozen=True)
class SceneSpec:
    name: str
    title: str
    description: str
    setup: Callable[[StoryContext], Awaitable[None]]
    widths: tuple[int, ...] = (120, 80)
    height: int = 34


# ---------------------------------------------------------------------------
# Virtual Terminal Bridge (Vt100_Output -> pyte Screen with SGR dim support)
# ---------------------------------------------------------------------------


class _StyledChar(NamedTuple):
    data: str
    fg: str = "default"
    bg: str = "default"
    bold: bool = False
    dim: bool = False
    italics: bool = False
    underscore: bool = False
    strikethrough: bool = False
    reverse: bool = False
    blink: bool = False


class _DimScreen(pyte.Screen):
    """pyte.Screen subclass that also preserves SGR 2 (dim/faint) attributes."""

    @property
    def default_char(self) -> _StyledChar:
        return _StyledChar(" ")

    def select_graphic_rendition(self, *attrs: int) -> None:
        if not attrs or attrs == (0,):
            self.cursor.attrs = self.default_char
            return

        replace: dict[str, Any] = {}
        attrs_list = list(reversed(attrs))
        while attrs_list:
            attr = attrs_list.pop()
            if attr == 0:
                replace.update(self.default_char._asdict())
            elif attr == 2:
                replace["dim"] = True
            elif attr == 22:
                replace["bold"] = False
                replace["dim"] = False
            elif attr in pyte_graphics.FG_ANSI:
                replace["fg"] = pyte_graphics.FG_ANSI[attr]
            elif attr in pyte_graphics.BG:
                replace["bg"] = pyte_graphics.BG_ANSI[attr]
            elif attr in pyte_graphics.TEXT:
                attr_str = pyte_graphics.TEXT[attr]
                replace[attr_str[1:]] = attr_str.startswith("+")
            elif attr in pyte_graphics.FG_AIXTERM:
                replace["fg"] = pyte_graphics.FG_AIXTERM[attr]
            elif attr in pyte_graphics.BG_AIXTERM:
                replace["bg"] = pyte_graphics.BG_AIXTERM[attr]
            elif attr in (pyte_graphics.FG_256, pyte_graphics.BG_256):
                key = "fg" if attr == pyte_graphics.FG_256 else "bg"
                try:
                    n = attrs_list.pop()
                    if n == 5:
                        m = attrs_list.pop()
                        replace[key] = pyte_graphics.FG_BG_256[m]
                    elif n == 2:
                        r = attrs_list.pop()
                        g = attrs_list.pop()
                        b = attrs_list.pop()
                        replace[key] = f"{r:02x}{g:02x}{b:02x}"
                except IndexError:
                    pass

        self.cursor.attrs = self.cursor.attrs._replace(**replace)


class PyteBridge:
    encoding = "utf-8"

    def __init__(self, cols: int, rows: int) -> None:
        self.screen = _DimScreen(cols, rows)
        self.stream = pyte.ByteStream(self.screen)

    def write(self, data: str | bytes) -> int:
        raw = data.encode("utf-8", errors="replace") if isinstance(data, str) else data
        self.stream.feed(raw)
        return len(data)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return True


def extract_frame(screen: _DimScreen, spec: SceneSpec, width: int, height: int) -> CapturedFrame:
    cells: list[list[CellSpec]] = []
    plain_lines: list[str] = []

    for y in range(height):
        buf_row = screen.buffer[y]
        row_cells: list[CellSpec] = []
        plain_parts: list[str] = []
        x = 0
        while x < width:
            ch = buf_row[x]
            char = ch.data
            if char == "":
                # Orphan spacer (should only follow a width-2 char already consumed)
                char = " "
                cell_w = 1
            else:
                has_spacer = (x + 1 < width) and (buf_row[x + 1].data == "")
                cell_w = 2 if has_spacer else max(1, min(2, get_cwidth(char)))
                if x + cell_w > width:
                    cell_w = width - x
            fg = resolve_pyte_color(ch.fg, default=DEFAULT_FG)
            bg = resolve_pyte_color(ch.bg, default=DEFAULT_BG)
            row_cells.append(
                CellSpec(
                    char=char,
                    fg=fg,
                    bg=bg,
                    bold=bool(ch.bold),
                    dim=bool(getattr(ch, "dim", False)),
                    italics=bool(ch.italics),
                    reverse=bool(ch.reverse),
                    width=cell_w,
                )
            )
            plain_parts.append(char)
            x += cell_w
        cells.append(row_cells)
        plain_lines.append("".join(plain_parts).rstrip())

    if screen.cursor.hidden:
        cursor_x, cursor_y = -1, -1
    else:
        cursor_x = max(0, min(width - 1, int(screen.cursor.x)))
        cursor_y = max(0, min(height - 1, int(screen.cursor.y)))

    return CapturedFrame(
        scene=spec.name,
        title=spec.title,
        description=spec.description,
        width=width,
        height=height,
        cursor_x=cursor_x,
        cursor_y=cursor_y,
        cells=cells,
        plain_text="\n".join(plain_lines),
    )


# ---------------------------------------------------------------------------
# Scene Helpers & Declarative Scene Registry
# ---------------------------------------------------------------------------


def _print_standard_welcome(ctx: StoryContext) -> None:
    print_welcome(
        ctx.screen.console,
        version=PENNA_VERSION,
        model=FIXED_MODEL,
        base_url=FIXED_BASE_URL,
        context_tokens=FIXED_WINDOW,
        context_source="伺服器回報",
        workdir=FIXED_WORKDIR,
        mode="default",
        shell="powershell",
        session_id=FIXED_SESSION_ID,
    )


FIXED_WALL_SINCE = 1765893600.0


def _wire_footer(ctx: StoryContext, rows_fn: Callable[[], list[AgentRow]]) -> FooterHysteresis:
    hyst = FooterHysteresis()
    ctx.screen.footer_fn = lambda w, sel, pause: hyst.render(
        rows_fn(), w, now=ctx.clock_box[0], selected=sel, pause_fade=pause
    )
    ctx.screen.footer_selectable_fn = lambda sel, pause: hyst.selectable_rows(
        rows_fn(), ctx.clock_box[0], selected=sel, pause_fade=pause
    )
    ctx.screen.on_reset_footer = hyst.reset
    return hyst


def _wire_idle_status(
    ctx: StoryContext,
    *,
    task_bits: list[Text] | None = None,
    ctx_tokens: int = 0,
    turns: int = 0,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    last_request_s: float = 0.0,
    agents: int = 0,
    shells: int = 0,
    activities: int = 0,
    panel_rows: int = 0,
    activity_tags: tuple[str, ...] = (),
) -> None:
    usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "turns": turns,
        "last_request_s": last_request_s,
    }
    bits = task_bits if task_bits is not None else [Text("idle", style="#64748b")]
    ctx.screen.status_fn = lambda: status_line(
        ctx.screen.console,
        task_bits=bits,
        usage=usage,
        ctx_tokens=ctx_tokens,
        window=FIXED_WINDOW,
        mode="default",
        agents=agents,
        shells=shells,
        activities=activities,
        panel_rows=panel_rows,
        activity_tags=activity_tags,
        reserved_cells=ctx.screen.status_reserved_cells,
    )


async def _scene_welcome(ctx: StoryContext) -> None:
    _print_standard_welcome(ctx)
    _wire_idle_status(ctx)


async def _scene_permission_free_text(ctx: StoryContext) -> None:
    ctx.screen.is_idle = lambda: False
    ctx.screen.echo_prompt("幫我檢查專案裡未使用的匯入並直接修正")
    req = ev.PermissionRequest(
        tool_call_id="call_bash_perm_1",
        tool="Bash",
        args={"command": "git status --short && pytest tests/test_screen_permission.py -q"},
        reason="執行本機 Shell 指令需要確認",
    )
    ctx.renderer.handle(req)
    render_approval_preview(ctx.screen.console, req, workdir=Path(FIXED_WORKDIR))
    ctx.screen.status_fn = lambda: status_line(
        ctx.screen.console,
        task_bits=[Text("處理中", style="cyan")],
        usage={"prompt_tokens": 24800, "completion_tokens": 1900, "turns": 2, "last_request_s": 2.4},
        ctx_tokens=24800,
        window=FIXED_WINDOW,
        mode="default",
        reserved_cells=ctx.screen.status_reserved_cells,
    )

    choices = [
        Choice("y", "允許"),
        Choice("n", "拒絕並輸入替代指示", "直接打字附上理由讓回合繼續；Esc 拒絕並中斷"),
    ]
    ctx.spawn(ctx.screen.ask_choice("  允許？", choices, default="y", allow_free_text=True))
    await ctx.wait_until(lambda: ctx.screen.question is not None)
    # Type "不需要在" char-by-char via the real pipe input so the first char
    # switches from picking mode into free_mode and subsequent chars append.
    for ch in "不需要在":
        await ctx.send_keys(ch, settle_s=0.025)
    await ctx.wait_until(
        lambda: ctx.screen.question is not None
        and ctx.screen.question.free_mode
        and ctx.screen.input_area.text == "不需要在"
    )


async def _scene_menu_picker(ctx: StoryContext) -> None:
    _print_standard_welcome(ctx)
    _wire_idle_status(ctx, ctx_tokens=14200, turns=1, prompt_tokens=14200, completion_tokens=820, last_request_s=1.8)

    menu_items: tuple[tuple[str, str, str], ...] = (
        ("一般", "help", "顯示所有指令與快捷鍵"),
        ("一般", "status", "查看目前模型、上下文與工作狀態"),
        ("一般", "settings", "開啟互動式設定面板"),
        ("一般", "theme", "切換終端機配色主題"),
        ("對話", "new", "展開新對話（保留舊存檔）"),
        ("對話", "clear", "清空目前對話的上下文"),
        ("對話", "resume", "接續指定的對話存檔"),
        ("對話", "compact", "立即摘要並壓縮上下文"),
        ("對話", "rewind", "回溯對話與工作區檢查點"),
        ("模型", "model", "管理與切換模型節點"),
        ("權限", "mode", "切換權限模式（default / acceptEdits / plan）"),
        ("工具", "agents", "檢視背景子代理與工作狀態"),
    )
    choices = [
        Choice(str(i), f"[{cat}] /{cmd}", desc, value=f"/{cmd}")
        for i, (cat, cmd, desc) in enumerate(menu_items, start=1)
    ]
    ctx.spawn(ctx.screen.ask_choice("選擇要執行的指令：", choices))
    await ctx.wait_until(lambda: ctx.screen.question is not None)
    # Move highlight down 9 steps from item 1 (index 0) to item 10 (index 9).
    for _ in range(9):
        await ctx.send_keys("\x1b[B", settle_s=0.015)
    await ctx.wait_until(lambda: ctx.screen.question is not None and ctx.screen.question.index == 9)


async def _scene_subagent_running_compaction(ctx: StoryContext) -> None:
    ctx.screen.is_idle = lambda: False
    ctx.fixed_spin = 2  # deterministic '✳' spinner frame
    ctx.set_time(1000.0)
    ctx.screen.echo_prompt("請派 advisor 子代理深度審查 FullScreen 與事件渲染的同步問題")
    ctx.renderer.begin_request()

    ctx.renderer.handle(
        ev.ToolCall(
            id="call_agent_1",
            name="Agent",
            args={
                "action": "spawn",
                "subagent_type": "advisor:advisor-subagent",
                "description": "深度審查 FullScreen 與事件渲染狀態同步",
            },
        )
    )
    ctx.renderer.handle(
        ev.SubagentSpawned(
            name="sub1",
            title="advisor:advisor-subagent",
            description="深度審查 FullScreen 與事件渲染狀態同步",
            model="qwen4-35b-a3b-ukisai-gsq-rco-iq3_s",
            background=False,
            tool_call_id="call_agent_1",
        )
    )
    ctx.renderer.handle(
        ev.ToolCall(
            id="call_sub_read_1",
            name="Read",
            args={"file_path": "src/penna/cli/screen.py", "offset": 1, "limit": 200},
            agent="sub1",
        )
    )
    ctx.renderer.handle(
        ev.CompactionStarted(
            kind="summary",
            reason="threshold",
            tokens_before=89300,
            agent="sub1",
        )
    )
    ctx.renderer.handle(
        ev.CompactionDone(
            kind="summary",
            tokens_before=89300,
            tokens_after=26300,
            detail="涵蓋前 22 則訊息",
            agent="sub1",
        )
    )
    ctx.renderer.handle(
        ev.ToolProgress(
            tool_call_id="call_agent_1",
            name="Agent",
            message="輪次 36 · 執行 Read · 1737.0k tokens",
        )
    )
    ctx.advance_clock(142.0)

    ctx.screen.status_fn = lambda: status_line(
        ctx.screen.console,
        task_bits=[Text("處理中", style="cyan")],
        usage={"prompt_tokens": 182400, "completion_tokens": 14200, "turns": 8, "last_request_s": 4.2},
        ctx_tokens=57000,
        window=FIXED_WINDOW,
        mode="default",
        agents=1,
        panel_rows=1,
        reserved_cells=ctx.screen.status_reserved_cells,
    )
    footer_rows = [
        AgentRow(
            id=MAIN, name=MAIN, title=MAIN, description="", model=FIXED_MODEL,
            background=False, status=RUNNING, activity="", since_wall=FIXED_WALL_SINCE,
            elapsed_s=312.0, prompt_tokens=182400, completion_tokens=14200,
            stoppable=False, kind=MAIN, long_lived=True,
        ),
        AgentRow(
            id="sub1", name="sub1", title="advisor:advisor-subagent",
            description="深度審查 FullScreen 與事件渲染狀態同步",
            model="qwen4-35b-a3b-ukisai-gsq-rco-iq3_s",
            background=False, status=RUNNING, activity="執行 Read",
            since_wall=FIXED_WALL_SINCE + 170.0, elapsed_s=142.0,
            prompt_tokens=1715000, completion_tokens=22000,
            stoppable=True, kind="agent", long_lived=True,
        ),
    ]
    _wire_footer(ctx, lambda: footer_rows)


async def _scene_footer_panel_idle(ctx: StoryContext) -> None:
    ctx.screen.echo_prompt("把程式碼搜尋丟到背景子代理跑，跑完再告訴我")
    ctx.renderer.handle(ev.TextDelta(text="已派出背景 explore 子代理搜尋測試案例與錯誤處理路徑；你可以在等待期間繼續輸入下一個指示。"))
    ctx.renderer.handle(
        ev.Done(
            final_text="已派出背景 explore 子代理搜尋測試案例與錯誤處理路徑。",
            stop_reason="end_turn",
            turns=4,
            usage={"prompt_tokens": 94500, "completion_tokens": 8300},
            duration_s=3.1,
        )
    )

    _wire_idle_status(
        ctx,
        task_bits=[Text("背景執行中", style="cyan")],
        ctx_tokens=32800,
        turns=4,
        prompt_tokens=94500,
        completion_tokens=8300,
        last_request_s=3.1,
        agents=1,
        activities=2,
        panel_rows=3,
        activity_tags=("classifier", "memory"),
    )
    footer_rows = [
        AgentRow(
            id=MAIN, name=MAIN, title=MAIN, description="", model=FIXED_MODEL,
            background=False, status=RUNNING, activity="", since_wall=FIXED_WALL_SINCE,
            elapsed_s=185.0, prompt_tokens=94500, completion_tokens=8300,
            stoppable=False, kind=MAIN, long_lived=True,
        ),
        AgentRow(
            id="sub_bg_1", name="sub_bg_1", title="explore",
            description="搜尋測試案例與錯誤處理路徑", model=FIXED_MODEL,
            background=True, status=RUNNING, activity="思考中",
            since_wall=FIXED_WALL_SINCE + 140.0, elapsed_s=45.0,
            prompt_tokens=24100, completion_tokens=1800,
            stoppable=True, kind="agent", long_lived=True,
        ),
        # Transient system activities MUST stay inline in the status bar and NEVER appear in the footer.
        AgentRow(
            id="act_mem_1", name="act_mem_1", title="memory",
            description="背景更新專案記憶索引", model="qwen3-8b",
            background=True, status=RUNNING, activity="整理長期記憶索引",
            since_wall=FIXED_WALL_SINCE + 179.0, elapsed_s=6.0,
            prompt_tokens=0, completion_tokens=0,
            stoppable=True, kind="memory", long_lived=False,
        ),
        AgentRow(
            id="act_cls_1", name="act_cls_1", title="classifier",
            description="安全分類器檢查中", model="qwen3-8b",
            background=True, status=RUNNING, activity="評估 Bash 權限安全性",
            since_wall=FIXED_WALL_SINCE + 183.0, elapsed_s=2.0,
            prompt_tokens=0, completion_tokens=0,
            stoppable=True, kind="classifier", long_lived=False,
        ),
    ]
    _wire_footer(ctx, lambda: footer_rows)


async def _scene_footer_fade_hold(ctx: StoryContext) -> None:
    ctx.set_time(1000.0)
    ctx.screen.echo_prompt("把程式碼搜尋丟到背景子代理跑，跑完再告訴我")
    ctx.renderer.handle(ev.TextDelta(text="背景 explore 子代理已完成搜尋，結果已回傳。"))
    ctx.renderer.handle(
        ev.Done(
            final_text="背景 explore 子代理已完成搜尋，結果已回傳。",
            stop_reason="end_turn",
            turns=5,
            usage={"prompt_tokens": 96200, "completion_tokens": 8900},
            duration_s=2.6,
        )
    )

    _wire_idle_status(
        ctx,
        task_bits=[Text("idle", style="#64748b")],
        ctx_tokens=33600,
        turns=5,
        prompt_tokens=96200,
        completion_tokens=8900,
        last_request_s=2.6,
        agents=0,
        panel_rows=0,
    )
    main_row = AgentRow(
        id=MAIN, name=MAIN, title=MAIN, description="", model=FIXED_MODEL,
        background=False, status=RUNNING, activity="", since_wall=FIXED_WALL_SINCE,
        elapsed_s=191.0, prompt_tokens=96200, completion_tokens=8900,
        stoppable=False, kind=MAIN, long_lived=True,
    )
    running_sub = AgentRow(
        id="sub_bg_1", name="sub_bg_1", title="explore",
        description="搜尋測試案例與錯誤處理路徑", model=FIXED_MODEL,
        background=True, status=RUNNING, activity="執行 Grep",
        since_wall=FIXED_WALL_SINCE + 140.0, elapsed_s=45.0,
        prompt_tokens=24100, completion_tokens=1800,
        stoppable=True, kind="agent", long_lived=True,
    )
    done_sub = AgentRow(
        id="sub_bg_1", name="sub_bg_1", title="explore",
        description="搜尋測試案例與錯誤處理路徑", model=FIXED_MODEL,
        background=True, status=DONE, activity="",
        since_wall=FIXED_WALL_SINCE + 140.0, elapsed_s=45.0,
        prompt_tokens=24100, completion_tokens=1800,
        stoppable=False, kind="agent", long_lived=True,
        finished_at=1000.0,
    )
    rows_box: list[list[AgentRow]] = [[main_row, running_sub]]
    hyst = _wire_footer(ctx, lambda: rows_box[0])
    # Stage 0: running at t=1000.0 establishes held_rows=2.
    hyst.render(rows_box[0], ctx.width, now=1000.0)
    # Stage 1 -> Stage 2: completed at t=1000.0, now t=1006.0 (past 5s fade, inside 10s hold).
    rows_box[0] = [main_row, done_sub]
    ctx.set_time(1006.0)
    ctx.screen._footer_cache = None


async def _scene_clear_screen(ctx: StoryContext) -> None:
    _print_standard_welcome(ctx)
    ctx.screen.echo_prompt("先前的對話紀錄會在 /clear 後全部清空")
    ctx.screen.clear_transcript()
    _print_standard_welcome(ctx)
    ctx.screen.console.print("已清空畫面與對話上下文")
    _wire_idle_status(ctx)


async def _scene_activity_modal(ctx: StoryContext) -> None:
    ctx.screen.echo_prompt("幫我背景跑探索與監控測試，讓我按 Alt+J 檢視進度")
    _wire_idle_status(
        ctx,
        task_bits=[Text("背景執行中", style="cyan")],
        ctx_tokens=38400,
        turns=5,
        prompt_tokens=112000,
        completion_tokens=9400,
        last_request_s=2.7,
        agents=1,
        shells=1,
        activities=2,
        panel_rows=4,
        activity_tags=("classifier", "memory"),
    )

    items = [
        ActivityItem(
            id="sub_bg_1",
            kind="agent",
            title="explore",
            description="搜尋測試案例與錯誤處理",
            model=FIXED_MODEL,
            status=RUNNING,
            activity="",
            elapsed_s=45.0,
            prompt_tokens=24100,
            completion_tokens=1800,
            stoppable=True,
            long_lived=True,
            background=True,
        ),
        ActivityItem(
            id="bg_sh_1",
            kind="monitor",
            title="bg_sh_1",
            description="pytest tests/test_cli_screen.py -q --looponfail",
            status=RUNNING,
            activity="",
            elapsed_s=128.0,
            stoppable=True,
            long_lived=True,
            background=True,
            attached_monitor=True,
            is_monitor=True,
            monitor_events=7,
        ),
        ActivityItem(
            id="act_mem_1",
            kind="memory",
            title="memory",
            description="背景更新專案記憶索引",
            model="qwen3-8b",
            status=RUNNING,
            activity="整理長期記憶索引",
            elapsed_s=6.0,
            stoppable=True,
            long_lived=False,
            background=True,
        ),
        ActivityItem(
            id="act_cls_1",
            kind="classifier",
            title="classifier",
            description="安全分類器檢查中",
            model="qwen3-8b",
            status=RUNNING,
            activity="評估 Bash 權限安全性",
            elapsed_s=2.0,
            stoppable=True,
            long_lived=False,
            background=True,
        ),
    ]

    logs: dict[str, list[str]] = {
        "sub_bg_1": [
            "● Read(tests/test_cli_screen.py)",
            "● Grep(pattern='ActivityPanel')",
            "正在彙整錯誤處理路徑…",
        ],
        "bg_sh_1": [
            "........... [100%]",
            "11 passed in 1.42s",
            "[monitor] 等待下一次檔案變更事件…",
        ],
        "act_mem_1": ["掃描 14 筆長期記憶並重建索引…"],
        "act_cls_1": ["評估 Bash 權限規則…"],
    }

    ctx.screen.on_open_activity_viewer = lambda initial_id=None, initial_subview="list": ActivityPanel(
        fetch_items=lambda: items,
        fetch_log=lambda item_id: logs.get(item_id, []),
        stop_item=lambda item_id: (True, f"已停止 {item_id}"),
        clear_item=lambda _item_id: None,
        detach_monitor=lambda item_id: (True, f"已解除掛載監看 {item_id}"),
        refresh_interval_s=0.0,
        clock=lambda: ctx.clock_box[0],
        initial_id=initial_id,
        initial_subview="detail" if initial_subview == "detail" else "list",
    )
    await ctx.send_keys("\x07", settle_s=0.04)
    await ctx.wait_until(lambda: ctx.screen.panel is not None)


async def _scene_activity_modal_detail(ctx: StoryContext) -> None:
    ctx.screen.echo_prompt("從底部子代理列按 ↓ + Enter 直接跳進詳情檢視")
    _wire_idle_status(
        ctx,
        task_bits=[Text("背景執行中", style="cyan")],
        ctx_tokens=38400,
        turns=5,
        prompt_tokens=112000,
        completion_tokens=9400,
        last_request_s=2.7,
        agents=1,
        shells=1,
        panel_rows=2,
    )
    footer_rows = [
        AgentRow(
            id=MAIN, name=MAIN, title=MAIN, description="", model=FIXED_MODEL,
            background=False, status=RUNNING, activity="", since_wall=FIXED_WALL_SINCE,
            elapsed_s=185.0, prompt_tokens=112000, completion_tokens=9400,
            stoppable=False, kind=MAIN, long_lived=True,
        ),
        AgentRow(
            id="sub_bg_1", name="sub_bg_1", title="explore",
            description="搜尋測試案例與錯誤處理", model=FIXED_MODEL,
            background=True, status=RUNNING, activity="思考中",
            since_wall=FIXED_WALL_SINCE + 140.0, elapsed_s=45.0,
            prompt_tokens=24100, completion_tokens=1800,
            stoppable=True, kind="agent", long_lived=True,
        ),
    ]
    _wire_footer(ctx, lambda: footer_rows)

    items = [
        ActivityItem(
            id="sub_bg_1", kind="agent", title="explore", description="搜尋測試案例與錯誤處理",
            model=FIXED_MODEL, status=RUNNING, activity="", elapsed_s=45.0,
            prompt_tokens=24100, completion_tokens=1800, stoppable=True, long_lived=True, background=True,
        ),
        ActivityItem(
            id="bg_sh_1", kind="monitor", title="bg_sh_1",
            description="pytest tests/test_cli_screen.py -q --looponfail",
            status=RUNNING, activity="", elapsed_s=128.0, stoppable=True, long_lived=True,
            background=True, attached_monitor=True, is_monitor=True, monitor_events=7,
        ),
    ]
    logs = {
        "sub_bg_1": [
            "● Read(tests/test_cli_screen.py)",
            "● Grep(pattern='ActivityPanel')",
            "正在彙整錯誤處理路徑…",
        ],
        "bg_sh_1": ["11 passed in 1.42s", "[monitor] 等待下一次檔案變更事件…"],
    }
    ctx.screen.on_open_activity_viewer = lambda initial_id=None, initial_subview="list": ActivityPanel(
        fetch_items=lambda: items,
        fetch_log=lambda item_id: logs.get(item_id, []),
        stop_item=lambda item_id: (True, f"已停止 {item_id}"),
        clear_item=lambda _item_id: None,
        detach_monitor=lambda item_id: (True, f"已解除掛載監看 {item_id}"),
        refresh_interval_s=0.0,
        clock=lambda: ctx.clock_box[0],
        initial_id=initial_id,
        initial_subview="detail" if initial_subview == "detail" else "list",
    )
    # Drive the real footer -> detail keyboard flow: Down highlights row 0, Enter opens detail directly.
    await ctx.send_keys("\x1b[B", settle_s=0.03)
    await ctx.wait_until(lambda: ctx.screen._footer_sel == "sub_bg_1")
    await ctx.send_keys("\r", settle_s=0.04)
    await ctx.wait_until(lambda: ctx.screen.panel is not None and ctx.screen.panel.subview == "detail")


SCENES: tuple[SceneSpec, ...] = (
    SceneSpec(
        name="welcome",
        title="Welcome Banner & Idle Composer",
        description="Startup welcome banner (print_welcome), empty composer, and idle status bar.",
        setup=_scene_welcome,
    ),
    SceneSpec(
        name="permission_free_text",
        title="Item #2: Permission Free-Text Input",
        description="ask_choice(allow_free_text=True) with '不需要在' typed into composer without duplicate echo in the options block.",
        setup=_scene_permission_free_text,
    ),
    SceneSpec(
        name="menu_picker",
        title="Item #3: /menu Numeric Picker & Viewport",
        description="12-item numeric choice picker highlighted at item 10, comparing deduplicated numbering and viewport windowing.",
        setup=_scene_menu_picker,
    ),
    SceneSpec(
        name="subagent_running_compaction",
        title="Item #6: Merged Subagent Card & Calm Live Footer",
        description="Foreground advisor:advisor-subagent merged in place via tool_call_id, scoped compaction note on card, live long-lived footer below status bar.",
        setup=_scene_subagent_running_compaction,
    ),
    SceneSpec(
        name="footer_panel_idle",
        title="Item #7: Calm Long-Lived Subagent Footer & Inline Transient Status",
        description="Idle lead with running explore subagent in calm footer (main + agent only) while transient classifier/memory stay inline in the 1-row status bar.",
        setup=_scene_footer_panel_idle,
    ),
    SceneSpec(
        name="footer_fade_hold",
        title="Item #7b: Two-Stage Anti-Jitter Fade + 10s Height Hold",
        description="Completed subagent faded out after 5s while 2-row height stays held with blank padding during the 10s hysteresis window (zero composer shift).",
        setup=_scene_footer_fade_hold,
    ),
    SceneSpec(
        name="clear_screen",
        title="Item #9: /clear Restores Welcome Banner",
        description="screen.clear_transcript() followed by print_welcome() and '已清空畫面與對話上下文' matching cmd_clear.",
        setup=_scene_clear_screen,
    ),
    SceneSpec(
        name="activity_modal",
        title="Item #7/#8: Alt+J Modal Background Activity Viewer",
        description="On-demand Alt+J ActivityPanel listing running subagent ('思考中'), shell with attached Monitor Stream, and transient system activities.",
        setup=_scene_activity_modal,
    ),
    SceneSpec(
        name="activity_modal_detail",
        title="Item #8b: Direct Detail Jump from Calm Footer (Down + Enter)",
        description="Pressing Down highlights row 0 in the calm footer; Enter opens ActivityPanel directly on that subagent's live detail subview.",
        setup=_scene_activity_modal_detail,
    ),
)

SCENES_BY_NAME: dict[str, SceneSpec] = {spec.name: spec for spec in SCENES}


# ---------------------------------------------------------------------------
# FullScreen Capture Runner
# ---------------------------------------------------------------------------


async def capture_scene(spec: SceneSpec, width: int) -> CapturedFrame:
    set_theme("nebula")
    prev_kitty = os.environ.get("PENNA_KITTY_KEYS")
    os.environ["PENNA_KITTY_KEYS"] = "0"
    height = spec.height
    bridge = PyteBridge(width, height)
    vt_out = Vt100_Output(
        bridge,
        lambda: Size(rows=height, columns=width),
        default_color_depth=ColorDepth.TRUE_COLOR,
    )
    clock_box = [1000.0]

    try:
        with create_pipe_input() as pipe_in:
            screen = FullScreen(
                commands=[("/help", "說明"), ("/menu", "開啟互動指令選單"), ("/clear", "清空對話")],
                workdir=Path(FIXED_WORKDIR),
                input=pipe_in,
                output=vt_out,
                mouse=True,
                guard_s=0.0,
                clock=lambda: clock_box[0],
            )
            screen._replayed = True

            rendered_event = asyncio.Event()

            def _on_after_render(_app: Any) -> None:
                rendered_event.set()

            screen.app.after_render += _on_after_render

            renderer = EventRenderer(
                console=screen.console,
                ui_store=screen.ui.store,
                window=FIXED_WINDOW,
                clock=lambda: clock_box[0],
            )
            renderer.card_sink = screen.put_card
            renderer.on_status_stale = screen.invalidate_status
            renderer.draw_status_elsewhere = lambda _bar: True
            screen.on_toggle_expand = renderer.toggle_all_cards

            ctx = StoryContext(
                screen=screen,
                renderer=renderer,
                pipe_input=pipe_in,
                width=width,
                height=height,
                clock_box=clock_box,
            )

            run_task = asyncio.create_task(screen.run())
            try:
                await ctx.wait_until(lambda: screen.app.is_running)
                await spec.setup(ctx)
                await asyncio.sleep(0.04)

                # Deterministic final render pass into PyteBridge
                if ctx.fixed_spin is not None:
                    screen._spin = ctx.fixed_spin
                screen.invalidate_status()
                rendered_event.clear()
                screen.app.invalidate()
                try:
                    await asyncio.wait_for(rendered_event.wait(), timeout=1.0)
                except TimeoutError:
                    pass
                if ctx.fixed_spin is not None:
                    screen._spin = ctx.fixed_spin
                screen.app.renderer.render(screen.app, screen.app.layout)
                frame = extract_frame(bridge.screen, spec, width, height)
            finally:
                screen._close_panel()
                screen.close()
                await run_task
                for task in ctx.tasks:
                    if not task.done():
                        task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, EOFError):
                        pass
        return frame
    finally:
        if prev_kitty is None:
            os.environ.pop("PENNA_KITTY_KEYS", None)
        else:
            os.environ["PENNA_KITTY_KEYS"] = prev_kitty


# ---------------------------------------------------------------------------
# HTML Frame Renderer & Chromium Screenshotter
# ---------------------------------------------------------------------------


def _cell_style(cell: CellSpec, *, is_cursor: bool) -> str:
    if is_cursor:
        fg, bg = CURSOR_FG, CURSOR_BG
    elif cell.reverse:
        fg, bg = cell.bg, cell.fg
    else:
        fg, bg = cell.fg, cell.bg

    parts: list[str] = []
    if fg != DEFAULT_FG:
        parts.append(f"color:{fg}")
    if bg != DEFAULT_BG:
        parts.append(f"background:{bg}")
    if cell.bold:
        parts.append("font-weight:700")
    if cell.dim and not is_cursor:
        parts.append("opacity:0.62")
    if cell.italics:
        parts.append("font-style:italic")
    return ";".join(parts)


_WIDE_SYMBOL_CHARS = frozenset("◯⏺")


def render_frame_html(frame: CapturedFrame) -> str:
    rows_html: list[str] = []
    for y, row in enumerate(frame.cells):
        col = 0
        cell_spans: list[str] = []
        for cell in row:
            is_cursor = (y == frame.cursor_y) and (col <= frame.cursor_x < col + cell.width)
            cls = "c w2" if cell.width == 2 else "c"
            if cell.char in _WIDE_SYMBOL_CHARS:
                cls += " sym"
            if is_cursor:
                cls += " cur"
            style = _cell_style(cell, is_cursor=is_cursor)
            style_attr = f' style="{style}"' if style else ""
            ch_text = "\u00a0" if cell.char == " " else html_lib.escape(cell.char, quote=False)
            cell_spans.append(f'<span class="{cls}"{style_attr}>{ch_text}</span>')
            col += cell.width
        rows_html.append(f'<div class="r">{"".join(cell_spans)}</div>')

    grid_w = frame.width * CELL_W_PX
    grid_h = frame.height * CELL_H_PX
    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<title>{html_lib.escape(frame.scene)} ({frame.width}x{frame.height})</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: {grid_w + FRAME_PAD_PX * 2}px;
    height: {grid_h + FRAME_PAD_PX * 2}px;
    background: {DEFAULT_BG};
    color: {DEFAULT_FG};
    overflow: hidden;
  }}
  body {{
    padding: {FRAME_PAD_PX}px;
    font-family: 'Consolas', 'Microsoft JhengHei', 'Segoe UI Symbol', monospace;
    font-size: {FONT_SIZE_PX}px;
    line-height: {CELL_H_PX}px;
    -webkit-font-smoothing: antialiased;
    text-rendering: geometricPrecision;
  }}
  .term {{
    width: {grid_w}px;
    height: {grid_h}px;
    background: {DEFAULT_BG};
  }}
  .r {{
    display: grid;
    grid-template-columns: repeat({frame.width}, {CELL_W_PX}px);
    height: {CELL_H_PX}px;
    width: {grid_w}px;
    white-space: pre;
  }}
  .c {{
    grid-column: span 1;
    width: {CELL_W_PX}px;
    height: {CELL_H_PX}px;
    line-height: {CELL_H_PX}px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    overflow: visible;
  }}
  .c.w2 {{
    grid-column: span 2;
    width: {CELL_W_PX * 2}px;
  }}
  .c.sym {{
    font-size: 11px;
  }}
  .c.cur {{
    border-radius: 1px;
  }}
</style>
</head>
<body>
<div class="term">
{"".join(rows_html)}
</div>
</body>
</html>
"""


def find_chromium_binary() -> Path:
    local_app = Path(os.environ.get("LOCALAPPDATA", ""))
    pw_root = local_app / "ms-playwright"
    candidates: list[Path] = []
    if pw_root.is_dir():
        candidates.extend(
            sorted(pw_root.glob("chromium_headless_shell-*/chrome-*win*/chrome-headless-shell.exe"), reverse=True)
        )
        candidates.extend(
            sorted(pw_root.glob("chromium-*/chrome-win*/chrome.exe"), reverse=True)
        )
        candidates.extend(
            sorted(pw_root.glob("chromium_headless_shell-*/chrome-linux/headless_shell"), reverse=True)
        )
        candidates.extend(
            sorted(pw_root.glob("chromium-*/chrome-linux/chrome"), reverse=True)
        )

    for pf_var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(pf_var)
        if not base:
            continue
        bp = Path(base)
        candidates.extend([
            bp / "Google" / "Chrome" / "Application" / "chrome.exe",
            bp / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        ])

    for name in ("chrome-headless-shell", "chromium", "google-chrome", "chrome", "msedge"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))

    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError(
        "No local Chromium/Edge binary found (checked %LOCALAPPDATA%\\ms-playwright, Program Files, PATH)."
    )


def screenshot_frame(chromium: Path, frame: CapturedFrame, png_path: Path) -> None:
    win_w = frame.width * CELL_W_PX + FRAME_PAD_PX * 2
    win_h = frame.height * CELL_H_PX + FRAME_PAD_PX * 2
    html_doc = render_frame_html(frame)

    with tempfile.TemporaryDirectory(prefix="penna-sb-") as tmp_dir:
        html_path = Path(tmp_dir) / f"{frame.scene}_{frame.width}x{frame.height}.html"
        html_path.write_text(html_doc, encoding="utf-8")
        cmd = [
            str(chromium),
            "--headless",
            "--disable-gpu",
            "--hide-scrollbars",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--force-device-scale-factor=2",
            f"--window-size={win_w},{win_h}",
            f"--screenshot={png_path.resolve()}",
            html_path.resolve().as_uri(),
        ]
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        if res.returncode != 0 or not png_path.is_file() or png_path.stat().st_size == 0:
            raise RuntimeError(
                f"Chromium screenshot failed for {frame.scene} {frame.width}x{frame.height} "
                f"(rc={res.returncode}): {res.stderr.strip()}"
            )


# ---------------------------------------------------------------------------
# Gallery & Comparison HTML Builders
# ---------------------------------------------------------------------------


def _frame_stem(scene: str, width: int, height: int) -> str:
    return f"{scene}_{width}x{height}"


def write_gallery_html(out_dir: Path, tag: str, frames: list[CapturedFrame]) -> Path:
    grouped: dict[str, list[CapturedFrame]] = {}
    for frame in frames:
        grouped.setdefault(frame.scene, []).append(frame)

    nav_links = "".join(
        f'<a class="pill" href="#scene-{html_lib.escape(name)}">{html_lib.escape(name)}</a>'
        for name in grouped
    )

    sections: list[str] = []
    for scene_name, scene_frames in grouped.items():
        first = scene_frames[0]
        cards: list[str] = []
        for fr in scene_frames:
            stem = _frame_stem(fr.scene, fr.width, fr.height)
            cards.append(
                f"""
                <article class="card" data-width="{fr.width}">
                  <div class="card-head">
                    <span class="badge">{fr.width}×{fr.height}</span>
                    <span class="meta">cursor ({fr.cursor_x}, {fr.cursor_y})</span>
                    <span class="links">
                      <a href="{stem}.png" target="_blank">PNG</a>
                      <a href="{stem}.txt" target="_blank">TXT</a>
                    </span>
                  </div>
                  <div class="img-wrap">
                    <img src="{stem}.png" alt="{html_lib.escape(fr.scene)} {fr.width}x{fr.height}" loading="lazy">
                  </div>
                  <details class="dump">
                    <summary>Plain text dump ({stem}.txt)</summary>
                    <pre>{html_lib.escape(fr.plain_text)}</pre>
                  </details>
                </article>
                """
            )
        sections.append(
            f"""
            <section class="scene" id="scene-{html_lib.escape(scene_name)}">
              <h2>{html_lib.escape(first.title)} <code>{html_lib.escape(scene_name)}</code></h2>
              <p class="desc">{html_lib.escape(first.description)}</p>
              <div class="grid">{"".join(cards)}</div>
            </section>
            """
        )

    doc = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<title>Penna TUI Storybook — {html_lib.escape(tag)}</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{
    margin: 0; padding: 24px 32px 64px;
    background: #090d12; color: #e6edf3;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Microsoft JhengHei', sans-serif;
  }}
  header {{
    position: sticky; top: 0; z-index: 10;
    background: rgba(9, 13, 18, 0.94); backdrop-filter: blur(8px);
    padding: 14px 0 12px; margin-bottom: 24px; border-bottom: 1px solid #21262d;
  }}
  .top-row {{ display: flex; flex-wrap: wrap; align-items: center; gap: 12px; justify-content: space-between; }}
  h1 {{ margin: 0; font-size: 20px; }}
  .tag {{ background: #1e3a5f; color: #67e8f9; padding: 2px 10px; border-radius: 999px; font-size: 13px; }}
  .nav {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }}
  .pill, .filter-btn {{
    background: #161b22; color: #c9d1d9; border: 1px solid #30363d;
    border-radius: 6px; padding: 4px 10px; font-size: 12px; text-decoration: none; cursor: pointer;
  }}
  .pill:hover, .filter-btn.active {{ border-color: #38bdf8; color: #67e8f9; }}
  .scene {{ margin-bottom: 40px; }}
  .scene h2 {{ margin: 0 0 6px; font-size: 17px; display: flex; align-items: center; gap: 10px; }}
  .scene h2 code {{ font-size: 12px; color: #7dd3fc; background: #161b22; padding: 2px 7px; border-radius: 5px; }}
  .desc {{ margin: 0 0 14px; color: #8b949e; font-size: 13px; }}
  .grid {{ display: flex; flex-direction: column; gap: 18px; }}
  .card {{ background: #161b22; border: 1px solid #30363d; border-radius: 10px; overflow: hidden; }}
  .card.hidden {{ display: none; }}
  .card-head {{
    display: flex; align-items: center; gap: 12px; padding: 8px 14px;
    background: #0d1117; border-bottom: 1px solid #21262d; font-size: 12px;
  }}
  .badge {{ background: #1f2937; color: #fde047; padding: 2px 8px; border-radius: 4px; font-family: Consolas, monospace; }}
  .meta {{ color: #8b949e; font-family: Consolas, monospace; }}
  .links {{ margin-left: auto; display: flex; gap: 10px; }}
  .links a {{ color: #58a6ff; text-decoration: none; }}
  .img-wrap {{ padding: 12px; background: #0d1117; overflow-x: auto; }}
  .img-wrap img {{ display: block; max-width: 100%; height: auto; border: 1px solid #21262d; border-radius: 6px; }}
  .dump {{ border-top: 1px solid #21262d; padding: 8px 14px; font-size: 12px; }}
  .dump summary {{ cursor: pointer; color: #8b949e; }}
  .dump pre {{
    margin: 10px 0 4px; padding: 10px; background: #0d1117; border-radius: 6px;
    overflow-x: auto; font-family: Consolas, 'Microsoft JhengHei', monospace; font-size: 12px; line-height: 1.4;
  }}
</style>
</head>
<body>
<header>
  <div class="top-row">
    <h1>Penna TUI Visual Storybook <span class="tag">{html_lib.escape(tag)}</span></h1>
    <div>
      <button class="filter-btn active" data-filter="all">All widths</button>
      <button class="filter-btn" data-filter="120">120 col</button>
      <button class="filter-btn" data-filter="80">80 col</button>
    </div>
  </div>
  <nav class="nav">{nav_links}</nav>
</header>
{"".join(sections)}
<script>
  document.querySelectorAll('.filter-btn').forEach(btn => {{
    btn.addEventListener('click', () => {{
      document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      const w = btn.dataset.filter;
      document.querySelectorAll('.card').forEach(card => {{
        card.classList.toggle('hidden', w !== 'all' && card.dataset.width !== w);
      }});
    }});
  }});
</script>
</body>
</html>
"""
    index_path = out_dir / "index.html"
    index_path.write_text(doc, encoding="utf-8")
    return index_path


def write_compare_html(root_dir: Path, baseline_tag: str, current_tag: str, frames: list[CapturedFrame]) -> Path:
    base_dir = root_dir / baseline_tag
    curr_dir = root_dir / current_tag
    rows_html: list[str] = []

    for fr in frames:
        stem = _frame_stem(fr.scene, fr.width, fr.height)
        base_png = base_dir / f"{stem}.png"
        curr_png = curr_dir / f"{stem}.png"
        base_txt = base_dir / f"{stem}.txt"
        curr_txt = curr_dir / f"{stem}.txt"

        base_img = (
            f'<img src="{html_lib.escape(baseline_tag)}/{stem}.png" alt="before {stem}">'
            if base_png.is_file()
            else f'<div class="missing">Missing baseline: {html_lib.escape(baseline_tag)}/{stem}.png</div>'
        )
        curr_img = (
            f'<img src="{html_lib.escape(current_tag)}/{stem}.png" alt="after {stem}">'
            if curr_png.is_file()
            else f'<div class="missing">Missing target: {html_lib.escape(current_tag)}/{stem}.png</div>'
        )

        diff_block = ""
        if base_txt.is_file() and curr_txt.is_file():
            diff_lines = list(
                difflib.unified_diff(
                    base_txt.read_text(encoding="utf-8").splitlines(),
                    curr_txt.read_text(encoding="utf-8").splitlines(),
                    fromfile=f"{baseline_tag}/{stem}.txt",
                    tofile=f"{current_tag}/{stem}.txt",
                    lineterm="",
                )
            )
            diff_label = f"Text diff ({len(diff_lines)} lines)" if diff_lines else "Text diff (identical)"
            diff_body = "\n".join(diff_lines) if diff_lines else "(no plain-text changes)"
            diff_block = f'<details class="diff"><summary>{diff_label}</summary><pre>{html_lib.escape(diff_body)}</pre></details>'

        rows_html.append(
            f"""
            <section class="cmp-card">
              <div class="cmp-head">
                <strong>{html_lib.escape(fr.title)}</strong>
                <code>{html_lib.escape(fr.scene)} · {fr.width}×{fr.height}</code>
              </div>
              <p class="cmp-desc">{html_lib.escape(fr.description)}</p>
              <div class="pair">
                <div class="pane">
                  <div class="pane-label before">BEFORE · {html_lib.escape(baseline_tag)}</div>
                  {base_img}
                </div>
                <div class="pane">
                  <div class="pane-label after">AFTER · {html_lib.escape(current_tag)}</div>
                  {curr_img}
                </div>
              </div>
              {diff_block}
            </section>
            """
        )

    doc = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<title>Penna TUI Compare — {html_lib.escape(baseline_tag)} vs {html_lib.escape(current_tag)}</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{
    margin: 0; padding: 24px 28px 64px;
    background: #090d12; color: #e6edf3;
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Microsoft JhengHei', sans-serif;
  }}
  h1 {{ margin: 0 0 20px; font-size: 20px; }}
  .cmp-card {{
    background: #161b22; border: 1px solid #30363d; border-radius: 10px;
    margin-bottom: 26px; overflow: hidden;
  }}
  .cmp-head {{
    display: flex; align-items: center; gap: 12px; padding: 10px 16px;
    background: #0d1117; border-bottom: 1px solid #21262d;
  }}
  .cmp-head code {{ color: #7dd3fc; font-size: 12px; }}
  .cmp-desc {{ margin: 8px 16px 0; color: #8b949e; font-size: 13px; }}
  .pair {{
    display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 14px; padding: 14px 16px;
  }}
  @media (max-width: 1100px) {{ .pair {{ grid-template-columns: 1fr; }} }}
  .pane {{ background: #0d1117; border: 1px solid #21262d; border-radius: 8px; padding: 10px; overflow-x: auto; }}
  .pane-label {{ font-size: 11px; font-weight: 700; letter-spacing: 0.06em; margin-bottom: 8px; }}
  .pane-label.before {{ color: #fbbf24; }}
  .pane-label.after {{ color: #34d399; }}
  .pane img {{ display: block; max-width: 100%; height: auto; }}
  .missing {{ padding: 24px; color: #f85149; font-family: Consolas, monospace; font-size: 12px; }}
  .diff {{ border-top: 1px solid #21262d; padding: 8px 16px; font-size: 12px; }}
  .diff summary {{ cursor: pointer; color: #8b949e; }}
  .diff pre {{
    margin: 8px 0 4px; padding: 10px; background: #0d1117; border-radius: 6px;
    overflow-x: auto; font-family: Consolas, 'Microsoft JhengHei', monospace; font-size: 12px;
  }}
</style>
</head>
<body>
<h1>Penna TUI Compare: {html_lib.escape(baseline_tag)} vs {html_lib.escape(current_tag)}</h1>
{"".join(rows_html)}
</body>
</html>
"""
    compare_path = root_dir / f"compare_{baseline_tag}_vs_{current_tag}.html"
    compare_path.write_text(doc, encoding="utf-8")
    return compare_path


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Capture deterministic PNG screenshots and an HTML gallery of Penna's FullScreen TUI."
    )
    parser.add_argument("--tag", default="before", help="Output tag directory name (default: before)")
    parser.add_argument("--compare", default=None, help="Baseline tag to generate side-by-side compare HTML against")
    parser.add_argument(
        "--scenes",
        default=None,
        help=f"Comma-separated subset of scenes ({','.join(SCENES_BY_NAME)})",
    )
    parser.add_argument("--widths", default=None, help="Comma-separated terminal widths (default: 120,80)")
    parser.add_argument(
        "--out-dir",
        default=".scratch/tui-storybook",
        help="Root output directory (default: .scratch/tui-storybook)",
    )
    return parser.parse_args(argv)


def _select_scenes(raw: str | None) -> list[SceneSpec]:
    if not raw:
        return list(SCENES)
    names = [part.strip() for part in raw.split(",") if part.strip()]
    unknown = [n for n in names if n not in SCENES_BY_NAME]
    if unknown:
        raise SystemExit(f"Unknown scene(s): {', '.join(unknown)}. Valid: {', '.join(SCENES_BY_NAME)}")
    return [SCENES_BY_NAME[n] for n in names]


def _select_widths(raw: str | None) -> tuple[int, ...] | None:
    if not raw:
        return None
    widths: list[int] = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        val = int(s)
        if val < 20:
            raise SystemExit(f"Invalid width {val}: must be >= 20")
        widths.append(val)
    if not widths:
        raise SystemExit("--widths must include at least one width")
    return tuple(widths)


async def run_storybook(args: argparse.Namespace) -> int:
    scenes = _select_scenes(args.scenes)
    width_override = _select_widths(args.widths)
    chromium = find_chromium_binary()

    root_dir = Path(args.out_dir)
    if not root_dir.is_absolute():
        root_dir = _REPO_ROOT / root_dir
    tag_dir = root_dir / args.tag
    tag_dir.mkdir(parents=True, exist_ok=True)

    frames: list[CapturedFrame] = []
    for spec in scenes:
        for w in (width_override or spec.widths):
            frame = await capture_scene(spec, w)
            frames.append(frame)
            stem = _frame_stem(frame.scene, frame.width, frame.height)
            (tag_dir / f"{stem}.txt").write_text(frame.plain_text + "\n", encoding="utf-8")

    with ThreadPoolExecutor(max_workers=min(4, max(1, len(frames)))) as pool:
        futs = [
            pool.submit(
                screenshot_frame,
                chromium,
                fr,
                tag_dir / f"{_frame_stem(fr.scene, fr.width, fr.height)}.png",
            )
            for fr in frames
        ]
        for fut in futs:
            fut.result()

    index_path = write_gallery_html(tag_dir, args.tag, frames)
    print(f"Captured {len(frames)} frames with {chromium.name} -> {tag_dir}")
    for fr in frames:
        stem = _frame_stem(fr.scene, fr.width, fr.height)
        png = tag_dir / f"{stem}.png"
        print(f"  {png} ({png.stat().st_size:,} bytes)")
    print(f"Gallery: {index_path}")

    if args.compare:
        cmp_path = write_compare_html(root_dir, args.compare, args.tag, frames)
        print(f"Compare: {cmp_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    return asyncio.run(run_storybook(args))


if __name__ == "__main__":
    raise SystemExit(main())
