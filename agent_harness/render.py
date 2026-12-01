"""用 Rich 把事件流畫到終端機，風格接近 Claude Code（⏺ 工具呼叫、⎿ 結果）。

- 思考：淡色斜體串流；關閉顯示時只在結束後印一行「思考 N 字」（/thinking 切換）
- 過程事件：以「·」開頭的單行淡色文字
"""

from __future__ import annotations

import json

from rich.console import Console
from rich.text import Text

from . import events as ev

RESULT_PREVIEW_LINES = 4
ARG_PREVIEW_CHARS = 80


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


def _k(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


class Renderer:
    def __init__(self, console: Console | None = None, show_thinking: bool = True):
        self.console = console or Console(highlight=False)
        self.show_thinking = show_thinking
        self._kind: str | None = None   # 目前正在串流的種類：thinking / text
        self._mid_line = False
        self._thinking_chars = 0

    def _w(self, text: str, style: str = "") -> None:
        self.console.print(Text(text, style=style), end="", soft_wrap=True)
        if text:
            self._mid_line = not text.endswith("\n")

    def _line(self, text: str, style: str = "") -> None:
        self.end_stream()
        self.console.print(Text(text, style=style), soft_wrap=True)

    def end_stream(self) -> None:
        if self._kind == "thinking" and not self.show_thinking and self._thinking_chars:
            self.console.print(Text(f"✻ 思考 {self._thinking_chars} 字（/thinking 顯示）", style="dim italic"))
        if self._mid_line:
            self.console.print()
            self._mid_line = False
        self._kind = None
        self._thinking_chars = 0

    def _prefix(self, agent: str) -> str:
        return "" if agent == "lead" else f"[{agent}] "

    def handle(self, e: ev.Event) -> None:
        # 子 agent 的思考與文字不即時顯示（只顯示它的工具呼叫與最後結果），避免和主 agent 的輸出交錯
        if e.agent != "lead" and isinstance(e, (ev.ThinkingDelta, ev.TextDelta, ev.Done, ev.TurnStart, ev.TurnEnd)):
            return
        if isinstance(e, ev.ThinkingDelta):
            if self._kind != "thinking":
                self.end_stream()
                self._kind = "thinking"
                if self.show_thinking:
                    self._w("✻ ", "dim")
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
            line.append("⏺ ", style="green")
            line.append(self._prefix(e.agent) + e.name, style="bold cyan")
            if "_raw" in e.args:
                line.append("(格式錯誤的參數)", style="red")
            else:
                line.append(f"({fmt_args(e.args)})")
            self.console.print(line, soft_wrap=True)
        elif isinstance(e, ev.ToolResult):
            self.end_stream()
            lines = e.content.strip().splitlines() or ["(no output)"]
            style = "red" if e.is_error else "dim"
            for i, ln in enumerate(lines[:RESULT_PREVIEW_LINES]):
                self.console.print(Text(("  ⎿ " if i == 0 else "    ") + ln, style=style), soft_wrap=True)
            if len(lines) > RESULT_PREVIEW_LINES:
                self.console.print(Text(f"    … (+{len(lines) - RESULT_PREVIEW_LINES} 行)", style="dim"))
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
            self._line(f"· {why}上下文約 {_k(e.tokens_before)} tokens，{what}中…", "dim")
        elif isinstance(e, ev.CompactionDone):
            self._line(f"· 上下文已壓縮：{_k(e.tokens_before)} → {_k(e.tokens_after)} tokens"
                       + (f"（{e.detail}）" if e.detail else ""), "dim")
        elif isinstance(e, ev.HookRan):
            # 只顯示有意義的 hook 結果：阻擋、錯誤、或加了上下文
            who = f"{e.event} hook {e.name if len(e.name) <= 40 else e.name[:39] + '…'}"
            if e.blocked:
                self._line(f"· {who} 阻擋：{e.reason}", "yellow")
            elif e.error:
                self._line(f"· {who} 失敗：{e.error}", "red dim")
            elif e.additional_context:
                self._line(f"· {who} 加入上下文（{len(e.additional_context)} 字）", "dim")
        elif isinstance(e, ev.TaskChanged):
            icon = {"pending": "○", "in_progress": "✱", "completed": "✓", "needs_attention": "!"}.get(e.status, "?")
            verb = "新增任務" if e.action == "created" else "任務"
            owner = f"（{e.owner}）" if e.owner and e.status == "in_progress" else ""
            self._line(f"· {self._prefix(e.agent)}{verb} {icon} #{e.task_id} {e.subject}{owner}",
                       "green" if e.status == "completed" else "dim")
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
            pass            # 寄出時已經顯示過（MailDelivered），收件時不重複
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
        elif isinstance(e, ev.Error):
            self._line(f"✗ {e.message}", "bold red")
        elif isinstance(e, ev.Done):
            self.end_stream()
            if e.stop_reason not in ("end_turn",):
                self._line(f"· 結束（{e.stop_reason}）", "dim")
