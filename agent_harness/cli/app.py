"""終端機介面：giga（或 python -m agent_harness）

互動模式下的指令見 /help（實作在 commands.py）。
-p "提示" 為單次執行（需要確認的工具一律拒絕，可搭配 --mode acceptEdits / dontAsk / bypassPermissions）。
"""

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
from ..runtime import events as ev
from ..cli.banner import print_welcome
from ..cli.commands import (COMMANDS, App, context_estimate, dispatch, refresh_project, repetition_config,
                            skill_command_prompt)
from ..context.project import ProjectContext
from ..cli.input_layer import Choice, InputRouter, make_history
from ..task.store import TaskStore
from ..task.team import Team
from ..task.worktree import WorktreeManager
from ..tools.browser import BrowserSession, PlaywrightBackend
from ..context.config import (Config, apply_config_overrides, compaction_for, init_user_env, load_env,
                              normalize_base_url)
from ..context.state import STATE, reset_state
from ..runtime.loop import AgentContext, PermissionResult, query, session_end, session_start
from ..model.client import OpenAIModel
from ..permission.engine import MODES, MODE_ALIASES, PermissionEngine, normalize_mode
from ..cli.render import STOP_LABELS, JsonOutput, Renderer, fmt_args, status_line, task_status_bits
from ..context.session import Session
from ..context.settings import load_settings, local_settings_path
from ..tools.shell import current_shell

SUBCOMMANDS = {"config": "/config", "skills": "/skills"}
OUTPUT_FORMATS = ("text", "json", "stream-json")


def parse_args(argv=None) -> argparse.Namespace:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0].lower() == "harness":
        raw = raw[1:]
    if raw and raw[0].lower() == "setup":
        raw = ["--init", *raw[1:]]
    p = argparse.ArgumentParser(
        prog="giga", description="GIGA_Harness 本地 coding agent（在目前目錄工作）",
        epilog="子指令（不連線模型）：giga setup　giga config [list|get|set|reset] …　"
               "giga skills [名稱|add <來源> [名稱…]|remove <名稱>]")
    p.set_defaults(subcommand="")
    p.add_argument("--version", action="version", version=f"giga {__version__}")
    p.add_argument("--init", action="store_true", help="同 giga setup：建立使用者設定檔 ~/.giga/.env 後結束")
    p.add_argument("-p", "--print", dest="prompt", help="單次執行這個提示後結束")
    p.add_argument("--output-format", choices=OUTPUT_FORMATS, default="text",
                   help="-p 的輸出格式：text、json（結束時一個結果物件）、stream-json（每個事件一行 JSON）")
    p.add_argument("--workdir", help="工作目錄（預設：目前目錄）")
    p.add_argument("--mode", choices=list(MODES) + list(MODE_ALIASES))
    p.add_argument("--base-url")
    p.add_argument("--model")
    p.add_argument("--api-key")
    p.add_argument("--continue", dest="cont", action="store_true", help="接續這個工作目錄最近一段對話")
    p.add_argument("--resume", metavar="ID", help="接續指定的對話存檔")
    p.add_argument("--no-thinking", action="store_true", help="不顯示模型思考內容")
    p.add_argument("--tui", action="store_true",
                   help="全螢幕介面：對話紀錄可捲動，輸入框固定在下方（也可設 AGENT_TUI=1；需要終端機）")
    p.add_argument("--trust", action="store_true", help="直接信任目標工作目錄（非互動模式與 CI 使用）")
    if raw and raw[0].lower() in SUBCOMMANDS:
        # 子指令後面只認 --trust 與 --workdir；其餘（含 --model、-1 這類像旗標的值）原樣交給斜線指令
        ns, rest, it = p.parse_args([]), [], iter(raw[1:])
        for a in it:
            if a == "--trust":
                ns.trust = True
            elif a == "--workdir":
                ns.workdir = next(it, None)
            elif a.startswith("--workdir="):
                ns.workdir = a.split("=", 1)[1]
            else:
                rest.append(a)
        # 空值或含空白的值包一層引號：/config set 只去掉最外層一對引號，內容原樣保留
        ns.subcommand = " ".join([SUBCOMMANDS[raw[0].lower()],
                                  *(f'"{a}"' if a == "" or any(ch.isspace() for ch in a) else a for a in rest)])
        return ns
    return p.parse_args(raw)


