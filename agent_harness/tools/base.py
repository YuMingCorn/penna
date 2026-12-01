"""工具的共同介面。

每個工具宣告 `kind`，權限引擎依它決定預設行為與規則對應：
  bash   Bash 指令
  read   讀取路徑（Read / Glob / Grep），Read(...) 規則適用
  edit   修改檔案（Write / Edit），Edit(...) 規則適用
  web    連網（WebFetch），WebFetch(domain:...) 規則適用
  other  其他；read_only=True 時預設放行
"""

from __future__ import annotations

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

    def add(self, *tools: Tool) -> "ToolRegistry":
        for t in tools:
            self.tools[t.name] = t
        return self

    def get(self, name: str) -> Tool | None:
        return self.tools.get(name)

    def schemas(self) -> list[dict]:
        return [t.schema() for t in self.tools.values()]

    def names(self) -> list[str]:
        return list(self.tools)
