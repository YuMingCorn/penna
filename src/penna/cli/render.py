from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any
import json
import os
import re
import secrets
import tempfile
import time

from rich import box
from rich.cells import cell_len
from rich.console import Console, Group, RenderableType
from rich.padding import Padding
from rich.table import Table
from rich.text import Text

from ..config.defaults import int_constant
from ..runtime import events as ev
from ..tools.ask_user import call_headers, result_summary
from ..utils.humanize import fmt_tokens_si, format_duration
from ..utils.pricing import format_cost_usd
from ..utils.temp_files import PRIVATE_TEMP_MODE
from .theme import current_theme
from .agent_panel import fmt_clock, fmt_tokens
from .keymap import ACTIVITY_VIEWER_LABEL
from .tui_state import (Activity, AgentCard, AppState, AppStateStore, Card, CardState, RunningTool, ThinkingCard,
                        ToolCard, ToolMeta, cancel_running, idle, put_card, toggle_expand_all)

THINKING_PUT_INTERVAL_S = 0.1
UNPARSEABLE_ARGS_LABEL = "格式錯誤的參數"

_GLYPH_FALLBACK = {
    "⏺": "*", "⎿": ">", "✻": "*", "❖": "*", "✗": "x", "✓": "+", "✱": "*", "○": "o", "✉": "M",
    "·": ".", "…": "...", "≥": ">=", "≤": "<=", "→": "->", "█": "#", "░": ":", "─": "-",
    "═": "=", "╭": "+", "╮": "+", "╰": "+", "╯": "+", "│": "|", "—": "-",
    "●": "#", "◎": "-", "■": "#", "❯": ">", "✔": "+", "☐": "o", "⊘": "-", "←": "<-",
    "↑": "^", "↓": "v", "⏵": ">", "⚠": "!", "▸": ">", "▾": "v",
}


def _enc(target: str | Console | None) -> str:
    if isinstance(target, str):
        return target or "utf-8"
    return getattr(target, "encoding", None) or "utf-8"


_PRINTABLE_BY_ENCODING_AND_CHAR: dict[tuple[str, str], bool] = {}


def can_print(target: str | Console | None, ch: str) -> bool:
    enc = _enc(target)
    key = (enc, ch)
    v = _PRINTABLE_BY_ENCODING_AND_CHAR.get(key)
    if v is None:
        try:
            ch.encode(enc)
            v = True
        except (UnicodeEncodeError, LookupError):
            v = False
        _PRINTABLE_BY_ENCODING_AND_CHAR[key] = v
    return v


def glyph(target: str | Console | None, ch: str) -> str:
    return ch if can_print(target, ch) else _GLYPH_FALLBACK.get(ch, "?")


def safe(target: str | Console | None, text: str) -> str:
    if can_print(target, text):
        return text
    out = []
    for ch in text:
        if can_print(target, ch):
            out.append(ch)
        else:
            out.append(_GLYPH_FALLBACK.get(ch, "?"))
    return "".join(out)


def fmt_k(n: int) -> str:
    return fmt_tokens_si(n)


def fmt_n(n: int) -> str:
    return f"{int(n or 0):,}"


def fmt_pct(a: int, b: int) -> str:
    return f"{(a * 100 // b)}%" if b else "-"


def fmt_s(sec: float | None) -> str:
    if not sec or sec <= 0:
        return ""
    return format_duration(sec)


def bar_style(ratio: float) -> str:
    if ratio >= 0.85:
        return "red"
    if ratio >= 0.70:
        return "yellow"
    return "green"


def water_style(tokens: int, clear_at: int, summarize_at: int) -> str:
    if tokens >= summarize_at:
        return "red"
    return "yellow" if tokens >= clear_at else "green"


def context_level(tokens: int, window: int, clear_at: int = 0, summarize_at: int = 0) -> str:
    if window <= 0:
        return "dim"
    return water_style(tokens, clear_at, summarize_at) if clear_at > 0 and summarize_at > 0 else bar_style(tokens / window)


def usage_bar(console: Console, cur: int, window: int, width: int | None = None, *, style: str | None = None) -> Text:
    if window <= 0:
        return Text("", style="dim")
    avail = width if width is not None else 12
    filled = min(avail, max(0, round(cur * avail / window)))
    full, empty = ("█", "·") if can_print(console, "█") else ("#", ".")
    t = Text()
    t.append(full * filled, style=style or bar_style(cur / window))
    t.append(empty * (avail - filled), style=current_theme().rule)
    return t


def kv_table(rows: list[tuple[str, str | Text]], *, label_style: str = "dim") -> Table:
    t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0), expand=False)
    t.add_column(no_wrap=True, style=label_style, min_width=max((cell_len(k) for k, _ in rows), default=0))
    t.add_column(overflow="fold")
    for k, v in rows:
        t.add_row(Text(k, style=label_style), v if isinstance(v, Text) else Text(str(v)))
    return t


def data_table(columns: list[str], rows: list[list], *, align: str = "right",
               wrap_columns: tuple[int, ...] = ()) -> Table:
    t = Table(box=box.SIMPLE_HEAVY, header_style=f"bold {current_theme().accent}", pad_edge=False,
              padding=(0, 1, 0, 0), expand=False)
    for i, c in enumerate(columns):
        t.add_column(c, no_wrap=i not in wrap_columns, justify="left" if i == 0 else align)
    for r in rows:
        t.add_row(*[x if isinstance(x, Text) else Text(str(x)) for x in r])
    return t


def section(console: Console, title: str, renderable, *, subtitle: str = "") -> Group:
    t = current_theme()
    items: list[RenderableType] = [
        Text(""),
        Text(safe(console, title), style=f"bold {t.accent}"),
        Padding(renderable, (0, 0, 0, 2)),
    ]
    if subtitle:
        items.append(Padding(Text(safe(console, subtitle), style="dim"), (0, 0, 0, 2)))
    return Group(*items)


_DIAGNOSTIC_WARNING_TOKENS = (
    "fallback",
    "降級",
    "備援",
    "連線異常",
    "暫停使用",
    "熔斷",
    "改由",
    "逾時",
    "失敗",
    "警告",
    "無法",
    "blocked",
    "unavailable",
    "timeout",
    "error",
    "circuit",
)


def _is_diagnostic_warning(text: str) -> bool:
    low = str(text or "").lower()
    return "⚠" in low or any(tok in low for tok in _DIAGNOSTIC_WARNING_TOKENS)


def diagnostic_warning(message: str, *, console: Console | None = None) -> Text:
    icon = glyph(console, "⚠") if console is not None else "⚠"
    msg = str(message or "").strip()
    if msg.startswith("⚠"):
        msg = msg[1:].lstrip()
    elif msg.startswith("·"):
        msg = msg[1:].lstrip()
    body = safe(console, msg) if console is not None else msg
    return Text(f"  {icon} {body}", style="yellow")


def task_status_bits(console: Console, tasks: list) -> list[Text]:
    in_progress = sorted(
        (t for t in tasks if getattr(t, "status", None) == "in_progress"),
        key=lambda t: int(t.id) if str(getattr(t, "id", "")).isdigit() else 10**9,
    )
    if in_progress:
        first = in_progress[0]
        subj = first.subject if len(first.subject) <= 30 else first.subject[:29] + safe(console, "…")
        theme = current_theme()
        bit = Text()
        bit.append(safe(console, "✱"), style=f"bold {theme.info_alt}")
        bit.append(f" #{first.id}", style=theme.info)
        bit.append(f" {subj}")
        if getattr(first, "owner", ""):
            bit.append(f" ({first.owner})", style=theme.secondary)
        bits = [bit]
        if len(in_progress) > 1:
            bits.append(Text(f"+{len(in_progress) - 1} 進行中", style=theme.muted))
        return bits
    pending = [t for t in tasks if getattr(t, "status", None) == "pending"]
    if pending:
        theme = current_theme()
        bit = Text()
        bit.append(safe(console, "○") + " ", style=theme.status_warn)
        bit.append(f"{len(pending)} 待辦", style=theme.fg_secondary)
        return [bit]
    return [Text("閒置", style=current_theme().fg_secondary)]


def _crop_cells(line: Text, cells: int) -> None:
    """就地把 line 截到不超過 cells 格。全形字切在半個的時候直接不要它：Rich 的 truncate 會補一個空白，
    結尾的 … 前面就多出一格空白。"""
    keep = len(line.plain)
    while keep and cell_len(line.plain[:keep]) > cells:
        keep -= 1
    line.right_crop(len(line.plain) - keep)


def _clip(console: Console, line: Text, width: int) -> None:
    if line.cell_len <= width:
        return
    if can_print(console, "…"):
        _crop_cells(line, width - 1)
        line.append("…")
    elif width >= 3:
        _crop_cells(line, width - 3)
        line.append("...", style="dim")
    else:
        _crop_cells(line, width)


MIN_TASK_CELLS = 8


def _status_task_seg(task_bits: list[Text] | None, theme: Any) -> Text:
    if not task_bits:
        return Text("閒置", style=theme.fg_secondary, no_wrap=True)
    task = Text(no_wrap=True)
    for i, bit in enumerate(task_bits):
        if i:
            task.append(" ")
        task.append_text(bit)
    return task


def _status_mode_seg(console: Console, mode: str | None, theme: Any) -> tuple[Text | None, Text | None]:
    if mode is None:
        return None, None
    mode_styles = {
        "plan": theme.mode_plan,
        "auto": theme.mode_auto,
        "acceptEdits": theme.mode_accept_edits,
    }
    mode_style = mode_styles.get(mode, theme.status_warn)
    is_default = mode == "default"
    hint = "Shift+Tab 切換模式" if is_default else f"{safe(console, '⏵⏵')} {mode}（Shift+Tab 切換）"
    hint_seg = Text(hint, style="dim" if is_default else mode_style, no_wrap=True)
    compact_seg = None if is_default else Text(f"{safe(console, '⏵⏵')} {mode}", style=mode_style, no_wrap=True)
    return hint_seg, compact_seg


def _status_agents_seg(
    console: Console,
    sep: str,
    *,
    agents: int,
    shells: int,
    activities: int,
    panel_rows: int,
    activity_tags: Sequence[str],
    theme: Any,
) -> tuple[Text | None, Text | None]:
    clean_tags = [str(t).strip() for t in activity_tags if str(t).strip()]
    bg_parts: list[str] = []
    compact_bg_parts: list[str] = []
    if agents > 0:
        bg_parts.append(f"{agents} agent" if agents == 1 else f"{agents} agents")
        compact_bg_parts.append(f"{agents}a")
    if shells > 0:
        bg_parts.append(f"{shells} shell" if shells == 1 else f"{shells} shells")
        compact_bg_parts.append(f"{shells}s")
    if clean_tags:
        bg_parts.extend(clean_tags)
        compact_bg_parts.append(clean_tags[0] if len(clean_tags) == 1 else f"{clean_tags[0]}+{len(clean_tags) - 1}")
    elif activities > 0:
        bg_parts.append(f"{activities} bg")
        compact_bg_parts.append(f"{activities}bg")

    if bg_parts:
        full_txt = f"{sep.join(bg_parts)}{sep}{ACTIVITY_VIEWER_LABEL}"
        compact_txt = f"{' '.join(compact_bg_parts)}{sep}{ACTIVITY_VIEWER_LABEL}"
        return (
            Text(safe(console, full_txt), style=theme.info, no_wrap=True),
            Text(safe(console, compact_txt), style=theme.info, no_wrap=True),
        )
    if panel_rows > 0:
        return (
            Text(safe(console, f"{panel_rows} bg{sep}{ACTIVITY_VIEWER_LABEL}"), style="dim", no_wrap=True),
            Text(safe(console, f"{panel_rows}bg{sep}{ACTIVITY_VIEWER_LABEL}"), style="dim", no_wrap=True),
        )
    return None, None


