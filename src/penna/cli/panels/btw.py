"""Ephemeral, dismissible streaming overlay state and renderer for /btw side questions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from prompt_toolkit.utils import get_cwidth

from penna.cli.theme import current_theme

BtwStatus = Literal["waiting", "streaming", "done", "error", "cancelled"]
Fragments = list[tuple[str, str]]

BTW_WAITING_TEXT = "等待可用 slot（Esc 取消）"
BTW_DEFAULT_MAX_BODY_ROWS = 8

_STATUS_LABELS: dict[BtwStatus, str] = {
    "waiting": "等待可用 slot…",
    "streaming": "串流中…",
    "done": "完成",
    "error": "錯誤",
    "cancelled": "已取消",
}


def format_btw_subtitle(model_label: str, *, cache_reused: bool = False) -> str:
    """Build a consistent metadata subtitle for /btw overlays and non-fullscreen sections."""
    parts: list[str] = []
    if model_label:
        parts.append(f"節點：{model_label}")
    if cache_reused:
        parts.append("前綴快取")
    parts.append("唯讀，未寫入主對話")
    return " · ".join(parts)


def _head_fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if get_cwidth(text) <= width:
        return text
    if width == 1:
        return "…"
    out: list[str] = []
    used = 0
    for ch in text:
        cw = get_cwidth(ch)
        if used + cw > width - 1:
            break
        out.append(ch)
        used += cw
    return "".join(out) + "…"


def _wrap_text(text: str, width: int) -> list[str]:
    cap = max(8, width)
    wrapped: list[str] = []
    for raw_line in text.splitlines() or [""]:
        if not raw_line:
            wrapped.append("")
            continue
        cur: list[str] = []
        used = 0
        for ch in raw_line:
            cw = get_cwidth(ch)
            if used + cw > cap and cur:
                wrapped.append("".join(cur))
                cur = []
                used = 0
            cur.append(ch)
            used += cw
        wrapped.append("".join(cur))
    return wrapped


def _pad_cell_row(text: str, width: int) -> str:
    return text + " " * max(0, width - get_cwidth(text))


@dataclass
class BtwOverlayState:
    """Mutable ephemeral state for a live /btw side-question overlay above the composer."""

    question: str
    status: BtwStatus = "waiting"
    text: str = ""
    model_label: str = ""
    cache_reused: bool = False
    error: str = ""
    cancel_fn: Callable[[], None] | None = None

    @property
    def is_active(self) -> bool:
        return self.status in ("waiting", "streaming")

    @property
    def is_terminal(self) -> bool:
        return self.status in ("done", "error", "cancelled")

    def cancel(self) -> None:
        """Cancel this /btw request without touching the main conversation turn."""
        if not self.is_active:
            return
        cb, self.cancel_fn = self.cancel_fn, None
        self.status = "cancelled"
        if cb is not None:
            cb()

    def _body_lines(self, inner_w: int, max_body_rows: int) -> tuple[list[tuple[str, str]], int]:
        limit = max(1, max_body_rows)
        if self.status == "waiting" and not self.text:
            return [("dim", BTW_WAITING_TEXT)], 0
        if self.status == "error":
            lines = _wrap_text(self.error or "側問執行失敗", inner_w)
            clipped = max(0, len(lines) - limit)
            return [(f"fg:{current_theme().status_error}", ln) for ln in lines[:limit]], clipped
        if self.status == "cancelled" and not self.text:
            return [("dim", "已取消")], 0
        lines = _wrap_text(self.text, inner_w)
        if len(lines) <= limit:
            return [("", ln) for ln in lines], 0
        clipped = len(lines) - limit
        shown = lines[-limit:] if self.status == "streaming" else lines[:limit]
        return [("", ln) for ln in shown], clipped

    def render_fragments(self, width: int, *, max_body_rows: int = BTW_DEFAULT_MAX_BODY_ROWS) -> Fragments:
        """Render a bounded rounded-box overlay card fitting within ``width`` terminal cells."""
        total_w = max(24, width)
        inner_w = max(10, total_w - 4)
        t = current_theme()
        border_style = f"fg:{t.accent}" if self.is_active else f"fg:{t.rule}"

        status_label = _STATUS_LABELS[self.status]
        meta_parts = ["側問 /btw", status_label]
        if self.model_label:
            meta_parts.append(self.model_label)
        if self.cache_reused:
            meta_parts.append("前綴快取")
        title = " · ".join(meta_parts)
        hint = "Esc 取消" if self.is_active else "Esc / Enter / Space 關閉"
        hint_part = f" {hint} " if get_cwidth(title) + get_cwidth(hint) + 8 <= total_w else ""
        title_room = max(4, total_w - 4 - get_cwidth(hint_part))
        title_shown = _head_fit(title, title_room)
        fill_n = max(0, total_w - 4 - get_cwidth(title_shown) - get_cwidth(hint_part))

        status_style = (
            f"bold fg:{t.status_error}"
            if self.status == "error"
            else f"bold fg:{t.accent}"
            if self.is_active
            else f"fg:{t.fg_secondary}"
        )

        out: Fragments = [
            (border_style, "╭─ "),
            (status_style, title_shown),
            (border_style, " " + "─" * fill_n),
        ]
        if hint_part:
            out.append(("dim", hint_part))
        out.append((border_style, "╮"))

        q_line = _head_fit(f"Q: {' '.join(self.question.split())}", inner_w)
        out.extend([
            ("", "\n"),
            (border_style, "│ "),
            ("bold", _pad_cell_row(q_line, inner_w)),
            (border_style, " │"),
        ])

        body_rows, clipped = self._body_lines(inner_w, max_body_rows)
        if clipped > 0:
            note = (
                f"…（前略 {clipped} 行）"
                if self.status == "streaming"
                else f"…（已截斷 {clipped} 行）"
            )
            body_rows = (
                [("dim", note), *body_rows[1:]]
                if self.status == "streaming" and len(body_rows) > 1
                else [*body_rows[:-1], ("dim", note)]
                if len(body_rows) > 1
                else body_rows
            )

        for style, line in body_rows:
            shown = _head_fit(line, inner_w)
            out.extend([
                ("", "\n"),
                (border_style, "│ "),
                (style, _pad_cell_row(shown, inner_w)),
                (border_style, " │"),
            ])

        out.extend([
            ("", "\n"),
            (border_style, "╰" + "─" * (total_w - 2) + "╯"),
        ])
        return out
