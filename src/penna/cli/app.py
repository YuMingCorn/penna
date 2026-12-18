from __future__ import annotations

from contextlib import nullcontext
from enum import Enum
import inspect
import os
import signal
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable

from .. import __version__
from .args import parse_args, truncate_flag_value, validate_cli_args
from .bootstrap import BootstrapState
from .term import flush_stdio, restore_windows_console, setup_windows_console
from .trust_gate import ensure_workspace_trust

if TYPE_CHECKING:
    import argparse
    import asyncio
    from rich.console import Console
    from ..context.config import Config
    from ..context.session import Session
    from ..permission.trust import TrustDecision
    from ..runtime import events as ev
    from ..runtime.agent import Agent
    from .input_layer import InputRouter
    from .render import JsonOutput, Renderer


def __getattr__(name: str) -> Any:
    if name == "InputRouter":
        from .input_layer import InputRouter
        return InputRouter
    if name == "Choice":
        from .input_layer import Choice
        return Choice
    if name == "Renderer":
        from .render import Renderer
        return Renderer
    if name == "load_env":
        from ..context.config import load_env
        return load_env
    if name == "load_settings":
        from ..context.settings import load_settings
        return load_settings
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _attr(name: str) -> Any:
    val = globals().get(name)
    return __getattr__(name) if val is None else val


def _print_errors(console: Console, errors, label: str = "設定檔讀取失敗") -> None:
    if not errors:
        return
    from rich.text import Text

    for err in errors:
        console.print(Text(f"{label}：{err}", style="red"))


def _sync_user_file(console: Console, loaded: Any) -> None:
    """Create or update the complete User file (~/.penna/settings.json) and its baseline before settings are read.
    Never stops startup: a failure is printed and the file is read as it is."""
    from rich.text import Text

    from ..context.config import user_config_dir
    from ..context.user_file import sync_user_file

    files = {f.source: f for f in getattr(loaded, "dotenv", ())}
    report = sync_user_file(user_config_dir(), files.get("user_env"), files.get("packaged_env"))
    for line in report.notices():
        console.print(Text(line, style="yellow" if line.startswith("· 內建預設值有更新") else "dim"), soft_wrap=True)
    _print_errors(console, report.errors, "使用者設定檔")


def _repetition_config(cfg: Any):
    from ..model.repetition import RepetitionConfig

    return RepetitionConfig(enabled=bool(cfg.repetition_guard),
                            max_repeats=int(cfg.repetition_max_repeats),
                            max_channel_chars=int(cfg.repetition_max_chars))


def _load_config_and_settings(args: argparse.Namespace, console: Console, *, resolve_node: bool = True,
                               sync_user: bool = True):
    from rich.text import Text

    from ..config.defaults import set_constant_overrides
    from ..config.sources import describe, hidden_by_environment
    from ..context.config import (LOCAL_PROVIDER, ChildEnv, Config, apply_model_profile, collect_sources,
                                  env_workdir, explicit_profile_fields, flags_from_args, resolve_config_settings)
    from ..model.dialect import parse_engine
    from ..permission.modes import normalize_mode

    restricted = bool(getattr(args, "restricted", False))
    child_env = ChildEnv()
    load_env_fn = _attr("load_env")
    if restricted:
        from ..permission.trust import without_project_dotenv

        with without_project_dotenv():
            loaded = load_env_fn()
    else:
        loaded = load_env_fn()
    if loaded.unreadable:
        console.print(Text(f"· .env 檔不是 UTF-8，已略過：{'、'.join(loaded.unreadable)}（請另存成 UTF-8）", style="yellow"),
                      soft_wrap=True)
    child_env.dotenv_names |= loaded.names | set(getattr(args, "dotenv_names", ()))
    project_env_names = loaded.project_dotenv_names | frozenset(getattr(args, "dotenv_project_names", ()))
    workdir = Path(args.workdir).expanduser().resolve() if args.workdir else env_workdir()
    if sync_user:
        _sync_user_file(console, loaded)
    settings = _attr("load_settings")(workdir, restrict_project=restricted)
    set_constant_overrides(settings.constants)      # 設定值的預設值要看得到覆寫，所以放在解析之前
    inputs = collect_sources(loaded, child_env.dotenv_names, flags_from_args(args))
    resolved = resolve_config_settings(inputs, settings.layers, settings.generated_settings())
    cfg = Config.from_resolved(resolved)
    cfg.workdir = workdir
    cfg.source_inputs = inputs
    cfg.restrict_project = restricted
    _print_errors(console, settings.errors)
    if hidden := {key: hidden_by_environment(r) for key, r in resolved.items() if hidden_by_environment(r)}:
        console.print(Text("· 設定檔的值被更高優先的來源蓋過：" + "、".join(
            f"{key}（{describe(resolved[key])} 蓋過 {'、'.join(c.source for c in found)} 範圍的設定）"
            for key, found in hidden.items()) + "；/config get <鍵> 可看細節", style="yellow"), soft_wrap=True)

    try:
        cfg.engine = parse_engine(cfg.engine)
    except ValueError as e:
        console.print(Text(f"AGENT_ENGINE：{e}；改用 auto", style="red"))
        cfg.engine = "auto"
    node_errors: list[str] = []
    node_warnings: list[str] = []
    default_node = None
    needs_node = resolve_node or bool((settings.nodes or {}).get("default")) or (
        (cfg.provider or LOCAL_PROVIDER).strip().lower() != LOCAL_PROVIDER)
    if needs_node:
        from ..model.pool import default_node_config, resolve_api_key

        default_node = default_node_config(settings, cfg, node_errors, node_warnings)
        cfg.base_url, cfg.model, cfg.engine = default_node.base_url, default_node.model, default_node.engine
        cfg.provider = default_node.provider
        cfg.api_key = resolve_api_key(default_node)[0]
    apply_model_profile(cfg, str(resolved["model_profile"].value), explicit_profile_fields(resolved))
    mode = normalize_mode(cfg.mode)
    return cfg, settings, mode, loaded, child_env, project_env_names, default_node, node_errors, node_warnings


def build(args: argparse.Namespace, console: Console) -> tuple[Agent, Config]:
    from rich.text import Text

    from ..context.config import (USER_CONFIG_DIR_ENV, compaction_for, legacy_dirs, migrate_legacy_project_folders,
                                  profile_guards, traces_root)
    from ..context.memory import resolve_stores
    from ..context.project import ProjectContext
    from ..context.session import Session
    from ..context.settings import local_settings_path
    from ..model.classifier import PermissionClassifier
    from ..model.pool import ModelPool
    from ..permission.checkpoint import CheckpointManager
    from ..permission.engine import PermissionEngine
    from ..runtime.agent import Agent, RunConfig, RuntimeServices
    from ..runtime.agent_defs import load_agent_defs
    from ..runtime.checks import edit_check_hook, edit_check_timeout, parse_checks
    from ..runtime.hooks import HookDispatcher
    from ..tools import default_tools
    from ..tools.mcp import MCPManager

    (cfg, settings, mode, loaded, child_env, project_env_names,
     default_node, node_errors, node_warnings) = _load_config_and_settings(args, console, resolve_node=True)

    perms = PermissionEngine.from_strings(settings.allow, settings.ask, settings.deny, settings.rule_sources)
    perms.local_settings = local_settings_path(cfg.workdir)

    rep_cfg = _repetition_config(cfg)
    pool = ModelPool.from_settings(settings, cfg, default_node=default_node, repetition_config=rep_cfg,
                                   inline_tool_calls=cfg.inline_tool_calls, child_env=child_env)
    _print_errors(console, [*node_errors, *pool.errors])
    for warning in dict.fromkeys([*node_warnings, *pool.warnings]):
        console.print(Text(warning, style="yellow"))
    lead_model = pool.for_role("lead") if pool.is_configured else None
    from .commands import (CLASSIFIER_DISABLED_JUDGES_REASON, CLASSIFIER_UNAVAILABLE_ROUTE_REASON,
                           resolve_classifier_model)

    classifier_model = resolve_classifier_model(pool, cfg, rep_cfg=rep_cfg)
    if not cfg.llm_judges_enabled:
        perms.classifier = None
        perms.classifier_disabled_reason = CLASSIFIER_DISABLED_JUDGES_REASON
    elif classifier_model is None:
        perms.classifier = None
        perms.classifier_disabled_reason = CLASSIFIER_UNAVAILABLE_ROUTE_REASON
    else:
        perms.classifier = PermissionClassifier(classifier_model, timeout=cfg.classifier_timeout, pool=pool)
        perms.classifier_disabled_reason = ""
    perms.classifier_fail_limit = cfg.classifier_fail_limit
    perms.classifier_retry_after = cfg.classifier_retry_after
    for line in migrate_legacy_project_folders(cfg.workdir):     # 要在第一次用到新鍵的資料夾之前
        console.print(Text(line, style="yellow"), soft_wrap=True)
    trace_root = traces_root(cfg.workdir, cfg.trace_dir)
    if args.resume:
        session = Session.load(cfg.workdir, args.resume, trace_root)
    elif args.cont:
        session = Session.latest(cfg.workdir, trace_root)
    else:
        session = Session.create(cfg.workdir, traces_root=trace_root)
    run_config = RunConfig(mode=mode, max_turns=cfg.max_turns, compaction=compaction_for(cfg), language=cfg.language,
                           guards=profile_guards(cfg), memory_select=cfg.memory_select,
                           memory_recall=cfg.memory_recall,
                           memory_read_only=bool(cfg.restrict_project),
                           memory_extraction_skip_external=cfg.memory_extraction_skip_external,
                           llm_judges_enabled=cfg.llm_judges_enabled,
                           token_budget=cfg.max_query_tokens or "auto")
    services = RuntimeServices(permissions=perms, hooks=HookDispatcher(cfg.workdir, child_env=child_env),
                               model_pool=pool, checkpoints=CheckpointManager(cfg.workdir),
                               mcp=MCPManager(settings.mcp_servers, workdir=cfg.workdir, child_env=child_env),
                               child_env=child_env)
    agent = Agent.create(cfg.workdir, lead_model, session, config=run_config, services=services,
                         tools=default_tools(edit_reindent=cfg.edit_reindent))

    stores = resolve_stores(cfg.workdir, trusted_dir=settings.auto_memory_directory,
                            user_trusted_dir=settings.user_memory_directory,
                            project_env_names=project_env_names) if cfg.auto_memory else []
    # 說明檔的 @~/ 匯入要有家目錄。設了 PENNA_HOME 時不傳：傳了 home 會讓使用者層改讀 <home>/.penna
    try:
        home = None if os.environ.get(USER_CONFIG_DIR_ENV) else Path.home()
    except RuntimeError:        # 找不到家目錄
        home = None
    project = ProjectContext.load(
        cfg.workdir,
        home=home,
        max_instruction_chars=cfg.instruction_max_chars,
        skill_paths=settings.skill_paths,
        memory_stores=stores,
        trusted=not cfg.restrict_project,
        include_bundled=True,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        approved_plugin_exec=settings.approved_plugin_exec,
    )
    agent.use_project(project)
    for err in project.errors:
        console.print(Text(f"Skill 讀取問題：{err}", style="yellow"))
    if project.plugin_discovery is not None:
        for notice in project.plugin_discovery.notices:
            if notice.code in ("skipped:hooks", "skipped:mcpServers") or notice.code.startswith("security:"):
                console.print(Text(f"· Plugin Pack 通知 [{notice.code}]：{notice.message}", style="yellow"), soft_wrap=True)
    if loaded.ignored_names:
        console.print(Text(f"· 專案 .env 裡的 {'、'.join(sorted(loaded.ignored_names))} 已忽略（控制程式行為的名稱只信任你自己的環境）",
                           style="yellow"), soft_wrap=True)
    for old_dir in legacy_dirs(cfg.workdir):
        console.print(Text(f"· {old_dir} 是改名前的資料夾，penna 已不再讀它；要沿用裡面的設定請自己搬到 .penna",
                           style="yellow"), soft_wrap=True)
    for line in session.recovery.notices():
        console.print(Text(line, style="yellow"), soft_wrap=True)
    from ..task.store import TaskStore

    tasks = TaskStore.for_workdir(cfg.workdir, cfg.task_list)
    if released := tasks.release_dead_claims():
        named = "、".join(f"#{t.id} {t.subject[:30]}" for t in released[:5])
        more = f" 等 {len(released)} 個" if len(released) > 5 else ""
        console.print(Text(f"· 前一次工作階段留下 {len(released)} 個進行中的任務，認領它的程序已不在，已放回待辦：{named}{more}",
                           style="yellow"), soft_wrap=True)
    agent.use_tasks(tasks, cfg.task_reminder_turns)
    if perms.classifier is not None:
        perms.classifier.on_usage = lambda p, c: agent.scope.usage.root().child("classifier").call(p, c)
        perms.classifier.activity_registry = agent.services.agent_registry
    agent_defs = load_agent_defs(
        cfg.workdir,
        home,
        trusted=not cfg.restrict_project,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        plugin_discovery=project.plugin_discovery,
    )
    _print_errors(console, agent_defs.errors, "Agent 定義問題")
    agent.enable_subagents(cfg.subagent_max_turns, agent_defs)
    if cfg.worktrees:
        from ..task.worktree import WorktreeManager

        agent.use_worktrees(WorktreeManager(cfg.workdir))
    if cfg.browser:
        from ..tools.browser import BrowserSession, PlaywrightBackend, playwright_available

        if playwright_available():
            agent.use_browser(BrowserSession(PlaywrightBackend(headless=cfg.browser_headless)))
    from ..context.plugins import approved_plugin_hooks, approved_plugin_mcp

    merged_hooks = list(settings.hooks)
    if project.plugin_discovery is not None:
        merged_hooks.extend(approved_plugin_hooks(project.plugin_discovery))
        for mname, mcfg in approved_plugin_mcp(project.plugin_discovery).items():
            if mname not in settings.mcp_servers:
                settings.mcp_servers[mname] = mcfg
            if agent.services.mcp is not None and mname not in agent.services.mcp.configs:
                agent.services.mcp.configs[mname] = mcfg
    agent.services.hooks.load_settings(merged_hooks)

    checks, check_errors = parse_checks(settings.post_edit_checks)
    if checks:
        agent.services.hooks.add("after_edit", edit_check_hook(checks, cfg.workdir, child_env),
                                 timeout=edit_check_timeout(checks))
    _print_errors(console, [*agent.services.hooks.errors, *check_errors], "hook 設定錯誤")
    return agent, cfg


