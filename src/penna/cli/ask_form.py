"""Interactive multi-question form state, key bindings, and reply parsing."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING

from rich.console import Console
from rich.text import Text

from penna.cli.keymap import delete_selection, field_fragments, paste_as_one_line
from penna.cli.theme import current_theme
from penna.utils import events as ev

if TYPE_CHECKING:
    from prompt_toolkit.filters import FilterOrBool
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent

Fragments = list[tuple[str, str]]

DIM = "fg:#888888"
_SEPARATORS = re.compile(r"[,，、;；]")
PLACEHOLDER = "(type something)"


def _highlight() -> str:
    t = current_theme()
    return f"bold fg:{t.highlight_fg} bg:{t.highlight_bg}"


def _tab_on() -> str:
    return f"bold fg:#0f172a bg:{current_theme().accent}"


def skipped_answer(q: ev.Question) -> ev.QuestionAnswer:
    return ev.QuestionAnswer(header=q.header, question=q.question, skipped=True)


def _option_for(token: str, q: ev.Question) -> str | None:
    token = token.strip()
    if token.isdecimal() and 1 <= int(token) <= len(q.options):
        return q.options[int(token) - 1].label
    low = token.casefold()
    return next((o.label for o in q.options if o.label.casefold() == low), None)


def parse_reply(raw: str, q: ev.Question) -> ev.QuestionAnswer:
    typed = raw.strip()
    if not typed:
        return skipped_answer(q)
    whole = _option_for(typed, q)
    if whole is not None:
        return ev.QuestionAnswer(header=q.header, question=q.question, selected=[whole])
    if q.multi_select:
        tokens = [t for t in _SEPARATORS.split(typed) if t.strip()]
        if len(tokens) == 1 and all(part.isdecimal() for part in typed.split()):
            tokens = typed.split()
        chosen = [_option_for(t, q) for t in tokens]
        matched = [c for c in chosen if c is not None]
        if tokens and len(matched) == len(chosen):
            return ev.QuestionAnswer(header=q.header, question=q.question, selected=list(dict.fromkeys(matched)))
    return ev.QuestionAnswer(header=q.header, question=q.question, text=typed)


def print_question(console: Console | None, who: str, index: int, total: int, q: ev.Question) -> None:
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
    def __init__(self, questions: list[ev.Question], who: str = "penna") -> None:
        from prompt_toolkit.buffer import Buffer

        self.questions = list(questions)
        self.who = who
        n = len(self.questions)
        self.steps = n > 1 or self.questions[0].multi_select
        self.tab = 0
        self.cursor = [0] * n
        self.picked: list[set[int]] = [set() for _ in range(n)]
        self.skipped = [False] * n
        def _make_field(index: int) -> Buffer:
            def _on_changed(_buffer: Buffer) -> None:
                self._text_changed(index)

            return Buffer(multiline=False, on_text_changed=_on_changed)

        self.fields = [_make_field(i) for i in range(n)]
        self.cancel_selected = False
        self.done = False
        self.cancelled = False

    @property
    def texts(self) -> list[str]:
        return [field.text for field in self.fields]

    @property
    def on_text_row(self) -> bool:
        i = self.tab
        return i < len(self.questions) and self.cursor[i] == len(self.questions[i].options)

    def _editing_text(self, i: int) -> bool:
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

    def handle(self, key: str) -> None:
        if self.done:
            return
        if key == "c-c":
            self._finish(cancel=True)
        elif self.tab >= len(self.questions):
            self._review_key(key)
        else:
            self._question_key(self.tab, key)

    def handle_text(self, text: str) -> None:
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
        if key in ("up", "down"):
            self.fields[i].exit_selection()      # 離開文字列時把選取收掉，回來時不會一打字就取代整段
            self.cursor[i] = (row + (-1 if key == "up" else 1)) % rows
        elif key in ("left", "right") and self._editing_text(i):
            field = self.fields[i]
            field.exit_selection()
            field.cursor_position += -1 if key == "left" else 1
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
        elif ch.isdecimal():
            n = int(ch) - 1
            if 0 <= n < text_row:
                self.cursor[i] = n
                self._activate(i, n)
            elif n == text_row:
                self.cursor[i] = text_row
        else:
            self.cursor[i] = text_row
            self._type(i, ch)

    def _type(self, i: int, text: str) -> None:
        field = self.fields[i]
        field.save_to_undo_stack()
        delete_selection(field)
        field.insert_text(text)

    def _text_changed(self, i: int) -> None:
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
                    self.cursor[i] = text_row + 1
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
        if self.tab < len(self.fields):
            self.fields[self.tab].exit_selection()
        self.tab = max(0, min(tab, len(self.questions)))

    def _finish(self, cancel: bool = False) -> None:
        self.cancelled = cancel
        self.done = True

    def _review_key(self, key: str) -> None:
        if key in ("up", "down"):
            self.cancel_selected = not self.cancel_selected
        elif key in ("left", "s-tab", "escape", "c-d"):
            self._go(len(self.questions) - 1)
        elif key == "enter":
            self._finish(cancel=self.cancel_selected)
        elif key in ("1", "2"):
            self._finish(cancel=key == "2")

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
        out.append((_tab_on() if self.tab == n else "", " ✔ 送出 "))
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
        number = f"{text_row + 1}. " if q.options else ""
        out.append((_highlight() if on else "",
                    f"{'❯ ' if on else '  '}{number}{box.format('✔' if typed.strip() else ' ')}"))
        if on:
            out += field_fragments(self.fields[i], PLACEHOLDER, dim=DIM, caret=True)
        else:
            out.append(("" if typed else DIM, typed or PLACEHOLDER))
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
            ["Space/Enter 勾選 · ↑/↓ 選擇或直接輸入"] if q.multi_select else ["Enter 選擇 · ↑/↓ 選擇或直接輸入 · 數字鍵直接選"])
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
            on = self.cancel_selected == bool(j)
            out.append((_highlight() if on else "", f"{'❯ ' if on else '  '}{j + 1}. {label}\n"))
        out.append(("", "\n"))
        out.append((DIM, "Enter 確認 · ↑/↓ 移動 · ←/Esc 回到上一題 · Ctrl-C 全部略過"))
        return out


FORM_KEYS = ("up", "down", "left", "right", "tab", "s-tab", "enter", "escape", "c-d", "c-c")


def add_form_bindings(kb: KeyBindings, get_form: Callable[[], QuestionForm | None],
                      after: Callable[[KeyPressEvent, QuestionForm], None], *, filter: FilterOrBool = True,
                      held: Callable[[str], bool] | None = None) -> None:
    """QuestionForm 的按鍵：行內模式（input_layer._tty_form_sync）和全螢幕（FullScreen.ask_form）共用。
    after(event, form) 在按鍵改變表單之後呼叫：表單結束就收尾，否則把焦點移到目前的文字欄位或頁面。
    held(data) 為真的按鍵丟掉（表單剛跳出來時還在打字的鍵）。要加在其他綁定之後：同一個鍵後加的優先。"""
    from prompt_toolkit.filters import Condition, to_filter
    from prompt_toolkit.keys import Keys

    from penna.cli.keymap import add_edit_bindings, add_ignore_alt_chords

    base = to_filter(filter)

    def live() -> QuestionForm | None:
        form = get_form()
        return form if form is not None and not form.done else None

    def holds(data: str) -> bool:
        return held is not None and held(data)

    def dispatch(event: KeyPressEvent, key: str) -> None:
        form = live()
        if form is None or ((key == "enter" or len(key) == 1) and holds("\r" if key == "enter" else key)):
            return
        form.handle(key)
        after(event, form)

    def text(event: KeyPressEvent, data: str) -> None:
        form = live()
        if form is None or holds(data):
            return
        form.handle_text(data)
        after(event, form)

    for name in FORM_KEYS:
        kb.add(name, filter=base)(lambda event, name=name: dispatch(event, name))

    @kb.add(Keys.BracketedPaste, filter=base)
    def _paste(event: KeyPressEvent) -> None:
        text(event, event.data)

    @kb.add("<any>", filter=base)
    def _any(event: KeyPressEvent) -> None:
        data = event.data
        if len(data) == 1:
            dispatch(event, data)
        elif data and data.isprintable():
            text(event, data)

    def on_text_row() -> bool:
        form = live()
        return form is not None and form.on_text_row

    add_edit_bindings(kb, filter=base & Condition(on_text_row))
    add_ignore_alt_chords(kb, filter=base)


def _answer_line(a: ev.QuestionAnswer) -> str:
    return "、".join([*a.selected, *([a.text] if a.text else [])])
