from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import threading
from pathlib import Path

from rich.console import Console
from rich.text import Text

from .. import __version__
from .args import parse_args
from .bootstrap import BootstrapState
from ..runtime import events as ev
from ..cli.banner import print_welcome
from ..cli.commands import (COMMANDS, App, dispatch, refresh_project, repetition_config,
                            skill_command_prompt)
from ..cli.views import context_estimate, effective_window, window_fact, window_warnings
from ..context.project import ProjectContext
from ..cli.input_layer import Choice, InputRouter
from .term import setup_windows_console
from .trust_gate import ensure_workspace_trust
from ..task.store import TaskStore
from ..task.worktree import WorktreeManager
from ..tools.browser import BrowserSession, PlaywrightBackend
from ..context.config import (CONFIG_SPECS, PROFILE_NAMES, PROFILE_REGISTRY, ChildEnv, Config, apply_config_overrides,
                              apply_model_profile, compaction_for, env_explicit_profile_fields,
                              init_user_env, load_env, normalize_base_url, profile_guards, traces_root)
from ..runtime.agent import Agent, RunConfig, RuntimeServices
from ..runtime.hooks import HookDispatcher
from ..runtime.loop import PermissionResult, query
from ..model.providers import make_model
from ..permission.engine import PermissionEngine
from ..permission.modes import normalize_mode
from ..permission.trust import TrustDecision, TrustStore, without_project_dotenv
from ..cli.render import JsonOutput, Renderer, fmt_args, safe, status_line, task_status_bits
from ..context.session import Session
from ..context.settings import load_settings, local_settings_path
from ..tools import default_tools
from ..tools.shell import current_shell

def _print_errors(console: Console, errors, label: str = "設定檔讀取失敗") -> None:
    for err in errors:
        console.print(Text(f"{label}：{err}", style="red"))


