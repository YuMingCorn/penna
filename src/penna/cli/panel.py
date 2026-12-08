from __future__ import annotations

import io
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rich.console import Console, RenderableType

from .keymap import (CURSOR_MARK, add_edit_bindings, add_ignore_alt_chords, delete_selection, paste_as_one_line,
                     selection_span, with_caret)
from .theme import current_theme


def _cwidth(text: str) -> int:
    from prompt_toolkit.utils import get_cwidth

    return get_cwidth(text)

Fragments = list[tuple[str, str]]
TABS = ("Status", "Config", "Usage", "Stats")
TAB_LABELS = {"Status": "狀態", "Config": "設定", "Usage": "用量", "Stats": "統計"}
HINT_VIEW = "←/→ 或 Tab 切換分頁 · ↑/↓ 捲動 · Esc 關閉"
HINT_CONFIG = "↑/↓ 選擇 · Enter 修改（開關與選項直接切換）· ←/→ 切換分頁 · Esc 關閉"
HINT_EDIT = "輸入新值後按 Enter 儲存 · Esc 取消 · 可選的設定留空＝清除"
HINT_PICK = "←/→ 或 ↑/↓ 選擇 · Enter 確定 · Esc 取消"
DIM, MUTED = "fg:#6b7280", "fg:#9ca3af"


@dataclass(frozen=True)
class ConfigRow:
    key: str
    shown: str
    raw: str
    kind: str
    choices: tuple[str, ...] = ()
    current: Any = None
    scope: str = "—"
    description: str = ""
    secret: bool = False
    hidden: str = ""        # 被蓋過、沒有生效的較低來源的值（空字串＝沒有）


def rich_lines(renderables: list[RenderableType], width: int) -> list[Fragments]:
    from prompt_toolkit.formatted_text import ANSI, to_formatted_text

    console = Console(file=io.StringIO(), force_terminal=True, color_system="truecolor", legacy_windows=False,
                      highlight=False, width=max(20, width))
    with console.capture() as cap:
        for r in renderables:
            console.print(r)
    lines = split_lines(to_formatted_text(ANSI(cap.get())))
    while lines and not lines[-1]:
        lines.pop()
    return lines


def split_lines(frags: Fragments) -> list[Fragments]:
    lines: list[Fragments] = [[]]
    for style, text in frags:
        for i, part in enumerate(text.split("\n")):
            if i:
                lines.append([])
            if part or (not i and style == CURSOR_MARK):      # 游標標記沒有文字，也要留著
                lines[-1].append((style, part))
    return lines


def fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if _cwidth(text) <= width:
        return text + " " * (width - _cwidth(text))
    out, used = [], 0
    for ch in text:
        w = _cwidth(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…" + " " * (width - used - 1)


class SettingsPanel:
    def __init__(self, *, tab: str, views: dict[str, Callable[[int], list[Fragments]]],
                 rows: Callable[[], list[ConfigRow]], on_set: Callable[[str, Any], tuple[bool, str]]) -> None:
        from prompt_toolkit.buffer import Buffer

        self.tab = tab if tab in TABS else "Config"
        self._views = views
        self._rows_fn = rows
        self.on_set = on_set
        self.rows: list[ConfigRow] = rows()
        self.cursor = 0
        self.offsets: dict[str, int] = {t: 0 for t in TABS}
        self.editing = False
        self.field = Buffer(multiline=False)
        self.picking: int | None = None
        self.message: tuple[str, str] | None = None
        self.closed = False
        self._cache: dict[tuple[str, int], list[Fragments]] = {}
        self._page = 10

    def handle(self, key: str) -> None:
        if self.editing:
            self._handle_edit(key)
            return
        if self.picking is not None:
            self._handle_pick(key)
            return
        if key != "enter":
            self.message = None
        if key in ("escape", "c-c", "c-d"):
            self.closed = True
        elif key in ("right", "tab"):
            self._switch(1)
        elif key in ("left", "s-tab"):
            self._switch(-1)
        elif self.tab == "Config":
            self._handle_config(key)
        else:
            step = {"up": -1, "down": 1, "pageup": -self._page, "pagedown": self._page,
                    "home": -10 ** 9, "end": 10 ** 9}.get(key)
            if step is not None:
                self.offsets[self.tab] = max(0, self.offsets[self.tab] + step)

    def insert(self, text: str, *, pasted: bool = False) -> None:
        text = paste_as_one_line(text)
        if not text:
            return
        if self.editing:
            delete_selection(self.field)
            self.field.insert_text(text)
        elif pasted:
            return
        elif self.picking is None and text == "q":
            self.closed = True
        elif self.picking is None and text == " " and self.tab == "Config" and self.rows:
            self._activate(self.rows[self.cursor])

    def _switch(self, delta: int) -> None:
        self.tab = TABS[(TABS.index(self.tab) + delta) % len(TABS)]
        self.message = None

    def _handle_config(self, key: str) -> None:
        n = len(self.rows)
        if not n:
            return
        moves = {"up": -1, "down": 1, "pageup": -self._page, "pagedown": self._page}
        if key in moves:
            self.cursor = min(n - 1, max(0, self.cursor + moves[key]))
        elif key == "home":
            self.cursor = 0
        elif key == "end":
            self.cursor = n - 1
        elif key == "enter":
            self._activate(self.rows[self.cursor])

    def _activate(self, row: ConfigRow) -> None:
        if row.kind == "bool":
            self._commit(row.key, not bool(row.current))
        elif row.kind == "choice" and row.choices:
            self.picking = row.choices.index(row.current) if row.current in row.choices else 0
            self.message = None
        else:
            self._reset_field(row)
            self.editing = True
            self.message = None

    def _handle_pick(self, key: str) -> None:
        row = self.rows[self.cursor]
        if key in ("escape", "c-c", "c-d"):
            self.picking = None
        elif key in ("left", "up", "s-tab"):
            self.picking = (self.picking - 1) % len(row.choices)
        elif key in ("right", "down", "tab"):
            self.picking = (self.picking + 1) % len(row.choices)
        elif key == "enter":
            value, self.picking = row.choices[self.picking], None
            if value != row.current:
                self._commit(row.key, value)

    def _reset_field(self, row: ConfigRow) -> None:
        from prompt_toolkit.document import Document

        self.field.reset(Document(row.raw, len(row.raw)))

    def _handle_edit(self, key: str) -> None:
        row = self.rows[self.cursor]
        if key in ("escape", "c-c", "c-d"):
            self.editing = False
            self._reset_field(row)
        elif key == "enter":
            value, self.editing = self.field.text, False
            self._reset_field(row)
            if row.secret and not value.strip():
                self.message = (MUTED, f"{row.key} 沒有修改（金鑰留空視為取消）")
            else:
                self._commit(row.key, value)

    def _commit(self, key: str, value: Any) -> None:
        ok, text = self.on_set(key, value)
        self.message = ("fg:#22c55e" if ok else "fg:#ef4444", text)
        self.rows = self._rows_fn()
        self._cache.clear()

    def view_lines(self, tab: str, width: int) -> list[Fragments]:
        key = (tab, width)
        if key not in self._cache:
            try:
                self._cache[key] = self._views[tab](width)
            except Exception as e:  # noqa: BLE001
                self._cache[key] = [[("fg:#ef4444", f"無法顯示這個分頁：{e}")]]
        return self._cache[key]

    def render(self, width: int, height: int) -> Fragments:
        width, height = max(30, width), max(8, height)
        body_h = height - 4
        self._page = max(1, body_h - 1)
        lines: list[Fragments] = [self._tab_bar(), [(DIM, "─" * width)]]
        if self.tab == "Config":
            body, foot = self._config_lines(width, body_h)
        else:
            content = self.view_lines(self.tab, width - 1)
            top = min(self.offsets[self.tab], max(0, len(content) - body_h))
            self.offsets[self.tab] = top
            body = content[top:top + body_h]
            more = len(content) - top - body_h
            foot = [(DIM, f"還有 {more} 行 · ↓/PgDn 往下" if more > 0 else ("↑ 往上捲" if top else ""))]
        body += [[] for _ in range(body_h - len(body))]
        lines += body + [foot, self._hint_line()]
        out: Fragments = []
        for i, line in enumerate(lines):
            if i:
                out.append(("", "\n"))
            out.extend(line)
        return out

    def _tab_bar(self) -> Fragments:
        frags: Fragments = [(f"bold fg:{current_theme().accent}", " Settings "), ("", " ")]
        for t in TABS:
            label = f" {t} {TAB_LABELS[t]} "
            frags.append((f"reverse bold fg:{current_theme().accent}", label) if t == self.tab else (MUTED, label))
            frags.append(("", " "))
        return frags

    def _hint_line(self) -> Fragments:
        if self.message is not None:
            return [self.message]
        if self.editing:
            return [(DIM, HINT_EDIT)]
        if self.picking is not None:
            return [(DIM, HINT_PICK)]
        return [(DIM, HINT_CONFIG if self.tab == "Config" else HINT_VIEW)]

    def _config_lines(self, width: int, height: int) -> tuple[list[Fragments], Fragments]:
        rows = self.rows
        if not rows:
            return [[(DIM, "沒有可調整的設定")]], []
        top = self.offsets["Config"]
        top = min(max(top, self.cursor - height + 1), self.cursor)
        self.offsets["Config"] = top
        key_w = min(24, max(_cwidth(r.key) for r in rows) + 1)
        scope_w = 9
        longest = max(_cwidth(r.shown) for r in rows) + 14
        value_w = max(8, min(width - key_w - scope_w - 4, max(36, longest)))
        out: list[Fragments] = []
        for i, r in enumerate(rows[top:top + height], start=top):
            on = i == self.cursor
            pointer = "❯ " if on else "  "
            key_style = f"bold fg:{current_theme().accent}" if on else ""
            line: Fragments = [(key_style, pointer + fit(r.key, key_w))]
            span = selection_span(self.field) if on and self.editing else None
            if span is not None:
                line += selected_view(self.field.text, span, self.field.cursor_position, value_w)
            elif on and self.editing:
                before, at, after = cursor_view(self.field.text, self.field.cursor_position, value_w)
                used = _cwidth(before) + _cwidth(at) + _cwidth(after)
                line += [("underline", before), (CURSOR_MARK, ""), ("reverse", at), ("underline", after),
                         ("", " " * max(0, value_w - used))]
            elif on and self.picking is not None:
                line += self._choice_fragments(r, value_w)
            else:
                value_style = _value_style(r) + (" bold" if on else "")
                line.append((value_style, fit(r.shown, value_w)))
            line.append((DIM, " " + fit(r.scope, scope_w)))
            out.append(line)
        cur = rows[self.cursor]
        detail = cur.description
        if cur.kind == "choice" and cur.choices:
            detail += "（" + " / ".join(cur.choices) + "）"
        if cur.hidden:
            detail += f"　被蓋過：{cur.hidden}"
        return out, [(MUTED, fit(f"{cur.key}：{detail}", width))]


    def _choice_fragments(self, r: ConfigRow, width: int) -> Fragments:
        out: Fragments = []
        used = 0
        for i, choice in enumerate(r.choices):
            label = f" {choice} "
            if used + _cwidth(label) > width:
                break
            out.append((f"reverse bold fg:{current_theme().accent}" if i == self.picking else MUTED, label))
            used += _cwidth(label)
        out.append(("", " " * max(0, width - used)))
        return out


def tail_fit(text: str, width: int) -> str:
    out, used = [], 0
    for ch in reversed(text):
        w = _cwidth(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(reversed(out))


def head_fit(text: str, width: int) -> str:
    out, used = [], 0
    for ch in text:
        w = _cwidth(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


def cursor_view(text: str, cursor: int, width: int) -> tuple[str, str, str]:
    cursor = max(0, min(cursor, len(text)))
    at = text[cursor] if cursor < len(text) else " "
    room = max(0, width - _cwidth(at))
    after_all = text[cursor + 1:]
    before = tail_fit(text[:cursor], room - _cwidth(head_fit(after_all, room // 2)))
    after = head_fit(after_all, room - _cwidth(before))
    return before, at, after


def selected_view(text: str, span: tuple[int, int], cursor: int, width: int) -> Fragments:
    """選取中的欄位：選取的部分反白，插入點放 CURSOR_MARK。太長時從選取開頭附近開始顯示，
    但插入點一定留在畫面內（例如從結尾往回 Shift+Home 選了一長段時，看得到游標所在的那一端）。"""
    s, e = span
    cursor = max(0, min(cursor, len(text)))
    start = max(0, s - max(0, width - _cwidth(text[s:e])))
    if cursor < start or _cwidth(text[start:cursor]) > width - 1:
        start = cursor - len(tail_fit(text[:cursor], width - 1))
    out: Fragments = []
    used = 0
    for kind, lo, hi in (("underline", start, max(start, s)), ("reverse", max(start, s), e),
                         ("underline", max(start, e), len(text))):
        part = head_fit(text[lo:hi], width - used)
        if part:
            out.append((kind, part))
            used += _cwidth(part)
    out.append(("", " " * max(0, width - used)))
    return with_caret(out, cursor - start)


def _value_style(r: ConfigRow) -> str:
    if r.kind == "bool":
        return "fg:#22c55e" if r.current else "fg:#9ca3af"
    if r.shown == "(未設定)":
        return DIM
    return ""


_PT_KEYS = {"up": "up", "down": "down", "left": "left", "right": "right", "tab": "c-i", "s-tab": "s-tab",
            "pageup": "pageup", "pagedown": "pagedown", "home": "home", "end": "end", "enter": "c-m",
            "escape": "escape", "c-c": "c-c", "c-d": "c-d", "c-s": "c-s"}
_EDIT_KEYS = ("enter", "escape", "c-c", "c-d", "c-s")
_EDIT_IGNORED = ("up", "down", "tab", "s-tab", "pageup", "pagedown")


def add_panel_bindings(kb: Any, get_panel: Callable[[], Any], on_closed: Callable[[Any], None],
                       *, filter: Any = True, on_edit_change: Callable[[Any, bool], None] | None = None) -> None:
    """要加在其他綁定之後：同一個鍵後加的優先。
    Esc 不用 eager：prompt_toolkit 會先等一下，確認後面沒有接字元（Alt+鍵）才當成 Esc。"""
    from prompt_toolkit.filters import Condition, to_filter
    from prompt_toolkit.keys import Keys

    def is_editing() -> bool:
        panel = get_panel()
        return panel is not None and panel.editing

    base = to_filter(filter)
    nav = base & ~Condition(is_editing)
    edit = base & Condition(is_editing)

    def feed(event: Any, key: str | None = None, text: str = "", pasted: bool = False) -> None:
        panel = get_panel()
        if panel is None:
            return
        was_editing = panel.editing
        if key is not None:
            panel.handle(key)
        else:
            panel.insert(text, pasted=pasted)
        if on_edit_change is not None and panel.editing != was_editing:
            on_edit_change(event, panel.editing)
        if panel.closed:
            on_closed(event)

    for name, pt_key in _PT_KEYS.items():
        kb.add(pt_key, filter=nav)(lambda event, n=name: feed(event, n))
        if name in _EDIT_KEYS:
            kb.add(pt_key, filter=edit)(lambda event, n=name: feed(event, n))
    for name in _EDIT_IGNORED:
        kb.add(_PT_KEYS[name], filter=edit)(lambda event: None)
    kb.add("q", filter=nav)(lambda event: feed(event, text="q"))
    kb.add(" ", filter=nav)(lambda event: feed(event, text=" "))
    add_edit_bindings(kb, filter=edit)
    add_ignore_alt_chords(kb, filter=base)

    @kb.add(Keys.BracketedPaste, filter=base)
    def _paste(event: Any) -> None:
        feed(event, text=event.data or "", pasted=True)
