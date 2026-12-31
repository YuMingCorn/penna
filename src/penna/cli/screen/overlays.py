"""Stateless overlay, fragment, paste, clipboard, and completion helpers for FullScreen."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING

from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.utils import get_cwidth

from penna.cli.keymap import SCREEN_ACTION_SHORTCUTS
from penna.cli.screen.controls import HINTS, composer_bg_ready_hints
from penna.cli.screen.transcript import (
    Fragments,
    Transcript,
    ansi_fragments,
    composer_prompt_prefix,
    cut_cells,
    fmt_elapsed,
)
from penna.cli.spinner import SpinnerSpec, frame_at, shimmer_fragments, thinking_verb_at
from penna.cli.theme import current_theme, no_color_enabled
from penna.cli.tui_state import Focus
from penna.config.defaults import int_constant
from penna.config.primitives import env_present, env_raw, mask_command_secrets
from penna.utils.humanize import fmt_bytes

if TYPE_CHECKING:
    from typing import IO, Protocol

    from prompt_toolkit.application import Application
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.completion import Completion
    from prompt_toolkit.filters import Filter
    from prompt_toolkit.output import Output
    from rich.console import Console
    from rich.text import Text

    from penna.cli.clipboard import ClipboardReadResult
    from penna.cli.panels.btw import BtwOverlayState
    from penna.cli.screen.controls import Question
    from penna.cli.tui_state import Activity, AppState, RunningTool
    from penna.utils.attachments import UserAttachment

    class _ClipboardApi(Protocol):
        def copy_text(self, text: str, *, stream: object = None) -> tuple[bool, str]: ...
        def read_clipboard_content(self, *, platform: str | None = None) -> ClipboardReadResult: ...

    class DraftItemLike(Protocol):
        @property
        def text(self) -> str: ...
        @property
        def attachments(self) -> tuple[UserAttachment, ...]: ...


SHORTCUTS: tuple[tuple[str, str], ...] = (
    ("Enter", "送出（執行中：排入下個回合邊界）"), ("Alt+Enter / Ctrl+J", "換行（支援的終端機也可用 Shift+Enter）"),
    ("Esc", "關補全 · 中斷 · 清空輸入 · 空白連按兩下回溯"), ("Ctrl+C", "清空輸入 · 中斷 · 按兩次離開"),
    ("↑ / ↓", "歷史 · 取回排隊的訊息"), ("Ctrl+R", "搜尋歷史"),
    ("Shift+Tab", "切換模式"), ("Ctrl+O", "展開/收合全部工具輸出"), ("Ctrl+T", "顯示/隱藏任務清單"),
    ("Ctrl+V / Alt+V", "貼上剪貼簿圖片或檔案（支援拖曳）"),
    ("Alt+A", "處理待核准背景權限"),
    ("/", "斜線指令"), ("@", "插入檔案路徑"),
    ("!", "行首 ! 直接執行本機 Shell（輸出注入上下文）"),
    ("PgUp / PgDn", "捲動對話"), ("Ctrl+Home / Ctrl+End", "回到頂部 / 回到底部"),
    ("Ctrl+L", "重畫畫面"),
    ("Ctrl+A / Ctrl+E", "行首 / 行尾（Home / End 亦同）"), ("Ctrl+Shift+A", "全選（支援的終端機；Shift+方向鍵選取）"),
    ("Ctrl+W / Ctrl+U / Ctrl+K", "刪字 / 刪到行首 / 刪到行尾"),
    *SCREEN_ACTION_SHORTCUTS,
)


def rich_fragments(console: Console, text: Text) -> Fragments:
    """Render a Rich Text object into prompt_toolkit formatted fragments."""
    with console.capture() as cap:
        console.print(text, end="", soft_wrap=True)
    return ansi_fragments(cap.get())


def _is_generic_waiting(activity: Activity, tools: Sequence[object]) -> bool:
    return (
        not tools
        and activity.retry_until is None
        and activity.label.rstrip("…") in ("處理中", "Processing")
    )


def can_consolidate_memory_activity(state: AppState) -> bool:
    """Return True when the main activity line is in the generic pre-LLM waiting state."""
    return state.activity is not None and _is_generic_waiting(state.activity, state.tools)


def activity_fragments(
    width: int,
    *,
    activity: Activity,
    tools: Sequence[RunningTool],
    request_started: float | None,
    spin: int,
    spec: SpinnerSpec,
    encoding: str,
    now: float,
    interruptible: bool,
    interrupt_hint: str,
    memory_labels: Sequence[str] = (),
) -> Fragments:
    """Build spinner + activity label + thinking progress + elapsed/retry countdown fragments."""
    head = f"{frame_at(spec, spin, encoding=encoding)} "
    raw_label = " · ".join(memory_labels) if (memory_labels and _is_generic_waiting(activity, tools)) else activity.label
    is_thinking = not tools and activity.retry_until is None and raw_label.rstrip("…") in ("思考中", "Thinking")
    thinking_origin = activity.thinking_started if activity.thinking_started is not None else request_started
    if is_thinking:
        verb = thinking_verb_at(spec, thinking_origin, now)
        if verb is not None:
            raw_label = verb
    label = raw_label if raw_label.endswith("…") else f"{raw_label}…"
    if is_thinking:
        if activity.thinking_omitted:
            count_suffix = " 已省略"
        elif activity.thinking_chars > 0:
            count_suffix = f" {activity.thinking_chars} 字"
        else:
            count_suffix = ""
    else:
        count_suffix = ""

    started: float | None
    if tools and tools[-1].started is not None:
        started = tools[-1].started
    elif activity.thinking_started is not None:
        started = activity.thinking_started
    else:
        started = request_started
    elapsed = fmt_elapsed(now - (started if started is not None else now))
    tail = ""
    if activity.retry_until is not None:
        rem = max(0, math.ceil(activity.retry_until - now))
        countdown = f"倒數 {rem}s"
        tiers: tuple[str, ...] = (
            (f" ({countdown} · {interrupt_hint})",) if interruptible else (f" ({countdown})",)
        )
    else:
        is_retry = "重試連線" in activity.label
        cancel_hint = "按 Esc 取消" if is_retry else interrupt_hint
        if interruptible:
            tiers = (f" ({elapsed} · {cancel_hint})",) if is_retry else (f" ({elapsed} · {cancel_hint})", f" ({elapsed})")
        else:
            tiers = (f" ({elapsed})",)

    head_w = get_cwidth(head)
    count_w = get_cwidth(count_suffix)
    for tail in tiers:
        if head_w + get_cwidth(label) + count_w + get_cwidth(tail) <= width:
            break
    else:
        room = width - head_w - count_w - get_cwidth(tail)
        if room >= 4:
            label = cut_cells(label, room)
        else:
            count_suffix = ""
            room_no_count = width - head_w - get_cwidth(tail)
            if room_no_count >= 4:
                label = cut_cells(label, room_no_count)
            else:
                label, tail = cut_cells(label, max(0, width - head_w)), ""

    t = current_theme()
    shimmer_on = spec.shimmer and not spec.reduced_motion and spec.visual != "minimal"
    display_label = f"{label}{count_suffix}"
    label_frags = shimmer_fragments(
        display_label,
        spin,
        base_style="",
        peak_style=f"bold fg:{t.accent_soft}",
        enabled=shimmer_on,
        reduced_motion=spec.reduced_motion,
    )
    return [(f"bold fg:{t.accent}", head), *label_frags, (f"fg:{t.fg_secondary}", tail)]


def resolve_footer_selection(
    current_sel: str | None,
    previous_order: list[str],
    ids: list[str],
) -> str | None:
    """Keep the current footer selection if still present, else fall back to the nearest surviving item."""
    if not ids:
        return None
    if current_sel in ids:
        return current_sel
    id_set = set(ids)
    if current_sel in previous_order:
        idx = previous_order.index(current_sel)
        for nxt in previous_order[idx + 1:]:
            if nxt in id_set:
                return nxt
        for prev in reversed(previous_order[:idx]):
            if prev in id_set:
                return prev
    return ids[0]


def collapse_paste(text: str, pastes: dict[str, str], paste_count: int) -> tuple[str, int]:
    """Replace large pasted blocks with a compact marker while remembering the original text."""
    lines = text.count("\n") + (not text.endswith("\n"))
    if lines <= int_constant("PASTE_COLLAPSE_LINES") and len(text) <= int_constant("PASTE_COLLAPSE_CHARS"):
        return text, paste_count
    paste_count += 1
    size = f"共 {lines:,} 行" if lines > 1 else f"共 {len(text):,} 字"
    mark = f"[貼上的文字 #{paste_count}，{size}]"
    pastes[mark] = text
    while len(pastes) > int_constant("PASTE_KEEP"):
        del pastes[next(iter(pastes))]
    return mark, paste_count


def expand_pastes(text: str, pastes: dict[str, str]) -> str:
    for mark, body in pastes.items():
        if mark in text:
            text = text.replace(mark, body)
    return text


def collapse_known_pastes(text: str, pastes: dict[str, str]) -> str:
    """Swap remembered paste bodies back to their compact markers for echo and history recall."""
    for mark, body in pastes.items():
        if body in text:
            text = text.replace(body, mark)
    return text


def format_attachment_marker(attachment: UserAttachment, index: int) -> str:
    """Format a compact Traditional Chinese composer chip marker for an image or file attachment."""
    meta = attachment.to_meta()
    name = str(meta.get("name") or "attachment")
    if meta.get("type") == "image":
        width = meta.get("width")
        height = meta.get("height")
        if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
            return f"[圖片 #{index}: {name} {width}x{height}]"
        return f"[圖片 #{index}: {name}]"
    raw_size = meta.get("byte_size")
    size = raw_size if isinstance(raw_size, int) else 0
    return f"[檔案 #{index}: {name} {fmt_bytes(size)}]"


def extract_attachments_from_text(
    text: str,
    attachments: Mapping[str, UserAttachment],
) -> tuple[str, tuple[UserAttachment, ...]]:
    """Extract known attachment markers in order of appearance and return (clean_text, attachments)."""
    if not attachments or not text:
        return text, ()
    hits: list[tuple[int, str]] = []
    for marker in attachments:
        pos = text.find(marker)
        if pos >= 0:
            hits.append((pos, marker))
    if not hits:
        return text, ()
    hits.sort(key=lambda item: (item[0], -len(item[1])))
    collected: list[UserAttachment] = []
    spans: list[tuple[int, int]] = []
    for _pos, marker in hits:
        collected.append(attachments[marker])
        start = 0
        while True:
            idx = text.find(marker, start)
            if idx < 0:
                break
            spans.append((idx, idx + len(marker)))
            start = idx + len(marker)
    spans.sort()
    merged: list[tuple[int, int]] = []
    for s, e in spans:
        if merged and s < merged[-1][1]:
            continue
        merged.append((s, e))
    parts: list[str] = []
    cursor = 0
    for s, e in merged:
        before = text[cursor:s]
        if before.endswith(" ") and e < len(text) and text[e] == " ":
            before = before[:-1]
        parts.append(before)
        cursor = e
    parts.append(text[cursor:])
    clean = "".join(parts).strip()
    return clean, tuple(collected)


def strip_stale_attachments(text: str, attachments: dict[str, UserAttachment]) -> None:
    """Remove attachment entries whose marker text is no longer present in the composer buffer."""
    stale = [marker for marker in attachments if marker not in text]
    for marker in stale:
        del attachments[marker]


def shortcut_fragments(width: int, shortcuts: tuple[tuple[str, str], ...]) -> Fragments:
    """Render the two-column (or single-column when narrow) shortcut help overlay."""
    t = current_theme()
    key_w = max(get_cwidth(k) for k, _ in shortcuts) + 2
    col_w = key_w + max(get_cwidth(d) for _, d in shortcuts) + 2
    cols = 2 if width >= 2 * col_w + 2 else 1
    out: Fragments = []
    for i, (key, desc) in enumerate(shortcuts):
        last_col = (i % cols) == cols - 1 or i == len(shortcuts) - 1
        out.append(("", "  " if i % cols == 0 else ""))
        out.append((f"fg:{t.highlight_fg}", key + " " * (key_w - get_cwidth(key))))
        out.append(("dim", desc if last_col else desc + " " * (col_w - key_w - get_cwidth(desc))))
        if last_col and i < len(shortcuts) - 1:
            out.append(("", "\n"))
    return out


def prompt_fragments(
    *,
    question: Question | None,
    starting_up: bool,
    input_text: str,
    has_form: bool,
    encoding: str,
) -> Fragments:
    """Render the composer prompt prefix for normal, shell, startup, and question modes."""
    t = current_theme()
    if question is None:
        if starting_up and not input_text and not has_form:
            return [(f"fg:{t.muted}", "· 啟動中… ")]
        prompt_prefix = composer_prompt_prefix(encoding)
        if input_text.lstrip().startswith("!"):
            return [(f"bold fg:{t.status_warn}", "! Shell "), (f"bold fg:{t.status_warn}", prompt_prefix)]
        return [(f"bold fg:{t.accent}", prompt_prefix)]
    if question.choices:
        return [(f"fg:{t.secondary}", "選擇 › ")] if not question.free_mode else [(f"bold fg:{t.highlight_fg}", "輸入：")]
    frags = [(f"bold fg:{t.info}", question.prompt.strip() + " ")]
    if question.default:
        frags.append((f"fg:{t.muted}", f"[{question.default}] "))
    return frags


def history_tally(buf: Buffer) -> str:
    """Format the right-aligned history counter for the divider rule."""
    count, limit = getattr(buf.history, "count", None), getattr(buf.history, "limit", None)
    if not isinstance(count, int) or not isinstance(limit, int):
        return ""
    entries = len(buf._working_lines) - 1
    back = entries - buf.working_index
    if back > 0:
        pos = entries - back + 1
        return f"↑ {pos:,}/{entries:,} history"
    return f"{count:,}/{count:,} history"


def scrolled_rule(i: int, n: int, width: int, *, unseen_output: bool, tally: str = "") -> str:
    """Format the scroll-position label on the divider rule, shedding optional hints to fit width."""
    where = f"↑ 第 {i:,} / {n:,} 行"
    if unseen_output:
        tiers = (f"{where} · ↓ 有新輸出 · Ctrl+End 回到底部", f"{where} · ↓ 有新輸出")
    else:
        tiers = (f"{where} · PgDn 往下 · Ctrl+End 回到底部", f"{where} · PgDn 往下")
    tiers = (*(f"{t} · {tally}" for t in tiers if tally), *tiers, *((f"{where} · {tally}",) if tally else ()))
    room = max(1, width - 2)
    for text in (*tiers, where):
        if get_cwidth(text) <= room:
            return text
    out, used = "", 0
    for ch in where:
        used += get_cwidth(ch)
        if used > room:
            break
        out += ch
    return out


def rule_fragments(
    *,
    width: int,
    at_bottom: bool,
    position: tuple[int, int],
    pending_approvals: int,
    unseen_output: bool,
    tally: str,
) -> Fragments:
    """Render the right-aligned divider rule badge (scroll position, pending approvals, or history tally)."""
    t = current_theme()
    if not at_bottom:
        i, n = position
        return [(f"bold fg:{t.status_warn}", f" {scrolled_rule(i, n, width, unseen_output=unseen_output, tally=tally)} ")]
    if pending_approvals > 0:
        badge = f" ⚠ 待核准 {pending_approvals} 件（按 Alt+A 處理） "
        if get_cwidth(badge) > width - 2:
            badge = f" ⚠ 待核准 {pending_approvals} (Alt+A) "
        return [(f"bold fg:{t.status_error}", badge)]
    if tally and get_cwidth(tally) <= width - 2:
        return [(f"fg:{t.fg_secondary}", f" {tally} ")]
    return []


def hint_fragments(
    *,
    notice: str,
    starting_up: bool,
    has_status: bool,
    in_footer: bool,
    focus: Focus,
    empty_input: bool,
    footer_visible_rows: int,
    footer_selectable_rows: int | None = None,
    background_active_count: int = 0,
) -> Fragments:
    """Render the hint/notice line beneath the composer input."""
    t = current_theme()
    if notice:
        return [(f"bold fg:{t.highlight_fg}", f"  {notice}")]
    if starting_up and not has_status and not in_footer:
        return [(f"fg:{t.muted}", "  啟動中…")]
    frags: Fragments = [("", "  ")]
    if in_footer:
        hints: tuple[tuple[str, str], ...] = (("↑/↓/j/k", " 選擇"), ("Enter/→", " 詳情"), ("Esc/q", " 返回"))
    else:
        has_selectable = (
            footer_selectable_rows > 0
            if footer_selectable_rows is not None
            else footer_visible_rows > 0
        )
        if focus == Focus.COMPOSER and background_active_count > 0:
            hints = composer_bg_ready_hints(
                background_active_count,
                include_footer_hint=empty_input and has_selectable,
            )
        else:
            hints = HINTS[focus]
            if focus == Focus.COMPOSER and empty_input and has_selectable:
                hints = (*hints, ("↓", " 任務列"))
    for idx, (key, desc) in enumerate(hints):
        if idx:
            frags.append(("dim", " · "))
        frags.append((f"fg:{t.highlight_fg}", key))
        frags.append(("dim", desc))
    return frags


def choice_fragments(q: Question | None, max_visible: int) -> Fragments:
    """Render a scrollable choice prompt menu."""
    from penna.cli.input_layer import format_choice_prefix

    if q is None:
        return []
    t = current_theme()
    out: Fragments = [(f"bold fg:{t.highlight_fg}", q.prompt.strip() + "\n")]
    total = len(q.choices)
    if total > max_visible:
        top = min(max(q.scroll_top, q.index - max_visible + 1), q.index)
        q.scroll_top = top = max(0, min(top, total - max_visible))
        end = min(total, top + max_visible)
        if top > 0:
            out.append(("dim", f"  ↑ 還有 {top} 項\n"))
    else:
        q.scroll_top = 0
        top, end = 0, total

    for i in range(top, end):
        ch = q.choices[i]
        on = i == q.index and not q.free_mode
        desc = f" — {ch.description}" if ch.description else ""
        prefix = format_choice_prefix(i + 1, ch.key)
        if on:
            out.append(("bold reverse", "❯ "))
            out.append(("bold reverse", prefix))
            out.append(("bold reverse", f" {ch.label}"))
            if desc:
                out.append(("reverse dim", desc))
            out.append(("", "\n"))
        else:
            out.append(("", "  "))
            out.append((f"fg:{t.secondary}", prefix))
            out.append(("", f" {ch.label}"))
            if desc:
                out.append(("dim", desc))
            out.append(("", "\n"))
    if end < total:
        out.append(("dim", f"  ↓ 還有 {total - end} 項\n"))
    hint = "↑↓ 選擇或直接輸入 · Enter 確認 · Esc 取消" if q.allow_free_text else "↑↓ 選擇 · Enter 確認 · Esc 取消"
    out.append(("dim", hint))
    return out


def status_prefix(mouse_enabled: bool) -> tuple[Fragments, int]:
    """Render the select-mode badge prepended to the status line when mouse capture is off."""
    t = current_theme()
    prefix: Fragments = []
    if not mouse_enabled:
        prefix.extend([(f"bold fg:{t.status_warn}", " [選取模式 F2] "), ("", " ")])
    prefix_cells = sum(get_cwidth(txt) for _, txt in prefix)
    return prefix, prefix_cells


def _clipboard_module() -> _ClipboardApi:
    import penna.cli.clipboard as clipboard_mod

    return clipboard_mod


def read_clipboard_for_composer() -> ClipboardReadResult:
    """Read attachments or text from the host clipboard on demand without eager startup imports."""
    return _clipboard_module().read_clipboard_content()


def copy_response_with_notice(text: str | None, output: object) -> tuple[bool, str]:
    """Copy the last assistant response to clipboard and return (ok, user-facing notice)."""
    if not text:
        return False, "目前對話還沒有可複製的助理回覆"
    ok, info = _clipboard_module().copy_text(text, stream=output)
    if ok:
        return True, f"已複製最後一則助理回覆（{len(text):,} 字，{info}）"
    return False, f"複製失敗：{info}"


def unambiguous_completion(buf: Buffer, completions: list[Completion]) -> Completion | None:
    """Return the first completion only when applying it won't alter typed slash command text."""
    typed = buf.document.text_before_cursor
    first = completions[0]
    if not typed.lstrip().startswith("/"):
        return first
    if " " in typed.strip():
        return None
    candidate = typed[:len(typed) + first.start_position] + first.text
    return first if len(completions) == 1 and candidate.startswith(typed) else None