def build(args: argparse.Namespace, console: Console) -> tuple[Agent, Config]:
    restricted = bool(getattr(args, "restricted", False))
    child_env = ChildEnv()
    if restricted:
        with without_project_dotenv():
            loaded = load_env()
    else:
        loaded = load_env()
    child_env.dotenv_names |= loaded.names | set(getattr(args, "dotenv_names", ()))
    project_env_names = loaded.project_dotenv_names | frozenset(getattr(args, "dotenv_project_names", ()))
    cfg = Config.from_env()
    if args.workdir:
        cfg.workdir = Path(args.workdir).expanduser().resolve()
    settings = load_settings(cfg.workdir, restrict_project=restricted)
    if env_profile := os.environ.get("AGENT_PROFILE", "").strip():
        if env_profile.lower() not in PROFILE_NAMES:
            console.print(Text(f"AGENT_PROFILE={env_profile} 不是 {'、'.join(PROFILE_NAMES)} 之一，改用 coding",
                               style="yellow"))
    _print_errors(console, settings.errors)
    above_env: set[str] = set()
    if settings.model.base_url:
        cfg.base_url = settings.model.base_url
        above_env.add("base_url")
    if settings.model.api_key:
        cfg.api_key = settings.model.api_key
        above_env.add("api_key")
    if settings.model.model:
        cfg.model = settings.model.model
        above_env.add("model")
    if settings.model.context_tokens > 0:
        cfg.context_tokens = settings.model.context_tokens
    if settings.model.provider:
        cfg.provider = settings.model.provider
    _print_errors(console, apply_config_overrides(cfg, settings.config))
    above_env |= {k for k in ("base_url", "model", "api_key") if k in settings.config}
    cfg.provider_from_settings = bool(settings.model.provider or settings.config.get("provider"))
    cfg.base_url = normalize_base_url(args.base_url) if args.base_url else cfg.base_url
    cfg.model = args.model or cfg.model
    cfg.api_key = args.api_key or cfg.api_key
    if getattr(args, "effort", None) is not None:
        cfg.effort = CONFIG_SPECS["effort"].coerce(args.effort)
    above_env |= {k for k, flag in (("base_url", args.base_url), ("model", args.model), ("api_key", args.api_key)) if flag}
    cfg.endpoint_fields_above_env = frozenset(above_env)
    cfg.base_url_from_flag = bool(args.base_url)
    from ..model.dialect import parse_engine
    from ..model.pool import ModelPool, default_node_config, resolve_api_key

    try:
        cfg.engine = parse_engine(cfg.engine)
    except ValueError as e:
        console.print(Text(f"AGENT_ENGINE：{e}；改用 auto", style="red"))
        cfg.engine = "auto"
    node_errors: list[str] = []
    node_warnings: list[str] = []
    default_node = default_node_config(settings, cfg, node_errors, node_warnings)
    cfg.base_url, cfg.model, cfg.engine = default_node.base_url, default_node.model, default_node.engine
    cfg.provider = default_node.provider
    cfg.api_key = resolve_api_key(default_node)[0]
    explicit = env_explicit_profile_fields() | (set(PROFILE_REGISTRY) & set(settings.config))
    apply_model_profile(cfg, os.environ.get("AGENT_MODEL_PROFILE", ""), explicit)

    mode = normalize_mode(args.mode or settings.default_mode or cfg.mode)
    perms = PermissionEngine.from_strings(settings.allow, settings.ask, settings.deny, settings.rule_sources)
    perms.local_settings = local_settings_path(cfg.workdir)
    from ..model.classifier import PermissionClassifier

    cfg.context_explicit = (cfg.context_explicit or settings.model.context_tokens > 0
                            or "context_tokens" in settings.config)

    pool = ModelPool.from_settings(settings, cfg, default_node=default_node, repetition_config=repetition_config(cfg),
                                   inline_tool_calls=cfg.inline_tool_calls, child_env=child_env)
    _print_errors(console, [*node_errors, *pool.errors])
    for warning in dict.fromkeys([*node_warnings, *pool.warnings]):
        console.print(Text(warning, style="yellow"))
    lead_model = pool.for_role("lead")
    if cfg.classifier_model and cfg.classifier_model != cfg.model:
        default_model = pool.for_node("default")
        classifier_model = make_model(cfg.provider, base_url=cfg.base_url, api_key=cfg.api_key,
                                      model=cfg.classifier_model,
                                      temperature=0.0, max_concurrency=default_model.concurrency_setting,
                                      engine=default_model.engine, repetition_config=repetition_config(cfg),
                                      inline_tool_calls=cfg.inline_tool_calls)
        pool.attach(classifier_model)
    else:
        classifier_model = pool.for_role("classifier")
    perms.classifier = PermissionClassifier(classifier_model, timeout=cfg.classifier_timeout, pool=pool)
    perms.classifier_fail_limit = cfg.classifier_fail_limit
    perms.classifier_retry_after = cfg.classifier_retry_after
    from ..permission.checkpoint import CheckpointManager
    from ..tools.mcp import MCPManager
    trace_root = traces_root(cfg.workdir, cfg.trace_dir)
    if args.resume:
        session = Session.load(cfg.workdir, args.resume, trace_root)
    elif args.cont:
        session = Session.latest(cfg.workdir, trace_root)
    else:
        session = Session.create(cfg.workdir, traces_root=trace_root)
    run_config = RunConfig(mode=mode, max_turns=cfg.max_turns, compaction=compaction_for(cfg), language=cfg.language,
                           profile=cfg.profile, guards=profile_guards(cfg), memory_select=cfg.memory_select,
                           token_budget=cfg.max_query_tokens or "auto")
    services = RuntimeServices(permissions=perms, hooks=HookDispatcher(cfg.workdir, child_env=child_env),
                               model_pool=pool, checkpoints=CheckpointManager(cfg.workdir),
                               mcp=MCPManager(settings.mcp_servers, workdir=cfg.workdir, child_env=child_env),
                               child_env=child_env)
    agent = Agent.create(cfg.workdir, lead_model, session, config=run_config, services=services,
                         tools=default_tools(edit_reindent=cfg.edit_reindent))
    from ..context.memory import is_auto_memory_enabled, resolve_layout

    layout = resolve_layout(cfg.workdir, enabled=is_auto_memory_enabled(cfg), team=cfg.team_memory,
                            trusted_dir=settings.auto_memory_directory,
                            project_env_names=project_env_names)
    agent.use_project(ProjectContext.load(cfg.workdir, max_instruction_chars=cfg.instruction_max_chars,
                                          skill_paths=settings.skill_paths, memory_layout=layout))
    for err in agent.services.project.errors:
        console.print(Text(f"Skill 讀取問題：{err}", style="yellow"))
    if loaded.ignored_names:
        console.print(Text(f"· 專案 .env 裡的 {'、'.join(sorted(loaded.ignored_names))} 已忽略（控制程式行為的名稱只信任你自己的環境）",
                           style="yellow"), soft_wrap=True)
    from ..context.config import legacy_dirs
    for old_dir in legacy_dirs(cfg.workdir):
        console.print(Text(f"· {old_dir} 是改名前的資料夾，penna 已不再讀它；要沿用裡面的設定請自己搬到 .penna",
                           style="yellow"), soft_wrap=True)
    for line in session.recovery.notices():
        console.print(Text(line, style="yellow"), soft_wrap=True)
    office = cfg.profile == "office"
    if not office:
        agent.use_tasks(TaskStore.for_workdir(cfg.workdir, cfg.task_list), cfg.task_reminder_turns)
    if perms.classifier is not None:
        perms.classifier.on_usage = lambda p, c: agent.scope.usage.root().child("classifier").call(p, c)
    agent.enable_subagents(cfg.subagent_max_turns)
    if cfg.worktrees and not office:
        agent.use_worktrees(WorktreeManager(cfg.workdir))
    if cfg.browser:
        agent.use_browser(BrowserSession(PlaywrightBackend(headless=cfg.browser_headless)))
    agent.services.hooks.load_settings(settings.hooks)
    from ..runtime.checks import edit_check_hook, edit_check_timeout, parse_checks

    checks, check_errors = parse_checks(settings.post_edit_checks)
    if checks:
        agent.services.hooks.add("after_edit", edit_check_hook(checks, cfg.workdir, child_env),
                                 timeout=edit_check_timeout(checks))
    _print_errors(console, [*agent.services.hooks.errors, *check_errors], "hook 設定錯誤")
    return agent, cfg


