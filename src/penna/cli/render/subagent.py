"""Rich card projection for SubagentTimeline snapshots (History Inspector detail subview)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from rich.console import Console
from rich.text import Text

from penna.cli.panels.common import Fragments, rich_lines
from penna.cli.render.cards import (
    agent_text,
    card_text,
    thinking_text,
    timeline_tool_cards,
    tool_item_to_card,
)
from penna.cli.render.primitives import STOP_LABELS, safe
from penna.cli.tui_state import AgentCard, ThinkingCard
from penna.runtime.subagent.transcript import (
    NestedAgentItem,
    NoticeItem,
    TextItem,
    ThinkingItem,
    TimelineSnapshot,
    ToolItem,
)

if TYPE_CHECKING:
    from rich.console import RenderableType

_NOTICE_STYLES = {
    "compaction": "#a78bfa",
    "permission": "yellow",
    "status": "dim",
    "report": "dim",
}


def _render_notice(console: Console, item: NoticeItem) -> Text:
    prefix = "✗ " if item.is_error else ("? " if item.kind == "permission" else "· ")
    style = "red" if item.is_error else _NOTICE_STYLES.get(item.kind, "dim")
    return Text(safe(console, prefix + item.text), style=style)


def _render_block(
    renderable: RenderableType,
    width: int,
) -> list[Fragments]:
    return rich_lines([renderable], width)


def _append_block(out: list[Fragments], block_lines: list[Fragments]) -> None:
    if not block_lines:
        return
    if out:
        out.append([("", "")])
    out.extend(block_lines)


def _last_text_item(snapshot: TimelineSnapshot) -> str | None:
    for item in reversed(snapshot.items):
        if isinstance(item, TextItem):
            return item.text
    return None


_FAILURE_STOPS = frozenset({"error", "doom_loop", "token_budget", "max_turns", "stop_blocked"})


def render_subagent_detail_lines(
    snapshot: TimelineSnapshot,
    width: int,
    *,
    expanded: bool,
    console: Console,
    agent_id: str = "",
    workdir: Path | None = None,
    spills_dir: Path | None = None,
    spill_cache: dict[tuple[str, str, int], str] | None = None,
    error: str = "",
) -> list[Fragments]:
    """Render a TimelineSnapshot into styled prompt_toolkit Fragment lines matching main transcript cards."""
    render_w = max(20, width - 2)
    out: list[Fragments] = []

    if snapshot.dropped_count > 0:
        notice = Text(safe(console, f"… 已省略前 {snapshot.dropped_count} 個早期項目"), style="dim")
        _append_block(out, _render_block(notice, render_w))

    for item in snapshot.items:
        if isinstance(item, ThinkingItem):
            tcard = ThinkingCard(
                id=item.id,
                chars=item.chars,
                text=item.text,
                done=item.done,
                duration_s=item.duration_s,
                omitted=item.chars == 0 and not item.text,
            )
            rendered = thinking_text(console, tcard, expanded=expanded)
            _append_block(out, _render_block(rendered, render_w))
        elif isinstance(item, TextItem):
            if item.text:
                _append_block(out, _render_block(Text(item.text), render_w))
        elif isinstance(item, ToolItem):
            card = tool_item_to_card(
                item,
                agent_id=agent_id,
                workdir=workdir,
                spills_dir=spills_dir,
                spill_cache=spill_cache,
            )
            rendered = card_text(console, card, expanded)
            _append_block(out, _render_block(rendered, render_w))
        elif isinstance(item, NestedAgentItem):
            acard = AgentCard(
                id=item.id,
                name=item.name,
                description=item.description,
                model=item.model,
                background=item.background,
                title=item.title,
                status=item.status,
                summary=item.summary,
                label=item.label,
                result=item.result,
            )
            rendered = agent_text(console, acard, expanded)
            _append_block(out, _render_block(rendered, render_w))
        elif isinstance(item, NoticeItem):
            rendered = _render_notice(console, item)
            _append_block(out, _render_block(rendered, render_w))

    final_text = snapshot.final_result
    stop_key = snapshot.final_stop or ""
    stop_label = STOP_LABELS.get(stop_key, stop_key) if stop_key else ""
    err_text = (snapshot.error or error).strip() if stop_key != "end_turn" else ""

    if final_text:
        last_text = _last_text_item(snapshot)
        if last_text is None or last_text.strip() != final_text.strip():
            is_fail = bool(err_text) or stop_key in _FAILURE_STOPS
            header_txt = f"■ 結束（{stop_label}）" if stop_label else "■ 結束"
            header = Text(safe(console, header_txt), style="bold red" if is_fail else "bold dim")
            block = _render_block(header, render_w)
            if err_text:
                block.extend(_render_block(Text(safe(console, f"✗ 失敗原因：{err_text}"), style="bold red"), render_w))
            block.extend(_render_block(Text(final_text), render_w))
            _append_block(out, block)
        elif err_text:
            err_header = f"✗ 失敗（{stop_label}）：{err_text}" if stop_label else f"✗ 失敗原因：{err_text}"
            _append_block(out, _render_block(Text(safe(console, err_header), style="bold red"), render_w))
    elif err_text:
        header_txt = f"✗ 失敗（{stop_label}）" if stop_label else "✗ 失敗"
        block = _render_block(Text(safe(console, header_txt), style="bold red"), render_w)
        block.extend(_render_block(Text(safe(console, err_text), style="red"), render_w))
        _append_block(out, block)

    return out


__all__ = [
    "render_subagent_detail_lines",
    "timeline_tool_cards",
]