def _build_status_segments(
    console: Console,
    sep: str,
    theme: Any,
    *,
    task_bits: list[Text] | None,
    usage: dict,
    mode: str | None,
    background: str | None,
    agents: int,
    shells: int,
    activities: int,
    panel_rows: int,
    activity_tags: Sequence[str],
    keybind_hint: str | None,
) -> tuple[dict[str, Text], Text | None, Text | None]:
    segs: dict[str, Text] = {"task": _status_task_seg(task_bits, theme)}

    tokens = Text(no_wrap=True)
    tokens.append(safe(console, f"↑{fmt_k(usage.get('prompt_tokens', 0) or 0)}"), style=theme.info)
    tokens.append(" ")
    tokens.append(safe(console, f"↓{fmt_k(usage.get('completion_tokens', 0) or 0)}"), style=theme.info_alt)
    segs["tokens"] = tokens

    if (usage.get("turns", 0) or 0) > 0:
        segs["turns"] = Text(f"{usage['turns']} 輪", style=theme.secondary, no_wrap=True)
    if dur := fmt_s(usage.get("last_request_s")):
        segs["last"] = Text(f"上次 {dur}", style="dim", no_wrap=True)
    if keybind_hint and str(keybind_hint).strip():
        segs["keybind_hint"] = Text(safe(console, str(keybind_hint).strip()), style="dim", no_wrap=True)

    hint_seg, compact_hint_seg = _status_mode_seg(console, mode, theme)
    if hint_seg is not None:
        segs["hint"] = hint_seg

    agents_seg, compact_agents_seg = _status_agents_seg(
        console,
        sep,
        agents=agents,
        shells=shells,
        activities=activities,
        panel_rows=panel_rows,
        activity_tags=activity_tags,
        theme=theme,
    )
    if agents_seg is not None:
        segs["agents"] = agents_seg

    if background:   # precompute 策略：背景摘要的狀態（由 agent.sidecar.state 即時讀）
        segs["bg"] = Text(background, style=theme.info, no_wrap=True)

    return segs, compact_hint_seg, compact_agents_seg


def _status_ctx_seg(
    console: Console,
    ctx_tokens: int,
    window: int,
    bar_width: int,
    level: str,
    show_bar: bool,
    show_ratio: bool,
    theme: Any,
) -> Text:
    t = Text(no_wrap=True)
    t.append("ctx ", style="dim")
    t.append(fmt_pct(ctx_tokens, window), style=level)
    if show_bar and bar_width > 0:
        t.append(" ")
        t.append_text(usage_bar(console, ctx_tokens, window, width=bar_width, style=level))
    if show_ratio:
        t.append(f" {fmt_k(ctx_tokens)}/{fmt_k(window)}", style=theme.muted)
    return t


def _compose_status_line(
    console: Console,
    sep: str,
    theme: Any,
    segs: dict[str, Text],
    names: list[str],
    *,
    ctx_seg: Text | None,
    hint_override: Text | None,
    agents_override: Text | None,
    task_cells: int | None = None,
) -> Text:
    line = Text(no_wrap=True)
    line.append(safe(console, "⏺") + " ", style=theme.highlight_fg)
    for i, name in enumerate(names):
        if i:
            line.append(sep, style="dim")
        if name == "ctx" and ctx_seg is not None:
            seg = ctx_seg
        elif name == "hint" and hint_override is not None:
            seg = hint_override
        elif name == "agents" and agents_override is not None:
            seg = agents_override
        else:
            seg = segs[name]
        if name == "task" and task_cells is not None:
            seg = seg.copy()
            _clip(console, seg, task_cells)
        line.append_text(seg)
    return line


def _fit_status_line(
    console: Console,
    sep: str,
    theme: Any,
    segs: dict[str, Text],
    names: list[str],
    *,
    avail: int,
    ctx_tokens: int,
    window: int,
    bar_width: int,
    level: str,
    non_default_mode: bool,
    compact_hint_seg: Text | None,
    compact_agents_seg: Text | None,
) -> Text:
    show_ctx_bar = window > 0 and bar_width > 0
    show_ctx_ratio = window > 0
    compact_hint = False
    compact_agents = False

    def compose(task_cells: int | None = None) -> Text:
        ctx_seg = (
            _status_ctx_seg(console, ctx_tokens, window, bar_width, level, show_ctx_bar, show_ctx_ratio, theme)
            if window > 0
            else None
        )
        return _compose_status_line(
            console,
            sep,
            theme,
            segs,
            names,
            ctx_seg=ctx_seg,
            hint_override=compact_hint_seg if compact_hint else None,
            agents_override=compact_agents_seg if compact_agents else None,
            task_cells=task_cells,
        )

    # P3: turns / last, secondary keybind hints (and default-mode Shift+Tab hint)
    p3_drops = ["last", "turns", "keybind_hint"]
    if not non_default_mode:
        p3_drops.append("hint")
    for drop in p3_drops:
        if compose().cell_len <= avail:
            break
        if drop in names:
            names.remove(drop)

    # P2: tokens (↑in ↓out), ctx budget ratio (69.5k/131.1k)
    if compose().cell_len > avail and "tokens" in names:
        names.remove("tokens")
    if compose().cell_len > avail and show_ctx_ratio:
        show_ctx_ratio = False

    # P1: compact agents badge, shed whole fixed 12-cell Inline Gauge (12 -> 0), shed bg, shed agents
    if compose().cell_len > avail and "agents" in names and compact_agents_seg is not None:
        compact_agents = True
    if compose().cell_len > avail and show_ctx_bar:
        show_ctx_bar = False
    if compose().cell_len > avail and "bg" in names:
        names.remove("bg")
    if compose().cell_len > avail and "agents" in names:
        names.remove("agents")

    # Compactify P0 mode suffix (drop parenthetical Shift+Tab hint while keeping ⏵⏵ mode)
    if compose().cell_len > avail and non_default_mode and "hint" in names:
        compact_hint = True

    # Preserve all P0 segments down to narrow widths, clipping task if needed
    line = compose()
    if line.cell_len > avail and "task" in names:
        over = line.cell_len - avail
        task_len = segs["task"].cell_len
        if task_len - over >= 4:
            line = compose(task_cells=task_len - over)
        elif task_len > 4:
            line = compose(task_cells=min(MIN_TASK_CELLS, 4))

    _clip(console, line, avail)
    line.no_wrap = True
    return line


def status_line(console: Console, *, task_bits: list[Text] | None, usage: dict,
                ctx_tokens: int, window: int, bar_width: int = 12,
                clear_at: int = 0, summarize_at: int = 0, mode: str | None = None,
                background: str | None = None, agents: int = 0, shells: int = 0,
                activities: int = 0, panel_rows: int = 0,
                activity_tags: Sequence[str] = (),
                keybind_hint: str | None = None,
                reserved_cells: int = 0) -> Text:
    _ = (clear_at, summarize_at)
    sep = f" {safe(console, '·')} "
    theme = current_theme()
    segs, compact_hint_seg, compact_agents_seg = _build_status_segments(
        console,
        sep,
        theme,
        task_bits=task_bits,
        usage=usage,
        mode=mode,
        background=background,
        agents=agents,
        shells=shells,
        activities=activities,
        panel_rows=panel_rows,
        activity_tags=activity_tags,
        keybind_hint=keybind_hint,
    )
    level = bar_style(ctx_tokens / window) if window > 0 else ""
    names = [
        n for n in ("task", "ctx", "bg", "tokens", "turns", "last", "hint", "keybind_hint", "agents")
        if n in segs or (n == "ctx" and window > 0)
    ]
    return _fit_status_line(
        console,
        sep,
        theme,
        segs,
        names,
        avail=max(1, (console.width or 80) - reserved_cells),
        ctx_tokens=ctx_tokens,
        window=window,
        bar_width=bar_width,
        level=level,
        non_default_mode=mode not in (None, "default"),
        compact_hint_seg=compact_hint_seg,
        compact_agents_seg=compact_agents_seg,
    )



def strip_diff_headers(lines: list[str]) -> list[str]:
    out, in_header = [], True
    for ln in lines:
        if ln.startswith("diff --git"):
            in_header = True
        elif ln.startswith("@@"):
            in_header = False
        elif in_header and ln.startswith(("--- ", "+++ ", "index ")):
            continue
        out.append(ln)
    return out


def diff_line_style(line: str) -> str:
    if line.startswith("+"):
        return "green"
    if line.startswith("-"):
        return "red"
    if line.startswith("diff --git"):
        return "bold"
    return "cyan dim" if line.startswith("@@") else "dim"


def tool_style(name: str) -> tuple[str, str]:
    low = name.lower()
    if any(k in low for k in ("edit", "write", "patch", "update", "create", "delete", "remove", "mkdir")):
        return "#a855f7", "bold #d8b4fe"
    if any(k in low for k in ("bash", "shell", "exec", "command", "run_", "terminal", "job")):
        return "#f59e0b", "bold #fde047"
    if any(k in low for k in ("task", "agent", "team", "worktree", "askuser", "ask_user")):
        return "#ec4899", "bold #f9a8d4"
    if low.startswith("mcp") or any(k in low for k in ("web", "browser", "fetch", "http", "url")):
        return "#14b8a6", "bold #5eead4"
    if any(k in low for k in ("read", "glob", "grep", "search", "find", "list", "ls", "symbol", "view", "stat", "diff", "git")):
        return "#38bdf8", "bold #7dd3fc"
    return "#34d399", "bold #67e8f9"


def tool_head(console: Console, name: str, agent: str, summary: str, dot_style: str | None = None) -> Text:
    kind_dot, name_style = tool_style(name)
    t = Text()
    t.append(glyph(console, "⏺") + " ", style=dot_style or kind_dot)
    t.append(("" if agent == "lead" else f"[{agent}] ") + name, style=name_style)
    if summary == UNPARSEABLE_ARGS_LABEL:
        t.append(f"({UNPARSEABLE_ARGS_LABEL})", style="red")
    else:
        t.append("(", style="dim")
        t.append(summary, style=current_theme().fg_secondary)
        t.append(")", style="dim")
    return t


def fmt_args(args: dict) -> str:
    if not args:
        return ""
    if len(args) == 1:
        val = next(iter(args.values()))
        s = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
    else:
        s = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in args.items())
    s = s.replace("\n", "\\n")
    limit = int_constant("ARG_PREVIEW_CHARS")
    return s if len(s) <= limit else s[: limit - 1] + "…"


_GREP_OUTPUT_MODES = ("content", "files_with_matches", "count")
_GLOB_TRUNC_RX = re.compile(r"^\.\.\. \((\d+) more; narrow the pattern\)$")
_GREP_TRUNC_RX = re.compile(r"^\.\.\. \((\d+) more matches; continue with offset=\d+\)$")
_GREP_CONTENT_MATCH_RX = re.compile(r"^(.+?):(\d+):")
_GREP_CONTEXT_RX = re.compile(r"^(.+?)-(\d+)-")
_GREP_COUNT_RX = re.compile(r"^(.+):(\d+)$")
_READ_IMAGE_RX = re.compile(r"^\[Image:\s*.+\((image/[^,]+),\s*\d+\s*bytes(?:,\s*(\d+x\d+))?")
_READ_DIR_PAST_RX = re.compile(r"^\(offset \d+ is past the end: the directory has (\d+) entries\)")
_READ_FILE_PAST_RX = re.compile(r"^\(offset \d+ is past the end: the file has (\d+) lines\)")
_READ_PAGING_RX = re.compile(r"^\.\.\. \((\d+) more lines; continue with offset=\d+(?:, limit=\d+)?\)$")
_READ_NUMBERED_RX = re.compile(r"^\s*\d+\t")


def _clip_arg(s: str) -> str:
    s = s.replace("\n", "\\n")
    limit = int_constant("ARG_PREVIEW_CHARS")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _pos_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, str):
        s = val.strip()
        if s.isascii() and s.isdigit():
            n = int(s)
            return n if n > 0 else None
    return None