def format_echo_prompt(shown: str, encoding: str) -> Text:
    """Format an echoed user prompt line with secret redaction/masking."""
    from rich.text import Text

    t = current_theme()
    prefix = composer_prompt_prefix(encoding)
    echo = Text("\n")
    echo.append(prefix, style=f"bold {t.accent}")
    if shown.lstrip().startswith("!"):
        from penna.utils.redact import redact
        shown = redact(shown)
    else:
        shown = mask_command_secrets(shown)
    echo.append(shown, style="bold")
    return echo


def is_truecolor_terminal(depth: ColorDepth) -> bool:
    """Return whether the terminal supports 24-bit truecolor output."""
    if depth == ColorDepth.DEPTH_24_BIT:
        return True
    return (
        depth != ColorDepth.DEPTH_1_BIT
        and not env_present("PROMPT_TOOLKIT_COLOR_DEPTH")
        and env_raw("COLORTERM", "").strip().lower() in ("truecolor", "24bit")
    )


def render_rich_lines(console: Console, lines: Sequence[Text], *, blank_fallback: bool = False) -> Fragments:
    """Join Rich Text rows into newline-delimited prompt_toolkit fragments."""
    frags: Fragments = []
    for idx, line in enumerate(lines):
        if idx:
            frags.append(("", "\n"))
        line_frags = rich_fragments(console, line)
        frags.extend(line_frags if (line_frags or not blank_fallback) else [("", "")])
    return frags


