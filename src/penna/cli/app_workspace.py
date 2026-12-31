"""CLI workspace feature attachment, startup memory consolidation, and interactive prompt factories."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from rich.text import Text

from penna.cli.render import diagnostic_warning, render_approval_preview
from penna.cli.tui_state import Choice
from penna.config.primitives import USER_CONFIG_DIR_ENV, env_raw
from penna.context.config import legacy_dirs
from penna.context.memory.extract import maybe_consolidate_project_store
from penna.context.memory.store import (
    FileMemoryStore,
    record_session_for_consolidation,
    resolve_stores,
)
from penna.context.plugins import approved_plugin_hooks, approved_plugin_mcp
from penna.context.project import ProjectContext
from penna.runtime.agent.agent import (
    BackgroundPermissionDecision,
    BackgroundPermissionRequest,
)
from penna.runtime.agent.defs import load_agent_defs
from penna.runtime.core.checks import (
    edit_check_hook,
    edit_check_timeout,
    parse_checks,
)
from penna.runtime.core.loop import PermissionResult
from penna.task.store import TaskStore
from penna.task.worktree import WorktreeManager
from penna.tools.browser import (
    BrowserSession,
    PlaywrightBackend,
    playwright_available,
)
from penna.utils import events as ev

if TYPE_CHECKING:
    from rich.console import Console

    from penna.cli.render import Renderer
    from penna.config.primitives import ChildEnv
    from penna.context.config import Config, LoadedEnv
    from penna.context.project import InstructionFile
    from penna.context.settings import Settings
    from penna.model.pool import ModelPool
    from penna.runtime.agent.agent import Agent
    from penna.tools.remote import RemoteWorkspace, RemoteWorktreeManager


CYCLE_MODES = ("default", "acceptEdits", "auto", "plan")


class ConsolePrintProto(Protocol):
    """Minimal console printing contract shared by Rich Console and startup notice buffers."""

    def print(self, *objects: object, soft_wrap: bool | None = None) -> None: ...


class PromptRouterProto(Protocol):
    """Narrow router interface consumed by interactive permission and AskUser callbacks."""

    eof: bool
    on_interrupt: Callable[[], None] | None

    async def ask_choice(
        self,
        prompt: str,
        choices: list[Choice],
        *,
        default: str | None = None,
        allow_free_text: bool = False,
    ) -> str: ...

    async def ask_questions(
        self,
        questions: list[ev.Question],
        *,
        who: str = "penna",
    ) -> list[ev.QuestionAnswer]: ...


class PermissionOutcomeProto(Protocol):
    """Result shape returned by an interactive permission prompt callback."""

    allow: bool
    message: str
    remember: bool


def _print_feature_errors(console: ConsolePrintProto, errors: Sequence[str], label: str) -> None:
    for err in errors:
        console.print(Text(f"{label}：{err}", style="red"), soft_wrap=True)


def _resolve_user_home() -> Path | None:
    try:
        return None if env_raw(USER_CONFIG_DIR_ENV) else Path.home()
    except RuntimeError:
        return None


def _attach_project_and_plugins(
    agent: Agent,
    cfg: Config,
    settings: Settings,
    console: ConsolePrintProto,
    loaded: LoadedEnv,
    project_env_names: frozenset[str],
    *,
    home: Path | None,
    remote: RemoteWorkspace | None,
    remote_instructions: Sequence[InstructionFile],
) -> ProjectContext:
    is_remote = remote is not None
    stores = (
        []
        if is_remote
        else (
            resolve_stores(
                cfg.workdir,
                trusted_dir=settings.auto_memory_directory,
                project_env_names=project_env_names,
            )
            if cfg.auto_memory
            else []
        )
    )
    project = ProjectContext.load(
        cfg.workdir,
        home=home,
        max_instruction_chars=cfg.instruction_max_chars,
        skill_paths=settings.skill_paths,
        memory_stores=() if is_remote else stores,
        trusted=False if is_remote else not cfg.restrict_project,
        include_bundled=True,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        approved_plugin_exec=settings.approved_plugin_exec,
        memory_read_only=True if is_remote else bool(agent.config.memory_read_only),
        remote_workdir=remote.cwd if remote is not None else None,
        remote_instructions=remote_instructions if is_remote else (),
    )
    agent.use_project(project)
    for err in project.errors:
        console.print(Text(f"Skill 讀取問題：{err}", style="yellow"))
    if project.plugin_discovery is not None:
        for notice in project.plugin_discovery.notices:
            if notice.code in ("skipped:hooks", "skipped:mcpServers") or notice.code.startswith("security:"):
                console.print(
                    Text(f"· Plugin Pack 通知 [{notice.code}]：{notice.message}", style="yellow"),
                    soft_wrap=True,
                )
    if loaded.ignored_names:
        ignored = "、".join(sorted(loaded.ignored_names))
        console.print(
            Text(
                f"· 專案 .env 裡的 {ignored} 已忽略（控制程式行為的名稱只信任你自己的環境）",
                style="yellow",
            ),
            soft_wrap=True,
        )
    if not is_remote:
        for old_dir in legacy_dirs(cfg.workdir):
            console.print(
                Text(
                    f"· {old_dir} 是改名前的資料夾，penna 已不再讀它；要沿用裡面的設定請自己搬到 .penna",
                    style="yellow",
                ),
                soft_wrap=True,
            )
    for line in agent.scope.session.recovery.notices():
        console.print(Text(line, style="yellow"), soft_wrap=True)
    return project


def _attach_worktree_and_tasks(
    agent: Agent,
    cfg: Config,
    settings: Settings,
    console: ConsolePrintProto,
    project: ProjectContext,
    *,
    home: Path | None,
    remote: RemoteWorkspace | None,
    remote_worktree_cls: Callable[[RemoteWorkspace], RemoteWorktreeManager] | None,
) -> None:
    is_remote = remote is not None
    workspace_key = remote.canonical_uri if remote is not None else None
    tasks = TaskStore.for_workdir(
        workspace_key if workspace_key is not None else cfg.workdir,
        cfg.task_list,
    )
    if released := tasks.release_dead_claims():
        named = "、".join(f"#{t.id} {t.subject[:30]}" for t in released[:5])
        more = f" 等 {len(released)} 個" if len(released) > 5 else ""
        console.print(
            Text(
                f"· 前一次工作階段留下 {len(released)} 個進行中的任務，認領它的程序已不在，已放回待辦：{named}{more}",
                style="yellow",
            ),
            soft_wrap=True,
        )
    agent.use_tasks(tasks, cfg.task_reminder_turns)
    agent_defs = load_agent_defs(
        cfg.workdir,
        home,
        trusted=False if is_remote else not cfg.restrict_project,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        plugin_discovery=project.plugin_discovery,
    )
    _print_feature_errors(console, agent_defs.errors, "Agent 定義問題")
    for warning in agent_defs.warnings:
        console.print(Text(f"Agent 定義提示：{warning}", style="yellow"), soft_wrap=True)
    agent.enable_subagents(cfg.subagent_max_turns, agent_defs)
    if cfg.worktrees:
        if is_remote and remote is not None and remote_worktree_cls is not None:
            agent.use_worktrees(remote_worktree_cls(remote))
        elif not is_remote:
            agent.use_worktrees(WorktreeManager(cfg.workdir))
    if cfg.browser and playwright_available():
        agent.use_browser(BrowserSession(PlaywrightBackend(headless=cfg.browser_headless)))


def _attach_hooks_and_checks(
    agent: Agent,
    cfg: Config,
    settings: Settings,
    console: ConsolePrintProto,
    project: ProjectContext,
    child_env: ChildEnv,
    *,
    is_remote: bool,
) -> None:
    merged_hooks = list(settings.hooks)
    if project.plugin_discovery is not None:
        merged_hooks.extend(approved_plugin_hooks(project.plugin_discovery))
        for mname, mcfg in approved_plugin_mcp(project.plugin_discovery).items():
            if mname not in settings.mcp_servers:
                settings.mcp_servers[mname] = mcfg
            if agent.services.mcp is not None and mname not in agent.services.mcp.configs:
                agent.services.mcp.configs[mname] = mcfg
    agent.services.hooks.load_settings(merged_hooks)
    check_errors: list[str] = []
    if not is_remote:
        checks, check_errors = parse_checks(settings.post_edit_checks)
        if checks:
            agent.services.hooks.add(
                "after_edit",
                edit_check_hook(checks, cfg.workdir, child_env),
                timeout=edit_check_timeout(checks),
            )
    _print_feature_errors(console, [*agent.services.hooks.errors, *check_errors], "hook 設定錯誤")


def attach_workspace_features(
    agent: Agent,
    cfg: Config,
    settings: Settings,
    console: ConsolePrintProto,
    loaded: LoadedEnv,
    project_env_names: frozenset[str],
    child_env: ChildEnv,
    *,
    remote: RemoteWorkspace | None,
    remote_instructions: Sequence[InstructionFile],
    remote_worktree_cls: Callable[[RemoteWorkspace], RemoteWorktreeManager] | None = None,
) -> None:
    """Attach project instructions, tasks, subagent definitions, worktrees, browser, hooks, and checks."""
    home = _resolve_user_home()
    project = _attach_project_and_plugins(
        agent,
        cfg,
        settings,
        console,
        loaded,
        project_env_names,
        home=home,
        remote=remote,
        remote_instructions=remote_instructions,
    )
    _attach_worktree_and_tasks(
        agent,
        cfg,
        settings,
        console,
        project,
        home=home,
        remote=remote,
        remote_worktree_cls=remote_worktree_cls,
    )
    _attach_hooks_and_checks(
        agent,
        cfg,
        settings,
        console,
        project,
        child_env,
        is_remote=remote is not None,
    )


def schedule_startup_memory_consolidation(
    proj_store: FileMemoryStore,
    pool: ModelPool | None,
    *,
    workspace_root: Path,
    session: object = None,
) -> asyncio.Task[None]:
    """Record the startup session and run threshold-gated project memory consolidation in the background."""

    async def _run() -> None:
        try:
            await asyncio.to_thread(record_session_for_consolidation, proj_store)
            await maybe_consolidate_project_store(proj_store, pool, workspace_root=workspace_root)
        except asyncio.CancelledError:
            raise
        except (OSError, TimeoutError, RuntimeError, ValueError) as exc:
            log = getattr(session, "log", None)
            if callable(log):
                try:
                    log("memory_consolidation_error", error=f"{type(exc).__name__}: {exc}")
                except OSError:
                    pass

    return asyncio.create_task(_run())


def _default_mode_changes(current: str, mode: str) -> dict[str, object]:
    if mode == "plan":
        return {} if current == "plan" else {"pre_plan_mode": current}
    return {"pre_plan_mode": None}


def cycle_permission_mode(
    agent: Agent,
    *,
    console: Console | None = None,
    mode_changes_fn: Callable[[str, str], Mapping[str, object]] | None = None,
    diagnostic_warning_fn: Callable[..., Text] | None = None,
) -> str:
    """Advance the agent's permission mode through CYCLE_MODES and record the change."""
    current = agent.config.mode
    nxt = CYCLE_MODES[(CYCLE_MODES.index(current) + 1) % len(CYCLE_MODES)] if current in CYCLE_MODES else CYCLE_MODES[0]
    changes = _default_mode_changes(current, nxt) if mode_changes_fn is None else mode_changes_fn(current, nxt)
    agent.reconfigure(mode=nxt, **changes)
    agent.scope.session.record(
        ev.SettingChanged(scope="session", key="permission_mode", old=current, new=nxt, source="shift_tab")
    )
    if nxt == "auto" and not bool(getattr(agent.config, "llm_judges_enabled", False)):
        warn = "auto 模式需在使用者設定啟用 llm_judges_enabled（/config set llm_judges_enabled true）；目前維持 fail-closed"
        if console is not None:
            warn_fn = diagnostic_warning if diagnostic_warning_fn is None else diagnostic_warning_fn
            console.print(warn_fn(warn, console=console), soft_wrap=True)
        return "權限模式：auto（llm_judges_enabled 未啟用，維持 fail-closed；Shift+Tab 切換）"
    return f"權限模式：{nxt}（Shift+Tab 切換）"


