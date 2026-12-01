"""工具的共同介面。

每個工具宣告 `kind`，權限引擎依它決定預設行為與規則對應：
  bash   Bash 指令
  read   讀取路徑（Read / Glob / Grep），Read(...) 規則適用
  edit   修改檔案（Write / Edit），Edit(...) 規則適用
  web    連網（WebFetch），WebFetch(domain:...) 規則適用
  other  其他；read_only=True 時預設放行
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

MAX_OUTPUT = 30_000


@dataclass
class ToolOutput:
    content: str
    is_error: bool = False


@dataclass
class ToolContext:
    workdir: Path
    agent_name: str
    jobs: Any  # JobManager
    # 以下由 Agent 迴圈填入，讓工具可以送出過程事件、派生子 agent、跑 hooks
    emit: Callable[[Any], None] | None = None   # 送出一個 Event（會即時出現在事件流）
    can_use_tool: Any = None                     # 權限詢問回呼（子 agent 沿用）
    agent: Any = None                            # 發出呼叫的 AgentContext
    session: Any = None                          # 發出呼叫的 Session
    turn: int = 0
    # Read / Write / Edit 記錄的檔案 mtime（以 resolve 後路徑為鍵），Edit 用來偵測外部修改
    read_mtimes: dict[Path, float] = field(default_factory=dict)

    def send(self, event: Any) -> None:
        if self.emit is not None:
            event.agent = self.agent_name
            self.emit(event)


Runner = Callable[[dict, ToolContext], Awaitable["str | ToolOutput"]]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    run: Runner
    kind: str = "other"
    read_only: bool = False
    auto_allow: bool = False  # 不經權限詢問（deny 規則仍有效）
    path_arg: str | None = None  # read/edit 類工具：哪個參數是路徑
    read_only_fn: Callable[[dict], bool] | None = None  # 是否唯讀取決於參數時（例如 Memory 的 read / write）
    target_host: Callable[[dict], str] | None = None     # browser 類工具：這次呼叫的目標網域
    defer: bool = False  # 延遲載入：schema 預設不送給模型，經 ToolSearch 啟用後才送

    def is_read_only(self, args: dict) -> bool:
        return self.read_only_fn(args) if self.read_only_fn else self.read_only

    def schema(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters}}

    def target_path(self, args: dict, workdir: Path) -> Path | None:
        if not self.path_arg:
            return None
        return resolve_path(workdir, str(args.get(self.path_arg) or "."))


def resolve_path(workdir: Path, path: str) -> Path:
    p = Path(path).expanduser()
    return (p if p.is_absolute() else workdir / p).resolve()


def truncate(text: str, limit: int = MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... (output truncated, {len(text) - limit} more chars)"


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

    def deferred_catalog(self) -> list[tuple[str, str]]:
        """尚未啟用的延遲工具 (name, description)。"""
        return [(t.name, t.description) for t in self.tools.values()
                if t.defer and t.name not in self._activated]

    def schemas(self, include_deferred: bool = True) -> list[dict]:
        return [t.schema() for t in self.tools.values()
                if include_deferred or not t.defer or t.name in self._activated]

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
        hit = lambda text: bool(rx.search(text))  # noqa: E731
    except re.error:
        low = q.lower()
        hit = lambda text: low in text.lower()  # noqa: E731
    return [t for t in deferred if hit(t.name) or hit(t.description)]


def tool_search_tool(registry: ToolRegistry | None = None, max_results: int = 10) -> Tool:
    """ToolSearch：在延遲工具中搜尋並啟用其 schema，下一輪即可呼叫。

    執行時優先使用 ctx.agent.tools（子 agent 有自己的 registry），否則用建立時綁定的 registry。
    """

    async def run(args: dict, ctx: ToolContext) -> ToolOutput:
        reg = getattr(ctx.agent, "tools", None) if ctx is not None else None
        if not isinstance(reg, ToolRegistry):
            reg = registry
        if reg is None:
            return ToolOutput("Error: no tool registry available", is_error=True)
        query = str(args.get("query") or "").strip()
        if not query:
            return ToolOutput("Error: query is required", is_error=True)
        limit = int(args.get("max_results") or max_results)
        found = _match_deferred(reg, query)[:max(1, limit)]
        if not found:
            remaining = ", ".join(n for n, _ in reg.deferred_catalog()) or "(none)"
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
