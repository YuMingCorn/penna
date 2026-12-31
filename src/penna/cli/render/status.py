"""Status line composition, cell-width cropping, and responsive segment degradation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Protocol

from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from penna.cli.render.primitives import (
    bar_style,
    can_print,
    fmt_k,
    fmt_pct,
    fmt_s,
    safe,
    usage_bar,
)
from penna.cli.theme import current_theme

if TYPE_CHECKING:
    from penna.cli.theme import Theme

    class _TaskStatusLike(Protocol):
        @property
        def id(self) -> object: ...
        @property
        def subject(self) -> str: ...

MIN_TASK_CELLS = 8


def task_status_bits(console: Console, tasks: Sequence[_TaskStatusLike]) -> list[Text]:
    in_progress = sorted(
        (t for t in tasks if getattr(t, "status", None) == "in_progress"),
        key=lambda t: int(str(t.id)) if str(getattr(t, "id", "")).isdigit() else 10**9,
    )
    if in_progress:
        first = in_progress[0]
        subj = first.subject if len(first.subject) <= 30 else first.subject[:29] + safe(console, "…")
        theme = current_theme()
        bit = Text()
        bit.append(safe(console, "✱"), style=f"bold {theme.info_alt}")
        bit.append(f" #{first.id}", style=theme.info)
        bit.append(f" {subj}")
        owner = getattr(first, "owner", "")
        if owner:
            bit.append(f" ({owner})", style=theme.secondary)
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


def crop_cells(line: Text, cells: int) -> None:
    """就地把 line 截到不超過 cells 格。全形字切在半個的時候直接不要它：Rich 的 truncate 會補一個空白，
    結尾的 … 前面就多出一格空白。"""
    keep = len(line.plain)
    while keep and cell_len(line.plain[:keep]) > cells:
        keep -= 1
    line.right_crop(len(line.plain) - keep)


def clip_text(console: Console, line: Text, width: int) -> None:
    if line.cell_len <= width:
        return
    if can_print(console, "…"):
        crop_cells(line, width - 1)
        line.append("…")
    elif width >= 3:
        crop_cells(line, width - 3)
        line.append("...", style="dim")
    else:
        crop_cells(line, width)


def _status_task_seg(task_bits: list[Text] | None, theme: Theme) -> Text:
    if not task_bits:
        return Text("閒置", style=theme.fg_secondary, no_wrap=True)
    task = Text(no_wrap=True)
    for i, bit in enumerate(task_bits):
        if i:
            task.append(" ")
        task.append_text(bit)
    return task


def _status_mode_seg(console: Console, mode: str | None, theme: Theme) -> tuple[Text | None, Text | None]:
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
    queued_agents: int = 0,
    shells: int,
    activities: int,
    panel_rows: int,
    activity_tags: Sequence[str],
    theme: Theme,
) -> tuple[Text | None, Text | None]:
    clean_tags = [str(t).strip() for t in activity_tags if str(t).strip()]
    bg_parts: list[str] = []
    compact_bg_parts: list[str] = []
    if agents > 0:
        bg_parts.append(f"{agents} agent" if agents == 1 else f"{agents} agents")
        compact_bg_parts.append(f"{agents}a")
    if queued_agents > 0:
        bg_parts.append(f"{queued_agents} queued")
        compact_bg_parts.append(f"{queued_agents}q")
    if shells > 0:
        bg_parts.append(f"{shells} shell" if shells == 1 else f"{shells} shells")
        compact_bg_parts.append(f"{shells}s")
    if clean_tags:
        bg_parts.extend(clean_tags)
        compact_bg_parts.append(clean_tags[0] if len(clean_tags) == 1 else f"{clean_tags[0]}+{len(clean_tags) - 1}")
    elif activities > 0:
        bg_parts.append(f"{activities} Background")
        compact_bg_parts.append(f"{activities} Background")

    if bg_parts:
        full_txt = sep.join(bg_parts)
        compact_txt = " ".join(compact_bg_parts)
        queued_only = queued_agents > 0 and agents == 0 and shells == 0 and not clean_tags and activities == 0
        seg_style = theme.status_warn if queued_only else theme.info
        return (
            Text(safe(console, full_txt), style=seg_style, no_wrap=True),
            Text(safe(console, compact_txt), style=seg_style, no_wrap=True),
        )
    if panel_rows > 0:
        return (
            Text(safe(console, f"{panel_rows} Background"), style="dim", no_wrap=True),
            Text(safe(console, f"{panel_rows} Background"), style="dim", no_wrap=True),
        )
    return None, None


def _build_status_segments(
    console: Console,
    sep: str,
    theme: Theme,
    *,
    task_bits: list[Text] | None,
    usage: Mapping[str, object],
    mode: str | None,
    background: str | None,
    agents: int,
    queued_agents: int = 0,
    shells: int,
    activities: int,
    panel_rows: int,
    activity_tags: Sequence[str],
    keybind_hint: str | None,
    remote: str | None = None,
    pending_artifacts: int = 0,
) -> tuple[dict[str, Text], Text | None, Text | None]:
    segs: dict[str, Text] = {}
    if remote and str(remote).strip():
        segs["remote"] = Text(safe(console, str(remote).strip()), style=f"bold {theme.accent_soft}", no_wrap=True)
    segs["task"] = _status_task_seg(task_bits, theme)

    raw_prompt = usage.get("prompt_tokens", 0)
    prompt_tokens = int(raw_prompt) if isinstance(raw_prompt, (int, float)) else 0
    raw_completion = usage.get("completion_tokens", 0)
    completion_tokens = int(raw_completion) if isinstance(raw_completion, (int, float)) else 0
    tokens = Text(no_wrap=True)
    tokens.append(safe(console, f"↑{fmt_k(prompt_tokens)}"), style=theme.info)
    tokens.append(" ")
    tokens.append(safe(console, f"↓{fmt_k(completion_tokens)}"), style=theme.info_alt)
    segs["tokens"] = tokens

    raw_turns = usage.get("turns", 0)
    turns = int(raw_turns) if isinstance(raw_turns, (int, float)) else 0
    if turns > 0:
        segs["turns"] = Text(f"{turns} 輪", style=theme.secondary, no_wrap=True)
    raw_last = usage.get("last_request_s")
    last_request_s = float(raw_last) if isinstance(raw_last, (int, float)) else None
    if dur := fmt_s(last_request_s):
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
        queued_agents=queued_agents,
        shells=shells,
        activities=activities,
        panel_rows=panel_rows,
        activity_tags=activity_tags,
        theme=theme,
    )
    if agents_seg is not None:
        segs["agents"] = agents_seg

    if pending_artifacts > 0:
        segs["artifacts"] = Text(
            safe(console, f"審閱 {pending_artifacts}"),
            style=theme.status_warn,
            no_wrap=True,
        )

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
    theme: Theme,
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
    theme: Theme,
    segs: dict[str, Text],
    names: Sequence[str],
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
            clip_text(console, seg, task_cells)
        line.append_text(seg)
    return line


def _fit_status_line(
    console: Console,
    sep: str,
    theme: Theme,
    segs: dict[str, Text],
    names: Sequence[str],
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
    active_names = list(names)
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
            active_names,
            ctx_seg=ctx_seg,
            hint_override=compact_hint_seg if compact_hint else None,
            agents_override=compact_agents_seg if compact_agents else None,
            task_cells=task_cells,
        )

    # P3: turns / last, secondary keybind hints (and default-mode Shift+Tab hint)
    line = compose()
    p3_drops = ["last", "turns", "keybind_hint"]
    if not non_default_mode:
        p3_drops.append("hint")
    for drop in p3_drops:
        if line.cell_len <= avail:
            break
        if drop in active_names:
            active_names.remove(drop)
            line = compose()

    # P2: tokens (↑in ↓out), ctx budget ratio (69.5k/131.1k)
    if line.cell_len > avail and "tokens" in active_names:
        active_names.remove("tokens")
        line = compose()
    if line.cell_len > avail and show_ctx_ratio:
        show_ctx_ratio = False
        line = compose()

    # P1: compact agents badge, shed whole fixed 12-cell Inline Gauge (12 -> 0), shed bg, shed agents
    if line.cell_len > avail and "agents" in active_names and compact_agents_seg is not None:
        compact_agents = True
        line = compose()
    if line.cell_len > avail and show_ctx_bar:
        show_ctx_bar = False
        line = compose()
    if line.cell_len > avail and "bg" in active_names:
        active_names.remove("bg")
        line = compose()
    if line.cell_len > avail and "agents" in active_names:
        active_names.remove("agents")
        line = compose()
    if line.cell_len > avail and "artifacts" in active_names:
        active_names.remove("artifacts")
        line = compose()

    # Compactify P0 mode suffix (drop parenthetical Shift+Tab hint while keeping ⏵⏵ mode)
    if line.cell_len > avail and non_default_mode and "hint" in active_names:
        compact_hint = True
        line = compose()

    # Preserve all P0 segments down to narrow widths, clipping task if needed
    if line.cell_len > avail and "task" in active_names:
        over = line.cell_len - avail
        task_len = segs["task"].cell_len
        if task_len - over >= 4:
            line = compose(task_cells=task_len - over)
        elif task_len > 4:
            line = compose(task_cells=min(MIN_TASK_CELLS, 4))

    clip_text(console, line, avail)
    line.no_wrap = True
    return line


def status_line(console: Console, *, task_bits: list[Text] | None, usage: Mapping[str, object],
                ctx_tokens: int, window: int, bar_width: int = 12,
                clear_at: int = 0, summarize_at: int = 0, mode: str | None = None,
                background: str | None = None, agents: int = 0, queued_agents: int = 0,
                shells: int = 0, activities: int = 0, panel_rows: int = 0,
                activity_tags: Sequence[str] = (),
                keybind_hint: str | None = None,
                remote: str | None = None,
                pending_artifacts: int = 0,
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
        queued_agents=queued_agents,
        shells=shells,
        activities=activities,
        panel_rows=panel_rows,
        activity_tags=activity_tags,
        keybind_hint=keybind_hint,
        remote=remote,
        pending_artifacts=pending_artifacts,
    )
    level = bar_style(ctx_tokens / window) if window > 0 else ""
    names = [
        n for n in ("remote", "task", "ctx", "bg", "tokens", "turns", "last", "hint", "keybind_hint", "agents", "artifacts")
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