def extract_tool_meta(name: str, args: dict[str, Any]) -> ToolMeta | None:
    if "_raw" in args:
        return None
    if name == "Grep":
        raw_mode = args.get("output_mode")
        if isinstance(raw_mode, str) and raw_mode.strip():
            mode = raw_mode.strip()
            if mode not in _GREP_OUTPUT_MODES:
                mode = ""
        else:
            mode = "files_with_matches" if args.get("files_only") else "content"
        return ToolMeta(output_mode=mode)
    if name == "Read":
        file_path = str(args.get("file_path") or "")
        offset = _pos_int(args.get("offset"))
        limit = _pos_int(args.get("limit"))
        return ToolMeta(file_path=file_path, offset=offset, limit=limit)
    return None


def _rel_if_inside(target: Path, base: Path) -> str | None:
    try:
        rel = target.relative_to(base)
        return "." if str(rel) == "." else rel.as_posix()
    except ValueError:
        pass
    if os.name == "nt":
        t_parts = target.parts
        b_parts = base.parts
        if (len(t_parts) >= len(b_parts)
                and tuple(p.casefold() for p in t_parts[:len(b_parts)]) == tuple(p.casefold() for p in b_parts)):
            tail = t_parts[len(b_parts):]
            return "." if not tail else "/".join(tail)
    return None


def shorten_path(raw: str, workdir: Path | None = None) -> str:
    if not raw or not raw.strip():
        return raw
    candidate = Path(raw)
    if not candidate.is_absolute():
        return raw
    try:
        target = candidate.resolve(strict=False)
    except OSError:
        target = Path(os.path.normpath(raw))
    if workdir is not None:
        try:
            base = Path(workdir).resolve(strict=False)
        except OSError:
            base = Path(os.path.normpath(str(workdir)))
        rel = _rel_if_inside(target, base)
        if rel is not None:
            return rel
    try:
        home = Path.home().resolve(strict=False)
    except (RuntimeError, OSError):
        home = None
    if home is not None:
        rel = _rel_if_inside(target, home)
        if rel is not None:
            return "~" if rel == "." else f"~/{rel}"
    return raw


_MODEL_QUANT_SUFFIX_RX = re.compile(
    r"(?:[-_.:](?:gguf|gptq|awq|exl2|fp16|fp8|bf16|f16|f32|int4|int8|"
    r"iq\d(?:_[a-z0-9]+)*|q\d(?:_[a-z0-9]+)*|mxfp\d))$",
    re.IGNORECASE,
)


def short_model_label(model: str) -> str:
    s = model.strip()
    if not s:
        return ""
    if len(s) > 28 and "/" in s:
        s = s.rsplit("/", 1)[-1]
    while True:
        stripped = _MODEL_QUANT_SUFFIX_RX.sub("", s)
        if not stripped or stripped == s:
            break
        s = stripped
    if len(s) > 28:
        return s[:27] + "…"
    return s


def fmt_tool_args(name: str, args: dict[str, Any], *, workdir: Path | None = None) -> str:
    if "_raw" in args:
        return UNPARSEABLE_ARGS_LABEL
    if name == "AskUser":
        return call_headers(args) or fmt_args(args)
    if name == "Glob":
        pattern = str(args.get("pattern") or "").strip()
        raw_path = str(args.get("path") or "").strip()
        path = shorten_path(raw_path, workdir) if raw_path else ""
        if not pattern:
            return fmt_args(args)
        return _clip_arg(f"{pattern} in {path}" if path and path != "." else pattern)
    if name == "Grep":
        pattern = str(args.get("pattern") or "")
        raw_path = str(args.get("path") or "").strip()
        path = shorten_path(raw_path, workdir) if raw_path else ""
        file_glob = str(args.get("glob") or "").strip()
        if not pattern:
            return fmt_args(args)
        result = pattern
        if path and path != ".":
            result += f" in {path}"
        if file_glob:
            result += f" ({file_glob})"
        return _clip_arg(result)
    if name == "Read":
        raw_path = str(args.get("file_path") or "").strip()
        if not raw_path:
            return fmt_args(args)
        file_path = shorten_path(raw_path, workdir)
        offset = _pos_int(args.get("offset"))
        limit = _pos_int(args.get("limit"))
        if offset is not None and limit is not None:
            suffix = f":{offset}-{offset + limit - 1}"
        elif offset is not None:
            suffix = f":{offset}+"
        elif limit is not None:
            suffix = f":1-{limit}"
        else:
            suffix = ""
        return _clip_arg(file_path + suffix)
    if name in ("Write", "Edit"):
        raw_path = str(args.get("file_path") or "").strip()
        if raw_path:
            return _clip_arg(shorten_path(raw_path, workdir))
    return fmt_args(args)


def _summarize_glob(content: str, _meta: ToolMeta | None) -> str | None:
    lines = [ln for ln in content.strip().splitlines() if ln.strip()]
    if not lines or lines[0] == "(no matches)":
        return "無符合檔案"
    if lines[0].startswith("(no matches;"):
        return "無符合檔案（目標位於忽略目錄）"
    if _GLOB_TRUNC_RX.match(lines[-1]):
        shown = len(lines) - 1
        return f"找到 {shown}+ 個檔案" if shown > 0 else "無符合檔案"
    return f"找到 {len(lines)} 個檔案"


def _summarize_grep(content: str, meta: ToolMeta | None) -> str | None:
    raw_lines = content.strip().splitlines()
    if not raw_lines or raw_lines[0] == "(no matches)":
        return "無符合結果"
    if raw_lines[0].startswith("(no more matches:"):
        return "無更多符合結果"
    truncated = _GREP_TRUNC_RX.match(raw_lines[-1]) is not None
    body = raw_lines[:-1] if truncated else raw_lines
    if meta is not None and meta.output_mode in _GREP_OUTPUT_MODES:
        mode = meta.output_mode
    else:
        non_sep = [ln for ln in body if ln != "--"]
        if (non_sep and all(_GREP_COUNT_RX.match(ln) for ln in non_sep)
                and not any(_GREP_CONTENT_MATCH_RX.match(ln) for ln in non_sep)):
            mode = "count"
        elif (any(_GREP_CONTENT_MATCH_RX.match(ln) for ln in non_sep)
              or ((truncated or any(ln == "--" for ln in body))
                  and any(_GREP_CONTEXT_RX.match(ln) for ln in non_sep))):
            mode = "content"
        else:
            mode = "files_with_matches"
    if mode == "files_with_matches":
        count = sum(1 for ln in body if ln.strip())
        if count == 0:
            return "無符合結果"
        return f"找到 {count}+ 個符合檔案" if truncated else f"找到 {count} 個符合檔案"
    if mode == "count":
        files = 0
        total = 0
        for ln in body:
            if m := _GREP_COUNT_RX.match(ln):
                files += 1
                total += int(m.group(2))
        if files == 0:
            return "無符合結果"
        return f"{files}+ 個檔案共 {total}+ 處符合" if truncated else f"{files} 個檔案共 {total} 處符合"
    matched_files: set[str] = set()
    context_files: set[str] = set()
    match_count = 0
    for ln in body:
        if ln == "--":
            continue
        if m := _GREP_CONTENT_MATCH_RX.match(ln):
            matched_files.add(m.group(1))
            match_count += 1
        elif m := _GREP_CONTEXT_RX.match(ln):
            context_files.add(m.group(1))
    if match_count > 0:
        return (f"在 {len(matched_files)} 個檔案找到 {match_count}+ 處符合" if truncated
                else f"在 {len(matched_files)} 個檔案找到 {match_count} 處符合")
    if context_files:
        return f"顯示 {len(context_files)} 個檔案的上下文" + ("（另有更多符合）" if truncated else "")
    return "無符合結果"


def _summarize_read(content: str, _meta: ToolMeta | None) -> str | None:
    if not content.strip():
        return "空檔案"
    lines = content.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    first = lines[0].strip() if lines else ""
    if not lines or first == "(empty file)":
        return "空檔案"
    if first == "(empty directory)":
        return "空目錄"
    if first.startswith("[Image:"):
        if m := _READ_IMAGE_RX.match(first):
            media = m.group(1).strip()
            dims = m.group(2)
            if dims:
                return f"讀取圖片（{media}，{dims}）"
            if media:
                return f"讀取圖片（{media}）"
        return "讀取圖片"
    if first.startswith("[already in context:"):
        return "已在上下文中（未重讀）"
    if first.startswith("[loop breaker:"):
        return "重複讀取保護（僅顯示節錄）"
    if m := _READ_DIR_PAST_RX.match(first):
        return f"超出目錄範圍（共 {m.group(1)} 個項目）"
    if m := _READ_FILE_PAST_RX.match(first):
        return f"超出檔案範圍（共 {m.group(1)} 行）"
    body = list(lines)
    rest = 0
    if body and (m := _READ_PAGING_RX.match(body[-1])):
        rest = int(m.group(1))
        body.pop()
    while body and (body[-1].startswith("(decoded as ") or body[-1].startswith("(text extracted from ")):
        body.pop()
    if body and _READ_NUMBERED_RX.match(body[0]):
        n = sum(1 for ln in body if _READ_NUMBERED_RX.match(ln))
        return f"讀取 {n} 行（另 {rest} 行）" if rest > 0 else f"讀取 {n} 行"
    n = sum(1 for ln in body if ln.strip())
    if n == 0:
        return "空目錄"
    return f"列出 {n} 個項目（另 {rest} 個）" if rest > 0 else f"列出 {n} 個項目"


_SUMMARY_BUILDERS: dict[str, Callable[[str, ToolMeta | None], str | None]] = {
    "Glob": _summarize_glob,
    "Grep": _summarize_grep,
    "Read": _summarize_read,
}


def semantic_summary_for(name: str, content: str, *, is_error: bool = False,
                         meta: ToolMeta | None = None) -> str | None:
    if is_error or content.lstrip().startswith("Error:"):
        return None
    builder = _SUMMARY_BUILDERS.get(name)
    if builder is None:
        return None
    return builder(content, meta)


def semantic_summary(card: ToolCard) -> str | None:
    if card.state != "success":
        return None
    return semantic_summary_for(card.name, card.content, is_error=False, meta=card.meta)


def render_approval_preview(console: Console, req: ev.PermissionRequest, workdir: Path | None = None) -> None:
    """在權限確認選項之前，輸出可審視的變更影響預覽（Edit/Write 彩色 diff、Bash 完整指令、memory 完整鍵值）。"""
    who = "" if req.agent == "lead" else f"[{req.agent}] "
    if req.source == "memory":
        console.print(Text(f"  {who}{req.tool}", style="yellow"), soft_wrap=True)
        for key, val in req.args.items():
            rendered = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
            console.print(Text(f"    {key}: {rendered}", style="yellow"), soft_wrap=True)
        return
    if req.tool in ("Edit", "Write") and workdir is not None:
        from ..tools.files import preview_file_change

        preview = preview_file_change(req.tool, req.args, workdir)
        if preview is not None:
            diff_text, omitted = preview
            file_path = str(req.args.get("file_path") or "")
            console.print(Text(f"  {who}{req.tool}({file_path})", style="yellow"), soft_wrap=True)
            for ln in diff_text.splitlines():
                console.print(Text(f"    {ln}", style=diff_line_style(ln)), soft_wrap=True)
            if omitted > 0:
                console.print(Text(f"  {glyph(console, '…')} 另 {omitted} 行", style="dim"), soft_wrap=True)
            return
    if req.tool == "Bash":
        console.print(Text(f"  {who}Bash", style="yellow"), soft_wrap=True)
        cmd = req.args.get("command")
        if isinstance(cmd, str) and cmd:
            for ln in cmd.splitlines():
                console.print(Text(f"    {ln}", style="bold"), soft_wrap=True)
        elif req.args:
            console.print(Text(f"    {fmt_args(req.args)}", style="yellow"), soft_wrap=True)
        raw_cwd = req.args.get("cwd")
        cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else (str(workdir) if workdir is not None else "")
        if cwd:
            console.print(Text(f"    cwd: {cwd}", style="dim"), soft_wrap=True)
        return
    console.print(Text(f"  {who}{req.tool}({fmt_args(req.args)})", style="yellow"), soft_wrap=True)


