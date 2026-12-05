"""用 Rich 把事件流畫到終端機，風格接近 Claude Code（⏺ 工具呼叫、⎿ 結果）。

- 思考：全螢幕是一個區塊，串流中一行「思考中… N 字」（節流更新），結束後收合成「思考 N 字」，Ctrl+O 展開全文；
  沒有卡片出口（--no-tui、-p）時只在結束後印一行「思考 N 字」
- 過程事件：以「·」開頭的單行淡色文字
- 同時把正在做的事／執行中的工具／等待確認的權限寫進 `ui_store`（AppState），供全螢幕介面訂閱

下半部是「共用樣式層」：`/usage`、`/context`、`/status` 與事件渲染都用同一組
表格、token 數字格式與上下文條，避免各指令各刻一套、中文全形字元對齊跑掉。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any
import json
import time

from rich import box
from rich.cells import cell_len
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..runtime import events as ev
from ..tools.ask_user import call_headers, result_summary
from .theme import current_theme
from .tui_state import (Activity, AppState, AppStateStore, Approval, Card, RunningTool, ThinkingCard, ToolCard,
                        cancel_running, idle, put_card, toggle_expanded)

RESULT_PREVIEW_LINES = 4
DIFF_PREVIEW_LINES = 16
CARD_EXPANDED_LINES = 400   # 展開後最多畫幾行，再多的標明沒畫幾行
THINKING_PUT_INTERVAL_S = 0.1   # 串流中的思考最多每這麼久更新一次畫面上的「N 字」；結束時一定更新
BAD_ARGS = "格式錯誤的參數"   # 卡片標題的括號裡放這個字，表示模型給的參數解析不出來（標紅）
ARG_PREVIEW_CHARS = 80

# 印不出方塊／符號字元的終端機（例如舊版 cmd 的 cp950）改用 ASCII 對應字。
_GLYPH_FALLBACK = {
    "⏺": "*", "⎿": ">", "✻": "*", "✗": "x", "✓": "+", "✱": "*", "○": "o", "✉": "M",
    "·": ".", "…": "...", "≥": ">=", "≤": "<=", "→": "->", "█": "#", "─": "-",
    "═": "=", "╭": "+", "╮": "+", "╰": "+", "╯": "+", "│": "|", "—": "-",
    "●": "#", "◎": "-", "■": "#", "❯": ">", "✔": "+", "☐": "o", "⊘": "-", "←": "<-",
    "↑": "^", "↓": "v", "⏵": ">",
}


def _enc(target: str | Console | None) -> str:
    if isinstance(target, str):
        return target or "utf-8"
    return getattr(target, "encoding", None) or "utf-8"


_CAN_PRINT: dict[tuple[str, str], bool] = {}


def can_print(target: str | Console | None, ch: str) -> bool:
    """這台終端機印不印得出這個字元（結果快取，safe() 會逐字問）。
    快取鍵用編碼名而不是 Console 的 id：id 會被回收後重用，跨 Console 生命週期會拿到錯的值。"""
    enc = _enc(target)
    key = (enc, ch)
    v = _CAN_PRINT.get(key)
    if v is None:
        try:
            ch.encode(enc)
            v = True
        except (UnicodeEncodeError, LookupError):
            v = False
        _CAN_PRINT[key] = v
    return v


def glyph(target: str | Console | None, ch: str) -> str:
    """圖示字元（⏺ ⎿ ✻ …）：終端機印不出來時換成 ASCII 對應字。"""
    return ch if can_print(target, ch) else _GLYPH_FALLBACK.get(ch, "?")


def safe(target: str | Console | None, text: str) -> str:
    """把印不出來的字元換成 ASCII 對應字（逐字檢查，中文在 Big5 下仍然保留）。"""
    if can_print(target, text):
        return text
    out = []
    for ch in text:
        if can_print(target, ch):
            out.append(ch)
        else:
            out.append(_GLYPH_FALLBACK.get(ch, "?"))
    return "".join(out)


def fmt_k(n: int) -> str:
    """1234 → 1.2k；不到 1000 就原樣。（與 /usage 長以來的格式一致）"""
    n = int(n or 0)
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def fmt_n(n: int) -> str:
    return f"{int(n or 0):,}"


def fmt_pct(a: int, b: int) -> str:
    return f"{(a * 100 // b)}%" if b else "-"


def fmt_s(sec: float | None) -> str:
    if not sec:
        return ""
    return f"{sec:.1f}s" if sec < 10 else f"{sec:.0f}s"


def bar_style(ratio: float) -> str:
    """上下文佔比：<50% 綠、50–80% 黃、≥80% 紅（80% 就是摘要門檻附近）。"""
    if ratio >= 0.8:
        return "red"
    if ratio >= 0.5:
        return "yellow"
    return "green"


def water_style(tokens: int, clear_at: int, summarize_at: int) -> str:
    """上下文的水位顏色，看的是真正的壓縮門檻：低於 clear_at 綠（還沒動）、clear_at 起黃（舊工具輸出會被清掉）、
    summarize_at 起紅（對話會被摘要）。兩個門檻相等時紅優先。"""
    if tokens >= summarize_at:
        return "red"
    return "yellow" if tokens >= clear_at else "green"


def context_level(tokens: int, window: int, clear_at: int = 0, summarize_at: int = 0) -> str:
    """上下文百分比與進度條的顏色。狀態列、/usage、/status 都走這一個：同一個 token 數到處同一個顏色。
    有真正的壓縮門檻就照水位（water_style），沒給就照佔比（bar_style）；沒有視窗就是 dim。"""
    if window <= 0:
        return "dim"
    return water_style(tokens, clear_at, summarize_at) if clear_at > 0 and summarize_at > 0 else bar_style(tokens / window)


def usage_bar(console: Console, cur: int, window: int, width: int | None = None, *, style: str | None = None) -> Text:
    """上下文使用條，寬度依終端機自動縮，印不出方塊時用 # 與 .。style 預設照佔比（bar_style），水位條自己給。"""
    if window <= 0:
        return Text("", style="dim")
    avail = width if width is not None else max(12, min(32, (console.width or 80) - 44))
    filled = min(avail, max(0, round(cur * avail / window)))
    full, empty = ("█", "·") if can_print(console, "█") else ("#", ".")
    t = Text()
    t.append(full * filled, style=style or bar_style(cur / window))
    t.append(empty * (avail - filled), style="#334155")
    return t


