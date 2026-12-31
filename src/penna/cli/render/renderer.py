"""Stateful terminal Renderer and runtime event dispatch table."""

from __future__ import annotations

import time
import weakref
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TypeVar

from rich.console import Console
from rich.text import Text

from penna.cli.panels.agent import fmt_clock, fmt_tokens
from penna.cli.render.cards import (
    TaskBatch,
    agent_text,
    artifact_card_text,
    card_text,
    compact_spilled_preview,
    is_collapsible,
    render_task_batch,
    spill_if_needed,
    spill_output,
    thinking_text,
    timeline_tool_cards,
)
from penna.cli.render.markdown_stream import StreamingMarkdownBuffer
from penna.cli.render.primitives import (
    STOP_LABELS,
    THINKING_PUT_INTERVAL_S,
    context_level,
    diagnostic_warning,
    fmt_k,
    fmt_n,
    fmt_s,
    glyph,
    is_diagnostic_warning,
    safe,
    usage_bar,
)
from penna.cli.render.tools import (
    classify_result,
    extract_tool_meta,
    fmt_tool_args,
    output_lines,
    result_rows,
    semantic_summary_for,
    tool_head,
)
from penna.cli.theme import current_theme
from penna.cli.tui_state import (
    MAX_CARDS,
    Activity,
    AgentCard,
    AgentState,
    AppState,
    AppStateStore,
    ArtifactCard,
    Card,
    CardState,
    RunningTool,
    ThinkingCard,
    ToolCard,
    ToolMeta,
    cancel_running,
    idle,
    put_card,
    toggle_expand_all,
)
from penna.config.defaults import int_constant
from penna.model.pricing import format_cost_usd
from penna.runtime.subagent.transcript import TimelineSnapshot
from penna.utils import events as ev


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


_TASK_TOOLS = frozenset({"TaskCreate", "TaskUpdate", "TaskList", "TaskGet"})
_MAX_AGENT_SPILL_CACHE = 256


def _fmt_memory_changes(created: Sequence[str], updated: Sequence[str], deleted: Sequence[str]) -> str:
    groups = (("新增", created), ("更新", updated), ("刪除", deleted))
    if len(created) + len(updated) + len(deleted) <= 3:
        return "、".join(f"{verb} {', '.join(items)}" for verb, items in groups if items)
    return "、".join(f"{verb} {len(items)} 則" for verb, items in groups if items)


def _doing(
    state: AppState,
    label: str,
    now: float,
    *,
    retry_until: float | None = None,
    thinking_chars: int = 0,
    thinking_started: float | None = None,
    thinking_omitted: bool = False,
) -> AppState:
    """now 來自 Renderer._clock()：和 request_started、RunningTool.started 用同一個時鐘。"""
    nxt = Activity(
        label,
        retry_until=retry_until,
        thinking_chars=thinking_chars,
        thinking_started=thinking_started,
        thinking_omitted=thinking_omitted,
    )
    if state.activity == nxt:
        return state
    started = state.request_started if state.request_started is not None else now
    return replace(state, activity=nxt, request_started=started)