def classify_result(e: ev.ToolResult) -> tuple[str, bool]:
    content = e.content
    if e.name == "AskUser" and (summary := result_summary(e.content)):
        content = summary
    lines = content.strip().splitlines() or ["(no output)"]
    is_diff = (not e.is_error and any(ln.startswith("+++ ") for ln in lines[:4])
               and any(ln.startswith("@@") for ln in lines))
    return content, is_diff


def output_lines(content: str, is_diff: bool) -> list[str]:
    lines = content.strip().splitlines() or ["(no output)"]
    return strip_diff_headers(lines) if is_diff else lines


def result_rows(console: Console, lines: list[str], *, is_diff: bool, is_error: bool, limit: int,
                chars: int, left_out: str = "另 {n} 行",
                hint: str = "") -> tuple[list[tuple[str, str]], tuple[str, str] | None]:
    mark = safe(console, "✗ ") if is_error else ""
    rows = []
    for i, ln in enumerate(lines[:limit]):
        pre = f"  {glyph(console, '⎿')} " if i == 0 else "    "
        style = "red" if is_error else (diff_line_style(ln) if is_diff and i else "dim")
        rows.append((pre + mark + ln, style))
    more = None
    if len(lines) > limit:
        more = (f"    {glyph(console, '…')} {left_out.format(n=len(lines) - limit)}（共 {fmt_n(chars)} 字）{hint}", "dim")
    return rows, more


def is_cut(card: ToolCard, preview_lines: int | None = None, diff_lines: int | None = None) -> bool:
    preview_lines = int_constant("RESULT_PREVIEW_LINES") if preview_lines is None else preview_lines
    diff_lines = int_constant("DIFF_PREVIEW_LINES") if diff_lines is None else diff_lines
    if card.state not in ("success", "error"):
        return False
    if card.state == "success" and semantic_summary(card) is not None:
        return True
    return len(output_lines(card.content, card.is_diff)) > (diff_lines if card.is_diff else preview_lines)


CARD_STATE_STYLE = {"running": "yellow", "success": "green", "error": "red", "canceled": "dim"}
THINKING_STYLE = "#94a3b8 italic"


def _spill_output(content: str) -> str:
    """把超過展開行數上限的工具輸出寫入私密暫存檔（0600），失敗時回傳空字串。"""
    try:
        folder = Path(tempfile.gettempdir())
        for _ in range(10):
            path = folder / f"penna-out-{secrets.token_hex(8)}.txt"
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), PRIVATE_TEMP_MODE)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8", errors="replace", newline="") as f:
                        f.write(content)
                except BaseException:
                    path.unlink(missing_ok=True)
                    raise
                return str(path)
            except FileExistsError:
                continue
    except OSError:
        return ""
    return ""


def _coalesced_card_text(console: Console, card: ToolCard, expanded: bool, *, preview_lines: int | None,
                         diff_lines: int | None) -> Text:
    subs = card.coalesced
    _, name_style = tool_style(card.name)
    t = Text()
    t.append(glyph(console, "⏺") + " ", style=CARD_STATE_STYLE[card.state])
    who = "" if card.agent == "lead" else f"[{card.agent}] "
    t.append(f"{who}{card.name} {len(subs)} files", style=name_style)
    if card.state in ("success", "error") and card.duration_s and card.duration_s > 0:
        t.append(f" ({fmt_s(card.duration_s)})", style="dim")

    if not expanded:
        paths = [s.args_summary or (s.meta.file_path if s.meta else "") for s in subs]
        paths = [p for p in paths if p]
        preview = ", ".join(paths[:3]) + (f" +{len(paths) - 3}" if len(paths) > 3 else "")
        running_n = sum(1 for s in subs if s.state == "running")
        error_n = sum(1 for s in subs if s.state == "error")
        lead = f"  {glyph(console, '⎿')} "
        if running_n > 0:
            detail = f"{preview} · 執行中 {running_n}/{len(subs)}" if preview else f"執行中 {running_n}/{len(subs)}"
            style = "dim"
        elif error_n > 0:
            detail = f"{safe(console, '✗ ')}{error_n} 個失敗" + (f" · {preview}" if preview else "")
            style = "red"
        elif card.state == "canceled":
            detail = f"已中斷 · {preview}" if preview else "已中斷"
            style = "dim"
        else:
            detail = preview or f"已讀取 {len(subs)} 個檔案"
            style = "dim"
        t.append("\n")
        t.append(f"{lead}{detail}（Ctrl+O 展開）", style=style)
        return t

    budget = max(20, int_constant("CARD_EXPANDED_LINES"))
    sub_lines: list[Text] = []
    omitted = 0
    for sub in subs:
        rendered = card_text(console, sub, True, preview_lines=preview_lines, diff_lines=diff_lines).split("\n")
        for ln in rendered:
            if len(sub_lines) < budget:
                sub_lines.append(Text("  ") + ln)
            else:
                omitted += 1
    for ln in sub_lines:
        t.append("\n")
        t.append_text(ln)
    if omitted > 0:
        t.append(f"\n  {glyph(console, '…')} 另 {omitted} 行未顯示（共 {len(subs)} 個檔案）", style="dim")
    t.append("\n  （Ctrl+O 收合）", style="dim")
    return t


def card_text(console: Console, card: ToolCard, expanded: bool, *, preview_lines: int | None = None,
              diff_lines: int | None = None) -> Text:
    preview_lines = int_constant("RESULT_PREVIEW_LINES") if preview_lines is None else preview_lines
    diff_lines = int_constant("DIFF_PREVIEW_LINES") if diff_lines is None else diff_lines
    if len(card.coalesced) >= 2:
        return _coalesced_card_text(console, card, expanded, preview_lines=preview_lines, diff_lines=diff_lines)
    t = tool_head(console, card.name, card.agent, card.args_summary, CARD_STATE_STYLE[card.state])
    if card.state in ("success", "error") and card.duration_s and card.duration_s > 0:
        t.append(f" ({fmt_s(card.duration_s)})", style="dim")
    body: list[tuple[str, str]] = []
    if card.state == "running":
        body.append((f"  {glyph(console, '⎿')} 執行中{glyph(console, '…')}" + (f" {card.progress}" if card.progress else ""),
                     "dim"))
    elif card.state == "canceled":
        body.append((f"  {glyph(console, '⎿')} 已中斷", "dim"))
    else:
        lines = output_lines(card.content, card.is_diff)
        summary = semantic_summary(card)
        cut = summary is not None or len(lines) > (diff_lines if card.is_diff else preview_lines)
        error = card.state == "error"
        if expanded and cut:
            cap = int_constant("CARD_EXPANDED_LINES")
            hint = "（Ctrl+O 收合）"
            if len(lines) > cap and card.spill_path:
                hint = f"（Ctrl+O 收合）· 完整輸出已存至 {card.spill_path}（/pager 檢視）"
            body, more = result_rows(console, lines, is_diff=card.is_diff, is_error=error, limit=cap,
                                     chars=len(card.content), left_out="另 {n} 行未顯示", hint=hint)
            more = more or (f"    {glyph(console, '…')} 已全部展開（共 {fmt_n(len(card.content))} 字）（Ctrl+O 收合）", "dim")
        elif summary is not None:
            body = [(f"  {glyph(console, '⎿')} {summary}（Ctrl+O 展開）", "dim")]
            more = None
        else:
            body, more = result_rows(console, lines, is_diff=card.is_diff, is_error=error, chars=len(card.content),
                                     limit=diff_lines if card.is_diff else preview_lines, hint="（Ctrl+O 展開）")
        if more is not None:
            body.append(more)
    for text, style in body:
        t.append("\n")
        t.append(text, style=style)
    return t


def thinking_text(console: Console, card: ThinkingCard, expanded: bool, *, mode: str = "collapsed") -> Text:
    if mode == "hidden":
        return Text("")

    def head(label: str) -> Text:
        t = Text()
        t.append(glyph(console, "❖"), style=current_theme().thinking_star)
        t.append(f" {label}", style=THINKING_STYLE)
        return t

    dur = f" ({fmt_s(card.duration_s)})" if card.duration_s and card.duration_s >= 0.05 else ""

    if not card.done:
        if card.omitted and card.chars == 0:
            return head(f"思考中{glyph(console, '…')}{dur}")
        return head(f"思考中{glyph(console, '…')} {card.chars} 字{dur}")

    if card.omitted or not card.text.strip():
        return head(f"思考完成{dur}")

    if expanded or mode == "full":
        hint = "（Ctrl+O 收合）" if expanded and mode != "full" else ""
        t = head(f"思考 {card.chars} 字{dur}{hint}")
        lines = card.text.strip().splitlines()
        cap = int_constant("CARD_EXPANDED_LINES")
        for ln in lines[:cap]:
            t.append("\n  " + ln, style=THINKING_STYLE)
        if len(lines) > cap:
            t.append(f"\n  {glyph(console, '…')} 另 {len(lines) - cap} 行未顯示", style=THINKING_STYLE)
        return t

    if mode == "summary":
        t = head(f"思考 {card.chars} 字{dur}（Ctrl+O 展開）")
        raw_lines = [ln.strip() for ln in card.text.strip().splitlines() if ln.strip()]
        ell = glyph(console, "…")
        excerpt = raw_lines[:2]
        for i, ln in enumerate(excerpt):
            clipped = ln if len(ln) <= 160 else ln[:159] + ell
            if i == len(excerpt) - 1 and len(raw_lines) > 2 and not clipped.endswith(ell):
                clipped += ell
            t.append("\n  " + clipped, style=THINKING_STYLE)
        return t

    return head(f"思考 {card.chars} 字{dur}（Ctrl+O 展開）")


AGENT_DOT_STYLE = {"running": "yellow", "done": "green", "failed": "red", "stopped": "yellow"}


def agent_status_text(card: AgentCard) -> str:
    """區塊第二行（⎿ 之後）：執行中是目前活動；背景是管理提示；結束是「完成（12 次工具 · 34.5k tokens · 1m 3s）」。"""
    if card.status == "running":
        if card.background:
            act = card.activity or "思考中"
            base = f"背景執行中 · {act}（{ACTIVITY_VIEWER_LABEL} 管理 · Ctrl+O 展開）"
        else:
            base = card.activity or "思考中"
    else:
        label = card.label or {"done": "完成", "failed": "失敗", "stopped": "已停止"}[card.status]
        base = f"{label}（{card.summary}）" if card.summary else label
    return f"{base} · {card.compaction_note}" if card.compaction_note else base


