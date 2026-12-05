"""Agent：一個 agent 由三個部分組成，各自有清楚的生命週期與共用範圍。

RunConfig        不可變的設定（frozen，深層也不可變）：權限模式、輪數、壓縮門檻、語言、助理類型，
                 以及所有資源上限（工具並行數、工具逾時、子 agent 與背景工作的數量、token 預算、重複失敗次數）。
                 每個上限都有安全的預設值，不能設成無限。
                 改設定時換掉整個值（agent.reconfigure(...)），所有程式在用到時才讀 agent.config，不會留著舊值。
RuntimeServices  整棵 agent 樹共用的基礎設施：模型池、權限規則、hooks、背景工作與背景任務、任務清單、
                 checkpoint、瀏覽器、MCP……派生的 agent 拿到同一個物件。由建立它的一方（CLI、測試）負責 aclose。
AgentScope       每個 agent 自己的狀態：名字、深度、工作目錄、模型、工具、對話、用量……
                 run（RunLimits）是這次最上層請求的 token 帳本與子 agent 總數：depth 0 的 agent 每次請求換一份新的，
                 派生的 agent 拿到同一份，所以整棵樹記在同一本帳上。

每個欄位都在 metadata 標明派生 agent（spawn_child）時怎麼處理（Inherit）：
  INHERIT  派生的 agent 用同一個值（同一個物件）
  RESET    派生的 agent 用欄位的預設值
  DERIVE   由 CONFIG_DERIVATIONS／SCOPE_DERIVATIONS 裡同名的規則，從上層 agent 與 ChildSpec 算出
spawn_child 只照這些標記組出新的值；新增欄位沒有標記，或 DERIVE 欄位沒有規則，派生時立刻出錯
（tests/test_agent_split.py 也會檢查）。
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import MISSING, Field, dataclass, field, fields, replace
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from . import events as ev
from .executor import DEFAULT_QUEUE_MAXSIZE
from .hooks import HookDispatcher
from .limits import BudgetLedger, RunLimits
from .usage import UsageTracker
from ..context.compact import CompactionConfig
from ..context.config import DEFAULT_LANGUAGE, ChildEnv
from ..context.project import ProjectContext
from ..context.prompt import mode_blocks, system_blocks
from ..context.session import Session
from ..model.client import ModelClient
from ..model.dialect import WindowFact
from ..model.pool import ModelPool
from ..permission.checkpoint import CheckpointManager
from ..permission.engine import CheckScope, PermissionEngine
from ..task.runner import BackgroundTaskRunner
from ..task.store import TaskStore
from ..task.worktree import WorktreeManager
from ..tools import ToolRegistry, apply_profile, default_tools
from ..tools.base import DEFAULT_BACKGROUND_JOBS, MAX_TOOL_TIMEOUT, Tool
from ..tools.bash import JobManager
from ..tools.browser import BrowserSession
from ..tools.mcp import MCPManager
from .audit import AuditLog

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

DEFAULT_MAX_DEPTH = 3
DEFAULT_TOOL_TIMEOUT = 120.0        # 秒；工具沒有自己宣告 timeout_s 時用這個
BUDGET_WINDOWS = 100                # token_budget="auto"：一次請求最多用掉模型視窗的這麼多倍
FALLBACK_TOKEN_BUDGET = 5_000_000   # token_budget="auto" 且視窗未知時的預算
# 必須 >= 1 的上限欄位（0 或負數沒有意義，也不能拿來表示「不限」）
POSITIVE_LIMITS = ("max_turns", "max_depth", "repeat_failure_limit", "max_parallel_tools", "max_concurrent_subagents",
                   "max_total_subagents", "max_background_tasks", "max_background_jobs")
AskUserFn = Callable[[ev.UserQuestion], Awaitable[list[ev.QuestionAnswer] | None]]   # 每題一個回答；None = 全都沒有回答
SteerFn = Callable[[], list[str]]


class Inherit(Enum):
    INHERIT = "inherit"
    RESET = "reset"
    DERIVE = "derive"


POLICY_KEY = "inherit"


def _policy(policy: Inherit, **kwargs: Any) -> Any:
    return field(metadata={POLICY_KEY: policy}, **kwargs)


def policy_of(f: Field[Any]) -> Inherit:
    """欄位的派生標記；沒有標記時丟 TypeError（新增欄位必須明確決定）。"""
    found = f.metadata.get(POLICY_KEY)
    if not isinstance(found, Inherit):
        raise TypeError(f"field {f.name!r} has no Inherit marker")
    return found


@dataclass(frozen=True)
class RunConfig:
    """一個 agent 的設定。frozen：要改就換掉整個值（Agent.reconfigure）。"""
    mode: str = _policy(Inherit.DERIVE, default="default")                # 權限模式；派生的 agent 不會比上層寬鬆
    pre_plan_mode: str | None = _policy(Inherit.RESET, default=None)      # /plan 之前的模式（離開 plan 時回到它）
    max_turns: int = _policy(Inherit.DERIVE, default=100)
    max_stop_continuations: int = _policy(Inherit.INHERIT, default=3)
    compaction: CompactionConfig = _policy(Inherit.INHERIT, default_factory=CompactionConfig)
    language: str = _policy(Inherit.INHERIT, default=DEFAULT_LANGUAGE)
    profile: str = _policy(Inherit.INHERIT, default="coding")
    guards: Mapping[str, Any] = _policy(Inherit.INHERIT, default_factory=lambda: MappingProxyType({}))
    memory_select: bool = _policy(Inherit.INHERIT, default=True)     # false = 每次請求前不挑記憶，索引照舊
    max_depth: int = _policy(Inherit.INHERIT, default=DEFAULT_MAX_DEPTH)   # Agent 工具最多能遞迴到這一層（含）
    event_queue_maxsize: int = _policy(Inherit.INHERIT, default=DEFAULT_QUEUE_MAXSIZE)
    # 一次最上層請求（含所有子 agent）的 token 預算；"auto" = 模型視窗 × BUDGET_WINDOWS（視窗未知時 FALLBACK_TOKEN_BUDGET）
    token_budget: int | Literal["auto"] = _policy(Inherit.INHERIT, default="auto")
    repeat_failure_limit: int = _policy(Inherit.INHERIT, default=3)     # 同一個呼叫連續失敗這麼多次後，下一次直接拒絕
    tool_timeout_s: float = _policy(Inherit.INHERIT, default=DEFAULT_TOOL_TIMEOUT)
    max_parallel_tools: int = _policy(Inherit.INHERIT, default=8)       # 一個 agent 同時在跑的工具呼叫
    max_concurrent_subagents: int = _policy(Inherit.INHERIT, default=4)  # 一個 agent 同時在跑的前景子 agent
    max_total_subagents: int = _policy(Inherit.INHERIT, default=16)     # 一次最上層請求最多派生的子 agent（含背景）
    max_background_tasks: int = _policy(Inherit.INHERIT, default=8)     # 整個會話同時在跑的背景子 agent
    max_background_jobs: int = _policy(Inherit.INHERIT, default=DEFAULT_BACKGROUND_JOBS)   # 同時在跑的背景 Bash

    def __post_init__(self) -> None:
        if not isinstance(self.guards, MappingProxyType):
            object.__setattr__(self, "guards", MappingProxyType(dict(self.guards)))
        for name in POSITIVE_LIMITS:
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be >= 1, got {getattr(self, name)}")
        if not 0 < self.tool_timeout_s <= MAX_TOOL_TIMEOUT:
            raise ValueError(f"tool_timeout_s must be in (0, {MAX_TOOL_TIMEOUT:g}], got {self.tool_timeout_s}")
        if self.token_budget != "auto" and self.token_budget < 1:
            raise ValueError(f"token_budget must be >= 1 or 'auto', got {self.token_budget}")


def _most_urgent_failure(failures: list[BaseException]) -> BaseException:
    interrupts = [failure for failure in failures if not isinstance(failure, Exception)]
    if not interrupts:
        return failures[0] if len(failures) == 1 else ExceptionGroup("closers failed", failures)
    winner = next((failure for failure in interrupts if isinstance(failure, asyncio.CancelledError)), interrupts[0])
    others = [failure for failure in failures if failure is not winner]
    if others:
        winner.__cause__ = BaseExceptionGroup("other closers also failed", others)
    return winner


async def run_all_closers(closers: Iterable[Callable[[], Awaitable[None]]]) -> None:
    pending = list(closers)
    failures: list[BaseException] = []

    async def close_from(position: int) -> None:
        if position == len(pending):
            return
        try:
            await pending[position]()
        except BaseException as failure:
            failures.append(failure)
            raise
        finally:
            await close_from(position + 1)

    try:
        await close_from(0)
    except BaseException:
        raise _most_urgent_failure(failures)


@dataclass(eq=False)
class RuntimeServices:
    """整棵 agent 樹共用的基礎設施。派生的 agent 拿到同一個物件，所以每個欄位都是 INHERIT。"""
    permissions: PermissionEngine = _policy(Inherit.INHERIT)
    hooks: HookDispatcher = _policy(Inherit.INHERIT)
    model_pool: ModelPool = _policy(Inherit.INHERIT)
    jobs: JobManager = _policy(Inherit.INHERIT, default_factory=JobManager)
    background_tasks: BackgroundTaskRunner = _policy(Inherit.INHERIT, default_factory=BackgroundTaskRunner)
    project: ProjectContext | None = _policy(Inherit.INHERIT, default=None)
    tasks: TaskStore | None = _policy(Inherit.INHERIT, default=None)
    browser: BrowserSession | None = _policy(Inherit.INHERIT, default=None)
    worktrees: WorktreeManager | None = _policy(Inherit.INHERIT, default=None)
    audit: AuditLog | None = _policy(Inherit.INHERIT, default=None)
    checkpoints: CheckpointManager | None = _policy(Inherit.INHERIT, default=None)   # 只有 depth 0 的 agent 拍
    mcp: MCPManager | None = _policy(Inherit.INHERIT, default=None)
    child_env: ChildEnv = _policy(Inherit.INHERIT, default_factory=ChildEnv)   # 子程序的環境變數規則（金鑰不外傳）
    owner_ids: Iterator[int] = _policy(Inherit.INHERIT, default_factory=lambda: itertools.count(1), repr=False)

    @classmethod
    def for_workdir(cls, workdir: Path, model: ModelClient, model_pool: ModelPool | None = None) -> RuntimeServices:
        """最小的一組服務：沒有規則的權限引擎、這個工作目錄的 hooks（hooks 與服務共用同一個 ChildEnv）、
        模型池（沒給就用只有 model 一個節點的池）。"""
        child_env = ChildEnv()
        return cls(permissions=PermissionEngine(), hooks=HookDispatcher(workdir, child_env=child_env),
                   model_pool=model_pool or ModelPool.single(model, child_env=child_env), child_env=child_env)

    def next_owner_id(self) -> int:
        return next(self.owner_ids)

    async def aclose(self) -> None:
        """釋放資源：瀏覽器、MCP 伺服器、背景任務、模型池的背景再探測、背景工作。"""
        await run_all_closers([
            *([self.browser.close] if self.browser is not None else []),
            *([self.mcp.close_all] if self.mcp is not None else []),
            self.background_tasks.shutdown,
            self.model_pool.aclose,
            self.jobs.shutdown,
        ])


@dataclass(eq=False)
class AgentScope:
    """一個 agent 自己的狀態。"""
    workdir: Path = _policy(Inherit.INHERIT)
    model: ModelClient = _policy(Inherit.DERIVE)
    tools: ToolRegistry = _policy(Inherit.DERIVE)
    session: Session = _policy(Inherit.DERIVE)
    usage: UsageTracker = _policy(Inherit.DERIVE)
    run: RunLimits = _policy(Inherit.INHERIT)                       # 這次最上層請求的 token 帳本與子 agent 總數
    subagent_slots: asyncio.Semaphore = _policy(Inherit.DERIVE)      # 這個 agent 同時在跑的前景子 agent（每個 agent 一份）
    name: str = _policy(Inherit.DERIVE, default="lead")
    depth: int = _policy(Inherit.DERIVE, default=0)                  # 0 = lead；每往下派生一層 +1
    task_owner: str = _policy(Inherit.DERIVE, default="lead")        # 背景任務的 owner 鍵（lead 是 "lead"，其他是「名字#流水號」）
    system_prompt_extra: str = _policy(Inherit.DERIVE, default="")
    ask_user: AskUserFn | None = _policy(Inherit.DERIVE, default=None)   # None = 沒有人能回答 AskUser，也不送這個工具給模型
    steer: SteerFn | None = _policy(Inherit.RESET, default=None)     # 使用者中途輸入的來源（只有 CLI 的 lead 有）


@dataclass(frozen=True)
class ChildSpec:
    """派生一個 agent 時，呼叫端決定的部分。"""
    name: str
    model: ModelClient
    tools: ToolRegistry
    session: Session
    mode: str
    max_turns: int
    system_prompt_extra: str = ""
    can_ask: bool = True


Derivation = Callable[["Agent", ChildSpec], Any]

CONFIG_DERIVATIONS: Mapping[str, Derivation] = MappingProxyType({
    "mode": lambda parent, spec: spec.mode,
    "max_turns": lambda parent, spec: min(parent.config.max_turns, spec.max_turns),
})

SCOPE_DERIVATIONS: Mapping[str, Derivation] = MappingProxyType({
    "model": lambda parent, spec: spec.model,
    "tools": lambda parent, spec: spec.tools,
    "session": lambda parent, spec: spec.session,
    "usage": lambda parent, spec: parent.scope.usage.child(spec.name),
    "subagent_slots": lambda parent, spec: asyncio.Semaphore(parent.config.max_concurrent_subagents),
    "name": lambda parent, spec: spec.name,
    "depth": lambda parent, spec: parent.scope.depth + 1,
    "task_owner": lambda parent, spec: f"{spec.name}#{parent.services.next_owner_id()}",
    "system_prompt_extra": lambda parent, spec: spec.system_prompt_extra,
    "ask_user": lambda parent, spec: parent.scope.ask_user if spec.can_ask else None,
})

D = TypeVar("D", bound="DataclassInstance")


def _field_default(f: Field[Any]) -> Any:
    if f.default is not MISSING:
        return f.default
    if f.default_factory is not MISSING:
        return f.default_factory()
    raise TypeError(f"RESET field {f.name!r} needs a default")


def derive(cls: type[D], current: D, derivations: Mapping[str, Derivation], parent: Agent, spec: ChildSpec) -> D:
    """照每個欄位的 Inherit 標記，從 current（上層 agent 的值）組出派生 agent 的值。"""
    values: dict[str, Any] = {}
    for f in fields(cls):
        policy = policy_of(f)
        if policy is Inherit.INHERIT:
            values[f.name] = getattr(current, f.name)
        elif policy is Inherit.RESET:
            values[f.name] = _field_default(f)
        else:
            values[f.name] = derivations[f.name](parent, spec)
    return cls(**values)


def resolve_token_budget(config: RunConfig, window_tokens: int) -> int:
    if config.token_budget != "auto":
        return config.token_budget
    return window_tokens * BUDGET_WINDOWS if window_tokens > 0 else FALLBACK_TOKEN_BUDGET


def new_run_limits(config: RunConfig, window_tokens: int) -> RunLimits:
    return RunLimits(BudgetLedger(resolve_token_budget(config, window_tokens)), config.max_total_subagents)


def child_session(parent: Session, name: str) -> Session:
    """派生 agent 的對話存檔：放在上層對話旁邊（<上層 id>.<名字>.jsonl），存不存檔跟著上層。"""
    return Session(parent.path.with_name(f"{parent.id}.{name}.jsonl"), persist=parent.persist)


@dataclass(eq=False)
class Agent:
    """一個 agent。物件本身一直是同一個（迴圈、執行器、CLI 都拿著它）；config 會被整個換掉，所以用到時才讀。"""
    config: RunConfig
    services: RuntimeServices
    scope: AgentScope

    @classmethod
    def create(cls, workdir: Path, model: ModelClient, session: Session, *, config: RunConfig | None = None,
               services: RuntimeServices | None = None, tools: ToolRegistry | None = None, name: str = "lead",
               ask_user: AskUserFn | None = None, steer: SteerFn | None = None,
               system_prompt_extra: str = "") -> Agent:
        """建立最上層（depth 0）的 agent。沒給 services 時用最小的一組（見 RuntimeServices.for_workdir）。"""
        root = Path(workdir).resolve()
        cfg = config if config is not None else RunConfig()
        registry = tools if tools is not None else default_tools()
        apply_profile(registry, cfg.profile)
        scope = AgentScope(workdir=root, model=model, tools=registry, session=session, usage=UsageTracker(name),
                           run=new_run_limits(cfg, 0), subagent_slots=asyncio.Semaphore(cfg.max_concurrent_subagents),
                           name=name, task_owner=name, system_prompt_extra=system_prompt_extra, ask_user=ask_user,
                           steer=steer)
        agent = cls(cfg, services if services is not None else RuntimeServices.for_workdir(root, model), scope)
        agent.adopt_session(session)
        return agent

    def adopt_session(self, session: Session) -> None:
        """換成另一段對話（啟動時、/new、/resume）：用量從零開始，檢查點清單換成這段對話存檔裡的，
        所以重啟後 /rewind 還找得到崩潰前的快照。"""
        self.scope.session = session
        self.scope.usage.reset()
        if self.services.checkpoints is not None:
            self.services.checkpoints.adopt(session.checkpoint_records())

    # ---- 設定 -------------------------------------------------------------------

    def reconfigure(self, **changes: Any) -> None:
        """換掉 config（frozen）裡的幾個欄位。之後的每一次讀取都看到新值，例如執行中切換權限模式。"""
        self.config = replace(self.config, **changes)

    def set_profile(self, profile: str) -> None:
        """換助理類型（/config set profile）：系統提示與要送給模型的工具一起換。"""
        self.reconfigure(profile=profile)
        apply_profile(self.scope.tools, profile)

    def check_scope(self) -> CheckScope:
        """這個 agent 現在的權限判定位置（模式與工作目錄）。每次判定時才建，所以模式改了立刻生效。"""
        return CheckScope(self.config.mode, self.scope.workdir)

    def window_tokens(self) -> int:
        """這個 agent 的模型現在的上下文視窗（tokens）。模型沒有視窗事實（測試用的假模型）時回 0。"""
        fact = getattr(self.scope.model, "window", None)
        return fact.tokens if isinstance(fact, WindowFact) else 0

    def start_request(self) -> None:
        """depth 0 的 agent 開始一次新的請求：換一份新的 token 帳本與子 agent 計數（依現在的設定與模型視窗）。
        派生的 agent 沿用上層的那一份，不呼叫這個。"""
        self.scope.run = new_run_limits(self.config, self.window_tokens())

    def record_model_call(self, prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0) -> None:
        """記一次這個 agent 的模型呼叫：用量樹、這次請求的 token 帳本與對話存檔（usage_delta）在同一個地方記，不會不一致。"""
        self.scope.usage.call(prompt_tokens, completion_tokens, cached_tokens)
        self.scope.run.ledger.charge((prompt_tokens or 0) + (completion_tokens or 0))
        self.scope.session.log("usage_delta", agent=self.scope.name, prompt_tokens=prompt_tokens or 0,
                               completion_tokens=completion_tokens or 0, cached_tokens=cached_tokens or 0)

    def effective_compaction(self) -> CompactionConfig:
        """現在生效的壓縮門檻：同一套比例與封頂，套在這個 agent 的模型現在的視窗上。"""
        return self.config.compaction.at_window(self.window_tokens())

    # ---- 掛上功能 -----------------------------------------------------------------

    def use_tasks(self, store: TaskStore, reminder_every: int = 3) -> None:
        """掛上任務清單：註冊 TaskCreate/TaskUpdate/TaskList/TaskGet 與內建的任務提醒 hook。"""
        from ..tools.tasks import task_reminder_hook, task_tools
        self.services.tasks = store
        self.scope.tools.add(*task_tools(store))
        if reminder_every > 0:
            self.services.hooks.add("after_tool", task_reminder_hook(store, reminder_every), name="task_reminder")

    def use_browser(self, session: BrowserSession | None = None) -> None:
        """註冊 Browser 工具（Playwright 在第一次使用時才啟動）。"""
        from ..tools.browser import browser_tool
        self.services.browser = session if session is not None else BrowserSession()
        self.scope.tools.add(browser_tool(self.services.browser))

    def use_worktrees(self, manager: WorktreeManager) -> None:
        """isolation=worktree 的任務在認領時建立 git worktree；註冊 MergeTaskWorktree（lead 專用）。"""
        from ..tools.worktree import merge_tool
        self.services.worktrees = manager
        if self.services.tasks is not None:
            self.scope.tools.add(merge_tool(manager, self.services.tasks))

    def use_project(self, project: ProjectContext) -> None:
        """掛上專案上下文並註冊 Skill 工具。記憶沒有專屬工具：記憶資料夾用既有的檔案工具讀寫。"""
        from ..tools.project import skill_tool
        self.services.project = project
        self.services.permissions.memory_layout = project.memory_layout   # 記憶資料夾的免詢問通道（permission/engine.py）
        self.scope.tools.add(skill_tool(project))

    def enable_subagents(self, max_turns: int = 50) -> None:
        from ..task.subagent import agent_tool
        self.scope.tools.add(agent_tool(max_turns))

    # ---- 派生 -------------------------------------------------------------------

    def spawn_child(self, name: str, *, model: ModelClient | None = None, tools: ToolRegistry | None = None,
                    exclude_tools: Collection[str] = (), session: Session | None = None, mode: str | None = None,
                    max_turns: int | None = None, system_prompt_extra: str = "", can_ask: bool = True) -> Agent:
        """派生一個 agent（深度 +1），共用同一組 RuntimeServices；每個欄位照它的 Inherit 標記處理。
        tools 沒給時：有 exclude_tools 就複製一份不含它們的 registry，否則共用上層的 registry。"""
        if tools is None:
            if exclude_tools:
                tools = ToolRegistry().add(*(t for t in self.scope.tools.tools.values() if t.name not in exclude_tools))
                apply_profile(tools, self.config.profile)
            else:
                tools = self.scope.tools
        spec = ChildSpec(name=name, model=model if model is not None else self.scope.model, tools=tools,
                         session=session if session is not None else child_session(self.scope.session, name),
                         mode=mode if mode is not None else self.config.mode,
                         max_turns=max_turns if max_turns is not None else self.config.max_turns,
                         system_prompt_extra=system_prompt_extra, can_ask=can_ask)
        return Agent(config=derive(RunConfig, self.config, CONFIG_DERIVATIONS, self, spec), services=self.services,
                     scope=derive(AgentScope, self.scope, SCOPE_DERIVATIONS, self, spec))

    # ---- 送給模型的內容 -------------------------------------------------------------

    def hides_tool(self, tool: Tool) -> bool:
        """這個工具不送給模型：被沒有範圍的 deny 規則整個擋掉，或它要有人回答（AskUser）而這個 agent 沒有回答者。"""
        if tool.needs_user and self.scope.ask_user is None:
            return True
        return self.services.permissions.hidden(tool)

    def system_prompt_blocks(self) -> list[tuple[str, str]]:
        """系統提示拆成 (區塊名稱, 文字)，給 /context 逐區塊估 token；`system_prompt()` 就是把它們用空行串起來。

        順序照「多久變一次」由慢到快排，本機伺服器的 KV cache 靠前綴比對：
        固定的指令與環境 → 專案說明檔、Skill、記憶索引 → 額外上下文
        → 延遲載入工具目錄（ToolSearch 啟用工具時會縮短）→ 權限模式（/mode 會改）。"""
        cfg, scope = self.config, self.scope
        blocks = system_blocks(scope.workdir, cfg.mode, "", language=cfg.language, profile=cfg.profile,
                               with_mode=False)
        if self.services.project:
            blocks += self.services.project.section_texts(tool_names=scope.tools.names())
        if scope.system_prompt_extra.strip():
            blocks.append(("額外上下文（system_prompt_extra）", scope.system_prompt_extra.strip()))
        deferred = scope.tools.deferred_catalog(self.hides_tool)
        if deferred:
            names = ", ".join(tname for tname, _ in deferred)
            blocks.append(("延遲載入工具目錄", f"<deferred-tools>Load via ToolSearch: {names}</deferred-tools>"))
        return blocks + mode_blocks(cfg.mode)

    def system_prompt(self) -> str:
        return "\n\n".join(text for _, text in self.system_prompt_blocks())