def compute_task_bar(
    *,
    task_fn: Callable[[int], list[Text]] | None,
    show_tasks: bool,
    width: int,
    epoch: int,
    cache: tuple[int, int, Fragments] | None,
    console: Console,
) -> tuple[Fragments, tuple[int, int, Fragments] | None, bool]:
    """Render or reuse the cached task-list bar; returns `(frags, cache, used_or_updated)`."""
    if task_fn is None or not show_tasks:
        return [], cache, False
    w = max(1, width)
    if cache is not None and cache[0] == w and cache[1] == epoch:
        return cache[2], cache, True
    try:
        lines = task_fn(w)
    except (RuntimeError, ValueError, TypeError, OSError, AttributeError):
        return [], cache, False
    if not lines:
        return [], (w, epoch, []), True
    frags = render_rich_lines(console, lines)
    return frags, (w, epoch, frags), True


def compute_footer_bar(
    *,
    footer_fn: Callable[[int, str | None, bool], list[Text]] | None,
    width: int,
    sel: str | None,
    pause_fade: bool,
    epoch: int,
    cache: tuple[int, str | None, bool, int, Fragments] | None,
    resolve_sel: Callable[[], str | None],
    console: Console,
) -> tuple[Fragments, int | None, tuple[int, str | None, bool, int, Fragments] | None, bool]:
    """Render or reuse the cached Live Task Dock footer bar."""
    if footer_fn is None:
        return [], 0, cache, False
    w = max(1, width)
    if cache is not None and cache[0] == w and cache[1] == sel and cache[2] == pause_fade and cache[3] == epoch:
        return cache[4], None, cache, True
    resolved = resolve_sel()
    if cache is not None and cache[0] == w and cache[1] == resolved and cache[2] == pause_fade and cache[3] == epoch:
        return cache[4], None, cache, True
    try:
        lines = footer_fn(w, resolved, pause_fade)
    except (RuntimeError, ValueError, TypeError, OSError, AttributeError):
        return [], 0, cache, False
    if not lines:
        return [], 0, (w, resolved, pause_fade, epoch, []), True
    frags = render_rich_lines(console, lines, blank_fallback=True)
    return frags, len(lines), (w, resolved, pause_fade, epoch, frags), True