class RequestInterrupter:
    """REPL 自己接管 SIGINT（serve），不借用 asyncio.run 為單次執行設計的處理方式（第二次 SIGINT 會取消所有 task）。"""

    def __init__(self) -> None:
        self.request: asyncio.Task | None = None
        self.quit_requested = False
        self._restore = None

    def interrupt(self) -> bool:
        task = self.request
        if task is None or task.done():
            return False
        if task.cancelling() == 0:
            task.cancel()
        return True

    def serve(self, loop: asyncio.AbstractEventLoop, main_task: asyncio.Task) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        previous = signal.getsignal(signal.SIGINT)
        if previous is None or previous == signal.SIG_IGN:
            return
        active = True

        def on_loop() -> None:
            if active and not self.interrupt():
                self.quit_requested = True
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


CYCLE_MODES = ("default", "acceptEdits", "plan")


def cycle_permission_mode(agent: Agent) -> str:
    current = agent.config.mode
    nxt = CYCLE_MODES[(CYCLE_MODES.index(current) + 1) % len(CYCLE_MODES)] if current in CYCLE_MODES else CYCLE_MODES[0]
    agent.reconfigure(mode=nxt)
    agent.scope.session.record(ev.SettingChanged(scope="session", key="permission_mode", old=current, new=nxt,
                                                 source="shift_tab"))
    return f"權限模式：{nxt}（Shift+Tab 切換）"


