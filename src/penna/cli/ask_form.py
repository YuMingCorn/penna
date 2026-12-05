"""AskUser 在終端機的問答。

- 文字路徑（非 TTY、輸入被導向，或沒有 prompt_toolkit）：每題印出問題與編號選項（說明淡色接在標籤下面），再讀一行回答。
  單選：打編號或選項文字就是選了它，其他任何字都是自己的回答；多選：用逗號（, ， 、）分隔編號或選項文字，例如 `1,3`；
  留空或輸入結束 = 略過這一題。
- QuestionForm：行內 TTY 的選單（全螢幕 --tui 不用它，改走上面一行一行的問法）。版面照 Claude Code：最上面一排題目標籤（答完打勾）、最後一步是「送出」，
  選項有編號、說明淡色接在標籤下面，多選用核取方塊，最後一列可以自己輸入，最下面一行是按鍵提示。
  只有一題單選時沒有標籤和送出步驟，選了就結束。它是純狀態機：handle() 收按鍵名稱，render() 回傳要畫的樣式片段，
  所以不用真的終端機就能測。Esc 與 Ctrl-D 只表示略過這一題，Ctrl-C 是全部略過；沒有任何按鍵能讓輸入層結束。
- 每題「自己輸入」那一列的文字放在 prompt_toolkit 的 Buffer（QuestionForm.fields）。游標在那一列時，介面把焦點交給
  那題的 Buffer（InputRouter._tty_form_sync），游標、詞跳轉、Home/End、Ctrl+U/K、復原、刪詞都是 Buffer 的內建綁定
  加 cli/keymap.py 的共用綁定；表單只管打進去的字（handle、handle_text）與畫面上的游標。
  那一列已經有字時，←/→ 移動游標，用 Tab／Shift+Tab 切換題目；還沒有字時 ←/→ 照舊切換題目。
"""

from __future__ import annotations

import re

from rich.console import Console
from rich.text import Text

from ..runtime import events as ev
from .keymap import paste_as_one_line
from .theme import current_theme

Fragments = list[tuple[str, str]]

DIM = "fg:#888888"
_SEPARATORS = re.compile(r"[,，、;；]")


def _highlight() -> str:
    """游標所在的那一列：目前主題的亮色字加底色。"""
    t = current_theme()
    return f"bold fg:{t.highlight_fg} bg:{t.highlight_bg}"


def _tab_on() -> str:
    """目前所在的題目標籤：深色字，主題主色當底。"""
    return f"bold fg:#0f172a bg:{current_theme().accent}"


def skipped_answer(q: ev.Question) -> ev.QuestionAnswer:
    return ev.QuestionAnswer(header=q.header, question=q.question, skipped=True)


def _option_for(token: str, q: ev.Question) -> str | None:
    """編號（從 1 起算）或選項文字（不分大小寫）對到的選項 label；對不到回傳 None。"""
    token = token.strip()
    if token.isdecimal() and 1 <= int(token) <= len(q.options):
        return q.options[int(token) - 1].label
    low = token.casefold()
    return next((o.label for o in q.options if o.label.casefold() == low), None)


def parse_reply(raw: str, q: ev.Question) -> ev.QuestionAnswer:
    """把使用者打的一行字轉成這一題的回答。"""
    typed = raw.strip()
    if not typed:
        return skipped_answer(q)
    whole = _option_for(typed, q)   # 選項文字可能自己帶逗號或空白：先整行比對
    if whole is not None:
        return ev.QuestionAnswer(header=q.header, question=q.question, selected=[whole])
    if q.multi_select:
        tokens = [t for t in _SEPARATORS.split(typed) if t.strip()]
        if len(tokens) == 1 and all(part.isdecimal() for part in typed.split()):   # 「1 3」
            tokens = typed.split()
        chosen = [_option_for(t, q) for t in tokens]
        if tokens and all(c is not None for c in chosen):
            return ev.QuestionAnswer(header=q.header, question=q.question, selected=list(dict.fromkeys(chosen)))
    return ev.QuestionAnswer(header=q.header, question=q.question, text=typed)


