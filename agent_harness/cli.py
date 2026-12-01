"""終端機介面：giga（或 python -m agent_harness）

互動模式下的指令：/help /exit /mode <模式> /thinking /session
-p "提示" 為單次執行（需要確認的工具一律拒絕，可搭配 --mode acceptEdits / bypass）。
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
from .compact import CompactionConfig
from .context import ProjectContext
from .tasks import TaskStore
from .team import Team
from .worktree import WorktreeManager
from .tools.browser import BrowserSession, PlaywrightBackend
from .config import Config, init_user_env, load_env, normalize_base_url, user_env_path
from .loop import AgentContext, PermissionResult, compact_now, query, session_end, session_start
from .model import OpenAIModel
from .permissions import MODES, PermissionEngine, normalize_mode
from .render import Renderer, fmt_args
from .session import Session
from .settings import load_settings, local_settings_path
from .tools.shell import current_shell

HELP = """/help              顯示說明
/exit              離開（也可按 Ctrl-D）
/mode <模式>       切換權限模式：default | acceptEdits | plan | bypass
/thinking          切換是否顯示模型思考
/session           顯示對話存檔位置
/compact           立刻把目前對話摘要壓縮（上下文太長、模型變慢時用）
/hooks             列出已載入的 hooks
/context           列出已載入的專案說明檔、Skill、記憶
/tasks             列出任務清單
/team              列出團隊成員與狀態
/worktrees         列出任務的 worktree
Ctrl-C             中斷目前這次請求"""


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="giga", description="仿 Claude Code 的本地 coding agent（在目前目錄工作）")
    p.add_argument("--version", action="version", version=f"giga {__version__}")
    p.add_argument("--init", action="store_true", help="建立使用者設定檔 ~/.giga/.env 後結束")
    p.add_argument("-p", "--print", dest="prompt", help="單次執行這個提示後結束")
    p.add_argument("--workdir", help="工作目錄（預設：目前目錄）")
    p.add_argument("--mode", choices=list(MODES) + ["bypassPermissions"])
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
    compaction = CompactionConfig.for_window(cfg.context_tokens, cfg.compact_clear_tokens,
                                             cfg.compact_summary_tokens, cfg.max_query_tokens)
    ctx = AgentContext(workdir=cfg.workdir, model=model, permissions=perms, max_turns=cfg.max_turns,
                       compaction=compaction, language=cfg.language)
    ctx.use_project(ProjectContext.load(cfg.workdir, max_instruction_chars=cfg.instruction_max_chars,
                                        max_memory_index_lines=cfg.memory_index_max_lines))
    for err in ctx.project.errors:
        console.print(Text(f"Skill 讀取問題：{err}", style="yellow"))
    ctx.use_tasks(TaskStore.for_workdir(cfg.workdir, cfg.task_list), cfg.task_reminder_turns)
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
    renderer = Renderer(console, show_thinking=cfg.show_thinking)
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
    try:
        while True:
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
                cmd, _, rest = line.partition(" ")
                if cmd in ("/exit", "/quit"):
                    break
                if cmd == "/help":
                    console.print(HELP)
                elif cmd == "/mode":
                    try:
                        ctx.permissions.mode = normalize_mode(rest.strip())
                        console.print(f"權限模式：{ctx.permissions.mode}")
                    except ValueError as e:
                        console.print(Text(str(e), style="red"))
                elif cmd == "/thinking":
                    renderer.show_thinking = not renderer.show_thinking
                    console.print(f"顯示思考：{'開' if renderer.show_thinking else '關'}")
                elif cmd == "/compact":
                    if not session.messages:
                        console.print("還沒有對話可以壓縮")
                    else:
                        async for e in compact_now(ctx, session):
                            renderer.handle(e)
                elif cmd == "/context":
                    p = ctx.project
                    console.print("專案說明檔（優先度由低到高）：" + ("" if p.instructions else "無"))
                    for f in p.instructions:
                        console.print(f"  {f.path}  ({len(f.text)} 字)", soft_wrap=True)
                    console.print("Skill：" + ("" if p.skills else "無"))
                    for sk in p.skills.values():
                        console.print(f"  {sk.name} — {sk.description}", soft_wrap=True)
                    for scope, d in p.memory_dirs.items():
                        n = len([x for x in d.glob("*.md") if x.name != "MEMORY.md"]) if d.is_dir() else 0
                        console.print(f"記憶（{scope}）：{n} 個主題  {d}", soft_wrap=True)
                    console.print(f"hook：{ctx.hooks.count()} 個（/hooks 查看）")
                elif cmd == "/tasks":
                    console.print(ctx.tasks.render(), soft_wrap=True)
                elif cmd == "/worktrees":
                    wts = ctx.worktrees.list() if ctx.worktrees else []
                    if ctx.worktrees is None:
                        console.print("worktree 功能已關閉（AGENT_WORKTREES=false）")
                    elif not wts:
                        console.print("沒有任務 worktree" + ("" if ctx.worktrees.is_git() else "（工作目錄不是 git repo）"))
                    for w in wts:
                        console.print(f"  #{w.task_id:<4} {w.branch:<20} {w.path}", soft_wrap=True)
                elif cmd == "/team":
                    if team is None:
                        console.print("團隊功能已關閉（AGENT_TEAM=false）")
                    elif not team.members:
                        console.print("還沒有團隊成員")
                    for m in (team.members.values() if team else []):
                        wait = "  [等 lead 核准計畫]" if m.awaiting_plan else ""
                        console.print(f"  {m.name:<12} {m.state:<9} {m.role}{wait}", soft_wrap=True)
                elif cmd == "/hooks":
                    if not ctx.hooks.specs:
                        console.print("沒有設定任何 hook")
                    for spec in ctx.hooks.specs:
                        m = f"[{spec.matcher}] " if spec.matcher else ""
                        console.print(f"  {spec.event:<17} {m}{spec.name}  ({spec.source})", soft_wrap=True)
                elif cmd == "/session":
                    console.print(str(session.path))
                else:
                    console.print(Text(f"未知指令 {cmd}，/help 看說明", style="red"))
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