def _schedule_startup_memory_consolidation(
    proj_store: Any,
    pool: Any,
    *,
    workspace_root: Path,
    session: Any = None,
) -> Any:
    import asyncio
    from ..context.memory import record_session_for_consolidation
    from ..context.memory_extract import maybe_consolidate_project_store

    async def _run() -> None:
        try:
            await asyncio.to_thread(record_session_for_consolidation, proj_store)
            await maybe_consolidate_project_store(proj_store, pool, workspace_root=workspace_root)
        except asyncio.CancelledError:
            raise
        except (OSError, TimeoutError, RuntimeError, ValueError) as exc:
            if session is not None:
                try:
                    session.log("memory_consolidation_error", error=f"{type(exc).__name__}: {exc}")
                except OSError:
                    pass

    return asyncio.create_task(_run())


class ShutdownMode(Enum):
    NORMAL = "normal"
    FORCED_CTRL_C = "forced_ctrl_c"


SHUTDOWN_NOTICE = "正在收尾…再按 Ctrl+C 立即強制結束"
NORMAL_END_SESSION_TIMEOUT_S = 5.0
NORMAL_ACLOSE_TIMEOUT_S = 2.5
FORCED_ACLOSE_TIMEOUT_S = 1.0


def live_background_count(agent: Agent) -> int:
    """只計存活的長任務（Background Subagent + Background Shell Job），不計短促系統活動。"""
    return agent.services.background_tasks.live_count() + agent.services.jobs.live_count()


def project_shell_rows(
    jobs: Any,
    now: float,
    *,
    dismissed: Any = (),
    mono_times: dict[str, tuple[float, float | None]] | None = None,
    wall_now: float | None = None,
    pause_eviction: bool = False,
) -> list[Any]:
    """將 JobManager.jobs 投影為統一底部活動面板的 AgentRow（kind='shell'，long_lived=True）。"""
    import time

    from ..runtime.agent_registry import DONE, DONE_VISIBLE_S, FAILED, RUNNING, STOPPED, AgentRow

    wnow = time.time() if wall_now is None else wall_now
    dismissed_set = set(dismissed)
    out: list[AgentRow] = []
    for job in sorted(jobs.values(), key=lambda j: getattr(j, "started_at", 0.0)):
        jid = str(getattr(job, "id", ""))
        if not jid:
            continue
        done = bool(getattr(job, "done", False))
        if done and jid in dismissed_set:
            continue
        started_wall = float(getattr(job, "started_at", wnow) or wnow)
        finished_wall = getattr(job, "finished_at", None)
        if mono_times is not None:
            cached = mono_times.get(jid)
            if cached is None:
                start_m = now - max(0.0, wnow - started_wall)
                fin_m = (
                    now - max(0.0, wnow - float(finished_wall))
                    if (done and finished_wall is not None)
                    else (now if done else None)
                )
                mono_times[jid] = (start_m, fin_m)
            else:
                start_m, fin_m = cached
                if done and fin_m is None:
                    fin_m = (
                        now - max(0.0, wnow - float(finished_wall))
                        if finished_wall is not None
                        else now
                    )
                    mono_times[jid] = (start_m, fin_m)
        else:
            start_m = now - max(0.0, wnow - started_wall)
            fin_m = (
                now - max(0.0, wnow - float(finished_wall))
                if (done and finished_wall is not None)
                else (now if done else None)
            )

        monitor = getattr(job, "monitor", None)
        stop_reason = str(getattr(monitor, "stop_reason", "") or "") if monitor is not None else ""
        proc = getattr(job, "proc", None)
        rc = getattr(proc, "returncode", None) if proc is not None else None
        if not done:
            status = RUNNING
        elif stop_reason:
            status = STOPPED
        elif rc == 0:
            status = DONE
        elif rc is None:
            status = STOPPED
        else:
            status = FAILED

        if not pause_eviction and status in (DONE, STOPPED, FAILED) and fin_m is not None and now - fin_m > DONE_VISIBLE_S:
            continue

        elapsed = max(0.0, (fin_m if fin_m is not None else now) - start_m)
        cmd_text = str(getattr(monitor, "description", "") if monitor is not None else getattr(job, "command", ""))
        summary = " ".join(cmd_text.split())[:80]
        if not done:
            act = f"監控中 · {summary}" if monitor is not None and summary else ("監控中" if monitor is not None else summary)
            desc = ""
        else:
            act = f"exit {rc}" if status == FAILED and rc is not None else stop_reason
            desc = summary
        out.append(AgentRow(
            id=jid,
            name=jid,
            title=jid,
            description=desc,
            model="",
            background=True,
            status=status,
            activity=act,
            since_wall=started_wall,
            elapsed_s=elapsed,
            prompt_tokens=0,
            completion_tokens=0,
            stoppable=not done,
            kind="shell",
            long_lived=True,
            finished_at=fin_m,
        ))
    return out


def has_blocking_non_daemon_threads() -> bool:
    """回報是否有存活中的非 daemon 執行緒（例如 penna-tty-input 或阻塞中的 asyncio.to_thread 工作執行緒）。"""
    main_t = threading.main_thread()
    return any(t is not main_t and t.is_alive() and not t.daemon for t in threading.enumerate())


async def _drain_default_executor(loop: asyncio.AbstractEventLoop, timeout_s: float = 0.1) -> None:
    """嘗試在極短時限內收掉閒置的 asyncio 預設執行緒池，區分閒置與真正阻塞中的工作執行緒。"""
    import asyncio
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        try:
            await loop.shutdown_default_executor(timeout=timeout_s)
        except TypeError:
            try:
                await asyncio.wait_for(loop.shutdown_default_executor(), timeout=timeout_s)
            except TimeoutError:
                pass
        except RuntimeError:
            pass


def _hard_exit(code: int) -> None:
    """繞過 Python atexit 對阻塞中非 daemon 執行緒的等待，確保強制退出在 1.5s 內完成。"""
    flush_stdio()
    os._exit(code)