_STATE_COUNTERS: tuple[tuple[type, str], ...] = (
    (ev.ToolCall, "tool_calls"), (ev.TurnEnd, "turns"), (ev.CompactionDone, "compactions"), (ev.HookRan, "hook_runs"),
)


def track_state(e: ev.Event) -> None:
    """把事件累加進 STATE 的 token 與遙測計數（所有 agent 合計）。"""
    if isinstance(e, ev.Usage):
        STATE.record_usage(e.prompt_tokens, e.completion_tokens)
        return
    for kind, key in _STATE_COUNTERS:
        if isinstance(e, kind):
            STATE.inc_telemetry(key)
            return


def build(args: argparse.Namespace, console: Console) -> tuple[AgentContext, Session, Config]:
    load_env()
    cfg = Config.from_env()
    if args.workdir:
        cfg.workdir = Path(args.workdir).expanduser().resolve()
    settings = load_settings(cfg.workdir)
    for err in settings.errors:
        console.print(Text(f"設定檔讀取失敗：{err}", style="red"))
    # settings.json / settings.local.json 裡的 local 模型設定（IP/URL、api_key、model）優先於預設值，
    # 但命令列旗標（--base-url / --api-key / --model）永遠最高優先。
    if settings.model.base_url:
        cfg.base_url = settings.model.base_url
    if settings.model.api_key:
        cfg.api_key = settings.model.api_key
    if settings.model.model:
        cfg.model = settings.model.model
    if settings.model.context_tokens > 0:
        cfg.context_tokens = settings.model.context_tokens
    # settings 的 config 區塊（/config set 寫入）蓋過環境變數與 model 區塊，命令列旗標仍最高優先
    for err in apply_config_overrides(cfg, settings.config):
        console.print(Text(f"設定檔讀取失敗：{err}", style="red"))
    cfg.base_url = normalize_base_url(args.base_url) if args.base_url else cfg.base_url
    cfg.model = args.model or cfg.model
    cfg.api_key = args.api_key or cfg.api_key
    if args.no_thinking:
        cfg.show_thinking = False

    # 與其他設定鍵同一套優先序：--mode > settings 的 defaultMode > AGENT_MODE
    mode = normalize_mode(args.mode or settings.default_mode or cfg.mode)
    perms = PermissionEngine.from_strings(cfg.workdir, mode, settings.allow, settings.ask, settings.deny)
    perms.local_settings = local_settings_path(cfg.workdir)
    from ..model.classifier import PermissionClassifier
    from ..model.pool import ModelPool
    from ..model.sampling import Sampling

    model = OpenAIModel(base_url=cfg.base_url, api_key=cfg.api_key, model=cfg.model,
                        temperature=cfg.temperature, max_concurrency=cfg.max_concurrent_model_calls,
                        repetition_config=repetition_config(cfg), sampling=Sampling.from_config(cfg))
    pool = ModelPool.from_settings(settings, cfg, model, repetition_config=repetition_config(cfg))
    for err in pool.errors:
        console.print(Text(f"設定檔讀取失敗：{err}", style="red"))
    lead_model = pool.for_role("lead")
    if cfg.classifier_model and cfg.classifier_model != cfg.model:
        classifier_model = OpenAIModel(base_url=cfg.base_url, api_key=cfg.api_key,
                                       model=cfg.classifier_model,
                                       temperature=0.0, max_concurrency=1,
                                       repetition_config=repetition_config(cfg))
        classifier_model.semaphore = lead_model.semaphore
    else:
        classifier_model = pool.for_role("classifier")
    perms.classifier = PermissionClassifier(classifier_model, timeout=cfg.classifier_timeout)
    perms.classifier_fail_limit = cfg.classifier_fail_limit
    perms.classifier_retry_after = cfg.classifier_retry_after
    compaction = compaction_for(cfg)
    from ..permission.checkpoint import CheckpointManager
    from ..tools.mcp import MCPManager
    ctx = AgentContext(workdir=cfg.workdir, model=lead_model, permissions=perms, max_turns=cfg.max_turns,
                       compaction=compaction, language=cfg.language,
                       checkpoints=CheckpointManager(cfg.workdir), model_pool=pool,
                       mcp=MCPManager(settings.mcp_servers, workdir=cfg.workdir))
    ctx.use_project(ProjectContext.load(cfg.workdir, max_instruction_chars=cfg.instruction_max_chars,
                                        max_memory_index_lines=cfg.memory_index_max_lines,
                                        skill_paths=settings.skill_paths))
    for err in ctx.project.errors:
        console.print(Text(f"Skill 讀取問題：{err}", style="yellow"))
    ctx.use_tasks(TaskStore.for_workdir(cfg.workdir, cfg.task_list), cfg.task_reminder_turns)
    if perms.classifier is not None:
        perms.classifier.on_usage = lambda p, c: ctx.usage.call("classifier", p, c)
    ctx.enable_subagents(cfg.subagent_max_turns)
    if cfg.worktrees:
        ctx.use_worktrees(WorktreeManager(cfg.workdir))
    if cfg.browser:
        ctx.use_browser(BrowserSession(PlaywrightBackend(headless=cfg.browser_headless)))
    ctx.hooks.load_settings(settings.hooks)
    from ..runtime.checks import EDIT_TOOLS_MATCHER, edit_check_hook, parse_checks

    checks, check_errors = parse_checks(settings.post_edit_checks)
    if checks:
        ctx.hooks.add("PostToolUse", edit_check_hook(checks, cfg.workdir), matcher=EDIT_TOOLS_MATCHER)
    for err in [*ctx.hooks.errors, *check_errors]:
        console.print(Text(f"hook 設定錯誤：{err}", style="red"))
    if args.resume:
        session = Session.load(cfg.workdir, args.resume)
    elif args.cont:
        session = Session.latest(cfg.workdir)
    else:
        session = Session.create(cfg.workdir)
    reset_state().configure_from_config(cfg, session_id=session.id)
    STATE.permission_mode = perms.mode
    return ctx, session, cfg


