"""終端機介面：giga（或 python -m agent_harness）

互動模式下的指令見 /help（實作在 commands.py）。
-p "提示" 為單次執行（需要確認的工具一律拒絕，可搭配 --mode acceptEdits / dontAsk / bypassPermissions）。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import threading
from pathlib import Path

from rich.console import Console
from rich.text import Text

from . import __version__
from . import events as ev
from .banner import print_welcome
from .commands import App, context_estimate, dispatch, help_text
from .compact import CompactionConfig
from .context import ProjectContext
from .tasks import TaskStore
from .team import Team
from .worktree import WorktreeManager
from .tools.browser import BrowserSession, PlaywrightBackend
from .config import Config, init_user_env, load_env, normalize_base_url, user_env_path
from .loop import AgentContext, PermissionResult, query, session_end, session_start
from .model import OpenAIModel
from .permissions import MODES, MODE_ALIASES, PermissionEngine, normalize_mode
from .render import Renderer, fmt_args, status_line, task_status_bits
from .session import Session
from .settings import load_settings, local_settings_path
from .tools.shell import current_shell

def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="giga", description="仿 Claude Code 的本地 coding agent（在目前目錄工作）")
    p.add_argument("--version", action="version", version=f"giga {__version__}")
    p.add_argument("--init", action="store_true", help="建立使用者設定檔 ~/.giga/.env 後結束")
    p.add_argument("-p", "--print", dest="prompt", help="單次執行這個提示後結束")
    p.add_argument("--workdir", help="工作目錄（預設：目前目錄）")
    p.add_argument("--mode", choices=list(MODES) + list(MODE_ALIASES))
    p.add_argument("--base-url")
    p.add_argument("--model")
    p.add_argument("--api-key")
    p.add_argument("--continue", dest="cont", action="store_true", help="接續這個工作目錄最近一段對話")
    p.add_argument("--resume", metavar="ID", help="接續指定的對話存檔")
    p.add_argument("--no-thinking", action="store_true", help="不顯示模型思考內容")
    return p.parse_args(argv)


def build(args: argparse.Namespace, console: Console) -> tuple[AgentContext, Session, Config]:
    load_env()
    cfg = Config.from_env()
    if args.workdir:
        cfg.workdir = Path(args.workdir).expanduser().resolve()
    cfg.base_url = normalize_base_url(args.base_url) if args.base_url else cfg.base_url
    cfg.model = args.model or cfg.model
    cfg.api_key = args.api_key or cfg.api_key
    if args.no_thinking:
        cfg.show_thinking = False

    settings = load_settings(cfg.workdir)
    for err in settings.errors:
        console.print(Text(f"設定檔讀取失敗：{err}", style="red"))
    mode = normalize_mode(args.mode or (settings.default_mode if not args.mode and cfg.mode == "default"
                                         and settings.default_mode else cfg.mode))
    perms = PermissionEngine.from_strings(cfg.workdir, mode, settings.allow, settings.ask, settings.deny)
    perms.local_settings = local_settings_path(cfg.workdir)
    model = OpenAIModel(base_url=cfg.base_url, api_key=cfg.api_key, model=cfg.model,
                        temperature=cfg.temperature, max_concurrency=cfg.max_concurrent_model_calls)
    if mode == "auto":
        # auto 模式：本來要詢問的呼叫交給一個獨立、單並行的分類器模型判定（見 classifier.py）
        from .classifier import PermissionClassifier
        classifier_model = OpenAIModel(base_url=cfg.base_url, api_key=cfg.api_key,
                                       model=cfg.classifier_model or cfg.model,
                                       temperature=0.0, max_concurrency=1)
        perms.classifier = PermissionClassifier(classifier_model, timeout=cfg.classifier_timeout)
        perms.classifier_fail_limit = cfg.classifier_fail_limit
        perms.classifier_retry_after = cfg.classifier_retry_after
    compaction = CompactionConfig.for_window(cfg.context_tokens, cfg.compact_clear_tokens,
                                             cfg.compact_summary_tokens, cfg.max_query_tokens)
    ctx = AgentContext(workdir=cfg.workdir, model=model, permissions=perms, max_turns=cfg.max_turns,
                       compaction=compaction, language=cfg.language)
    ctx.use_project(ProjectContext.load(cfg.workdir, max_instruction_chars=cfg.instruction_max_chars,
                                        max_memory_index_lines=cfg.memory_index_max_lines))
    for err in ctx.project.errors:
        console.print(Text(f"Skill 讀取問題：{err}", style="yellow"))
    ctx.use_tasks(TaskStore.for_workdir(cfg.workdir, cfg.task_list), cfg.task_reminder_turns)
    if perms.classifier is not None:
        # 分類器的 token 也算進帳本（/usage 會多一列 classifier）
        perms.classifier.on_usage = lambda p, c: ctx.usage.call("classifier", p, c)
    ctx.enable_subagents(cfg.subagent_max_turns)
    if cfg.worktrees:
        ctx.use_worktrees(WorktreeManager(cfg.workdir))
    if cfg.browser:
        ctx.use_browser(BrowserSession(PlaywrightBackend(headless=cfg.browser_headless)))
    ctx.hooks.load_settings(settings.hooks)
    for err in ctx.hooks.errors:
        console.print(Text(f"hook 設定錯誤：{err}", style="red"))
    if args.resume:
        session = Session.load(cfg.workdir, args.resume)
    elif args.cont:
        session = Session.latest(cfg.workdir)
    else:
        session = Session.create(cfg.workdir)
    return ctx, session, cfg


class InputRouter:
    """唯一讀 stdin 的地方（一個 daemon 執行緒）。

    有人在等權限回答時，下一行交給它；否則放進 prompts 佇列當成下一個使用者提示。
    這樣 lead 等輸入的同時，團隊成員也能跳出權限詢問，不會兩邊搶同一行輸入。
    """

    def __init__(self, console: Console):
        self.console = console
        self.prompts: asyncio.Queue[str | None] = asyncio.Queue()
        self._waiters: list[asyncio.Future[str]] = []
        self._held: list[str] = []   # 中途打的斜線指令：先收著，等這次請求結束再執行
        self._loop: asyncio.AbstractEventLoop | None = None
        self.eof = False

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        while True:
            try:
                line: str | None = input()
            except BaseException:  # noqa: BLE001  EOFError / KeyboardInterrupt
                line = None
            try:
                self._loop.call_soon_threadsafe(self._deliver, line)
            except RuntimeError:
                return  # 事件迴圈已關閉
            if line is None:
                return

    def _deliver(self, line: str | None) -> None:
        if line is None:
            self.eof = True
            for fut in self._waiters:
                if not fut.done():
                    fut.set_exception(EOFError())
            self._waiters.clear()
            self.prompts.put_nowait(None)
            return
        while self._waiters:
            fut = self._waiters.pop(0)
            if not fut.done():
                fut.set_result(line)
                return
        self.prompts.put_nowait(line)

    async def ask(self, prompt: str) -> str:
        """權限詢問用：印出提示並拿下一行。"""
        if self.eof:
            raise EOFError
        self.console.print(prompt, end="")
        fut = asyncio.get_running_loop().create_future()
        self._waiters.append(fut)
        return await fut

    async def next_prompt(self) -> str:
        line = await self.prompts.get()
        if line is None:
            raise EOFError
        return line

    def drain_steer(self) -> list[str]:
        """非阻塞取出已經打進來、還沒被讀走的輸入，當成這次請求的中途指示。

        給 `AgentContext.steer` 用，所以必須非阻塞，而且不能吞掉 EOF 記號（None）——
        原樣放回，主迴圈才會照常結束。
        斜線指令不注入模型（那是 CLI 要做的事），先收進 `_held`，等這次請求結束再執行。
        """
        out: list[str] = []
        eof_marker = False
        while True:
            try:
                line = self.prompts.get_nowait()
            except asyncio.QueueEmpty:
                break
            if line is None:
                eof_marker = True
                break
            line = line.strip()
            if not line:
                continue
            if line.startswith("/"):
                self._held.append(line)
                continue
            out.append(line)
        if eof_marker:
            self.prompts.put_nowait(None)
        return out

    def take_held(self) -> list[str]:
        """取出跑到一半時打進來的斜線指令（這次請求結束後依序執行）。"""
        out, self._held = self._held, []
        return out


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
    except Exception:  # noqa: BLE001
        pass
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def make_permission_prompt(console: Console, renderer: Renderer, router: InputRouter):
    lock = asyncio.Lock()  # 多個 agent 同時詢問時依序問

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        async with lock:
            renderer.end_stream()
            who = "" if req.agent == "lead" else f"[{req.agent}] "
            console.print(Text(f"  {who}{req.tool}({fmt_args(req.args)})", style="yellow"), soft_wrap=True)
            can_always = bool(req.suggestion)
            if can_always:
                where = "寫進 .agent/settings.local.json，之後都不再問" if req.persist else "本次對話有效"
                console.print(Text(f"  [a] 會一律允許：{', '.join(req.suggestion)}（{where}）", style="dim"), soft_wrap=True)
            choices = "\\[y]是 / \\[a]一律允許 / \\[n]否（可接理由）" if can_always else "\\[y]是 / \\[n]否（可接理由）"
            while True:
                try:
                    ans = (await router.ask(f"  允許？ {choices}: ")).strip()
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


async def amain(argv=None) -> int:
    args = parse_args(argv)
    setup_windows_console()
    console = Console(highlight=False)
    if args.init:
        path, created = init_user_env()
        console.print(f"{'已建立' if created else '已存在，未覆寫'}：{path}")
        console.print("用文字編輯器打開它，填好 OPENAI_BASE_URL（和需要的話 OPENAI_API_KEY）後執行 giga。")
        return 0
    try:
        ctx, session, cfg = build(args, console)
    except (FileNotFoundError, ValueError) as e:
        console.print(Text(str(e), style="red"))
        return 2
    renderer = Renderer(console, show_thinking=cfg.show_thinking, window=cfg.context_tokens,
                        context_fn=lambda: context_estimate(ctx, session))
    name = await ctx.model.resolve_name()
    served = await ctx.model.probe_context_window()
    if served and served != cfg.context_tokens:
        console.print(Text(f"注意：AGENT_CONTEXT_TOKENS={cfg.context_tokens}，但伺服器回報的上下文視窗是 {served}。"
                           "請把 .env 改成和 Strata --context 一致。", style="yellow"))
        if served < cfg.context_tokens:   # 以較小的值計算壓縮門檻，避免先撞到伺服器上限
            cfg.context_tokens = served
            ctx.compaction = CompactionConfig.for_window(served, cfg.compact_clear_tokens,
                                                         cfg.compact_summary_tokens, cfg.max_query_tokens)

    source = "resume" if (args.resume or args.cont) else "startup"
    if args.prompt:
        for e in await session_start(ctx, session, source):
            renderer.handle(e)
        done = await run_once(args.prompt, ctx, session, renderer, None)
        for e in await session_end(ctx, session, "exit"):
            renderer.handle(e)
        await ctx.aclose()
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
    for e in await session_start(ctx, session, source):
        renderer.handle(e)
    router = InputRouter(console)
    router.start()
    can_use_tool = make_permission_prompt(console, renderer, router)
    team = None
    if cfg.team:
        team = Team(ctx, session, can_use_tool, max_members=cfg.team_max_members, on_event=renderer.handle)
        ctx.use_team(team)
    app = App(console=console, ctx=ctx, session=session, renderer=renderer, cfg=cfg, team=team)
    # 只有 lead 掛中途指示：成員與子 agent 的 ctx 各自建立，不共用這個佇列。
    ctx.steer = router.drain_steer

    interactive_tty = sys.stdin.isatty()
    _invalidate_tasks = lambda: None  # noqa: E731
    if interactive_tty:
        task_cache: list | None = None

        def _get_tasks() -> list | None:
            nonlocal task_cache
            if app.ctx.tasks is None:
                return None
            if task_cache is None:
                try:
                    task_cache = app.ctx.tasks.list()
                except Exception:  # noqa: BLE001
                    task_cache = []
            return task_cache

        def _invalidate_tasks() -> None:
            nonlocal task_cache
            task_cache = None

        _orig_handle = renderer.handle

        def _handle_with_cache(e: ev.Event) -> None:
            if isinstance(e, ev.TaskChanged):
                _invalidate_tasks()
            _orig_handle(e)

        renderer.handle = _handle_with_cache
        if team is not None:
            team.on_event = renderer.handle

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

        renderer.status_fn = _build_status

    async def run_prompt(text: str) -> None:
        """跑一次使用者請求。Ctrl-C 只中斷這次請求，不結束整個 CLI。"""
        task = asyncio.create_task(run_once(text, ctx, session, renderer, can_use_tool))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cur = asyncio.current_task()
            if cur is not None:
                cur.uncancel()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            console.print(Text("· 已中斷", style="dim"))

    async def run_command(text: str) -> bool:
        """執行一條斜線指令。回傳 True 表示要結束互動迴圈。"""
        nonlocal session
        app.session = session          # 指令可能換掉對話（/new、/resume）
        res = await dispatch(text, app)
        session = app.session
        if res.exit:
            return True
        if res.run_prompt:             # 當成一次正常請求跑（走事件流，可 Ctrl-C）
            await run_prompt(res.run_prompt)
        return False

    try:
        while True:
            if interactive_tty:
                app.session = session
                _invalidate_tasks()
                renderer.print_status(inline=False)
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
            task = asyncio.create_task(run_once(line, ctx, session, renderer, can_use_tool))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cur = asyncio.current_task()
                if cur is not None:
                    cur.uncancel()  # Ctrl-C 只中斷這次請求，不結束整個 CLI
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                console.print(Text("· 已中斷", style="dim"))
            # 跑到一半打進來的斜線指令：注入模型沒有意義，等這次請求結束（或被中斷）後依序執行
            quitting = False
            for held in router.take_held():
                console.print(Text(f"· 執行你剛才排的指令 {held}", style="dim"))
                if await run_command(held):
                    quitting = True
                    break
            if quitting:
                break
    finally:
        if team is not None:
            await team.shutdown()
        for e in await session_end(ctx, session, "exit"):
            renderer.handle(e)
        await ctx.aclose()
    return 0


def main(argv=None) -> None:
    try:
        sys.exit(asyncio.run(amain(argv)))
    except KeyboardInterrupt:
        sys.exit(130)