def apply_prefill_text(
    buf: Buffer,
    text: str,
    collapse_fn: Callable[[str], str],
    set_swapping: Callable[[bool], None],
    on_changed: Callable[[Buffer], None],
) -> None:
    """Prefill the composer buffer with collapsed paste markers without auto-submitting."""
    if not text:
        return
    shown = collapse_fn(text)
    set_swapping(True)
    try:
        buf.set_document(Document(shown, cursor_position=len(shown)), bypass_readonly=True)
    finally:
        set_swapping(False)
    on_changed(buf)


def apply_restore_draft(
    buf: Buffer,
    drained: Sequence[str | DraftItemLike],
    collapse_fn: Callable[[str], str],
    set_swapping: Callable[[bool], None],
    on_changed: Callable[[Buffer], None],
    *,
    attach_fn: Callable[[Sequence[UserAttachment]], list[str]] | None = None,
) -> str | None:
    """Refill an empty composer with the last drained prompt (and attachments) or return a notice."""
    if not drained:
        return None
    if not buf.text.strip():
        last = drained[-1]
        if isinstance(last, str):
            text = last
        else:
            raw_text = last.text
            atts = last.attachments
            if atts and attach_fn is not None:
                markers = attach_fn(atts)
                prefix = " ".join(markers)
                text = f"{prefix} {raw_text}".strip() if (prefix and raw_text) else (prefix or raw_text)
            else:
                text = raw_text
        apply_prefill_text(buf, text, collapse_fn, set_swapping, on_changed)
        if len(drained) > 1:
            return f"已退隊 {len(drained)} 筆待處理項目（最後一筆已回填）"
        return None
    return f"已退隊 {len(drained)} 筆待處理項目"


