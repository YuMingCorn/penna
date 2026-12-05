"""Settings 頁：/settings、/config、/status、/usage、/stats 共用的分頁畫面（照 Claude Code 的 Settings 對話框）。

SettingsPanel 只管狀態與按鍵：handle(key) 改狀態，render(width, height) 回傳 prompt_toolkit 的 fragments。
一般 TTY（InputRouter.open_panel）與全螢幕（FullScreen.open_panel）只負責畫出 render() 的結果、把按鍵轉進 handle()，
所以分頁、捲動與編輯的行為在兩種介面完全相同，也能不開終端機直接測。

文字欄位的內容放在 prompt_toolkit 的 Buffer（self.field）。編輯中，介面把焦點交給一個持有這個 Buffer 的隱藏視窗
（keymap.hidden_field），游標、詞跳轉、Home/End、Ctrl+U/K、復原、刪詞都是 Buffer 與 prompt_toolkit 的內建綁定
加上 cli/keymap.py 的共用綁定；面板只處理「確定」（Enter）與「取消」（Esc、Ctrl-C、Ctrl-D），畫面上的游標由 render() 畫出。
"""

from __future__ import annotations

import io
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.utils import get_cwidth
from rich.console import Console, RenderableType

from .keymap import add_edit_bindings, add_ignore_alt_chords, paste_as_one_line
from .theme import current_theme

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
    """Config 分頁的一列。kind：bool（Enter 切換）、choice（Enter 換下一個選項）、text（Enter 進入編輯）。"""
    key: str
    shown: str                 # 顯示用的目前值（金鑰已遮罩）
    raw: str                   # 進入編輯時預填的文字
    kind: str
    choices: tuple[str, ...] = ()
    current: Any = None
    scope: str = "—"
    description: str = ""
    locked: bool = False
    secret: bool = False


def rich_lines(renderables: list[RenderableType], width: int) -> list[Fragments]:
    """把 Rich 版面畫成固定寬度的 fragment 行（Status、Usage、Stats 分頁用指令輸出的同一份版面）。"""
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
    """fragments 依換行切成一列一個清單（全螢幕的 UIContent 逐列取用）。"""
    lines: list[Fragments] = [[]]
    for style, text in frags:
        for i, part in enumerate(text.split("\n")):
            if i:
                lines.append([])
            if part:
                lines[-1].append((style, part))
    return lines