def make_permission_prompt(
    console: Console,
    renderer: Renderer,
    router: PromptRouterProto,
    lock: asyncio.Lock | None = None,
    *,
    interrupt_on_cancel: bool = True,
    workdir: Path | None = None,
    defer_when_drafting: bool = False,
    render_approval_preview_fn: Callable[..., None] | None = None,
) -> Callable[[ev.PermissionRequest], Awaitable[PermissionResult]]:
    """Create the interactive tool permission prompt callback bound to console, renderer, and router."""
    preview_fn = render_approval_preview if render_approval_preview_fn is None else render_approval_preview_fn
    prompt_lock = asyncio.Lock() if lock is None else lock

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        wait_slot = getattr(router, "wait_for_approval_slot", None)
        if callable(wait_slot):
            awaited = wait_slot(defer_when_drafting=defer_when_drafting)
            if isinstance(awaited, Awaitable):
                await awaited
        async with prompt_lock:
            renderer.end_stream()
            is_remote = bool(getattr(renderer, "is_remote", False))
            preview_fn(console, req, workdir=None if is_remote else workdir, is_remote=is_remote)
            can_always = bool(req.suggestion)
            suggestion = (
                ", ".join(
                    "修改這個資料夾裡的檔案，penna 設定、.git、.env、AGENTS.md 除外" if s == "Edit(./**)" else s
                    for s in req.suggestion
                )
                if can_always
                else ""
            )
            if can_always:
                where = "會嘗試寫進 ~/.penna/projects/.../settings.local.json，之後都不再問" if req.persist else "本次對話有效"
                console.print(Text(f"  [a] 會一律允許：{suggestion}（{where}）", style="dim"), soft_wrap=True)
            choices = [
                Choice("y", "允許"),
                *([Choice("a", f"一律允許 ({suggestion})")] if can_always else []),
                Choice("n", "拒絕並輸入替代指示", "直接打字附上理由讓回合繼續；Esc 拒絕並中斷"),
            ]
            try:
                ans = (await router.ask_choice("  允許？", choices, default="y", allow_free_text=True)).strip()
            except EOFError:
                if interrupt_on_cancel and not router.eof and router.on_interrupt is not None:
                    router.on_interrupt()
                return PermissionResult(False, "使用者取消")
            low = ans.lower()
            if low in ("y", "yes", "是"):
                return PermissionResult(True)
            if low in ("a", "always") and can_always:
                return PermissionResult(True, remember=True)
            if low in ("n", "no", "否", ""):
                return PermissionResult(False, "使用者拒絕")
            if low.startswith("n ") or low.startswith("n:"):
                return PermissionResult(False, ans[2:].strip())
            return PermissionResult(False, ans)

    return can_use_tool


