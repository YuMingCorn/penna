"""測試建立 agent 的唯一入口：生產程式的建構 API 改了，只改這裡。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from penna.context.compact import CompactionConfig
from penna.context.session import Session
from penna.permission.engine import CheckScope, PermissionEngine
from penna.permission.modes import normalize_mode
from penna.permission.rules import parse_rule
from penna.runtime import events as ev
from penna.runtime.agent.agent import (
    Agent,
    AskUserFn,
    RunConfig,
    RuntimeServices,
    SteerFn,
)
from penna.runtime.core.hooks import HookDispatcher, HookEvent, outcome_from_json
from penna.runtime.core.loop import query
from penna.tools.base import Tool, ToolRegistry


@dataclass(frozen=True)
class ScopedEngine:
    """測試用：一個權限引擎和一個固定的詢問位置（CheckScope：模式、工作目錄），讓規則與模式的測試可以寫 e.check(tool, args)。
    引擎本身沒有模式；正式程式每次判定都傳 Agent.check_scope()。要換模式就建另一個 ScopedEngine；
    引擎的欄位（classifier、local_settings…）從 e.engine 讀寫。"""
    engine: PermissionEngine
    at: CheckScope

    def check(self, tool: Tool, args: dict) -> Any:
        return self.engine.check(self.at, tool, args)

    async def check_async(self, tool: Tool, args: dict, context: list[dict] | None = None) -> Any:
        return await self.engine.check_async(self.at, tool, args, context)

    def suggest_rules(self, tool: Tool, args: dict) -> Any:
        return self.engine.suggest_rules(self.at, tool, args)

    def remember(self, tool: Tool, args: dict) -> Any:
        return self.engine.remember(self.at, tool, args)


def scoped_engine(workdir: Path, mode: str = "default", allow: Iterable[Any] = (), ask: Iterable[Any] = (),
                  deny: Iterable[Any] = (), *, deny_asks: bool = False, **engine_fields: Any) -> ScopedEngine:
    """規則可以是字串或 Rule；deny_asks 是「從不詢問」（dontAsk 父 agent 底下的子 agent）；
    engine_fields 是引擎的其他欄位（local_settings、disabled_modes…）。"""
    def rules(items: Iterable[Any]) -> list[Any]:
        return [parse_rule(r) if isinstance(r, str) else r for r in items]
    engine = PermissionEngine(rules(allow), rules(ask), rules(deny), **engine_fields)
    return ScopedEngine(engine, CheckScope(normalize_mode(mode), Path(workdir), deny_asks=deny_asks))


def make_agent(workdir: Path, model: Any, *, tools: Iterable[Tool] = (), registry: ToolRegistry | None = None,
               mode: str | None = None, max_turns: int | None = None, token_budget: int | None = None,
               session: Session | None = None, permissions: PermissionEngine | ScopedEngine | None = None,
               hooks: HookDispatcher | None = None, model_pool: Any = None, checkpoints: Any = None, mcp: Any = None,
               compaction: CompactionConfig | None = None, memory_select: bool | None = None,
               guards: Mapping[str, Any] | None = None, profile: str | None = None, language: str | None = None,
               max_depth: int | None = None, depth: int = 0, steer: SteerFn | None = None,
               ask_user: AskUserFn | None = None) -> Agent:
    """一個最上層（depth 0）的 agent。session 沒給就開一個不寫檔的新對話（agent.scope.session）。"""
    if isinstance(permissions, ScopedEngine):   # 引擎與它的模式一起給：模式沒另外指定就用它的
        mode = permissions.at.mode if mode is None else mode
        permissions = permissions.engine
    changes: dict[str, Any] = {"mode": normalize_mode(mode or "default")}
    for key, value in (("max_turns", max_turns), ("compaction", compaction), ("memory_select", memory_select),
                       ("guards", guards), ("profile", profile), ("language", language), ("max_depth", max_depth)):
        if value is not None:
            changes[key] = value
    config = RunConfig(**changes)
    if token_budget is not None:
        config = replace(config, token_budget=token_budget)
    services = RuntimeServices.minimal(workdir, model, model_pool)
    for name, value in (("permissions", permissions), ("hooks", hooks),
                        ("checkpoints", checkpoints), ("mcp", mcp)):
        if value is not None:
            setattr(services, name, value)
    agent = Agent.create(workdir, model, session if session is not None else Session.create(workdir, persist=False),
                         config=config, services=services, tools=registry, steer=steer, ask_user=ask_user)
    agent.scope.tools.add(*tools)
    agent.scope.depth = depth
    return agent


def add_hook(agent: Agent, event: HookEvent, reply: dict) -> None:
    """掛一個固定回覆（Claude Code hook JSON）的 Python hook。"""
    agent.services.hooks.add(event, lambda payload: outcome_from_json(event, reply))


def run_query(prompt: str, agent: Agent) -> AsyncIterator[ev.Event]:
    return query(prompt, agent)