def is_ephemeral_btw_command(clean_text: str, has_attachments: bool) -> bool:
    """Return True when the submission is a non-empty `/btw <question>` side query."""
    if has_attachments:
        return False
    parts = clean_text.strip().split(None, 1)
    return bool(parts) and parts[0].lower() == "/btw" and len(parts) > 1 and bool(parts[1].strip())


def replay_screen_output(
    *,
    output: Output,
    transcript: Transcript,
    color_depth: ColorDepth,
    is_vt: bool,
) -> None:
    """Replay the transcript to the main terminal screen preserving color fidelity."""
    if is_vt and is_truecolor_terminal(color_depth):
        text = transcript.replay_text()
        if text:
            output.write_raw(text)
            output.flush()
        return
    frags: Fragments = []
    for line in transcript.logical_lines():
        frags.extend(line)
        frags.append(("", "\n"))
    if frags:
        from prompt_toolkit.shortcuts import print_formatted_text

        print_formatted_text(FormattedText(frags), end="", output=output)


def build_rich_console(file: IO[str], *, width: int, height: int | None = None) -> Console:
    """Create a Rich Console configured for Penna's color mode and terminal dimensions."""
    from rich.console import Console

    no_color = no_color_enabled()
    return Console(
        file=file,
        force_terminal=True,
        color_system=None if no_color else "truecolor",
        no_color=no_color,
        legacy_windows=False,
        highlight=False,
        width=width,
        height=height,
    )


