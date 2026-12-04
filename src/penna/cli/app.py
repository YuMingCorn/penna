"""終端機介面：penna（或 python -m penna）

互動模式下的指令見 /help（實作在 commands.py）。
-p "提示" 為單次執行（需要確認的工具一律拒絕，可搭配 --mode acceptEdits / dontAsk / bypassPermissions；
模型用 AskUser 問人時立刻得到「沒有使用者可以回答」，不會等待）。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from rich.console import Console
from rich.text import Text

from .. import __version__
from . import parse_args
from ..runtime import events as ev
from ..cli.banner import print_welcome
from ..cli.commands import (COMMANDS, App, dispatch, refresh_project, repetition_config,
                            skill_command_prompt)
from ..cli.views import context_estimate, effective_window, window_fact, window_warnings
from ..context.project import ProjectContext
from ..cli.history import DEFAULT_HISTORY_SIZE, make_history
from ..cli.input_layer import Choice, InputRouter
from ..task.store import TaskStore
from ..task.team import Team
from ..task.worktree import WorktreeManager
from ..tools.browser import BrowserSession, PlaywrightBackend
from ..context.config import (PROFILE_NAMES, PROFILE_REGISTRY, Config, apply_config_overrides, apply_model_profile,
                              compaction_for, env_bool, env_explicit_profile_fields, init_user_env, load_env,
                              normalize_base_url, profile_guards)
from ..context.state import STATE, reset_state
from ..runtime.loop import AgentContext, PermissionResult, query, session_end, session_start
from ..model.client import OpenAIModel
from ..permission.engine import MODES, MODE_ALIASES, PermissionEngine, normalize_mode
from ..permission.trust import (Trust, TrustDecision, TrustStore, WorkspaceRiskSummary, scan_workspace_risks,
                                without_project_dotenv)
from ..cli.render import STOP_LABELS, JsonOutput, Renderer, fmt_args, safe, status_line, task_status_bits
from ..context.session import Session
from ..context.settings import load_settings, local_settings_path
from ..tools import default_tools
from ..tools.shell import current_shell

_STATE_COUNTERS: tuple[tuple[type, str], ...] = (
    (ev.ToolCall, "tool_calls"), (ev.TurnEnd, "turns"), (ev.CompactionDone, "compactions"), (ev.HookRan, "hook_runs"),
)


def track_state(e: ev.Event, window: Callable[[], int] | None = None) -> None:
    """把事件累加進 STATE 的 token 與遙測計數（所有 agent 合計）。
    window：回傳目前生效視窗的函式。視窗會在串流中被再探測更新（第一個回應之後），STATE 只是一份複本，所以每回合結束與通知時重抄。"""
    if window is not None and isinstance(e, (ev.TurnEnd, ev.Notice)):
        STATE.context_tokens = window() or STATE.context_tokens
    if isinstance(e, ev.Usage):
        STATE.record_usage(e.prompt_tokens, e.completion_tokens, e.cached_tokens)
        return
    for kind, key in _STATE_COUNTERS:
        if isinstance(e, kind):
            STATE.inc_telemetry(key)
            return


def build(args: argparse.Namespace, console: Console) -> tuple[AgentContext, Session, Config]:
    # args.restricted 由信任閘門（amain）設定：受限模式不載入專案的 .env、command / http hook、編輯後檢查、
    # MCP 伺服器與端點設定；使用者層設定、說明檔與 Skill 照常。沒設定時（直接呼叫 build）完整載入。
    restricted = bool(getattr(args, "restricted", False))
    if restricted:
        with without_project_dotenv():
            load_env()
    else:
        load_env()
    cfg = Config.from_env()
    if args.workdir:
        cfg.workdir = Path(args.workdir).expanduser().resolve()
    settings = load_settings(cfg.workdir, restrict_project=restricted)
    if settings.managed_error:
        raise SystemExit(f"管理員設定檔無法使用：{settings.managed_error}\n"
                         "少了它，IT 設定的規則與稽核紀錄都不會生效，所以 penna 不啟動。請聯絡 IT。")
    if env_profile := os.environ.get("AGENT_PROFILE", "").strip():
        if env_profile.lower() not in PROFILE_NAMES:
            console.print(Text(f"AGENT_PROFILE={env_profile} 不是 {'、'.join(PROFILE_NAMES)} 之一，改用 coding",
                               style="yellow"))
    for err in settings.errors:
        console.print(Text(f"設定檔讀取失敗：{err}", style="red"))
    # settings.json / settings.local.json 裡的 local 模型設定（IP/URL、api_key、model）優先於預設值，
    # 但命令列旗標（--base-url / --api-key / --model）永遠最高優先。
    above_env: set[str] = set()   # base_url、model、api_key 之中，比環境變數更高層的來源給了值的欄位（預設節點只蓋過環境變數）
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
    # settings 的 config 區塊（/config set 寫入）蓋過環境變數與 model 區塊，命令列旗標仍最高優先
    for err in apply_config_overrides(cfg, settings.config):
        console.print(Text(f"設定檔讀取失敗：{err}", style="red"))
    above_env |= {k for k in ("base_url", "model", "api_key") if k in settings.config}
    cfg.base_url = normalize_base_url(args.base_url) if args.base_url else cfg.base_url
    cfg.model = args.model or cfg.model
    cfg.api_key = args.api_key or cfg.api_key
    above_env |= {k for k, flag in (("base_url", args.base_url), ("model", args.model), ("api_key", args.api_key)) if flag}
    if args.no_thinking:
        cfg.show_thinking = False
    pinned = dict(settings.managed_values)
    pinned_mode = pinned.pop("permission_mode", None)
    for err in apply_config_overrides(cfg, pinned):
        console.print(Text(f"管理員設定檔讀取失敗：{err}", style="red"))
    above_env |= {k for k in ("base_url", "model", "api_key") if k in pinned}
    cfg.endpoint_explicit = frozenset(above_env)
    from ..model.dialect import parse_engine
    from ..model.pool import ModelPool, default_node_config, resolve_api_key

    try:   # 環境變數的舊值（llama.cpp、strata）在這裡轉成方言名稱；不認得的值提醒一次，當 auto
        cfg.engine = parse_engine(cfg.engine)
    except ValueError as e:
        console.print(Text(f"AGENT_ENGINE：{e}；改用 auto", style="red"))
        cfg.engine = "auto"
    # 預設節點只有這一個來源（models.nodes.default 與環境變數、命令列、管理員設定的合併）：把定案的端點寫回 cfg，
    # 下面判斷模型類型、狀態列與分類器都讀同一份值
    node_errors: list[str] = []
    default_node = default_node_config(settings, cfg, node_errors)
    cfg.base_url, cfg.model, cfg.engine = default_node.base_url, default_node.model, default_node.engine
    cfg.api_key = resolve_api_key(default_node)[0]
    # 端點與金鑰到這裡才定案：重新判斷模型類型；環境變數、設定檔、管理員設定明確給的護欄欄位不動
    explicit = env_explicit_profile_fields() | (set(PROFILE_REGISTRY) & (set(settings.config) | set(pinned)))
    apply_model_profile(cfg, os.environ.get("AGENT_MODEL_PROFILE", ""), explicit)

    # 與其他設定鍵同一套優先序：--mode > settings 的 defaultMode > AGENT_MODE；管理員設定檔最高
    mode = normalize_mode(pinned_mode or args.mode or settings.default_mode or cfg.mode)
    perms = PermissionEngine.from_strings(cfg.workdir, mode, settings.allow, settings.ask, settings.deny)
    perms.disabled_modes = frozenset(settings.disabled_modes)
    perms.managed_rules_only = settings.managed_rules_only
    if mode in perms.disabled_modes:
        console.print(Text(f"權限模式 {mode} 已被管理員停用，改用 default", style="yellow"))
        perms.mode = "default"
    perms.local_settings = local_settings_path(cfg.workdir)
    from ..model.classifier import PermissionClassifier

    # 視窗是不是使用者明確設的：環境變數（from_env 已記）、設定檔的 model 區塊或 config 區塊、管理員固定的值。
    # 只有明確設的才是「設定」：cfg.context_tokens 之後不會再被改寫，真正生效的視窗是各模型節點的 window
    cfg.context_explicit = (cfg.context_explicit or settings.model.context_tokens > 0
                            or "context_tokens" in settings.config or "context_tokens" in pinned)

    pool = ModelPool.from_settings(settings, cfg, default_node=default_node, repetition_config=repetition_config(cfg),
                                   inline_tool_calls=cfg.inline_tool_calls)
    for err in [*node_errors, *pool.errors]:
        console.print(Text(f"設定檔讀取失敗：{err}", style="red"))
    for warning in pool.warnings:
        console.print(Text(warning, style="yellow"))
    lead_model = pool.for_role("lead")
    if cfg.classifier_model and cfg.classifier_model != cfg.model:
        default_model = pool.for_node("default")
        classifier_model = OpenAIModel(base_url=cfg.base_url, api_key=cfg.api_key,
                                       model=cfg.classifier_model,
                                       temperature=0.0, max_concurrency=default_model.concurrency_setting,
                                       engine=default_model.engine, repetition_config=repetition_config(cfg),
                                       inline_tool_calls=cfg.inline_tool_calls)
        pool.attach(classifier_model)   # 同一個端點的模型共用並發上限（和 lead 搶同一份槽位）
    else:
        classifier_model = pool.for_role("classifier")
    perms.classifier = PermissionClassifier(classifier_model, timeout=cfg.classifier_timeout, pool=pool)
    perms.classifier_fail_limit = cfg.classifier_fail_limit
    perms.classifier_retry_after = cfg.classifier_retry_after
    compaction = compaction_for(cfg)
    from ..permission.checkpoint import CheckpointManager
    from ..tools.mcp import MCPManager
    ctx = AgentContext(workdir=cfg.workdir, model=lead_model, permissions=perms, max_turns=cfg.max_turns,
                       tools=default_tools(edit_reindent=cfg.edit_reindent),
                       compaction=compaction, language=cfg.language, profile=cfg.profile,
                       guards=profile_guards(cfg), memory_select=cfg.memory_select,
                       checkpoints=CheckpointManager(cfg.workdir), model_pool=pool,
                       mcp=MCPManager(settings.mcp_servers, workdir=cfg.workdir))
    ctx.use_project(ProjectContext.load(cfg.workdir, max_instruction_chars=cfg.instruction_max_chars,
                                        max_memory_index_lines=cfg.memory_index_max_lines,
                                        skill_paths=settings.skill_paths))
    for err in ctx.project.errors:
        console.print(Text(f"Skill 讀取問題：{err}", style="yellow"))
    office = cfg.profile == "office"   # 任務清單與 worktree 是寫程式用的：會計、行政用不到，少送幾個工具給模型
    if not office:
        ctx.use_tasks(TaskStore.for_workdir(cfg.workdir, cfg.task_list), cfg.task_reminder_turns)
    if perms.classifier is not None:
        perms.classifier.on_usage = lambda p, c: ctx.usage.call("classifier", p, c)
    ctx.enable_subagents(cfg.subagent_max_turns)
    if cfg.worktrees and not office:
        ctx.use_worktrees(WorktreeManager(cfg.workdir))
    if cfg.browser:
        ctx.use_browser(BrowserSession(PlaywrightBackend(headless=cfg.browser_headless)))
    ctx.hooks.load_settings(settings.hooks)
    from ..runtime.checks import EDIT_TOOLS_MATCHER, edit_check_hook, edit_check_timeout, parse_checks

    checks, check_errors = parse_checks(settings.post_edit_checks)
    if checks:
        ctx.hooks.add("PostToolUse", edit_check_hook(checks, cfg.workdir), matcher=EDIT_TOOLS_MATCHER,
                      timeout=edit_check_timeout(checks))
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
    if settings.audit_log:
        from ..runtime.audit import AuditLog
        ctx.audit = AuditLog.from_template(settings.audit_log, required=settings.audit_required)
        problem = ctx.audit.start(workdir=str(cfg.workdir), profile=cfg.profile)
        if problem and settings.audit_required:
            raise SystemExit(f"{problem}\n管理員要求一定要有稽核紀錄，所以 penna 不啟動。請聯絡 IT。")
        if problem:
            console.print(Text(problem, style="red"))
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
    except BaseException:
        for t in waits:
            t.cancel()
        raise
    if getter.done():
        if mail is not None:
            mail.cancel()
        return "line", getter.result()   # EOFError 會在這裡拋出
    # 信先到：主提示要真的關掉（不只取消 task），否則它和接著開的輸入框會搶鍵盤。剛好送出的那一行照常處理，信留到下一輪
    line = await router.close_idle_prompt(getter)
    return ("line", line) if line is not None else ("mail", None)


CYCLE_MODES = ("default", "acceptEdits", "plan")


def cycle_permission_mode(ctx: AgentContext, session: Session | None = None) -> str:
    """Shift+Tab：在 default → acceptEdits → plan 之間輪替（其他模式先回到 default），回傳工具列文字。
    給了 session 就把這次切換記進它的 trace。"""
    modes = [m for m in CYCLE_MODES if m not in ctx.permissions.disabled_modes]
    current = ctx.permissions.mode
    nxt = modes[(modes.index(current) + 1) % len(modes)] if current in modes else modes[0]
    ctx.permissions.mode = nxt
    if session is not None:
        session.record(ev.SettingChanged(scope="session", key="permission_mode", old=current, new=nxt,
                                         source="shift_tab"))
    STATE.permission_mode = nxt
    return f"權限模式：{nxt}（Shift+Tab 切換）"


def wants_fullscreen(args: argparse.Namespace) -> bool:
    """互動模式預設全螢幕；--no-tui 或 AGENT_TUI=0 改用行內介面，--tui 蓋過 AGENT_TUI=0。
    -p、--web，或 stdin／stdout 不是終端機時一律不用全螢幕。"""
    if args.prompt or getattr(args, "web", False):
        return False
    tui = env_bool("AGENT_TUI", True) if args.tui is None else args.tui
    return tui and sys.stdin.isatty() and sys.stdout.isatty()


def open_screen(workdir: Path, history_size: int = DEFAULT_HISTORY_SIZE):
    from .screen import FullScreen
    return FullScreen(commands=[(c.name, c.desc) for c in COMMANDS], workdir=workdir,
                      history=make_history(history_size))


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


def make_permission_prompt(console: Console, renderer: Renderer, router: InputRouter,
                           lock: asyncio.Lock | None = None):
    # 多個 agent 同時詢問時依序問；和 make_user_asker 共用同一把鎖，確認與提問不會交錯
    lock = asyncio.Lock() if lock is None else lock

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        async with lock:
            renderer.end_stream()
            who = "" if req.agent == "lead" else f"[{req.agent}] "
            console.print(Text(f"  {who}{req.tool}({fmt_args(req.args)})", style="yellow"), soft_wrap=True)
            can_always = bool(req.suggestion)
            # Edit(./**) 對一般人看不懂：用和網頁按鈕一樣的說法
            suggestion = ", ".join("修改這個資料夾裡的檔案，penna 設定、.git、.env、AGENTS.md 除外" if s == "Edit(./**)" else s
                                   for s in req.suggestion) if can_always else ""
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


def make_user_asker(console: Console, renderer: Renderer, router: InputRouter, lock: asyncio.Lock):
    """AskUser 工具在終端機的回答者：把一組題目交給輸入層問（選項、多選、自己打字），回傳每題一個回答。
    和權限確認共用同一把鎖，所以子 agent 的問題不會插進正在等回答的確認提示中間，畫面上標明是誰在問。
    使用者略過（留空、Esc、Ctrl-D）的題目標成略過。問完不另外印回答：選單收起後，對話紀錄裡留的是緊接著的
    AskUser 結果那一行（每題「標題：回答」），終端機、網頁與重播都一樣。"""

    async def ask_user(q: ev.UserQuestion) -> list[ev.QuestionAnswer]:
        async with lock:
            renderer.end_stream()
            who = "penna" if q.agent == "lead" else q.agent
            return await router.ask_questions(q.questions, who=who)
    return ask_user


def warn_trace_failure(session: Session | None, console: Console) -> None:
    """trace 寫不進去時（磁碟滿、權限不足）告訴使用者，每個失敗只講一次：執行照常，但事後追查會缺紀錄。
    用 console 印：-p 的 json 格式下 console 是 stderr，stdout 維持每行都能解析。"""
    trace = getattr(session, "trace", None)
    failed = trace.take_failure() if trace is not None else ""
    if failed:
        console.print(Text(safe(console, f"注意：這次執行的 trace 寫不進去，事後追查會缺紀錄（{trace.root}）：{failed}"),
                           style="bold yellow"), soft_wrap=True)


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


def _risk_lines(console: Console, risks: WorkspaceRiskSummary) -> Text:
    """風險清單，一項一行。內容來自專案檔案、不可信：當成純文字加上去（不解析 Rich 標記），印不出的字元換掉。"""
    out = Text()
    for line in risks.bullets():
        out.append(f"  · {safe(console, line)}\n")
    return out


def _restricted_notice(console: Console, root: Path, risks: WorkspaceRiskSummary, how_to_trust: str) -> None:
    """受限模式的通知，一次印完：略過了什麼，以及怎麼信任。"""
    note = Text(f"受限模式：{safe(console, str(root))}\n這個資料夾還沒有信任，已略過它會自動執行的內容與端點設定：\n",
                style="yellow")
    note.append_text(_risk_lines(console, risks))
    note.append(f"聊天、讀寫檔案、說明檔與 Skill 照常可用。{how_to_trust}")
    console.print(note)


def _ask_trust(console: Console, root: Path, risks: WorkspaceRiskSummary, input_fn) -> str:
    """列出風險並詢問；回傳小寫的答案。Ctrl-C 與 EOF 當作沒回答（空字串＝預設的受限）。"""
    from rich.panel import Panel
    from ..cli.render import ACCENT

    body = Text(f"你是否信任這個專案資料夾？\n\n  {safe(console, str(root))}\n\n"
                "它帶有下列設定，信任後 penna 才會執行或採用：\n")
    body.append_text(_risk_lines(console, risks))
    body.append("\n  [1 / y] 信任並記住（寫入使用者層的 trust.json）\n"
                "  [2 / s] 僅本次對話信任\n"
                "  [3 / n] 不信任（預設）：以受限模式繼續，略過上面這些；聊天、讀寫檔案、說明檔與 Skill 照常")
    console.print(Panel(body, title="工作區信任確認 · penna", border_style=ACCENT, expand=False,
                        padding=(1, 2)))
    try:
        console.print("請選擇 [1/y, 2/s, 3/n]（預設 3）：", end="")
        return ((input_fn or input)() or "").strip().lower()
    except (EOFError, KeyboardInterrupt):
        console.print()
        return ""


def ensure_workspace_trust(workdir: Path, console: Console, *, store=None,
                           explicit_trust: bool = False, interactive: bool | None = None,
                           input_fn=None) -> TrustDecision:
    """開啟專案前的資料夾信任閘門：在載入專案 .env、settings.json 與說明檔之前執行。

    沒有啟動風險（command / http hook、編輯後檢查、MCP 伺服器、端點覆寫）的資料夾直接開，不問。有風險而且還沒信任：
    互動模式詢問（預設不信任）；非互動（-p、web、stdin 不是終端機）不問，直接受限並通知一次怎麼信任。
    受限是繼續執行不是離開：結果的 restricted 為 True 時，build() 略過專案的那些項目。"""
    root = Path(workdir).expanduser().resolve()
    env_trust = os.environ.get("AGENT_TRUST", "").strip().lower() in ("1", "true", "yes", "on")
    if explicit_trust or env_trust:
        return TrustDecision(Trust.SESSION, WorkspaceRiskSummary(root))
    store = store or TrustStore.load()
    if store.is_trusted(root):
        return TrustDecision(Trust.REMEMBERED, WorkspaceRiskSummary(root))

    risks = scan_workspace_risks(root)
    if not risks.has_risks:
        return TrustDecision(Trust.OPEN, risks)
    if not (sys.stdin.isatty() if interactive is None else interactive):
        _restricted_notice(console, root, risks, "要載入這些設定，請加上 --trust 或設定 AGENT_TRUST=1。")
        return TrustDecision(Trust.RESTRICTED, risks)

    answer = _ask_trust(console, root, risks, input_fn)
    if answer in ("1", "y", "yes"):
        if store.trust(root):
            console.print(Text(f"· 已信任並記錄至 {store.path}", style="green"))
            return TrustDecision(Trust.REMEMBERED, risks)
        console.print(Text(f"· 無法寫入 {store.path}，只有這次對話信任這個資料夾。", style="yellow"))
        return TrustDecision(Trust.SESSION, risks)
    if answer in ("2", "s", "session"):
        console.print(Text("· 僅本次對話信任此資料夾。", style="dim"))
        return TrustDecision(Trust.SESSION, risks)
    _restricted_notice(console, root, risks, "之後要信任這個資料夾，請輸入 /trust add 後重新啟動 penna。")
    return TrustDecision(Trust.RESTRICTED, risks)


async def settle_other_nodes(ctx: AgentContext) -> None:
    """lead 以外的伺服器也探測一次，偵測到的引擎與槽位數才會用在它們的並發上限（沒有模型池的假模型略過）。"""
    pool = getattr(ctx, "model_pool", None)
    if pool is not None and len(pool.models) > 1:
        await pool.settle(lead=ctx.model)


async def amain(argv=None) -> int:
    args = parse_args(argv)
    setup_windows_console()
    if args.web and args.prompt:
        raise SystemExit("penna web 不能和 -p 一起用")
    json_out = bool(args.prompt) and args.output_format != "text"
    console = Console(highlight=False, stderr=json_out)
    if args.init:
        path, created = init_user_env()
        console.print(f"{'已建立' if created else '已存在，未覆寫'}：{path}")
        console.print("用文字編輯器打開它，填好 OPENAI_BASE_URL（和需要的話 OPENAI_API_KEY）後執行 penna。")
        return 0
    target_workdir = Path(args.workdir or os.environ.get("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
    # -p、web 與 stdin 不是終端機時沒有人可以問：通知印在 stderr（-p 的 text 模式 stdout 是給回答的）
    non_interactive = bool(args.prompt or args.web) or not sys.stdin.isatty()
    decision = ensure_workspace_trust(target_workdir, Console(highlight=False, stderr=True) if non_interactive
                                      else console, explicit_trust=bool(args.trust), interactive=not non_interactive)
    args.restricted = decision.restricted   # 受限不是離開：build() 略過專案的 hook、MCP 伺服器與端點設定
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
        if decision.granted:   # 只有明確信任過才記住：建立捷徑本身不是信任，不然 web 不詢問，就等於默默永久信任
            if TrustStore.load().trust(target_workdir):
                console.print("已記住信任這個資料夾，從捷徑開啟時不會再詢問。")
            else:
                console.print(Text("無法寫入信任清單，從捷徑開啟時可能要再信任一次。", style="yellow"))
        elif decision.restricted:
            console.print(Text("這個資料夾含有未信任的設定（見上方說明），沒有記住信任，從捷徑開啟時仍是受限模式。"
                               "要信任它，請加上 --trust 再建立一次捷徑。", style="yellow"))
        console.print("點兩下就會開啟瀏覽器，處理這個資料夾裡的檔案。關掉黑色視窗就會結束 penna。")
        return 0
    try:
        ctx, session, cfg = build(args, console)
    except (FileNotFoundError, ValueError) as e:
        console.print(Text(str(e), style="red"))
        return 2
    if args.subcommand:
        session.persist = False   # penna config / skills 是一次性指令，不屬於任何一次執行：不建對話存檔，也沒有 trace 可寫
        app = App(console=console, ctx=ctx, session=session, renderer=Renderer(console), cfg=cfg)
        return 1 if (await dispatch(args.subcommand, app)).error else 0
    screen = open_screen(ctx.workdir, cfg.history_size) if wants_fullscreen(args) else None
    if screen is not None:
        console = screen.console   # 之後所有輸出（歡迎畫面、事件、斜線指令）都進全螢幕的對話紀錄
    renderer = Renderer(console, show_thinking=cfg.show_thinking, window=lambda: effective_window(ctx, cfg),
                        context_fn=lambda: context_estimate(ctx, session))
    renderer.on_event = lambda e: track_state(e, lambda: effective_window(ctx, cfg))
    team = None
    interrupter = RequestInterrupter()
    router = InputRouter(console, commands=[(c.name, c.desc) for c in COMMANDS], workdir=ctx.workdir,
                         history_size=cfg.history_size)
    if screen is not None:
        router.attach_screen(screen)   # 先接上再開畫面：啟動中送出的那一行也進得了佇列
        screen.records_history = lambda: interrupter.request is None   # 請求執行中送出的是插話，不記進輸入歷史
    screen_task = asyncio.create_task(screen.run()) if screen is not None else None
    try:
        name, _, _ = await asyncio.gather(ctx.model.resolve_name(), ctx.model.probe_context_window(),
                                          settle_other_nodes(ctx))
        STATE.model = name or STATE.model
        # 視窗是各模型節點的事實（探測結果加使用者設定），壓縮門檻、狀態列分母、/context 都從它算；這裡不改寫任何設定值。
        # 探測失敗、只知道訓練上限、或使用者設的比伺服器大，都在這裡印出來
        STATE.context_tokens = effective_window(ctx, cfg)
        for note in window_warnings(ctx):
            console.print(Text(note, style="yellow"))

        source = "resume" if (args.resume or args.cont) else "startup"
        if args.web:
            if getattr(ctx, "mcp", None) is not None and ctx.mcp.configs:
                await ctx.mcp.start_all(ctx.tools)
            for e in await session_start(ctx, session, source):
                renderer.handle(e)
            from .web import serve
            return await serve(ctx, session, console, port=args.port, open_browser=not args.no_browser)
        if args.prompt:
            if getattr(ctx, "mcp", None) is not None and ctx.mcp.configs:
                await ctx.mcp.start_all(ctx.tools)
            try:
                prompt = skill_command_prompt(args.prompt, ctx.project, session) or args.prompt
            except OSError as e:
                console.print(Text(f"無法讀取 skill：{e}", style="red"))
                return 1
            out = JsonOutput(args.output_format == "stream-json", session.id) if json_out else renderer
            for e in await session_start(ctx, session, source):
                out.handle(e)
            done = await run_once(prompt, ctx, session, out, None)
            warn_trace_failure(session, console)
            return 0 if done and done.stop_reason == "end_turn" else 1

        fact = window_fact(ctx)
        print_welcome(console, version=__version__, model=name, base_url=cfg.base_url,
                      context_tokens=effective_window(ctx, cfg), context_source=fact.label if fact else "",
                      workdir=str(ctx.workdir), mode=ctx.permissions.mode,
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
        router.on_cycle_mode = lambda: cycle_permission_mode(ctx, session)
        prompt_lock = asyncio.Lock()   # 確認與提問共用：同一時間只問一個
        router.prompt_lock = prompt_lock   # 請求執行中的輸入框：這把鎖被持有時它收起來，整個確認或提問結束才回來
        router.on_notice = renderer.note   # 輸入框的「已排入」提示走 Renderer，才不會黏在半行文字後面
        renderer.status_sink = router.take_status   # 請求執行中，狀態列改畫在輸入框底下的工具列
        router.on_status_flush = renderer.print_status
        can_use_tool = make_permission_prompt(console, renderer, router, prompt_lock)
        ctx.ask_user = make_user_asker(console, renderer, router, prompt_lock)   # 前景子 agent 在建立時複製它；背景子 agent 與團隊成員會把它拿掉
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
                track_state(e, lambda: effective_window(app.ctx, cfg))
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
                    window=effective_window(app.ctx, cfg),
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
                async with router.steering():   # 請求執行中輸入框保持開著：打的字成為下一輪的中途指示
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
            warn_trace_failure(session, console)
            if refresh_project(app):
                console.print(Text("· 專案說明檔或 Skill 有變動，已重新載入", style="dim"))

        async def run_command(text: str) -> bool:
            """執行一條斜線指令。回傳 True 表示要結束互動迴圈。"""
            nonlocal session
            app.session = session
            res = await dispatch(text, app)
            session = app.session
            warn_trace_failure(session, console)   # 斜線指令的事件也寫 trace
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