def _fsync_session_wal(session: Any) -> None:
    """確保 append-only JSONL 會話 WAL 的作業系統緩衝區已刷入磁碟。"""
    if session is None or not getattr(session, "persist", False):
        return
    flush_pending = getattr(session, "flush_pending_disk", None)
    if callable(flush_pending):
        try:
            flush_pending()
        except OSError:
            pass
    path = getattr(session, "path", None)
    if path is None:
        return
    try:
        p = Path(path)
        if not p.is_file():
            return
        flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(p, flags)
        except OSError:
            fd = os.open(p, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


async def _call_aclose(services: Any, *, closer_timeout_s: float) -> None:
    import asyncio

    aclose = services.aclose
    try:
        params = inspect.signature(aclose).parameters
        accepts_kw = "closer_timeout_s" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        accepts_kw = False
    async with asyncio.timeout(closer_timeout_s):
        if accepts_kw:
            await aclose(closer_timeout_s=closer_timeout_s)
        else:
            await aclose()


class RequestInterrupter:
    """REPL 自己接管 SIGINT（serve），不借用 asyncio.run 為單次執行設計的處理方式（第二次 SIGINT 會取消所有 task）。"""

    def __init__(self) -> None:
        self.request: asyncio.Task | None = None
        self.quit_requested = False
        self.forced_exit = False
        self._restore = None

    def interrupt(self) -> bool:
        task = self.request
        if task is None or task.done():
            return False
        if task.cancelling() == 0:
            task.cancel()
        return True

    def serve(self, loop: asyncio.AbstractEventLoop, main_task: asyncio.Task, *,
              on_quit: Callable[[], None] | None = None) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        previous = signal.getsignal(signal.SIGINT)
        if previous is None or previous == signal.SIG_IGN:
            return
        active = True

        def on_loop() -> None:
            if not active:
                return
            if self.interrupt():
                return
            self.quit_requested = True
            self.forced_exit = True
            if on_quit is not None:
                on_quit()
            else:
                main_task.cancel()

        def handler(signum, frame) -> None:
            try:
                loop.call_soon_threadsafe(on_loop)
            except RuntimeError:   # 迴圈已關閉
                pass

        def restore() -> None:
            nonlocal active
            active = False
            signal.signal(signal.SIGINT, previous)

        signal.signal(signal.SIGINT, handler)
        self._restore = restore

    def release(self) -> None:
        restore, self._restore = self._restore, None
        if restore is not None:
            restore()


CYCLE_MODES = ("default", "acceptEdits", "auto", "plan")


def cycle_permission_mode(agent: Agent, *, console: Console | None = None) -> str:
    from ..runtime import events as ev
    from .commands import mode_changes

    current = agent.config.mode
    nxt = CYCLE_MODES[(CYCLE_MODES.index(current) + 1) % len(CYCLE_MODES)] if current in CYCLE_MODES else CYCLE_MODES[0]
    agent.reconfigure(mode=nxt, **mode_changes(current, nxt))
    agent.scope.session.record(ev.SettingChanged(scope="session", key="permission_mode", old=current, new=nxt,
                                                 source="shift_tab"))
    if nxt == "auto" and not bool(getattr(agent.config, "llm_judges_enabled", False)):
        warn = "auto 模式需在使用者設定啟用 llm_judges_enabled（/config set llm_judges_enabled true）；目前依 ADR 0005 維持 fail-closed"
        if console is not None:
            from .render import diagnostic_warning

            console.print(diagnostic_warning(warn, console=console), soft_wrap=True)
        return "權限模式：auto（llm_judges_enabled 未啟用，維持 fail-closed；Shift+Tab 切換）"
    return f"權限模式：{nxt}（Shift+Tab 切換）"


def make_permission_prompt(console: Console, renderer: Renderer, router: InputRouter,
                           lock: asyncio.Lock | None = None, *, interrupt_on_cancel: bool = True,
                           workdir: Path | None = None, defer_when_drafting: bool = False):
    import asyncio
    from rich.text import Text

    from ..runtime.loop import PermissionResult
    from .render import render_approval_preview

    choice_cls = _attr("Choice")
    lock = asyncio.Lock() if lock is None else lock

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        wait_slot = getattr(router, "wait_for_approval_slot", None)
        if wait_slot is not None:
            await wait_slot(defer_when_drafting=defer_when_drafting)
        async with lock:
            renderer.end_stream()
            render_approval_preview(console, req, workdir=workdir)
            can_always = bool(req.suggestion)
            suggestion = ", ".join("修改這個資料夾裡的檔案，penna 設定、.git、.env、AGENTS.md 除外" if s == "Edit(./**)" else s
                                   for s in req.suggestion) if can_always else ""
            if can_always:
                where = "會嘗試寫進 .penna/settings.local.json，之後都不再問" if req.persist else "本次對話有效"
                console.print(Text(f"  [a] 會一律允許：{suggestion}（{where}）", style="dim"), soft_wrap=True)
            choices = [
                choice_cls("y", "允許"),
                *([choice_cls("a", f"一律允許 ({suggestion})")] if can_always else []),
                choice_cls("n", "拒絕並輸入替代指示", "直接打字附上理由讓回合繼續；Esc 拒絕並中斷"),
            ]
            try:
                ans = (await router.ask_choice("  允許？", choices, default="y", allow_free_text=True)).strip()
            except EOFError:
                if interrupt_on_cancel and not router.eof and router.on_interrupt is not None:
                    router.on_interrupt()      # Esc / Ctrl-C：拒絕並停止這個回合；附理由的拒絕才讓回合繼續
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
            return PermissionResult(False, ans)         # 自由輸入的文字就是拒絕理由
    return can_use_tool


def make_background_permission_handler(can_use_tool):
    """將背景子代理的 ask 權限請求轉交給互動式權限確認介面（共用同一把 prompt_lock）。"""
    from ..runtime import events as ev
    from ..runtime.agent import BackgroundPermissionDecision, BackgroundPermissionRequest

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


def make_user_asker(renderer: Renderer, router: InputRouter, lock: asyncio.Lock):
    async def ask_user(q: ev.UserQuestion) -> list[ev.QuestionAnswer]:
        async with lock:
            renderer.end_stream()
            who = "penna" if q.agent == "lead" else q.agent
            return await router.ask_questions(q.questions, who=who)
    return ask_user


def warn_trace_failure(session: Session | None, console: Console) -> None:
    trace = getattr(session, "trace", None)
    failed = trace.take_failure() if trace is not None else ""
    if failed:
        from rich.text import Text

        from .render import safe

        console.print(Text(safe(console, f"注意：這次執行的 trace 寫不進去，事後追查會缺紀錄（{trace.root}）：{failed}"),
                           style="bold yellow"), soft_wrap=True)


NO_MODEL_HINT = "尚未設定主模型節點。請先輸入 /model 新增一個模型節點後再開始對話。"


def _emit_no_model_hint(renderer: Renderer | JsonOutput) -> None:
    from rich.text import Text

    console = getattr(renderer, "console", None)
    if console is not None:
        console.print(Text(NO_MODEL_HINT, style="yellow"), soft_wrap=True)
    elif callable(getattr(renderer, "emit_error", None)):
        renderer.emit_error(NO_MODEL_HINT)
    else:
        from ..runtime import events as ev

        renderer.handle(ev.Error(message=NO_MODEL_HINT))


async def run_once(prompt: str, agent: Agent, renderer: Renderer | JsonOutput, can_use_tool) -> ev.Done | None:
    from ..model.pool import NoModelConfiguredError
    from ..runtime import events as ev
    from ..runtime.loop import query

    if agent.lead_model is None and not agent.services.model_pool.is_configured:
        _emit_no_model_hint(renderer)
        return None
    done = None
    renderer.begin_request()
    gen = query(prompt, agent, can_use_tool=can_use_tool)
    try:
        async for e in gen:
            renderer.handle(e)
            if isinstance(e, ev.Done):
                done = e
    except NoModelConfiguredError:
        _emit_no_model_hint(renderer)
        return None
    finally:
        await gen.aclose()
        renderer.end_stream()
        renderer.end_request()
    return done


async def settle_other_nodes(agent: Agent) -> None:
    pool = agent.services.model_pool
    if len(pool.models) > 1:
        await pool.probe_non_lead(lead=agent.lead_model)


def _is_json_output(args: argparse.Namespace | None) -> bool:
    return (
        args is not None
        and getattr(args, "prompt", None) is not None
        and getattr(args, "output_format", "text") != "text"
    )


def _emit_cli_error(
    args: argparse.Namespace | None,
    console: Console | None,
    message: str,
    *,
    stop_reason: str = "error",
) -> None:
    if _is_json_output(args):
        from .render import JsonOutput

        JsonOutput(args.output_format == "stream-json", "").emit_error(message, stop_reason=stop_reason)
        if console is not None and console.stderr:
            from rich.text import Text

            console.print(Text(message, style="red"), soft_wrap=True)
        else:
            print(message, file=sys.stderr)
        return
    if console is not None:
        from rich.text import Text

        console.print(Text(message, style="red"), soft_wrap=True)
        return
    from rich.console import Console as RichConsole
    from rich.text import Text

    RichConsole(highlight=False, stderr=True).print(Text(message, style="red"), soft_wrap=True)


def _truncate_error_echo(message: str, args: argparse.Namespace | None) -> str:
    raw_eff = getattr(args, "effort", None) if args is not None else None
    if raw_eff is not None:
        cleaned = str(raw_eff).strip()
        if len(cleaned) > 80:
            short = truncate_flag_value(cleaned)
            for candidate in (cleaned, cleaned.lower()):
                if repr(candidate) in message:
                    message = message.replace(repr(candidate), repr(short))
                elif candidate in message:
                    message = message.replace(candidate, short)
    return message


def validate_base_url(raw: str) -> str:
    from urllib.parse import urlsplit

    from ..context.config import normalize_base_url

    cleaned = str(raw or "").strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")) or any(ch.isspace() for ch in cleaned):
        raise ValueError("無效的 base_url：不可為空或包含空白、換行或 NUL 字元")
    if "://" in cleaned:
        parts = urlsplit(cleaned)
        if parts.scheme.lower() not in ("http", "https"):
            raise ValueError(f"無效的 base_url {truncate_flag_value(cleaned)!r}：僅支援 http:// 或 https://")
    else:
        parts = urlsplit(f"http://{cleaned}")
    try:
        _ = parts.port
    except ValueError:
        raise ValueError(f"無效的 base_url {truncate_flag_value(cleaned)!r}：通訊埠或主機格式不正確") from None
    if not parts.hostname:
        raise ValueError(f"無效的 base_url {truncate_flag_value(cleaned)!r}：缺少有效的主機名稱")
    normalized = normalize_base_url(cleaned)
    norm_parts = urlsplit(normalized)
    if norm_parts.scheme.lower() not in ("http", "https") or not norm_parts.hostname:
        raise ValueError(f"無效的 base_url {truncate_flag_value(cleaned)!r}：僅支援 http:// 或 https://")
    return normalized


class _StartupBufferConsole:
    """Buffers Rich Console.print() calls during startup build so notices render below the welcome banner."""

    def __init__(self, console: Console) -> None:
        self._console = console
        self._buffer: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def print(self, *args: Any, **kwargs: Any) -> None:
        self._buffer.append((args, kwargs))

    def flush(self) -> None:
        pending, self._buffer = self._buffer, []
        for args, kwargs in pending:
            self._console.print(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._console, name)


def try_build(args: argparse.Namespace, console: Console) -> tuple[Agent, Config] | None:
    try:
        return build(args, console)
    except (FileNotFoundError, ValueError) as e:
        _emit_cli_error(args, console, _truncate_error_echo(str(e), args), stop_reason="invalid_input")
        return None


_FAST_CONFIG_SUBCOMMANDS = frozenset({"list", "get", "set", "reset"})


def _parse_fast_config(subcommand: str) -> tuple[str, str] | None:
    if not subcommand or not subcommand.startswith("/config "):
        return None
    sub, _, rest = subcommand[len("/config "):].strip().partition(" ")
    sub_l = sub.lower()
    return (sub_l, rest) if sub_l in _FAST_CONFIG_SUBCOMMANDS else None


def _parse_fast_plugin(subcommand: str) -> tuple[str, str] | None:
    if not subcommand:
        return None
    head, _, tail = subcommand.strip().partition(" ")
    if head.lower() not in ("/plugin", "/plugins"):
        return None
    sub, _, rest = tail.strip().partition(" ")
    return sub.lower(), rest


def _try_plugin_subcommand(args: argparse.Namespace, boot: BootstrapState, console: Console) -> int | None:
    parsed = _parse_fast_plugin(args.subcommand)
    if parsed is None:
        return None
    sub, rest = parsed
    from ..permission.trust import TrustStore
    from .commands import run_plugin_subcommand

    workdir = Path(args.workdir).expanduser().resolve() if args.workdir else Path.cwd()
    env_trust = os.environ.get("AGENT_TRUST", "").strip().lower() in ("1", "true", "yes", "on")
    trusted = bool(args.trust) or env_trust or TrustStore.load().is_trusted(workdir)
    boot.mark("agent_built")
    return run_plugin_subcommand(sub, rest, console, workdir=workdir, trusted=trusted)


class _ConfigOnlyAgent:
    """輕量代理物件：只給 penna config list/get/set/reset 子指令用，避免建構整個 Agent 與 ModelPool。"""

    def __init__(self, cfg: Config, mode: str) -> None:
        self.scope = SimpleNamespace(
            workdir=cfg.workdir,
            model=SimpleNamespace(name=cfg.model, provider="" if cfg.provider == "openai" else cfg.provider,
                                  base_url=cfg.base_url),
            session=SimpleNamespace(record=lambda _event: None, persist=False),
        )
        self.config = SimpleNamespace(mode=mode, language=cfg.language, max_turns=cfg.max_turns)
        self.services = SimpleNamespace(
            child_env=SimpleNamespace(register_credential=lambda _v: None),
            hooks=SimpleNamespace(prompt_hooks_enabled=False, prompt_runner=None),
            model_pool=SimpleNamespace(
                wire=lambda: None,
                set_base_sampling=lambda _s: None,
                set_window_setting=lambda _w: None,
                repetition_config=None,
                set_repetition_config=lambda _r: None,
            ),
        )

    def reconfigure(self, **kwargs: Any) -> None:
        for k, v in kwargs.items():
            if hasattr(self.config, k):
                setattr(self.config, k, v)


def _try_config_subcommand(args: argparse.Namespace, boot: BootstrapState, console: Console) -> int | None:
    parsed = _parse_fast_config(args.subcommand)
    if parsed is None:
        return None
    sub, rest = parsed
    try:
        cfg, _settings, mode, *_ = _load_config_and_settings(args, console, resolve_node=False, sync_user=False)
    except (FileNotFoundError, ValueError) as e:
        from rich.text import Text

        console.print(Text(str(e), style="red"))
        return 2
    boot.mark("agent_built")
    from .commands import App, run_config_subcommand

    app = App(console=console, agent=_ConfigOnlyAgent(cfg, mode), renderer=None, cfg=cfg)
    res = run_config_subcommand(sub, rest, app)
    return 1 if res is not None and res.error else 0


def run_init(args: argparse.Namespace, console: Console) -> int:
    """`penna --init` / `penna setup`: write the complete User file, put endpoint and model from the flags into it as
    Explicit Values, and put only the key into ~/.penna/.env (an existing .env is never touched)."""
    import json
    from rich.text import Text

    from ..context.config import init_user_env, mask_url_password, user_config_dir, user_dotenv_file
    from ..context.settings import save_local_node, save_setting
    from ..context.user_file import sync_user_file
    from ..utils.redact import redact

    for flag, value in (("--base-url", args.base_url), ("--model", args.model)):
        if value and (mask_url_password(value) != value or redact(value) != value):
            console.print(Text(f"{flag} 的值含密碼或金鑰，不能寫進 settings.json（金鑰只放 .env 或環境變數）", style="red"))
            return 1
    normalized_base_url = ""
    if getattr(args, "base_url", None) is not None:
        try:
            normalized_base_url = validate_base_url(str(args.base_url))
        except ValueError as e:
            console.print(Text(str(e), style="red"), soft_wrap=True)
            return 1
    try:
        folder = user_config_dir()
        env_path, env_created = init_user_env(args.api_key or "")
        report = sync_user_file(folder, user_dotenv_file())
        _print_errors(console, report.errors, "使用者設定檔")
        if report.errors:
            return 1
        settings_path = Path(report.path)
        given = {key: value for key, value in (("base_url", normalized_base_url),
                                               ("model", (args.model or "").strip())) if value}
        written = [key for key, value in given.items() if save_setting(key, value, "user", Path.cwd(), path=settings_path)]
        if failed := [key for key in given if key not in written]:
            console.print(Text(f"{'、'.join(failed)} 沒有寫進 {report.path}（檔案寫入失敗）", style="red"), soft_wrap=True)
            return 1
        existing_default: dict[str, Any] | None = None
        try:
            raw_settings = json.loads(settings_path.read_text(encoding="utf-8-sig"))
            nodes = raw_settings.get("models", {}).get("nodes", {}) if isinstance(raw_settings, dict) else {}
            if isinstance(nodes, dict) and isinstance(nodes.get("default"), dict):
                existing_default = dict(nodes["default"])
        except (OSError, ValueError):
            existing_default = None
        if "base_url" in given or ("model" in given and existing_default is not None):
            node_dict = dict(existing_default) if existing_default is not None else {"tier": "tier1"}
            node_dict.setdefault("tier", "tier1")
            if "base_url" in given:
                node_dict["base_url"] = given["base_url"]
            if "model" in given:
                node_dict["model"] = given["model"]
            if not save_local_node(settings_path, "default", node_dict):
                console.print(Text(f"default 模型節點沒有寫進 {report.path}（檔案寫入失敗）", style="red"), soft_wrap=True)
                return 1
    except (ValueError, RuntimeError, OSError) as e:
        console.print(Text(f"初始化失敗：{e}", style="red"), soft_wrap=True)
        return 1
    console.print(f"{'已建立' if report.created else '已更新' if report.changed else '已存在，沒有變動'}：{report.path}"
                  + ("（每個設定與常數都寫出內建預設值）" if report.created else ""), soft_wrap=True)
    console.print(f"{'已建立（只放金鑰）' if env_created else '已存在，未覆寫'}：{env_path}", soft_wrap=True)
    if args.api_key and not env_created:
        console.print(Text(f"{env_path} 已存在，--api-key 沒有寫入；請自己在裡面加上 OPENAI_API_KEY=…", style="yellow"), soft_wrap=True)
    if written:
        console.print("已寫入 " + "、".join(f"{key} = {given[key]}" for key in written) + "（你的選擇，升級時不會被預設值取代）", soft_wrap=True)
    console.print("用文字編輯器打開 settings.json 調整設定（端點位址用 model.base_url），金鑰放在 .env 的 OPENAI_API_KEY；"
                  "之後執行 penna。", soft_wrap=True)
    return 0


PRINT_STDIN_MAX_CHARS = 1_000_000


def compose_print_prompt(cli_prompt: str, stdin_text: str) -> str:
    """Combine `-p` prompt argument with piped stdin content for Unix pipe composability (ADR 0006)."""
    head = (cli_prompt or "").strip()
    piped = (stdin_text or "").strip()
    if head and piped:
        return f"{head}\n\n<stdin>\n{stdin_text.rstrip()}\n</stdin>"
    if piped:
        return piped
    return head


def _stdin_pipe_has_data(stream: Any, wait_s: float = 0.05) -> bool:
    """Return True if a non-TTY stdin stream has immediate data or is a regular file/in-memory stream.
    Returns False when stdin is an idle open pipe (e.g. parent subprocess.PIPE left open without EOF)."""
    import stat
    import time

    try:
        fd = stream.fileno()
        mode = os.fstat(fd).st_mode
    except (OSError, ValueError, AttributeError):
        return True  # StringIO or custom test stream: read normally
    if stat.S_ISREG(mode):
        return True
    if os.name == "nt":
        if not stat.S_ISFIFO(mode):
            return True
        try:
            import ctypes
            import msvcrt

            handle = msvcrt.get_osfhandle(fd)
            avail = ctypes.c_ulong(0)
            kernel32 = ctypes.windll.kernel32
            deadline = time.monotonic() + max(0.0, wait_s)
            while True:
                ok = kernel32.PeekNamedPipe(ctypes.c_void_p(handle), None, 0, None, ctypes.byref(avail), None)
                if avail.value > 0:
                    return True
                if not ok:
                    # ERROR_BROKEN_PIPE (109) means writer closed EOF with no unread bytes.
                    return kernel32.GetLastError() != 109
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.01)
        except (OSError, ValueError, AttributeError):
            return True
    try:
        import select

        ready, _, _ = select.select([fd], [], [], max(0.0, wait_s))
        return bool(ready)
    except (OSError, ValueError):
        return True


