"""用 Rich 把事件流畫到終端機，風格接近 Claude Code（⏺ 工具呼叫、⎿ 結果）。

- 思考：淡色斜體串流；關閉顯示時只在結束後印一行「思考 N 字」（/thinking 切換）
- 過程事件：以「·」開頭的單行淡色文字

下半部是「共用樣式層」：`/usage`、`/context`、`/status` 與事件渲染都用同一組
表格、token 數字格式與上下文條，避免各指令各刻一套、中文全形字元對齊跑掉。
"""

from __future__ import annotations

from collections.abc import Callable
import json

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..runtime import events as ev

RESULT_PREVIEW_LINES = 4
ARG_PREVIEW_CHARS = 80
ACCENT = "#3b82f6"

# 印不出方塊／符號字元的終端機（例如舊版 cmd 的 cp950）改用 ASCII 對應字。
_GLYPH_FALLBACK = {
    "⏺": "*", "⎿": ">", "✻": "*", "✗": "x", "✓": "+", "✱": "*", "○": "o", "✉": "M",
    "·": ".", "…": "...", "≥": ">=", "≤": "<=", "→": "->", "█": "#", "─": "-",
    "═": "=", "╭": "+", "╮": "+", "╰": "+", "╯": "+", "│": "|", "—": "-",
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


def usage_bar(console: Console, cur: int, window: int, width: int | None = None) -> Text:
    """上下文使用條，寬度依終端機自動縮，印不出方塊時用 # 與 .。"""
    if window <= 0:
        return Text("", style="dim")
    avail = width if width is not None else max(12, min(32, (console.width or 80) - 44))
    filled = min(avail, max(0, round(cur * avail / window)))
    full, empty = ("█", "·") if can_print(console, "█") else ("#", ".")
    t = Text()
    t.append(full * filled, style=bar_style(cur / window))
    t.append(empty * (avail - filled), style="grey37")
    return t


def kv_table(rows: list[tuple[str, str]], *, label_style: str = "dim") -> Table:
    """兩欄無框表格：用 Rich 排版，中文全形字元不會讓對齊跑掉。"""
    t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0), expand=False)
    t.add_column(no_wrap=True, style=label_style)
    t.add_column(no_wrap=True)
    for k, v in rows:
        t.add_row(Text(k, style=label_style), Text(str(v)))
    return t


def data_table(columns: list[str], rows: list[list], *, align: str = "right",
               wrap_columns: tuple[int, ...] = ()) -> Table:
    """有表頭的资料表（/usage 依 agent、/context 上下文分解）。第一欄靠左，其餘靠右。
    儲存格給字串或 Text（要加粗的合計列給 Text）。
    `wrap_columns` 指定哪些欄（0-based）可以換行，預設全部不換行、超寬就被切掉。"""
    t = Table(box=box.SIMPLE_HEAVY, header_style=f"bold {ACCENT}", pad_edge=False,
              padding=(0, 1, 0, 0), expand=False)
    for i, c in enumerate(columns):
        t.add_column(c, no_wrap=i not in wrap_columns, justify="left" if i == 0 else align)
    for r in rows:
        t.add_row(*[x if isinstance(x, Text) else Text(str(x)) for x in r])
    return t


def section(console: Console, title: str, renderable, *, subtitle: str = "") -> Panel:
    """指令輸出的區塊框（/usage、/context 用同一個外觀）。"""
    return Panel(renderable, title=safe(console, title), subtitle=safe(console, subtitle),
                 border_style=ACCENT, padding=(0, 1), expand=False)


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
        bit.append(safe(console, "✱"), style=ACCENT)
        bit.append(f" #{first.id} {subj}")
        if getattr(first, "owner", ""):
            bit.append(f" ({first.owner})", style="dim")
        bits = [bit]
        if len(in_progress) > 1:
            bits.append(Text(f"+{len(in_progress) - 1} 進行中", style="dim"))
        return bits
    pending = [t for t in tasks if getattr(t, "status", None) == "pending"]
    if pending:
        return [Text(f"{safe(console, '○')} {len(pending)} 待辦", style="dim")]
    return [Text("idle", style="dim")]


def status_line(console: Console, *, task_bits: list[Text] | None, usage: dict,
                ctx_tokens: int, window: int, bar_width: int = 12) -> Text:
    """單行即時狀態列：目前任務 · 會話 token · 輪數 · 上下文視窗進度條。"""
    line = Text(no_wrap=True)
    line.append(safe(console, "⏺") + " ", style=ACCENT)
    sep = f" {safe(console, '·')} "
    if task_bits:
        for i, bit in enumerate(task_bits):
            if i:
                line.append(" ")
            line.append_text(bit)
        line.append(sep, style="dim")
    prompt_tok = usage.get("prompt_tokens", 0) or 0
    comp_tok = usage.get("completion_tokens", 0) or 0
    line.append(f"{fmt_k(prompt_tok)} in / {fmt_k(comp_tok)} out")
    turns = usage.get("turns", 0) or 0
    if turns > 0:
        line.append(sep, style="dim")
        line.append(f"{turns} 輪")
    if window > 0:
        line.append(sep, style="dim")
        line.append("ctx ", style="dim")
        line.append(fmt_pct(ctx_tokens, window), style=bar_style(ctx_tokens / window))
        line.append(" ")
        line.append_text(usage_bar(console, ctx_tokens, window, width=bar_width))
        line.append(f" {fmt_k(ctx_tokens)}/{fmt_k(window)}", style="dim")
    width = console.width or 80
    if line.cell_len > width:
        if can_print(console, "…"):
            line.truncate(width, overflow="ellipsis")
        elif width >= 3:
            line.truncate(width - 3, overflow="crop")
            line.append("...", style="dim")
        else:
            line.truncate(width, overflow="crop")
    return line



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