def make_background_permission_handler(
    can_use_tool: Callable[[ev.PermissionRequest], Awaitable[PermissionOutcomeProto]],
) -> Callable[[BackgroundPermissionRequest], Awaitable[BackgroundPermissionDecision]]:
    """Forward background subagent permission requests through the interactive permission callback."""

    async def handle_bg_permission(req: BackgroundPermissionRequest) -> BackgroundPermissionDecision:
        perm_req = ev.PermissionRequest(
            agent=req.agent_name,
            tool_call_id=req.tool_call_id or req.request_id,
            tool=req.tool_name,
            args=req.args,
            reason=req.reason,
            suggestion=list(req.suggestion),
            persist=req.persist,
            source=req.source,
        )
        res = await can_use_tool(perm_req)
        return BackgroundPermissionDecision(
            allow=bool(res.allow),
            message=str(res.message or ""),
            remember=bool(res.remember),
        )

    return handle_bg_permission


def make_user_asker(
    renderer: Renderer,
    router: PromptRouterProto,
    lock: asyncio.Lock,
) -> Callable[[ev.UserQuestion], Awaitable[list[ev.QuestionAnswer]]]:
    """Create the interactive AskUser callback serialized on the shared prompt lock."""

    async def ask_user(q: ev.UserQuestion) -> list[ev.QuestionAnswer]:
        async with lock:
            renderer.end_stream()
            who = "penna" if q.agent == "lead" else q.agent
            return await router.ask_questions(q.questions, who=who)

    return ask_user


async def settle_other_nodes(agent: Agent) -> None:
    """Probe non-lead model nodes when multiple models are configured in the pool."""
    pool = agent.services.model_pool
    if len(pool.models) > 1:
        await pool.probe_non_lead(lead=agent.lead_model)