class RequestInterrupter:
    """Ctrl-C 的單一入口：只認得正在跑的那次請求。

    REPL 自己接管 SIGINT（serve），不借用 asyncio.run 為單次執行設計的處理方式（第二次 SIGINT 會取消所有 task）。
    SIGINT 與 prompt_toolkit 提示上的按鍵都呼叫 interrupt()。
    """

    def __init__(self) -> None:
        self.request: asyncio.Task | None = None
        self.quit_requested = False
        self._restore = None

    def interrupt(self) -> bool:
        """取消正在跑的請求並回傳 True；沒有請求在跑就回傳 False。必須在事件迴圈執行緒呼叫。"""
        task = self.request
        if task is None or task.done():
            return False
        if task.cancelling() == 0:   # 同一個請求連按 Ctrl-C 只取消一次
            task.cancel()
        return True

    def serve(self, loop: asyncio.AbstractEventLoop, main_task: asyncio.Task) -> None:
        """安裝 SIGINT 處理器。只在主執行緒；沒有請求在跑時的 SIGINT 結束 CLI（和閒置時按 Ctrl-C 一樣）。"""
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
        """還回原本的 SIGINT 處理器（安裝時那一個）。可重複呼叫。"""
        restore, self._restore = self._restore, None
        if restore is not None:
            restore()


async def wait_prompt_or_mail(router: InputRouter, team: Team | None) -> tuple[str, str | None]:
    """等使用者輸入或 lead 的信箱（誰先來處理誰）。回傳 ("line", 文字) 或 ("mail", None)。"""
    getter = asyncio.ensure_future(router.next_prompt())
    waits = {getter}
    mail = None
    if team is not None:
        mail = asyncio.ensure_future(team.mailbox("lead").wait())
        waits.add(mail)
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in waits:
            if not t.done():
                t.cancel()
    if getter.done() and not getter.cancelled():
        return "line", getter.result()   # EOFError 會在這裡拋出
    return "mail", None