def make_permission_prompt(console: Console, renderer: Renderer, router: InputRouter,
                           lock: asyncio.Lock | None = None):
    lock = asyncio.Lock() if lock is None else lock

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        async with lock:
            renderer.end_stream()
            who = "" if req.agent == "lead" else f"[{req.agent}] "
            console.print(Text(f"  {who}{req.tool}({fmt_args(req.args)})", style="yellow"), soft_wrap=True)
            can_always = bool(req.suggestion)
            suggestion = ", ".join("修改這個資料夾裡的檔案，penna 設定、.git、.env、AGENTS.md 除外" if s == "Edit(./**)" else s
                                   for s in req.suggestion) if can_always else ""
            if can_always:
                where = "會嘗試寫進 .penna/settings.local.json，之後都不再問" if req.persist else "本次對話有效"
                console.print(Text(f"  [a] 會一律允許：{suggestion}（{where}）", style="dim"), soft_wrap=True)
            choices = [Choice("n", "拒絕", "Tab 附上理由，回合繼續；Esc 拒絕並中斷"), Choice("y", "允許")]
            if can_always:
                choices.append(Choice("a", f"一律允許 ({suggestion})"))
            try:
                ans = (await router.ask_choice("  允許？", choices, default="n", allow_free_text=True)).strip()
            except EOFError:
                if not router.eof and router.on_interrupt is not None:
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
        console.print(Text(safe(console, f"注意：這次執行的 trace 寫不進去，事後追查會缺紀錄（{trace.root}）：{failed}"),
                           style="bold yellow"), soft_wrap=True)


async def run_once(prompt: str, agent: Agent, renderer: Renderer | JsonOutput, can_use_tool) -> ev.Done | None:
    done = None
    renderer.begin_request()
    gen = query(prompt, agent, can_use_tool=can_use_tool)
    try:
        async for e in gen:
            renderer.handle(e)
            if isinstance(e, ev.Done):
                done = e
    finally:
        await gen.aclose()
        renderer.end_stream()
        renderer.end_request()
    return done


async def settle_other_nodes(agent: Agent) -> None:
    pool = agent.services.model_pool
    if len(pool.models) > 1:
        await pool.probe_non_lead(lead=agent.scope.model)


def try_build(args: argparse.Namespace, console: Console) -> tuple[Agent, Config] | None:
    try:
        return build(args, console)
    except (FileNotFoundError, ValueError) as e:
        console.print(Text(str(e), style="red"))
        return None


