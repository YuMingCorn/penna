"""互動模式的前置斜線指令（/help 列出的那些）。

抽成獨立模組是為了能在測試裡直接呼叫，不必起整個 CLI。
每個指令回傳 Result：
  exit=True      → CLI 結束迴圈
  run_prompt=... → CLI 把這句當成一次使用者請求跑（走正常事件流，可 Ctrl-C 中斷）
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from rich.console import Console
from rich.text import Text

from .compact import estimate_tokens
from .loop import AgentContext, compact_now, session_start
from .permissions import normalize_mode, parse_rule
from .render import Renderer
from .session import Session, sessions_dir


@dataclass
class App:
    """指令能看到的一切（CLI 建好後交進來）。"""
    console: Console
    ctx: AgentContext
    session: Session
    renderer: Renderer
    cfg: object = None
    team: object = None

    def _set_session(self, s: Session) -> None:
        self.session = s


@dataclass
class Result:
    exit: bool = False
    run_prompt: str = ""


# ---- 指令表（/help 由它產生，不會忘記同步）--------------------------------

@dataclass
class Cmd:
    name: str
    args: str
    desc: str
    group: str = "general"


COMMANDS: list[Cmd] = [
    Cmd("/help", "", "顯示說明", "general"),
    Cmd("/exit", "", "離開（也可按 Ctrl-D）", "general"),
    Cmd("/plan", "[需求]", "切到 plan 模式並請模型提出計畫（唯讀，不動檔案）", "plan"),
    Cmd("/build", "[指示]", "離開 plan 模式，請模型照剛才的計畫實作", "plan"),
    Cmd("/tasks", "", "列出任務清單", "plan"),
    Cmd("/usage", "", "token 用量與上下文使用率（別名 /tokens）", "info"),
    Cmd("/status", "", "目前模型、模式、上下文、團隊等狀態", "info"),
    Cmd("/context", "", "列出專案說明檔、Skill、記憶", "info"),
    Cmd("/session", "", "顯示對話存檔位置", "info"),
    Cmd("/sessions", "", "列出這個工作目錄的對話存檔", "session"),
    Cmd("/new", "", "展開新對話（保留舊存檔）", "session"),
    Cmd("/resume", "<id>", "接續指定的對話存檔", "session"),
    Cmd("/clear", "", "清空目前對話的上下文", "session"),
    Cmd("/compact", "[指示]", "立刻摘要壓縮目前對話", "session"),
    Cmd("/mode", "<模式>", "切換權限模式：default | acceptEdits | plan | bypass", "perm"),
    Cmd("/permissions", "", "列出權限模式與 allow / ask / deny 規則", "perm"),
    Cmd("/allow", "<規則>", "本次對話一律允許，例：/allow Bash(git *)", "perm"),
    Cmd("/deny", "<規則>", "本次對話一律拒絕，例：/deny Bash(rm *)", "perm"),
    Cmd("/tools", "", "列出已註冊的工具", "perm"),
    Cmd("/model", "[名稱]", "顯示或切換模型", "config"),
    Cmd("/thinking", "", "切換是否顯示模型思考", "config"),
    Cmd("/language", "[語言]", "顯示或切換思考／回覆語言（留空 = 關閉）", "config"),
    Cmd("/hooks", "", "列出已載入的 hooks", "config"),
    Cmd("/team", "", "列出團隊成員與狀態", "config"),
    Cmd("/worktrees", "", "列出任務的 worktree", "config"),
]

HELP_TITLE = "指令："
CTRL_NOTE = "Ctrl-C  中斷目前這次請求"


def print_help(console: Console) -> None:
    """用 Rich 表格排版，避免中文全形字元讓字串對齊跑掉。"""
    from rich.table import Table

    console.print(HELP_TITLE)
    table = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0), expand=False)
    table.add_column(no_wrap=True, style="bold")
    table.add_column(no_wrap=True, style="dim")
    table.add_column(no_wrap=True)
    for c in COMMANDS:
        table.add_row(Text(c.name, style="bold"), Text(c.args, style="dim"), Text(c.desc))
    console.print(table)
    console.print(CTRL_NOTE)


def help_text() -> str:
    """純文字版（測試用，也給 /help 之外的場合）。"""
    lines = [HELP_TITLE]
    for c in COMMANDS:
        lines.append(f"{c.name} {c.args}".strip() + "  " + c.desc)
    lines.append(CTRL_NOTE)
    return "\n".join(lines)


def _k(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _pct(a: int, b: int) -> str:
    return f"{(a * 100 // b)}%" if b else "-"


def _bar(a: int, b: int, width: int = 20) -> str:
    if b <= 0:
        return ""
    filled = min(width, max(0, round(a * width / b)))
    return "█" * filled + "·" * (width - filled)


def context_estimate(ctx: AgentContext, session: Session) -> int:
    """目前上下文大小：純估計，與「上次伺服器回報 + 之後新增」取大（同 loop._Tokens 的算法）。"""
    msgs = session.model_messages()
    est = estimate_tokens([{"role": "system", "content": ctx.system_prompt()}] + msgs)
    reported = ctx.usage.last_prompt_tokens
    if reported:
        est = max(est, reported)
    return est


# ---- 各指令 --------------------------------------------------------------

def cmd_usage(app: App, args: str) -> Result:
    ctx, session, c = app.ctx, app.session, app.console
    window = getattr(app.cfg, "context_tokens", 0) or 0
    cur = context_estimate(ctx, session)
    comp = ctx.compaction
    c.print(f"[bold]上下文[/bold] {_k(cur)} / {_k(window)} tokens（{_pct(cur, window)}） {_bar(cur, window)}")
    c.print(Text(f"  壓縮門檻：清除舊工具輸出 ≥ {_k(comp.clear_at)}，摘要對話 ≥ {_k(comp.summarize_at)}"
                 f"；已壓縮 {ctx.usage.compactions} 次", style="dim"))
    if ctx.usage.last_prompt_tokens:
        c.print(Text(f"  上次伺服器回報 prompt_tokens：{ctx.usage.last_prompt_tokens}", style="dim"))
    t = ctx.usage.totals()
    c.print(f"[bold]本會話[/bold] {t['requests']} 次請求 · {t['turns']} 輪 · {t['calls']} 次模型呼叫 · "
            f"{t['tool_calls']} 次工具")
    c.print(f"  輸入 {_k(t['prompt_tokens'])} + 輸出 {_k(t['completion_tokens'])} = "
            f"[bold]{_k(t['total_tokens'])}[/] tokens")
    last = ctx.usage.last_request
    if last:
        c.print(Text(f"  最近一次請求：{_k(last['prompt_tokens'])} in / {_k(last['completion_tokens'])} out · "
                     f"{last['turns']} 輪 · {last['stop_reason']}", style="dim"))
    if len(ctx.usage.by_agent) > 1:
        c.print("[bold]依 agent[/bold]")
        for name, u in sorted(ctx.usage.by_agent.items()):
            c.print(f"  {name:<14} {_k(u.prompt_tokens)} in / {_k(u.completion_tokens)} out · "
                    f"{u.calls} 次呼叫 · {u.turns} 輪", soft_wrap=True)
    return Result()


def _kv_table(rows: list[tuple[str, str]]):
    """兩欄表格：中文全形字元不會讓對齊跑掉。"""
    from rich.table import Table

    t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0), expand=False)
    t.add_column(no_wrap=True, style="dim")
    t.add_column(no_wrap=True)
    for k, v in rows:
        t.add_row(Text(k, style="dim"), Text(str(v)))
    return t


def cmd_status(app: App, args: str) -> Result:
    ctx, c = app.ctx, app.console
    window = getattr(app.cfg, "context_tokens", 0) or 0
    cur = context_estimate(ctx, app.session)
    client = getattr(ctx.model, "client", None)
    rows = [
        ("模型", ctx.model.name or "(未設定)"),
        ("服務位址", str(client.base_url) if client else str(getattr(app.cfg, "base_url", ""))),
        ("權限模式", ctx.permissions.mode),
        ("工作目錄", str(ctx.workdir)),
        ("對話", f"{app.session.id}（{len(app.session.messages)} 則訊息）"),
        ("上下文", f"{_k(cur)} / {_k(window)} tokens（{_pct(cur, window)}）"),
        ("思考語言", ctx.language or "（未設定，用模型預設）"),
        ("工具", f"{len(ctx.tools.names())} 個"),
        ("專案說明檔 / Skill", f"{len(ctx.project.instructions)} / {len(ctx.project.skills)}"
         if ctx.project else "0 / 0"),
        ("hook", f"{ctx.hooks.count()} 個"),
        ("任務", f"{ctx.tasks.open_count()} 個未完成" if ctx.tasks else "無"),
        ("團隊成員", f"{len(app.team.members)} 個" if app.team else "（關閉）"),
    ]
    c.print(_kv_table(rows))
    return Result()


def cmd_sessions(app: App, args: str) -> Result:
    c = app.console
    d = sessions_dir(app.ctx.workdir)
    files = sorted((p for p in d.glob("*.jsonl") if "." not in p.stem), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        c.print("這個工作目錄還沒有對話存檔")
        return Result()
    c.print(f"對話存檔（{d}）：")
    for p in files[:20]:
        mark = "← 目前" if p.stem == app.session.id else ""
        when = time.strftime("%m-%d %H:%M", time.localtime(p.stat().st_mtime))
        size = p.stat().st_size
        c.print(f"  {p.stem:<28} {when}  {size / 1024:.0f} KB  {mark}", soft_wrap=True)
    if len(files) > 20:
        c.print(Text(f"  … 只列最近 20 個（共 {len(files)} 個）", style="dim"))
    c.print(Text("接續：/resume <id>", style="dim"))
    return Result()


async def _switch_session(app: App, new: Session, source: str) -> Result:
    if app.team is not None and getattr(app.team, "members", None):
        app.console.print(Text("注意：團隊成員仍指向舊對話", style="yellow"))
    app._set_session(new)
    app.ctx.hook_context = ""
    for e in await session_start(app.ctx, new, source):
        app.renderer.handle(e)
    app.console.print(f"目前對話：{new.id}（{len(new.messages)} 則訊息）  {new.path}", soft_wrap=True)
    return Result()


async def cmd_new(app: App, args: str) -> Result:
    app.ctx.usage.reset()
    return await _switch_session(app, Session.create(app.ctx.workdir, persist=app.session.persist), "startup")


async def cmd_clear(app: App, args: str) -> Result:
    app.session.replace([])
    app.ctx.usage.reset()
    app.console.print("已清空目前對話的上下文（存檔仍保留在舊的 compact 紀錄之前）")
    return Result()


async def cmd_resume(app: App, args: str) -> Result:
    if not args.strip():
        app.console.print(Text("用法：/resume <id>（/sessions 看清單）", style="red"))
        return Result()
    try:
        s = Session.load(app.ctx.workdir, args.strip())
    except FileNotFoundError as e:
        app.console.print(Text(str(e), style="red"))
        return Result()
    return await _switch_session(app, s, "resume")


async def cmd_compact(app: App, args: str) -> Result:
    if not app.session.messages:
        app.console.print("還沒有對話可以壓縮")
        return Result()
    async for e in compact_now(app.ctx, app.session, extra=args.strip()):
        app.renderer.handle(e)
    return Result()


def cmd_plan(app: App, args: str) -> Result:
    """切到 plan 模式（唯讀）並請模型規劃。"""
    prev = app.ctx.permissions.mode
    app.ctx.permissions.mode = "plan"
    app.console.print("已切到 plan 模式（只讀；寫入類工具會被擋下）")
    ask = args.strip() or "根據目前對話的脈絡，提出接下來的執行計畫。"
    return Result(run_prompt=(
        f"(I switched to plan mode. Investigate read-only, then present a concrete plan for: {ask}\n"
        "Number the steps, list the files you will touch, and call out risks and verification steps. "
        "Do not modify anything yet — wait for the user to approve with /build.)"
    ))


def cmd_build(app: App, args: str) -> Result:
    """離開 plan 模式，請模型照計畫實作。"""
    if app.ctx.permissions.mode == "plan":
        app.ctx.permissions.mode = "default"
        app.console.print("已切回 default 模式（寫入類工具會再詢問）")
    ask = args.strip() or "照你剛才提出的計畫實作，做完一步就簡短回報一次。"
    return Result(run_prompt=ask)


def cmd_mode(app: App, args: str) -> Result:
    try:
        app.ctx.permissions.mode = normalize_mode(args.strip())
    except ValueError as e:
        app.console.print(Text(str(e), style="red"))
        return Result()
    app.console.print(f"權限模式：{app.ctx.permissions.mode}")
    return Result()


def cmd_permissions(app: App, args: str) -> Result:
    p, c = app.ctx.permissions, app.console
    c.print(f"權限模式：{p.mode}")
    for label, rules in (("allow", p.allow), ("本次對話 allow", p.session_allow),
                         ("ask", p.ask), ("deny", p.deny)):
        c.print(f"  {label}：", end="")
        c.print((Text("、".join(str(r) for r in rules)) if rules else Text("無", style="dim")), soft_wrap=True)
    if p.local_settings:
        c.print(Text(f"「一律允許」寫入：{p.local_settings}", style="dim"))
    c.print(Text("新增規則：/allow Bash(git *) 或 /deny Edit(src/**)", style="dim"))
    return Result()


def cmd_allow(app: App, args: str) -> Result:
    try:
        rule = parse_rule(args.strip())
    except ValueError as e:
        app.console.print(Text(str(e), style="red"))
        return Result()
    app.ctx.permissions.session_allow.append(rule)
    app.console.print(f"本次對話一律允許：{rule}")
    return Result()


def cmd_deny(app: App, args: str) -> Result:
    try:
        rule = parse_rule(args.strip())
    except ValueError as e:
        app.console.print(Text(str(e), style="red"))
        return Result()
    app.ctx.permissions.deny.append(rule)
    app.console.print(f"本次對話一律拒絕：{rule}")
    return Result()


def cmd_tools(app: App, args: str) -> Result:
    c = app.console
    tools = sorted(app.ctx.tools.tools.values(), key=lambda t: t.name)
    c.print(f"工具（{len(tools)} 個）：")
    for t in tools:
        flag = "唯讀" if t.read_only else t.kind
        c.print(f"  {t.name:<20} {flag:<8} {t.description.splitlines()[0][:70]}", soft_wrap=True)
    return Result()


async def cmd_model(app: App, args: str) -> Result:
    if not args.strip():
        app.console.print(f"目前模型：{app.ctx.model.name or '(未設定)'}")
        return Result()
    app.ctx.model.name = args.strip()
    resolve = getattr(app.ctx.model, "resolve_name", None)   # 測試用的假模型可能沒實作
    name = await resolve() if resolve else app.ctx.model.name
    app.console.print(f"已切換模型：{name}")
    return Result()


def cmd_language(app: App, args: str) -> Result:
    if not args.strip():
        app.console.print(f"思考／回覆語言：{app.ctx.language or '（未設定，用模型預設）'}")
        return Result()
    app.ctx.language = args.strip()
    app.console.print(f"思考／回覆語言：{app.ctx.language}（下一輪起生效；/language '' 關閉）")
    return Result()


def cmd_context(app: App, args: str) -> Result:
    c, p = app.console, app.ctx.project
    c.print("專案說明檔（優先度由低到高）：" + ("" if p.instructions else "無"))
    for f in p.instructions:
        c.print(f"  {f.path}  ({len(f.text)} 字)", soft_wrap=True)
    c.print("Skill：" + ("" if p.skills else "無"))
    for sk in p.skills.values():
        c.print(f"  {sk.name} — {sk.description}", soft_wrap=True)
    for scope, d in p.memory_dirs.items():
        n = len([x for x in d.glob("*.md") if x.name != "MEMORY.md"]) if d.is_dir() else 0
        c.print(f"記憶（{scope}）：{n} 個主題  {d}", soft_wrap=True)
    c.print(f"hook：{app.ctx.hooks.count()} 個（/hooks 查看）")
    return Result()


def cmd_hooks(app: App, args: str) -> Result:
    c = app.console
    if not app.ctx.hooks.specs:
        c.print("沒有設定任何 hook")
    for spec in app.ctx.hooks.specs:
        m = f"[{spec.matcher}] " if spec.matcher else ""
        c.print(f"  {spec.event:<17} {m}{spec.name}  ({spec.source})", soft_wrap=True)
    return Result()


def cmd_team(app: App, args: str) -> Result:
    c = app.console
    if app.team is None:
        c.print("團隊功能已關閉（AGENT_TEAM=false）")
    elif not app.team.members:
        c.print("還沒有團隊成員")
    for m in (app.team.members.values() if app.team else []):
        wait = "  [等 lead 核准計畫]" if m.awaiting_plan else ""
        c.print(f"  {m.name:<12} {m.state:<9} {m.role}{wait}", soft_wrap=True)
    return Result()


def cmd_worktrees(app: App, args: str) -> Result:
    c = app.console
    wts = app.ctx.worktrees.list() if app.ctx.worktrees else []
    if app.ctx.worktrees is None:
        c.print("worktree 功能已關閉（AGENT_WORKTREES=false）")
    elif not wts:
        c.print("沒有任務 worktree" + ("" if app.ctx.worktrees.is_git() else "（工作目錄不是 git repo）"))
    for w in wts:
        c.print(f"  #{w.task_id:<4} {w.branch:<20} {w.path}", soft_wrap=True)
    return Result()


def cmd_tasks(app: App, args: str) -> Result:
    app.console.print(app.ctx.tasks.render(), soft_wrap=True)
    return Result()


def cmd_session(app: App, args: str) -> Result:
    app.console.print(str(app.session.path), soft_wrap=True)
    return Result()


def cmd_thinking(app: App, args: str) -> Result:
    app.renderer.show_thinking = not app.renderer.show_thinking
    app.console.print(f"顯示思考：{'開' if app.renderer.show_thinking else '關'}")
    return Result()


ALIASES = {"/quit": "/exit", "/q": "/exit", "/tokens": "/usage", "/cost": "/usage", "/perm": "/permissions",
           "/rules": "/permissions", "/ls-sessions": "/sessions"}

HANDLERS = {
    "/usage": cmd_usage, "/status": cmd_status, "/sessions": cmd_sessions, "/new": cmd_new,
    "/clear": cmd_clear, "/resume": cmd_resume, "/compact": cmd_compact, "/plan": cmd_plan,
    "/build": cmd_build, "/mode": cmd_mode, "/permissions": cmd_permissions, "/allow": cmd_allow,
    "/deny": cmd_deny, "/tools": cmd_tools, "/model": cmd_model, "/language": cmd_language,
    "/context": cmd_context, "/hooks": cmd_hooks, "/team": cmd_team, "/worktrees": cmd_worktrees,
    "/tasks": cmd_tasks, "/session": cmd_session, "/thinking": cmd_thinking,
}


async def dispatch(line: str, app: App) -> Result:
    """跑一行指令。回傳 Result（exit / run_prompt 由 CLI 處理）。"""
    cmd, _, rest = line.partition(" ")
    cmd = ALIASES.get(cmd.lower(), cmd.lower())
    if cmd in ("/exit", "/quit"):
        return Result(exit=True)
    if cmd == "/help":
        print_help(app.console)
        return Result()
    fn = HANDLERS.get(cmd)
    if fn is None:
        app.console.print(Text(f"未知指令 {cmd}，/help 看說明", style="red"))
        return Result()
    out = fn(app, rest)
    if hasattr(out, "__await__"):
        out = await out
    return out
