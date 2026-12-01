"""互動模式的前置斜線指令（/help 列出的那些）。

抽成獨立模組是為了能在測試裡直接呼叫，不必起整個 CLI。
每個指令回傳 Result：
  exit=True      → CLI 結束迴圈
  run_prompt=... → CLI 把這句當成一次使用者請求跑（走正常事件流，可 Ctrl-C 中斷）
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.console import Console, Group
from rich.text import Text

from ..context.compact import estimate_text, estimate_tokens
from ..cli.input_layer import Choice
from ..runtime.loop import AgentContext, compact_now, session_start
from ..permission.engine import MODES, MODE_LABELS, mode_table, normalize_mode, parse_rule
from ..cli.render import (Renderer, bar_style, data_table, fmt_k, fmt_n, fmt_pct, fmt_s, kv_table, section,
                     usage_bar)
from ..context.session import Session, sessions_dir


@dataclass
class App:
    """指令能看到的一切（CLI 建好後交進來）。"""
    console: Console
    ctx: AgentContext
    session: Session
    renderer: Renderer
    cfg: object = None
    team: object = None
    input_layer: Any = None

    def _set_session(self, s: Session) -> None:
        self.session = s


def _can_prompt(app: App) -> bool:
    """有互動輸入層（真實 TTY 或測試注入的假層）時回傳 True；非 TTY 維持原行為。"""
    layer = app.input_layer
    if layer is None:
        return False
    return bool(getattr(layer, "is_interactive_tty", True))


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
    Cmd("/menu", "", "開啟互動指令選單", "general"),
    Cmd("/exit", "", "離開（也可按 Ctrl-D）", "general"),
    Cmd("/plan", "[需求]", "切到 plan 模式並請模型提出計畫（唯讀，存檔至 .agent/plans/）", "plan"),
    Cmd("/build", "[指示]", "離開 plan 模式，自動建立檢查點並照計畫實作", "plan"),
    Cmd("/diff", "[stat]", "檢視目前工作區尚未 commit 的 git diff", "plan"),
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
    Cmd("/rewind", "[id]", "回溯工作區檔案到先前的檢查點快照（不動 git 歷史）", "session"),
    Cmd("/mode", "[模式]", "切換權限模式（不給參數＝列出六種模式）", "perm"),
    Cmd("/permissions", "", "列出權限模式與 allow / ask / deny 規則", "perm"),
    Cmd("/allow", "<規則>", "本次對話一律允許，例：/allow Bash(git *)", "perm"),
    Cmd("/deny", "<規則>", "本次對話一律拒絕，例：/deny Bash(rm *)", "perm"),
    Cmd("/tools", "", "列出已註冊的工具", "perm"),
    Cmd("/trust", "[add|remove]", "檢視或管理本專案資料夾的信任狀態（.agent/trust.json）", "perm"),
    Cmd("/model", "[名稱]", "顯示或切換模型", "config"),
    Cmd("/settings", "[ip|api-key|model] [值]", "檢視或設定 local 模型位址（IP/URL）、API key 與模型名稱", "config"),
    Cmd("/thinking", "", "切換是否顯示模型思考", "config"),
    Cmd("/language", "[語言]", "顯示或切換思考／回覆語言（留空 = 關閉）", "config"),
    Cmd("/hooks", "", "列出已載入的 hooks", "config"),
    Cmd("/mcp", "[status|reconnect]", "檢視或重新連線設定好的 MCP 伺服器", "config"),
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
    t = ctx.usage.totals()

    # 上下文區塊：數字 + 依佔比變色的條
    head = Text()
    head.append(f"{fmt_k(cur)} / {fmt_k(window)} tokens", style="bold")
    head.append(f"  {fmt_pct(cur, window)}", style=bar_style(cur / window) if window else "dim")
    head.append("  ")
    head.append_text(usage_bar(c, cur, window, width=min(30, max(12, c.width - 46))))
    rows = [
        ("壓縮門檻", f"清除舊工具輸出 ≥ {fmt_k(comp.clear_at)}，摘要對話 ≥ {fmt_k(comp.summarize_at)}"),
        ("已壓縮", f"{ctx.usage.compactions} 次"),
    ]
    if ctx.usage.last_prompt_tokens:
        rows.append(("上次回報", f"伺服器 prompt_tokens = {fmt_n(ctx.usage.last_prompt_tokens)}（上下文估計以它為錨）"))
    ctx_panel = section(c, "上下文", Group(head, kv_table(rows)),
                        subtitle=f"{fmt_k(window)} = AGENT_CONTEXT_TOKENS")

    # 本會話總量
    body = Text()
    body.append(f"{t['requests']} 次請求 · {t['turns']} 輪 · {t['calls']} 次模型呼叫 · {t['tool_calls']} 次工具\n",
                style="bold")
    body.append(f"輸入 {fmt_k(t['prompt_tokens'])} + 輸出 {fmt_k(t['completion_tokens'])} = ")
    body.append(f"{fmt_k(t['total_tokens'])} tokens", style="bold")
    if t["turns"]:
        body.append(f"   平均每輪 {fmt_k(t['prompt_tokens'] // t['turns'])} in", style="dim")
    last = ctx.usage.last_request
    if last:
        dur = fmt_s(last.get("duration_s"))
        body.append(f"\n最近一次：{fmt_k(last['prompt_tokens'])} in / {fmt_k(last['completion_tokens'])} out · "
                    f"{last['turns']} 輪 · {last['stop_reason']}" + (f" · {dur}" if dur else ""))
    body_panel = section(c, f"本會話（{ctx.agent_name} 與其他 agent 合計）", body)

    out = [ctx_panel, body_panel]
    if len(ctx.usage.by_agent) > 1:
        rows = []
        for name, u in sorted(ctx.usage.by_agent.items()):
            rows.append([name, fmt_k(u.prompt_tokens), fmt_k(u.completion_tokens),
                         fmt_k(u.prompt_tokens + u.completion_tokens), str(u.calls), str(u.turns),
                         str(u.tool_calls)])
        rows.append([Text("合計", style="bold"), Text(fmt_k(t["prompt_tokens"]), style="bold"),
                     Text(fmt_k(t["completion_tokens"]), style="bold"),
                     Text(fmt_k(t["total_tokens"]), style="bold"), Text(str(t["calls"]), style="bold"),
                     Text(str(t["turns"]), style="bold"), Text(str(t["tool_calls"]), style="bold")])
        table = data_table(["agent", "輸入", "輸出", "合計", "呼叫", "輪", "工具"], rows)
        out.append(section(c, "依 agent", table))
    for r in out:
        c.print(r)
    return Result()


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
        ("思考語言", ctx.language or "（未設定，用模型預設）"),
        ("工具", f"{len(ctx.tools.names())} 個"),
        ("專案說明檔 / Skill", f"{len(ctx.project.instructions)} / {len(ctx.project.skills)}"
         if ctx.project else "0 / 0"),
        ("hook", f"{ctx.hooks.count()} 個"),
        ("任務", f"{ctx.tasks.open_count()} 個未完成" if ctx.tasks else "無"),
        ("團隊成員", f"{len(app.team.members)} 個" if app.team else "（關閉）"),
    ]
    parts = [kv_table(rows)]
    # 上下文列用與 /usage、結束摘要同一條 bar（超過 70% 轉黃、90% 轉紅）
    head = Text()
    head.append(f"{fmt_k(cur)} / {fmt_k(window)} tokens", style="bold")
    head.append(f"  {fmt_pct(cur, window)}", style=bar_style(cur / window) if window else "dim")
    head.append("  ")
    head.append_text(usage_bar(c, cur, window, width=24))
    parts.append(section(c, "上下文", head,
                         subtitle=f"{fmt_k(window)} = AGENT_CONTEXT_TOKENS" if window else ""))
    c.print(Group(*parts))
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
    target = args.strip()
    if not target:
        if not _can_prompt(app):
            app.console.print(Text("用法：/resume <id>（/sessions 看清單）", style="red"))
            return Result()
        d = sessions_dir(app.ctx.workdir)
        files = sorted((p for p in d.glob("*.jsonl") if "." not in p.stem),
                       key=lambda p: p.stat().st_mtime, reverse=True)[:20]
        if not files:
            app.console.print("這個工作目錄還沒有對話存檔")
            return Result()
        choices = []
        for i, p in enumerate(files, 1):
            when = time.strftime("%m-%d %H:%M", time.localtime(p.stat().st_mtime))
            mark = "（目前）" if p.stem == app.session.id else ""
            choices.append(Choice(str(i), p.stem, f"{when}  {p.stat().st_size / 1024:.0f} KB{mark}", value=p.stem))
        try:
            target = (await app.input_layer.ask_choice("選擇要接續的對話存檔：", choices)).strip()
        except EOFError:
            return Result()
        if not target:
            return Result()
    try:
        s = Session.load(app.ctx.workdir, target)
    except FileNotFoundError as e:
        app.console.print(Text(str(e), style="red"))
        return Result()
    return await _switch_session(app, s, "resume")


async def cmd_compact(app: App, args: str) -> Result:
    if not app.session.messages:
        app.console.print("還沒有對話可以壓縮")
        return Result()
    extra = args.strip()
    if not extra and _can_prompt(app):
        choices = [
            Choice("1", "標準摘要壓縮", "使用預設壓縮方式", value=""),
            Choice("2", "保留檔案路徑與修改細節", value="保留所有檔案路徑與修改細節"),
            Choice("3", "保留測試與錯誤訊息", value="保留測試結果與錯誤訊息"),
            Choice("4", "自訂指示", "自行輸入額外壓縮指示", value="__custom__"),
        ]
        try:
            picked = (await app.input_layer.ask_choice("選擇壓縮方式：", choices, default="1",
                                                       allow_free_text=True)).strip()
        except EOFError:
            return Result()
        if picked == "__custom__":
            try:
                extra = (await app.input_layer.ask_text("輸入壓縮指示（可留空）：", default="")).strip()
            except EOFError:
                return Result()
        else:
            extra = picked
    async for e in compact_now(app.ctx, app.session, extra=extra):
        app.renderer.handle(e)
    return Result()


def _plan_path(app: App) -> Path:
    return app.ctx.workdir / ".agent" / "plans" / f"{app.session.id}.md"


def cmd_plan(app: App, args: str) -> Result:
    """切到 plan 模式（唯讀）並請模型規劃，結果可持久化到 .agent/plans/<session>.md。"""
    prev = app.ctx.permissions.mode
    app.ctx.permissions.pre_plan_mode = prev
    app.ctx.permissions.mode = "plan"
    plan_file = _plan_path(app)
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    ask = args.strip() or "根據目前對話的脈絡，提出接下來的執行計畫。"
    if not plan_file.exists():
        plan_file.write_text(f"# Plan ({app.session.id})\n\nRequest: {ask}\n", encoding="utf-8")
    app.console.print(f"已切到 plan 模式（只讀；計畫檔：{plan_file}）")
    return Result(run_prompt=(
        f"(I switched to plan mode. Investigate read-only, then present a concrete plan for: {ask}\n"
        "Number the steps, list the files you will touch, and call out risks and verification steps. "
        "Do not modify anything yet — wait for the user to approve with /build.)"
    ))


async def cmd_build(app: App, args: str) -> Result:
    """離開 plan 模式，自動拍一張 pre-build 檢查點並照計畫實作。"""
    import asyncio

    p = app.ctx.permissions
    was_plan = p.mode == "plan"
    if was_plan:
        back = p.pre_plan_mode or "default"
        p.pre_plan_mode = None
        p.mode = back
        app.console.print(f"已切回 {back} 模式"
                          + ("（寫入類工具會再詢問）" if back == "default" else ""))
    mgr = getattr(app.ctx, "checkpoints", None)
    if mgr is not None:
        cp = await asyncio.to_thread(mgr.snapshot, "pre-build", len(app.session.messages))
        if cp is not None:
            app.console.print(Text(f"· 已建立 pre-build 檢查點 #{cp.id}（可用 /rewind {cp.id} 還原）", style="dim"))
    plan_file = _plan_path(app)
    has_assistant_plan = False
    if was_plan:
        # 只有在離開 plan 模式時，才把最後一則計畫回覆寫進計畫檔並附給 /build
        for m in reversed(app.session.messages):
            if m.get("role") == "assistant" and str(m.get("content") or "").strip():
                plan_file.parent.mkdir(parents=True, exist_ok=True)
                plan_file.write_text(str(m["content"]).strip() + "\n", encoding="utf-8")
                has_assistant_plan = True
                break
    plan_note = ""
    if has_assistant_plan and plan_file.is_file():
        body = plan_file.read_text(encoding="utf-8", errors="replace").strip()
        if body:
            plan_note = f"\n\n<approved-plan path=\"{plan_file.name}\">\n{body[:8000]}\n</approved-plan>"
    ask = args.strip() or "照你剛才提出的計畫實作，做完一步就簡短回報一次。"
    return Result(run_prompt=ask + plan_note)


def cmd_diff(app: App, args: str) -> Result:
    """顯示工作區目前尚未 commit 的 git diff（支援 /diff stat）。"""
    import subprocess
    from rich.syntax import Syntax

    c = app.console
    stat_only = args.strip().lower() in ("stat", "--stat", "-s")
    cmd = ["git", "diff", "--stat"] if stat_only else ["git", "diff"]
    try:
        r = subprocess.run(cmd, cwd=str(app.ctx.workdir), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
        c.print(Text(f"無法執行 git diff：{e}", style="red"))
        return Result()
    if r.returncode != 0:
        c.print(Text(r.stderr.strip() or "目前目錄不是 git repo", style="yellow"))
        return Result()
    out = r.stdout.strip()
    if not out:
        c.print("工作區沒有未 commit 的變更")
        return Result()
    lines = out.splitlines()
    if len(lines) > 200 and not stat_only:
        out = "\n".join(lines[:200]) + f"\n... ({len(lines) - 200} more lines; use /diff stat)"
    if stat_only:
        c.print(section(c, "工作區變更統計（git diff --stat）", Text(out)))
    else:
        c.print(section(c, "工作區變更（git diff）", Syntax(out, "diff", theme="ansi_dark", word_wrap=False)))
    return Result()


async def cmd_mcp(app: App, args: str) -> Result:
    """檢視或重新連線設定好的 MCP 伺服器。"""
    c = app.console
    mgr = getattr(app.ctx, "mcp", None)
    if mgr is None or not getattr(mgr, "configs", None):
        c.print("尚未設定任何 MCP 伺服器（可在 .agent/mcp.json 或 .agent/settings.json 新增 mcpServers）")
        return Result()
    raw = args.strip()
    parts = raw.split()
    if parts and parts[0].lower() in ("reconnect", "reload", "restart"):
        target = parts[1] if len(parts) > 1 else None
        statuses = await mgr.reconnect(app.ctx.tools, name=target)
        for st in statuses:
            if st.connected:
                c.print(Text(f"MCP {st.name} 已重新連線（{st.tool_count} 個延遲工具）", style="green"))
            else:
                c.print(Text(f"MCP {st.name} 連線失敗：{st.error}", style="red"))
        return Result()
    rows = []
    for st in mgr.status_list():
        rows.append([
            st.name,
            "connected" if st.connected else "disconnected",
            str(st.tool_count),
            st.error or "—",
        ])
    c.print(section(c, "MCP 伺服器狀態",
                    data_table(["名稱", "狀態", "工具數", "備註"], rows, align="left")))
    c.print(Text("用法：/mcp | /mcp reconnect [名稱]", style="dim"))
    return Result()


async def cmd_mode(app: App, args: str) -> Result:
    c = app.console
    want = args.strip()
    if not want:
        if _can_prompt(app):
            choices = [Choice(m, m, MODE_LABELS[m], value=m) for m in MODES]
            try:
                want = (await app.input_layer.ask_choice("選擇權限模式：", choices,
                                                         default=app.ctx.permissions.mode)).strip()
            except EOFError:
                return Result()
            if not want:
                return Result()
        else:
            c.print(f"目前權限模式：{app.ctx.permissions.mode}")
            c.print(mode_table())
            return Result()
    try:
        app.ctx.permissions.mode = normalize_mode(want)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
        c.print(mode_table())
        return Result()
    c.print(f"權限模式：{app.ctx.permissions.mode}")
    return Result()


def cmd_permissions(app: App, args: str) -> Result:
    p, c = app.ctx.permissions, app.console
    c.print(f"權限模式：{p.mode}")
    c.print(Text(f"  {MODE_LABELS[p.mode]}", style="dim"))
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
    rows = [[t.name, "唯讀" if t.read_only else t.kind, t.description.splitlines()[0]] for t in tools]
    c.print(section(c, f"工具（{len(tools)} 個）",
                    data_table(["名稱", "種類", "說明"],
                               [[r[0], r[1], Text(r[2], style="dim")] for r in rows],
                               align="left", wrap_columns=(2,))))
    return Result()


async def cmd_model(app: App, args: str) -> Result:
    """檢視或切換模型與多節點分流：/model [node|model|node:model | probe | add ... | route <role> <node>]。"""
    from ..context.compact import CompactionConfig
    from ..model.pool import ModelNodeConfig, VALID_ROLES
    from ..context.settings import local_settings_path, save_local_node, save_local_routing

    raw = args.strip()
    pool = getattr(app.ctx, "model_pool", None)
    c = app.console
    path = app.ctx.permissions.local_settings or local_settings_path(app.ctx.workdir)

    if not raw:
        if pool is not None and len(pool.configs) >= 1:
            rows = []
            for nname, ncfg in pool.configs.items():
                m = pool.models[nname]
                roles = [r for r in VALID_ROLES if pool.role_node_name(r) == nname]
                rows.append([
                    nname,
                    ncfg.backend,
                    ncfg.tier,
                    m.name or "(自動)",
                    m.base_url,
                    ", ".join(roles) or "—",
                ])
            c.print(section(c, "模型節點與角色分流",
                            data_table(["節點", "後端", "層級", "模型", "位址", "角色"], rows, align="left")))
            c.print(Text("用法：/model <節點或模型> | /model probe | /model add <名稱> <位址> [模型] [層級] | /model route <角色> <節點>",
                         style="dim"))
            return Result()
        c.print(f"目前模型：{app.ctx.model.name or '(未設定)'}")
        return Result()

    parts = raw.split()
    sub = parts[0].lower()

    if sub == "probe":
        if pool is not None:
            infos = await pool.probe_all()
            rows = []
            for nname, info in infos.items():
                ncfg = pool.configs[nname]
                status = f"OK ({info.latency_ms:.0f}ms)" if info.healthy else f"ERR: {info.error[:40]}"
                ctx_s = f"{info.context_tokens:,}" if info.context_tokens else "—"
                models_s = ", ".join(info.models[:3]) + ("…" if len(info.models) > 3 else "")
                rows.append([nname, info.backend, ncfg.tier, ctx_s, models_s or "(無)", status])
            c.print(section(c, "節點健康與後端探測",
                            data_table(["節點", "後端", "層級", "視窗", "可用模型", "狀態"], rows, align="left")))
            return Result()
        probe = getattr(app.ctx.model, "probe_backend", None)
        if probe is None:
            c.print("目前模型不支援後端探測")
            return Result()
        info = await probe()
        c.print(f"後端：{info.backend} | 視窗：{info.context_tokens or '未知'} | 模型：{', '.join(info.models) or '(無)'}")
        return Result()

    if sub == "add":
        if len(parts) < 3:
            c.print(Text("用法：/model add <節點名稱> <位址> [模型名稱] [primary|fast|low]", style="yellow"))
            return Result()
        nname, nurl = parts[1], parts[2]
        nmodel = parts[3] if len(parts) >= 4 else ""
        ntier = parts[4] if len(parts) >= 5 else "fast"
        if pool is None:
            from ..model.pool import ModelPool
            pool = ModelPool.single(app.ctx.model)
            app.ctx.model_pool = pool
        ncfg = ModelNodeConfig(name=nname, base_url=nurl, model=nmodel, tier=ntier)
        new_m = pool.add_node(ncfg)
        if pool.role_node_name("lead") == nname:
            app.ctx.model = new_m
        if pool.role_node_name("classifier") == nname and app.ctx.permissions.classifier is not None:
            app.ctx.permissions.classifier.model = new_m
        saved = save_local_node(path, nname, pool.configs[nname].to_dict())
        note = f"（已寫入 {path.name}）" if saved else "（僅本次對話有效）"
        c.print(Text(f"已新增節點 {nname} → {pool.configs[nname].base_url} [{ntier}] {note}", style="green"))
        return Result()

    if sub == "route":
        if len(parts) != 3 or parts[1] not in VALID_ROLES:
            c.print(Text(f"用法：/model route <{'|'.join(VALID_ROLES)}> <節點名稱>", style="yellow"))
            return Result()
        role, target = parts[1], parts[2]
        if pool is None or target not in pool.models:
            c.print(Text(f"找不到節點 {target!r}；先用 /model add 新增", style="red"))
            return Result()
        node_name, new_model = pool.switch_role(role, target)
        if role == "lead":
            app.ctx.model = new_model
            ncfg = pool.configs.get(node_name)
            if ncfg and ncfg.context_tokens > 0:
                app.cfg.context_tokens = ncfg.context_tokens
                app.ctx.compaction = CompactionConfig.for_window(
                    ncfg.context_tokens, app.cfg.compact_clear_tokens,
                    app.cfg.compact_summary_tokens, app.cfg.max_query_tokens,
                )
        elif role == "classifier" and app.ctx.permissions.classifier is not None:
            app.ctx.permissions.classifier.model = new_model
        saved = save_local_routing(path, role, node_name)
        note = f"（已寫入 {path.name}）" if saved else "（僅本次對話有效）"
        c.print(Text(f"已將角色 {role} 分流至節點 {node_name}（{new_model.name or new_model.base_url}）{note}",
                     style="green"))
        return Result()

    if pool is not None:
        node_name, new_model = pool.switch_role("lead", raw)
        app.ctx.model = new_model
        resolve = getattr(new_model, "resolve_name", None)
        name = await resolve() if resolve else new_model.name
        classifier = getattr(app.ctx.permissions, "classifier", None)
        if classifier is not None and getattr(app.cfg, "classifier_model", "") == "" and not pool.routing.classifier:
            classifier.model = new_model
        ncfg = pool.configs.get(node_name)
        if ncfg and ncfg.context_tokens > 0:
            app.cfg.context_tokens = ncfg.context_tokens
            app.ctx.compaction = CompactionConfig.for_window(
                ncfg.context_tokens, app.cfg.compact_clear_tokens,
                app.cfg.compact_summary_tokens, app.cfg.max_query_tokens,
            )
        c.print(f"已切換模型：{name}（節點 {node_name}）")
        return Result()

    app.ctx.model.name = raw
    resolve = getattr(app.ctx.model, "resolve_name", None)   # 測試用的假模型可能沒實作
    name = await resolve() if resolve else app.ctx.model.name
    # auto 模式的分類器用的是另一個模型實例；除非另有指定 AGENT_CLASSIFIER_MODEL，跟著換
    classifier = getattr(app.ctx.permissions, "classifier", None)
    if classifier is not None and getattr(app.cfg, "classifier_model", "") == "":
        classifier.model.name = raw
    c.print(f"已切換模型：{name}")
    return Result()


async def cmd_language(app: App, args: str) -> Result:
    if not args.strip():
        if _can_prompt(app):
            choices = [
                Choice("1", "繁體中文", value="繁體中文"),
                Choice("2", "English", value="English"),
                Choice("3", "日本語", value="日本語"),
                Choice("4", "關閉（用模型預設）", value=""),
                Choice("5", "自訂", "自行輸入語言", value="__custom__"),
            ]
            try:
                picked = (await app.input_layer.ask_choice("選擇思考／回覆語言：", choices,
                                                           allow_free_text=True)).strip()
            except EOFError:
                return Result()
            if picked == "__custom__":
                try:
                    picked = (await app.input_layer.ask_text("輸入語言（留空＝關閉）：",
                                                             default=app.ctx.language)).strip()
                except EOFError:
                    return Result()
            app.ctx.language = picked
            app.console.print(
                f"思考／回覆語言：{app.ctx.language or '（未設定，用模型預設）'}（下一輪起生效；/language '' 關閉）"
            )
            return Result()
        app.console.print(f"思考／回覆語言：{app.ctx.language or '（未設定，用模型預設）'}")
        return Result()
    app.ctx.language = args.strip()
    app.console.print(f"思考／回覆語言：{app.ctx.language}（下一輪起生效；/language '' 關閉）")
    return Result()


def _msg_tokens(m: dict) -> int:
    """單則訊息的 token 估計（與 compact.estimate_tokens 同一算法）。"""
    return estimate_text(json.dumps(m, ensure_ascii=False)) + 4


def _short(path, workdir) -> str:
    """長路徑縮短：工作目錄下的檔顯示相對路徑；家目錄下的顯示 ~\\...；其他只留最後兩層。
    （表格是 no_wrap，路徑太長會把整個框撐爆）"""
    s = str(path)
    try:
        return str(Path(s).relative_to(workdir))
    except (ValueError, TypeError):
        pass
    home = str(Path.home())
    if s.startswith(home):
        return "~" + s[len(home):]
    parts = Path(s).parts
    return "\\".join(parts[-2:]) if len(parts) > 2 else s


def cmd_context(app: App, args: str) -> Result:
    """現在送給模型的上下文由哪些區塊組成、各佔多少 token。"""
    ctx, session, c = app.ctx, app.session, app.console
    window = getattr(app.cfg, "context_tokens", 0) or 0

    # 1) 系統提示（拆區塊）+ 2) 工具 schema + 3) 對話訊息
    blocks: list[tuple[str, int, bool]] = []
    sub: list[list] = []

    def add(name: str, n: int, *, bold: bool = False) -> None:
        blocks.append((name, n, bold))

    # 1) 系統提示（拆區塊）
    for name, text in ctx.system_prompt_blocks():
        add(name, estimate_text(text))
    # 2) 工具 schema
    schemas = ctx.tools.schemas()
    add(f"工具 schema（{len(schemas)} 個）", estimate_tokens(schemas))
    # 3) 對話訊息
    msgs = session.messages
    by_role: dict[str, int] = {}
    msg_total = 0
    for m in msgs:
        n = _msg_tokens(m)
        msg_total += n
        by_role[m.get("role", "?")] = by_role.get(m.get("role", "?"), 0) + n
    add(f"對話訊息（{len(msgs)} 則）", msg_total, bold=True)
    for role in ("user", "assistant", "tool", "system"):
        if by_role.get(role):
            count = sum(1 for m in msgs if m.get("role") == role)
            sub.append([f"{role} × {count}", fmt_n(by_role[role])])

    total = sum(n for _, n, _ in blocks)
    rows = []
    for name, n, bold in blocks:
        style = "bold" if bold else ""
        rows.append([Text(name, style=style) if style else Text(name),
                     Text(fmt_n(n), style=style) if style else Text(fmt_n(n)),
                     Text(fmt_pct(n, total), style="dim")])
    table = data_table(["上下文區塊", "tokens", "佔比"], rows)
    parts = [section(c, "送給模型的上下文", table,
                     subtitle=f"合計約 {fmt_k(total)} tokens"
                              + (f"（{fmt_pct(total, window)} of {fmt_k(window)}）" if window else ""))]
    if sub:
        parts.append(section(c, "對話訊息依角色", data_table(["角色", "tokens"], sub)))

    # 不在上下文的东西：思考只存檔不送模型
    think_chars = sum(len(m.get("_thinking") or "") for m in msgs)
    notes = []
    if think_chars:
        notes.append(f"思考內容 {fmt_n(think_chars)} 字只存進對話存檔，不會送回模型")
    if ctx.usage.compactions:
        notes.append(f"已壓縮 {ctx.usage.compactions} 次（/compact 手動壓縮）")
    if notes:
        parts.append(section(c, "不在上下文裡", kv_table([("·", n) for n in notes])))

    # 來源明細
    p = ctx.project
    detail: list[list] = []
    for path, text in p.instruction_sizes():
        detail.append([_short(path, ctx.workdir), fmt_n(estimate_text(text))])
    if detail:
        parts.append(section(c, f"專案說明檔（{len(p.instructions)} 個，依優先度由低到高）",
                             data_table(["檔案", "tokens"], detail)))
    skill_rows = [[sk.name, sk.description] for sk in p.skills.values()]
    if skill_rows:
        parts.append(section(c, f"Skill（{len(skill_rows)} 個，只送名稱與說明）",
                             data_table(["名稱", "說明"], skill_rows, align="left")))
    mem_rows = []
    for scope, d in p.memory_dirs.items():
        n = len([x for x in d.glob("*.md") if x.name != "MEMORY.md"]) if d.is_dir() else 0
        mem_rows.append([scope, f"{n} 個主題", _short(d, ctx.workdir)])
    if mem_rows:
        parts.append(section(c, "記憶", data_table(["scope", "主題數", "資料夾"], mem_rows, align="left")))
    parts.append(section(c, "Hook", kv_table([("已載入", f"{ctx.hooks.count()} 個（/hooks 查看）")])))

    for r in parts:
        c.print(r)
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
        return Result()
    members = list(app.team.members.values())
    if not members:
        c.print("還沒有團隊成員")
        return Result()
    rows = [[m.name, m.state, m.role + ("  [等 lead 核准計畫]" if m.awaiting_plan else "")]
            for m in members]
    c.print(section(c, f"團隊成員（{len(members)} 個）",
                    data_table(["名稱", "狀態", "角色"], rows, align="left")))
    return Result()


def cmd_worktrees(app: App, args: str) -> Result:
    c = app.console
    wts = app.ctx.worktrees.list() if app.ctx.worktrees else []
    if app.ctx.worktrees is None:
        c.print("worktree 功能已關閉（AGENT_WORKTREES=false）")
        return Result()
    if not wts:
        c.print("沒有任務 worktree" + ("" if app.ctx.worktrees.is_git() else "（工作目錄不是 git repo）"))
        return Result()
    rows = [[f"#{w.task_id}", w.branch, str(w.path)] for w in wts]
    c.print(section(c, f"任務 worktree（{len(wts)} 個）",
                    data_table(["任務", "分支", "路徑"], rows, align="left", wrap_columns=(2,))))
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


GROUP_LABELS = {
    "general": "一般",
    "plan": "規劃",
    "info": "資訊",
    "session": "對話",
    "perm": "權限",
    "config": "設定",
}


async def cmd_menu(app: App, args: str) -> Result:
    """分組列出指令；有輸入層時讓使用者挑選並執行，否則印出分組說明。"""
    grouped: list[tuple[str, list[Cmd]]] = []
    seen: dict[str, list[Cmd]] = {}
    for c in COMMANDS:
        if c.name == "/menu":
            continue
        if c.group not in seen:
            seen[c.group] = []
            grouped.append((c.group, seen[c.group]))
        seen[c.group].append(c)

    if app.input_layer is None:
        for group, cmds in grouped:
            label = GROUP_LABELS.get(group, group)
            app.console.print(Text(f"[{label}]", style="bold"))
            for c in cmds:
                cmd_str = f"{c.name} {c.args}".strip()
                app.console.print(f"  {cmd_str:<20} {c.desc}", soft_wrap=True)
        return Result()

    choices: list[Choice] = []
    idx = 1
    for group, cmds in grouped:
        label = GROUP_LABELS.get(group, group)
        for c in cmds:
            cmd_label = f"[{label}] {c.name}" + (f" {c.args}" if c.args else "")
            choices.append(Choice(str(idx), cmd_label, c.desc, value=c.name))
            idx += 1
    try:
        picked = (await app.input_layer.ask_choice("選擇要執行的指令：", choices)).strip()
    except EOFError:
        return Result()
    if not picked:
        return Result()
    cmd_obj = next((c for c in COMMANDS if c.name == picked), None)
    if cmd_obj and cmd_obj.args.startswith("<") and cmd_obj.name != "/resume":
        try:
            arg = (await app.input_layer.ask_text(f"{cmd_obj.name} {cmd_obj.args}：")).strip()
        except EOFError:
            return Result()
        if not arg:
            return Result()
        picked = f"{cmd_obj.name} {arg}"
    return await dispatch(picked, app)


def _mask_api_key(key: str) -> str:
    key = (key or "").strip()
    if not key or key == "local":
        return key or "(未設定)"
    if len(key) <= 8:
        return "****"
    return f"{key[:3]}...{key[-4:]}"


def cmd_settings(app: App, args: str) -> Result:
    """檢視或修改 local 模型端點設定（IP / URL、API key、模型名稱），並寫入 .agent/settings.local.json。"""
    from ..context.config import normalize_base_url
    from ..context.settings import local_settings_path, save_local_model_settings

    raw = args.strip()
    path = app.ctx.permissions.local_settings or local_settings_path(app.ctx.workdir)
    if not raw:
        clf = app.ctx.permissions.classifier
        clf_desc = ("self（共用主模型）" if clf is not None and clf.model is app.ctx.model
                    else (getattr(clf.model, "name", "custom") if clf is not None else "未掛載"))
        rows = [
            ("端點位址", app.cfg.base_url),
            ("API Key", _mask_api_key(app.cfg.api_key)),
            ("模型", app.ctx.model.name or app.cfg.model or "(自動偵測)"),
            ("上下文視窗", f"{app.cfg.context_tokens:,} tokens"),
            ("分類器", clf_desc),
            ("本機設定檔", str(path)),
        ]
        app.console.print(section(app.console, "模型與端點設定", kv_table(rows)))
        app.console.print(Text("用法：/settings ip <主機:埠或網址> | /settings api-key <金鑰> | /settings model <名稱>",
                               style="dim"))
        return Result()

    sub, _, val = raw.partition(" ")
    sub_l = sub.lower()
    val = val.strip()
    if not val:
        app.console.print(Text(f"請提供 {sub} 的值，例如：/settings ip 127.0.0.1:8080", style="yellow"))
        return Result()

    if sub_l in ("ip", "host", "url", "base_url", "base-url", "endpoint"):
        normalized = normalize_base_url(val)
        app.cfg.base_url = normalized
        if hasattr(app.ctx.model, "reconfigure"):
            app.ctx.model.reconfigure(base_url=normalized)
        saved = save_local_model_settings(path, base_url=normalized)
        note = f"（已寫入 {path.name}）" if saved else "（設定檔格式異常，僅本次對話有效）"
        app.console.print(Text(f"端點位址已切換為 {normalized} {note}", style="green"))
        return Result()

    if sub_l in ("api-key", "api_key", "apikey", "key"):
        app.cfg.api_key = val
        if hasattr(app.ctx.model, "reconfigure"):
            app.ctx.model.reconfigure(api_key=val)
        saved = save_local_model_settings(path, api_key=val)
        note = f"（已寫入 {path.name}）" if saved else "（設定檔格式異常，僅本次對話有效）"
        app.console.print(Text(f"API Key 已更新為 {_mask_api_key(val)} {note}", style="green"))
        return Result()

    if sub_l == "model":
        app.cfg.model = val
        if hasattr(app.ctx.model, "reconfigure"):
            app.ctx.model.reconfigure(model=val)
        else:
            app.ctx.model.name = val
        saved = save_local_model_settings(path, model=val)
        note = f"（已寫入 {path.name}）" if saved else "（設定檔格式異常，僅本次對話有效）"
        app.console.print(Text(f"模型已切換為 {val} {note}", style="green"))
        return Result()

    app.console.print(Text(f"未知設定項目 {sub}；支援 ip、api-key、model", style="red"))
    return Result()


def cmd_trust(app: App, args: str) -> Result:
    """檢視、加入或移除目前工作區在 .agent/trust.json 中的信任記錄。"""
    from ..permission.trust import TrustStore, normalize_dir

    sub = args.strip().lower()
    store = TrustStore.for_workdir(app.ctx.workdir)
    if sub in ("add", "yes", "on"):
        ok = store.trust(app.ctx.workdir)
        msg = f"已信任並寫入 {store.path}" if ok else "寫入失敗"
        app.console.print(Text(msg, style="green" if ok else "red"))
        return Result()
    if sub in ("remove", "rm", "revoke", "off"):
        ok = store.untrust(app.ctx.workdir)
        msg = f"已移除信任記錄（{store.path}）" if ok else "更新失敗"
        app.console.print(Text(msg, style="yellow" if ok else "red"))
        return Result()
    if sub:
        app.console.print(Text("用法：/trust [add|remove]", style="yellow"))
        return Result()

    trusted = store.is_trusted(app.ctx.workdir)
    rows = [
        ("目前工作區", normalize_dir(app.ctx.workdir)),
        ("信任狀態", "已信任（持久化）" if trusted else "未持久化（本次對話）"),
        ("狀態檔位置", str(store.path)),
    ]
    app.console.print(section(app.console, "工作區信任狀態", kv_table(rows)))
    app.console.print(Text("用法：/trust add 寫入信任 | /trust remove 移除信任", style="dim"))
    return Result()


def cmd_rewind(app: App, args: str) -> Result:
    """列出檢查點快照，或回溯工作區檔案到指定的檢查點（不動 git 歷史）。"""
    from ..permission.checkpoint import CheckpointManager

    c = app.console
    mgr = getattr(app.ctx, "checkpoints", None)
    if mgr is None:
        mgr = CheckpointManager(app.ctx.workdir)
        setattr(app.ctx, "checkpoints", mgr)

    raw = args.strip()
    if not raw:
        cps = mgr.list()
        if not cps:
            note = "" if mgr.is_git() else "（工作目錄不是 git repo）"
            c.print(f"目前沒有任何檢查點快照{note}")
            return Result()
        rows = [[f"#{cp.id}", str(cp.turn), cp.tree_sha[:8], cp.label or "（無標籤）"] for cp in cps]
        c.print(section(c, f"檢查點快照（{len(cps)} 個）",
                        data_table(["ID", "輪次", "Tree", "說明"], rows, align="left")))
        c.print(Text("用法：/rewind <id> 或 /rewind latest（不動 git 歷史）", style="dim"))
        return Result()

    if raw.lower() in ("latest", "last"):
        target_id: int | None = None
    else:
        try:
            target_id = int(raw.lstrip("#"))
        except ValueError:
            c.print(Text(f"無效的檢查點 ID：{raw}（請輸入數字或 latest）", style="red"))
            return Result()

    cp = mgr.rewind(target_id)
    if cp is None:
        c.print(Text(f"找不到檢查點快照：{raw}（用 /rewind 查看清單）", style="red"))
        return Result()
    label = f"「{cp.label}」" if cp.label else ""
    c.print(Text(f"已回溯工作區至檢查點 #{cp.id} {label}（tree {cp.tree_sha[:8]}，git HEAD 未更動）", style="green"))
    return Result()


ALIASES = {"/quit": "/exit", "/q": "/exit", "/tokens": "/usage", "/cost": "/usage", "/perm": "/permissions",
           "/rules": "/permissions", "/ls-sessions": "/sessions", "/config": "/settings"}

HANDLERS = {
    "/menu": cmd_menu, "/usage": cmd_usage, "/status": cmd_status, "/sessions": cmd_sessions, "/new": cmd_new,
    "/clear": cmd_clear, "/resume": cmd_resume, "/compact": cmd_compact, "/rewind": cmd_rewind, "/plan": cmd_plan,
    "/build": cmd_build, "/diff": cmd_diff, "/mode": cmd_mode, "/permissions": cmd_permissions, "/allow": cmd_allow,
    "/deny": cmd_deny, "/tools": cmd_tools, "/trust": cmd_trust, "/model": cmd_model, "/settings": cmd_settings,
    "/language": cmd_language, "/context": cmd_context, "/hooks": cmd_hooks, "/mcp": cmd_mcp, "/team": cmd_team,
    "/worktrees": cmd_worktrees, "/tasks": cmd_tasks, "/session": cmd_session, "/thinking": cmd_thinking,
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