async def amain(argv=None, *, boot: BootstrapState | None = None, args: argparse.Namespace | None = None,
                decision: TrustDecision | None = None) -> int:
    boot = boot if boot is not None else BootstrapState.start()
    args = args if args is not None else parse_args(argv)
    setup_windows_console()
    if args.web and args.prompt:
        raise SystemExit("penna web 不能和 -p 一起用")
    json_out = bool(args.prompt) and args.output_format != "text"
    console = Console(highlight=False, stderr=json_out)
    if decision is None:
        boot.mark("args_parsed")
    if args.init:
        path, created = init_user_env()
        console.print(f"{'已建立' if created else '已存在，未覆寫'}：{path}")
        console.print("用文字編輯器打開它，填好 OPENAI_BASE_URL（和需要的話 OPENAI_API_KEY）後執行 penna。")
        return 0
    target_workdir = Path(args.workdir or os.environ.get("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
    non_interactive = bool(args.prompt or args.web) or not sys.stdin.isatty()
    boot.workdir = target_workdir
    if decision is None:
        decision = ensure_workspace_trust(target_workdir, Console(highlight=False, stderr=True) if non_interactive
                                          else console, explicit_trust=bool(args.trust),
                                          interactive=not non_interactive)
        boot.mark("trust_checked")
    args.restricted = decision.restricted
    if args.shortcut:
        if not args.web:
            raise SystemExit("--shortcut 要和 penna web 一起用：penna web --shortcut")
        from .shortcut import ShortcutError, create_shortcut
        try:
            path = create_shortcut(target_workdir)
        except ShortcutError as e:
            console.print(Text(str(e), style="red"))
            return 1
        console.print(f"已在桌面建立捷徑：{path}")
        if decision.granted:
            if TrustStore.load().trust(target_workdir):
                console.print("已記住信任這個資料夾，從捷徑開啟時不會再詢問。")
            else:
                console.print(Text("無法寫入信任清單，從捷徑開啟時可能要再信任一次。", style="yellow"))
        elif decision.restricted:
            console.print(Text("這個資料夾含有未信任的設定（見上方說明），沒有記住信任，從捷徑開啟時仍是受限模式。"
                               "要信任它，請加上 --trust 再建立一次捷徑。", style="yellow"))
        console.print("點兩下就會開啟瀏覽器，處理這個資料夾裡的檔案。關掉黑色視窗就會結束 penna。")
        return 0
    built = try_build(args, console)
    if built is None:
        return 2
    agent, cfg = built
    boot.mark("agent_built")
    if args.subcommand:
        agent.scope.session.persist = False
        app = App(console=console, agent=agent, renderer=Renderer(console), cfg=cfg)
        return 1 if (await dispatch(args.subcommand, app)).error else 0
    return await run_session(args, boot, console, agent, cfg)


async def run_session(args: argparse.Namespace, boot: BootstrapState, console: Console, agent: Agent, cfg: Config, *,
                      screen=None) -> int:
    json_out = bool(args.prompt) and args.output_format != "text"
    def compaction_thresholds() -> tuple[int, int]:
        comp = agent.effective_compaction()
        return comp.clear_at, comp.summarize_at

    renderer = Renderer(console, window=lambda: effective_window(agent, cfg),
                        context_fn=lambda: context_estimate(agent),
                        thresholds_fn=compaction_thresholds,
                        ui_store=screen.ui.store if screen is not None else None)
    if screen is not None:
        renderer.card_sink = screen.put_card
        screen.on_toggle_expand = renderer.toggle_all_cards
    interrupter = RequestInterrupter()
    router = InputRouter(console, commands=[(c.name, c.desc) for c in COMMANDS], workdir=agent.scope.workdir,
                         read_denied=lambda: agent.services.permissions.read_deny_filter(agent.check_scope()),
                         history_size=cfg.history_size)
    if screen is not None:
        router.attach_screen(screen)
        screen.is_idle = lambda: interrupter.request is None
        screen.mode_fn = lambda: agent.config.mode
    try:
        name, _, _ = await asyncio.gather(agent.scope.model.resolve_name(), agent.scope.model.probe_context_window(),
                                          settle_other_nodes(agent))
        for note in window_warnings(agent):
            console.print(Text(note, style="yellow"))

        if args.web:
            if agent.services.mcp is not None and agent.services.mcp.configs:
                await agent.services.mcp.start_all(agent.scope.tools)
            from .web import serve
            return await serve(agent, console, port=args.port, open_browser=not args.no_browser)
        if args.prompt:
            if agent.services.mcp is not None and agent.services.mcp.configs:
                await agent.services.mcp.start_all(agent.scope.tools)
            try:
                prompt = skill_command_prompt(args.prompt, agent.services.project, agent.scope.session) or args.prompt
            except OSError as e:
                console.print(Text(f"無法讀取 skill：{e}", style="red"))
                return 1
            out = JsonOutput(args.output_format == "stream-json", agent.scope.session.id) if json_out else renderer
            done = await run_once(prompt, agent, out, None)
            warn_trace_failure(agent.scope.session, console)
            return 0 if done and done.stop_reason == "end_turn" else 1

        fact = window_fact(agent)
        print_welcome(console, version=__version__, model=name, base_url=cfg.base_url,
                      context_tokens=effective_window(agent, cfg), context_source=fact.label if fact else "",
                      workdir=str(agent.scope.workdir), mode=agent.config.mode,
                      session_id=agent.scope.session.id, resumed_messages=len(agent.scope.session.messages),
                      shell=current_shell().label)
        loaded = [f"{len(agent.services.project.instructions)} 個專案說明檔" if agent.services.project.instructions else "",
                  f"{len(agent.services.project.skills)} 個 Skill" if agent.services.project.skills else "",
                  f"{agent.services.hooks.count()} 個 hook" if agent.services.hooks.count() else ""]
        if any(loaded):
            console.print(Text(f"· 已載入 {'、'.join(x for x in loaded if x)}（/context 查看）", style="dim"))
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
        router.start()
        router.on_interrupt = interrupter.interrupt
        router.on_cycle_mode = lambda: cycle_permission_mode(agent)
        prompt_lock = asyncio.Lock()
        router.prompt_lock = prompt_lock
        router.on_notice = renderer.note
        renderer.draw_status_elsewhere = router.take_status
        router.on_status_flush = renderer.print_status
        can_use_tool = make_permission_prompt(console, renderer, router, prompt_lock)
        agent.scope.ask_user = make_user_asker(renderer, router, prompt_lock)
        app = App(console=console, agent=agent, renderer=renderer, cfg=cfg, input_layer=router)
        agent.scope.steer = router.drain_steer

        interactive_tty = screen is not None or sys.stdin.isatty()

        if interactive_tty:
            task_cache: list | None = None

            def _get_tasks() -> list | None:
                nonlocal task_cache
                if app.agent.services.tasks is None:
                    return None
                if task_cache is None:
                    try:
                        task_cache = app.agent.services.tasks.list()
                    except (OSError, ValueError):
                        task_cache = []
                return task_cache

            def _invalidate_tasks() -> None:
                nonlocal task_cache
                task_cache = None

            def _on_renderer_event(e: ev.Event) -> None:
                if isinstance(e, ev.TaskChanged):
                    _invalidate_tasks()

            renderer.on_event = _on_renderer_event

            def _build_status() -> Text | None:
                tasks = _get_tasks()
                bits = task_status_bits(console, tasks) if tasks is not None else None
                comp = app.agent.effective_compaction()
                return status_line(
                    console,
                    task_bits=bits,
                    usage=app.agent.scope.usage.snapshot(),
                    ctx_tokens=context_estimate(app.agent),
                    window=effective_window(app.agent, cfg),
                    clear_at=comp.clear_at,
                    summarize_at=comp.summarize_at,
                    mode=app.agent.config.mode,
                )

            if screen is None:
                renderer.status_fn = _build_status
            else:
                screen.status_fn = _build_status

        async def run_prompt(text: str) -> None:
            task = asyncio.create_task(run_once(text, agent, renderer, can_use_tool))
            interrupter.request = task
            try:
                async with router.steering():
                    await asyncio.wait({task})
            except asyncio.CancelledError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            finally:
                interrupter.request = None
            if task.cancelled():
                console.print(Text("· 已中斷", style="dim"))
            else:
                task.result()
            warn_trace_failure(agent.scope.session, console)
            if refresh_project(app):
                console.print(Text("· 專案說明檔或 Skill 有變動，已重新載入", style="dim"))

        async def run_command(text: str) -> bool:
            res = await dispatch(text, app)
            warn_trace_failure(agent.scope.session, console)
            if res.exit:
                return True
            if res.run_prompt:
                await run_prompt(res.run_prompt)
            return False

        boot.mark("ready")
        interrupter.serve(asyncio.get_running_loop(), asyncio.current_task())
        while True:
            if interactive_tty:
                _invalidate_tasks()
                if screen is None:
                    renderer.print_status(inline=False)
            if not router.is_interactive_tty:
                console.print("\n[bold]>[/bold] ", end="")
            try:
                line = await router.next_prompt()
            except EOFError:
                break
            line = line.strip()
            if not line:
                continue
            if line.startswith("/"):
                if await run_command(line):
                    break
                continue
            await run_prompt(line)
            quitting = False
            for held in router.take_held():
                if screen is None:
                    console.print(Text(f"· 執行你剛才排的指令 {held}", style="dim"))
                else:
                    router.show_consumed(held)
                if await run_command(held):
                    quitting = True
                    break
            if quitting:
                break
    except asyncio.CancelledError:
        if not interrupter.quit_requested:
            raise
        asyncio.current_task().uncancel()
        return 130
    finally:
        interrupter.release()
        await agent.services.aclose()
    return 0


def main(argv=None, *, boot: BootstrapState | None = None, args: argparse.Namespace | None = None,
         decision: TrustDecision | None = None) -> None:
    try:
        sys.exit(asyncio.run(amain(argv, boot=boot, args=args, decision=decision)))
    except KeyboardInterrupt:
        sys.exit(130)
