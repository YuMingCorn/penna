"""互動模式的前置斜線指令（/help 列出的那些）。

抽成獨立模組是為了能在測試裡直接呼叫，不必起整個 CLI。
每個指令回傳 Result：
  exit=True      → CLI 結束迴圈
  run_prompt=... → CLI 把這句當成一次使用者請求跑（走正常事件流，可 Ctrl-C 中斷）
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import json
import os
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from rich.console import Console, Group
from rich.text import Text

from ..context.compact import estimate_text
from ..context.config import (CONFIG_FIELD, CONFIG_SPECS, DEFAULT_CONTEXT_TOKENS, PROFILE_REGISTRY, SAMPLING_ENV_KEYS,
                              Config, compaction_for, config_value, mask_url_password, profile_guards)
from ..context.project import skill_command_message, skill_unmet
from ..context.settings import SCOPES, load_settings, reset_setting, save_setting, settings_path_for_scope
from ..context.state import STATE, ReactiveStore, UIState
from ..cli.input_layer import Choice
from ..cli.panel import ConfigRow, SettingsPanel, rich_lines
from ..model.repetition import RepetitionConfig
from ..model.sampling import Sampling
from ..runtime import events as ev
from ..runtime.loop import INTERRUPTED_NOTE, AgentContext, compact_now, session_start
from ..runtime.trace import judge_scope
from ..permission.engine import MODES, MODE_LABELS, mode_table, normalize_mode, parse_rule
from ..cli.render import ACCENT, Renderer, data_table, fmt_n, kv_table, section
from ..cli.views import (context_grid, context_parts, effective_window, stats_view, status_view, usage_view,
                         window_fact)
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

    @property
    def ui_store(self) -> ReactiveStore[UIState] | None:
        """UI 狀態 store：與 Renderer 共用同一個，Renderer 更新、其他介面訂閱。"""
        return getattr(self.renderer, "ui_store", None)


def sync_state(app: App) -> None:
    """讓 STATE 反映目前的設定與即時物件（/mode、/language、/thinking、/model 只改 ctx 或 renderer）。"""
    STATE.configure_from_config(app.cfg, session_id=getattr(app.session, "id", ""))
    STATE.context_tokens = effective_window(app.ctx, app.cfg)   # configure_from_config 複製的是使用者設的值；生效的是節點的視窗
    STATE.model = getattr(app.ctx.model, "name", "") or STATE.model
    STATE.permission_mode = app.ctx.permissions.mode
    STATE.language = app.ctx.language
    STATE.max_turns = app.ctx.max_turns
    STATE.show_thinking = getattr(app.renderer, "show_thinking", STATE.show_thinking)


def repetition_config(cfg: Any, base: RepetitionConfig | None = None) -> RepetitionConfig:
    """依 Config 的 repetition_* 欄位產生模型的重複迴圈偵測設定（保留 base 的其他門檻）。"""
    return replace(base or RepetitionConfig(), enabled=bool(cfg.repetition_guard),
                   max_repeats=int(cfg.repetition_max_repeats),
                   max_channel_chars=int(cfg.repetition_max_chars))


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
    error: bool = False


def refresh_project(app: App) -> bool:
    """專案說明檔或 Skill 在磁碟上變了（/init、使用者手動編輯、penna skills add）就重新載入；有重新載入回傳 True。
    下一輪的系統提示就會用新內容。"""
    if not app.ctx.project.is_stale():
        return False
    app.ctx.use_project(app.ctx.project.reloaded())
    return True


def _masked(key: str, value: Any) -> Any:
    """進 trace 與對話存檔的值：秘密欄位只留遮過的樣子，網址裡的密碼遮掉。"""
    spec = CONFIG_SPECS.get(key)
    if spec is not None and spec.secret:
        return spec.format(value)
    if key == "base_url" and isinstance(value, str):
        return mask_url_password(value)
    return value


def record_setting(app: App, scope: str, key: str, old: Any, new: Any, source: str) -> None:
    """把一次設定、權限模式或規則的改動寫進對話存檔與 trace。斜線指令與設定頁都在 agent 迴圈之外，
    只有 app.session.record 這條路進得了 trace（和 skill_command_prompt 記 SkillLoaded 一樣）。
    scope：user / project / local 是寫進哪一層設定檔，session 是只有本次對話有效。"""
    app.session.record(ev.SettingChanged(scope=scope, key=key, old=_masked(key, old), new=_masked(key, new),
                                         source=source))


def _set_mode(app: App, mode: str, source: str) -> None:
    old = app.ctx.permissions.mode
    app.ctx.permissions.mode = mode
    record_setting(app, "session", "permission_mode", old, mode, source)


GROUP_LABELS = {
    "general": "一般",
    "plan": "規劃",
    "info": "資訊",
    "session": "對話",
    "perm": "權限",
    "config": "設定",
}
_GROUP_ORDER = {g: i for i, g in enumerate(GROUP_LABELS)}


@dataclass
class Cmd:
    name: str
    args: str
    desc: str
    group: str = "general"
    handler: Callable[[App, str], Any] | None = None
    aliases: tuple[str, ...] = ()
    interactive_empty: bool = False


COMMANDS: list[Cmd] = []
ALIASES: dict[str, str] = {}
HANDLERS: dict[str, Callable[[App, str], Any]] = {}


def command(
    name: str,
    args: str = "",
    desc: str = "",
    group: str = "general",
    *,
    aliases: tuple[str, ...] = (),
    interactive_empty: bool = False,
):
    """單一事實來源的斜線指令註冊器：同步填入 COMMANDS、ALIASES 與 HANDLERS。"""
    def _wrap(fn: Callable[[App, str], Any]):
        COMMANDS.append(Cmd(name, args, desc, group, handler=fn, aliases=aliases, interactive_empty=interactive_empty))
        HANDLERS[name] = fn
        for alias in aliases:
            ALIASES[alias] = name
        return fn
    return _wrap


HELP_TITLE = "指令："
CTRL_NOTE = "Ctrl-C  中斷目前這次請求"
SKILL_NOTE = "/<skill 名稱> [文字]  直接載入該 skill 再執行（/skills 列出可用的）"


def print_help(console: Console) -> None:
    """用 Rich 表格排版，避免中文全形字元讓字串對齊跑掉。"""
    from rich.table import Table

    console.print(HELP_TITLE)
    table = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0), expand=False)
    table.add_column(no_wrap=True)
    table.add_column(overflow="fold")
    for group in sorted({c.group for c in COMMANDS}, key=lambda g: _GROUP_ORDER.get(g, len(_GROUP_ORDER))):
        table.add_row(Text(GROUP_LABELS.get(group, group), style=f"bold {ACCENT}"), "")
        for c in (c for c in COMMANDS if c.group == group):
            usage = Text("  " + c.name, style="bold")
            if c.args:
                usage.append(" " + c.args, style="dim")
            desc = Text(c.desc)
            extra = [a for a in c.aliases if a not in c.desc]
            if extra:
                desc.append("  " + " ".join(extra), style="dim")
            table.add_row(usage, desc)
    console.print(table)
    console.print(SKILL_NOTE)
    console.print(CTRL_NOTE)


@command("/help", "", "顯示說明", "general")
def cmd_help(app: App, args: str) -> Result:
    print_help(app.console)
    return Result()


@command("/exit", "", "離開（也可按 Ctrl-D）", "general", aliases=("/quit", "/q"))
def cmd_exit(app: App, args: str) -> Result:
    return Result(exit=True)


def help_text() -> str:
    """純文字版（測試用，也給 /help 之外的場合）。"""
    lines = [HELP_TITLE]
    for c in COMMANDS:
        lines.append(f"{c.name} {c.args}".strip() + "  " + c.desc)
    lines.append(SKILL_NOTE)
    lines.append(CTRL_NOTE)
    return "\n".join(lines)


@command("/usage", "", "token 用量與上下文使用率（開啟 Settings 頁的 Usage 分頁）", "info",
         aliases=("/tokens", "/cost"))
async def cmd_usage(app: App, args: str) -> Result:
    if not await open_settings(app, "Usage"):
        _print_all(app, usage_view(app, app.console))
    return Result()


@command("/status", "", "目前模型、模式、上下文、團隊等狀態（開啟 Settings 頁的 Status 分頁）", "info")
async def cmd_status(app: App, args: str) -> Result:
    if not await open_settings(app, "Status"):
        _print_all(app, status_view(app, app.console))
    return Result()


@command("/stats", "", "這個工作目錄所有對話的累計統計與每日活動（開啟 Settings 頁的 Stats 分頁）", "info")
async def cmd_stats(app: App, args: str) -> Result:
    if not await open_settings(app, "Stats"):
        _print_all(app, stats_view(app, app.console))
    return Result()


def _print_all(app: App, renderables: list) -> None:
    for r in renderables:
        app.console.print(r)


def _list_sessions(workdir: Path) -> list[Path]:
    return sorted(
        (p for p in sessions_dir(workdir).glob("*.jsonl") if "." not in p.stem),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


@command("/sessions", "", "列出這個工作目錄的對話存檔", "session", aliases=("/ls-sessions",))
def cmd_sessions(app: App, args: str) -> Result:
    c = app.console
    d = sessions_dir(app.ctx.workdir)
    files = _list_sessions(app.ctx.workdir)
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
    app.session = new
    app.ctx.hook_context = ""
    for e in await session_start(app.ctx, new, source):
        app.renderer.handle(e)
    app.console.print(f"目前對話：{new.id}（{len(new.messages)} 則訊息）  {new.path}", soft_wrap=True)
    return Result()


@command("/new", "", "展開新對話（保留舊存檔）", "session")
async def cmd_new(app: App, args: str) -> Result:
    app.ctx.usage.reset()
    return await _switch_session(app, Session.create(app.ctx.workdir, persist=app.session.persist), "startup")


@command("/clear", "", "清空目前對話的上下文", "session")
async def cmd_clear(app: App, args: str) -> Result:
    app.session.replace([])
    app.ctx.usage.reset()
    app.console.print("已清空目前對話的上下文（存檔仍保留在舊的 compact 紀錄之前）")
    return Result()


@command("/resume", "<id>", "接續指定的對話存檔", "session", interactive_empty=True)
async def cmd_resume(app: App, args: str) -> Result:
    target = args.strip()
    if not target:
        if not _can_prompt(app):
            app.console.print(Text("用法：/resume <id>（/sessions 看清單）", style="red"))
            return Result()
        files = _list_sessions(app.ctx.workdir)[:20]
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


@command("/compact", "[指示]", "立刻摘要壓縮目前對話", "session")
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


@command("/plan", "[需求]", "切到 plan 模式並請模型提出計畫（唯讀，存檔至 .agent/plans/）", "plan")
def cmd_plan(app: App, args: str) -> Result:
    """切到 plan 模式（唯讀）並請模型規劃，結果可持久化到 .agent/plans/<session>.md。"""
    prev = app.ctx.permissions.mode
    app.ctx.permissions.pre_plan_mode = prev
    _set_mode(app, "plan", "/plan")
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


INIT_GUIDE = (
    "Cover: what the project is, the directory layout, the exact build, test and lint commands, coding "
    "conventions, and rules an agent must not break. Take every command and rule from files you read "
    "(package manifests, CI config, existing docs); never invent one. Keep it under {limit} characters, "
    "because penna loads at most that much. Write it in {language}."
)


@command("/init", "[補充說明]", "掃描專案並寫出根目錄的 AGENTS.md（已存在時先列出修改並等你確認）", "plan")
def cmd_init(app: App, args: str) -> Result:
    target = app.ctx.workdir / "AGENTS.md"
    guide = INIT_GUIDE.format(limit=app.cfg.instruction_max_chars, language=app.ctx.language or "English")
    extra = f"\nExtra instructions from the user: {args.strip()}" if args.strip() else ""
    if target.exists():
        app.console.print(f"{target} 已存在：模型會先列出要修改的內容，你確認後才寫入。")
        prompt = (f"(/init) {target} already exists. Read it, then scan the project. {guide}\n"
                  "Reply with a numbered list of the changes you propose (additions, corrections, removals) and "
                  "stop. Do not edit the file in this turn; apply the changes only after the user confirms.")
    else:
        app.console.print(f"掃描專案後寫出 {target}")
        prompt = f"(/init) Scan the project, then create {target} with the Write tool. {guide}"
    return Result(run_prompt=prompt + extra)


@command("/build", "[指示]", "離開 plan 模式，自動建立檢查點並照計畫實作", "plan")
async def cmd_build(app: App, args: str) -> Result:
    """離開 plan 模式，自動拍一張 pre-build 檢查點並照計畫實作。"""
    import asyncio

    p = app.ctx.permissions
    was_plan = p.mode == "plan"
    if was_plan:
        back = p.pre_plan_mode or "default"
        p.pre_plan_mode = None
        _set_mode(app, back, "/build")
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
            if m.get("role") == "assistant" and str(m.get("content") or "").strip() \
                    and m.get("content") != INTERRUPTED_NOTE:   # 寫計畫時按了停止：說明不是計畫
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


@command("/diff", "[stat]", "檢視目前工作區尚未 commit 的 git diff", "plan")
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


@command("/mcp", "[status|reconnect]", "檢視或重新連線設定好的 MCP 伺服器", "config")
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


@command("/mode", "[模式]", "切換權限模式（不給參數＝列出六種模式）", "perm")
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
        mode = normalize_mode(want)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
        c.print(mode_table())
        return Result()
    if mode in app.ctx.permissions.disabled_modes:
        c.print(Text(f"{mode} 模式已被管理員停用", style="red"))
        return Result(error=True)
    _set_mode(app, mode, "/mode")
    c.print(f"權限模式：{app.ctx.permissions.mode}")
    return Result()


@command("/permissions", "", "列出權限模式與 allow / ask / deny 規則", "perm", aliases=("/perm", "/rules"))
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


def _add_permission_rule(app: App, raw: str, target: list, label: str, key: str, source: str) -> Result:
    try:
        rule = parse_rule(raw.strip())
    except ValueError as e:
        app.console.print(Text(str(e), style="red"))
        return Result()
    old = [str(r) for r in target]
    target.append(rule)
    record_setting(app, "session", key, old, [*old, str(rule)], source)
    app.console.print(f"本次對話{label}：{rule}")
    return Result()


@command("/allow", "<規則>", "本次對話一律允許，例：/allow Bash(git *)", "perm")
def cmd_allow(app: App, args: str) -> Result:
    if app.ctx.permissions.managed_rules_only:
        app.console.print(Text("管理員設定檔只允許它自己的 allow 規則，/allow 不會生效", style="red"))
        return Result(error=True)
    return _add_permission_rule(app, args, app.ctx.permissions.session_allow, "一律允許", "permissions.allow", "/allow")


@command("/deny", "<規則>", "本次對話一律拒絕，例：/deny Bash(rm *)", "perm")
def cmd_deny(app: App, args: str) -> Result:
    return _add_permission_rule(app, args, app.ctx.permissions.deny, "一律拒絕", "permissions.deny", "/deny")


@command("/tools", "", "列出已註冊的工具", "perm")
def cmd_tools(app: App, args: str) -> Result:
    c = app.console
    tools = sorted(app.ctx.tools.tools.values(), key=lambda t: t.name)
    rows = [[t.name, "唯讀" if t.read_only else t.kind, t.description.splitlines()[0]] for t in tools]
    c.print(section(c, f"工具（{len(tools)} 個）",
                    data_table(["名稱", "種類", "說明"],
                               [[r[0], r[1], Text(r[2], style="dim")] for r in rows],
                               align="left", wrap_columns=(2,))))
    return Result()


def _engine_cell(model: Any, setting: str) -> str:
    """/model 表格的引擎欄：設定值；auto 的節點加上目前生效的方言（還沒探測出來是 generic）。"""
    dialect = getattr(model, "dialect", None)
    return setting if setting != "auto" or dialect is None else f"auto→{dialect.name}"


async def _reprobe_node(app: App, model: Any, *, expect: int = 0) -> None:
    """換了節點、模型或新增節點之後，重新探測那個節點，並印出它現在的視窗（與警告）。
    視窗是節點的事實：探測結果一套用，壓縮門檻、狀態列分母、/context 與子 agent 讀到的就是新的值，不用另外通知它們。
    expect：剛用 /model ctx 建好的衍生模型的 num_ctx。Ollama 要到第一個回應才載入它，這時 /api/ps 還沒有它，
    只能退到訓練上限；若照常印出「請設 OLLAMA_CONTEXT_LENGTH=訓練上限」，會在使用者剛要求 N 之後誤導他，所以改說明稍後會更正。"""
    refresh = getattr(model, "refresh_probe", None)
    if refresh is None:   # 測試用的假模型沒有探測
        return
    info = await refresh()
    fact = model.window
    STATE.context_tokens = effective_window(app.ctx, app.cfg)
    if expect and info.healthy and info.window_pending:
        app.console.print(Text(f"· 新模型還沒載入；第一個回應之後 penna 會再讀一次實際的視窗（預期 {expect:,} tokens）", style="dim"),
                          soft_wrap=True)
        return
    app.console.print(Text(f"· 上下文視窗 {fact.tokens:,} tokens（{fact.label}）", style="dim"))
    if fact.warning:
        app.console.print(Text(fact.warning, style="yellow"), soft_wrap=True)
    elif not info.healthy:   # 這次探測失敗，但視窗沿用了之前的探測結果：仍然要說探測失敗了
        app.console.print(Text(f"無法探測 {mask_url_password(model.base_url)}（{info.error or '沒有回應'}）", style="yellow"),
                          soft_wrap=True)


_CTX_USAGE = "用法：/model ctx <tokens>（例如 /model ctx 32768 或 /model ctx 32k）"
_MODEL_ADD_USAGE = ("用法：/model add <節點名稱> <位址> [模型名稱] [primary|fast|low] "
                    "[--key-env 環境變數名稱] [--ctx 視窗tokens] [--engine 引擎] [--timeout 秒]\n"
                    "API key 請放在環境變數，用 --key-env 指給節點（金鑰不會寫進設定檔）。")
_ENV_NAME_RX = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def _parse_tokens(raw: str) -> int | None:
    """32768 或 32k（k = 1024）；不是數字、小於 1024 都回 None（和 context_tokens 的下限一致）。"""
    m = re.fullmatch(r"(\d+)\s*([kK]?)", raw.strip())
    if m is None:
        return None
    n = int(m.group(1)) * (1024 if m.group(2) else 1)
    return n if n >= 1024 else None


def _derived_model_name(base: str, n: int, known: tuple[str, ...]) -> tuple[str, str]:
    """(來源模型, 衍生模型名稱)：<base>-<N/1024>k。base 本身若是之前建的衍生模型（-32k 結尾，而且去掉後綴的名字伺服器上有），
    就回到原模型再建，名稱不會變成 qwen3-32k-64k。N 不是 1024 的倍數時後綴用 N 本身。"""
    stripped = re.sub(r"-\d+k$", "", base)
    root = stripped if stripped != base and stripped in known else base
    return root, f"{root}-{n // 1024}k" if n % 1024 == 0 else f"{root}-{n}"


def _parse_model_add(tokens: list[str]) -> tuple[list[str], dict, str]:
    """/model add 的參數：(位置參數, ModelNodeConfig 的選項, 錯誤說明)。選項可以放在任何位置，--旗標=值 也可以。
    --key-env 只收環境變數的名稱（不是金鑰本身），--ctx 接受 32768 或 32k，--timeout 是秒。"""
    from ..model.dialect import parse_engine

    flags = {"--key-env": "api_key_env", "--ctx": "context_tokens", "--engine": "engine", "--timeout": "timeout_s"}
    positional: list[str] = []
    opts: dict = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok.startswith("--"):
            positional.append(tok)
            continue
        flag, eq, value = tok.partition("=")
        if flag not in flags:
            return [], {}, f"不認得的選項 {flag}。\n{_MODEL_ADD_USAGE}"
        if not eq:
            if i >= len(tokens) or tokens[i].startswith("--"):
                return [], {}, f"{flag} 後面要接一個值。\n{_MODEL_ADD_USAGE}"
            value, i = tokens[i], i + 1
        key = flags[flag]
        if key == "api_key_env":
            # 慣例上環境變數全大寫；含小寫的只在這個變數確實已設定時才收，免得把貼錯的金鑰（例如 gsk_abc123）當成名稱存下來、印出來
            if not _ENV_NAME_RX.fullmatch(value) or (value != value.upper() and value not in os.environ):
                return [], {}, "--key-env 要填環境變數的名稱（例如 OPENAI_API_KEY），不是金鑰本身。"
            opts[key] = value
        elif key == "context_tokens":
            n = _parse_tokens(value)
            if n is None:
                return [], {}, "--ctx 要填 1024 以上的 tokens 數（例如 32768 或 32k）。"
            opts[key] = n
        elif key == "engine":
            try:
                opts[key] = parse_engine(value)
            except ValueError as e:
                return [], {}, str(e)
        else:
            try:
                seconds = float(value)
            except ValueError:
                seconds = 0.0
            if seconds <= 0:
                return [], {}, "--timeout 要填大於 0 的秒數（例如 120）。"
            opts[key] = seconds
    return positional, opts, ""


async def _model_ctx(app: App, pool: Any, args: list[str]) -> Result:
    """/model ctx <N>：把目前（lead）節點的上下文視窗設成 N tokens。

    Ollama 的 OpenAI 相容介面不能設定視窗，所以先說明會發生什麼並請使用者確認：在伺服器上建立帶 num_ctx 的衍生模型
    （POST /api/create，這是 penna 唯一會寫伺服器的動作），再把這個節點改用它並重新探測。
    其他引擎：什麼都不建立，只印出在那個引擎上怎麼設，並重新探測（使用者設好、重啟之後再執行一次就看得到新的值）。"""
    c = app.console
    n = _parse_tokens(args[0]) if len(args) == 1 else None
    if n is None:
        c.print(Text(_CTX_USAGE, style="yellow"))
        return Result()
    model = app.ctx.model
    dialect = getattr(model, "dialect", None)
    if dialect is None or not hasattr(model, "refresh_probe"):
        c.print(Text("目前模型不支援探測或設定上下文視窗", style="yellow"))
        return Result()
    if not dialect.create_path:
        fix = dialect.context_fix.format(n=n) if dialect.context_fix else "這個引擎沒有已知的設定方式，請查它的文件。"
        c.print(f"{dialect.name} 的上下文視窗要在伺服器端設定，penna 不會代勞。{fix}")
        c.print(Text("設好並重新啟動之後，再執行一次 /model ctx 或 /model probe，penna 會讀到新的視窗。", style="dim"))
        await _reprobe_node(app, model)
        return Result()

    if _refuse_pinned(app, "model"):   # 建好之後要把節點改成新的模型名稱
        return Result(error=True)
    base = await model.resolve_name()
    known = getattr(getattr(model, "last_probe", None), "models", ()) or ()
    root, new_name = _derived_model_name(base, n, tuple(known))
    c.print(f"將在 Ollama 伺服器 {mask_url_password(model.base_url)} 上建立衍生模型：\n"
            f"  名稱     {new_name}\n  來源     {root}\n  num_ctx  {n:,}\n"
            "這會改動那台伺服器的模型清單；依 Ollama 的設計應該只共用同一份權重，不會複製（未驗證）。\n"
            f"建立後 penna 改用 {new_name}（只有這次對話）並重新探測視窗。", soft_wrap=True)
    if not _can_prompt(app):
        c.print(Text("需要在互動模式確認，沒有建立任何東西。", style="yellow"))
        return Result()
    try:
        answer = (await app.input_layer.ask_choice("建立衍生模型？", [Choice("y", "建立並切換"), Choice("n", "取消")],
                                                   default="n")).strip().lower()
    except EOFError:
        answer = "n"
    if answer not in ("y", "yes", "是"):
        c.print(Text("已取消，沒有建立任何東西。", style="dim"))
        return Result()
    err = await model.create_context_model(root, new_name, n)
    if err:
        c.print(Text(f"建立衍生模型失敗：{err}", style="red"), soft_wrap=True)
        return Result(error=True)
    if pool is not None:
        pool.set_node_model(pool.lead_node_name(), new_name)
    else:
        model.name = new_name
    record_setting(app, "session", "model", base, new_name, "/model ctx")
    c.print(Text(f"已建立 {new_name}（num_ctx={n:,}）並切換；只有這次對話使用它，要長期使用請 /config set model {new_name}",
                 style="green"), soft_wrap=True)
    await _reprobe_node(app, model, expect=n)
    return Result()


@command("/model", "[名稱]", "顯示或切換模型", "config")
async def cmd_model(app: App, args: str) -> Result:
    """檢視或切換模型與多節點分流：/model [node|model|node:model | probe | add ... | route <role> <node>]。"""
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
                    _engine_cell(m, ncfg.engine),
                    ncfg.tier,
                    m.name or "(自動)",
                    m.base_url,
                    ", ".join(roles) or "—",
                    pool.circuit_label(nname),
                ])
            c.print(section(c, "模型節點與角色分流",
                            data_table(["節點", "引擎", "層級", "模型", "位址", "角色", "狀態"], rows, align="left")))
            c.print(Text("用法：/model <節點或模型> | /model probe | /model add <名稱> <位址> [模型] [層級] "
                         "[--key-env 變數] [--ctx N] [--engine 名稱] [--timeout 秒] | "
                         "/model route <角色> <節點> | /model ctx <tokens>", style="dim"))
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
                rows.append([nname, info.dialect, ncfg.tier, ctx_s, models_s or "(無)", status])
            c.print(section(c, "節點健康與引擎探測",
                            data_table(["節點", "引擎", "層級", "視窗", "可用模型", "狀態"], rows, align="left")))
            return Result()
        probe = getattr(app.ctx.model, "probe_engine", None)
        if probe is None:
            c.print("目前模型不支援引擎探測")
            return Result()
        info = await probe()
        c.print(f"引擎：{info.dialect} | 視窗：{info.context_tokens or '未知'} | 模型：{', '.join(info.models) or '(無)'}")
        return Result()

    if sub == "ctx":   # 要在「把未知的字當成模型名」之前處理；會改模型名稱的那一支自己檢查管理員固定的設定
        return await _model_ctx(app, pool, parts[1:])

    if _refuse_pinned(app, "base_url", "model", "api_key"):
        return Result(error=True)

    if sub == "add":
        positional, opts, bad = _parse_model_add(parts[1:])
        if bad:
            c.print(Text(bad, style="yellow"))
            return Result()
        if len(positional) < 2 or len(positional) > 4:
            c.print(Text(_MODEL_ADD_USAGE, style="yellow"))
            return Result()
        nname, nurl = positional[0], positional[1]
        nmodel = positional[2] if len(positional) >= 3 else ""
        ntier = positional[3] if len(positional) >= 4 else "fast"
        if pool is None:
            from ..model.pool import ModelPool
            pool = ModelPool.single(app.ctx.model)
            app.ctx.model_pool = pool
        ncfg = ModelNodeConfig(name=nname, base_url=nurl, model=nmodel, tier=ntier, **opts)
        warned = len(pool.warnings)
        pool.add_node(ncfg)
        for warning in pool.warnings[warned:]:   # 例如 --key-env 指的環境變數沒設：只說變數名稱，不印任何金鑰
            c.print(Text(warning, style="yellow"), soft_wrap=True)
        if pool.role_node_name("lead") == nname:
            app.ctx.model = pool.for_role("lead")
        if pool.role_node_name("classifier") == nname and app.ctx.permissions.classifier is not None:
            app.ctx.permissions.classifier.model = pool.for_role("classifier")
        saved = save_local_node(path, nname, pool.configs[nname].to_dict())
        note = f"（已寫入 {path.name}）" if saved else "（僅本次對話有效）"
        key_note = f"，API key 讀自環境變數 {ncfg.api_key_env}" if ncfg.api_key_env else ""
        c.print(Text(f"已新增節點 {nname} → {pool.configs[nname].base_url} [{ntier}]{key_note} {note}", style="green"))
        await _reprobe_node(app, pool.models[nname])   # 新節點的引擎與視窗都還不知道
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
            app.ctx.model = new_model   # 壓縮門檻與狀態列分母從這個模型的視窗現算，不用另外更新
        elif role == "classifier" and app.ctx.permissions.classifier is not None:
            app.ctx.permissions.classifier.model = new_model
        saved = save_local_routing(path, role, node_name)
        note = f"（已寫入 {path.name}）" if saved else "（僅本次對話有效）"
        c.print(Text(f"已將角色 {role} 分流至節點 {node_name}（{new_model.name or new_model.base_url}）{note}",
                     style="green"))
        await _reprobe_node(app, new_model)   # 子 agent、壓縮等角色換到的節點，視窗也要是它自己的
        return Result()

    if pool is not None:
        known = set(pool.configs)
        node_name, new_model = pool.switch_role("lead", raw)
        app.ctx.model = new_model
        resolve = getattr(new_model, "resolve_name", None)
        name = await resolve() if resolve else new_model.name
        classifier = getattr(app.ctx.permissions, "classifier", None)
        if classifier is not None and getattr(app.cfg, "classifier_model", "") == "" and not pool.routing.classifier:
            classifier.model = pool.for_role("classifier")
        c.print(f"已切換模型：{name}（節點 {node_name}）")
        if node_name not in known:   # 別的角色明確用同一個節點：複製成 lead 自己的，它們的模型不變
            c.print(Text(f"其他角色仍使用原節點的模型，沒有被改到（lead 改用複製出來的節點 {node_name}）。", style="dim"))
        await _reprobe_node(app, new_model)   # 另一個模型的視窗可能不同：重新探測，壓縮門檻與狀態列分母跟著變
        return Result()

    app.ctx.model.name = raw
    resolve = getattr(app.ctx.model, "resolve_name", None)   # 測試用的假模型可能沒實作
    name = await resolve() if resolve else app.ctx.model.name
    # auto 模式的分類器用的是另一個模型實例；除非另有指定 AGENT_CLASSIFIER_MODEL，跟著換
    classifier = getattr(app.ctx.permissions, "classifier", None)
    if classifier is not None and getattr(app.cfg, "classifier_model", "") == "":
        classifier.model.name = raw
    c.print(f"已切換模型：{name}")
    await _reprobe_node(app, app.ctx.model)
    return Result()


@command("/language", "[語言]", "顯示或切換回覆語言（留空 = 關閉）", "config")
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
                picked = (await app.input_layer.ask_choice("選擇回覆語言：", choices,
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
                f"回覆語言：{app.ctx.language or '（未設定，用模型預設）'}（下一輪起生效；/language '' 關閉）"
            )
            return Result()
        app.console.print(f"回覆語言：{app.ctx.language or '（未設定，用模型預設）'}")
        return Result()
    app.ctx.language = args.strip()
    app.console.print(f"回覆語言：{app.ctx.language}（下一輪起生效；/language '' 關閉）")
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


@command("/context", "", "上下文格子圖：各來源佔多少 token，以及專案說明檔、Skill、記憶", "info")
def cmd_context(app: App, args: str) -> Result:
    """現在送給模型的上下文：格子圖每格約佔視窗 1%，顏色對應來源；下面列出各來源的明細。"""
    ctx, session, c = app.ctx, app.session, app.console
    window = effective_window(ctx, app.cfg)
    grid = context_grid(c, context_parts(ctx, session), window, ctx.effective_compaction().summarize_at if window else 0)
    parts = [grid, Text("")]
    fact = window_fact(ctx)
    if fact is not None:   # 視窗從哪來：引擎回報、使用者設定或預設值；不確定的話連警告一起列出
        parts.append(Text(f"視窗 {fact.tokens:,} tokens（{fact.label}）", style="dim"))
        if fact.warning:
            parts.append(Text(fact.warning, style="yellow"))
        parts.append(Text(""))

    msgs = session.messages
    by_role: dict[str, list[int]] = {}
    for m in session.model_messages():
        n_count = by_role.setdefault(m.get("role", "?"), [0, 0])
        n_count[0] += 1
        n_count[1] += _msg_tokens(m)
    sub = [[f"{role} × {by_role[role][0]}", fmt_n(by_role[role][1])]
           for role in ("user", "assistant", "tool", "system") if by_role.get(role)]
    if sub:
        parts.append(section(c, "對話訊息依角色", data_table(["角色", "tokens"], sub)))

    think_chars = sum(len(m.get("_thinking") or "") for m in msgs)
    notes = []
    if think_chars:
        notes.append(f"思考內容 {fmt_n(think_chars)} 字只存進對話存檔，不會送回模型")
    if ctx.usage.compactions:
        notes.append(f"已壓縮 {ctx.usage.compactions} 次（/compact 手動壓縮）")
    if notes:
        parts.append(section(c, "不在上下文裡", kv_table([("·", n) for n in notes])))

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


_SOURCE_LABELS = {"extra": "skillPaths", "personal": "個人端", "project": "專案端"}


def _skill_path(path, project) -> str:
    """Skill 路徑：專案下顯示相對路徑，家目錄下顯示 ~ 開頭，其他原樣。"""
    for root, prefix in ((project.workdir, ""), (project.home, "~")):
        try:
            return str(Path(prefix) / Path(path).relative_to(root))
        except ValueError:
            continue
    return str(path)


def _skill_status(sk, tool_names: list[str]) -> Text:
    unmet = skill_unmet(sk, tool_names=tool_names)
    return Text("不可用：" + "；".join(unmet), style="yellow") if unmet else Text("可用", style="green")


def _skill_detail(app: App, sk, use) -> Result:
    c, p = app.console, app.ctx.project
    rows = [("來源", _SOURCE_LABELS.get(sk.source, sk.source)), ("路徑", _skill_path(sk.path, p)),
            ("說明", sk.description),
            ("平台", ", ".join(sk.platforms) or "不限"), ("需要的工具", ", ".join(sk.requires_tools) or "無"),
            ("載入次數", str(use.count if use else 0))]
    try:
        body = sk.body().strip().splitlines()
    except OSError as e:
        body = [f"（無法讀取：{e}）"]
    preview = Text("\n".join(body[:SKILL_PREVIEW_LINES]), style="dim")
    if len(body) > SKILL_PREVIEW_LINES:
        preview.append(f"\n… 還有 {len(body) - SKILL_PREVIEW_LINES} 行", style="dim italic")
    status = _skill_status(sk, app.ctx.tools.names())
    c.print(section(c, f"Skill：{sk.name}", Group(kv_table(rows), Text(""), status, Text(""), preview),
                    subtitle=f"/{sk.name} [文字] 直接載入"))
    return Result()


SKILL_PREVIEW_LINES = 12


SKILLS_USAGE = ("用法：/skills add <git 網址|owner/repo|本機資料夾> [名稱…] [--scope user|project] [--force]　"
                "/skills remove <名稱> [--scope user|project]")


def _skills_target(app: App, rest: str) -> tuple[list[str], Path, bool]:
    """拆出 --scope（user|project，預設 project）與 --force；回傳 (其餘字詞, 目標 Skill 資料夾, force)。"""
    import shlex

    from ..context.project import skill_dirs

    # posix=False：Windows 路徑的反斜線不是跳脫字元；含空白的路徑用引號包起來
    tokens = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t
              for t in shlex.split(rest, posix=False)]
    force = "--force" in tokens
    words, scope, it = [], "project", iter(t for t in tokens if t != "--force")
    for t in it:
        if t == "--scope" or t.startswith("--scope="):
            scope = next(it, "") if t == "--scope" else t.split("=", 1)[1]
        else:
            words.append(t)
    if scope not in ("user", "project"):
        raise ValueError(f"Skill 只有 user 與 project 兩個範圍，收到 {scope!r}")
    user_dir, project_dir = skill_dirs(app.ctx.workdir, app.ctx.project.home)
    return words, user_dir if scope == "user" else project_dir, force


def _skills_add(app: App, rest: str) -> Result:
    from ..context.skill_install import SkillInstallError, install_skills

    c = app.console
    try:
        words, dest, force = _skills_target(app, rest)
        if not words:
            raise ValueError(SKILLS_USAGE)
        c.print(Text(f"從 {words[0]} 安裝 Skill 到 {dest} …", style="dim"), soft_wrap=True)
        report = install_skills(words[0], dest, only=words[1:], force=force)
    except (ValueError, SkillInstallError, OSError) as e:
        c.print(Text(str(e), style="red"), soft_wrap=True)
        return Result(error=True)
    for name in report.installed:
        c.print(Text(f"· 已安裝 {name}", style="green"))
    for name, why in report.skipped:
        c.print(Text(f"· 略過 {name}：{why}", style="yellow"), soft_wrap=True)
    if report.installed:
        refresh_project(app)
        c.print(Text("Skill 是給模型的指示：使用前請先用 /skills <名稱> 看過內容。", style="dim"))
    return Result(error=not report.installed)


def _skills_remove(app: App, rest: str) -> Result:
    from ..context.skill_install import SkillInstallError, remove_skill

    c = app.console
    try:
        words, dest, _ = _skills_target(app, rest)
        if len(words) != 1:
            raise ValueError(SKILLS_USAGE)
        sk = app.ctx.project.find_skill(words[0])
        folder = sk.path.parent.name if sk is not None and sk.path.parent.parent == dest else words[0]
        removed = remove_skill(folder, dest)
    except (ValueError, SkillInstallError, OSError) as e:
        c.print(Text(str(e), style="red"), soft_wrap=True)
        return Result(error=True)
    if not removed:
        c.print(Text(f"{dest} 裡沒有 Skill {words[0]}", style="yellow"), soft_wrap=True)
        return Result(error=True)
    refresh_project(app)
    c.print(Text(f"已移除 {dest / folder}", style="green"), soft_wrap=True)
    return Result()


@command("/skills", "[名稱|add|remove]", "列出 Skill 的來源、可用狀態與使用次數；給名稱則顯示內容；add/remove 安裝或移除",
         "info")
def cmd_skills(app: App, args: str) -> Result:
    c, p = app.console, app.ctx.project
    verb, _, rest = args.strip().partition(" ")
    if verb in ("add", "remove") and p is not None:
        return (_skills_add if verb == "add" else _skills_remove)(app, rest)
    if p is None or not p.skills:
        c.print("沒有任何 Skill（放在 ~/.agent/skills 或 <專案>/.agent/skills 的 <名稱>/SKILL.md，"
                "或用 penna skills add <git 網址> 安裝）")
        return Result(error=bool(args.strip()))
    totals = {src: p.skill_usage(src) for src in _SOURCE_LABELS}
    name = args.strip().lstrip("/")
    if name:
        sk = p.find_skill(name)
        if sk is None:
            c.print(Text(f"找不到 Skill {name}；可用：{', '.join(sorted(p.skills))}", style="red"), soft_wrap=True)
            return Result(error=True)
        return _skill_detail(app, sk, totals.get(sk.source, {}).get(sk.name))
    tool_names = app.ctx.tools.names()
    rows, replaced = [], []
    for sk in sorted(p.skills.values(), key=lambda s: s.name):
        use = totals.get(sk.source, {}).get(sk.name)
        last = time.strftime("%Y-%m-%d %H:%M", time.localtime(use.last_used)) if use and use.count else "-"
        rows.append([sk.name, _SOURCE_LABELS.get(sk.source, sk.source), str(use.count if use else 0), last,
                     _skill_status(sk, tool_names), sk.description])
        winner, old = sk, sk.shadows
        while old is not None:
            reason = ("同層重名，後者生效" if old.source == winner.source
                      else f"被{_SOURCE_LABELS.get(winner.source, winner.source)}覆蓋")
            replaced.append([old.name, _SOURCE_LABELS.get(old.source, old.source), _skill_path(old.path, p),
                             f"{_skill_path(winner.path, p)}（{reason}）"])
            winner, old = old, old.shadows
    parts = [section(c, f"Skill（{len(rows)} 個生效）",
                     data_table(["名稱", "來源", "載入次數", "最後使用", "狀態", "說明"], rows, align="left",
                                wrap_columns=(4, 5)),
                     subtitle="/skills <名稱> 看內容 · /<名稱> 直接載入")]
    if replaced:
        parts.append(section(c, "同名而未生效的 Skill",
                             data_table(["名稱", "來源", "路徑", "取代者"], replaced, align="left",
                                        wrap_columns=(2, 3))))
    for r in parts:
        c.print(r)
    return Result()


@command("/hooks", "", "列出已載入的 hooks", "config")
def cmd_hooks(app: App, args: str) -> Result:
    c = app.console
    if not app.ctx.hooks.specs:
        c.print("沒有設定任何 hook")
    for spec in app.ctx.hooks.specs:
        m = f"[{spec.matcher}] " if spec.matcher else ""
        c.print(f"  {spec.event:<17} {m}{spec.name}  ({spec.source})", soft_wrap=True)
    return Result()


@command("/team", "", "列出團隊成員與狀態", "config")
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


@command("/worktrees", "", "列出任務的 worktree", "config")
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


@command("/tasks", "", "列出任務清單", "plan")
def cmd_tasks(app: App, args: str) -> Result:
    if app.ctx.tasks is None:   # office 類型不載入任務清單
        app.console.print("這個類型沒有任務清單（任務清單是寫程式用的，profile 設成 coding 才有）。")
        return Result()
    app.console.print(app.ctx.tasks.render(), soft_wrap=True)
    return Result()


@command("/session", "", "顯示對話存檔位置", "info")
def cmd_session(app: App, args: str) -> Result:
    app.console.print(str(app.session.path), soft_wrap=True)
    return Result()


@command("/thinking", "", "切換是否顯示模型思考", "config")
def cmd_thinking(app: App, args: str) -> Result:
    app.renderer.show_thinking = not app.renderer.show_thinking
    app.console.print(f"顯示思考：{'開' if app.renderer.show_thinking else '關'}")
    return Result()


@command("/menu", "", "開啟互動指令選單", "general")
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
    if cmd_obj and cmd_obj.args.startswith("<") and not cmd_obj.interactive_empty:
        try:
            arg = (await app.input_layer.ask_text(f"{cmd_obj.name} {cmd_obj.args}：")).strip()
        except EOFError:
            return Result()
        if not arg:
            return Result()
        picked = f"{cmd_obj.name} {arg}"
    return await dispatch(picked, app)


def _mask_api_key(key: str) -> str:
    return CONFIG_SPECS["api_key"].format((key or "").strip())


_LIVE_VALUES: dict[str, Callable[[App], Any]] = {
    "model": lambda app: app.ctx.model.name or config_value(app.cfg, "model"),
    "permission_mode": lambda app: app.ctx.permissions.mode,
    "language": lambda app: app.ctx.language,
    "show_thinking": lambda app: app.renderer.show_thinking,
    "max_turns": lambda app: app.ctx.max_turns,
    "team_max_members": lambda app: (app.team.max_members if app.team is not None
                                     else config_value(app.cfg, "team_max_members")),
}
_NEXT_START_KEYS = ("browser", "worktrees", "classifier_model", "history_size")
_LEGACY_KEYS = {"ip": "base_url", "host": "base_url", "url": "base_url", "base_url": "base_url",
                "base-url": "base_url", "endpoint": "base_url",
                "api-key": "api_key", "api_key": "api_key", "apikey": "api_key", "key": "api_key",
                "model": "model"}
_LEGACY_MESSAGES = {"base_url": "端點位址已切換為 {}", "api_key": "API Key 已更新為 {}", "model": "模型已切換為 {}"}
CONFIG_USAGE = ("用法：/config list | /config get <鍵> | /config set <鍵> <值> [--scope user|project|local] | "
                "/config reset <鍵> [--scope user|project|local]（預設 local；空字串寫 \"\"）")


def live_config_value(app: App, key: str) -> Any:
    """設定鍵目前生效的值：有即時物件（ctx、renderer、team）的鍵讀即時物件，其他讀 app.cfg。"""
    getter = _LIVE_VALUES.get(key)
    return getter(app) if getter is not None else config_value(app.cfg, key)


def apply_config(app: App, key: str, value: Any) -> str:
    """把已轉型的值套進 app.cfg 與對應的即時物件；只在下次啟動生效時回傳提示文字。"""
    cfg, ctx, model = app.cfg, app.ctx, app.ctx.model
    setattr(cfg, CONFIG_FIELD.get(key, key), value)
    if key in PROFILE_REGISTRY:   # trace 的 request.guards 記的是生效值，改了就重算
        ctx.guards = profile_guards(cfg)
    if key in ("model", "base_url", "api_key"):
        if hasattr(model, "reconfigure"):
            model.reconfigure(**{key: value})
            wire = getattr(ctx.model_pool, "wire", None)   # 換了位址：重新依位址分組，共用並發上限
            if key == "base_url" and wire is not None:
                wire()
        elif key == "model":
            model.name = value
    elif key == "temperature" and hasattr(model, "temperature"):
        model.temperature = value
    elif key in SAMPLING_ENV_KEYS:
        base = Sampling.from_config(cfg)
        set_pool = getattr(ctx.model_pool, "set_base_sampling", None)
        if set_pool is not None:
            set_pool(base)
        elif hasattr(model, "sampling"):
            model.sampling = replace(base, temperature=model.sampling.temperature)
    elif key == "max_turns":
        ctx.max_turns = value
    elif key in ("context_tokens", "max_query_tokens", "compact_keep_recent", "compact_threshold",
                 "compact_clear_ratio"):
        if key == "context_tokens":
            # 這是使用者的設定，不是視窗本身：等於預設值的不算設定（和 Config.from_env 同一條規則）。
            # 節點的視窗由「設定＋探測結果」現算，壓縮門檻、狀態列分母跟著變，這裡不用另外通知它們
            cfg.context_explicit = value != DEFAULT_CONTEXT_TOKENS
            set_pool = getattr(ctx.model_pool, "set_window_setting", None)
            if set_pool is not None:
                set_pool(value if cfg.context_explicit else None)
            elif hasattr(model, "window_setting"):
                model.window_setting = value if cfg.context_explicit else None
        ctx.compaction = compaction_for(cfg)
    elif key == "show_thinking":
        app.renderer.show_thinking = value
    elif key == "language":
        ctx.language = value
    elif key == "profile":
        ctx.set_profile(value)
    elif key == "permission_mode":
        ctx.permissions.mode = value
    elif key.startswith("repetition_"):
        # 模型池的每個節點（subagent、classifier、teammate…）都要跟著換，不只 lead 的模型
        set_pool = getattr(ctx.model_pool, "set_repetition_config", None)
        if set_pool is not None:
            set_pool(repetition_config(cfg, getattr(ctx.model_pool, "repetition_config", None)))
        if hasattr(model, "repetition_config"):
            model.repetition_config = repetition_config(cfg, model.repetition_config)
    elif key == "team_max_members" and app.team is not None:
        app.team.max_members = value
    elif key in _NEXT_START_KEYS:
        return "（下次啟動生效）"
    return ""


def _apply_and_record(app: App, key: str, value: Any, scope: str, source: str) -> str:
    """apply_config，並把改前改後的生效值記進 trace；回傳 apply_config 的提示文字。"""
    old = live_config_value(app, key)
    note = apply_config(app, key, value)
    record_setting(app, scope, key, old, value, source)
    return note


async def _config_changed(app: App, key: str, value: Any, scope: str) -> None:
    """設定的生效值改變後跑 ConfigChange hook（只通知，不能擋下已套用的變更）。"""
    hooks = getattr(app.ctx, "hooks", None)
    if hooks is not None:
        # prompt / agent 類型的 ConfigChange hook 也要記進 trace，hook 的輸入會跟著進去，所以秘密只給遮過的樣子
        with judge_scope(app.session, "lead"):
            await hooks.run("ConfigChange", {"key": key, "value": _masked(key, value), "scope": scope})


def _parse_scope(rest: str) -> tuple[list[str], str]:
    """拆出 --scope X / --scope=X，回傳 (其餘字詞, 範圍)；範圍不合法時丟 ValueError。"""
    words, scope, it = [], "local", iter(rest.split())
    for w in it:
        if w == "--scope":
            scope = next(it, "")
        elif w.startswith("--scope="):
            scope = w.split("=", 1)[1]
        else:
            words.append(w)
    if scope not in SCOPES:
        raise ValueError(f"未知範圍 {scope!r}；可用 {', '.join(SCOPES)}")
    return words, scope


def _config_key(app: App, words: list[str], usage: str) -> str | None:
    if not words:
        app.console.print(Text(usage, style="yellow"))
        return None
    if words[0] not in CONFIG_SPECS:
        app.console.print(Text(f"未知設定鍵 {words[0]}；/config list 查看可調整的設定", style="red"))
        return None
    return words[0]


async def _config_list(app: App, rest: str = "") -> Result:
    c = app.console
    scopes = load_settings(app.ctx.workdir).config_scopes
    rows = [[key, spec.format(live_config_value(app, key)), scopes.get(key, "—"), Text(spec.description, style="dim")]
            for key, spec in CONFIG_SPECS.items()]
    c.print(section(c, f"可調整的設定（{len(rows)} 個）",
                    data_table(["設定鍵", "目前值", "範圍", "說明"], rows, align="left", wrap_columns=(3,)),
                    subtitle="範圍：已寫入的最高優先設定檔；— ＝ 環境變數或預設值"))
    c.print(Text(CONFIG_USAGE, style="dim"))
    return Result()


async def _config_get(app: App, rest: str) -> Result:
    key = _config_key(app, rest.split(), "用法：/config get <鍵>")
    if key is None:
        return Result(error=True)
    spec = CONFIG_SPECS[key]
    scope = load_settings(app.ctx.workdir).config_scopes.get(key, "—")
    app.console.print(f"{key} = {spec.format(live_config_value(app, key))}（範圍：{scope}）", soft_wrap=True)
    app.console.print(Text(f"  {spec.description}", style="dim"), soft_wrap=True)
    return Result()


def _pinned_message(app: App, *keys: str) -> str:
    """這些設定鍵有任何一個被管理員設定檔固定時回傳原因，否則回傳空字串。"""
    s = load_settings(app.ctx.workdir)
    pinned = [k for k in keys if k in s.managed_keys]
    return f"{'、'.join(pinned)} 由管理員設定檔固定（{s.managed_path}），不能修改" if pinned else ""


def _refuse_pinned(app: App, *keys: str) -> bool:
    """這些設定鍵有任何一個被管理員設定檔固定時，印出原因並回傳 True。"""
    msg = _pinned_message(app, *keys)
    if msg:
        app.console.print(Text(msg, style="red"))
    return bool(msg)


@dataclass
class ConfigChange:
    """change_config 的結果。changed：目前生效值已改變（呼叫端要跑 ConfigChange hook）。"""
    message: str
    style: str
    error: bool = False
    changed: bool = False
    value: Any = None


def change_config(app: App, key: str, raw: Any, scope: str = "local", source: str = "/config set") -> ConfigChange:
    """把一個設定鍵寫進 scope 的設定檔並套用到目前的對話。/config set 與 Settings 頁共用；
    生效值有變時記一筆 SettingChanged（source 是誰改的）。寫不進設定檔時 scope 記 session：只有本次對話有效。"""
    pinned = _pinned_message(app, key)
    if pinned:
        return ConfigChange(pinned, "red", error=True)
    spec = CONFIG_SPECS[key]
    try:
        value = spec.coerce(raw)
    except ValueError as e:
        return ConfigChange(str(e), "red", error=True)
    workdir = app.ctx.workdir
    path = settings_path_for_scope(scope, workdir)
    if not save_setting(key, value, scope, workdir):
        note = _apply_and_record(app, key, value, "session", source)
        return ConfigChange(f"{key} = {spec.format(value)}（設定檔格式異常，僅本次對話有效：{path}）{note}", "yellow",
                            changed=True, value=value)
    winner = load_settings(workdir).config_scopes.get(key, scope)
    if winner != scope:
        # 寫進較低優先的範圍：下次啟動仍由 winner 決定，本次也維持一致、不改目前值
        return ConfigChange(f"已寫入 {scope}：{path}；但 {winner} 範圍的設定優先，目前值維持 "
                            f"{spec.format(live_config_value(app, key))}", "yellow")
    note = _apply_and_record(app, key, value, scope, source)
    return ConfigChange(f"{key} = {spec.format(value)}（已寫入 {scope}：{path}）{note}", "green",
                        changed=True, value=value)


async def _config_set(app: App, rest: str) -> Result:
    c = app.console
    try:
        words, scope = _parse_scope(rest)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
        return Result(error=True)
    key = _config_key(app, words, "用法：/config set <鍵> <值> [--scope user|project|local]")
    if key is None:
        return Result(error=True)
    if len(words) < 2:
        c.print(Text(f"請提供 {key} 的值（空字串請寫 \"\"）", style="yellow"))
        return Result(error=True)
    # 值取 rest 裡鍵之後的原文（去掉 --scope），保留內部的連續空白
    raw = re.sub(r"(?:^|\s)--scope(?:=|\s+)\S*", " ", rest).strip().split(None, 1)[1]
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1]
    ch = change_config(app, key, raw, scope)
    c.print(Text(ch.message, style=ch.style), soft_wrap=True)
    if ch.changed:
        await _config_changed(app, key, ch.value, scope)
    return Result(error=ch.error)


async def _config_reset(app: App, rest: str) -> Result:
    c = app.console
    try:
        words, scope = _parse_scope(rest)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
        return Result(error=True)
    key = _config_key(app, words, "用法：/config reset <鍵> [--scope user|project|local]")
    if key is not None and _refuse_pinned(app, key):
        return Result(error=True)
    if key is None:
        return Result(error=True)
    workdir, spec = app.ctx.workdir, CONFIG_SPECS[key]
    winner = load_settings(workdir).config_scopes.get(key)
    removed = reset_setting(key, scope, workdir)
    head = f"已從 {scope} 移除 {key}" if removed else f"{scope} 範圍沒有設定 {key}"
    if not removed or winner != scope:
        # 移除的不是生效中的那一層（或什麼都沒移除）：目前值（含命令列旗標、/mode）維持不變
        c.print(Text(f"{head}；目前值維持 {spec.format(live_config_value(app, key))}", style="yellow"),
                soft_wrap=True)
        return Result()
    # 移除後由剩下的範圍決定生效值；都沒有就回到環境變數與預設值
    saved = load_settings(workdir).saved_value(key)
    try:
        value = spec.coerce(saved if saved is not None else config_value(Config.from_env(), key))
    except ValueError as e:
        c.print(Text(f"{head}；但回復後的值不合法，目前值維持不變：{e}", style="red"), soft_wrap=True)
        return Result()
    note = _apply_and_record(app, key, value, scope, "/config reset")
    c.print(Text(f"{head}；目前值 {spec.format(value)}{note}", style="green"), soft_wrap=True)
    await _config_changed(app, key, value, scope)
    return Result()


def config_rows(app: App) -> list[ConfigRow]:
    """Settings 頁 Config 分頁的每一列：目前生效值、寫在哪個範圍、能不能改。"""
    s = load_settings(app.ctx.workdir)
    rows = []
    for key, spec in CONFIG_SPECS.items():
        live = live_config_value(app, key)
        choices = spec.choices
        if key == "permission_mode":
            choices = tuple(m for m in MODES if m not in app.ctx.permissions.disabled_modes)
        kind = "bool" if spec.kind == "bool" else ("choice" if choices else "text")
        if spec.secret or live is None:
            raw = ""
        else:
            raw = json.dumps(live, ensure_ascii=False) if spec.kind == "json" else str(live)
        rows.append(ConfigRow(key=key, shown=spec.format(live), raw=raw, kind=kind, choices=tuple(choices),
                              current=live, scope=s.config_scopes.get(key, "—"), description=spec.description,
                              locked=key in s.managed_keys, secret=spec.secret))
    return rows


async def open_settings(app: App, tab: str) -> bool:
    """有互動輸入層時開啟 Settings 頁（Status／Config／Usage／Stats 分頁）並等它關閉；開不了回傳 False，
    呼叫端改印靜態內容（非 TTY、網頁、-p 模式）。設定頁裡的修改寫進 local 範圍，關閉後才跑 ConfigChange hook。"""
    opener = getattr(app.input_layer, "open_panel", None)
    if opener is None or not _can_prompt(app):
        return False
    changes: list[tuple[str, Any]] = []

    def on_set(key: str, raw: Any) -> tuple[bool, str]:
        ch = change_config(app, key, raw, "local", "settings_panel")
        if ch.changed:
            changes.append((key, ch.value))
        return not ch.error, ch.message

    def view(builder):
        return lambda width: rich_lines(builder(app, _measure_console(app, width)), width)

    panel = SettingsPanel(tab=tab, rows=lambda: config_rows(app), on_set=on_set,
                          views={"Status": view(status_view), "Usage": view(usage_view), "Stats": view(stats_view)})
    if not await opener(panel):
        return False
    for key, value in changes:
        await _config_changed(app, key, value, "local")
    if changes:
        latest = {k: v for k, v in changes}
        shown = "、".join(f"{k} = {CONFIG_SPECS[k].format(v)}" for k, v in latest.items())
        app.console.print(Text(f"已修改設定（local）：{shown}", style="green"), soft_wrap=True)
    return True


def _measure_console(app: App, width: int) -> Console:
    """分頁內容用的量尺：寬度跟著設定頁，編碼跟著真正的終端機（印不出的方塊字元照樣降級）。"""
    import io

    enc = getattr(app.console, "encoding", None) or "utf-8"
    file = type("EncodedStringIO", (io.StringIO,), {"encoding": enc})()
    return Console(file=file, width=width, force_terminal=True, highlight=False)


_CONFIG_SUBCOMMANDS: dict[str, Callable[[App, str], Awaitable[Result]]] = {
    "list": _config_list, "get": _config_get, "set": _config_set, "reset": _config_reset,
}


@command("/settings", "[list|get|set|reset] …",
         "開啟 Settings 頁，用方向鍵選設定、Enter 修改；也可用 list/get/set/reset 子指令（別名 /config）", "config", aliases=("/config",))
async def cmd_settings(app: App, args: str) -> Result:
    """/config list|get|set|reset 調整 CONFIG_SPECS 裡的設定；舊用法 ip|api-key|model 寫入本機設定檔。"""
    from ..context.settings import local_settings_path, save_local_model_settings

    raw = args.strip()
    path = app.ctx.permissions.local_settings or local_settings_path(app.ctx.workdir)
    if not raw and await open_settings(app, "Config"):
        return Result()
    if not raw:
        clf = app.ctx.permissions.classifier
        clf_desc = ("self（共用主模型）" if clf is not None and clf.model is app.ctx.model
                    else (getattr(clf.model, "name", "custom") if clf is not None else "未掛載"))
        rows = [
            ("端點位址", app.cfg.base_url),
            ("API Key", _mask_api_key(app.cfg.api_key)),
            ("模型", app.ctx.model.name or app.cfg.model or "(自動偵測)"),
            ("上下文視窗", f"{effective_window(app.ctx, app.cfg):,} tokens"),
            ("分類器", clf_desc),
            ("本機設定檔", str(path)),
        ]
        app.console.print(section(app.console, "模型與端點設定", kv_table(rows)))
        app.console.print(Text("用法：/settings ip <主機:埠或網址> | /settings api-key <金鑰> | /settings model <名稱>",
                               style="dim"))
        return await _config_list(app)

    sub, _, val = raw.partition(" ")
    sub_l = sub.lower()
    handler = _CONFIG_SUBCOMMANDS.get(sub_l)
    if handler is not None:
        return await handler(app, val)
    val = val.strip()
    if not val:
        app.console.print(Text(f"請提供 {sub} 的值，例如：/settings ip 127.0.0.1:8080", style="yellow"))
        return Result(error=True)
    key = _LEGACY_KEYS.get(sub_l)
    if key is None:
        app.console.print(Text(f"未知設定項目 {sub}；支援 ip、api-key、model，或 /config set <鍵> <值>", style="red"))
        return Result(error=True)
    if _refuse_pinned(app, key):
        return Result(error=True)
    value = CONFIG_SPECS[key].coerce(val)
    old = live_config_value(app, key)
    apply_config(app, key, value)
    saved = save_local_model_settings(path, **{key: value})
    record_setting(app, "local" if saved else "session", key, old, value, "/settings")
    note = f"（已寫入 {path.name}）" if saved else "（設定檔格式異常，僅本次對話有效）"
    shown = CONFIG_SPECS[key].format(value)
    app.console.print(Text(f"{_LEGACY_MESSAGES[key].format(shown)} {note}", style="green"))
    await _config_changed(app, key, value, "local")
    return Result()


@command("/trust", "[add|remove]", "檢視或管理本專案資料夾的信任狀態（使用者層的 trust.json）", "perm")
def cmd_trust(app: App, args: str) -> Result:
    """檢視、加入或移除目前工作區在使用者層 trust.json 中的信任記錄。"""
    from ..permission.trust import TrustStore, normalize_dir

    sub = args.strip().lower()
    store = TrustStore.load()
    if sub in ("add", "yes", "on"):
        ok = store.trust(app.ctx.workdir)
        msg = (f"已信任並寫入 {store.path}。專案的 hook、MCP 伺服器與端點設定要重新啟動 penna 才會載入。"
               if ok else "寫入失敗")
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
        ("信任狀態", "已信任（持久化）" if trusted else "未持久化（沒有信任記錄；專案有 hook、MCP 或端點設定時受限）"),
        ("狀態檔位置", str(store.path)),
    ]
    app.console.print(section(app.console, "工作區信任狀態", kv_table(rows)))
    app.console.print(Text("用法：/trust add 寫入信任 | /trust remove 移除信任", style="dim"))
    return Result()


@command("/rewind", "[id]", "回溯工作區檔案到先前的檢查點快照（不動 git 歷史）", "session")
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
    app.session.record(ev.WorkspaceRewound(checkpoint_id=cp.id, label=cp.label, tree_sha=cp.tree_sha, turn=cp.turn))
    label = f"「{cp.label}」" if cp.label else ""
    c.print(Text(f"已回溯工作區至檢查點 #{cp.id} {label}（tree {cp.tree_sha[:8]}，git HEAD 未更動）", style="green"))
    return Result()


COMMANDS.sort(key=lambda c: _GROUP_ORDER.get(c.group, 99))


def skill_command_prompt(line: str, project: Any, session: Session | None = None) -> str | None:
    """`/<skill 名稱> 其他文字` → 這次請求的使用者訊息（含 skill 全文），並記一次載入（給了 session 時也寫進對話存檔與 trace）。
    不是 skill（或與內建指令、別名同名，內建優先）時回傳 None。讀不到 skill 檔時丟 OSError。"""
    parts = line.strip().split(None, 1)   # 名稱後面接空格、Tab 或換行都算
    head, rest = (parts + ["", ""])[:2]
    if project is None or len(head) < 2 or not head.startswith("/"):
        return None
    if ALIASES.get(head.lower(), head.lower()) in HANDLERS:
        return None
    skill = project.find_skill(head[1:])
    if skill is None:
        return None
    message = skill_command_message(skill, head, rest.strip())
    project.record_skill_use(skill, via="slash")
    if session is not None:
        session.record(ev.SkillLoaded(name=skill.name, source=skill.source, path=str(skill.path), via="slash"))
    return message


async def dispatch(line: str, app: App) -> Result:
    """跑一行指令。回傳 Result（exit / run_prompt 由 CLI 處理）。"""
    cmd, _, rest = line.partition(" ")
    cmd = ALIASES.get(cmd.lower(), cmd.lower())
    fn = HANDLERS.get(cmd)
    if fn is None:
        try:
            prompt = skill_command_prompt(line, getattr(app.ctx, "project", None), app.session)
        except OSError as e:
            app.console.print(Text(f"無法讀取 skill：{e}", style="red"))
            return Result()
        if prompt:
            return Result(run_prompt=prompt)
        app.console.print(Text(f"未知指令 {cmd}，/help 看說明", style="red"))
        return Result()
    out = fn(app, rest)
    if hasattr(out, "__await__"):
        out = await out
    sync_state(app)
    return out