def kv_table(rows: list[tuple[str, str | Text]], *, label_style: str = "dim") -> Table:
    """兩欄無框表格：用 Rich 排版，中文全形字元不會讓對齊跑掉。"""
    t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0), expand=False)
    t.add_column(no_wrap=True, style=label_style, min_width=max((cell_len(k) for k, _ in rows), default=0))
    t.add_column(overflow="fold")
    for k, v in rows:
        t.add_row(Text(k, style=label_style), v if isinstance(v, Text) else Text(str(v)))
    return t


def data_table(columns: list[str], rows: list[list], *, align: str = "right",
               wrap_columns: tuple[int, ...] = ()) -> Table:
    """有表頭的资料表（/usage 依 agent、/context 上下文分解）。第一欄靠左，其餘靠右。
    儲存格給字串或 Text（要加粗的合計列給 Text）。
    `wrap_columns` 指定哪些欄（0-based）可以換行，預設全部不換行、超寬就被切掉。"""
    t = Table(box=box.SIMPLE_HEAVY, header_style=f"bold {current_theme().accent}", pad_edge=False,
              padding=(0, 1, 0, 0), expand=False)
    for i, c in enumerate(columns):
        t.add_column(c, no_wrap=i not in wrap_columns, justify="left" if i == 0 else align)
    for r in rows:
        t.add_row(*[x if isinstance(x, Text) else Text(str(x)) for x in r])
    return t


def section(console: Console, title: str, renderable, *, subtitle: str = "") -> Panel:
    """指令輸出的區塊框（/usage、/context 用同一個外觀）。"""
    return Panel(renderable, title=safe(console, title), subtitle=safe(console, subtitle),
                 border_style=current_theme().accent, padding=(0, 1), expand=False)


def task_status_bits(console: Console, tasks: list) -> list[Text]:
    """把任務清單濃縮成狀態列用的片段：進行中優先，其次待辦數，否則 idle。"""
    in_progress = sorted(
        (t for t in tasks if getattr(t, "status", None) == "in_progress"),
        key=lambda t: int(t.id) if str(getattr(t, "id", "")).isdigit() else 10**9,
    )
    if in_progress:
        first = in_progress[0]
        subj = first.subject if len(first.subject) <= 30 else first.subject[:29] + safe(console, "…")
        bit = Text()
        bit.append(safe(console, "✱"), style="bold #c084fc")
        bit.append(f" #{first.id}", style="#7dd3fc")
        bit.append(f" {subj}")
        if getattr(first, "owner", ""):
            bit.append(f" ({first.owner})", style="#a5b4fc")
        bits = [bit]
        if len(in_progress) > 1:
            bits.append(Text(f"+{len(in_progress) - 1} 進行中", style="#94a3b8"))
        return bits
    pending = [t for t in tasks if getattr(t, "status", None) == "pending"]
    if pending:
        bit = Text()
        bit.append(safe(console, "○") + " ", style="#facc15")
        bit.append(f"{len(pending)} 待辦", style="#cbd5e1")
        return [bit]
    return [Text("idle", style="#64748b")]


def _crop_cells(line: Text, cells: int) -> None:
    """就地把 line 截到不超過 cells 格。全形字切在半個的時候直接不要它：Rich 的 truncate 會補一個空白，
    結尾的 … 前面就多出一格空白。"""
    keep = len(line.plain)
    while keep and cell_len(line.plain[:keep]) > cells:
        keep -= 1
    line.right_crop(len(line.plain) - keep)


def _clip(console: Console, line: Text, width: int) -> None:
    """就地把 line 截到 width 格；印得出 … 就用它結尾，否則用 ...。"""
    if line.cell_len <= width:
        return
    if can_print(console, "…"):
        _crop_cells(line, width - 1)
        line.append("…")
    elif width >= 3:
        _crop_cells(line, width - 3)
        line.append("...", style="dim")
    else:
        _crop_cells(line, width)


MIN_BAR_CELLS = 4    # 狀態列太窄時先把上下文進度條縮到這麼寬，再縮短任務
MIN_TASK_CELLS = 8   # 任務縮短後最少留這麼寬；再窄就連進度條都拿掉，最後才丟任務