class Renderer:
    def __init__(self, console: Console | None = None, *,
                 window: int | Callable[[], int] = 0, context_fn: Callable[[], int] | None = None,
                 thresholds_fn: Callable[[], tuple[int, int] | None] | None = None,
                 status_fn: Callable[[], Text | None] | None = None,
                 on_event: Callable[[ev.Event], None] | None = None,
                 ui_store: AppStateStore | None = None,
                 result_preview_lines: int | None = None,
                 diff_preview_lines: int | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 workdir: Path | None = None,
                 spills_dir: Path | None = None,
                 is_remote: bool = False,
                 remote_cwd: str | None = None,
                 show_turn_telemetry: bool = False,
                 thinking_display: str = "collapsed",
                 coalesce_consecutive_reads: bool = True,
                 stream_markdown: bool | None = None):
        self.console = console or Console(highlight=False)
        self.answer_console: Console | None = None      # 有值：模型的回覆文字寫到這裡（-p 的 stdout），其餘照常寫 console
        self.thresholds_fn = thresholds_fn
        self._result_preview_lines = result_preview_lines
        self._diff_preview_lines = diff_preview_lines
        self._window = window
        self.context_fn = context_fn
        self.status_fn = status_fn
        self.workdir = Path(workdir) if workdir is not None else None
        self.spills_dir: Path | None = Path(spills_dir) if spills_dir is not None else None
        self.is_remote = bool(is_remote)
        self.remote_cwd = remote_cwd
        self.show_turn_telemetry = bool(show_turn_telemetry)
        self.thinking_display = thinking_display
        self.coalesce_consecutive_reads = bool(coalesce_consecutive_reads)
        self._stream_markdown = stream_markdown
        self._md_stream = StreamingMarkdownBuffer()
        self._md_live_key: str | None = None
        self._md_line_seq = 0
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
        self._agent_timeline_fn: Callable[[str], TimelineSnapshot | None] | None = None
        self._agent_registry: object | None = None
        self._unsub_agent_registry: Callable[[], None] | None = None
        self._agent_spill_cache: dict[tuple[str, str, int], str] = {}
        self._task_batch: TaskBatch | None = None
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
    def agent_timeline_fn(self) -> Callable[[str], TimelineSnapshot | None] | None:
        return self._agent_timeline_fn

    @agent_timeline_fn.setter
    def agent_timeline_fn(self, fn: Callable[[str], TimelineSnapshot | None] | None) -> None:
        if self._unsub_agent_registry is not None:
            self._unsub_agent_registry()
            self._unsub_agent_registry = None
        self._agent_registry = None
        self._agent_timeline_fn = fn
        owner = getattr(fn, "__self__", None)
        add_listener = getattr(owner, "add_listener", None)
        snapshot = getattr(owner, "snapshot", None)
        if owner is not None and callable(add_listener) and callable(snapshot):
            self._agent_registry = owner
            self_ref = weakref.ref(self)
            owner_ref = weakref.ref(owner)

            def _on_registry_change() -> None:
                renderer = self_ref()
                reg = owner_ref()
                if renderer is not None and reg is not None:
                    renderer._sync_agent_cards_from_registry(reg)

            unsub = add_listener(_on_registry_change)
            if callable(unsub):
                self._unsub_agent_registry = unsub

    @staticmethod
    def _is_queued_meta_segment(segment: str) -> bool:
        low = segment.strip().casefold()
        return low.startswith("queued (") or low == "queued"

    @classmethod
    def _has_queued_meta_note(cls, meta_note: str) -> bool:
        return bool(meta_note) and any(cls._is_queued_meta_segment(p) for p in meta_note.split(" · "))

    @classmethod
    def _strip_queued_meta_note(cls, meta_note: str) -> str:
        if not meta_note:
            return ""
        kept = [p.strip() for p in meta_note.split(" · ") if p.strip() and not cls._is_queued_meta_segment(p)]
        return " · ".join(kept)

    def sync_agent_card_status(
        self,
        name: str,
        status: str,
        *,
        activity: str = "",
        blocked_reason: str = "",
    ) -> None:
        """Sync live subagent status onto its AgentCard and clear stale queue warnings once running."""
        if self.card_sink is None:
            return
        card = self._agent_card(name)
        if card is None or card.status != "running":
            return
        if status == "running" and not blocked_reason:
            new_meta = self._strip_queued_meta_note(card.meta_note)
            new_activity = activity or ("思考中" if card.activity in ("排隊中", "待機中", "等待主代理回覆") else card.activity)
            if new_meta != card.meta_note or new_activity != card.activity:
                self._set_card(replace(card, activity=new_activity, meta_note=new_meta))
        elif status == "idle":
            new_meta = self._strip_queued_meta_note(card.meta_note)
            new_activity = activity or "待機中"
            if new_meta != card.meta_note or new_activity != card.activity:
                self._set_card(replace(card, activity=new_activity, meta_note=new_meta))
        elif status == "queued":
            new_activity = activity or "排隊中"
            if new_activity != card.activity:
                self._set_card(replace(card, activity=new_activity))

    def _sync_agent_cards_from_registry(self, registry: object) -> None:
        if self.card_sink is None or not self._agent_cards:
            return
        snapshot_fn = getattr(registry, "snapshot", None)
        if not callable(snapshot_fn):
            return
        rows = snapshot_fn(pause_eviction=True)
        if not isinstance(rows, Sequence):
            return
        for row in rows:
            name = getattr(row, "name", "")
            if not isinstance(name, str) or name not in self._agent_cards:
                continue
            status = getattr(row, "status", "")
            activity = getattr(row, "activity", "")
            blocked_reason = getattr(row, "blocked_reason", "")
            if isinstance(status, str):
                self.sync_agent_card_status(
                    name,
                    status,
                    activity=activity if isinstance(activity, str) else "",
                    blocked_reason=blocked_reason if isinstance(blocked_reason, str) else "",
                )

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
        dur = fmt_s(e.duration_s)
        if self.card_sink is not None and not self.show_turn_telemetry:
            if e.stop_reason == "end_turn":
                line.append(" · ", style="dim")
                if dur:
                    line.append(dur, style="#94a3b8")
                else:
                    line.append(f"{e.turns} 輪", style="#a5b4fc")
            else:
                if e.turns:
                    line.append(" · ", style="dim")
                    line.append(f"{e.turns} 輪", style="#a5b4fc")
                if dur:
                    line.append(" · ", style="dim")
                    line.append(dur, style="#94a3b8")
                if e.stop_reason != "interrupted":
                    line.append(f" · {e.stop_reason}", style="#fbbf24")
            self.console.print(line, soft_wrap=True)
            return
        line.append(" · ", style="dim")
        line.append(f"{e.turns} 輪", style="#a5b4fc")
        if u.get("prompt_tokens") or u.get("completion_tokens"):
            line.append(" · ", style="dim")
            line.append(fmt_k(u.get("prompt_tokens", 0)), style="#7dd3fc")
            line.append(" in / ", style="dim")
            line.append(fmt_k(u.get("completion_tokens", 0)), style="#c084fc")
            line.append(" out", style="dim")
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

    def _markdown_streaming_enabled(self) -> bool:
        if self._stream_markdown is not None:
            return self._stream_markdown
        return self.answer_console is None and (self.card_sink is not None or self.console.is_terminal)

    def _emit_markdown_lines(self, lines: list[Text]) -> None:
        if not lines:
            return
        if self._on_status_line:
            if self.console.is_terminal:
                self.console.file.write("\x1b[2K\r")
            self._on_status_line = False
        target = self.answer_console or self.console
        for line in lines:
            target.print(line, end="\n", soft_wrap=True)
        self._mid_line = False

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
        self._reset_task_batch()
        self.end_stream()
        self.console.print(Text(safe(self.console, text), style=style), soft_wrap=True)

    def note(self, text: str, style: str = "dim") -> None:
        self._line(text, style)

    def _g(self, ch: str) -> str:
        return glyph(self.console, ch)

    def _show_card(self, card: Card) -> None:
        if self.card_sink is None:
            return
        expanded = self.ui_store.get().expand_all
        if isinstance(card, ThinkingCard):
            text = thinking_text(self.console, card, expanded, mode=self.thinking_display)
        elif isinstance(card, AgentCard):
            log: list[str] | None = None
            if expanded and self.agent_timeline_fn is not None:
                snap = self.agent_timeline_fn(card.name)
                if snap is not None:
                    if not card.children:
                        kids = timeline_tool_cards(
                            snap,
                            agent_id=card.name,
                            workdir=None if self.is_remote else self.workdir,
                            spills_dir=self.spills_dir,
                            spill_cache=self._agent_spill_cache,
                        )
                        if kids:
                            card = replace(card, children=kids)
                    if snap.final_result and len(snap.final_result) > (card.result_total_chars or len(card.result)):
                        spill_path = spill_if_needed(
                            snap.final_result,
                            False,
                            output_path=card.spill_path,
                            spills_dir=self.spills_dir,
                            cache=self._agent_spill_cache,
                            cache_key=(card.name, "__final__", len(snap.final_result)),
                        )
                        final_spill = spill_path or card.spill_path
                        preview, r_chars, r_lines = compact_spilled_preview(
                            snap.final_result, False, final_spill, keep_tail=True
                        )
                        card = replace(
                            card,
                            result=preview,
                            spill_path=final_spill,
                            result_total_chars=r_chars,
                            result_total_lines=r_lines,
                        )
                elif self.agent_log_fn is not None:
                    log = self.agent_log_fn(card.name)
            elif expanded and self.agent_log_fn is not None:
                log = self.agent_log_fn(card.name)
            text = agent_text(self.console, card, expanded, log=log, preview_lines=self.result_preview_lines,
                              diff_lines=self.diff_preview_lines)
        elif isinstance(card, ArtifactCard):
            text = artifact_card_text(card, width=self.console.width)
        else:
            text = card_text(self.console, card, expanded, preview_lines=self.result_preview_lines,
                             diff_lines=self.diff_preview_lines)
        self.card_sink(card.id, text)

    def _evict_stale_agent_caches(self) -> None:
        if self._agent_cards:
            live_ids = {c.id for c in self.ui_store.get().cards}
            stale_names = [name for name, cid in self._agent_cards.items() if cid not in live_ids]
            for name in stale_names:
                self._agent_cards.pop(name, None)
            if stale_names and self._agent_spill_cache:
                stale_set = set(stale_names)
                for key in [k for k in self._agent_spill_cache if k[0] in stale_set]:
                    self._agent_spill_cache.pop(key, None)
        while len(self._agent_spill_cache) > _MAX_AGENT_SPILL_CACHE:
            self._agent_spill_cache.pop(next(iter(self._agent_spill_cache)))

    def _set_card(self, card: Card) -> None:
        self.ui_store.update(put_card(card))
        if (
            (self._agent_cards and len(self.ui_store.get().cards) >= MAX_CARDS)
            or len(self._agent_spill_cache) > _MAX_AGENT_SPILL_CACHE
        ):
            self._evict_stale_agent_caches()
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
            subs: tuple[ToolCard, ...] = (prev_sub, new_sub)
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
                spill_path = self.maybe_spill(title, content, is_diff, output_path=e.output_path)
                sem = (semantic_summary_for(e.name, content, is_error=e.is_error, meta=sub.meta) or "") if spill_path else ""
                preview, total_chars, total_lines = compact_spilled_preview(content, is_diff, spill_path)
                updated_subs.append(replace(
                    sub, state=state, content=preview, is_diff=is_diff, progress="",
                    duration_s=e.duration_s, spill_path=spill_path,
                    total_chars=total_chars, total_lines=total_lines, summary=sem,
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
        summary = fmt_tool_args(
            e.name,
            e.args,
            workdir=None if self.is_remote else self.workdir,
            is_remote=self.is_remote,
            remote_cwd=self.remote_cwd,
        )
        meta = extract_tool_meta(e.name, e.args)
        self._card_seq += 1
        kid = ToolCard(f"tool{self._card_seq}", e.name, "lead", summary, meta=meta)   # 區塊標題已經是 agent 名，不再加 [name]
        self._child_calls[e.id] = (e.agent, kid.id)
        self._set_card(
            replace(
                parent,
                activity=f"執行 {e.name}",
                meta_note=self._strip_queued_meta_note(parent.meta_note),
                children=(*parent.children, kid),
            )
        )
        return True

    def maybe_spill(
        self,
        title: str,
        content: str,
        is_diff: bool = False,
        *,
        output_path: str = "",
    ) -> str:
        if len(output_lines(content, is_diff)) <= int_constant("CARD_EXPANDED_LINES"):
            return ""
        path = output_path or spill_output(content, spills_dir=self.spills_dir)
        if path:
            self.last_spill = (title, path)
        return path

    def _child_result(self, e: ev.ToolResult) -> bool:
        found = self._child_calls.pop(e.tool_call_id, None)
        parent = self._agent_card(found[0]) if found is not None else None
        if found is None or parent is None:
            return False
        content, is_diff = classify_result(e)
        spill_path = self.maybe_spill(f"[{found[0]}] {e.name}", content, is_diff, output_path=e.output_path)
        preview, total_chars, total_lines = compact_spilled_preview(content, is_diff, spill_path)
        kids = tuple(
            replace(
                k, state="error" if e.is_error else "success", content=preview, is_diff=is_diff,
                progress="", duration_s=e.duration_s, spill_path=spill_path,
                total_chars=total_chars, total_lines=total_lines,
                summary=(semantic_summary_for(e.name, content, is_error=e.is_error, meta=k.meta) or "") if spill_path else "",
            )
            if k.id == found[1]
            else k
            for k in parent.children
        )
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
        self._agent_spill_cache.clear()
        self._task_batch = None
        self._kind = None
        self._thinking_chars = 0
        self._thinking_id = None
        self._thinking_parts = []
        self._thinking_started_at = None
        self._thinking_omitted = False
        self._md_stream.reset()
        self._md_live_key = None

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
        status: AgentState = "done" if ok else "stopped" if e.stop_reason in ("interrupted", "killed") else "failed"
        label = STOP_LABELS.get(e.stop_reason, e.stop_reason) if not ok else "完成"
        result = card.result or e.result_preview
        spill_path = card.spill_path
        r_chars = card.result_total_chars
        r_lines = card.result_total_lines
        if result and not spill_path:
            spill_path = self.maybe_spill(card.title or card.name, result, False)
            result, r_chars, r_lines = compact_spilled_preview(result, False, spill_path, keep_tail=True)
        self._set_card(replace(card, status=status, activity="", summary=" · ".join(meta), label=label,
                               result=result, spill_path=spill_path,
                               meta_note=self._strip_queued_meta_note(card.meta_note),
                               result_total_chars=r_chars, result_total_lines=r_lines))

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
        if self._md_stream.has_pending or self._md_stream.in_fence:
            flushed = self._md_stream.flush()
            if flushed and self._md_live_key is not None and self.card_sink is not None:
                self.card_sink(self._md_live_key, flushed[0])
                self._md_live_key = None
                self._emit_markdown_lines(flushed[1:])
            else:
                self._emit_markdown_lines(flushed)
        self._md_live_key = None
        self._md_stream.reset()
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
            if isinstance(e, (ev.TurnStart, ev.ThinkingDelta, ev.TextDelta)):
                self.sync_agent_card_status(e.agent, "running")
            return
        handler = _EVENT_HANDLERS.get(type(e))
        if handler is not None:
            handler(self, e)

    def _on_thinking_delta(self, e: ev.ThinkingDelta) -> None:
        self._last_read_card_id = None
        self._reset_task_batch()
        now = self._clock()
        entered = self._kind != "thinking"
        if entered:
            self.end_stream()
            self._kind = "thinking"
            self._thinking_started_at = now
            self._thinking_omitted = False
            self._thinking_put_at = float("-inf")
            if self.thinking_display != "hidden" and self.card_sink is not None:
                self._card_seq += 1
                self._thinking_id = f"think{self._card_seq}"
        if self.thinking_display == "hidden":
            if entered:
                self.ui_store.update(lambda s: _doing(s, "思考中", now, thinking_started=now))
            return
        if self._thinking_started_at is None:
            self._thinking_started_at = now
        started = self._thinking_started_at
        changed = False
        if e.text:
            self._thinking_omitted = False
            self._thinking_chars += len(e.text)
            self._thinking_parts.append(e.text)
            changed = True
        elif e.omitted and self._thinking_chars == 0:
            self._thinking_omitted = True
            changed = True
        if entered or (changed and now - self._thinking_put_at >= THINKING_PUT_INTERVAL_S):
            self._thinking_put_at = now
            chars = self._thinking_chars
            omitted = self._thinking_omitted
            self.ui_store.update(
                lambda s: _doing(
                    s,
                    "思考中",
                    now,
                    thinking_chars=chars,
                    thinking_started=started,
                    thinking_omitted=omitted,
                )
            )

    def _on_text_delta(self, e: ev.TextDelta) -> None:
        self._last_read_card_id = None
        self._reset_task_batch()
        if self._kind != "text":
            self.end_stream()
            self._kind = "text"
            self.ui_store.update(lambda s: _doing(s, "回覆中", self._clock()))
        if self._markdown_streaming_enabled():
            lines = self._md_stream.feed(e.text)
            if self.card_sink is not None:
                if lines:
                    if self._md_live_key is not None:
                        self.card_sink(self._md_live_key, lines[0])
                        self._md_live_key = None
                        self._emit_markdown_lines(lines[1:])
                    else:
                        self._emit_markdown_lines(lines)
                pending = self._md_stream.pending.replace("\r", "")
                if pending:
                    if self._md_live_key is None:
                        self._md_line_seq += 1
                        self._md_live_key = f"md{self._md_line_seq}"
                    self.card_sink(self._md_live_key, Text(pending))
            elif lines:
                self._emit_markdown_lines(lines)
        else:
            self._w(e.text)

    def _on_tool_call(self, e: ev.ToolCall) -> None:
        if self._child_call(e):
            return
        if e.name not in _TASK_TOOLS:
            self._reset_task_batch()
        self.end_stream()
        started = self._clock()
        tool = RunningTool(e.id, e.name, e.agent, started=started)
        self.ui_store.update(lambda s: _doing(replace(s, tools=(*(t for t in s.tools if t.id != e.id), tool)),
                                              f"執行 {self._prefix(e.agent)}{e.name}", started))
        summary = fmt_tool_args(
            e.name,
            e.args,
            workdir=None if self.is_remote else self.workdir,
            is_remote=self.is_remote,
            remote_cwd=self.remote_cwd,
        )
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
                        spill_path = self.maybe_spill(acard.title or acard.name, e.content, False, output_path=e.output_path)
                        preview, r_chars, r_lines = compact_spilled_preview(e.content, False, spill_path, keep_tail=True)
                        self._set_card(replace(
                            acard, status="failed", activity="", label="失敗",
                            result=preview, spill_path=spill_path, meta_note=meta_note,
                            result_total_chars=r_chars, result_total_lines=r_lines,
                        ))
                    elif meta_note != acard.meta_note:
                        is_queued = self._has_queued_meta_note(meta_note) or "state=queued" in e.content
                        new_activity = "排隊中" if is_queued and acard.activity == "思考中" else acard.activity
                        self._set_card(replace(acard, activity=new_activity, meta_note=meta_note))
                        if is_queued and self._agent_registry is not None:
                            self._sync_agent_cards_from_registry(self._agent_registry)
                else:
                    full_body = self._extract_agent_report_body(e.content) or e.content
                    spill_path = self.maybe_spill(
                        acard.title or acard.name, full_body, False, output_path=e.output_path
                    ) or acard.spill_path
                    preview, r_chars, r_lines = compact_spilled_preview(full_body, False, spill_path, keep_tail=True)
                    if acard.status == "running":
                        updated_card = replace(
                            acard,
                            result=preview,
                            spill_path=spill_path,
                            meta_note=meta_note,
                            result_total_chars=r_chars,
                            result_total_lines=r_lines,
                            status="failed" if e.is_error else "done",
                            activity="",
                            label="失敗" if e.is_error else "完成",
                        )
                    else:
                        updated_card = replace(
                            acard,
                            result=preview,
                            spill_path=spill_path,
                            meta_note=meta_note,
                            result_total_chars=r_chars,
                            result_total_lines=r_lines,
                        )
                    self._set_card(updated_card)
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
            spill_path = self.maybe_spill(title, content, is_diff, output_path=e.output_path)
            card_summary = (
                (semantic_summary_for(e.name, content, is_error=e.is_error, meta=card.meta) or "")
                if spill_path else ""
            )
            preview, total_chars, total_lines = compact_spilled_preview(content, is_diff, spill_path)
            self._set_card(replace(card, state=state, content=preview, is_diff=is_diff, progress="",
                                   duration_s=e.duration_s, spill_path=spill_path,
                                   total_chars=total_chars, total_lines=total_lines, summary=card_summary))
        else:
            if e.name not in _TASK_TOOLS:
                self._reset_task_batch()
            self.end_stream()
            tool_meta = self._inline_meta_by_call_id.pop(e.tool_call_id, None)
            spill_path = self.maybe_spill(f"{self._prefix(e.agent)}{e.name}", content, is_diff, output_path=e.output_path)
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
            self._set_card(
                replace(
                    parent,
                    activity=f"等待確認 {e.tool}",
                    meta_note=self._strip_queued_meta_note(parent.meta_note),
                )
            )
        self._line(f"? {self._prefix(e.agent)}{e.tool} 需要確認：{e.reason}", "yellow")

    def _on_permission_decision(self, e: ev.PermissionDecision) -> None:
        if e.verdict == "deny" and e.source != "user":
            allow = "；".join(f"/allow {r}" for r in e.rules)
            self._line(f"· 已拒絕 {self._prefix(e.agent)}{e.tool}：{e.reason}" + (f"。要放行：{allow}" if allow else ""), "red dim")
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

    def _set_agent_compaction_note(self, agent: str, note: str) -> None:
        if self.card_sink is not None and (parent := self._agent_card(agent)) is not None:
            self._set_card(
                replace(
                    parent,
                    compaction_note=note,
                    meta_note=self._strip_queued_meta_note(parent.meta_note),
                )
            )

    def _on_compaction_started(self, e: ev.CompactionStarted) -> None:
        if e.agent != "lead":
            self._set_agent_compaction_note(e.agent, "壓縮中...")
            return
        what = {"clear": "清除舊的工具輸出", "swap": "換上背景寫好的摘要"}.get(e.kind, "摘要對話")
        why = "伺服器回報上下文超長，" if e.reason == "overflow" else ""
        self._line(f"· {why}上下文約 {fmt_k(e.tokens_before)} tokens，{what}中…", "#a78bfa")

    def _on_compaction_done(self, e: ev.CompactionDone) -> None:
        not_applied = e.tokens_after >= e.tokens_before
        if e.agent != "lead":
            note = (
                "壓縮未套用"
                if not_applied
                else f"壓縮 {fmt_k(e.tokens_before)} → {fmt_k(e.tokens_after)}"
            )
            self._set_agent_compaction_note(e.agent, note)
            return
        if not_applied:
            detail = f"：{e.detail}" if e.detail else ""
            self._line(f"⚠ 脈絡壓縮未套用（{fmt_k(e.tokens_before)} tokens）{detail}", "yellow")
        else:
            self._line(f"· 上下文已壓縮：{fmt_k(e.tokens_before)} → {fmt_k(e.tokens_after)} tokens"
                       + (f"（{e.detail}）" if e.detail else ""), "#a78bfa")
        if self.on_status_stale is not None:
            self.on_status_stale()
        else:
            self.print_status(inline=True)

    def _on_sidecar_started(self, e: ev.SidecarStarted) -> None:
        if e.agent != "lead":
            self._set_agent_compaction_note(e.agent, "背景摘要中...")
            return
        self._line(f"· 上下文約 {fmt_k(e.tokens_before)} tokens，背景開始寫摘要（涵蓋前 {e.snapshot} 則訊息），對話照常進行", "#a78bfa")
        self._status_stale()

    def _on_sidecar_ready(self, e: ev.SidecarReady) -> None:
        if e.agent != "lead":
            self._set_agent_compaction_note(e.agent, "背景摘要已就緒")
            return
        self._line(f"· 背景摘要已就緒（寫了 {e.seconds:.0f} 秒）：到換手點時直接換上", "#a78bfa")
        self._status_stale()

    def _on_sidecar_failed(self, e: ev.SidecarFailed) -> None:
        if e.agent != "lead":
            self._set_agent_compaction_note(e.agent, "背景摘要失敗")
            return
        self._line(f"⚠ 背景摘要失敗：{e.error}；到換手點時改為同步摘要", "yellow")
        self._status_stale()

    def _on_sidecar_waiting(self, e: ev.SidecarWaiting) -> None:
        if e.agent != "lead":
            self._set_agent_compaction_note(e.agent, "等待背景摘要...")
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

    def _reset_task_batch(self) -> None:
        batch = self._task_batch
        if batch is None:
            return
        self._task_batch = None
        if batch.card_id is None and batch.entries:
            self.end_stream()
            self.console.print(render_task_batch(self.console, batch), soft_wrap=True)

    def _on_task_changed(self, e: ev.TaskChanged) -> None:
        self.end_stream()
        batch = self._task_batch
        if batch is None or batch.agent != e.agent:
            self._reset_task_batch()
            card_id: str | None = None
            if self.card_sink is not None:
                self._card_seq += 1
                card_id = f"task{self._card_seq}"
            batch = TaskBatch(card_id=card_id, agent=e.agent)
            self._task_batch = batch
        batch.add(e)
        if batch.card_id is not None and self.card_sink is not None:
            self.card_sink(batch.card_id, render_task_batch(self.console, batch))
        if self.console.is_terminal:
            self.print_status(inline=True)

    def _on_subagent_spawned(self, e: ev.SubagentSpawned) -> None:
        if self.card_sink is not None:
            self._last_read_card_id = None
            self._reset_task_batch()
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
        self._md_stream.reset()
        self._md_live_key = None
        self._line("· 上面這段回覆不完整，已作廢", "dim")
        self.ui_store.update(lambda s: _doing(s, "重送中", self._clock()))

    def _on_steering_injected(self, e: ev.SteeringInjected) -> None:
        preview = e.text.replace("\n", " ")[:80]
        self._line(f"· 已注入你的中途指示：{preview}", "cyan")

    def _on_inbox_updated(self, _e: ev.InboxUpdated) -> None:
        return

    def _on_subagent_idle(self, e: ev.SubagentIdle) -> None:
        if e.reason == "question":
            label = "等待主代理回覆"
        elif e.reason == "waiting":
            label = "等待中"
        else:
            label = "待機中"
        self.sync_agent_card_status(e.name, "idle", activity=label)
        wt = f" · worktree={e.worktree_id}" if e.worktree_id else ""
        self._line(f"◇ 子 agent {e.name} {label}（{e.turns} 輪{wt}）", "dim")
        self._status_stale()

    def _on_subagent_question(self, e: ev.SubagentQuestion) -> None:
        preview = " ".join(e.question.split())[:100]
        self.sync_agent_card_status(e.name, "idle", activity="等待主代理回覆")
        self._line(f"? 子 agent {e.name} 提問：{preview}", "yellow")
        self._status_stale()

    def _on_barrier_registered(self, e: ev.BarrierRegistered) -> None:
        targets = ", ".join(e.targets) if e.targets else e.barrier_id
        self._line(f"· 等待屏障已建立：{e.barrier_id}（{targets}）", "dim")

    def _on_barrier_resolved(self, e: ev.BarrierResolved) -> None:
        state = "已取消" if e.cancelled else "已完成"
        detail = f"：{e.summary.splitlines()[0][:80]}" if e.summary else ""
        self._line(f"· 等待屏障 {e.barrier_id} {state}{detail}", "dim" if e.cancelled else "cyan")

    def _on_artifact_written(self, e: ev.ArtifactWritten) -> None:
        self._last_read_card_id = None
        self._reset_task_batch()
        self.end_stream()
        card = ArtifactCard(
            id=f"artifact:{e.artifact_id}",
            artifact_id=e.artifact_id,
            title=e.title,
            kind=e.kind,
            format=e.format,
            version=e.version,
            summary=e.summary,
            size_bytes=e.size_bytes,
            review_state=e.review_state,
            created=e.created,
        )
        if self.card_sink is not None:
            self._set_card(card)
        else:
            self.ui_store.update(put_card(card))
            self.console.print(artifact_card_text(card, width=self.console.width), soft_wrap=True)
        self._status_stale()

    def _on_artifact_updated(self, e: ev.ArtifactUpdated) -> None:
        if e.action == "review_changed" and self.card_sink is not None:
            existing = next(
                (
                    c
                    for c in reversed(self.ui_store.get().cards)
                    if isinstance(c, ArtifactCard) and c.artifact_id == e.artifact_id
                ),
                None,
            )
            if existing is not None:
                self._set_card(replace(existing, review_state=e.review_state))
        self._status_stale()

    def _on_memory_selected(self, e: ev.MemorySelected) -> None:
        if e.agent != "lead" or not e.memories:
            return
        shown = [n for m in e.memories if (n := m.get("slug") or m.get("name") or m.get("path") or "")]
        label = ", ".join(shown[:3]) + (f" +{len(shown) - 3}" if len(shown) > 3 else "")
        method = f" · {e.method}" if e.method else ""
        detail = f": {label}" if label else ""
        self._line(f"· MemoryRecall({len(e.memories)} 則{detail}{method})", "dim")

    def _on_memory_extracted(self, e: ev.MemoryExtracted) -> None:
        if e.agent != "lead" or not (e.created or e.updated or e.deleted):
            return
        self._line(f"· MemoryExtract({_fmt_memory_changes(e.created, e.updated, e.deleted)})", "dim")

    def _on_memory_consolidated(self, e: ev.MemoryConsolidated) -> None:
        if e.agent != "lead" or not (e.updated or e.deleted):
            return
        self._line(f"· MemoryConsolidate({_fmt_memory_changes((), e.updated, e.deleted)})", "dim")

    def _on_notice(self, e: ev.Notice) -> None:
        if is_diagnostic_warning(e.text):
            self._last_read_card_id = None
            self._reset_task_batch()
            self.end_stream()
            self.console.print(diagnostic_warning(e.text, console=self.console), soft_wrap=True)
        else:
            self._line(f"· {e.text}", "dim")

    def _on_turn_start(self, _e: ev.TurnStart) -> None:
        self._last_read_card_id = None
        self._reset_task_batch()
        self.ui_store.update(lambda s: _doing(s, "處理中", self._clock()))

    def _on_turn_end(self, e: ev.TurnEnd) -> None:
        self._reset_task_batch()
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
        self._reset_task_batch()
        self.end_stream()
        self._line(f"✗ {e.message}", "bold red")
        self._line("· 已保留已收到的內容與輸入草稿，可直接重送或輸入新指示", "dim")

    def _on_done(self, e: ev.Done) -> None:
        self._last_read_card_id = None
        self._reset_task_batch()
        self.end_stream()
        self.ui_store.update(idle)
        self._cancel_running_cards()
        self._done_summary(e)
        self.print_status(inline=self.console.is_terminal)


_EventT = TypeVar("_EventT", bound=ev.Event)


def _handler_entry(
    event_type: type[_EventT],
    fn: Callable[[Renderer, _EventT], None],
) -> tuple[type[ev.Event], Callable[[Renderer, ev.Event], None]]:
    def _dispatch(renderer: Renderer, event: ev.Event) -> None:
        if isinstance(event, event_type):
            fn(renderer, event)

    return event_type, _dispatch


_EVENT_HANDLERS: dict[type[ev.Event], Callable[[Renderer, ev.Event], None]] = dict([
    _handler_entry(ev.ThinkingDelta, Renderer._on_thinking_delta),
    _handler_entry(ev.TextDelta, Renderer._on_text_delta),
    _handler_entry(ev.ToolCall, Renderer._on_tool_call),
    _handler_entry(ev.ToolResult, Renderer._on_tool_result),
    _handler_entry(ev.PermissionRequest, Renderer._on_permission_request),
    _handler_entry(ev.PermissionDecision, Renderer._on_permission_decision),
    _handler_entry(ev.ToolProgress, Renderer._on_tool_progress),
    _handler_entry(ev.RepetitionWarning, Renderer._on_repetition_warning),
    _handler_entry(ev.BackgroundJobDone, Renderer._on_background_job_done),
    _handler_entry(ev.MonitorEvent, Renderer._on_monitor_event),
    _handler_entry(ev.CompactionStarted, Renderer._on_compaction_started),
    _handler_entry(ev.CompactionDone, Renderer._on_compaction_done),
    _handler_entry(ev.SidecarStarted, Renderer._on_sidecar_started),
    _handler_entry(ev.SidecarReady, Renderer._on_sidecar_ready),
    _handler_entry(ev.SidecarFailed, Renderer._on_sidecar_failed),
    _handler_entry(ev.SidecarWaiting, Renderer._on_sidecar_waiting),
    _handler_entry(ev.HookRan, Renderer._on_hook_ran),
    _handler_entry(ev.TaskChanged, Renderer._on_task_changed),
    _handler_entry(ev.SubagentSpawned, Renderer._on_subagent_spawned),
    _handler_entry(ev.SubagentBackgrounded, Renderer._on_subagent_backgrounded),
    _handler_entry(ev.SubagentFinished, Renderer._on_subagent_finished),
    _handler_entry(ev.WorktreeCreated, Renderer._on_worktree_created),
    _handler_entry(ev.WorktreeRemoved, Renderer._on_worktree_removed),
    _handler_entry(ev.ModelRetry, Renderer._on_model_retry),
    _handler_entry(ev.StreamRestart, Renderer._on_stream_restart),
    _handler_entry(ev.SteeringInjected, Renderer._on_steering_injected),
    _handler_entry(ev.InboxUpdated, Renderer._on_inbox_updated),
    _handler_entry(ev.SubagentIdle, Renderer._on_subagent_idle),
    _handler_entry(ev.SubagentQuestion, Renderer._on_subagent_question),
    _handler_entry(ev.BarrierRegistered, Renderer._on_barrier_registered),
    _handler_entry(ev.BarrierResolved, Renderer._on_barrier_resolved),
    _handler_entry(ev.ArtifactWritten, Renderer._on_artifact_written),
    _handler_entry(ev.ArtifactUpdated, Renderer._on_artifact_updated),
    _handler_entry(ev.MemorySelected, Renderer._on_memory_selected),
    _handler_entry(ev.MemoryExtracted, Renderer._on_memory_extracted),
    _handler_entry(ev.MemoryConsolidated, Renderer._on_memory_consolidated),
    _handler_entry(ev.Notice, Renderer._on_notice),
    _handler_entry(ev.TurnStart, Renderer._on_turn_start),
    _handler_entry(ev.TurnEnd, Renderer._on_turn_end),
    _handler_entry(ev.Error, Renderer._on_error),
    _handler_entry(ev.Done, Renderer._on_done),
])