def render_activity_bar(
    *,
    width: int,
    state: AppState,
    spin: int,
    spec: SpinnerSpec,
    encoding: str,
    now: float,
    interruptible: bool,
    interrupt_hint: str,
    memory_labels: Sequence[str] = (),
) -> Fragments:
    """Render the live activity bar or an empty fragment list when idle."""
    if state.activity is None:
        return []
    return activity_fragments(
        max(1, width),
        activity=state.activity,
        tools=state.tools,
        request_started=state.request_started,
        spin=spin,
        spec=spec,
        encoding=encoding,
        now=now,
        interruptible=interruptible,
        interrupt_hint=interrupt_hint,
        memory_labels=memory_labels,
    )


def compose_rule_fragments(
    *,
    transcript: Transcript,
    state: AppState,
    buf: Buffer,
) -> Fragments:
    """Assemble the composer divider line fragments from transcript and store state."""
    at_bottom = transcript.at_bottom()
    return rule_fragments(
        width=transcript.width,
        at_bottom=at_bottom,
        position=(0, 0) if at_bottom else transcript.position(),
        pending_approvals=state.pending_approvals,
        unseen_output=state.unseen_output,
        tally=history_tally(buf),
    )


def compose_hint_fragments(
    *,
    notice: str,
    starting_up: bool,
    has_status: bool,
    in_footer: bool,
    focus: Focus,
    empty_input: bool,
    footer_visible_rows: int,
    footer_selectable_fn: object,
    get_footer_selectable: Callable[[], Sequence[object]],
    live_background_count: Callable[[], int] | None,
) -> Fragments:
    """Assemble the footer hint line fragments using active focus and dock state."""
    active = focus == Focus.COMPOSER and not notice and not in_footer and not (starting_up and not has_status)
    bg_count = max(0, int(live_background_count())) if active and live_background_count is not None else 0
    selectable_count = len(get_footer_selectable()) if active and empty_input and footer_selectable_fn is not None else None
    return hint_fragments(
        notice=notice,
        starting_up=starting_up,
        has_status=has_status,
        in_footer=in_footer,
        focus=focus,
        empty_input=empty_input,
        footer_visible_rows=footer_visible_rows,
        footer_selectable_rows=selectable_count,
        background_active_count=bg_count,
    )


def apply_select_mode_toggle(app: Application[object], enabled: bool, mouse_filter: Filter) -> tuple[bool, str]:
    """Toggle terminal mouse capture for F2 native selection mode and return `(new_enabled, notice)`."""
    app.mouse_support = mouse_filter
    app.renderer.mouse_support = mouse_filter
    if enabled:
        app.output.enable_mouse_support()
        app.renderer._mouse_support_enabled = True
        notice = "已恢復滑鼠捲動模式（按 F2 切換原生選取）"
    else:
        app.output.disable_mouse_support()
        app.renderer._mouse_support_enabled = False
        notice = "已切換為原生選取模式：可用滑鼠拖曳複製文字（再按 F2 恢復滾輪捲動）"
    app.output.flush()
    return enabled, notice


def handle_btw_overlay_escape(overlay: BtwOverlayState | None) -> tuple[bool, str | None]:
    """Cancel an active /btw overlay or dismiss a finished one; returns `(handled, notice)`."""
    if overlay is None:
        return False, None
    if overlay.is_active:
        overlay.cancel()
        return True, "已取消側問（/btw）"
    return True, None