CYCLE_MODES = ("default", "acceptEdits", "plan")


def cycle_permission_mode(ctx: AgentContext) -> str:
    """Shift+Tab：在 default → acceptEdits → plan 之間輪替（其他模式先回到 default），回傳工具列文字。"""
    current = ctx.permissions.mode
    nxt = CYCLE_MODES[(CYCLE_MODES.index(current) + 1) % len(CYCLE_MODES)] if current in CYCLE_MODES \
        else CYCLE_MODES[0]
    ctx.permissions.mode = nxt
    STATE.permission_mode = nxt
    return f"權限模式：{nxt}（Shift+Tab 切換）"


def wants_fullscreen(args: argparse.Namespace) -> bool:
    """--tui 或 AGENT_TUI=1，而且是互動模式、stdin 與 stdout 都是終端機。"""
    if args.prompt or not (args.tui or os.environ.get("AGENT_TUI") == "1"):
        return False
    return sys.stdin.isatty() and sys.stdout.isatty()


def open_screen(workdir: Path):
    from .screen import FullScreen
    return FullScreen(commands=[(c.name, c.desc) for c in COMMANDS], workdir=workdir, history=make_history())


LEAD_WAKE_PROMPT = ("(Mail from teammates arrived above while you were idle. Handle it: reply with SendMessage "
                    "if needed, and tell the user briefly what happened.)")