def _read_piped_stdin(max_chars: int = PRINT_STDIN_MAX_CHARS, *, has_cli_prompt: bool = False) -> str:
    stream = sys.stdin
    if stream is None:
        return ""
    try:
        if stream.isatty():
            return ""
        if has_cli_prompt and not _stdin_pipe_has_data(stream):
            return ""
        return stream.read(max_chars)
    except (OSError, ValueError):
        return ""


def _prepare_main(argv=None, *, boot: BootstrapState | None = None, args: argparse.Namespace | None = None,
                  decision: TrustDecision | None = None) -> int | tuple[argparse.Namespace, BootstrapState, Console]:
    from rich.console import Console

    boot = boot if boot is not None else BootstrapState.start()
    args = args if args is not None else parse_args(argv)
    setup_windows_console()
    print_mode = args.prompt is not None
    console = Console(highlight=False, stderr=print_mode)            # -p：stdout 只留答案（或 json），其餘一律走 stderr
    if (arg_err := validate_cli_args(args)) is not None:
        code, msg, stop_reason = arg_err
        _emit_cli_error(args, console, msg, stop_reason=stop_reason)
        return code
    if decision is None:
        boot.mark("args_parsed")
    try:
        from ..context.config import user_config_dir

        cfg_dir = user_config_dir()
        if cfg_dir.exists() and not cfg_dir.is_dir():
            raise FileExistsError(f"PENNA_HOME 必須是資料夾，不能是檔案：{cfg_dir}")
        if args.init:
            return run_init(args, console)
        if args.subcommand:
            plugin_rc = _try_plugin_subcommand(args, boot, console)
            if plugin_rc is not None:
                return plugin_rc
        target_workdir = Path(args.workdir or os.environ.get("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
        non_interactive = print_mode or not sys.stdin.isatty()
        boot.workdir = target_workdir
        if decision is None:
            decision = ensure_workspace_trust(target_workdir, Console(highlight=False, stderr=True) if non_interactive
                                              else console, explicit_trust=bool(args.trust),
                                              interactive=not non_interactive)
            boot.mark("trust_checked")
        args.restricted = decision.restricted
        if args.subcommand:
            fast_rc = _try_config_subcommand(args, boot, console)
            if fast_rc is not None:
                return fast_rc
    except (RuntimeError, OSError) as exc:
        _emit_cli_error(args, console, f"啟動失敗：{exc}", stop_reason="error")
        return 1
    return args, boot, console


async def amain(argv=None, *, boot: BootstrapState | None = None, args: argparse.Namespace | None = None,
                decision: TrustDecision | None = None) -> int:
    prepared = _prepare_main(argv, boot=boot, args=args, decision=decision)
    if isinstance(prepared, int):
        return prepared
    args, boot, console = prepared
    interactive = not args.prompt and not args.subcommand
    startup_buf = _StartupBufferConsole(console) if interactive else None
    try:
        built = try_build(args, startup_buf if startup_buf is not None else console)
    except (RuntimeError, OSError) as exc:
        if startup_buf is not None:
            startup_buf.flush()
        _emit_cli_error(args, console, f"啟動失敗：{exc}", stop_reason="error")
        return 1
    except BaseException:
        if startup_buf is not None:
            startup_buf.flush()
        raise
    if built is None:
        if startup_buf is not None:
            startup_buf.flush()
        return 2
    agent, cfg = built
    boot.mark("agent_built")
    if args.subcommand:
        from .commands import App, dispatch

        agent.scope.session.persist = False
        app = App(
            console=console,
            agent=agent,
            renderer=_attr("Renderer")(
                console,
                workdir=cfg.workdir,
                show_turn_telemetry=cfg.show_turn_telemetry,
                thinking_display=cfg.thinking_display,
            ),
            cfg=cfg,
        )
        try:
            return 1 if (await dispatch(args.subcommand, app)).error else 0
        finally:
            agent.discard_sidecar("shutdown")
            await agent.services.aclose()
    return await run_session(args, boot, console, agent, cfg, startup_notices=startup_buf)


async def run_session(args: argparse.Namespace, boot: BootstrapState, console: Console, agent: Agent, cfg: Config, *,
                      screen=None, startup_notices: _StartupBufferConsole | None = None) -> int:
    import asyncio
    from rich.console import Console
    from rich.text import Text

    from ..runtime.loop import install_hook_runners
    from .idle_wake import IdleWake
    from .render import diagnostic_warning
    from .views import background_summary_label, context_estimate, effective_window, single_slot_notice, window_warnings

    print_mode = args.prompt is not None
    json_out = print_mode and args.output_format != "text"
    def compaction_thresholds() -> tuple[int, int]:
        comp = agent.effective_compaction()
        return comp.clear_at, comp.summarize_at

    renderer = _attr("Renderer")(console, window=lambda: effective_window(agent, cfg),
                                 context_fn=lambda: context_estimate(agent),
                                 thresholds_fn=compaction_thresholds,
                                 ui_store=screen.ui.store if screen is not None else None,
                                 workdir=cfg.workdir,
                                 show_turn_telemetry=cfg.show_turn_telemetry,
                                 thinking_display=cfg.thinking_display)
    if print_mode and not json_out:
        renderer.answer_console = Console(highlight=False)       # 模型的回覆文字走 stdout；工具卡、狀態列留在 stderr
    if screen is not None:
        from .spinner import spinner_spec_from_config

        renderer.card_sink = screen.put_card
        renderer.on_status_stale = screen.invalidate_status
        screen.on_toggle_expand = renderer.toggle_all_cards
        screen.on_clear_transcript = renderer.reset_cards
        screen.set_spinner_spec(spinner_spec_from_config(cfg))
        renderer.agent_log_fn = agent.services.agent_registry.transcript
    interrupter = RequestInterrupter()
    router = None
    if screen is not None:
        from .commands import all_slash_commands

        router = _attr("InputRouter")(
            console, commands=all_slash_commands(agent.services.project), workdir=agent.scope.workdir,
            read_denied=lambda: agent.services.permissions.read_deny_filter(agent.check_scope()))
        router.attach_screen(screen)
        screen.is_idle = lambda: interrupter.request is None
        screen.mode_fn = lambda: agent.config.mode
        screen.on_rewind = lambda: router._deliver("/rewind") if interrupter.request is None else None
    trace = agent.scope.session.trace
    if trace is not None:
        boot.flush_to(trace)
        trace.sample_resources(active_children=agent.services.jobs.live_count(),
                               active_tasks=agent.services.background_tasks.live_count(), phase="startup")
    if json_out:   # session_start／session_end hook 的事件和請求本身的事件走同一個輸出
        from .render import JsonOutput

        out: Renderer | JsonOutput = JsonOutput(args.output_format == "stream-json", agent.scope.session.id)
    else:
        out = renderer
    exit_code = 0
    shutdown_mode = ShutdownMode.NORMAL
    in_shutdown = False
    main_cancel_sent = False
    normal_end_task: asyncio.Task | None = None
    main_task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    interactive_tty = screen is not None or sys.stdin.isatty()

    def _request_forced_exit(*, from_screen: bool = False) -> None:
        nonlocal shutdown_mode, exit_code, main_cancel_sent
        shutdown_mode = ShutdownMode.FORCED_CTRL_C
        exit_code = 130
        interrupter.quit_requested = True
        interrupter.forced_exit = True
        if in_shutdown:
            if normal_end_task is not None and not normal_end_task.done():
                normal_end_task.cancel()
            return
        if from_screen and router is not None and getattr(router, "_waiters", None):
            return
        if not main_cancel_sent and main_task is not None and not main_task.done():
            main_cancel_sent = True
            main_task.cancel()

    if screen is not None:
        screen.starting_up = True
        screen.on_force_exit = lambda: _request_forced_exit(from_screen=True)
    if main_task is not None:
        interrupter.serve(loop, main_task, on_quit=lambda: _request_forced_exit(from_screen=False))
    agent.services.set_background_event_sink(out.handle)
    app: Any = None
    consolidation_task: asyncio.Task[Any] | None = None
    unsub_ui_listeners: list[Callable[[], None]] = []
    try:
        if screen is not None and screen.forced_exit_requested:
            shutdown_mode = ShutdownMode.FORCED_CTRL_C
            exit_code = 130
            return 130
        lead = agent.lead_model
        if lead is not None:
            name, _, _ = await asyncio.gather(lead.resolve_name(), lead.probe_context_window(),
                                              settle_other_nodes(agent))
            if agent.scope.model is None:
                agent.scope.model = lead
        else:
            name = ""
        if print_mode:
            for note in window_warnings(agent):
                console.print(diagnostic_warning(note, console=console), soft_wrap=True)
            if (slot_note := single_slot_notice(agent)) is not None:
                console.print(Text(slot_note, style="dim"))

            install_hook_runners(agent)   # prompt 型 hook 在第一次 query 之前（session_start、/compact）就可能被叫到
            for ran in await agent.begin_session("resume" if agent.scope.session.messages else "startup"):
                out.handle(ran)
            from ..permission.trust import TrustStore

            explicitly_trusted = bool(getattr(args, "trust", False)) or TrustStore.load().is_trusted(cfg.workdir)
            allow_print_mem_write = (
                bool(getattr(args, "allow_memory_write", False))
                and explicitly_trusted
                and not cfg.restrict_project
            )
            agent.reconfigure(
                default_subagent_background=False,
                memory_extraction=False,
                memory_read_only=not allow_print_mem_write,
            )
            if agent.services.mcp is not None and agent.services.mcp.configs:
                await agent.services.mcp.start_all(agent.scope.tools)
            raw_cli_prompt = str(args.prompt or "")
            piped_stdin = _read_piped_stdin(has_cli_prompt=bool(raw_cli_prompt.strip()))
            prompt = compose_print_prompt(raw_cli_prompt, piped_stdin)
            if not prompt:
                msg = "-p 需要提供提示文字或從標準輸入管線傳入內容。"
                if json_out:
                    out.emit_error(msg, stop_reason="invalid_input")
                else:
                    console.print(Text(msg, style="red"))
                return 2
            expanded_skill = False
            if "/" in prompt:
                from .commands import expand_inline_skills, skill_command_prompt

                proj = agent.services.project
                if proj is not None and proj.is_stale():
                    agent.use_project(proj.reloaded())
                try:
                    replaced = (
                        skill_command_prompt(
                            prompt, agent.services.project, agent.scope.session,
                            tool_names=agent.scope.tools.names(),
                            notify=lambda msg: console.print(Text(msg, style="yellow"), soft_wrap=True))
                        if prompt.lstrip().startswith("/") else None
                    )
                    if not replaced:
                        replaced = expand_inline_skills(
                            prompt, agent.services.project, agent.scope.session,
                            tool_names=agent.scope.tools.names(),
                            notify=lambda msg: console.print(Text(msg, style="yellow"), soft_wrap=True))
                except OSError as e:
                    msg = f"無法讀取 skill：{e}"
                    if json_out:
                        out.emit_error(msg)
                    else:
                        console.print(Text(msg, style="red"))
                    return 1
                if replaced:
                    prompt = replaced
                    expanded_skill = True
            if not expanded_skill and (head := prompt.split(None, 1)[0] if prompt.strip() else "").startswith("/"):
                from .commands import ALIASES, HANDLERS

                if ALIASES.get(head.lower(), head.lower()) in HANDLERS:
                    msg = f"-p 不支援內建指令 {head}；請在互動模式使用，或把它寫成一般的問題。"
                    if json_out:
                        out.emit_error(msg, stop_reason="invalid_input")
                    else:
                        console.print(Text(msg, style="red"))
                    return 2
            if (args.cont or args.resume) and agent.scope.session.persist:
                from ..context.session import session_turn_lock

                with session_turn_lock(agent.scope.session.path):
                    agent.scope.session.reload_from_disk()
                    done = await run_once(prompt, agent, out, None)
            else:
                done = await run_once(prompt, agent, out, None)
            if running_jobs := [j for j in agent.services.jobs.jobs.values() if not j.done]:   # -p does not wait for them
                from ..runtime import events as ev

                out.handle(ev.Notice(text=f"{len(running_jobs)} background job(s) and monitor(s) were still running and are "
                                          "stopped now: " + ", ".join(f"{j.id} ({j.command[:60]})" for j in running_jobs)))
            if running_subs := [r for r in agent.services.background_tasks.list_records() if not r.done]:
                from ..runtime import events as ev

                for r in running_subs:
                    agent.services.background_tasks.kill(r.id)
                out.handle(ev.Notice(text=f"{len(running_subs)} detached background subagent(s) were still running in -p mode "
                                          "and were cancelled on exit: "
                                          + ", ".join(f"{r.id} ({r.agent_name or r.name})" for r in running_subs)))
            warn_trace_failure(agent.scope.session, console)
            return 0 if done and done.stop_reason == "end_turn" else 1

        startup_window_notes = list(window_warnings(agent))
        startup_slot_note = single_slot_notice(agent)
        install_hook_runners(agent)   # prompt 型 hook 在第一次 query 之前（session_start、/compact）就可能被叫到
        startup_hook_events = await agent.begin_session("resume" if agent.scope.session.messages else "startup")

        agent.reconfigure(
            memory_extraction=bool(cfg.auto_memory and cfg.memory_extraction and not cfg.restrict_project),
            memory_read_only=bool(cfg.restrict_project),
        )
        if cfg.auto_memory and cfg.memory_extraction and not cfg.restrict_project and agent.services.project is not None:
            proj_store = next((s for s in agent.services.project.memory_stores if s.scope == "project"), None)
            if proj_store is not None:
                consolidation_task = _schedule_startup_memory_consolidation(
                    proj_store,
                    agent.services.model_pool,
                    workspace_root=cfg.workdir,
                    session=agent.scope.session,
                )
        from ..runtime import events as ev
        from ..tools.shell import current_shell
        from .banner import print_welcome
        from .commands import App, all_slash_commands, dispatch, last_assistant_text, refresh_project
        import time

        from .activity_panel import ActivityItem, ActivityPanel, coerce_activity_item
        from .agent_panel import FooterHysteresis
        from .task_list import task_list_lines
        from .render import status_line, task_status_bits
        from .views import window_fact

        if router is None:
            router = _attr("InputRouter")(
                console, commands=all_slash_commands(agent.services.project), workdir=agent.scope.workdir,
                read_denied=lambda: agent.services.permissions.read_deny_filter(agent.check_scope()))
        router.start()
        router.on_interrupt = interrupter.interrupt
        router.on_cycle_mode = lambda: cycle_permission_mode(agent, console=console)
        prompt_lock = asyncio.Lock()
        router.prompt_lock = prompt_lock
        router.on_notice = renderer.note
        renderer.draw_status_elsewhere = router.take_status
        router.on_status_flush = renderer.print_status
        can_use_tool = make_permission_prompt(console, renderer, router, prompt_lock, workdir=cfg.workdir)
        bg_can_use_tool = make_permission_prompt(console, renderer, router, prompt_lock,
                                                 interrupt_on_cancel=False, workdir=cfg.workdir,
                                                 defer_when_drafting=True)
        agent.services.permission_queue.set_handler(make_background_permission_handler(bg_can_use_tool))
        agent.scope.ask_user = make_user_asker(renderer, router, prompt_lock)
        app = App(console=console, agent=agent, renderer=renderer, cfg=cfg, input_layer=router)
        agent.scope.steer = router.drain_steer
        agent.scope.steer_return = router.return_steers
        if screen is not None:
            screen.on_background_agent = agent.background_foreground_subagents
            screen.get_last_assistant_text = lambda: last_assistant_text(agent.scope.session.messages)
            screen.live_background_count = lambda: live_background_count(app.agent)

        attach_ui_callbacks: Callable[[], None] | None = None
        if interactive_tty:
            # Pre-warm frozen system prompt and initial task snapshot off the event loop so first status render never blocks UI.
            try:
                await asyncio.to_thread(app.agent.system_prompt)
            except OSError:
                pass
            if screen is not None:
                await asyncio.sleep(0)

            task_cache: list | None = None
            task_cache_dirty = False
            task_refresh_inflight = False
            task_refresh_needed = False
            ui_thread_id = threading.get_ident()
            if app.agent.services.tasks is not None:
                try:
                    task_cache = await asyncio.to_thread(app.agent.services.tasks.list)
                except (OSError, ValueError):
                    task_cache = []

            async def _refresh_tasks_bg() -> None:
                nonlocal task_cache, task_cache_dirty, task_refresh_inflight, task_refresh_needed
                store = app.agent.services.tasks
                try:
                    while task_refresh_needed and store is not None:
                        task_refresh_needed = False
                        try:
                            fresh = await asyncio.to_thread(store.list)
                        except (OSError, ValueError):
                            fresh = [] if task_cache is None else task_cache
                        task_cache = fresh
                        task_cache_dirty = False
                        if screen is not None:
                            screen.mark_dirty("tasks", "status")
                finally:
                    task_refresh_inflight = False

            def _schedule_task_refresh() -> None:
                nonlocal task_refresh_inflight, task_refresh_needed
                if app.agent.services.tasks is None:
                    return
                if threading.get_ident() != ui_thread_id:
                    try:
                        loop.call_soon_threadsafe(_schedule_task_refresh)
                    except RuntimeError:
                        pass
                    return
                task_refresh_needed = True
                if not task_refresh_inflight and not loop.is_closed():
                    task_refresh_inflight = True
                    loop.create_task(_refresh_tasks_bg())

            def _get_tasks() -> list | None:
                nonlocal task_cache
                if app.agent.services.tasks is None:
                    return None
                if task_cache is None:
                    try:
                        asyncio.get_running_loop()
                        _schedule_task_refresh()
                        return []
                    except RuntimeError:
                        try:
                            task_cache = app.agent.services.tasks.list()
                        except (OSError, ValueError):
                            task_cache = []
                elif task_cache_dirty:
                    try:
                        asyncio.get_running_loop()
                        _schedule_task_refresh()
                    except RuntimeError:
                        pass
                return task_cache

            def _invalidate_tasks() -> None:
                nonlocal task_cache, task_cache_dirty
                task_cache_dirty = True
                if loop.is_closed():
                    task_cache = None
                    return
                try:
                    asyncio.get_running_loop()
                    _schedule_task_refresh()
                except RuntimeError:
                    if threading.get_ident() != ui_thread_id:
                        _schedule_task_refresh()
                    else:
                        task_cache = None

            def _on_renderer_event(e: ev.Event) -> None:
                if isinstance(e, ev.TaskChanged):
                    _invalidate_tasks()

            renderer.on_event = _on_renderer_event

            dismissed_shells: set[str] = set()
            shell_mono_times: dict[str, tuple[float, float | None]] = {}
            footer_hysteresis = FooterHysteresis()

            def _unified_rows(now: float | None = None, *, pause_eviction: bool = False) -> list:
                ts = time.monotonic() if now is None else now
                registry = app.agent.services.agent_registry
                lead_m = app.agent.lead_model
                registry.attach_main(app.agent.scope.usage.root(), model=str(getattr(lead_m, "name", "") or ""))
                reg_rows = registry.snapshot(ts, pause_eviction=pause_eviction)
                sh_rows = project_shell_rows(
                    app.agent.services.jobs.jobs,
                    ts,
                    dismissed=dismissed_shells,
                    mono_times=shell_mono_times,
                    pause_eviction=pause_eviction,
                )
                return [*reg_rows, *sh_rows]

            def _activity_items(*, pause_eviction: bool = True) -> list[ActivityItem]:
                from ..runtime.agent_registry import MAIN

                rows = _unified_rows(pause_eviction=pause_eviction)
                raw_jobs = app.agent.services.jobs.jobs
                items: list[ActivityItem] = []
                for row in rows:
                    if row.name == MAIN or row.kind == MAIN:
                        continue
                    if row.kind == "shell":
                        job = raw_jobs.get(row.name)
                        monitor = getattr(job, "monitor", None) if job is not None else None
                        proc = getattr(job, "proc", None) if job is not None else None
                        is_mon = monitor is not None
                        attached = bool(monitor.attached) if monitor is not None else False
                        events_n = int(getattr(monitor, "events", 0) or 0) if monitor is not None else 0
                        stop_reason = str(getattr(monitor, "stop_reason", "") or "") if monitor is not None else ""
                        rc = getattr(proc, "returncode", None) if (job is not None and job.done and proc is not None) else None
                        desc = row.description or (str(getattr(job, "command", ""))[:80] if job is not None else "")
                        items.append(ActivityItem(
                            id=row.id,
                            kind="monitor" if is_mon else "shell",
                            title=row.title,
                            description=desc,
                            model="",
                            status=row.status,
                            activity=row.activity,
                            elapsed_s=row.elapsed_s,
                            stoppable=row.stoppable,
                            long_lived=True,
                            background=True,
                            attached_monitor=attached,
                            is_monitor=is_mon,
                            monitor_events=events_n,
                            exit_code=rc,
                            stop_reason=stop_reason,
                        ))
                    else:
                        items.append(coerce_activity_item(row))
                return items

            def _activity_digest() -> tuple[Any, ...]:
                from ..runtime.agent_registry import MAIN, QUEUED, RUNNING

                rows = _unified_rows()
                non_main = [r for r in rows if r.name != MAIN]
                running_agents = sum(1 for r in non_main if r.kind == "agent" and r.status == RUNNING)
                queued_agents = sum(1 for r in non_main if r.kind == "agent" and r.status == QUEUED)
                running_shells = app.agent.services.jobs.live_count()
                transient_tags = tuple(sorted({r.kind for r in non_main if not r.long_lived and r.status == RUNNING}))
                row_states = tuple((r.name, r.status, r.blocked_reason, r.activity) for r in non_main)
                return (running_agents, queued_agents, running_shells, transient_tags, row_states, footer_hysteresis.held_rows)

            def _build_footer(width: int, selected: str | None, pause_fade: bool) -> list[Text]:
                now = time.monotonic()
                rows = _unified_rows(now, pause_eviction=pause_fade)
                return footer_hysteresis.render(
                    rows,
                    width,
                    now=now,
                    selected=selected,
                    pause_fade=pause_fade,
                )

            def _footer_selectable(selected: str | None, pause_fade: bool) -> list:
                now = time.monotonic()
                rows = _unified_rows(now, pause_eviction=pause_fade)
                return footer_hysteresis.selectable_rows(
                    rows,
                    now,
                    selected=selected,
                    pause_fade=pause_fade,
                )

            def _reset_footer() -> None:
                footer_hysteresis.reset()

            def _build_status() -> Text | None:
                from ..runtime.agent_registry import ACTIVE_STATUSES, MAIN, RUNNING

                tasks = _get_tasks()
                bits = task_status_bits(console, tasks) if tasks is not None else [Text("閒置", style="#64748b")]
                comp = app.agent.effective_compaction()
                rows = _unified_rows()
                non_main = [r for r in rows if r.name != MAIN]
                running_agents = sum(1 for r in non_main if r.kind == "agent" and r.status == RUNNING)
                active_agents = sum(1 for r in non_main if r.kind == "agent" and r.status in ACTIVE_STATUSES)
                running_shells = app.agent.services.jobs.live_count()
                running_activities = sum(1 for r in non_main if not r.long_lived and r.status == RUNNING)
                transient_tags = sorted({r.kind for r in non_main if not r.long_lived and r.status == RUNNING})
                if bits and len(bits) == 1 and bits[0].plain in ("閒置", "idle"):
                    if interrupter.request is not None:
                        bits = [Text("處理中", style="cyan")]
                    elif active_agents > 0 or running_shells > 0:
                        bits = [Text("背景執行中", style="cyan")]
                return status_line(
                    console,
                    task_bits=bits,
                    usage=app.agent.scope.usage.snapshot(),
                    ctx_tokens=context_estimate(app.agent),
                    window=effective_window(app.agent, cfg),
                    clear_at=comp.clear_at,
                    summarize_at=comp.summarize_at,
                    mode=app.agent.config.mode,
                    background=background_summary_label(app.agent),
                    agents=running_agents,
                    shells=running_shells,
                    activities=running_activities,
                    panel_rows=len(non_main),
                    activity_tags=transient_tags,
                    keybind_hint="Ctrl+G 編輯" if screen is not None else None,
                    reserved_cells=screen.status_reserved_cells if screen is not None else 0,
                )

            def _stop_bg_row(name: str) -> tuple[bool, str]:
                job = app.agent.services.jobs.jobs.get(name)
                if job is not None:
                    if job.done:
                        return False, f"{name} 已經結束"
                    job.notify = False
                    job.tree.kill()
                    return True, f"已中止背景 Shell {name}"
                reg = app.agent.services.agent_registry
                if reg.cancel_activity(name):
                    return True, f"已停止 {name}"
                if reg.stop(name):
                    return True, f"已停止 {name}"
                return False, f"無法停止 {name}（可能已結束）"

            def _clear_bg_row(name: str) -> None:
                job = app.agent.services.jobs.jobs.get(name)
                if job is not None:
                    if job.done:
                        dismissed_shells.add(name)
                    return
                app.agent.services.agent_registry.clear(name)

            def _log_bg_row(name: str) -> list[str]:
                job = app.agent.services.jobs.jobs.get(name)
                if job is not None:
                    raw = job.output
                    if not raw:
                        return ["（尚無輸出內容）"]
                    truncated = len(raw) > 65_536
                    if truncated:
                        raw = raw[-65_536:]
                    lines = raw.replace("\r\n", "\n").replace("\r", "\n").splitlines()
                    if truncated:
                        return ["…（已略過較早輸出，僅顯示最後部分）", *lines]
                    return lines
                return app.agent.services.agent_registry.transcript(name)

            def _open_activity_viewer(
                initial_id: str | None = None,
                initial_subview: str = "list",
            ) -> ActivityPanel:
                subview = "detail" if initial_subview == "detail" else "list"
                pool = getattr(app.agent.services, "model_pool", None)
                slot_fn = getattr(pool, "slot_summary", None)
                return ActivityPanel(
                    fetch_items=lambda: _activity_items(pause_eviction=True),
                    fetch_log=_log_bg_row,
                    stop_item=_stop_bg_row,
                    clear_item=_clear_bg_row,
                    detach_monitor=app.agent.services.jobs.detach_monitor,
                    slot_summary_fn=slot_fn if callable(slot_fn) else None,
                    initial_id=initial_id,
                    initial_subview=subview,
                )

            tasks_all_done_since: float | None = None
            tasks_done_dismissed = False

            def _mark_tasks_turn_boundary() -> None:
                nonlocal tasks_done_dismissed
                if tasks_all_done_since is not None:
                    tasks_done_dismissed = True

            def _build_tasks(width: int) -> list[Text]:
                nonlocal tasks_all_done_since, tasks_done_dismissed
                from .task_list import TASK_DONE_GRACE_S, all_tasks_completed

                tasks = _get_tasks()
                if all_tasks_completed(tasks):
                    now_m = time.monotonic()
                    if tasks_all_done_since is None:
                        tasks_all_done_since = now_m
                    expired = now_m - tasks_all_done_since >= TASK_DONE_GRACE_S
                    if expired:
                        tasks_done_dismissed = True
                    return task_list_lines(tasks, width, hide_completed=(tasks_done_dismissed or expired))
                tasks_all_done_since = None
                tasks_done_dismissed = False
                return task_list_lines(tasks, width)

            def _footer_next_expiry() -> float | None:
                if screen is None:
                    return None
                now_m = time.monotonic()
                pause = screen._footer_pause_fade()
                return footer_hysteresis.next_expiry(
                    _unified_rows(now_m, pause_eviction=pause),
                    now_m,
                    selected=screen._footer_sel,
                    pause_fade=pause,
                )

            def _task_collapse_due() -> float | None:
                from .task_list import TASK_DONE_GRACE_S

                if tasks_all_done_since is not None and not tasks_done_dismissed:
                    return tasks_all_done_since + TASK_DONE_GRACE_S
                return None

            def _attach_ui_callbacks() -> None:
                if screen is None:
                    renderer.status_fn = _build_status
                else:
                    screen.status_fn = _build_status
                    screen.activity_digest_fn = _activity_digest
                    screen.footer_fn = _build_footer
                    screen.footer_selectable_fn = _footer_selectable
                    screen.footer_next_expiry_fn = _footer_next_expiry
                    screen.on_reset_footer = _reset_footer
                    screen.on_open_activity_viewer = _open_activity_viewer
                    screen.task_fn = _build_tasks
                    screen.task_collapse_due_fn = _task_collapse_due
                    unsub_ui_listeners.append(
                        app.agent.services.agent_registry.add_listener(lambda: screen.mark_dirty("footer", "status"))
                    )
                    unsub_ui_listeners.append(
                        app.agent.services.jobs.add_listener(lambda: screen.mark_dirty("footer", "status"))
                    )
                    if app.agent.services.tasks is not None:
                        unsub_ui_listeners.append(app.agent.services.tasks.add_listener(_invalidate_tasks))

            attach_ui_callbacks = _attach_ui_callbacks

        fact = window_fact(agent)
        pool = agent.services.model_pool
        active_lead = agent.lead_model
        with (screen.suspend_frames() if screen is not None else nullcontext()):
            if attach_ui_callbacks is not None:
                attach_ui_callbacks()
            print_welcome(console, version=__version__, model=name,
                          base_url=getattr(active_lead, "base_url", "") if active_lead is not None else "",
                          context_tokens=effective_window(agent, cfg) if pool.is_configured else 0,
                          context_source=fact.label if fact else "",
                          workdir=str(agent.scope.workdir), mode=agent.config.mode,
                          session_id=agent.scope.session.id, resumed_messages=len(agent.scope.session.messages),
                          shell=current_shell().label,
                          model_configured=pool.is_configured,
                          restricted=bool(cfg.restrict_project))
            plugin_packs = (
                agent.services.project.plugin_discovery.packs
                if agent.services.project.plugin_discovery is not None else ()
            )
            loaded = [f"{len(agent.services.project.instructions)} 個專案說明檔" if agent.services.project.instructions else "",
                      f"{len(agent.services.project.skills)} 個 Skill" if agent.services.project.skills else "",
                      f"{len(plugin_packs)} 個 Plugin Pack" if plugin_packs else "",
                      f"{agent.services.hooks.count()} 個 hook" if agent.services.hooks.count() else ""]
            if any(loaded):
                console.print(Text(f"· 已載入 {'、'.join(x for x in loaded if x)}（/context 查看）", style="dim"))
            if startup_notices is not None:
                startup_notices.flush()
            for note in startup_window_notes:
                console.print(diagnostic_warning(note, console=console), soft_wrap=True)
            if startup_slot_note is not None:
                console.print(Text(startup_slot_note, style="dim"))
            for ran in startup_hook_events:
                out.handle(ran)
            if screen is not None:
                screen.starting_up = False
                screen.mark_dirty("status", "footer", "tasks", "transcript")
        if screen is not None:
            screen.flush_now()
        if agent.services.mcp is not None and agent.services.mcp.configs:
            statuses = await agent.services.mcp.start_all(agent.scope.tools)
            ok_n = sum(1 for s in statuses if s.connected)
            tool_n = sum(s.tool_count for s in statuses if s.connected)
            if ok_n:
                console.print(Text(f"· 已連線 {ok_n} 個 MCP 伺服器（{tool_n} 個延遲工具，可用 /mcp 查看）", style="dim"))
            for s in statuses:
                if not s.connected and s.error != "disabled":
                    console.print(Text(f"· MCP 伺服器 {s.name} 連線失敗：{s.error}", style="yellow"))
        if router.fallback_notice:
            console.print(Text(f"· {router.fallback_notice}", style="dim"))

        def _task_was_interrupted(task: asyncio.Task) -> bool:
            if task.cancelled():
                return True
            if task.done() and task.exception() is None:
                res = task.result()
                return isinstance(getattr(res, "terminal", None), ev.TerminalInterrupted)
            return False

        def _handle_interrupt_dequeue() -> None:
            drain = getattr(router, "drain_pending_on_interrupt", None)
            drained = drain() if callable(drain) else []
            if not drained:
                return
            if screen is not None:
                screen.restore_draft_or_notice(drained)
            else:
                restore = getattr(router, "restore_draft_or_notice", None)
                if callable(restore):
                    restore(drained)

        async def run_interruptible(work) -> asyncio.Task:
            """跑 work（一次請求或一個斜線指令），讓 Esc、Ctrl-C、SIGINT 能取消它：回傳結束的 task，被取消時 task.cancelled()。"""
            task = asyncio.create_task(work)
            interrupter.request = task
            if screen is not None:
                screen.invalidate_status()
            try:
                async with router.steering():
                    await asyncio.wait({task})
                    if _task_was_interrupted(task):
                        mark = getattr(router, "mark_interrupted", None)
                        if callable(mark):
                            mark()
            except asyncio.CancelledError:
                task.cancel()
                if interrupter.forced_exit:
                    try:
                        async with asyncio.timeout(0.15):
                            await asyncio.gather(task, return_exceptions=True)
                    except TimeoutError:
                        pass
                else:
                    await asyncio.gather(task, return_exceptions=True)
                raise
            finally:
                interrupter.request = None
                if screen is not None:
                    screen.reset_cancel_state()
                    screen.invalidate_status()
            return task

        async def run_prompt(text: str) -> bool:
            if agent.lead_model is None and not agent.services.model_pool.is_configured:
                console.print(Text(NO_MODEL_HINT, style="yellow"), soft_wrap=True)
                return False
            if text.strip():
                agent.services.agent_registry.clear_failed_system_activities()
                if screen is not None:
                    screen.invalidate_status()
            async def _turn() -> ev.Done | None:
                await app.drain_background_tasks()
                return await run_once(text, agent, renderer, can_use_tool)

            task = await run_interruptible(_turn())
            interrupted = task.cancelled()
            if interrupted:
                console.print(Text("· 已中斷", style="dim"))
                _handle_interrupt_dequeue()
            else:
                done = task.result()
                if done is not None and isinstance(done.terminal, ev.TerminalInterrupted):
                    interrupted = True
                    _handle_interrupt_dequeue()
            warn_trace_failure(agent.scope.session, console)
            if refresh_project(app):
                console.print(Text("· 專案說明檔或 Skill 有變動，已重新載入", style="dim"))
            return interrupted

        async def run_command(text: str) -> tuple[bool, bool]:
            head = text.strip().split(None, 1)[0].lower() if text.strip() else ""

            async def _dispatch() -> Any:
                if head not in ("/clear", "/exit", "/quit", "/q"):
                    await app.drain_background_tasks()
                return await dispatch(text, app)

            task = await run_interruptible(_dispatch())
            if task.cancelled():
                renderer.end_stream()           # 被中斷的指令（/compact、/recap）可能留下串流到一半的行與活動列
                renderer.end_request()
                console.print(Text("· 已中斷", style="dim"))
                _handle_interrupt_dequeue()
                warn_trace_failure(agent.scope.session, console)
                return False, True
            res = task.result()
            warn_trace_failure(agent.scope.session, console)
            if res.exit:
                return True, False
            if res.run_prompt:
                return False, await run_prompt(res.run_prompt)
            return False, False

        async def run_shell_escape(text: str) -> bool:
            from .shell_escape import USER_SHELL_USAGE, run_user_shell

            cmd = text[1:].strip()
            if not cmd:
                console.print(Text(USER_SHELL_USAGE, style="dim"), soft_wrap=True)
                return False
            task = await run_interruptible(run_user_shell(cmd, app))
            interrupted = task.cancelled()
            if interrupted:
                renderer.end_stream()
                renderer.end_request()
                console.print(Text("· 已中斷", style="dim"))
                _handle_interrupt_dequeue()
            else:
                task.result()
            warn_trace_failure(agent.scope.session, console)
            return interrupted

        boot.mark("ready")
        if trace is not None:
            boot.flush_to(trace)
            trace.lifecycle("ready")
            trace.lifecycle("running", detail="repl")
        wake = IdleWake(
            has_notices=lambda: agent.services.jobs.has_notices(agent.scope.name)
            or agent.services.background_tasks.has_notices(agent.scope.task_owner),
            has_draft=router.has_draft,
            notify=lambda msg: console.print(Text(msg, style="dim")),
            is_blocked=(lambda: screen.panel is not None or screen.in_footer) if screen is not None else None,
        )
        while True:
            if interactive_tty:
                _invalidate_tasks()
                if screen is None:
                    renderer.print_status(inline=False)
            if not router.is_interactive_tty:
                console.print("\n[bold]>[/bold] ", end="")
            try:
                if screen is None and router.is_interactive_tty:   # the thread that reads this prompt cannot be cancelled
                    line: str | None = await router.next_prompt()
                else:
                    line = await wake.next_line(router.next_prompt)
            except EOFError:
                break
            woken = line is None     # notices for the lead arrived while idle: run a turn whose message is just them
            line = (line or "").strip()
            if not line and not woken:
                continue
            if interactive_tty and not woken:
                _mark_tasks_turn_boundary()
            if line.startswith("/"):
                should_exit, _ = await run_command(line)
                if should_exit:
                    break
                continue
            if line.startswith("!"):
                await run_shell_escape(line)
                continue
            if "/" in line and agent.services.project is not None:
                from .commands import expand_inline_skills

                expanded = expand_inline_skills(
                    line,
                    agent.services.project,
                    agent.scope.session,
                    tool_names=agent.scope.tools.names(),
                    notify=lambda msg: console.print(Text(msg, style="yellow"), soft_wrap=True),
                )
                if expanded:
                    line = expanded
            if await run_prompt(line):
                continue
            quitting = False
            take_next_held = getattr(router, "take_next_held", None)
            if callable(take_next_held):
                def _next_held() -> str | None:
                    return take_next_held()
            else:
                held_iter = iter(router.take_held())

                def _next_held() -> str | None:
                    return next(held_iter, None)
            while (held := _next_held()) is not None:
                if screen is None:
                    from ..utils.redact import redact
                    from .history import mask_command_secrets
                    shown_held = redact(held) if held.startswith("!") else mask_command_secrets(held)
                    console.print(Text(f"· 執行你剛才排的指令 {shown_held}", style="dim"))
                else:
                    router.show_consumed(held)
                if held.startswith("!"):
                    if await run_shell_escape(held):
                        break
                else:
                    should_exit, held_interrupted = await run_command(held)
                    if should_exit:
                        quitting = True
                        break
                    if held_interrupted:
                        break
            if quitting:
                break
    except asyncio.CancelledError:
        if not interrupter.quit_requested:
            raise
        if main_task is not None:
            main_task.uncancel()
        shutdown_mode = ShutdownMode.FORCED_CTRL_C
        exit_code = 130
    except Exception as exc:
        exit_code = 1
        if trace is not None:
            trace.record_error(exc, component="cli", operation="run_session", fatal=True)
        raise
    finally:
        in_shutdown = True
        if startup_notices is not None:
            startup_notices.flush()
        if screen is not None:
            screen.starting_up = False
        if shutdown_mode is ShutdownMode.NORMAL and not print_mode:
            if screen is not None:
                screen.begin_shutdown(SHUTDOWN_NOTICE)
            elif interactive_tty:
                console.print(Text(f"· {SHUTDOWN_NOTICE}", style="dim"))
        if shutdown_mode is ShutdownMode.NORMAL:
            async def _run_end_session() -> None:
                try:
                    async with asyncio.timeout(NORMAL_END_SESSION_TIMEOUT_S):
                        if app is not None:
                            await app.drain_background_tasks()
                        for ran in await agent.end_session("exit"):
                            out.handle(ran)
                except TimeoutError:
                    pass
                except Exception as exc:
                    if trace is not None:
                        trace.record_error(exc, component="cli", operation="end_session", fatal=False)

            normal_end_task = asyncio.create_task(_run_end_session())
            try:
                await normal_end_task
            except asyncio.CancelledError:
                shutdown_mode = ShutdownMode.FORCED_CTRL_C
                exit_code = 130
                if not normal_end_task.done():
                    normal_end_task.cancel()
                try:
                    async with asyncio.timeout(0.1):
                        await asyncio.gather(normal_end_task, return_exceptions=True)
                except TimeoutError:
                    pass
            finally:
                normal_end_task = None
        try:
            forced = shutdown_mode is ShutdownMode.FORCED_CTRL_C
            if trace is not None:
                trace.lifecycle("shutdown_start")
                trace.sample_resources(active_children=agent.services.jobs.live_count(),
                                       active_tasks=agent.services.background_tasks.live_count(), phase="shutdown")
            if forced or not print_mode:
                running_subs = [r for r in agent.services.background_tasks.list_records() if not r.done]
                running_jobs = [j for j in agent.services.jobs.jobs.values() if not j.done]
                stopped_labels: list[str] = []
                for r in running_subs:
                    agent.services.background_tasks.kill(r.id)
                    stopped_labels.append(f"{r.id} ({r.agent_name or r.name})")
                for j in running_jobs:
                    j.notify = False
                    j.tree.kill()
                    stopped_labels.append(f"{j.id} ({j.command[:40]})")
                if stopped_labels and not print_mode:
                    console.print(
                        Text(f"· 已中止 {len(stopped_labels)} 個背景工作：{'、'.join(stopped_labels)}", style="dim"),
                        soft_wrap=True,
                    )
            interrupter.release()
            agent.services.permission_queue.set_handler(None)
            agent.services.set_background_event_sink(None)
            _close_router(router)
            agent.discard_sidecar("shutdown")   # 還在背景跑的摘要請求隨程式結束取消
            if app is not None:
                for bg_task in list(getattr(app, "_bg_tasks", ())):
                    if not bg_task.done():
                        bg_task.cancel()
            if consolidation_task is not None and not consolidation_task.done():
                consolidation_task.cancel()
            closer_timeout = FORCED_ACLOSE_TIMEOUT_S if forced else NORMAL_ACLOSE_TIMEOUT_S
            try:
                await _call_aclose(agent.services, closer_timeout_s=closer_timeout)
            except TimeoutError:
                if trace is not None:
                    trace.record_error(TimeoutError("aclose timeout"), component="cli", operation="aclose", fatal=False)
            except Exception as exc:
                if not forced:
                    raise
                if trace is not None:
                    trace.record_error(exc, component="cli", operation="aclose", fatal=False)
            _fsync_session_wal(agent.scope.session)
            if trace is not None:
                trace.lifecycle("shutdown_complete", status="error" if exit_code else "ok", exit_code=exit_code)
                trace.close()
        finally:
            for unsub in unsub_ui_listeners:
                try:
                    unsub()
                except Exception:  # noqa: BLE001
                    pass
            if screen is not None:
                if shutdown_mode is ShutdownMode.FORCED_CTRL_C:
                    screen.restore_terminal_now(replay=True)
                screen.close()
            if shutdown_mode is ShutdownMode.FORCED_CTRL_C and screen is None:
                restore_windows_console()
                flush_stdio()
                await _drain_default_executor(loop, timeout_s=0.1)
                if has_blocking_non_daemon_threads():
                    _hard_exit(130)
    return exit_code


def _close_router(router) -> None:
    """關掉 InputRouter；它沒有 close() 時，至少收掉讀終端機用的執行緒池，免得 /exit 等它。"""
    if router is None:
        return
    close = getattr(router, "close", None)
    if callable(close):
        close()
        return
    executor = getattr(router, "_tty_executor", None)
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


def main(argv=None, *, boot: BootstrapState | None = None, args: argparse.Namespace | None = None,
         decision: TrustDecision | None = None) -> None:
    parsed: argparse.Namespace | None = args
    try:
        parsed = args if args is not None else parse_args(argv)
        if parsed.init or _parse_fast_config(parsed.subcommand) is not None or _parse_fast_plugin(parsed.subcommand) is not None:
            result = _prepare_main(argv, boot=boot, args=parsed, decision=decision)
            if isinstance(result, int):
                sys.exit(result)
        import asyncio

        rc = asyncio.run(amain(argv, boot=boot, args=parsed, decision=decision))
        if rc == 130 and has_blocking_non_daemon_threads():
            restore_windows_console()
            _hard_exit(130)
        sys.exit(rc)
    except KeyboardInterrupt:
        restore_windows_console()
        if has_blocking_non_daemon_threads():
            _hard_exit(130)
        sys.exit(130)
    except (RuntimeError, OSError) as exc:
        restore_windows_console()
        _emit_cli_error(parsed, None, f"啟動失敗：{exc}", stop_reason="error")
        sys.exit(1)
    finally:
        restore_windows_console()
