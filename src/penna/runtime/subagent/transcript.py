"""Runtime-agnostic structured timeline for subagent transcripts.

Captures streaming thinking/text deltas, tool calls (with ADR 0007 consecutive
Read coalescing), nested subagent spawns/completions, and compaction/permission
notices into a bounded, thread-safe snapshot log. Contains zero UI imports.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Literal

from penna.utils import events as ev
from penna.utils.humanize import fmt_tokens_si

MAX_TIMELINE_ITEMS = 200
MAX_COALESCED_ITEMS = 32
MAX_TOOL_ITEM_CONTENT_CHARS = 4096


def _bound_tool_content(content: str) -> str:
    if len(content) <= MAX_TOOL_ITEM_CONTENT_CHARS:
        return content
    return content[:MAX_TOOL_ITEM_CONTENT_CHARS] + f"\n… (truncated; {len(content)} chars total)"

ToolState = Literal["running", "success", "error", "canceled"]
AgentStatus = Literal["running", "done", "failed", "stopped"]
NoticeKind = Literal["compaction", "permission", "status", "report"]

_STOP_LABELS = {
    "end_turn": "完成",
    "interrupted": "已中斷",
    "killed": "已中斷",
    "stopped": "已停止",
    "max_turns": "達輪數上限",
    "token_budget": "達 token 預算",
    "hook_stop": "hook 要求停止",
    "stop_blocked": "on_stop hook 不放行",
    "error": "出錯",
}


@dataclass(frozen=True, slots=True)
class ThinkingItem:
    id: str
    text: str
    chars: int
    done: bool
    duration_s: float


@dataclass(frozen=True, slots=True)
class TextItem:
    id: str
    text: str
    done: bool


@dataclass(frozen=True, slots=True)
class ToolItem:
    id: str
    call_id: str
    name: str
    agent: str
    args: dict[str, Any]
    state: ToolState
    content: str
    is_error: bool
    duration_s: float | None
    output_path: str = ""
    coalesced: tuple[ToolItem, ...] = ()
    coalesced_total: int = 0


@dataclass(frozen=True, slots=True)
class NestedAgentItem:
    id: str
    name: str
    title: str
    description: str
    model: str
    background: bool
    status: AgentStatus
    summary: str
    label: str
    result: str


@dataclass(frozen=True, slots=True)
class NoticeItem:
    id: str
    kind: NoticeKind
    text: str
    is_error: bool = False


TimelineItem = ThinkingItem | TextItem | ToolItem | NestedAgentItem | NoticeItem


@dataclass(frozen=True, slots=True)
class TimelineSnapshot:
    items: tuple[TimelineItem, ...]
    version: int
    dropped_count: int
    final_stop: str = ""
    final_result: str = ""
    error: str = ""


def _fmt_k(n: int) -> str:
    return fmt_tokens_si(n)


def _fmt_clock(sec: float) -> str:
    s = max(0, int(sec))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    return f"{m}m {s}s" if m else f"{s}s"


def _aggregate_tool_group(group: ToolItem, subs: tuple[ToolItem, ...], *, total: int | None = None) -> ToolItem:
    if any(s.state == "running" for s in subs):
        state: ToolState = "running"
    elif any(s.state == "error" for s in subs):
        state = "error"
    elif all(s.state == "canceled" for s in subs):
        state = "canceled"
    else:
        state = "success"
    total_dur = sum((s.duration_s or 0.0) for s in subs if s.state in ("success", "error") and s.duration_s)
    duration_s = total_dur if state in ("success", "error") and total_dur > 0 else None
    is_error = any(s.is_error for s in subs)
    coalesced_total = max(len(subs), total if total is not None else group.coalesced_total)
    if len(subs) > MAX_COALESCED_ITEMS:
        subs = subs[-MAX_COALESCED_ITEMS:]
    return replace(group, state=state, is_error=is_error, duration_s=duration_s, coalesced=subs, coalesced_total=coalesced_total)


def _cancel_tool_item(item: ToolItem) -> tuple[ToolItem, bool]:
    changed = False
    subs = item.coalesced
    if subs:
        new_subs = []
        for s in subs:
            if s.state == "running":
                new_subs.append(replace(s, state="canceled"))
                changed = True
            else:
                new_subs.append(s)
        if changed:
            return _aggregate_tool_group(item, tuple(new_subs)), True
        if item.state == "running":
            return replace(item, state="canceled"), True
        return item, False
    if item.state == "running":
        return replace(item, state="canceled"), True
    return item, False


def _nested_finish_summary(e: ev.SubagentFinished) -> tuple[AgentStatus, str, str]:
    meta: list[str] = []
    if e.tool_calls:
        meta.append(f"{e.tool_calls} 次工具")
    total = e.prompt_tokens + e.completion_tokens
    if total:
        meta.append(f"{_fmt_k(total)} tokens")
    if e.duration_s:
        meta.append(_fmt_clock(e.duration_s))
    if e.stopped_jobs:
        meta.append(f"停掉背景任務 {', '.join(e.stopped_jobs)}")
    ok = e.stop_reason == "end_turn"
    status: AgentStatus = "done" if ok else "stopped" if e.stop_reason in ("interrupted", "killed", "stopped") else "failed"
    label = "完成" if ok else _STOP_LABELS.get(e.stop_reason, e.stop_reason)
    return status, label, " · ".join(meta)


class SubagentTimeline:
    """Thread-safe bounded timeline of structured items observed from one subagent."""

    def __init__(
        self,
        *,
        max_items: int = MAX_TIMELINE_ITEMS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._max_items = max(1, int(max_items))
        self._clock = clock
        self._items: list[TimelineItem] = []
        self._version = 0
        self._dropped_count = 0
        self._seq = 0
        self._final_stop = ""
        self._final_result = ""
        self._error = ""
        self._active_thinking_id: str | None = None
        self._active_thinking_idx: int | None = None
        self._active_thinking_started: float | None = None
        self._active_thinking_chunks: list[str] = []
        self._active_thinking_chars = 0
        self._active_thinking_duration = 0.0
        self._active_thinking_joined_len = 0
        self._active_thinking_dirty = False
        self._active_text_id: str | None = None
        self._active_text_idx: int | None = None
        self._active_text_chunks: list[str] = []
        self._active_text_joined_len = 0
        self._active_text_dirty = False
        self._attempt_stream_ids: list[str] = []

    def _clear_active_thinking(self) -> None:
        self._active_thinking_id = None
        self._active_thinking_idx = None
        self._active_thinking_started = None
        self._active_thinking_chunks.clear()
        self._active_thinking_chars = 0
        self._active_thinking_duration = 0.0
        self._active_thinking_joined_len = 0
        self._active_thinking_dirty = False

    def _clear_active_text(self) -> None:
        self._active_text_id = None
        self._active_text_idx = None
        self._active_text_chunks.clear()
        self._active_text_joined_len = 0
        self._active_text_dirty = False

    def _resolve_active_index(self, item_id: str | None, cached_idx: int | None) -> int | None:
        if item_id is None:
            return None
        if cached_idx is not None and 0 <= cached_idx < len(self._items) and self._items[cached_idx].id == item_id:
            return cached_idx
        return self._find_index(item_id)

    def _materialize_active_thinking(self) -> None:
        if not self._active_thinking_dirty or self._active_thinking_id is None:
            return
        idx = self._resolve_active_index(self._active_thinking_id, self._active_thinking_idx)
        if idx is None:
            self._clear_active_thinking()
            return
        self._active_thinking_idx = idx
        cur = self._items[idx]
        if not isinstance(cur, ThinkingItem) or cur.done:
            self._clear_active_thinking()
            return
        chunk_count = len(self._active_thinking_chunks)
        text = "".join(self._active_thinking_chunks) if self._active_thinking_joined_len != chunk_count else cur.text
        self._items[idx] = replace(
            cur,
            text=text,
            chars=self._active_thinking_chars,
            duration_s=self._active_thinking_duration,
        )
        self._active_thinking_joined_len = chunk_count
        self._active_thinking_dirty = False

    def _materialize_active_text(self) -> None:
        if not self._active_text_dirty or self._active_text_id is None:
            return
        idx = self._resolve_active_index(self._active_text_id, self._active_text_idx)
        if idx is None:
            self._clear_active_text()
            return
        self._active_text_idx = idx
        cur = self._items[idx]
        if not isinstance(cur, TextItem) or cur.done:
            self._clear_active_text()
            return
        chunk_count = len(self._active_text_chunks)
        text = "".join(self._active_text_chunks) if self._active_text_joined_len != chunk_count else cur.text
        self._items[idx] = replace(cur, text=text)
        self._active_text_joined_len = chunk_count
        self._active_text_dirty = False

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def _find_index(self, item_id: str | None) -> int | None:
        if item_id is None:
            return None
        for i in range(len(self._items) - 1, -1, -1):
            if self._items[i].id == item_id:
                return i
        return None

    def _finalize_thinking(self) -> bool:
        if self._active_thinking_id is None:
            return False
        idx = self._resolve_active_index(self._active_thinking_id, self._active_thinking_idx)
        started = self._active_thinking_started
        chars = self._active_thinking_chars
        duration = self._active_thinking_duration
        need_join = self._active_thinking_joined_len != len(self._active_thinking_chunks)
        chunks = list(self._active_thinking_chunks) if need_join else []
        self._clear_active_thinking()
        if idx is None:
            return False
        cur = self._items[idx]
        if not isinstance(cur, ThinkingItem) or cur.done:
            return False
        text = "".join(chunks) if need_join else cur.text
        dur = max(duration, max(0.0, self._clock() - started) if started is not None else 0.0)
        self._items[idx] = replace(cur, text=text, chars=chars, done=True, duration_s=dur)
        return True

    def _finalize_text(self) -> bool:
        if self._active_text_id is None:
            return False
        idx = self._resolve_active_index(self._active_text_id, self._active_text_idx)
        need_join = self._active_text_joined_len != len(self._active_text_chunks)
        chunks = list(self._active_text_chunks) if need_join else []
        self._clear_active_text()
        if idx is None:
            return False
        cur = self._items[idx]
        if not isinstance(cur, TextItem) or cur.done:
            return False
        text = "".join(chunks) if need_join else cur.text
        self._items[idx] = replace(cur, text=text, done=True)
        return True

    def _finalize_open(self) -> bool:
        c1 = self._finalize_thinking()
        c2 = self._finalize_text()
        return c1 or c2

    def _append_and_trim(self, item: TimelineItem) -> None:
        self._items.append(item)
        overflow = len(self._items) - self._max_items
        if overflow > 0:
            dropped = self._items[:overflow]
            del self._items[:overflow]
            self._dropped_count += overflow
            dropped_ids = {d.id for d in dropped}
            if self._active_thinking_id in dropped_ids:
                self._clear_active_thinking()
            elif self._active_thinking_idx is not None:
                self._active_thinking_idx -= overflow
            if self._active_text_id in dropped_ids:
                self._clear_active_text()
            elif self._active_text_idx is not None:
                self._active_text_idx -= overflow
            if self._attempt_stream_ids:
                self._attempt_stream_ids = [sid for sid in self._attempt_stream_ids if sid not in dropped_ids]

    def _handle_thinking_delta(self, e: ev.ThinkingDelta) -> bool:
        now = self._clock()
        self._finalize_text()
        if self._active_thinking_id is not None:
            idx = self._resolve_active_index(self._active_thinking_id, self._active_thinking_idx)
            if idx is not None:
                self._active_thinking_idx = idx
                cur = self._items[idx]
                if isinstance(cur, ThinkingItem) and not cur.done:
                    started = self._active_thinking_started if self._active_thinking_started is not None else now
                    chunk = e.text or ""
                    if chunk:
                        self._active_thinking_chunks.append(chunk)
                        self._active_thinking_chars += len(chunk)
                    self._active_thinking_duration = max(0.0, now - started)
                    self._active_thinking_dirty = True
                    return True
        if not e.text and not e.omitted:
            return False
        chunk = e.text or ""
        item_id = self._next_id("think")
        self._active_thinking_id = item_id
        self._active_thinking_started = now
        self._active_thinking_chunks = [chunk] if chunk else []
        self._active_thinking_chars = len(chunk)
        self._active_thinking_duration = 0.0
        self._active_thinking_joined_len = len(self._active_thinking_chunks)
        self._active_thinking_dirty = False
        self._attempt_stream_ids.append(item_id)
        self._append_and_trim(
            ThinkingItem(id=item_id, text=chunk, chars=len(chunk), done=False, duration_s=0.0)
        )
        self._active_thinking_idx = len(self._items) - 1
        return True

    def _handle_text_delta(self, e: ev.TextDelta) -> bool:
        if not e.text:
            return False
        self._finalize_thinking()
        if self._active_text_id is not None:
            idx = self._resolve_active_index(self._active_text_id, self._active_text_idx)
            if idx is not None:
                self._active_text_idx = idx
                cur = self._items[idx]
                if isinstance(cur, TextItem) and not cur.done:
                    self._active_text_chunks.append(e.text)
                    self._active_text_dirty = True
                    return True
        item_id = self._next_id("text")
        self._active_text_id = item_id
        self._active_text_chunks = [e.text]
        self._active_text_joined_len = 1
        self._active_text_dirty = False
        self._attempt_stream_ids.append(item_id)
        self._append_and_trim(TextItem(id=item_id, text=e.text, done=False))
        self._active_text_idx = len(self._items) - 1
        return True

    def _handle_stream_restart(self) -> bool:
        drop_ids = set(self._attempt_stream_ids)
        if self._active_thinking_id is not None:
            drop_ids.add(self._active_thinking_id)
        if self._active_text_id is not None:
            drop_ids.add(self._active_text_id)
        changed = False
        if drop_ids:
            before = len(self._items)
            self._items = [it for it in self._items if it.id not in drop_ids]
            changed = len(self._items) != before
        self._attempt_stream_ids.clear()
        self._clear_active_thinking()
        self._clear_active_text()
        return changed

    def _handle_tool_call(self, e: ev.ToolCall) -> bool:
        self._finalize_open()
        self._attempt_stream_ids.clear()
        new_item = ToolItem(
            id=self._next_id("tool"),
            call_id=e.id,
            name=e.name,
            agent=e.agent,
            args=dict(e.args or {}),
            state="running",
            content="",
            is_error=False,
            duration_s=None,
        )
        if e.name == "Read" and self._items:
            prev = self._items[-1]
            if isinstance(prev, ToolItem) and prev.name == "Read" and prev.state != "canceled":
                if prev.coalesced:
                    new_total = max(len(prev.coalesced), prev.coalesced_total) + 1
                    subs = (*prev.coalesced, new_item)
                else:
                    prev_sub = replace(prev, id=f"{prev.id}:0", coalesced=(), coalesced_total=0)
                    new_total = 2
                    subs = (prev_sub, new_item)
                self._items[-1] = _aggregate_tool_group(prev, subs, total=new_total)
                return True
        self._append_and_trim(new_item)
        return True

    def _handle_tool_result(self, e: ev.ToolResult) -> bool:
        state: ToolState = "error" if e.is_error else "success"
        dur = float(e.duration_s) if e.duration_s is not None else None
        bounded = _bound_tool_content(e.content)
        for i in range(len(self._items) - 1, -1, -1):
            item = self._items[i]
            if not isinstance(item, ToolItem):
                continue
            if item.coalesced:
                for j in range(len(item.coalesced) - 1, -1, -1):
                    sub = item.coalesced[j]
                    if sub.call_id == e.tool_call_id:
                        updated_sub = replace(
                            sub,
                            state=state,
                            content=bounded,
                            is_error=bool(e.is_error),
                            duration_s=dur,
                            output_path=e.output_path,
                        )
                        subs = (*item.coalesced[:j], updated_sub, *item.coalesced[j + 1:])
                        self._items[i] = _aggregate_tool_group(item, subs)
                        return True
            elif item.call_id == e.tool_call_id:
                self._items[i] = replace(
                    item,
                    state=state,
                    content=bounded,
                    is_error=bool(e.is_error),
                    duration_s=dur,
                    output_path=e.output_path,
                )
                return True
        return False

    def _handle_subagent_spawned(self, e: ev.SubagentSpawned) -> bool:
        self._finalize_open()
        self._attempt_stream_ids.clear()
        self._append_and_trim(
            NestedAgentItem(
                id=self._next_id("agent"),
                name=e.name,
                title=e.title or e.name,
                description=e.label or e.description,
                model=e.model,
                background=bool(e.background),
                status="running",
                summary="",
                label="",
                result="",
            )
        )
        return True

    def _handle_subagent_finished(self, e: ev.SubagentFinished) -> bool:
        status, label, summary = _nested_finish_summary(e)
        for i in range(len(self._items) - 1, -1, -1):
            item = self._items[i]
            if isinstance(item, NestedAgentItem) and item.name == e.name:
                result = e.result_preview if len(e.result_preview) >= len(item.result) else item.result
                self._items[i] = replace(
                    item,
                    status=status,
                    label=label,
                    summary=summary,
                    result=result,
                    model=e.model or item.model,
                    title=e.title or item.title,
                    description=e.description or item.description,
                )
                return True
        return False

    def observe(self, e: ev.Event) -> None:
        with self._lock:
            changed = False
            if isinstance(e, ev.ThinkingDelta):
                changed = self._handle_thinking_delta(e)
            elif isinstance(e, ev.TextDelta):
                changed = self._handle_text_delta(e)
            elif isinstance(e, ev.StreamRestart):
                changed = self._handle_stream_restart()
            elif isinstance(e, ev.ToolCall):
                changed = self._handle_tool_call(e)
            elif isinstance(e, ev.ToolResult):
                changed = self._handle_tool_result(e)
            elif isinstance(e, ev.SubagentSpawned):
                changed = self._handle_subagent_spawned(e)
            elif isinstance(e, ev.SubagentFinished):
                changed = self._handle_subagent_finished(e)
            elif isinstance(e, ev.CompactionStarted):
                self._append_and_trim(
                    NoticeItem(
                        id=self._next_id("notice"),
                        kind="compaction",
                        text=f"上下文壓縮中…（約 {_fmt_k(e.tokens_before)} tokens）",
                    )
                )
                changed = True
            elif isinstance(e, ev.CompactionDone):
                detail = f"（{e.detail}）" if e.detail else ""
                self._append_and_trim(
                    NoticeItem(
                        id=self._next_id("notice"),
                        kind="compaction",
                        text=f"壓縮 {_fmt_k(e.tokens_before)} → {_fmt_k(e.tokens_after)}{detail}",
                    )
                )
                changed = True
            elif isinstance(e, ev.PermissionRequest):
                text = f"等待核准 {e.tool}：{e.reason}" if e.tool else f"等待核准：{e.reason}"
                self._append_and_trim(
                    NoticeItem(id=self._next_id("notice"), kind="permission", text=text)
                )
                changed = True
            elif isinstance(e, ev.Error):
                changed = self._finalize_open()
                self._attempt_stream_ids.clear()
                msg = str(e.message or "").strip()
                if msg:
                    self._append_and_trim(
                        NoticeItem(id=self._next_id("notice"), kind="status", text=msg, is_error=True)
                    )
                    self._error = msg
                    changed = True
            elif isinstance(e, ev.Notice):
                msg = str(e.text or "").strip()
                if msg:
                    self._append_and_trim(
                        NoticeItem(id=self._next_id("notice"), kind="status", text=msg, is_error=False)
                    )
                    changed = True
            elif isinstance(e, ev.Done):
                changed = self._finalize_open()
                self._attempt_stream_ids.clear()
                if isinstance(e.terminal, ev.TerminalError):
                    msg = e.terminal.message.strip()
                    if msg and msg != self._error:
                        self._error = msg
                        changed = True
            elif isinstance(e, (ev.TurnStart, ev.TurnEnd)):
                changed = self._finalize_open()
                self._attempt_stream_ids.clear()
            if changed:
                self._version += 1

    def finish(self, status: str, stop_reason: str = "", final_result: str = "", reason: str = "") -> None:
        with self._lock:
            changed = self._finalize_open()
            self._attempt_stream_ids.clear()
            for i, item in enumerate(self._items):
                if isinstance(item, ToolItem):
                    updated, tool_changed = _cancel_tool_item(item)
                    if tool_changed:
                        self._items[i] = updated
                        changed = True
            if stop_reason and stop_reason != self._final_stop:
                self._final_stop = stop_reason
                changed = True
            if final_result and final_result != self._final_result:
                self._final_result = final_result
                changed = True
            clean_reason = reason.strip()
            if status == "done":
                if self._error:
                    self._error = ""
                    changed = True
            elif clean_reason and clean_reason != self._error:
                self._error = clean_reason
                changed = True
            if changed:
                self._version += 1

    def record_result(self, stop_reason: str, final_result: str) -> None:
        with self._lock:
            changed = False
            if stop_reason != self._final_stop:
                self._final_stop = stop_reason
                changed = True
            if final_result != self._final_result:
                self._final_result = final_result
                changed = True
            if stop_reason == "end_turn" and self._error:
                self._error = ""
                changed = True
            if changed:
                self._version += 1

    def snapshot(self) -> TimelineSnapshot:
        with self._lock:
            self._materialize_active_thinking()
            self._materialize_active_text()
            return TimelineSnapshot(
                items=tuple(self._items),
                version=self._version,
                dropped_count=self._dropped_count,
                final_stop=self._final_stop,
                final_result=self._final_result,
                error=self._error,
            )


__all__ = [
    "MAX_COALESCED_ITEMS",
    "MAX_TIMELINE_ITEMS",
    "MAX_TOOL_ITEM_CONTENT_CHARS",
    "NestedAgentItem",
    "NoticeItem",
    "SubagentTimeline",
    "TextItem",
    "ThinkingItem",
    "TimelineItem",
    "TimelineSnapshot",
    "ToolItem",
]