class Renderer:
    def __init__(self, console: Console | None = None, show_thinking: bool = True, *,
                 window: int = 0, context_fn=None,
                 status_fn: Callable[[], Text | None] | None = None,
                 on_event: Callable[[ev.Event], None] | None = None):
        """window / context_fn 只用來在結束摘要裡顯示上下文佔比（給 /usage 同一套算法）。"""
        self.console = console or Console(highlight=False)
        self.show_thinking = show_thinking
        self.window = window
        self.context_fn = context_fn
        self.status_fn = status_fn
        self.on_event = on_event
        self._kind: str | None = None
        self._mid_line = False
        self._on_status_line = False
        self._thinking_chars = 0

    def print_status(self, *, inline: bool = True) -> None:
        """印出即時狀態列；inline=True 且為 TTY 時原地覆寫，否則換行印純文字。"""
        if self.status_fn is None:
            return
        bar = self.status_fn()
        if bar is None:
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
        """一次請求結束的摘要：輪數、token、耗時、上下文佔比。
        （用分隔線 + 一行，不用 Panel：每次請求都印一個框在長對話裡太吵）"""
        u = e.usage or {}
        line = Text()
        line.append(self._g("─") * 6, style=ACCENT)
        line.append(" ")
        label = {"end_turn": "完成", "interrupted": "已中斷", "max_turns": "達輪數上限",
                 "token_budget": "達 token 預算", "blocked": "被 hook 擋下",
                 "hook_stop": "hook 要求停止", "error": "出錯"}.get(e.stop_reason, e.stop_reason)
        line.append(label, style="bold")
        line.append(f" · {e.turns} 輪")
        if u.get("prompt_tokens") or u.get("completion_tokens"):
            line.append(f" · {fmt_k(u.get('prompt_tokens', 0))} in / {fmt_k(u.get('completion_tokens', 0))} out")
        dur = fmt_s(e.duration_s)
        if dur:
            line.append(f" · {dur}")
        if e.stop_reason not in ("end_turn", "interrupted"):
            line.append(f" · {e.stop_reason}", style="yellow")
        cur = 0
        if self.context_fn:
            try:
                cur = self.context_fn() or 0
            except (RuntimeError, ValueError, TypeError, OSError):
                cur = 0
        if cur and self.window:
            line.append(f" · 上下文 {fmt_k(cur)}/{fmt_k(self.window)} ")
            line.append_text(usage_bar(self.console, cur, self.window, width=16))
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

    def _g(self, ch: str) -> str:
        """圖示字元（⏺ ⎿ ✻ …）：終端機印不出來時換成 ASCII 對應字。"""
        return ch if can_print(self.console, ch) else _GLYPH_FALLBACK.get(ch, "?")

    def end_stream(self) -> None:
        if self._kind == "thinking" and not self.show_thinking and self._thinking_chars:
            self._line(f"✻ 思考 {self._thinking_chars} 字（/thinking 顯示）", "dim italic")
        if self._mid_line:
            self.console.print()
            self._mid_line = False
        if self._on_status_line:
            if self.console.is_terminal:
                self.console.file.write("\x1b[2K\r")
            self._on_status_line = False
        self._kind = None
        self._thinking_chars = 0

    def _prefix(self, agent: str) -> str:
        return "" if agent == "lead" else f"[{agent}] "

    def handle(self, e: ev.Event) -> None:
        if self.on_event is not None:
            self.on_event(e)
        # 任何 agent（含子 agent 與團隊成員）的 Usage 都先更新狀態列，不因非 lead 被濾掉
        if isinstance(e, ev.Usage):
            if self.console.is_terminal:
                self.print_status(inline=True)
            return
        # 子 agent 的思考與文字不即時顯示（只顯示它的工具呼叫與最後結果），避免和主 agent 的輸出交錯
        if e.agent != "lead" and isinstance(e, (ev.ThinkingDelta, ev.TextDelta, ev.Done, ev.TurnStart, ev.TurnEnd)):
            return
        if isinstance(e, ev.ThinkingDelta):
            if self._kind != "thinking":
                self.end_stream()
                self._kind = "thinking"
                if self.show_thinking:
                    self._w(self._g("✻") + " ", "dim")
            self._thinking_chars += len(e.text)
            if self.show_thinking:
                self._w(e.text, "dim italic")
        elif isinstance(e, ev.TextDelta):
            if self._kind != "text":
                self.end_stream()
                self._kind = "text"
            self._w(e.text)
        elif isinstance(e, ev.ToolCall):
            self.end_stream()
            line = Text()
            line.append(self._g("⏺") + " ", style="green")
            line.append(self._prefix(e.agent) + e.name, style="bold cyan")
            if "_raw" in e.args:
                line.append("(格式錯誤的參數)", style="red")
            else:
                line.append(f"({fmt_args(e.args)})")
            self.console.print(line, soft_wrap=True)
            if self.console.is_terminal:
                self.print_status(inline=True)
        elif isinstance(e, ev.ToolResult):
            self.end_stream()
            lines = e.content.strip().splitlines() or ["(no output)"]
            style = "red" if e.is_error else "dim"
            mark = safe(self.console, "✗ ") if e.is_error else ""
            for i, ln in enumerate(lines[:RESULT_PREVIEW_LINES]):
                pre = f"  {self._g('⎿')} " if i == 0 else "    "
                self.console.print(Text(pre + mark + ln, style=style), soft_wrap=True)
            if len(lines) > RESULT_PREVIEW_LINES:
                self.console.print(Text(f"    {self._g('…')} (+{len(lines) - RESULT_PREVIEW_LINES} 行，"
                                        f"共 {fmt_n(len(e.content))} 字)", style="dim"))
        elif isinstance(e, ev.PermissionRequest):
            self._line(f"? {self._prefix(e.agent)}{e.tool} 需要確認：{e.reason}", "yellow")
        elif isinstance(e, ev.PermissionDecision):
            if e.verdict == "deny" and e.source != "user":
                self._line(f"· 已拒絕 {e.tool}：{e.reason}", "red dim")
        elif isinstance(e, ev.BackgroundJobDone):
            self._line(f"· 背景工作 {e.job_id} 結束（exit {e.exit_code}）：{e.command}", "dim")
        elif isinstance(e, ev.CompactionStarted):
            what = "清除舊的工具輸出" if e.kind == "clear" else "摘要對話"
            why = "伺服器回報上下文超長，" if e.reason == "overflow" else ""
            self._line(f"· {why}上下文約 {fmt_k(e.tokens_before)} tokens，{what}中…", "dim")
        elif isinstance(e, ev.CompactionDone):
            self._line(f"· 上下文已壓縮：{fmt_k(e.tokens_before)} → {fmt_k(e.tokens_after)} tokens"
                       + (f"（{e.detail}）" if e.detail else ""), "dim")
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
            self._line(f"· {self._prefix(e.agent)}{verb} {icon} #{e.task_id} {e.subject}{owner}",
                       "green" if e.status == "completed" else "dim")
            if self.console.is_terminal:
                self.print_status(inline=True)
        elif isinstance(e, ev.SubagentSpawned):
            self._line(f"· {self._prefix(e.agent)}派出子 agent {e.name}：{e.description}", "magenta")
        elif isinstance(e, ev.SubagentFinished):
            preview = e.result_preview.replace("\n", " ")[:80]
            self._line(f"· 子 agent {e.name} 結束（{e.stop_reason}，{e.turns} 輪）：{preview}", "magenta dim")
        elif isinstance(e, ev.TeammateSpawned):
            plan = "（先提計畫，等 lead 核准）" if e.plan_mode else ""
            self._line(f"· 建立團隊成員 {e.name}：{e.role}{plan}", "blue")
        elif isinstance(e, ev.MailDelivered):
            label = "" if e.kind == "message" else f"[{e.kind}] "
            preview = e.preview.replace("\n", " ")[:80]
            self._line(f"✉ {e.sender} → {e.recipient} {label}{preview}", "blue")
        elif isinstance(e, ev.MailReceived):
            pass
        elif isinstance(e, ev.TeammateStopped):
            self._line(f"· 團隊成員 {e.name} 已停止" + (f"：{e.reason}" if e.reason else ""), "blue dim")
        elif isinstance(e, ev.WorktreeCreated):
            self._line(f"· {self._prefix(e.agent)}建立 worktree：任務 #{e.task_id} → {e.path}（{e.branch}）", "cyan")
        elif isinstance(e, ev.WorktreeRemoved):
            what = "已合併並刪除" if e.merged else "已刪除"
            self._line(f"· 任務 #{e.task_id} 的 worktree {what}（分支 {e.branch} 保留）", "cyan dim")
        elif isinstance(e, ev.SteeringInjected):
            preview = e.text.replace("\n", " ")[:80]
            self._line(f"· 已注入你的中途指示：{preview}", "cyan")
        elif isinstance(e, ev.Notice):
            self._line(f"· {e.text}", "dim")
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
                self._line(f"{self._g('·')} 第 {e.turn + 1} 輪 · " + " · ".join(bits), "grey42")
            if self.console.is_terminal:
                self.print_status(inline=True)
        elif isinstance(e, ev.Error):
            self._line(f"✗ {e.message}", "bold red")
        elif isinstance(e, ev.Done):
            self.end_stream()
            self._done_summary(e)
            self.print_status(inline=self.console.is_terminal)