def status_line(console: Console, *, task_bits: list[Text] | None, usage: dict,
                ctx_tokens: int, window: int, bar_width: int = 12,
                clear_at: int = 0, summarize_at: int = 0, mode: str | None = None) -> Text:
    """單行即時狀態列，永遠一列、不換行。由左到右：目前任務 · 上下文水位 · token 與輪數 · 上次請求耗時 · 模式提示。
    窄了依序丟掉模式提示、token 與輪數、上次請求耗時；任務與上下文水位最後才動（先縮進度條，再縮短任務），
    還是放不下才整行截斷。clear_at／summarize_at 是真正的壓縮門檻，水位顏色照它們上色（沒給就照佔比）；
    mode 為 None 表示不顯示模式提示。上次請求耗時來自 usage 的 last_request_s（Done 結束時記下的事實）。"""
    sep = f" {safe(console, '·')} "
    segs: dict[str, Text] = {}
    if task_bits:
        task = Text(no_wrap=True)
        for i, bit in enumerate(task_bits):
            if i:
                task.append(" ")
            task.append_text(bit)
        segs["task"] = task
    tokens = Text(no_wrap=True)
    tokens.append(safe(console, f"↑{fmt_k(usage.get('prompt_tokens', 0) or 0)}"), style="#7dd3fc")
    tokens.append(" ")
    tokens.append(safe(console, f"↓{fmt_k(usage.get('completion_tokens', 0) or 0)}"), style="#c084fc")
    if (usage.get("turns", 0) or 0) > 0:
        tokens.append(sep, style="dim")
        tokens.append(f"{usage['turns']} 輪", style="#a5b4fc")
    segs["tokens"] = tokens
    if dur := fmt_s(usage.get("last_request_s")):
        segs["last"] = Text(f"上次 {dur}", style="dim", no_wrap=True)
    if mode is not None:
        hint = f"{safe(console, '⏵⏵')} {mode}（Shift+Tab 切換）" if mode != "default" else "Shift+Tab 切換模式"
        segs["hint"] = Text(hint, style="dim" if mode == "default" else "yellow", no_wrap=True)

    level = context_level(ctx_tokens, window, clear_at, summarize_at) if window > 0 else ""

    def ctx_seg(bar_w: int) -> Text:
        t = Text(no_wrap=True)
        t.append("ctx ", style="dim")
        t.append(fmt_pct(ctx_tokens, window), style=level)
        if bar_w > 0:
            t.append(" ")
            t.append_text(usage_bar(console, ctx_tokens, window, width=bar_w, style=level))
        t.append(f" {fmt_k(ctx_tokens)}/{fmt_k(window)}", style="#94a3b8")
        return t

    def compose(names: list[str], bar_w: int = bar_width, task_cells: int | None = None) -> Text:
        line = Text(no_wrap=True)
        line.append(safe(console, "⏺") + " ", style="#67e8f9")
        for i, name in enumerate(names):
            if i:
                line.append(sep, style="dim")
            seg = ctx_seg(bar_w) if name == "ctx" else segs[name]
            if name == "task" and task_cells is not None:
                seg = seg.copy()
                _clip(console, seg, task_cells)
            line.append_text(seg)
        return line

    names = [n for n in ("task", "ctx", "tokens", "last", "hint") if n in segs or (n == "ctx" and window > 0)]
    width = console.width or 80
    for drop in ("hint", "tokens", "last"):   # 最不重要的先丟
        if compose(names).cell_len <= width:
            break
        if drop in names:
            names.remove(drop)
    line = compose(names)
    if line.cell_len > width and "ctx" in names:
        # 還放不下：先把進度條縮到 MIN_BAR_CELLS，再縮短任務（不低於 MIN_TASK_CELLS）並把進度條縮到沒有；都不行就丟掉任務
        task_len = segs["task"].cell_len if "task" in names else 0
        tries = [(w, False) for w in range(bar_width, MIN_BAR_CELLS - 1, -1)]
        tries += [(w, True) for w in range(min(bar_width, MIN_BAR_CELLS), -1, -1)]
        for bar_w, shorten in tries:
            line = compose(names, bar_w)
            over = line.cell_len - width
            if over > 0 and shorten and task_len - over >= MIN_TASK_CELLS:
                line = compose(names, bar_w, task_len - over)
                over = 0
            if over <= 0:
                break
        else:
            line = compose([n for n in names if n != "task"], 0)
    _clip(console, line, width)
    return line



def strip_diff_headers(lines: list[str]) -> list[str]:
    """去掉每個檔案區段（開頭或 diff --git 之後、第一個 @@ 之前）的 ---／+++／index 檔頭，內容行原樣保留。"""
    out, in_header = [], True
    for ln in lines:
        if ln.startswith("diff --git"):
            in_header = True
        elif ln.startswith("@@"):
            in_header = False
        elif in_header and ln.startswith(("--- ", "+++ ", "index ")):
            continue
        out.append(ln)
    return out


def diff_line_style(line: str) -> str:
    """unified diff 的一行：新增綠、刪除紅、區段標頭青，其餘（前後文）淡色。"""
    if line.startswith("+"):
        return "green"
    if line.startswith("-"):
        return "red"
    if line.startswith("diff --git"):
        return "bold"
    return "cyan dim" if line.startswith("@@") else "dim"


def tool_style(name: str) -> tuple[str, str]:
    """依工具性質回傳 (圓點樣式, 工具名樣式)，長對話中一眼區分讀／寫／執行／網路／協作。"""
    low = name.lower()
    if any(k in low for k in ("edit", "write", "patch", "update", "create", "delete", "remove", "mkdir")):
        return "#a855f7", "bold #d8b4fe"
    if any(k in low for k in ("bash", "shell", "exec", "command", "run_", "terminal", "job")):
        return "#f59e0b", "bold #fde047"
    if any(k in low for k in ("task", "agent", "team", "worktree", "askuser", "ask_user")):
        return "#ec4899", "bold #f9a8d4"
    if low.startswith("mcp") or any(k in low for k in ("web", "browser", "fetch", "http", "url")):
        return "#14b8a6", "bold #5eead4"
    if any(k in low for k in ("read", "glob", "grep", "search", "find", "list", "ls", "symbol", "view", "stat", "diff", "git")):
        return "#38bdf8", "bold #7dd3fc"
    return "#34d399", "bold #67e8f9"