def setup_windows_console() -> None:
    """Windows：把主控台切到 UTF-8，讓中文與方塊字元正常顯示。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except (OSError, AttributeError):
        pass
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, AttributeError):
            pass


def make_permission_prompt(console: Console, renderer: Renderer, router: InputRouter):
    lock = asyncio.Lock()  # 多個 agent 同時詢問時依序問

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        async with lock:
            renderer.end_stream()
            who = "" if req.agent == "lead" else f"[{req.agent}] "
            console.print(Text(f"  {who}{req.tool}({fmt_args(req.args)})", style="yellow"), soft_wrap=True)
            can_always = bool(req.suggestion)
            suggestion = ", ".join(req.suggestion) if can_always else ""
            if can_always:
                where = "寫進 .agent/settings.local.json，之後都不再問" if req.persist else "本次對話有效"
                console.print(Text(f"  [a] 會一律允許：{suggestion}（{where}）", style="dim"), soft_wrap=True)
            choices = [Choice("y", "允許")]
            if can_always:
                choices.append(Choice("a", f"一律允許 ({suggestion})"))
            choices.append(Choice("n", "拒絕", "可輸入 n <理由>"))
            while True:
                try:
                    ans = (await router.ask_choice("  允許？", choices, default="y", allow_free_text=True)).strip()
                except EOFError:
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
                console.print("  請輸入 y、a 或 n" if can_always else "  請輸入 y 或 n")
    return can_use_tool


async def run_once(prompt: str, ctx: AgentContext, session: Session, renderer: Renderer, can_use_tool) -> ev.Done | None:
    done = None
    gen = query(prompt, ctx=ctx, session=session, can_use_tool=can_use_tool)
    try:
        async for e in gen:
            renderer.handle(e)
            if isinstance(e, ev.Done):
                done = e
    finally:
        await gen.aclose()
        renderer.end_stream()
    return done


def ensure_workspace_trust(workdir: Path, console: Console, *, store=None,
                           explicit_trust: bool = False, interactive: bool | None = None,
                           input_fn=None) -> bool:
    """開啟專案前的資料夾信任閘門：在載入專案 .env、settings.json hooks 與說明檔之前詢問。"""
    from rich.panel import Panel
    from ..cli.render import ACCENT
    from ..permission.trust import TrustStore, scan_workspace_risks

    root = Path(workdir).expanduser().resolve()
    env_trust = os.environ.get("AGENT_TRUST", "").strip().lower() in ("1", "true", "yes", "on")
    if explicit_trust or env_trust:
        return True
    store = store or TrustStore.for_workdir(root)
    if store.is_trusted(root):
        return True

    summary = scan_workspace_risks(root)
    is_tty = sys.stdin.isatty() if interactive is None else interactive
    if not is_tty:
        console.print(Text(
            f"資料夾尚未信任：{root}\n"
            "非互動模式不會自動載入未信任專案的 hooks 或設定。請先以互動模式開啟一次，或加上 --trust / AGENT_TRUST=1。",
            style="yellow",
        ))
        return False

    lines = [
        f"你是否信任這個專案資料夾的內容？\n\n  {root}\n",
        "信任後，GIGA_Harness 會載入這個資料夾內的專案設定、shell hooks、說明檔與 Skill。",
    ]
    bullets = summary.bullets()
    if bullets:
        lines.append("\n偵測到的專案檔案：")
        for b in bullets:
            lines.append(f"  · {b}")
    lines.append("\n  [1 / y] 信任此資料夾並記住（寫入 .agent/trust.json）")
    lines.append("  [2 / s] 僅本次對話信任")
    lines.append("  [3 / n] 不信任並離開（預設）")
    console.print(Panel("\n".join(lines), title="工作區信任確認 · GIGA_Harness",
                        border_style=ACCENT, expand=False, padding=(1, 2)))

    reader = input_fn or input
    try:
        console.print("請選擇 [1/y, 2/s, 3/n]（預設 n）：", end="")
        ans = (reader() or "").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False

    if ans in ("1", "y", "yes"):
        store.trust(root)
        console.print(Text(f"· 已信任並記錄至 {store.path}", style="green"))
        return True
    if ans in ("2", "s", "session"):
        console.print(Text("· 僅本次對話信任此資料夾。", style="dim"))
        return True
    console.print(Text("已取消開啟未信任的資料夾。", style="dim"))
    return False


async def amain(argv=None) -> int:
    args = parse_args(argv)
    setup_windows_console()
    json_out = bool(args.prompt) and args.output_format != "text"
    console = Console(highlight=False, stderr=json_out)
    if args.init:
        path, created = init_user_env()
        console.print(f"{'已建立' if created else '已存在，未覆寫'}：{path}")
        console.print("用文字編輯器打開它，填好 OPENAI_BASE_URL（和需要的話 OPENAI_API_KEY）後執行 giga。")
        return 0
    target_workdir = Path(args.workdir or os.environ.get("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
    if not ensure_workspace_trust(target_workdir, console, explicit_trust=bool(args.trust),
                                  interactive=False if args.prompt else None):
        return 1
    try:
        ctx, session, cfg = build(args, console)
    except (FileNotFoundError, ValueError) as e:
        console.print(Text(str(e), style="red"))
        return 2
    if args.subcommand:
        app = App(console=console, ctx=ctx, session=session, renderer=Renderer(console), cfg=cfg)
        return 1 if (await dispatch(args.subcommand, app)).error else 0
    screen = open_screen(ctx.workdir) if wants_fullscreen(args) else None
    if screen is not None:
        console = screen.console   # 之後所有輸出（歡迎畫面、事件、斜線指令）都進全螢幕的對話紀錄
    renderer = Renderer(console, show_thinking=cfg.show_thinking, window=cfg.context_tokens,
                        context_fn=lambda: context_estimate(ctx, session))
    renderer.on_event = track_state
    team = None
    interrupter = RequestInterrupter()
    router = InputRouter(console, commands=[(c.name, c.desc) for c in COMMANDS], workdir=ctx.workdir)
    if screen is not None:
        router.attach_screen(screen)   # 先接上再開畫面：啟動中送出的那一行也進得了佇列
    screen_task = asyncio.create_task(screen.run()) if screen is not None else None
    try:
        name, served = await asyncio.gather(ctx.model.resolve_name(), ctx.model.probe_context_window())
        STATE.model = name or STATE.model
        if served and served != cfg.context_tokens:
            console.print(Text(f"注意：AGENT_CONTEXT_TOKENS={cfg.context_tokens}，但伺服器回報的上下文視窗是 {served}。"
                               "請把 .env 改成和 Strata --context 一致。", style="yellow"))
            if served < cfg.context_tokens:   # 以較小的值計算壓縮門檻，避免先撞到伺服器上限
                cfg.context_tokens = served
                ctx.compaction = compaction_for(cfg)
                STATE.context_tokens = served

        source = "resume" if (args.resume or args.cont) else "startup"
        if args.prompt:
            if getattr(ctx, "mcp", None) is not None and ctx.mcp.configs:
                await ctx.mcp.start_all(ctx.tools)
            try:
                prompt = skill_command_prompt(args.prompt, ctx.project) or args.prompt
            except OSError as e:
                console.print(Text(f"無法讀取 skill：{e}", style="red"))
                return 1
            out = JsonOutput(args.output_format == "stream-json", session.id) if json_out else renderer
            for e in await session_start(ctx, session, source):
                out.handle(e)
            done = await run_once(prompt, ctx, session, out, None)
            return 0 if done and done.stop_reason == "end_turn" else 1

        print_welcome(console, version=__version__, model=name, base_url=cfg.base_url,
                      context_tokens=cfg.context_tokens, workdir=str(ctx.workdir), mode=ctx.permissions.mode,
                      session_id=session.id, resumed_messages=len(session.messages),
                      shell=current_shell().label)
        loaded = [f"{len(ctx.project.instructions)} 個專案說明檔" if ctx.project.instructions else "",
                  f"{len(ctx.project.skills)} 個 Skill" if ctx.project.skills else "",
                  f"{ctx.hooks.count()} 個 hook" if ctx.hooks.count() else ""]
        if any(loaded):
            console.print(Text(f"· 已載入 {'、'.join(x for x in loaded if x)}（/context 查看）", style="dim"))
        if getattr(ctx, "mcp", None) is not None and ctx.mcp.configs:
            statuses = await ctx.mcp.start_all(ctx.tools)
            ok_n = sum(1 for s in statuses if s.connected)
            tool_n = sum(s.tool_count for s in statuses if s.connected)
            if ok_n:
                console.print(Text(f"· 已連線 {ok_n} 個 MCP 伺服器（{tool_n} 個延遲工具，可用 /mcp 查看）", style="dim"))
            for s in statuses:
                if not s.connected and s.error != "disabled":
                    console.print(Text(f"· MCP 伺服器 {s.name} 連線失敗：{s.error}", style="yellow"))
        for e in await session_start(ctx, session, source):
            renderer.handle(e)
        if router.fallback_notice:
            console.print(Text(f"· {router.fallback_notice}", style="dim"))
        router.start()
        router.on_interrupt = interrupter.interrupt
        router.on_cycle_mode = lambda: cycle_permission_mode(ctx)
        can_use_tool = make_permission_prompt(console, renderer, router)
        if cfg.team:
            team = Team(ctx, session, can_use_tool, max_members=cfg.team_max_members, on_event=renderer.handle)
            ctx.use_team(team)
        app = App(console=console, ctx=ctx, session=session, renderer=renderer, cfg=cfg, team=team, input_layer=router)
        # 只有 lead 掛中途指示：成員與子 agent 的 ctx 各自建立，不共用這個佇列。
        ctx.steer = router.drain_steer

        interactive_tty = screen is not None or sys.stdin.isatty()

        def _invalidate_tasks() -> None:
            pass

        if interactive_tty:
            task_cache: list | None = None

            def _get_tasks() -> list | None:
                nonlocal task_cache
                if app.ctx.tasks is None:
                    return None
                if task_cache is None:
                    try:
                        task_cache = app.ctx.tasks.list()
                    except (OSError, ValueError):
                        task_cache = []
                return task_cache

            def _invalidate_tasks() -> None:
                nonlocal task_cache
                task_cache = None

            def _on_renderer_event(e: ev.Event) -> None:
                track_state(e)
                if isinstance(e, ev.TaskChanged):
                    _invalidate_tasks()

            renderer.on_event = _on_renderer_event

            def _build_status() -> Text | None:
                tasks = _get_tasks()
                bits = task_status_bits(console, tasks) if tasks is not None else None
                return status_line(
                    console,
                    task_bits=bits,
                    usage=app.ctx.usage.snapshot(),
                    ctx_tokens=context_estimate(app.ctx, app.session),
                    window=cfg.context_tokens,
                )

            if screen is None:
                renderer.status_fn = _build_status
            else:
                def _screen_status() -> Text | None:
                    """全螢幕底部的狀態列：請求執行中時前面加上目前在做什麼（回覆中、執行某工具）。"""
                    line = _build_status()
                    if interrupter.request is None:
                        return line
                    doing = renderer.ui_store.get_state().status_text
                    if not doing or doing in STOP_LABELS.values():   # 還是上一次請求的結束標籤
                        doing = "處理中"
                    busy = Text(f"{doing}… ", style="yellow")
                    return busy.append_text(line) if line is not None else busy

                screen.status_fn = _screen_status

        async def run_prompt(text: str) -> None:
            """跑一次使用者請求。Ctrl-C 只中斷這次請求，不結束整個 CLI。"""
            task = asyncio.create_task(run_once(text, ctx, session, renderer, can_use_tool))
            interrupter.request = task
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                # 被取消的是主 task 自己（閒置時的 Ctrl-C 要結束 CLI），不是請求被中斷：收掉請求，再把取消往外丟
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            finally:
                interrupter.request = None
            if task.cancelled():
                console.print(Text("· 已中斷", style="dim"))
            else:
                task.result()
            if refresh_project(app):
                console.print(Text("· 專案說明檔或 Skill 有變動，已重新載入", style="dim"))

        async def run_command(text: str) -> bool:
            """執行一條斜線指令。回傳 True 表示要結束互動迴圈。"""
            nonlocal session
            app.session = session
            res = await dispatch(text, app)
            session = app.session
            if res.exit:
                return True
            if res.run_prompt:
                await run_prompt(res.run_prompt)
            return False

        # 互動迴圈期間由 REPL 自己接管 SIGINT（清理階段在 finally 還給 asyncio）
        interrupter.serve(asyncio.get_running_loop(), asyncio.current_task())
        while True:
            if interactive_tty:
                app.session = session
                _invalidate_tasks()
                if screen is None:
                    renderer.print_status(inline=False)
            if not router.is_interactive_tty:
                console.print("\n[bold]>[/bold] ", end="")
            try:
                kind, line = await wait_prompt_or_mail(router, team)
            except EOFError:
                break
            if kind == "mail":
                console.print()
                console.print(Text(f"· 收到團隊成員的信（{team.mailbox('lead').pending()} 封），lead 處理中", style="blue dim"))
                line = LEAD_WAKE_PROMPT
            line = line.strip()
            if not line:
                continue
            if line.startswith("/"):
                if await run_command(line):
                    break
                continue
            await run_prompt(line)
            # 跑到一半打進來的斜線指令：注入模型沒有意義，等這次請求結束（或被中斷）後依序執行
            quitting = False
            for held in router.take_held():
                console.print(Text(f"· 執行你剛才排的指令 {held}", style="dim"))
                if await run_command(held):
                    quitting = True
                    break
            if quitting:
                break
    except asyncio.CancelledError:
        if not interrupter.quit_requested:
            raise
        # 閒置時的 Ctrl-C：結束 CLI（清理照跑），結束碼 130，不留 traceback
        asyncio.current_task().uncancel()
        return 130
    finally:
        interrupter.release()
        # 收尾步驟各自獨立：前一步丟例外或被取消，後面的仍要跑完；全螢幕最後關，收尾訊息才進得了對話紀錄
        try:
            if team is not None:
                await team.shutdown()
        finally:
            try:
                for e in await session_end(ctx, session, "exit"):
                    renderer.handle(e)
            finally:
                try:
                    await ctx.aclose()
                finally:
                    if screen_task is not None:
                        screen.close()
                        await screen_task
    return 0


def main(argv=None) -> None:
    try:
        sys.exit(asyncio.run(amain(argv)))
    except KeyboardInterrupt:
        sys.exit(130)