def fit(text: str, width: int) -> str:
    """依顯示寬度截斷（中文算兩格）並補空白到剛好 width。"""
    if width <= 0:
        return ""
    if get_cwidth(text) <= width:
        return text + " " * (width - get_cwidth(text))
    out, used = [], 0
    for ch in text:
        w = get_cwidth(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…" + " " * (width - used - 1)


class SettingsPanel:
    """views：分頁名稱 → (寬度 → fragment 行)；rows：目前的設定列；on_set(key, 值) → (成功與否, 訊息)。"""

    def __init__(self, *, tab: str, views: dict[str, Callable[[int], list[Fragments]]],
                 rows: Callable[[], list[ConfigRow]], on_set: Callable[[str, Any], tuple[bool, str]]) -> None:
        self.tab = tab if tab in TABS else "Config"
        self._views = views
        self._rows_fn = rows
        self.on_set = on_set
        self.rows: list[ConfigRow] = rows()
        self.cursor = 0
        self.offsets: dict[str, int] = {t: 0 for t in TABS}
        self.editing = False                         # 文字設定編輯中；內容在 self.field
        self.field = Buffer(multiline=False)         # 編輯中的文字：游標、復原都由 Buffer 負責
        self.picking: int | None = None              # 選項設定選擇中的索引（按 Enter 才寫入）
        self.message: tuple[str, str] | None = None     # (style, 文字)；換分頁或下一次按鍵就清掉
        self.closed = False
        self._cache: dict[tuple[str, int], list[Fragments]] = {}
        self._page = 10

    # ---- 按鍵 ----

    def handle(self, key: str) -> None:
        """有名稱的按鍵（up、enter、escape…）。打字與貼上的文字走 insert()，兩者不會混淆。"""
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
        """貼上的文字（換行變空白）：編輯中就插在游標處。不在編輯時，只有打字的 q（關閉）與空白（同 Enter）有作用；
        貼上的內容不在編輯時一律忽略，免得貼上一個 q 就關掉頁面。編輯中打的字不走這裡，由 Buffer 的綁定插入。"""
        text = paste_as_one_line(text)
        if not text:
            return
        if self.editing:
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
        if row.locked:
            self.message = ("fg:#ef4444", f"{row.key} 由管理員設定檔固定，不能修改")
        elif row.kind == "bool":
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
        """欄位回到這一列目前的值，游標在最後，復原紀錄清空。"""
        self.field.reset(Document(row.raw, len(row.raw)))

    def _handle_edit(self, key: str) -> None:
        """編輯中只處理確定與取消；游標、刪字、復原是 Buffer 的綁定（cli/keymap.py）。"""
        row = self.rows[self.cursor]
        if key in ("escape", "c-c", "c-d"):
            self.editing = False
            self._reset_field(row)        # 取消：欄位回到原值，設定沒有動過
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
        self._cache.clear()   # Status 與 Usage 也會顯示剛改的值

    # ---- 畫面 ----

    def view_lines(self, tab: str, width: int) -> list[Fragments]:
        key = (tab, width)
        if key not in self._cache:
            try:
                self._cache[key] = self._views[tab](width)
            except Exception as e:  # noqa: BLE001  分頁畫不出來時顯示原因，不讓整個設定頁當掉
                self._cache[key] = [[("fg:#ef4444", f"無法顯示這個分頁：{e}")]]
        return self._cache[key]

    def render(self, width: int, height: int) -> Fragments:
        width, height = max(30, width), max(8, height)
        body_h = height - 4          # 分頁列、分隔線、說明列、提示列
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
        key_w = min(24, max(get_cwidth(r.key) for r in rows) + 1)
        scope_w = 9
        longest = max(get_cwidth(r.shown) for r in rows) + 14
        value_w = max(8, min(width - key_w - scope_w - 4, max(36, longest)))
        out: list[Fragments] = []
        for i, r in enumerate(rows[top:top + height], start=top):
            on = i == self.cursor
            pointer = "❯ " if on else "  "
            key_style = f"bold fg:{current_theme().accent}" if on else ""
            line: Fragments = [(key_style, pointer + fit(r.key, key_w))]
            if on and self.editing:
                before, at, after = cursor_view(self.field.text, self.field.cursor_position, value_w)
                used = get_cwidth(before) + get_cwidth(at) + get_cwidth(after)
                line += [("underline", before), ("reverse", at), ("underline", after), ("", " " * max(0, value_w - used))]
            elif on and self.picking is not None:
                line += self._choice_fragments(r, value_w)
            else:
                value_style = _value_style(r) + (" bold" if on else "")
                line.append((value_style, fit(r.shown + ("（管理員固定）" if r.locked else ""), value_w)))
            line.append((DIM, " " + fit(r.scope, scope_w)))
            out.append(line)
        cur = rows[self.cursor]
        detail = cur.description
        if cur.kind == "choice" and cur.choices:
            detail += "（" + " / ".join(cur.choices) + "）"
        return out, [(MUTED, fit(f"{cur.key}：{detail}", width))]


    def _choice_fragments(self, r: ConfigRow, width: int) -> Fragments:
        """選擇中的選項列：全部選項排成一排，目前挑的反白。"""
        out: Fragments = []
        used = 0
        for i, choice in enumerate(r.choices):
            label = f" {choice} "
            if used + get_cwidth(label) > width:
                break
            out.append((f"reverse bold fg:{current_theme().accent}" if i == self.picking else MUTED, label))
            used += get_cwidth(label)
        out.append(("", " " * max(0, width - used)))
        return out


def tail_fit(text: str, width: int) -> str:
    """保留結尾、依顯示寬度不超過 width。"""
    out, used = [], 0
    for ch in reversed(text):
        w = get_cwidth(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(reversed(out))


def head_fit(text: str, width: int) -> str:
    """保留開頭、依顯示寬度不超過 width。"""
    out, used = [], 0
    for ch in text:
        w = get_cwidth(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


def cursor_view(text: str, cursor: int, width: int) -> tuple[str, str, str]:
    """編輯中的欄位要畫哪一段：(游標前, 游標所在的字, 游標後)，合起來不超過 width 格，游標一定看得到。
    游標在最後時，游標所在的字是一個空白。太長時右邊最多留一半給游標後面的字，左邊拿剩下的；
    左邊已經到開頭，剩下的空間還給右邊。"""
    cursor = max(0, min(cursor, len(text)))
    at = text[cursor] if cursor < len(text) else " "
    room = max(0, width - get_cwidth(at))
    after_all = text[cursor + 1:]
    before = tail_fit(text[:cursor], room - get_cwidth(head_fit(after_all, room // 2)))
    after = head_fit(after_all, room - get_cwidth(before))
    return before, at, after


def _value_style(r: ConfigRow) -> str:
    if r.kind == "bool":
        return "fg:#22c55e" if r.current else "fg:#9ca3af"
    if r.shown == "(未設定)":
        return DIM
    return ""


# ---- prompt_toolkit 按鍵綁定（兩種介面共用） ----

# 不在編輯時面板自己處理的鍵（名稱 → prompt_toolkit 的按鍵）
_PT_KEYS = {"up": "up", "down": "down", "left": "left", "right": "right", "tab": "c-i", "s-tab": "s-tab",
            "pageup": "pageup", "pagedown": "pagedown", "home": "home", "end": "end", "enter": "c-m",
            "escape": "escape", "c-c": "c-c", "c-d": "c-d"}
_EDIT_KEYS = ("enter", "escape", "c-c", "c-d")                          # 編輯中面板只處理確定與取消
_EDIT_IGNORED = ("up", "down", "tab", "s-tab", "pageup", "pagedown")    # 單行欄位用不到的鍵：什麼都不做


def add_panel_bindings(kb: Any, get_panel: Callable[[], SettingsPanel | None], on_closed: Callable[[Any], None],
                       *, filter: Any = True, on_edit_change: Callable[[Any, bool], None] | None = None) -> None:
    """把設定頁的按鍵加進 kb。要加在其他綁定之後：同一個鍵後加的優先。on_closed(event) 在面板關閉時呼叫。

    不在編輯時：方向鍵、Tab、Enter、Esc 等歸面板，q 關閉、空白同 Enter；其他的鍵不處理。
    編輯中：Enter 確定、Esc／Ctrl-C／Ctrl-D 取消，其餘是欄位 Buffer 的內建綁定與 keymap 的共用綁定，
    所以編輯一開始（on_edit_change(event, True)），介面要把焦點交給持有 panel.field 的視窗，結束時還回去。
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
    add_ignore_alt_chords(kb, filter=base)          # Alt+沒綁定的鍵：不取消編輯，Alt+q 也不會把整頁關掉

    @kb.add(Keys.BracketedPaste, filter=base)
    def _paste(event: Any) -> None:
        feed(event, text=event.data or "", pasted=True)
