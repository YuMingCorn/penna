"""AskUser 在終端機的問答：文字路徑（非 TTY、輸入被導向，或沒有 prompt_toolkit）。

每題印出問題與編號選項（說明淡色接在標籤下面），再讀一行回答：
- 單選：打編號或選項文字就是選了它；其他任何字都是自己的回答。
- 多選：用逗號（, ， 、）分隔編號或選項文字，例如 `1,3`；其他任何字都是自己的回答。
- 留空或輸入結束 = 略過這一題。
TTY 的選單（分頁標籤、方向鍵）在這個模組的 QuestionForm。
"""

from __future__ import annotations

import re

from rich.console import Console
from rich.text import Text

from ..runtime import events as ev

_SEPARATORS = re.compile(r"[,，、;；]")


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
    console.print(Text(f"  {who} 想問你{where}：{q.question}{multi}", style="cyan"), soft_wrap=True)
    for number, option in enumerate(q.options, 1):
        console.print(Text(f"    {number}. {option.label}"), soft_wrap=True)
        if option.description:
            console.print(Text(f"       {option.description}", style="dim"), soft_wrap=True)
    if not q.options:
        hint = "請直接打字回答，留空略過"
    elif q.multi_select:
        hint = "輸入編號選擇（多選用逗號分隔，例如 1,3），或直接打字回答；留空略過"
    else:
        hint = "輸入編號選擇，或直接打字回答；留空略過"
    console.print(Text(f"  {hint}", style="dim"), soft_wrap=True)
