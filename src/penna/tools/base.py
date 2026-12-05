"""工具的共同介面。

每個工具宣告 `kind`，權限引擎依它決定預設行為與規則對應：
  bash   Bash 指令
  read   讀取路徑（Read / Glob / Grep），Read(...) 規則適用
  edit   修改檔案（Write / Edit），Edit(...) 規則適用
  web    連網（WebFetch），WebFetch(domain:...) 規則適用
  other  其他；read_only=True 時預設放行
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Iterable

from ..context.config import ChildEnv
from ..runtime.events import ToolProgress

if TYPE_CHECKING:
    from ..runtime.agent import Agent

MAX_OUTPUT = 30_000
MCP_TOOL_PREFIX = "mcp__"       # MCP 工具的名稱前綴（tools/mcp.py 命名、Tool.is_mcp 判斷用同一個）
MAX_TOOL_TIMEOUT = 3600.0       # 工具可以宣告的最長執行時間（秒）；沒有不限時的工具
DEFAULT_BACKGROUND_JOBS = 8     # 整個會話同時在跑的背景 Bash 上限（RunConfig.max_background_jobs 的預設）
RENDER_ARG_CHARS = 80
RENDER_RESULT_CHARS = 120
PRIMARY_ARGS = ("file_path", "path", "command", "pattern", "url", "query", "name", "description", "prompt")


@dataclass
class ToolOutput:
    content: str
    is_error: bool = False
    exit_code: int | None = None   # 外部指令的結束碼（Bash 等）；其他工具留 None
    output_path: str = ""          # 執行器填入：完整原始輸出在 trace 的檔案（相對工作目錄）
    duration_s: float = 0.0        # 執行器填入：工具執行秒數
    raw: str | None = None         # 工具自己先截短 content 時（WebFetch、Browser），截短前的完整原文；執行器寫進 trace 後清掉


@dataclass
class ToolContext:
    """工具執行時拿到的上下文。tool_call_id / tool_name 由執行器在每次呼叫時填入。
    emit 是同步、不阻塞的送出；aemit（可選）是會等消費端騰出佇列空間的非同步送出，給大量轉送事件的工具做背壓。"""
    workdir: Path
    agent_name: str
    jobs: Any
    emit: Callable[[Any], None] | None = None
    can_use_tool: Any = None
    agent: Agent | None = None
    session: Any = None
    turn: int = 0
    read_mtimes: dict[Path, float] = field(default_factory=dict)
    tool_call_id: str = ""
    tool_name: str = ""
    aemit: Callable[[Any], Awaitable[None]] | None = None
    child_env: ChildEnv = field(default_factory=ChildEnv)   # 執行器放入整個會話共用的那一個；單獨呼叫工具時是空的規則
    max_background_jobs: int = DEFAULT_BACKGROUND_JOBS      # 執行器依呼叫它的 agent 的設定填入

    def send(self, event: Any) -> None:
        if self.emit is not None:
            event.agent = self.agent_name
            self.emit(event)

    async def forward(self, event: Any) -> None:
        """原封不動轉送別的 agent 的事件（保留 event.agent）；有 aemit 時佇列滿了會等消費端。"""
        if self.aemit is not None:
            await self.aemit(event)
        elif self.emit is not None:
            self.emit(event)

    def report_progress(self, message: str, percent: float | None = None, *,
                        tool_call_id: str = "", name: str = "") -> None:
        """送出 ToolProgress 事件；percent 會被夾在 0–100。沒有 emit 時什麼都不做。"""
        if self.emit is None:
            return
        if percent is not None:
            percent = max(0.0, min(100.0, float(percent)))
        self.send(ToolProgress(tool_call_id=tool_call_id or self.tool_call_id, name=name or self.tool_name,
                               message=str(message), percent=percent))


Runner = Callable[[dict, ToolContext], Awaitable["str | ToolOutput"]]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    run: Runner
    kind: str = "other"
    read_only: bool = False
    auto_allow: bool = False
    path_arg: str | None = None
    read_path_arg: str | None = None   # 另一個會被讀取的路徑（例如來源活頁簿）：權限照 Read 判定
    read_only_fn: Callable[[dict], bool] | None = None
    target_host: Callable[[dict], str] | None = None
    defer: bool = False
    needs: str | None = None   # 只有另一個工具能用時才有意義（BashOutput 依附 Bash）
    needs_user: bool = False   # 只有真的有人能回答時才有意義（AskUser）：沒有回答者的 agent 不把它送給模型
    max_output: int = MAX_OUTPUT   # 模型看到的輸出上限（字元）；超過時保留頭尾，完整輸出在 trace
    render_call_fn: Callable[[dict], str] | None = None
    render_result_fn: Callable[["str | ToolOutput"], str | None] | None = None   # 回傳 None = 這個結果不歸它管，照一般方式顯示
    guard_reason_fn: Callable[[dict], str | None] | None = None   # 回傳詢問理由 = 每次都問，「一律允許」與 auto 分類器都不涵蓋
    # 權限上不算修改、但這次呼叫可能間接改到檔案（例如 Agent 啟動會寫檔的子 agent）：回傳 True 時執行前先拍檢查點
    changes_files_fn: Callable[[dict], bool] | None = None
    # 執行時間上限（秒）；None = 用 agent 設定的 tool_timeout_s。到了就取消這次呼叫並回報逾時。不能是無限
    timeout_s: float | None = None

    def __post_init__(self) -> None:
        if self.timeout_s is not None and not 0 < self.timeout_s <= MAX_TOOL_TIMEOUT:
            raise ValueError(f"tool {self.name!r}: timeout_s must be in (0, {MAX_TOOL_TIMEOUT:g}], got {self.timeout_s}")

    @property
    def is_mcp(self) -> bool:
        """MCP 伺服器提供的工具（名稱 mcp__<伺服器>__<工具>）。"""
        return self.name.startswith(MCP_TOOL_PREFIX)

    def is_read_only(self, args: dict) -> bool:
        return self.read_only_fn(args) if self.read_only_fn else self.read_only

    def changes_files(self, args: dict) -> bool:
        """這次呼叫可能改到工作目錄的檔案（/rewind 要能還原）。"""
        if self.changes_files_fn is not None:
            return bool(self.changes_files_fn(args))
        return self.kind in ("edit", "bash", "git_merge") and not self.is_read_only(args)

    def guard_reason(self, args: dict) -> str | None:
        return self.guard_reason_fn(args) if self.guard_reason_fn else None

    def render_call(self, args: dict) -> str:
        """一行的呼叫摘要，例如 `Read(src/app.py)`；工具可用 render_call_fn 自訂。"""
        if self.render_call_fn is not None:
            return self.render_call_fn(args)
        if not isinstance(args, dict) or not args:
            return f"{self.name}()"
        key = self.path_arg if self.path_arg and self.path_arg in args else \
            next((k for k in PRIMARY_ARGS if k in args), None)
        if key is not None:
            shown = str(args[key])
        else:
            shown = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False, default=str)}" for k, v in args.items())
        shown = " ".join(shown.split())
        if len(shown) > RENDER_ARG_CHARS:
            shown = shown[:RENDER_ARG_CHARS - 1] + "…"
        return f"{self.name}({shown})"

    def render_result(self, output: "str | ToolOutput") -> str:
        """一行的結果摘要：第一行內容（過長截斷）加上剩餘行數；錯誤結果前面加 `Error:`。"""
        if self.render_result_fn is not None:
            shown = self.render_result_fn(output)
            if shown is not None:
                return shown
        is_error = isinstance(output, ToolOutput) and output.is_error
        text = output.content if isinstance(output, ToolOutput) else str(output)
        lines = [ln for ln in text.strip().splitlines() if ln.strip()]
        if not lines:
            return "Error: (no output)" if is_error else "(no output)"
        first = lines[0].strip()
        if len(first) > RENDER_RESULT_CHARS:
            first = first[:RENDER_RESULT_CHARS - 1] + "…"
        if is_error and not first.startswith("Error"):
            first = f"Error: {first}"
        more = f" (+{len(lines) - 1} lines)" if len(lines) > 1 else ""
        return first + more

    def schema(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters}}

    def target_path(self, args: dict, workdir: Path) -> Path | None:
        if not self.path_arg:
            return None
        return resolve_path(workdir, str(args.get(self.path_arg) or "."))


def expand_home(path: str) -> Path:
    """只把 ~ 與 ~/、~\\ 開頭換成家目錄。~$報表.xlsx（Office 開檔時的鎖定檔）、~草稿.docx 是一般檔名：
    Path.expanduser 會把它們當成「~使用者名稱」，找不到就丟 RuntimeError，找得到就換成別人的家目錄。"""
    if path == "~" or path.startswith(("~/", "~\\") if os.name == "nt" else "~/"):   # ~\ 只在 Windows 是家目錄
        return Path(path).expanduser()
    return Path(path)


def resolve_path(workdir: Path, path: str) -> Path:
    p = expand_home(path)
    return (p if p.is_absolute() else workdir / p).resolve()


ENV_TEMPLATE_NAMES = (".env.example", ".env.sample", ".env.template")   # 只放範例值，可以讀


def is_secret_env_name(name: str) -> bool:
    """檔名是 .env 或 .env.*（放金鑰的檔案），範本檔 .env.example／.env.sample／.env.template 除外。
    Windows 會把 ".env:資料流"、".env."、".env "（結尾的點與空白）當成同一個檔案，所以先正規化再比對。"""
    name = name.split(":")[0].rstrip(" .").lower()
    return (name == ".env" or name.startswith(".env.")) and name not in ENV_TEMPLATE_NAMES


def _rel(workdir: Path, p: Path) -> str:
    try:
        return p.relative_to(workdir).as_posix()
    except ValueError:
        return p.as_posix()


def _async(fn):
    async def run(args: dict, ctx: ToolContext) -> str:
        import asyncio   # 執行到這裡時事件迴圈已在跑；模組層不匯入，權限引擎與 --help 就不必載入 asyncio

        return await asyncio.to_thread(fn, args, ctx)
    return run


def truncate(text: str, limit: int = MAX_OUTPUT) -> str:
    """工具自己指定的上限（WebFetch 的 max_chars、瀏覽器頁面文字）：只留開頭。一般輸出交給 limit_output。"""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... (output truncated, {len(text) - limit} more chars)"


def limit_output(text: str, limit: int = MAX_OUTPUT, full_path: str = "") -> str:
    """模型看到的輸出：超過 limit 時保留開頭與結尾（錯誤訊息、測試摘要多在結尾），中間註明完整輸出在哪個檔案。"""
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    where = f"full output ({len(text)} chars): {full_path}" if full_path else "the full output was not saved"
    return f"{text[:head]}\n\n... [{len(text) - limit} chars omitted; {where}] ...\n\n{text[-tail:]}"


def obj(properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": properties, "required": required or []}


@dataclass
class ToolRegistry:
    tools: dict[str, Tool] = field(default_factory=dict)
    _activated: set[str] = field(default_factory=set)

    def add(self, *tools: Tool) -> "ToolRegistry":
        for t in tools:
            self.tools[t.name] = t
        return self

    def get(self, name: str) -> Tool | None:
        return self.tools.get(name)

    def activate(self, names: list[str]) -> list[str]:
        """啟用延遲工具；回傳確實存在且為延遲工具、這次被啟用的名稱。"""
        done = []
        for n in names:
            t = self.tools.get(n)
            if t is not None and t.defer and n not in self._activated:
                self._activated.add(n)
                done.append(n)
        return done

    def is_active(self, name: str) -> bool:
        """這個工具的 schema 現在會送給模型：不是延遲載入的工具，或已被 ToolSearch（或一次成功的呼叫）啟用。"""
        t = self.tools.get(name)
        return t is not None and (not t.defer or name in self._activated)

    def set_deferred(self, names: Iterable[str], deferred: bool) -> None:
        """把指定工具設成（或取消）延遲載入；登錄表裡沒有的名稱略過。工具換成新物件，原本的位置不變。"""
        for n in names:
            t = self.tools.get(n)
            if t is not None and t.defer != deferred:
                self.tools[n] = replace(t, defer=deferred)

    def deferred_catalog(self, hide: Callable[["Tool"], bool] | None = None) -> list[tuple[str, str]]:
        """尚未啟用的延遲工具 (name, description)；hide 擋掉的不列出（啟用了也不會送給模型）。"""
        return [(t.name, t.description) for t in self.tools.values()
                if t.defer and t.name not in self._activated and not (hide is not None and hide(t))]

    def schemas(self, include_deferred: bool = True, hide: Callable[["Tool"], bool] | None = None) -> list[dict]:
        """hide：不送給模型的工具（例如被 deny 規則整個擋掉的）；依附它的工具（Tool.needs）一起隱藏。"""
        hidden = {t.name for t in self.tools.values() if hide is not None and hide(t)}
        return [t.schema() for t in self.tools.values()
                if (include_deferred or not t.defer or t.name in self._activated)
                and t.name not in hidden and t.needs not in hidden]

    def names(self) -> list[str]:
        return list(self.tools)


def _match_deferred(registry: ToolRegistry, query: str) -> list[Tool]:
    q = query.strip()
    deferred = [t for t in registry.tools.values() if t.defer]
    if q.startswith("select:"):
        wanted = {n.strip() for n in q[len("select:"):].split(",") if n.strip()}
        return [t for t in deferred if t.name in wanted]
    try:
        rx = re.compile(q, re.IGNORECASE)
    except re.error:
        low = q.lower()
        return [t for t in deferred if low in t.name.lower() or low in t.description.lower()]
    return [t for t in deferred if rx.search(t.name) or rx.search(t.description)]


def tool_search_tool(registry: ToolRegistry | None = None, max_results: int = 10) -> Tool:
    """ToolSearch：在延遲工具中搜尋並啟用其 schema，下一輪即可呼叫。

    執行時優先使用 ctx.agent.scope.tools（子 agent 有自己的 registry），否則用建立時綁定的 registry。
    """

    async def run(args: dict, ctx: ToolContext) -> ToolOutput:
        agent = ctx.agent
        reg = agent.scope.tools if agent is not None else registry
        if reg is None:
            return ToolOutput("Error: no tool registry available", is_error=True)
        query = str(args.get("query") or "").strip()
        if not query:
            return ToolOutput("Error: query is required", is_error=True)
        limit = int(args.get("max_results") or max_results)
        hide = agent.services.permissions.hidden if agent is not None else None
        found = [t for t in _match_deferred(reg, query) if hide is None or not hide(t)][:max(1, limit)]
        if not found:
            remaining = ", ".join(n for n, _ in reg.deferred_catalog(hide)) or "(none)"
            return ToolOutput(f"No deferred tools match {query!r}. Deferred tools: {remaining}")
        reg.activate([t.name for t in found])
        lines = [f"Activated {len(found)} tool(s); they are callable from the next turn:"]
        lines += [f"- {t.name}: {t.description}" for t in found]
        return ToolOutput("\n".join(lines))

    return Tool(
        name="ToolSearch",
        description=("Search deferred tools by name/description (case-insensitive regex or substring; "
                     "'select:A,B' picks exact names) and load their schemas so they can be called next turn."),
        parameters=obj({
            "query": {"type": "string", "description": "Regex/substring, or 'select:<name>[,<name>...]'"},
            "max_results": {"type": "integer", "description": f"Max tools to activate (default {max_results})"},
        }, ["query"]),
        run=run, kind="other", read_only=True, auto_allow=True, defer=False,
    )
