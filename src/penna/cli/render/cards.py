"""Transcript card projection, spill-to-disk, and Rich card renderers."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console
from rich.text import Text

from penna.cli.render.primitives import (
    AGENT_DOT_STYLE,
    CARD_STATE_STYLE,
    THINKING_STYLE,
    fmt_n,
    fmt_s,
    glyph,
    safe,
)
from penna.cli.render.tools import (
    classify_result,
    extract_tool_meta,
    fmt_tool_args,
    is_cut,
    output_lines,
    result_rows,
    semantic_summary,
    semantic_summary_for,
    short_model_label,
    strip_diff_headers,
    tool_head,
    tool_style,
)
from penna.cli.theme import current_theme
from penna.cli.tui_state import AgentCard, ArtifactCard, Card, ThinkingCard, ToolCard
from penna.config.defaults import int_constant
from penna.runtime.subagent.transcript import TimelineSnapshot, ToolItem
from penna.utils import events as ev
from penna.utils.private_files import PRIVATE_DIR_MODE
from penna.utils.temp_files import PRIVATE_TEMP_MODE


def spill_output(content: str, *, spills_dir: Path | None = None) -> str:
    """Write oversized output into ``spills_dir`` (0600), returning empty string when unavailable."""
    if spills_dir is None:
        return ""
    try:
        spills_dir.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
        for _ in range(10):
            path = spills_dir / f"card-{secrets.token_hex(8)}.txt"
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


def spill_if_needed(
    content: str,
    is_diff: bool = False,
    *,
    output_path: str = "",
    spills_dir: Path | None = None,
    cache: dict[tuple[str, str, int], str] | None = None,
    cache_key: tuple[str, str, int] | None = None,
) -> str:
    """Reuse ``output_path`` or write oversized output into ``spills_dir``, caching per (agent_id, call_id, len)."""
    if cache is not None and cache_key is not None and cache_key in cache:
        return cache[cache_key]
    if not content or len(output_lines(content, is_diff)) <= int_constant("CARD_EXPANDED_LINES"):
        path = ""
    elif output_path:
        path = output_path
    else:
        path = spill_output(content, spills_dir=spills_dir)
    if cache is not None and cache_key is not None:
        cache[cache_key] = path
    return path


_MAX_SPILLED_PREVIEW_LINES = 16
_MAX_SPILLED_PREVIEW_CHARS = 2048


def compact_spilled_preview(
    content: str,
    is_diff: bool,
    spill_path: str,
    *,
    keep_tail: bool = False,
) -> tuple[str, int, int]:
    """Return ``(preview, total_chars, total_lines)`` when output has been spilled to disk.

    If ``spill_path`` is empty, returns ``(content, 0, 0)`` untouched.
    """
    if not spill_path or not content:
        return content, 0, 0
    total_chars = len(content)
    lines = output_lines(content, is_diff)
    total_lines = len(lines)
    if total_chars <= _MAX_SPILLED_PREVIEW_CHARS and total_lines <= _MAX_SPILLED_PREVIEW_LINES:
        return content, 0, 0
    head_lines = lines[:_MAX_SPILLED_PREVIEW_LINES]
    if keep_tail and total_lines > _MAX_SPILLED_PREVIEW_LINES:
        tail_lines = lines[-2:]
        preview = "\n".join(head_lines) + "\n…\n" + "\n".join(tail_lines)
    else:
        preview = "\n".join(head_lines)
    if len(preview) > _MAX_SPILLED_PREVIEW_CHARS:
        if keep_tail and lines:
            tail = lines[-1][:256]
            head_cap = max(0, _MAX_SPILLED_PREVIEW_CHARS - len(tail) - 3)
            preview = preview[:head_cap] + "\n…\n" + tail
        else:
            preview = preview[:_MAX_SPILLED_PREVIEW_CHARS]
    return preview, total_chars, total_lines


def _read_spill_head(spill_path: str, max_lines: int, is_diff: bool) -> list[str] | None:
    """Read up to ``max_lines`` from a spilled temp file on demand for expanded cards."""
    if not spill_path or max_lines <= 0:
        return None
    collected: list[str] = []
    # Read a couple of extra lines in case diff headers are stripped.
    read_cap = max_lines + (6 if is_diff else 0)
    try:
        with open(spill_path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                collected.append(raw.rstrip("\r\n"))
                if len(collected) >= read_cap:
                    break
    except OSError:
        return None
    if not collected:
        return None
    return strip_diff_headers(collected) if is_diff else collected


def tool_item_to_card(
    item: ToolItem,
    *,
    agent_id: str = "",
    workdir: Path | None = None,
    spills_dir: Path | None = None,
    spill_cache: dict[tuple[str, str, int], str] | None = None,
) -> ToolCard:
    """Project a runtime ToolItem (including coalesced Read sub-items) into a renderable ToolCard."""
    if item.coalesced:
        subs = tuple(
            tool_item_to_card(sub, agent_id=agent_id, workdir=workdir, spills_dir=spills_dir, spill_cache=spill_cache)
            for sub in item.coalesced
        )
        return ToolCard(
            id=item.id,
            name=item.name,
            agent="lead",
            args_summary="",
            state=item.state,
            content="",
            is_diff=False,
            duration_s=item.duration_s,
            coalesced=subs,
            coalesced_total=item.coalesced_total or len(subs),
        )
    summary = fmt_tool_args(item.name, item.args, workdir=workdir)
    meta = extract_tool_meta(item.name, item.args)
    if item.state in ("success", "error"):
        content, is_diff = classify_result(
            ev.ToolResult(
                tool_call_id=item.call_id,
                name=item.name,
                content=item.content,
                is_error=item.is_error,
                duration_s=item.duration_s or 0.0,
                output_path=item.output_path,
            )
        )
        key = (agent_id, item.call_id, len(content)) if agent_id or item.call_id else None
        spill_path = spill_if_needed(
            content,
            is_diff,
            output_path=item.output_path,
            spills_dir=spills_dir,
            cache=spill_cache,
            cache_key=key,
        )
        sem = (semantic_summary_for(item.name, content, is_error=item.is_error, meta=meta) or "") if spill_path else ""
        preview, total_chars, total_lines = compact_spilled_preview(content, is_diff, spill_path)
    else:
        preview, is_diff, spill_path, total_chars, total_lines, sem = item.content, False, "", 0, 0, ""
    return ToolCard(
        id=item.id,
        name=item.name,
        agent="lead",
        args_summary=summary,
        state=item.state,
        content=preview,
        is_diff=is_diff,
        duration_s=item.duration_s,
        spill_path=spill_path,
        meta=meta,
        total_chars=total_chars,
        total_lines=total_lines,
        summary=sem,
    )


def timeline_tool_cards(
    snapshot: TimelineSnapshot,
    *,
    agent_id: str = "",
    workdir: Path | None = None,
    spills_dir: Path | None = None,
    spill_cache: dict[tuple[str, str, int], str] | None = None,
) -> tuple[ToolCard, ...]:
    """Extract structured ToolCards from a SubagentTimeline snapshot for inline AgentCard expansion."""
    return tuple(
        tool_item_to_card(item, agent_id=agent_id, workdir=workdir, spills_dir=spills_dir, spill_cache=spill_cache)
        for item in snapshot.items
        if isinstance(item, ToolItem)
    )


def _coalesced_card_text(console: Console, card: ToolCard, expanded: bool, *, preview_lines: int | None,
                         diff_lines: int | None) -> Text:
    subs = card.coalesced
    total_files = max(len(subs), card.coalesced_total)
    _, name_style = tool_style(card.name)
    t = Text()
    t.append(glyph(console, "⏺") + " ", style=CARD_STATE_STYLE[card.state])
    who = "" if card.agent == "lead" else f"[{card.agent}] "
    t.append(f"{who}{card.name} {total_files} files", style=name_style)
    if card.state in ("success", "error") and card.duration_s and card.duration_s > 0:
        t.append(f" ({fmt_s(card.duration_s)})", style="dim")

    if not expanded:
        paths = [s.args_summary or (s.meta.file_path if s.meta else "") for s in subs]
        paths = [p for p in paths if p]
        extra = total_files - len(paths[:3])
        preview = ", ".join(paths[:3]) + (f" +{extra}" if extra > 0 else "")
        running_n = sum(1 for s in subs if s.state == "running")
        error_n = sum(1 for s in subs if s.state == "error")
        lead = f"  {glyph(console, '⎿')} "
        if running_n > 0:
            detail = f"{preview} · 執行中 {running_n}/{total_files}" if preview else f"執行中 {running_n}/{total_files}"
            style = "dim"
        elif error_n > 0:
            detail = f"{safe(console, '✗ ')}{error_n} 個失敗" + (f" · {preview}" if preview else "")
            style = "red"
        elif card.state == "canceled":
            detail = f"已中斷 · {preview}" if preview else "已中斷"
            style = "dim"
        else:
            detail = preview or f"已讀取 {total_files} 個檔案"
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
    if omitted > 0 or total_files > len(subs):
        t.append(f"\n  {glyph(console, '…')} 另 {omitted} 行未顯示（共 {total_files} 個檔案）", style="dim")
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
        total_lines = card.total_lines or len(lines)
        total_chars = card.total_chars or len(card.content)
        summary = card.summary or semantic_summary(card)
        cut = summary is not None or total_lines > (diff_lines if card.is_diff else preview_lines)
        error = card.state == "error"
        if expanded and cut:
            cap = int_constant("CARD_EXPANDED_LINES")
            display_lines = lines
            if card.spill_path and total_lines > len(lines) and len(lines) < cap:
                disk_lines = _read_spill_head(card.spill_path, cap, card.is_diff)
                if disk_lines is not None:
                    display_lines = disk_lines
            hint = "（Ctrl+O 收合）"
            if total_lines > cap and card.spill_path:
                hint = f"（Ctrl+O 收合）· 完整輸出已存至 {card.spill_path}（/pager 檢視）"
            body, more = result_rows(console, display_lines, is_diff=card.is_diff, is_error=error, limit=cap,
                                     chars=total_chars, left_out="另 {n} 行未顯示", hint=hint)
            if more is None and total_lines > cap:
                more = (
                    f"    {glyph(console, '…')} 另 {total_lines - cap} 行未顯示（共 {fmt_n(total_chars)} 字）{hint}",
                    "dim",
                )
            more = more or (f"    {glyph(console, '…')} 已全部展開（共 {fmt_n(total_chars)} 字）（Ctrl+O 收合）", "dim")
        elif summary is not None:
            body = [(f"  {glyph(console, '⎿')} {summary}（Ctrl+O 展開）", "dim")]
            more = None
        else:
            body, more = result_rows(console, lines, is_diff=card.is_diff, is_error=error, chars=total_chars,
                                     limit=diff_lines if card.is_diff else preview_lines, hint="（Ctrl+O 展開）")
            if more is None and total_lines > (diff_lines if card.is_diff else preview_lines):
                lim = diff_lines if card.is_diff else preview_lines
                more = (
                    f"    {glyph(console, '…')} 另 {total_lines - lim} 行（共 {fmt_n(total_chars)} 字）（Ctrl+O 展開）",
                    "dim",
                )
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


def agent_status_text(card: AgentCard) -> str:
    """區塊第二行（⎿ 之後）：執行中是目前活動；背景是管理提示；結束是「完成（12 次工具 · 34.5k tokens · 1m 3s）」。"""
    if card.status == "running":
        if card.background:
            act = card.activity or "思考中"
            base = f"背景執行中 · {act}（/jobs 管理 · Ctrl+O 展開）"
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
        for k in card.children:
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
        total_res_lines = card.result_total_lines or len(result_lines)
        total_res_chars = card.result_total_chars or len(card.result)
        display_res = result_lines
        if card.spill_path and total_res_lines > len(result_lines) and len(result_lines) < result_budget:
            disk_lines = _read_spill_head(card.spill_path, result_budget, False)
            if disk_lines is not None:
                display_res = disk_lines
        for i, res_line in enumerate(display_res[:result_budget]):
            prefix = "    ■ " if i == 0 else "      "
            out_lines.append(Text(prefix + res_line, style="dim"))
        if total_res_lines > result_budget:
            spill_hint = f" · 完整輸出已存至 {card.spill_path}（/pager 檢視）" if card.spill_path else ""
            out_lines.append(
                Text(
                    f"    {glyph(console, '…')} 另 {total_res_lines - result_budget} 行報告未顯示（共 {fmt_n(total_res_chars)} 字）{spill_hint}",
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


_ARTIFACT_REVIEW_PILLS: dict[str, tuple[str, str]] = {
    "pending_review": ("待審閱", "yellow"),
    "approved": ("已核准", "green"),
    "changes_requested": ("需修改", "red"),
}


@dataclass(frozen=True, slots=True)
class _TaskVisual:
    icon: str
    style: str


_DEFAULT_TASK_VISUAL = _TaskVisual("?", "#94a3b8")
_TASK_VISUALS: dict[str, _TaskVisual] = {
    "pending": _TaskVisual("☐", "#94a3b8"),
    "in_progress": _TaskVisual("◼", "#c084fc"),
    "completed": _TaskVisual("✓", "#34d399"),
    "blocked": _TaskVisual("⊘", "#fbbf24"),
    "cancelled": _TaskVisual("×", "#64748b"),
    "needs_attention": _TaskVisual("!", "#fbbf24"),
}


@dataclass(frozen=True, slots=True)
class _TaskEntry:
    task_id: str
    subject: str
    status: str
    owner: str
    created: bool


@dataclass(slots=True)
class TaskBatch:
    """Coalesced batch of consecutive TaskChanged events for one agent."""

    card_id: str | None
    agent: str
    entries: dict[str, _TaskEntry] = field(default_factory=dict)

    def add(self, e: ev.TaskChanged) -> None:
        prev = self.entries.get(e.task_id)
        if prev is None:
            self.entries[e.task_id] = _TaskEntry(
                task_id=e.task_id,
                subject=e.subject,
                status=e.status,
                owner=e.owner,
                created=(e.action == "created"),
            )
            return
        self.entries[e.task_id] = _TaskEntry(
            task_id=e.task_id,
            subject=e.subject or prev.subject,
            status=e.status,
            owner=e.owner,
            created=prev.created or (e.action == "created"),
        )


def _short_task_subject(subject: str, limit: int = 24) -> str:
    clean = " ".join(subject.split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def _format_id_range(entries: list[_TaskEntry], dash: str) -> str:
    if entries and all(item.task_id.isdigit() for item in entries):
        nums = sorted(int(item.task_id) for item in entries)
        if nums == list(range(nums[0], nums[0] + len(nums))):
            return f"（#{nums[0]}{dash}#{nums[-1]}）"
        shown = ", ".join(f"#{n}" for n in nums[:3])
        return f"（{shown}{'…' if len(nums) > 3 else ''}）"
    shown = ", ".join(f"#{item.task_id}" for item in entries[:3])
    return f"（{shown}{'…' if len(entries) > 3 else ''}）"


def render_task_batch(con: Console, batch: TaskBatch) -> Text:
    """Render a compact single-line summary for a batch of TaskChanged events."""
    entries = list(batch.entries.values())
    prefix = "" if batch.agent == "lead" else f"[{batch.agent}] "
    line = Text()
    line.append(safe(con, f"{glyph(con, '·')} {prefix}Tasks · "), style="dim")
    if len(entries) == 1:
        item = entries[0]
        owner = f"（{item.owner}）" if item.owner and item.status == "in_progress" else ""
        if item.created and item.status == "pending":
            line.append(safe(con, f"新增任務 + #{item.task_id} {item.subject}"), style="#94a3b8")
        else:
            vis = _TASK_VISUALS.get(item.status, _DEFAULT_TASK_VISUAL)
            line.append(safe(con, f"{glyph(con, vis.icon)} #{item.task_id} {item.subject}{owner}"), style=vis.style)
        return line

    if all(item.created and item.status == "pending" for item in entries):
        line.append(safe(con, f"新增 {len(entries)} 項{_format_id_range(entries, glyph(con, '–'))}"), style="#94a3b8")
        return line

    if len(entries) == 2 and {entries[0].status, entries[1].status} == {"completed", "in_progress"}:
        done_item, active_item = (
            (entries[0], entries[1]) if entries[0].status == "completed" else (entries[1], entries[0])
        )
        done_vis = _TASK_VISUALS["completed"]
        active_vis = _TASK_VISUALS["in_progress"]
        owner = f"（{active_item.owner}）" if active_item.owner else ""
        line.append(
            safe(con, f"{glyph(con, done_vis.icon)} #{done_item.task_id} {_short_task_subject(done_item.subject)}"),
            style=done_vis.style,
        )
        line.append(safe(con, f" {glyph(con, '→')} "), style="dim")
        line.append(
            safe(con, f"{glyph(con, active_vis.icon)} #{active_item.task_id} {_short_task_subject(active_item.subject)}{owner}"),
            style=active_vis.style,
        )
        return line

    for idx, item in enumerate(entries[:3]):
        if idx:
            line.append(safe(con, " · "), style="dim")
        if item.created and item.status == "pending":
            line.append(safe(con, f"+ #{item.task_id} {_short_task_subject(item.subject, 18)}"), style="#94a3b8")
        else:
            vis = _TASK_VISUALS.get(item.status, _DEFAULT_TASK_VISUAL)
            line.append(
                safe(con, f"{glyph(con, vis.icon)} #{item.task_id} {_short_task_subject(item.subject, 18)}"),
                style=vis.style,
            )
    if len(entries) > 3:
        line.append(safe(con, f" +{len(entries) - 3}"), style="dim")
    return line


def _fmt_artifact_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{max(0, size_bytes)} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def artifact_card_text(card: ArtifactCard, *, width: int | None = None) -> Text:
    """Render a compact inline Transcript Card for a created or updated session Artifact."""
    theme = current_theme()
    t = Text()
    t.append("◆ ", style=f"bold {theme.accent}")
    t.append(f"Artifact {card.artifact_id} v{card.version}", style=f"bold {theme.accent}")
    t.append(" · ", style="dim")
    t.append(card.title, style="bold")
    t.append(f" · {card.kind}/{card.format} · {_fmt_artifact_size(card.size_bytes)}", style="dim")
    pill = _ARTIFACT_REVIEW_PILLS.get(card.review_state)
    if pill is not None:
        label, style = pill
        t.append(" · ", style="dim")
        t.append(f"[{label}]", style=f"bold {style}")
    summary = " ".join(card.summary.split())
    if summary:
        max_sum = max(20, width - 6) if (width is not None and width > 10) else 120
        if len(summary) > max_sum:
            summary = summary[: max_sum - 1] + "…"
        t.append(f"\n  ⎿ {summary}", style="dim")
    t.append(f"\n  /artifact {card.artifact_id}", style="dim")
    return t


def is_collapsible(card: Card, preview_lines: int | None = None, diff_lines: int | None = None) -> bool:
    if isinstance(card, AgentCard):
        return True
    if isinstance(card, ThinkingCard):
        return card.done and bool(card.text.strip()) and not card.omitted
    if isinstance(card, ArtifactCard):
        return False
    if len(card.coalesced) >= 2:
        return True
    return is_cut(card, preview_lines, diff_lines)