def tool_head(console: Console, name: str, agent: str, summary: str, dot_style: str | None = None) -> Text:
    """工具呼叫的標題行 `⏺ 名稱(參數)`：名稱依工具性質上色（tool_style）。⏺ 預設同一個性質色；
    卡片自己傳 dot_style，依執行狀態給（執行中黃、成功綠、出錯紅）。"""
    kind_dot, name_style = tool_style(name)
    t = Text()
    t.append(glyph(console, "⏺") + " ", style=dot_style or kind_dot)
    t.append(("" if agent == "lead" else f"[{agent}] ") + name, style=name_style)
    if summary == BAD_ARGS:
        t.append(f"({BAD_ARGS})", style="red")
    else:
        t.append("(", style="dim")
        t.append(summary, style="#cbd5e1")
        t.append(")", style="dim")
    return t


def fmt_args(args: dict) -> str:
    if not args:
        return ""
    if len(args) == 1:
        val = next(iter(args.values()))
        s = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
    else:
        s = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in args.items())
    s = s.replace("\n", "\\n")
    return s if len(s) <= ARG_PREVIEW_CHARS else s[: ARG_PREVIEW_CHARS - 1] + "…"


def classify_result(e: ev.ToolResult) -> tuple[str, bool]:
    """(要顯示的內容, 是不是 diff)。AskUser 的回答已經由回答者印在畫面上，只留一行摘要；diff 要沒出錯、
    開頭幾行有 +++ 檔頭、而且有 @@ 區段標頭。"""
    content = e.content
    if e.name == "AskUser" and (summary := result_summary(e.content)):
        content = summary
    lines = content.strip().splitlines() or ["(no output)"]
    is_diff = (not e.is_error and any(ln.startswith("+++ ") for ln in lines[:4])
               and any(ln.startswith("@@") for ln in lines))
    return content, is_diff


def output_lines(content: str, is_diff: bool) -> list[str]:
    """工具輸出的行；diff 去掉每個檔案的檔頭。空輸出是一行 (no output)。"""
    lines = content.strip().splitlines() or ["(no output)"]
    return strip_diff_headers(lines) if is_diff else lines


def result_rows(console: Console, lines: list[str], *, is_diff: bool, is_error: bool, limit: int,
                chars: int, left_out: str = "另 {n} 行",
                hint: str = "") -> tuple[list[tuple[str, str]], tuple[str, str] | None]:
    """工具結果要畫的 (文字, 樣式)：前 limit 行，以及行數超過時「另 N 行」那一行（沒超過是 None）。
    卡片與非卡片模式的終端機輸出共用，兩邊的字一樣。"""
    mark = safe(console, "✗ ") if is_error else ""
    rows = []
    for i, ln in enumerate(lines[:limit]):
        pre = f"  {glyph(console, '⎿')} " if i == 0 else "    "
        style = "red" if is_error else (diff_line_style(ln) if is_diff and i else "dim")
        rows.append((pre + mark + ln, style))
    more = None
    if len(lines) > limit:
        more = (f"    {glyph(console, '…')} {left_out.format(n=len(lines) - limit)}（共 {fmt_n(chars)} 字）{hint}", "dim")
    return rows, more


def is_cut(card: ToolCard, preview_lines: int = RESULT_PREVIEW_LINES, diff_lines: int = DIFF_PREVIEW_LINES) -> bool:
    """這張卡片的輸出被截短了嗎（Ctrl+O 才有東西可以展開）。執行中與已中斷的卡片沒有輸出。"""
    if card.state not in ("success", "error"):
        return False
    return len(output_lines(card.content, card.is_diff)) > (diff_lines if card.is_diff else preview_lines)


CARD_STATE_STYLE = {"running": "yellow", "success": "green", "error": "red", "canceled": "dim"}
THINKING_STYLE = "#94a3b8 italic"   # 思考卡片的文字（✻ 用主題的 thinking_star）


def card_text(console: Console, card: ToolCard, expanded: bool, *, preview_lines: int = RESULT_PREVIEW_LINES,
              diff_lines: int = DIFF_PREVIEW_LINES) -> Text:
    """一張工具卡片的完整文字：標題（⏺ 的顏色看狀態），再來是結果（和非卡片模式同一個格式）、執行中或已中斷。
    輸出被截短時「另 N 行」那一行帶（Ctrl+O 展開）；展開時畫到 CARD_EXPANDED_LINES 行，並帶（Ctrl+O 收合）。"""
    t = tool_head(console, card.name, card.agent, card.args_summary, CARD_STATE_STYLE[card.state])
    body: list[tuple[str, str]] = []
    if card.state == "running":
        body.append((f"  {glyph(console, '⎿')} 執行中{glyph(console, '…')}" + (f" {card.progress}" if card.progress else ""),
                     "dim"))
    elif card.state == "canceled":
        body.append((f"  {glyph(console, '⎿')} 已中斷", "dim"))
    else:
        lines = output_lines(card.content, card.is_diff)
        cut = len(lines) > (diff_lines if card.is_diff else preview_lines)
        error = card.state == "error"
        if expanded and cut:
            body, more = result_rows(console, lines, is_diff=card.is_diff, is_error=error, limit=CARD_EXPANDED_LINES,
                                     chars=len(card.content), left_out="另 {n} 行未顯示", hint="（Ctrl+O 收合）")
            more = more or (f"    {glyph(console, '…')} 已全部展開（共 {fmt_n(len(card.content))} 字）（Ctrl+O 收合）", "dim")
        else:
            body, more = result_rows(console, lines, is_diff=card.is_diff, is_error=error, chars=len(card.content),
                                     limit=diff_lines if card.is_diff else preview_lines, hint="（Ctrl+O 展開）")
        if more is not None:
            body.append(more)
    for text, style in body:
        t.append("\n")
        t.append(text, style=style)
    return t