def print_question(console: Console | None, who: str, index: int, total: int, q: ev.Question) -> None:
    """印出一題：問題、編號選項（說明淡色接在標籤下面）和輸入方式。"""
    if console is None:
        return
    where = f"（{index}/{total}・{q.header}）" if total > 1 else ""
    multi = "（可多選）" if q.multi_select else ""
    console.print(Text(f"  {who} 想問你{where}：{q.question}{multi}", style="bold #7dd3fc"), soft_wrap=True)
    for number, option in enumerate(q.options, 1):
        row = Text("    ")
        row.append(f"{number}. ", style="bold #a5b4fc")
        row.append(option.label)
        console.print(row, soft_wrap=True)
        if option.description:
            console.print(Text(f"       {option.description}", style="dim"), soft_wrap=True)
    if not q.options:
        hint = "請直接打字回答，留空略過"
    elif q.multi_select:
        hint = "輸入編號選擇（多選用逗號分隔，例如 1,3），或直接打字回答；留空略過"
    else:
        hint = "輸入編號選擇，或直接打字回答；留空略過"
    console.print(Text(f"  {hint}", style="dim"), soft_wrap=True)


class QuestionForm:
    """一組 AskUser 題目的選單狀態。分頁 0..n-1 是各題，n 是最後的「送出」步驟（只有一題單選時沒有）。
    每題的列：選項 0..k-1、第 k 列是自己輸入、多選的最後一列是「下一步」。"""

    def __init__(self, questions: list[ev.Question], who: str = "penna") -> None:
        from prompt_toolkit.buffer import Buffer     # 只有互動 TTY 才會建表單；非 TTY 的路徑不必載入它

        self.questions = list(questions)
        self.who = who
        n = len(self.questions)
        self.steps = n > 1 or self.questions[0].multi_select
        self.tab = 0
        self.cursor = [0] * n                           # 每題目前停在哪一列
        self.picked: list[set[int]] = [set() for _ in range(n)]
        self.skipped = [False] * n
        # 每題「自己輸入」那一列的文字。文字一變（打字、貼上、Ctrl+Y 取回、輸入法）就由 _text_changed 更新答題狀態，
        # 這樣不論字是怎麼進到 Buffer 的，狀態都一致
        self.fields = [Buffer(multiline=False, on_text_changed=lambda _buffer, i=i: self._text_changed(i)) for i in range(n)]
        self.review_cursor = 0                          # 送出步驟：0 送出、1 取消
        self.done = False
        self.cancelled = False

    # ---- 回答 ----

    @property
    def texts(self) -> list[str]:
        return [field.text for field in self.fields]

    @property
    def on_text_row(self) -> bool:
        """游標是不是在目前這一題「自己輸入」的那一列（介面據此決定焦點在不在這題的 Buffer）。"""
        i = self.tab
        return i < len(self.questions) and self.cursor[i] == len(self.questions[i].options)

    def _editing_text(self, i: int) -> bool:
        """在「自己輸入」那一列、而且已經有字：←/→ 移動游標，不切換題目。"""
        return self.cursor[i] == len(self.questions[i].options) and bool(self.fields[i].text)

    def _has(self, i: int) -> bool:
        return bool(self.picked[i]) or bool(self.fields[i].text.strip())

    def picked_labels(self, i: int) -> list[str]:
        return [self.questions[i].options[j].label for j in sorted(self.picked[i])]

    def answers(self) -> list[ev.QuestionAnswer]:
        out: list[ev.QuestionAnswer] = []
        for i, q in enumerate(self.questions):
            if self.cancelled or self.skipped[i] or not self._has(i):
                out.append(skipped_answer(q))
            else:
                out.append(ev.QuestionAnswer(header=q.header, question=q.question, selected=self.picked_labels(i),
                                             text=self.fields[i].text.strip() or None))
        return out

    # ---- 按鍵 ----

    def handle(self, key: str) -> None:
        """key 是 prompt_toolkit 的按鍵名稱（up、down、left、right、tab、s-tab、enter、escape、c-d、c-c），
        或一個可以印出的字元（空白也是）；其他的按鍵不處理（刪字、詞跳轉、復原等編輯鍵是 Buffer 的綁定）。"""
        if self.done:
            return
        if key == "c-c":
            self._finish(cancel=True)
        elif self.tab >= len(self.questions):
            self._review_key(key)
        else:
            self._question_key(self.tab, key)

    def handle_text(self, text: str) -> None:
        """貼上的文字：一律進「自己輸入」那一列（換行與連續空白壓成一個空白），不當成數字鍵。"""
        i = self.tab
        if self.done or i >= len(self.questions):
            return
        clean = paste_as_one_line(text)
        if clean:
            self.cursor[i] = len(self.questions[i].options)
            self._type(i, clean)

    def _question_key(self, i: int, key: str) -> None:
        q = self.questions[i]
        text_row = len(q.options)
        rows = text_row + 1 + (1 if q.multi_select else 0)
        row = self.cursor[i]
        if key == "up":
            self.cursor[i] = (row - 1) % rows
        elif key == "down":
            self.cursor[i] = (row + 1) % rows
        elif key == "left" and self._editing_text(i):
            self.fields[i].cursor_left()
        elif key == "right" and self._editing_text(i):
            self.fields[i].cursor_right()
        elif key in ("left", "s-tab"):
            if self.steps:
                self._go(i - 1)
        elif key in ("right", "tab"):
            if self.steps:
                self._go(i + 1)
        elif key in ("escape", "c-d"):
            self._skip(i)
        elif key == "enter":
            self._activate(i, row)
        elif len(key) == 1 and key.isprintable():
            self._char(i, key, row, text_row)

    def _char(self, i: int, ch: str, row: int, text_row: int) -> None:
        if row == text_row:
            self._type(i, ch)
        elif ch == " ":
            self._activate(i, row)
        elif ch.isdecimal():                          # 數字鍵：選那個選項；「自己輸入」那一列的號碼只是移過去
            n = int(ch) - 1
            if 0 <= n < text_row:
                self.cursor[i] = n
                self._activate(i, n)
            elif n == text_row:
                self.cursor[i] = text_row
        else:                                         # 直接打字就是自己輸入
            self.cursor[i] = text_row
            self._type(i, ch)

    def _type(self, i: int, text: str) -> None:
        field = self.fields[i]
        field.save_to_undo_stack()                    # 和 prompt_toolkit 自己打字時一樣，每次輸入是一個復原步驟
        field.insert_text(text)

    def _text_changed(self, i: int) -> None:
        """欄位有字了：這題不再是「略過」；單選時打字和選項二選一，選項的勾選拿掉。（欄位清空時不動。）"""
        if not self.fields[i].text:
            return
        self.skipped[i] = False
        if not self.questions[i].multi_select:
            self.picked[i].clear()

    def _activate(self, i: int, row: int) -> None:
        q = self.questions[i]
        text_row = len(q.options)
        if row < text_row:
            self.skipped[i] = False
            if q.multi_select:
                self.picked[i] ^= {row}
            else:
                self.picked[i] = {row}
                self.fields[i].reset()
                self._advance(i)
        elif row == text_row:
            if self.fields[i].text.strip():
                if q.multi_select:
                    self.cursor[i] = text_row + 1     # 打完字：移到「下一步」
                else:
                    self._advance(i)
        else:
            self._advance(i)

    def _skip(self, i: int) -> None:
        self.picked[i].clear()
        self.fields[i].reset()
        self.skipped[i] = True
        self._advance(i)

    def _advance(self, i: int) -> None:
        if self.steps:
            self._go(i + 1)
        else:
            self._finish()

    def _go(self, tab: int) -> None:
        self.tab = max(0, min(tab, len(self.questions)))

    def _finish(self, cancel: bool = False) -> None:
        self.cancelled = cancel
        self.done = True

    def _review_key(self, key: str) -> None:
        if key in ("up", "down"):
            self.review_cursor = 1 - self.review_cursor
        elif key in ("left", "s-tab", "escape", "c-d"):
            self._go(len(self.questions) - 1)         # 回到最後一題：答案都還在
        elif key == "enter":
            self._finish(cancel=bool(self.review_cursor))
        elif key in ("1", "2"):
            self._finish(cancel=key == "2")

    # ---- 畫面 ----

    def render(self) -> Fragments:
        out: Fragments = []
        if self.who != "penna":
            out.append((DIM, f"{self.who} 想問你\n"))
        if self.steps:
            out += self._chips()
        out += self._review() if self.tab >= len(self.questions) else self._question(self.tab)
        return out

    def _chips(self) -> Fragments:
        n = len(self.questions)
        out: Fragments = [(DIM, "←")]
        for i, q in enumerate(self.questions):
            mark = "⊘" if self.skipped[i] else "✔" if self._has(i) else "☐"
            out.append((_tab_on() if self.tab == i else "", f" {mark} {q.header} "))
        out.append((_tab_on() if self.tab == n else "", " ✔ 送出 "))   # Claude Code 的送出分頁一直帶打勾
        out.append((DIM, "→\n\n"))
        return out

    def _question(self, i: int) -> Fragments:
        q = self.questions[i]
        text_row = len(q.options)
        out: Fragments = [("bold", q.question)]
        if q.multi_select:
            out.append((DIM, "（可多選）"))
        out.append(("", "\n\n"))
        box = "[{}] " if q.multi_select else ""
        for j, option in enumerate(q.options):
            on = self.cursor[i] == j
            mark = box.format("✔" if j in self.picked[i] else " ")
            out.append((_highlight() if on else "", f"{'❯ ' if on else '  '}{j + 1}. {mark}{option.label}\n"))
            if option.description:
                out.append((DIM, f"{' ' * (5 + len(mark))}{option.description}\n"))
        on = self.cursor[i] == text_row
        typed = self.fields[i].text
        number = f"{text_row + 1}. " if q.options else ""        # 只有打字這一列的題目不編號
        out.append((_highlight() if on else "",
                    f"{'❯ ' if on else '  '}{number}{box.format('✔' if typed.strip() else ' ')}"))
        if on:
            pos = self.fields[i].cursor_position
            if pos < len(typed):          # 游標在字中間：反白游標所在的字（在最後就畫一個方塊）
                out += [("", typed[:pos]), ("reverse", typed[pos]), ("", typed[pos + 1:])]
            else:
                out += [("", typed + "█")] + ([] if typed else [(DIM, "自己輸入…")])
        else:
            out.append(("" if typed else DIM, typed or "自己輸入…"))
        out.append(("", "\n"))
        if q.multi_select:
            on = self.cursor[i] == text_row + 1
            out.append((DIM, "  " + "─" * 12 + "\n"))
            out.append((_highlight() if on else "", f"{'❯ ' if on else '  '}下一步 →\n"))
        out.append(("", "\n"))
        out.append((DIM, self._hint(i)))
        return out

    def _hint(self, i: int) -> str:
        q = self.questions[i]
        on_text = self.cursor[i] == len(q.options)
        parts = ["輸入文字 · Enter 確認 · ↑/↓ 移動"] if on_text else (
            ["Space/Enter 勾選 · ↑/↓ 移動"] if q.multi_select else ["Enter 選擇 · ↑/↓ 移動 · 數字鍵直接選"])
        if self._editing_text(i):
            parts.append("←/→ 移動游標" + (" · Tab 切換題目" if self.steps else ""))
        elif self.steps:
            parts.append("←/→ 切換題目")
        parts.append("Esc 略過這題")
        return " · ".join(parts)

    def _review(self) -> Fragments:
        out: Fragments = [("bold", "確認你的回答\n\n")]
        for a in self.answers():
            out.append(("", f"● {a.header}：{a.question}\n"))
            out.append((DIM if a.skipped else "", f"  → {'（略過）' if a.skipped else _answer_line(a)}\n"))
        out.append(("", "\n確定要送出這些回答嗎？\n\n"))
        for j, label in enumerate(("送出回答", "取消（全部略過）")):
            on = self.review_cursor == j
            out.append((_highlight() if on else "", f"{'❯ ' if on else '  '}{j + 1}. {label}\n"))
        out.append(("", "\n"))
        out.append((DIM, "Enter 確認 · ↑/↓ 移動 · ←/Esc 回到上一題 · Ctrl-C 全部略過"))
        return out


def _answer_line(a: ev.QuestionAnswer) -> str:
    return "、".join([*a.selected, *([a.text] if a.text else [])])