def agent_text(console: Console, card: AgentCard, expanded: bool, *, log: list[str] | None = None,
               preview_lines: int | None = None, diff_lines: int | None = None) -> Text:
    """● <name>(<描述>) <model> ＋ ⎿ <狀態>。收合時子 agent 的工具卡不印；展開時縮排列在下面並限制總行數上限。"""
    t = Text()
    t.append(glyph(console, "●") + " ", style=AGENT_DOT_STYLE[card.status])
    t.append(card.title or card.name, style="bold")
    if card.description:
        t.append("(", style="dim")
        t.append(card.description, style=current_theme().fg_secondary)
        t.append(")", style="dim")
    if card.model:
        model_label = card.model if expanded else safe(console, short_model_label(card.model))
        t.append(" " + model_label, style="dim")
    t.append(f"\n  {glyph(console, '⎿')} ", style="dim")
    t.append(agent_status_text(card), style="" if card.status == "running" else "dim")
    if card.meta_note:
        t.append(f"\n  {glyph(console, '⚠')} {card.meta_note}", style="dim yellow")
    if not expanded:
        return t

    total_budget = max(20, int_constant("CARD_EXPANDED_LINES"))
    result_lines = card.result.strip().splitlines() if card.result.strip() else []
    has_children = bool(card.children) or bool(log)
    if result_lines and has_children:
        result_budget = min(len(result_lines), max(10, total_budget // 2))
        child_budget = max(10, total_budget - result_budget)
    elif result_lines:
        result_budget = total_budget
        child_budget = 0
    else:
        result_budget = 0
        child_budget = total_budget

    out_lines: list[Text] = []
    if card.children:
        child_lines: list[Text] = []
        omitted_children = 0
        for idx, k in enumerate(card.children):
            rendered = card_text(console, k, True, preview_lines=preview_lines, diff_lines=diff_lines).split("\n")
            for ln in rendered:
                if len(child_lines) < child_budget:
                    child_lines.append(Text("    ") + ln)
                else:
                    omitted_children += 1
        out_lines.extend(child_lines)
        if omitted_children > 0:
            out_lines.append(
                Text(
                    f"    {glyph(console, '…')} 另 {omitted_children} 行子工具輸出未顯示（共 {len(card.children)} 個工具呼叫）",
                    style="dim",
                )
            )
    elif log:
        shown_log = log[:child_budget]
        out_lines.extend(Text("    " + ln, style="dim") for ln in shown_log)
        if len(log) > child_budget:
            out_lines.append(Text(f"    {glyph(console, '…')} 另 {len(log) - child_budget} 行紀錄未顯示", style="dim"))

    if result_lines:
        for i, ln in enumerate(result_lines[:result_budget]):
            prefix = "    ■ " if i == 0 else "      "
            out_lines.append(Text(prefix + ln, style="dim"))
        if len(result_lines) > result_budget:
            spill_hint = f" · 完整輸出已存至 {card.spill_path}（/pager 檢視）" if card.spill_path else ""
            out_lines.append(
                Text(
                    f"    {glyph(console, '…')} 另 {len(result_lines) - result_budget} 行報告未顯示（共 {fmt_n(len(card.result))} 字）{spill_hint}",
                    style="dim",
                )
            )

    if not out_lines:
        out_lines = [Text("    （還沒有工具呼叫）", style="dim")]
    for ln in out_lines:
        t.append("\n")
        t.append_text(ln)
    t.append("\n    （Ctrl+O 收合）", style="dim")
    return t


def is_collapsible(card: Card, preview_lines: int | None = None, diff_lines: int | None = None) -> bool:
    if isinstance(card, AgentCard):
        return True
    if isinstance(card, ThinkingCard):
        return card.done and bool(card.text.strip()) and not card.omitted
    if len(card.coalesced) >= 2:
        return True
    return is_cut(card, preview_lines, diff_lines)


class JsonOutput:
    def __init__(self, stream: bool, session_id: str, write: Callable[[str], Any] | None = None):
        self.stream, self.session_id = stream, session_id
        self.write = write or (lambda line: print(line, flush=True))
        self._last_error: str = ""

    def _emit(self, data: dict) -> None:
        self.write(json.dumps(data, ensure_ascii=False, default=str))

    def handle(self, e: ev.Event) -> None:
        if self.stream:
            self._emit(e.to_dict())
            return
        if isinstance(e, ev.Error):
            if e.message:
                self._last_error = e.message
        elif isinstance(e, ev.Done):
            ok = e.stop_reason == "end_turn"
            payload: dict[str, Any] = {
                "type": "result",
                "ok": ok,
                "result": e.final_text,
                "stop_reason": e.stop_reason,
                "turns": e.turns,
                "usage": e.usage,
                "duration_s": e.duration_s,
                "session_id": self.session_id,
            }
            if not ok:
                term_msg = getattr(e.terminal, "message", "") or getattr(e.terminal, "reason", "")
                err_msg = str(term_msg or self._last_error or STOP_LABELS.get(e.stop_reason, e.stop_reason) or "error")
                payload["error"] = err_msg
            self._emit(payload)

    def emit_error(self, message: str, *, stop_reason: str = "error") -> None:
        if self.stream:
            self._emit({"type": "error", "message": message, "stop_reason": stop_reason,
                        "session_id": self.session_id})
        else:
            self._emit({"type": "result", "ok": False, "error": message, "result": "",
                        "stop_reason": stop_reason, "turns": 0, "usage": {},
                        "duration_s": 0.0, "session_id": self.session_id})

    def end_stream(self) -> None:
        pass

    def begin_request(self) -> None:
        self._last_error = ""

    def end_request(self) -> None:
        pass


STOP_LABELS = {"end_turn": "完成", "interrupted": "已中斷", "max_turns": "達輪數上限",
               "token_budget": "達 token 預算",
               "hook_stop": "hook 要求停止", "stop_blocked": "on_stop hook 不放行", "error": "出錯"}


def format_model_retry(e: ev.ModelRetry) -> str:
    attempt_part = f"第 {e.attempt}/{e.max_attempts} 次" if e.max_attempts else f"第 {e.attempt} 次"
    parts = [f"重試連線（{attempt_part}）"]
    if e.delay_s > 0:
        delay = f"{e.delay_s:.1f}s" if e.delay_s < 10 else f"{e.delay_s:.0f}s"
        parts.append(f"等待 {delay}")
    if e.node:
        parts.append(f"節點 {e.node}")
    if e.reason:
        reason = " ".join(e.reason.split())
        if len(reason) > 48:
            reason = reason[:47] + "…"
        parts.append(reason)
    return " · ".join(parts)


def _doing(state: AppState, label: str, now: float, *, retry_until: float | None = None) -> AppState:
    """now 來自 Renderer._clock()：和 request_started、RunningTool.started 用同一個時鐘。"""
    if (state.activity is not None and state.activity.label == label
            and state.activity.retry_until == retry_until):
        return state
    started = state.request_started if state.request_started is not None else now
    return replace(state, activity=Activity(label, retry_until=retry_until), request_started=started)


class Renderer:
    def __init__(self, console: Console | None = None, *,
                 window: int | Callable[[], int] = 0, context_fn=None,
                 thresholds_fn: Callable[[], tuple[int, int] | None] | None = None,
                 status_fn: Callable[[], Text | None] | None = None,
                 on_event: Callable[[ev.Event], None] | None = None,
                 ui_store: AppStateStore | None = None,
                 result_preview_lines: int | None = None,
                 diff_preview_lines: int | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 workdir: Path | None = None,
                 show_turn_telemetry: bool = False,
                 thinking_display: str = "collapsed",
                 coalesce_consecutive_reads: bool = True):
        self.console = console or Console(highlight=False)
        self.answer_console: Console | None = None      # 有值：模型的回覆文字寫到這裡（-p 的 stdout），其餘照常寫 console
        self.thresholds_fn = thresholds_fn
        self._result_preview_lines = result_preview_lines
        self._diff_preview_lines = diff_preview_lines
        self._window = window
        self.context_fn = context_fn
        self.status_fn = status_fn
        self.workdir = Path(workdir) if workdir is not None else None
        self.show_turn_telemetry = bool(show_turn_telemetry)
        self.thinking_display = thinking_display
        self.coalesce_consecutive_reads = bool(coalesce_consecutive_reads)
        self.draw_status_elsewhere: Callable[[Text], bool] | None = None
        self.on_status_stale: Callable[[], None] | None = None     # 全螢幕：狀態列快取作廢、馬上重算
        self.card_sink: Callable[[str, Text], None] | None = None
        self._card_seq = 0
        self._card_id_by_call_id: dict[str, str] = {}
        self._last_read_card_id: str | None = None
        self._read_call_sub_id: dict[str, tuple[str, str]] = {}
        self._agent_name_by_call_id: dict[str, str] = {}
        self._inline_meta_by_call_id: dict[str, ToolMeta] = {}
        self._agent_cards: dict[str, str] = {}          # 子 agent 名稱 → 它的區塊卡片 id
        self._child_calls: dict[str, tuple[str, str]] = {}   # 子 agent 的 tool call id → (子 agent 名稱, 子卡片 id)
        self.agent_log_fn: Callable[[str], list[str]] | None = None   # 登記表的逐字稿：背景 agent 沒有轉送工具卡時展開用
        self.on_event = on_event
        self.ui_store = ui_store if ui_store is not None else AppStateStore()
        self._kind: str | None = None
        self._mid_line = False
        self._on_status_line = False
        self._thinking_chars = 0
        self._thinking_parts: list[str] = []
        self._thinking_id: str | None = None
        self._thinking_put_at = 0.0
        self._thinking_started_at: float | None = None
        self._thinking_omitted = False
        self._clock = clock
        self.last_spill: tuple[str, str] | None = None

    @property
    def result_preview_lines(self) -> int:
        return int_constant("RESULT_PREVIEW_LINES") if self._result_preview_lines is None else self._result_preview_lines

    @property
    def diff_preview_lines(self) -> int:
        return int_constant("DIFF_PREVIEW_LINES") if self._diff_preview_lines is None else self._diff_preview_lines

    @property
    def window(self) -> int:
        w = self._window
        return int((w() if callable(w) else w) or 0)

    @window.setter
    def window(self, value: int | Callable[[], int]) -> None:
        self._window = value

    def print_status(self, *, inline: bool = True) -> None:
        if self.status_fn is None:
            return
        bar = self.status_fn()
        if bar is None:
            return
        if self.draw_status_elsewhere is not None and self.draw_status_elsewhere(bar):
            return
        if self._mid_line:
            self.console.print()
            self._mid_line = False
        if inline and self.console.is_terminal:
            self.console.file.write("\x1b[2K\r")
            self.console.print(bar, end="")
            self._on_status_line = True
        else:
            if self._on_status_line:
                if self.console.is_terminal:
                    self.console.file.write("\x1b[2K\r")
                self._on_status_line = False
            self.console.print(bar)

    def _done_summary(self, e: ev.Done) -> None:
        u = e.usage or {}
        t = current_theme()
        line = Text()
        dash = self._g("─")
        for col in t.brand_colors:
            line.append(dash, style=col)
        line.append(dash, style=t.brand_colors[-1])
        line.append(" ")
        label = STOP_LABELS.get(e.stop_reason, e.stop_reason)
        label_style = {
            "end_turn": "bold #34d399",
            "interrupted": "bold #fbbf24",
            "error": "bold #f43f5e",
        }.get(e.stop_reason, "bold #fde047")
        line.append(label, style=label_style)
        line.append(" · ", style="dim")
        line.append(f"{e.turns} 輪", style="#a5b4fc")
        if u.get("prompt_tokens") or u.get("completion_tokens"):
            line.append(" · ", style="dim")
            line.append(fmt_k(u.get("prompt_tokens", 0)), style="#7dd3fc")
            line.append(" in / ", style="dim")
            line.append(fmt_k(u.get("completion_tokens", 0)), style="#c084fc")
            line.append(" out", style="dim")
        dur = fmt_s(e.duration_s)
        if dur:
            line.append(" · ", style="dim")
            line.append(dur, style="#94a3b8")
        if e.stop_reason not in ("end_turn", "interrupted"):
            line.append(f" · {e.stop_reason}", style="#fbbf24")
        cur = 0
        if self.context_fn:
            try:
                cur = self.context_fn() or 0
            except (RuntimeError, ValueError, TypeError, OSError):
                cur = 0
        window = self.window
        if cur and window:
            line.append(" · ", style="dim")
            line.append("上下文 ", style="dim")
            line.append(f"{fmt_k(cur)}/{fmt_k(window)} ", style="#94a3b8")
            clear_at, summarize_at = (self.thresholds_fn() if self.thresholds_fn else None) or (0, 0)
            line.append_text(usage_bar(self.console, cur, window, width=16,
                                       style=context_level(cur, window, clear_at, summarize_at)))
        self.console.print(line, soft_wrap=True)

    def _w(self, text: str, style: str = "") -> None:
        if self._on_status_line:
            if self.console.is_terminal:
                self.console.file.write("\x1b[2K\r")
            self._on_status_line = False
        target = self.answer_console or self.console
        if (not style and not target.record
                and (not getattr(target, "legacy_windows", False) or "\x1b" not in text)
                and not getattr(target, "_buffer_index", 0) and not getattr(target, "quiet", False)):
            if text:
                target.file.write(text)
                target.file.flush()
        else:
            target.print(Text(text, style=style), end="", soft_wrap=True)
        if text:
            self._mid_line = not text.endswith("\n")

    def _line(self, text: str, style: str = "") -> None:
        self._last_read_card_id = None
        self.end_stream()
        self.console.print(Text(safe(self.console, text), style=style), soft_wrap=True)

    def note(self, text: str, style: str = "dim") -> None:
        self._line(text, style)

    def _g(self, ch: str) -> str:
        return glyph(self.console, ch)

    def _show_card(self, card: Card) -> None:
        expanded = self.ui_store.get().expand_all
        if isinstance(card, ThinkingCard):
            text = thinking_text(self.console, card, expanded, mode=self.thinking_display)
        elif isinstance(card, AgentCard):
            log = self.agent_log_fn(card.name) if expanded and self.agent_log_fn is not None else None
            text = agent_text(self.console, card, expanded, log=log, preview_lines=self.result_preview_lines,
                              diff_lines=self.diff_preview_lines)
        else:
            text = card_text(self.console, card, expanded, preview_lines=self.result_preview_lines,
                             diff_lines=self.diff_preview_lines)
        self.card_sink(card.id, text)

    def _set_card(self, card: Card) -> None:
        self.ui_store.update(put_card(card))
        self._show_card(card)

    def _tool_card_by_id(self, card_id: str) -> ToolCard | None:
        card = next((c for c in reversed(self.ui_store.get().cards) if c.id == card_id), None)
        return card if isinstance(card, ToolCard) else None

    @staticmethod
    def _coalesced_group_card(group: ToolCard, subs: tuple[ToolCard, ...]) -> ToolCard:
        if any(s.state == "running" for s in subs):
            state: CardState = "running"
        elif any(s.state == "error" for s in subs):
            state = "error"
        elif all(s.state == "canceled" for s in subs):
            state = "canceled"
        else:
            state = "success"
        total_dur = sum((s.duration_s or 0.0) for s in subs if s.state in ("success", "error") and s.duration_s)
        duration_s = total_dur if state in ("success", "error") and total_dur > 0 else None
        return replace(group, state=state, duration_s=duration_s, coalesced=subs)

    def _coalesce_read_call(self, e: ev.ToolCall, summary: str, tool_meta: ToolMeta | None) -> bool:
        if not (self.card_sink is not None and self.coalesce_consecutive_reads
                and e.name == "Read" and e.agent == "lead"):
            return False
        prev = self._tool_card_by_id(self._last_read_card_id) if self._last_read_card_id else None
        if prev is None or prev.name != "Read" or prev.state == "canceled":
            return False
        self._card_seq += 1
        new_sub = ToolCard(f"tool{self._card_seq}", e.name, e.agent, summary, meta=tool_meta)
        if not prev.coalesced:
            prev_sub = replace(prev, id=f"{prev.id}:0", coalesced=())
            for call_id, mapped_id in list(self._card_id_by_call_id.items()):
                if mapped_id == prev.id:
                    self._card_id_by_call_id.pop(call_id, None)
                    self._read_call_sub_id[call_id] = (prev.id, prev_sub.id)
            subs = (prev_sub, new_sub)
        else:
            subs = (*prev.coalesced, new_sub)
        self._read_call_sub_id[e.id] = (prev.id, new_sub.id)
        self._set_card(self._coalesced_group_card(prev, subs))
        return True

    def _coalesced_read_result(self, e: ev.ToolResult, content: str, is_diff: bool, state: CardState) -> bool:
        found = self._read_call_sub_id.pop(e.tool_call_id, None)
        if found is None:
            return False
        group_id, sub_id = found
        group = self._tool_card_by_id(group_id)
        if group is None or not group.coalesced:
            return False
        updated_subs: list[ToolCard] = []
        matched = False
        for sub in group.coalesced:
            if sub.id == sub_id:
                matched = True
                title = f"{self._prefix(e.agent)}{e.name}" + (f"({sub.args_summary})" if sub.args_summary else "")
                spill_path = self._maybe_spill(title, content, is_diff)
                updated_subs.append(replace(
                    sub, state=state, content=content, is_diff=is_diff, progress="",
                    duration_s=e.duration_s, spill_path=spill_path,
                ))
            else:
                updated_subs.append(sub)
        if not matched:
            return False
        self._set_card(self._coalesced_group_card(group, tuple(updated_subs)))
        return True

    def _card_for(self, tool_call_id: str) -> ToolCard | None:
        card_id = self._card_id_by_call_id.get(tool_call_id)
        return self._tool_card_by_id(card_id) if card_id else None

    def _agent_card(self, name: str) -> AgentCard | None:
        card_id = self._agent_cards.get(name)
        card = next((c for c in reversed(self.ui_store.get().cards) if c.id == card_id), None) if card_id else None
        return card if isinstance(card, AgentCard) else None

    def _child_call(self, e: ev.ToolCall) -> bool:
        """卡片模式下，子 agent 的工具呼叫收進它的區塊，不另外印卡片。回傳有沒有處理。"""
        parent = self._agent_card(e.agent) if self.card_sink is not None and e.agent != "lead" else None
        if parent is None:
            return False
        summary = fmt_tool_args(e.name, e.args, workdir=self.workdir)
        meta = extract_tool_meta(e.name, e.args)
        self._card_seq += 1
        kid = ToolCard(f"tool{self._card_seq}", e.name, "lead", summary, meta=meta)   # 區塊標題已經是 agent 名，不再加 [name]
        self._child_calls[e.id] = (e.agent, kid.id)
        self._set_card(replace(parent, activity=f"執行 {e.name}", children=(*parent.children, kid)))
        return True

    def maybe_spill(self, title: str, content: str, is_diff: bool = False) -> str:
        if len(output_lines(content, is_diff)) <= int_constant("CARD_EXPANDED_LINES"):
            return ""
        path = _spill_output(content)
        if path:
            self.last_spill = (title, path)
        return path

    def _maybe_spill(self, title: str, content: str, is_diff: bool) -> str:
        return self.maybe_spill(title, content, is_diff)

    def _child_result(self, e: ev.ToolResult) -> bool:
        found = self._child_calls.pop(e.tool_call_id, None)
        parent = self._agent_card(found[0]) if found is not None else None
        if found is None or parent is None:
            return False
        content, is_diff = classify_result(e)
        spill_path = self._maybe_spill(f"[{found[0]}] {e.name}", content, is_diff)
        kids = tuple(replace(k, state="error" if e.is_error else "success", content=content, is_diff=is_diff,
                             progress="", duration_s=e.duration_s, spill_path=spill_path) if k.id == found[1] else k
                     for k in parent.children)
        self._set_card(replace(parent, children=kids))
        return True

    def reset_cards(self) -> None:
        """/clear 時清空所有卡片對照表與暫存串流狀態，避免殘留舊子代理或工具映射。"""
        self._agent_cards.clear()
        self._card_id_by_call_id.clear()
        self._last_read_card_id = None
        self._read_call_sub_id.clear()
        self._agent_name_by_call_id.clear()
        self._child_calls.clear()
        self._inline_meta_by_call_id.clear()
        self._kind = None
        self._thinking_chars = 0
        self._thinking_id = None
        self._thinking_parts = []
        self._thinking_started_at = None
        self._thinking_omitted = False

    @staticmethod
    def _extract_agent_meta_note(content: str) -> str:
        notes: list[str] = []
        for raw_ln in content.splitlines():
            ln = raw_ln.strip()
            if ln.startswith("[note:") and ln.endswith("]"):
                notes.append(ln[6:-1].strip())
            elif "worktree=" in ln and ln.startswith("[subagent "):
                idx = ln.find("worktree=")
                notes.append(ln[idx:].rstrip("]"))
            elif "worktree=" in ln and ln.startswith("Subagent moved to background"):
                idx = ln.find("worktree=")
                notes.append(ln[idx:].split(")", 1)[0])
        return " · ".join(n for n in notes if n)

    @staticmethod
    def _extract_agent_report_body(content: str) -> str:
        lines = content.splitlines()
        while lines and (lines[0].startswith("[subagent ") or lines[0].startswith("[note:")):
            lines.pop(0)
        while lines and lines[-1].startswith("[subagent ") and "finished:" in lines[-1]:
            lines.pop()
        return "\n".join(lines).strip()

    def _finish_agent_card(self, e: ev.SubagentFinished) -> None:
        card = self._agent_card(e.name)
        if card is None:
            return
        meta = []
        if e.tool_calls:
            meta.append(f"{e.tool_calls} 次工具")
        total = e.prompt_tokens + e.completion_tokens
        if total:
            meta.append(f"{fmt_tokens(total)} tokens")
        if e.duration_s:
            meta.append(fmt_clock(e.duration_s))
        if e.stopped_jobs:
            meta.append(f"停掉背景任務 {', '.join(e.stopped_jobs)}")
        ok = e.stop_reason == "end_turn"
        status = "done" if ok else "stopped" if e.stop_reason in ("interrupted", "killed") else "failed"
        label = STOP_LABELS.get(e.stop_reason, e.stop_reason) if not ok else "完成"
        result = card.result or e.result_preview
        spill_path = card.spill_path
        if result and not spill_path:
            spill_path = self._maybe_spill(card.title or card.name, result, False)
        self._set_card(replace(card, status=status, activity="", summary=" · ".join(meta), label=label,
                               result=result, spill_path=spill_path))

    def toggle_all_cards(self) -> bool:
        """Ctrl+O：全部可展開的卡片一起展開或收合；沒有可展開的卡片就什麼都不做。"""
        if self.card_sink is None:
            return False
        cards = [c for c in self.ui_store.get().cards
                 if is_collapsible(c, self.result_preview_lines, self.diff_preview_lines)]
        if not cards:
            return False
        self.ui_store.update(toggle_expand_all)
        for card in cards:
            self._show_card(card)
        return True

    def _cancel_running_cards(self) -> None:
        self._card_id_by_call_id.clear()
        self._last_read_card_id = None
        self._read_call_sub_id.clear()
        self._agent_name_by_call_id.clear()
        self._inline_meta_by_call_id.clear()
        if self.card_sink is None:
            return
        before = self.ui_store.get().cards
        self.ui_store.update(cancel_running)
        changed = {c.id for c in before} - {c.id for c in self.ui_store.get().cards if c in before}
        for card in self.ui_store.get().cards:
            if card.id in changed:
                self._show_card(card)

    def end_stream(self) -> None:
        was_thinking = self._kind == "thinking"
        chars = self._thinking_chars if was_thinking else 0
        omitted = self._thinking_omitted if was_thinking else False
        started_at = self._thinking_started_at if was_thinking else None
        card_id, parts = self._thinking_id, self._thinking_parts
        self._kind = None
        self._thinking_chars = 0
        self._thinking_id, self._thinking_parts = None, []
        self._thinking_started_at = None
        self._thinking_omitted = False
        if self._mid_line:
            (self.answer_console or self.console).print()
            self._mid_line = False
        if self._on_status_line:
            if self.console.is_terminal:
                self.console.file.write("\x1b[2K\r")
            self._on_status_line = False
        if was_thinking and self.thinking_display != "hidden" and (chars > 0 or omitted):
            elapsed = max(0.0, self._clock() - started_at) if started_at is not None else 0.0
            final_omitted = omitted and chars == 0
            card = ThinkingCard(card_id or "think", chars, "".join(parts), done=True,
                                duration_s=elapsed, omitted=final_omitted)
            if card_id is not None and self.card_sink is not None:
                self._set_card(card)
            else:
                rendered = thinking_text(self.console, card, expanded=False, mode=self.thinking_display)
                if rendered.plain:
                    self.console.print(rendered, soft_wrap=True)

    def begin_request(self) -> None:
        now = self._clock()
        self.ui_store.update(lambda s: _doing(replace(s, request_started=now), "處理中", now))

    def end_request(self) -> None:
        self.ui_store.update(idle)
        self._cancel_running_cards()

    def _prefix(self, agent: str) -> str:
        return "" if agent == "lead" else f"[{agent}] "

    def _status_stale(self) -> None:
        if self.on_status_stale is not None:
            self.on_status_stale()
        else:
            self.print_status(inline=True)

    def handle(self, e: ev.Event) -> None:
        if self.on_event is not None:
            self.on_event(e)
        if isinstance(e, ev.Usage):
            if self.console.is_terminal:
                self.print_status(inline=True)
            return
        if e.agent != "lead" and isinstance(e, (ev.ThinkingDelta, ev.TextDelta, ev.StreamRestart, ev.Done,
                                                ev.TurnStart, ev.TurnEnd)):
            return
        handler = _EVENT_HANDLERS.get(type(e))
        if handler is not None:
            handler(self, e)

    def _on_thinking_delta(self, e: ev.ThinkingDelta) -> None:
        self._last_read_card_id = None
        if self._kind != "thinking":
            self.end_stream()
            self._kind = "thinking"
            now = self._clock()
            self.ui_store.update(lambda s: _doing(s, "思考中", now))
            if self.thinking_display != "hidden":
                self._thinking_started_at = now
                self._thinking_omitted = False
                if self.card_sink is not None:
                    self._card_seq += 1
                    self._thinking_id = f"think{self._card_seq}"
                    self._thinking_put_at = float("-inf")
        if self.thinking_display == "hidden":
            return
        now = self._clock()
        if self._thinking_started_at is None:
            self._thinking_started_at = now
        elapsed = max(0.0, now - self._thinking_started_at)
        if e.text:
            self._thinking_omitted = False
            self._thinking_chars += len(e.text)
            self._thinking_parts.append(e.text)
            if self._thinking_id is not None and now - self._thinking_put_at >= THINKING_PUT_INTERVAL_S:
                self._thinking_put_at = now
                self._set_card(ThinkingCard(
                    self._thinking_id, self._thinking_chars, done=False, duration_s=elapsed, omitted=False,
                ))
        elif e.omitted and self._thinking_chars == 0:
            self._thinking_omitted = True
            if self._thinking_id is not None and now - self._thinking_put_at >= THINKING_PUT_INTERVAL_S:
                self._thinking_put_at = now
                self._set_card(ThinkingCard(
                    self._thinking_id, chars=0, done=False, duration_s=elapsed, omitted=True,
                ))

    def _on_text_delta(self, e: ev.TextDelta) -> None:
        self._last_read_card_id = None
        if self._kind != "text":
            self.end_stream()
            self._kind = "text"
            self.ui_store.update(lambda s: _doing(s, "回覆中", self._clock()))
        self._w(e.text)

    def _on_tool_call(self, e: ev.ToolCall) -> None:
        if self._child_call(e):
            return
        self.end_stream()
        started = self._clock()
        tool = RunningTool(e.id, e.name, e.agent, started=started)
        self.ui_store.update(lambda s: _doing(replace(s, tools=(*(t for t in s.tools if t.id != e.id), tool)),
                                              f"執行 {self._prefix(e.agent)}{e.name}", started))
        summary = fmt_tool_args(e.name, e.args, workdir=self.workdir)
        tool_meta = extract_tool_meta(e.name, e.args)
        if self.card_sink is not None:
            if not self._coalesce_read_call(e, summary, tool_meta):
                self._card_seq += 1
                card = ToolCard(f"tool{self._card_seq}", e.name, e.agent, summary, meta=tool_meta)
                self._card_id_by_call_id[e.id] = card.id
                self._last_read_card_id = (
                    card.id if (self.coalesce_consecutive_reads and e.name == "Read" and e.agent == "lead")
                    else None
                )
                self._set_card(card)
        else:
            self._last_read_card_id = None
            if tool_meta is not None:
                self._inline_meta_by_call_id[e.id] = tool_meta
            self.console.print(tool_head(self.console, e.name, e.agent, summary), soft_wrap=True)
        if self.console.is_terminal:
            self.print_status(inline=True)

    def _on_tool_result(self, e: ev.ToolResult) -> None:
        if self._child_result(e):
            return
        self.ui_store.update(lambda s: replace(s, tools=tuple(t for t in s.tools if t.id != e.tool_call_id)))
        if self.card_sink is not None and e.tool_call_id in self._agent_name_by_call_id:
            agent_name = self._agent_name_by_call_id.pop(e.tool_call_id)
            self._card_id_by_call_id.pop(e.tool_call_id, None)
            acard = self._agent_card(agent_name)
            if acard is not None:
                meta_note = self._extract_agent_meta_note(e.content) or acard.meta_note
                if acard.background:
                    if e.is_error:
                        spill_path = self._maybe_spill(acard.title or acard.name, e.content, False)
                        self._set_card(replace(
                            acard, status="failed", activity="", label="失敗",
                            result=e.content, spill_path=spill_path, meta_note=meta_note,
                        ))
                    elif meta_note != acard.meta_note:
                        self._set_card(replace(acard, meta_note=meta_note))
                else:
                    full_body = self._extract_agent_report_body(e.content) or e.content
                    spill_path = self._maybe_spill(acard.title or acard.name, full_body, False) or acard.spill_path
                    updates: dict[str, Any] = {"result": full_body, "spill_path": spill_path, "meta_note": meta_note}
                    if acard.status == "running":
                        updates["status"] = "failed" if e.is_error else "done"
                        updates["activity"] = ""
                        updates["label"] = "失敗" if e.is_error else "完成"
                    self._set_card(replace(acard, **updates))
            return
        content, is_diff = classify_result(e)
        state: CardState = "error" if e.is_error else "success"
        if self.card_sink is not None:
            if self._coalesced_read_result(e, content, is_diff, state):
                return
            card = self._card_for(e.tool_call_id)
            if card is None:
                self.end_stream()
                self._card_seq += 1
                card = ToolCard(f"tool{self._card_seq}", e.name, e.agent, "")
            self._card_id_by_call_id.pop(e.tool_call_id, None)
            title = f"{self._prefix(e.agent)}{e.name}" + (f"({card.args_summary})" if card.args_summary else "")
            spill_path = self._maybe_spill(title, content, is_diff)
            self._set_card(replace(card, state=state, content=content, is_diff=is_diff, progress="",
                                   duration_s=e.duration_s, spill_path=spill_path))
        else:
            self.end_stream()
            tool_meta = self._inline_meta_by_call_id.pop(e.tool_call_id, None)
            spill_path = self._maybe_spill(f"{self._prefix(e.agent)}{e.name}", content, is_diff)
            limit = self.diff_preview_lines if is_diff else self.result_preview_lines
            hint = f" · 完整輸出已存至 {spill_path}（/pager 檢視）" if spill_path else ""
            lines = output_lines(content, is_diff)
            sem = semantic_summary_for(e.name, content, is_error=e.is_error, meta=tool_meta)
            if sem is not None:
                preview_limit = self.result_preview_lines
                self.console.print(Text(f"  {self._g('⎿')} {sem}", style="dim"), soft_wrap=True)
                for ln in lines[:preview_limit]:
                    self.console.print(Text(f"    {ln}", style="dim"), soft_wrap=True)
                if len(lines) > preview_limit:
                    self.console.print(
                        Text(f"    {self._g('…')} 另 {len(lines) - preview_limit} 行（共 {fmt_n(len(e.content))} 字）{hint}",
                             style="dim")
                    )
            else:
                rows, more = result_rows(self.console, lines, is_diff=is_diff,
                                         is_error=e.is_error, limit=limit, chars=len(e.content), hint=hint)
                for text, style in rows:
                    self.console.print(Text(text, style=style), soft_wrap=True)
                if more is not None:
                    self.console.print(Text(more[0], style=more[1]))

    def _on_permission_request(self, e: ev.PermissionRequest) -> None:
        parent = self._agent_card(e.agent) if self.card_sink is not None and e.agent != "lead" else None
        if parent is not None:
            self._set_card(replace(parent, activity=f"等待確認 {e.tool}"))
        self._line(f"? {self._prefix(e.agent)}{e.tool} 需要確認：{e.reason}", "yellow")

    def _on_permission_decision(self, e: ev.PermissionDecision) -> None:
        if e.verdict == "deny" and e.source != "user":
            allow = "；".join(f"/allow {r}" for r in e.rules)
            self._line(f"· 已拒絕 {e.tool}：{e.reason}" + (f"。要放行：{allow}" if allow else ""), "red dim")
        elif e.verdict == "allow" and e.remember and not e.rules:
            self._line(f"· 沒有記住 {e.tool} 的「一律允許」，下次還會再問", "yellow dim")

    def _on_tool_progress(self, e: ev.ToolProgress) -> None:
        pct = f" {e.percent:.0f}%" if e.percent is not None else ""
        text = f"{e.message}{pct}".strip()
        label = f"{self._prefix(e.agent)}{e.name}：{text}" if text else f"執行 {self._prefix(e.agent)}{e.name}"

        def progress(s: AppState) -> AppState:
            tools = tuple(replace(t, progress=text) if t.id == e.tool_call_id else t for t in s.tools)
            return _doing(replace(s, tools=tools), label, self._clock())

        self.ui_store.update(progress)
        if self.card_sink is not None:
            if (card := self._card_for(e.tool_call_id)) is not None and card.progress != text:
                self._set_card(replace(card, progress=text))
            elif (found := self._read_call_sub_id.get(e.tool_call_id)) is not None:
                group = self._tool_card_by_id(found[0])
                if group is not None and group.coalesced:
                    subs = tuple(replace(s, progress=text) if s.id == found[1] else s for s in group.coalesced)
                    self._set_card(replace(group, coalesced=subs))
        if self.console.is_terminal:
            self.print_status(inline=True)

    def _on_repetition_warning(self, e: ev.RepetitionWarning) -> None:
        self.ui_store.update(lambda s: _doing(s, "重複輸出已中止", self._clock()))
        pattern = " ".join(e.pattern.split())
        pattern = pattern if len(pattern) <= 60 else pattern[:59] + "…"
        detail = f"，重複 {e.repeat_count} 次" if e.repeat_count else ""
        self._line(f"⚠ {self._prefix(e.agent)}模型輸出陷入重複（{e.channel}{detail}，"
                   f"{e.reason}），已中止這次串流" + (f"：{pattern}" if pattern else ""), "yellow")

    def _on_background_job_done(self, e: ev.BackgroundJobDone) -> None:
        self._line(f"· 背景工作 {e.job_id} 結束（exit {e.exit_code}）：{e.command}",
                   "#34d399" if e.exit_code == 0 else "#fbbf24")

    def _on_monitor_event(self, e: ev.MonitorEvent) -> None:
        first = " ".join(e.lines[0].split()) if e.lines else ""
        first = first if len(first) <= 160 else first[:159] + "…"
        more = f"（另 {len(e.lines) - 1} 行）" if len(e.lines) > 1 else ""
        self._line(f"· 監看 {e.job_id}（{e.description}）{'結束' if e.final else ''}：{first}{more}",
                   "#fbbf24" if e.final else "#38bdf8")

    def _on_compaction_started(self, e: ev.CompactionStarted) -> None:
        if e.agent != "lead":
            if self.card_sink is not None and (parent := self._agent_card(e.agent)) is not None:
                self._set_card(replace(parent, compaction_note="壓縮中..."))
            return
        what = {"clear": "清除舊的工具輸出", "swap": "換上背景寫好的摘要"}.get(e.kind, "摘要對話")
        why = "伺服器回報上下文超長，" if e.reason == "overflow" else ""
        self._line(f"· {why}上下文約 {fmt_k(e.tokens_before)} tokens，{what}中…", "#a78bfa")

    def _on_compaction_done(self, e: ev.CompactionDone) -> None:
        if e.agent != "lead":
            if self.card_sink is not None and (parent := self._agent_card(e.agent)) is not None:
                self._set_card(replace(parent, compaction_note=f"壓縮 {fmt_k(e.tokens_before)} → {fmt_k(e.tokens_after)}"))
            return
        self._line(f"· 上下文已壓縮：{fmt_k(e.tokens_before)} → {fmt_k(e.tokens_after)} tokens"
                   + (f"（{e.detail}）" if e.detail else ""), "#a78bfa")
        if self.on_status_stale is not None:
            self.on_status_stale()
        else:
            self.print_status(inline=True)

    def _on_sidecar_started(self, e: ev.SidecarStarted) -> None:
        if e.agent != "lead":
            if self.card_sink is not None and (parent := self._agent_card(e.agent)) is not None:
                self._set_card(replace(parent, compaction_note="背景摘要中..."))
            return
        self._line(f"· 上下文約 {fmt_k(e.tokens_before)} tokens，背景開始寫摘要（涵蓋前 {e.snapshot} 則訊息），對話照常進行", "#a78bfa")
        self._status_stale()

    def _on_sidecar_ready(self, e: ev.SidecarReady) -> None:
        if e.agent != "lead":
            if self.card_sink is not None and (parent := self._agent_card(e.agent)) is not None:
                self._set_card(replace(parent, compaction_note="背景摘要已就緒"))
            return
        self._line(f"· 背景摘要已就緒（寫了 {e.seconds:.0f} 秒）：到換手點時直接換上", "#a78bfa")
        self._status_stale()

    def _on_sidecar_failed(self, e: ev.SidecarFailed) -> None:
        if e.agent != "lead":
            if self.card_sink is not None and (parent := self._agent_card(e.agent)) is not None:
                self._set_card(replace(parent, compaction_note="背景摘要失敗"))
            return
        self._line(f"⚠ 背景摘要失敗：{e.error}；到換手點時改為同步摘要", "yellow")
        self._status_stale()

    def _on_sidecar_waiting(self, e: ev.SidecarWaiting) -> None:
        if e.agent != "lead":
            if self.card_sink is not None and (parent := self._agent_card(e.agent)) is not None:
                self._set_card(replace(parent, compaction_note="等待背景摘要..."))
            return
        self.ui_store.update(lambda s: _doing(s, "等待背景摘要完成", self._clock()))
        self._line(f"· 上下文約 {fmt_k(e.tokens_before)} tokens，等待背景摘要完成…", "#a78bfa")

    def _on_hook_ran(self, e: ev.HookRan) -> None:
        who = f"{e.event} hook {e.name if len(e.name) <= 40 else e.name[:39] + '…'}"
        if e.blocked:
            self._line(f"· {who} 阻擋：{e.reason}", "yellow")
        elif e.error:
            self._line(f"· {who} 失敗：{e.error}", "red dim")
        elif e.additional_context:
            self._line(f"· {who} 加入上下文（{len(e.additional_context)} 字）", "dim")

    def _on_task_changed(self, e: ev.TaskChanged) -> None:
        icon = self._g({
            "pending": "○",
            "in_progress": "✱",
            "completed": "✓",
            "blocked": "⊘",
            "cancelled": "×",
            "needs_attention": "!",
        }.get(e.status, "?"))
        verb = "新增任務" if e.action == "created" else "任務"
        owner = f"（{e.owner}）" if e.owner and e.status == "in_progress" else ""
        task_style = {
            "completed": "#34d399",
            "in_progress": "#c084fc",
            "blocked": "#fbbf24",
            "cancelled": "#64748b",
            "needs_attention": "#fbbf24",
        }.get(e.status, "#94a3b8")
        self._line(f"· {self._prefix(e.agent)}{verb} {icon} #{e.task_id} {e.subject}{owner}", task_style)
        if self.console.is_terminal:
            self.print_status(inline=True)

    def _on_subagent_spawned(self, e: ev.SubagentSpawned) -> None:
        if self.card_sink is not None:
            self._last_read_card_id = None
            self.end_stream()
            existing_id = self._card_id_by_call_id.get(e.tool_call_id) if e.tool_call_id else None
            if existing_id is not None:
                card_id = existing_id
                self._agent_name_by_call_id[e.tool_call_id] = e.name
            else:
                self._card_seq += 1
                card_id = f"agent{self._card_seq}"
            card = AgentCard(card_id, e.name, e.label or e.description, e.model, e.background,
                             title=e.title, activity="思考中")
            self._agent_cards[e.name] = card.id
            self._set_card(card)
            if self.on_status_stale is not None:
                self.on_status_stale()
            return
        self._line(f"· {self._prefix(e.agent)}派出子 agent {e.title or e.name}：{e.description}", "magenta")

    def _on_subagent_backgrounded(self, e: ev.SubagentBackgrounded) -> None:
        if self.card_sink is None:
            return
        name = e.name or self._agent_name_by_call_id.get(e.tool_call_id, "")
        card = self._agent_card(name) if name else None
        if card is not None and not card.background:
            self._set_card(replace(card, background=True))
        if self.on_status_stale is not None:
            self.on_status_stale()

    def _on_subagent_finished(self, e: ev.SubagentFinished) -> None:
        if self.card_sink is not None and self._agent_card(e.name) is not None:
            self._finish_agent_card(e)
            if self.on_status_stale is not None:
                self.on_status_stale()
            return
        preview = e.result_preview.replace("\n", " ")[:80]
        meta = [e.stop_reason, f"{e.turns} 輪"]
        if e.tool_calls:
            meta.append(f"{e.tool_calls} 次工具")
        if e.prompt_tokens or e.completion_tokens:
            meta.append(f"{fmt_k(e.prompt_tokens)} in / {fmt_k(e.completion_tokens)} out")
        if e.cost_usd is not None:
            meta.append(format_cost_usd(e.cost_usd))
        if e.duration_s:
            meta.append(fmt_s(e.duration_s))
        if e.stopped_jobs:
            meta.append(f"停掉背景任務 {', '.join(e.stopped_jobs)}")
        prefix = "背景子 agent" if e.background else "子 agent"
        desc = f"（{e.description}）" if e.description else ""
        tail = f"：{preview}" if preview else ""
        self._line(f"· {prefix} {e.title or e.name}{desc} 結束（{' · '.join(meta)}）{tail}", "magenta dim")
        if self.on_status_stale is not None:
            self.on_status_stale()

    def _on_worktree_created(self, e: ev.WorktreeCreated) -> None:
        self._line(f"· {self._prefix(e.agent)}建立 worktree：任務 #{e.task_id} → {e.path}（{e.branch}）", "cyan")

    def _on_worktree_removed(self, e: ev.WorktreeRemoved) -> None:
        what = "已合併並刪除" if e.merged else "已刪除"
        self._line(f"· 任務 #{e.task_id} 的 worktree {what}（分支 {e.branch} 保留）", "cyan dim")

    def _on_model_retry(self, e: ev.ModelRetry) -> None:
        label = f"{self._prefix(e.agent)}{format_model_retry(e)}"
        now = self._clock()
        retry_until = (now + e.delay_s) if e.delay_s > 0 else None
        self.ui_store.update(lambda s: _doing(s, label, now, retry_until=retry_until))
        if self.card_sink is None:
            interactive = self.console.is_terminal and not self.console.stderr and self.answer_console is None
            suffix = "（按 Esc 取消）" if interactive else ""
            self._line(f"· {label}{suffix}", "yellow")
        if self.console.is_terminal:
            self.print_status(inline=True)

    def _on_stream_restart(self, _e: ev.StreamRestart) -> None:
        self._line("· 上面這段回覆不完整，已作廢", "dim")
        self.ui_store.update(lambda s: _doing(s, "重送中", self._clock()))

    def _on_steering_injected(self, e: ev.SteeringInjected) -> None:
        preview = e.text.replace("\n", " ")[:80]
        self._line(f"· 已注入你的中途指示：{preview}", "cyan")

    def _on_notice(self, e: ev.Notice) -> None:
        if _is_diagnostic_warning(e.text):
            self._last_read_card_id = None
            self.end_stream()
            self.console.print(diagnostic_warning(e.text, console=self.console), soft_wrap=True)
        else:
            self._line(f"· {e.text}", "dim")

    def _on_turn_start(self, _e: ev.TurnStart) -> None:
        self._last_read_card_id = None
        self.ui_store.update(lambda s: _doing(s, "處理中", self._clock()))

    def _on_turn_end(self, e: ev.TurnEnd) -> None:
        if self.show_turn_telemetry:
            bits = []
            if e.prompt_tokens or e.completion_tokens:
                bits.append(f"{fmt_k(e.prompt_tokens)} in / {fmt_k(e.completion_tokens)} out")
            if e.tool_calls:
                bits.append(f"{e.tool_calls} 次工具")
            dur = fmt_s(e.duration_s)
            if dur:
                bits.append(dur)
            if bits:
                self.end_stream()
                tline = Text()
                tline.append(safe(self.console, f"{self._g('·')} "), style="#64748b")
                tline.append(f"第 {e.turn + 1} 輪", style="#818cf8")
                tline.append(safe(self.console, " · " + " · ".join(bits)), style="#64748b")
                self.console.print(tline, soft_wrap=True)
        if self.console.is_terminal:
            self.print_status(inline=True)

    def _on_error(self, e: ev.Error) -> None:
        self._last_read_card_id = None
        self.end_stream()
        self._line(f"✗ {e.message}", "bold red")
        self._line("· 已保留已收到的內容與輸入草稿，可直接重送或輸入新指示", "dim")

    def _on_done(self, e: ev.Done) -> None:
        self._last_read_card_id = None
        self.end_stream()
        self.ui_store.update(idle)
        self._cancel_running_cards()
        self._done_summary(e)
        self.print_status(inline=self.console.is_terminal)


_EVENT_HANDLERS: dict[type[ev.Event], Callable[[Renderer, Any], None]] = {
    ev.ThinkingDelta: Renderer._on_thinking_delta,
    ev.TextDelta: Renderer._on_text_delta,
    ev.ToolCall: Renderer._on_tool_call,
    ev.ToolResult: Renderer._on_tool_result,
    ev.PermissionRequest: Renderer._on_permission_request,
    ev.PermissionDecision: Renderer._on_permission_decision,
    ev.ToolProgress: Renderer._on_tool_progress,
    ev.RepetitionWarning: Renderer._on_repetition_warning,
    ev.BackgroundJobDone: Renderer._on_background_job_done,
    ev.MonitorEvent: Renderer._on_monitor_event,
    ev.CompactionStarted: Renderer._on_compaction_started,
    ev.CompactionDone: Renderer._on_compaction_done,
    ev.SidecarStarted: Renderer._on_sidecar_started,
    ev.SidecarReady: Renderer._on_sidecar_ready,
    ev.SidecarFailed: Renderer._on_sidecar_failed,
    ev.SidecarWaiting: Renderer._on_sidecar_waiting,
    ev.HookRan: Renderer._on_hook_ran,
    ev.TaskChanged: Renderer._on_task_changed,
    ev.SubagentSpawned: Renderer._on_subagent_spawned,
    ev.SubagentBackgrounded: Renderer._on_subagent_backgrounded,
    ev.SubagentFinished: Renderer._on_subagent_finished,
    ev.WorktreeCreated: Renderer._on_worktree_created,
    ev.WorktreeRemoved: Renderer._on_worktree_removed,
    ev.ModelRetry: Renderer._on_model_retry,
    ev.StreamRestart: Renderer._on_stream_restart,
    ev.SteeringInjected: Renderer._on_steering_injected,
    ev.Notice: Renderer._on_notice,
    ev.TurnStart: Renderer._on_turn_start,
    ev.TurnEnd: Renderer._on_turn_end,
    ev.Error: Renderer._on_error,
    ev.Done: Renderer._on_done,
}