def thinking_text(console: Console, card: ThinkingCard, expanded: bool) -> Text:
    """一段思考：串流中是一行「✻ 思考中… N 字」；結束後收合成「✻ 思考 N 字（Ctrl+O 展開）」，展開時全文（淡色斜體，
    和非卡片時代一樣）接在標題下，最多 CARD_EXPANDED_LINES 行。"""
    def head(label: str) -> Text:
        t = Text()
        t.append(glyph(console, "✻"), style=current_theme().thinking_star)
        t.append(f" {label}", style=THINKING_STYLE)
        return t

    if not card.done:
        return head(f"思考中{glyph(console, '…')} {card.chars} 字")
    if not expanded:
        return head(f"思考 {card.chars} 字（Ctrl+O 展開）")
    lines = card.text.strip().splitlines()
    t = head(f"思考 {card.chars} 字（Ctrl+O 收合）")
    for ln in lines[:CARD_EXPANDED_LINES]:
        t.append("\n  " + ln, style=THINKING_STYLE)
    if len(lines) > CARD_EXPANDED_LINES:
        t.append(f"\n  {glyph(console, '…')} 另 {len(lines) - CARD_EXPANDED_LINES} 行未顯示", style=THINKING_STYLE)
    return t


def is_collapsible(card: Card, preview_lines: int = RESULT_PREVIEW_LINES, diff_lines: int = DIFF_PREVIEW_LINES) -> bool:
    """Ctrl+O 對這張卡片有沒有東西可以展開或收合：輸出被截短的工具卡片，或已經結束、有內容的思考。"""
    if isinstance(card, ThinkingCard):
        return card.done and card.chars > 0
    return is_cut(card, preview_lines, diff_lines)


class JsonOutput:
    """-p 的機器可讀輸出：stream=True 每個事件一行 JSON；否則結束時只印一個 result 物件。"""

    def __init__(self, stream: bool, session_id: str, write: Callable[[str], Any] | None = None):
        self.stream, self.session_id = stream, session_id
        self.write = write or (lambda line: print(line, flush=True))

    def _emit(self, data: dict) -> None:
        self.write(json.dumps(data, ensure_ascii=False, default=str))

    def handle(self, e: ev.Event) -> None:
        if self.stream:
            self._emit(e.to_dict())
        elif isinstance(e, ev.Done):
            self._emit({"type": "result", "result": e.final_text, "stop_reason": e.stop_reason, "turns": e.turns,
                        "usage": e.usage, "duration_s": e.duration_s, "session_id": self.session_id})

    def end_stream(self) -> None:
        pass

    def begin_request(self) -> None:
        pass

    def end_request(self) -> None:
        pass


STOP_LABELS = {"end_turn": "完成", "interrupted": "已中斷", "max_turns": "達輪數上限",
               "token_budget": "達 token 預算",
               "hook_stop": "hook 要求停止", "stop_blocked": "on_stop hook 不放行", "error": "出錯"}


def _doing(state: AppState, label: str) -> AppState:
    """lead 現在在做 label。標籤沒變就原樣回傳，狀態不變，不會通知畫面。請求計時只在還沒開始時補上
    （正常由 begin_request 先記好），換標籤不會讓已經過的秒數歸零。"""
    if state.activity is not None and state.activity.label == label:
        return state
    started = state.request_started if state.request_started is not None else time.monotonic()
    return replace(state, activity=Activity(label), request_started=started)


class Renderer:
    def __init__(self, console: Console | None = None, *,
                 window: int | Callable[[], int] = 0, context_fn=None,
                 thresholds_fn: Callable[[], tuple[int, int] | None] | None = None,
                 status_fn: Callable[[], Text | None] | None = None,
                 on_event: Callable[[ev.Event], None] | None = None,
                 ui_store: AppStateStore | None = None,
                 result_preview_lines: int = RESULT_PREVIEW_LINES,
                 diff_preview_lines: int = DIFF_PREVIEW_LINES,
                 clock: Callable[[], float] = time.monotonic):
        """window / context_fn 只用來在結束摘要裡顯示上下文佔比（給 /usage 同一套算法）。
        window 可以是數字，或回傳數字的函式：視窗是模型節點的事實，會隨探測結果與換模型而變，傳函式才不會拿到過期的快照。
        thresholds_fn 回傳 (clear_at, summarize_at)：摘要裡的條跟狀態列同走水位顏色；沒給或回 None 就退回照佔比。"""
        self.console = console or Console(highlight=False)
        self.thresholds_fn = thresholds_fn
        self.result_preview_lines = result_preview_lines
        self.diff_preview_lines = diff_preview_lines
        self._window = window
        self.context_fn = context_fn
        self.status_fn = status_fn
        self.status_sink: Callable[[Text], bool] | None = None   # 回傳 True 表示狀態列已由別處畫了（輸入框的工具列）
        # 全螢幕接上它：工具呼叫變成一張卡片，用 (卡片 id, 卡片文字) 新增或就地更新；沒接上（--no-tui、-p）就照舊逐行印
        self.card_sink: Callable[[str, Text], None] | None = None
        self._card_seq = 0
        self._call_cards: dict[str, str] = {}   # 還沒回結果的工具呼叫：tool_call_id → 卡片 id
        self.on_event = on_event
        self.ui_store = ui_store if ui_store is not None else AppStateStore()
        self._kind: str | None = None
        self._mid_line = False
        self._on_status_line = False
        self._thinking_chars = 0
        self._thinking_parts: list[str] = []     # 卡片模式才收全文；串流中放在這裡，結束時才一次寫進狀態
        self._thinking_id: str | None = None
        self._thinking_put_at = 0.0
        self._clock = clock   # 思考區塊的更新節流用

    @property
    def window(self) -> int:
        """目前的上下文視窗（tokens）；建立時給的是函式就每次現算。"""
        w = self._window
        return int((w() if callable(w) else w) or 0)

    @window.setter
    def window(self, value: int | Callable[[], int]) -> None:
        self._window = value

    def print_status(self, *, inline: bool = True) -> None:
        """印出即時狀態列；inline=True 且為 TTY 時原地覆寫，否則換行印純文字。"""
        if self.status_fn is None:
            return
        bar = self.status_fn()
        if bar is None:
            return
        if self.status_sink is not None and self.status_sink(bar):
            return   # 請求執行中的輸入框把狀態列畫在它自己的工具列：這裡不在輸出流裡留一行不換行的字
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
        """一次請求結束的摘要：輪數、token、耗時、上下文佔比。
        （用分隔線 + 一行，不用 Panel：每次請求都印一個框在長對話裡太吵）"""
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
        line.append(" · ", style="dim")
        line.append(f"{e.turns} 輪", style="#a5b4fc")
        if u.get("prompt_tokens") or u.get("completion_tokens"):
            line.append(" · ", style="dim")
            line.append(fmt_k(u.get("prompt_tokens", 0)), style="#7dd3fc")
            line.append(" in / ", style="dim")
            line.append(fmt_k(u.get("completion_tokens", 0)), style="#c084fc")
            line.append(" out", style="dim")
        dur = fmt_s(e.duration_s)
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

    def _w(self, text: str, style: str = "") -> None:
        if self._on_status_line:
            if self.console.is_terminal:
                self.console.file.write("\x1b[2K\r")
            self._on_status_line = False
        # 模型輸出的文字原樣印（不換字），只有 harness 自己加的圖示走 _g()
        self.console.print(Text(text, style=style), end="", soft_wrap=True)
        if text:
            self._mid_line = not text.endswith("\n")

    def _line(self, text: str, style: str = "") -> None:
        self.end_stream()
        self.console.print(Text(safe(self.console, text), style=style), soft_wrap=True)

    def note(self, text: str, style: str = "dim") -> None:
        """在事件之外印一行提示：先收掉串流到一半的字與狀態列，不會黏在它們後面（輸入層的「已排入」用）。"""
        self._line(text, style)

    def _g(self, ch: str) -> str:
        return glyph(self.console, ch)

    def _show_card(self, card: Card) -> None:
        expanded = card.id in self.ui_store.get().expanded
        if isinstance(card, ThinkingCard):
            text = thinking_text(self.console, card, expanded)
        else:
            text = card_text(self.console, card, expanded, preview_lines=self.result_preview_lines,
                             diff_lines=self.diff_preview_lines)
        self.card_sink(card.id, text)

    def _set_card(self, card: Card) -> None:
        self.ui_store.update(put_card(card))
        self._show_card(card)

    def _card_for(self, tool_call_id: str) -> ToolCard | None:
        card_id = self._call_cards.get(tool_call_id)
        card = next((c for c in reversed(self.ui_store.get().cards) if c.id == card_id), None) if card_id else None
        return card if isinstance(card, ToolCard) else None

    def toggle_latest_card(self) -> bool:
        """Ctrl+O：展開或收合最新一個可以展開的項目（輸出被截短的工具卡片，或結束了的思考），回傳有沒有這樣的項目。"""
        if self.card_sink is None:
            return False
        card = next((c for c in reversed(self.ui_store.get().cards)
                     if is_collapsible(c, self.result_preview_lines, self.diff_preview_lines)), None)
        if card is None:
            return False
        self.ui_store.update(toggle_expanded(card.id))
        self._show_card(card)
        return True

    def _cancel_running_cards(self) -> None:
        """請求結束了還在執行中的卡片：結果不會再來，標成已中斷並更新畫面上那一塊。被中斷的請求不會送出 Done，所以 end_request 也要做。"""
        self._call_cards.clear()
        if self.card_sink is None:
            return
        running = {c.id for c in self.ui_store.get().cards if isinstance(c, ToolCard) and c.state == "running"}
        if running:
            self.ui_store.update(cancel_running)
            for card in self.ui_store.get().cards:
                if card.id in running:
                    self._show_card(card)

    def end_stream(self) -> None:
        """收掉串流到一半的東西。思考在這裡結束（每條離開路徑都經過這裡）：卡片模式把串流中的一行換成收合的區塊，
        否則印一行「思考 N 字」。"""
        chars = self._thinking_chars if self._kind == "thinking" else 0
        card_id, parts = self._thinking_id, self._thinking_parts
        self._kind = None
        self._thinking_chars = 0
        self._thinking_id, self._thinking_parts = None, []
        if chars and card_id is not None and self.card_sink is not None:
            self._set_card(ThinkingCard(card_id, chars, "".join(parts), done=True))
        elif chars:
            self._line(f"✻ 思考 {chars} 字", "dim italic")
        if self._mid_line:
            self.console.print()
            self._mid_line = False
        if self._on_status_line:
            if self.console.is_terminal:
                self.console.file.write("\x1b[2K\r")
            self._on_status_line = False

    def begin_request(self) -> None:
        """請求開始：第一輪的 TurnStart 之前還有 hook、壓縮這些不吐字的步驟，活動列先寫「處理中」，不要空白。"""
        now = time.monotonic()
        self.ui_store.update(lambda s: _doing(replace(s, request_started=now), "處理中"))

    def end_request(self) -> None:
        """請求結束（不論怎麼結束）：清掉正在做的事、執行中的工具與等待確認。被中斷的請求不會送出 Done，只靠 Done 清不到。"""
        self.ui_store.update(idle)
        self._cancel_running_cards()

    def _prefix(self, agent: str) -> str:
        return "" if agent == "lead" else f"[{agent}] "

    def handle(self, e: ev.Event) -> None:
        if self.on_event is not None:
            self.on_event(e)
        # 任何 agent（含子 agent）的 Usage 都先更新狀態列，不因非 lead 被濾掉
        if isinstance(e, ev.Usage):
            if self.console.is_terminal:
                self.print_status(inline=True)
            return
        # 子 agent 的思考與文字不即時顯示（只顯示它的工具呼叫與最後結果），避免和主 agent 的輸出交錯
        if e.agent != "lead" and isinstance(e, (ev.ThinkingDelta, ev.TextDelta, ev.StreamRestart, ev.Done,
                                                ev.TurnStart, ev.TurnEnd)):
            return
        update = self.ui_store.update
        if isinstance(e, ev.ThinkingDelta):
            if self._kind != "thinking":
                self.end_stream()
                self._kind = "thinking"
                update(lambda s: _doing(s, "思考中"))
                if self.card_sink is not None:
                    self._card_seq += 1
                    self._thinking_id = f"think{self._card_seq}"
                    self._thinking_put_at = float("-inf")
            self._thinking_chars += len(e.text)
            if self._thinking_id is not None:
                self._thinking_parts.append(e.text)
                now = self._clock()
                if self._thinking_chars and now - self._thinking_put_at >= THINKING_PUT_INTERVAL_S:
                    self._thinking_put_at = now
                    self._set_card(ThinkingCard(self._thinking_id, self._thinking_chars))
        elif isinstance(e, ev.TextDelta):
            if self._kind != "text":
                self.end_stream()
                self._kind = "text"
                update(lambda s: _doing(s, "回覆中"))
            self._w(e.text)
        elif isinstance(e, ev.ToolCall):
            self.end_stream()
            tool = RunningTool(e.id, e.name, e.agent)
            update(lambda s: _doing(replace(s, tools=(*(t for t in s.tools if t.id != e.id), tool)),
                                    f"執行 {self._prefix(e.agent)}{e.name}"))
            # AskUser 的參數是一大包問題：只顯示各題的標題
            summary = (BAD_ARGS if "_raw" in e.args
                       else (call_headers(e.args) if e.name == "AskUser" else "") or fmt_args(e.args))
            if self.card_sink is not None:
                self._card_seq += 1
                card = ToolCard(f"tool{self._card_seq}", e.name, e.agent, summary)
                self._call_cards[e.id] = card.id
                self._set_card(card)
            else:
                self.console.print(tool_head(self.console, e.name, e.agent, summary), soft_wrap=True)
            if self.console.is_terminal:
                self.print_status(inline=True)
        elif isinstance(e, ev.ToolResult):
            update(lambda s: replace(s, tools=tuple(t for t in s.tools if t.id != e.tool_call_id)))
            content, is_diff = classify_result(e)
            state = "error" if e.is_error else "success"
            if self.card_sink is not None:
                # 結果填進它自己那張卡片（平行呼叫的結果不照順序回來）；沒有對應的呼叫才另開一張。更新不打斷串流中的那一行
                card = self._card_for(e.tool_call_id)
                if card is None:
                    self.end_stream()
                    self._card_seq += 1
                    card = ToolCard(f"tool{self._card_seq}", e.name, e.agent, "")
                self._call_cards.pop(e.tool_call_id, None)
                self._set_card(replace(card, state=state, content=content, is_diff=is_diff, progress=""))
            else:
                self.end_stream()
                limit = self.diff_preview_lines if is_diff else self.result_preview_lines
                rows, more = result_rows(self.console, output_lines(content, is_diff), is_diff=is_diff,
                                         is_error=e.is_error, limit=limit, chars=len(e.content))
                for text, style in rows:
                    self.console.print(Text(text, style=style), soft_wrap=True)
                if more is not None:
                    self.console.print(Text(more[0], style=more[1]))
        elif isinstance(e, ev.PermissionRequest):
            approval = Approval(e.tool_call_id, e.agent, e.tool, e.reason)
            update(lambda s: replace(s, approval=approval))
            self._line(f"? {self._prefix(e.agent)}{e.tool} 需要確認：{e.reason}", "yellow")
        elif isinstance(e, ev.PermissionDecision):
            update(lambda s: replace(s, approval=None)
                   if s.approval is not None and s.approval.tool_call_id == e.tool_call_id else s)
            if e.verdict == "deny" and e.source != "user":
                self._line(f"· 已拒絕 {e.tool}：{e.reason}", "red dim")
            elif e.verdict == "allow" and e.remember and not e.rules:
                self._line(f"· 沒有記住 {e.tool} 的「一律允許」，下次還會再問", "yellow dim")
        elif isinstance(e, ev.ToolProgress):
            # 進度更新頻繁，不逐筆印行：只寫進 ui_store（那個工具的 progress 與正在做的事）並刷新狀態列
            pct = f" {e.percent:.0f}%" if e.percent is not None else ""
            text = f"{e.message}{pct}".strip()
            label = f"{self._prefix(e.agent)}{e.name}：{text}" if text else f"執行 {self._prefix(e.agent)}{e.name}"

            def progress(s: AppState) -> AppState:
                tools = tuple(replace(t, progress=text) if t.id == e.tool_call_id else t for t in s.tools)
                return _doing(replace(s, tools=tools), label)

            update(progress)
            if self.card_sink is not None and (card := self._card_for(e.tool_call_id)) is not None \
                    and card.progress != text:
                self._set_card(replace(card, progress=text))
            if self.console.is_terminal:
                self.print_status(inline=True)
        elif isinstance(e, ev.RepetitionWarning):
            update(lambda s: _doing(s, "重複輸出已中止"))
            pattern = " ".join(e.pattern.split())
            pattern = pattern if len(pattern) <= 60 else pattern[:59] + "…"
            detail = f"，重複 {e.repeat_count} 次" if e.repeat_count else ""
            self._line(f"⚠ {self._prefix(e.agent)}模型輸出陷入重複（{e.channel}{detail}，"
                       f"{e.reason}），已中止這次串流" + (f"：{pattern}" if pattern else ""), "yellow")
        elif isinstance(e, ev.BackgroundJobDone):
            self._line(f"· 背景工作 {e.job_id} 結束（exit {e.exit_code}）：{e.command}",
                       "#34d399" if e.exit_code == 0 else "#fbbf24")
        elif isinstance(e, ev.CompactionStarted):
            what = "清除舊的工具輸出" if e.kind == "clear" else "摘要對話"
            why = "伺服器回報上下文超長，" if e.reason == "overflow" else ""
            self._line(f"· {why}上下文約 {fmt_k(e.tokens_before)} tokens，{what}中…", "#a78bfa")
        elif isinstance(e, ev.CompactionDone):
            self._line(f"· 上下文已壓縮：{fmt_k(e.tokens_before)} → {fmt_k(e.tokens_after)} tokens"
                       + (f"（{e.detail}）" if e.detail else ""), "#a78bfa")
        elif isinstance(e, ev.HookRan):
            who = f"{e.event} hook {e.name if len(e.name) <= 40 else e.name[:39] + '…'}"
            if e.blocked:
                self._line(f"· {who} 阻擋：{e.reason}", "yellow")
            elif e.error:
                self._line(f"· {who} 失敗：{e.error}", "red dim")
            elif e.additional_context:
                self._line(f"· {who} 加入上下文（{len(e.additional_context)} 字）", "dim")
        elif isinstance(e, ev.TaskChanged):
            icon = {"pending": "○", "in_progress": "✱", "completed": "✓", "needs_attention": "!"}.get(e.status, "?")
            icon = self._g(icon)
            verb = "新增任務" if e.action == "created" else "任務"
            owner = f"（{e.owner}）" if e.owner and e.status == "in_progress" else ""
            task_style = {
                "completed": "#34d399",
                "in_progress": "#c084fc",
                "needs_attention": "#fbbf24",
            }.get(e.status, "#94a3b8")
            self._line(f"· {self._prefix(e.agent)}{verb} {icon} #{e.task_id} {e.subject}{owner}", task_style)
            if self.console.is_terminal:
                self.print_status(inline=True)
        elif isinstance(e, ev.SubagentSpawned):
            self._line(f"· {self._prefix(e.agent)}派出子 agent {e.name}：{e.description}", "magenta")
        elif isinstance(e, ev.SubagentFinished):
            preview = e.result_preview.replace("\n", " ")[:80]
            self._line(f"· 子 agent {e.name} 結束（{e.stop_reason}，{e.turns} 輪）：{preview}", "magenta dim")
        elif isinstance(e, ev.WorktreeCreated):
            self._line(f"· {self._prefix(e.agent)}建立 worktree：任務 #{e.task_id} → {e.path}（{e.branch}）", "cyan")
        elif isinstance(e, ev.WorktreeRemoved):
            what = "已合併並刪除" if e.merged else "已刪除"
            self._line(f"· 任務 #{e.task_id} 的 worktree {what}（分支 {e.branch} 保留）", "cyan dim")
        elif isinstance(e, ev.StreamRestart):   # 已印出的字收不回來：另起一行標明作廢，重送的回覆從新的一行開始
            self._line("· 上面這段回覆不完整，已作廢", "dim")
            update(lambda s: _doing(s, "重送中"))
        elif isinstance(e, ev.SteeringInjected):
            preview = e.text.replace("\n", " ")[:80]
            self._line(f"· 已注入你的中途指示：{preview}", "cyan")
        elif isinstance(e, ev.Notice):
            self._line(f"· {e.text}", "dim")
        elif isinstance(e, ev.TurnStart):   # 等模型回應的空檔也要有活動列：第一個字出來之前不能是空白
            update(lambda s: _doing(s, "處理中"))
        elif isinstance(e, ev.TurnEnd):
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
        elif isinstance(e, ev.Error):
            self._line(f"✗ {e.message}", "bold red")
        elif isinstance(e, ev.Done):
            self.end_stream()
            update(idle)
            self._cancel_running_cards()
            self._done_summary(e)
            self.print_status(inline=self.console.is_terminal)
