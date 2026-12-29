"""Workspace planning, permission, MCP, background activity, and trust slash commands."""

from __future__ import annotations

import shlex
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from rich.console import Console
from rich.syntax import Syntax
from rich.text import Text

from penna.cli.commands.registry import (
    App,
    Result,
    active_screen,
    ask,
    can_prompt,
    command,
    record_setting,
    refresh_project,
    reload_agent_defs,
    set_mode,
    settings_reload_inputs,
    sync_slash_commands,
)
from penna.cli.render import data_table, diagnostic_warning, kv_table, section
from penna.cli.tui_state import Choice
from penna.cli.views import project_shell_rows
from penna.config.modes import MODES, normalize_mode
from penna.config.rules import Rule, parse_rule
from penna.permission.engine import (
    CLASSIFIER_DISABLED_JUDGES_REASON,
    CLASSIFIER_UNAVAILABLE_ROUTE_REASON,
    MODE_LABELS,
    mode_table,
)
from penna.permission.trust import TrustStore, normalize_dir, scan_workspace_risks
from penna.runtime.core.loop import ERROR_NOTE, INTERRUPTED_NOTE
from penna.runtime.subagent.registry import MAIN
from penna.task.worktree import WorktreeManager
from penna.tools.plan_mode import plan_file_path, write_plan_file
from penna.tools.remote import RemoteError
from penna.utils.gitroot import project_trust_root
from penna.utils.remote import normalize_remote_posix

if TYPE_CHECKING:
    from penna.tools.remote import RemoteBashResult, RemoteStatResult, RemoteWorkspace

INIT_GUIDE = (
    "Cover: what the project is, the directory layout, the exact build, test and lint commands, coding "
    "conventions, and rules an agent must not break. Take every command and rule from files you read "
    "(package manifests, CI config, existing docs); never invent one. Keep it under {limit} characters, "
    "because penna loads at most that much. Write it in {language}."
)


@runtime_checkable
class _RemoteWorkspaceProto(Protocol):
    canonical_uri: str
    cwd: str
    active_cwd: str

    async def stat(self, path: str) -> RemoteStatResult: ...

    async def ensure_connected(self) -> None: ...

    async def run_bash(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: float | None = None,
    ) -> RemoteBashResult: ...


def _remote_workspace(app: App) -> _RemoteWorkspaceProto | RemoteWorkspace | None:
    if bool(getattr(app.agent, "is_remote", False)):
        remote_attr: object = getattr(app.agent, "remote", None)
        if isinstance(remote_attr, _RemoteWorkspaceProto):
            return remote_attr
    services = getattr(app.agent, "services", None)
    svc_remote: object = getattr(services, "remote", None) if services is not None else None
    if isinstance(svc_remote, _RemoteWorkspaceProto):
        return svc_remote
    return None


@command("/approve", "", "展開待核准的背景子代理權限請求（同 Alt+A）", "perm")
def cmd_approve(app: App, args: str) -> Result:
    screen = active_screen(app)
    opener = getattr(screen, "open_deferred_approval", None)
    if not callable(opener):
        app.console.print(Text("目前沒有待核准的背景權限請求", style="dim"))
        return Result()
    if opener():
        app.console.print(Text("已展開待核准的背景權限請求", style="dim"))
    else:
        app.console.print(Text("目前沒有待核准的背景權限請求", style="dim"))
    return Result()


def _plan_path(app: App) -> Path:
    remote = _remote_workspace(app)
    return plan_file_path(
        app.agent.scope.workdir,
        app.agent.scope.session.id,
        is_remote=remote is not None,
        remote_uri=remote.canonical_uri if remote is not None else "",
    )


@command("/plan", "[需求]", "切到 plan 模式並請模型提出計畫（唯讀，存檔至 ~/.penna/projects/.../plans/）", "plan")
def cmd_plan(app: App, args: str) -> Result:
    set_mode(app, "plan", "/plan")
    plan_file = _plan_path(app)
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    request = args.strip() or "根據目前對話的脈絡，提出接下來的執行計畫。"
    if not plan_file.exists():
        plan_file.write_text(f"# Plan ({app.agent.scope.session.id})\n\nRequest: {request}\n", encoding="utf-8")
    app.console.print(f"已切到 plan 模式（只讀；計畫檔：{plan_file}）")
    return Result(run_prompt=(
        f"(I switched to plan mode. Investigate read-only, then present a concrete plan for: {request}\n"
        "Number the steps, list the files you will touch, and call out risks and verification steps. "
        "Do not modify anything yet — wait for the user to approve with /build.)"
    ))


@command("/init", "[補充說明]", "掃描專案並寫出根目錄的 AGENTS.md（已存在時先列出修改並等你確認）", "plan")
async def cmd_init(app: App, args: str) -> Result:
    cfg = app.cfg
    if cfg is None:
        app.console.print(Text("缺少設定物件，無法執行 /init", style="red"))
        return Result(error=True)
    guide = INIT_GUIDE.format(limit=cfg.instruction_max_chars, language=app.agent.config.language or "English")
    extra = f"\nExtra instructions from the user: {args.strip()}" if args.strip() else ""
    remote = _remote_workspace(app)
    if remote is not None:
        target_label = normalize_remote_posix(remote.cwd, "AGENTS.md")
        try:
            st = await remote.stat(target_label)
            exists = st.exists
        except (RemoteError, OSError) as e:
            app.console.print(Text(f"無法檢查遠端 {target_label}：{e}", style="red"), soft_wrap=True)
            return Result(error=True)
    else:
        target = app.agent.scope.workdir / "AGENTS.md"
        target_label = str(target)
        exists = target.exists()
    if exists:
        app.console.print(f"{target_label} 已存在：模型會先列出要修改的內容，你確認後才寫入。")
        prompt = (
            f"(/init) {target_label} already exists. Read it, then scan the project. {guide}\n"
            "Reply with a numbered list of the changes you propose (additions, corrections, removals) and "
            "stop. Do not edit the file in this turn; apply the changes only after the user confirms."
        )
    else:
        app.console.print(f"掃描專案後寫出 {target_label}")
        prompt = f"(/init) Scan the project, then create {target_label} with the Write tool. {guide}"
    return Result(run_prompt=prompt + extra)


@command("/build", "", "離開 plan 模式，自動建立檢查點並照計畫實作", "plan")
async def cmd_build(app: App, args: str) -> Result:
    cfg = app.agent.config
    was_plan = cfg.mode == "plan"
    cp_id = await app.agent.take_pre_build_checkpoint()
    if cp_id is not None:
        app.console.print(Text(f"· 已建立 pre-build 檢查點 #{cp_id}（可用 /rewind 還原）", style="dim"))
    if was_plan:
        back = cfg.pre_plan_mode or "default"
        set_mode(app, back, "/build")
        app.console.print(f"已切回 {back} 模式" + ("（寫入類工具會再詢問）" if back == "default" else ""))
    plan_file = _plan_path(app)
    has_assistant_plan = False
    if was_plan:
        for m in reversed(app.agent.scope.session.messages):
            if (
                m.get("role") == "assistant"
                and str(m.get("content") or "").strip()
                and m.get("content") not in (INTERRUPTED_NOTE, ERROR_NOTE)
            ):
                write_plan_file(plan_file, str(m["content"]))
                has_assistant_plan = True
                break
    plan_note = ""
    if has_assistant_plan and plan_file.is_file():
        body = plan_file.read_text(encoding="utf-8", errors="replace").strip()
        if body:
            plan_note = f'\n\n<approved-plan path="{plan_file.name}">\n{body[:8000]}\n</approved-plan>'
    request = args.strip() or "照你剛才提出的計畫實作，做完一步就簡短回報一次。"
    return Result(run_prompt=request + plan_note)


async def _run_remote_diff(
    remote: _RemoteWorkspaceProto | RemoteWorkspace,
    raw_stripped: str,
    stat_only: bool,
    console: Console,
) -> tuple[str | None, bool, bool]:
    """Run `git diff` over RemoteWorkspace. Returns (diff_text_or_None, effective_stat_only, had_error)."""
    if stat_only:
        remote_argv = ["git", "diff", "--stat"]
    elif raw_stripped:
        try:
            extra_args = shlex.split(raw_stripped)
        except ValueError as e:
            console.print(Text(f"無法解析 /diff 參數：{e}", style="red"))
            return None, stat_only, True
        remote_argv = ["git", "diff", *extra_args]
        stat_only = any(tok in ("--stat", "-s") for tok in extra_args)
    else:
        remote_argv = ["git", "diff"]
    try:
        await remote.ensure_connected()
        res = await remote.run_bash(shlex.join(remote_argv), cwd=remote.active_cwd, timeout=30.0)
    except (RemoteError, OSError) as e:
        console.print(Text(f"無法執行遠端 git diff：{e}", style="red"))
        return None, stat_only, False
    if res.timed_out:
        console.print(Text("無法執行遠端 git diff：命令逾時（超過 30 秒）", style="red"))
        return None, stat_only, False
    if res.cancelled:
        console.print(Text("遠端 git diff 已取消", style="yellow"))
        return None, stat_only, False
    if res.exit_code != 0:
        console.print(Text(res.output.strip() or "目前遠端目錄不是 git repo", style="yellow"))
        return None, stat_only, False
    return res.output.strip(), stat_only, False


@command("/diff", "", "檢視目前工作區尚未 commit 的 git diff", "plan")
async def cmd_diff(app: App, args: str) -> Result | None:
    c = app.console
    raw_stripped = args.strip()
    raw = raw_stripped.lower()
    layer = app.input_layer
    if not raw and can_prompt(app) and layer is not None:
        choices = [
            Choice("full", "完整 diff", value="full"),
            Choice("stat", "變更摘要 (stat)", value="stat"),
        ]
        picked = (await ask(layer.ask_choice, "選擇 diff 檢視方式：", choices, default="full")).lower()
        if not picked:
            return Result()
        stat_only = picked == "stat"
    else:
        stat_only = raw in ("stat", "--stat", "-s")
    remote = _remote_workspace(app)
    if remote is not None:
        out_or_none, stat_only, had_error = await _run_remote_diff(remote, raw_stripped, stat_only, c)
        if out_or_none is None:
            return Result(error=had_error)
        out = out_or_none
    else:
        cmd = ["git", "diff", "--stat"] if stat_only else ["git", "diff"]
        try:
            r = subprocess.run(
                cmd,
                cwd=str(app.agent.scope.workdir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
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
        out = "\n".join(lines[:200]) + f"\n... ({len(lines) - 200} more lines)"
    if stat_only:
        c.print(section(c, "工作區變更統計（git diff --stat）", Text(out)))
    else:
        c.print(section(c, "工作區變更（git diff）", Syntax(out, "diff", theme="ansi_dark", word_wrap=False)))
    return None


@command("/mcp", "", "檢視或重新連線設定好的 MCP 伺服器", "config")
async def cmd_mcp(app: App, args: str) -> Result | None:
    c = app.console
    mgr = app.agent.services.mcp
    if mgr is None or not getattr(mgr, "configs", None):
        c.print("尚未設定任何 MCP 伺服器（可在 .penna/mcp.json 或 .penna/settings.json 新增 mcpServers）")
        return Result()
    raw = args.strip()
    parts = raw.split()
    layer = app.input_layer
    if not parts and can_prompt(app) and layer is not None:
        choices = [
            Choice("status", "查看伺服器狀態", value="status"),
            Choice("reload", "全部重載", "重新連線所有 MCP 伺服器", value="reload"),
        ]
        for sname in mgr.configs:
            choices.append(Choice(f"reconnect:{sname}", f"重連 {sname}", value=f"reconnect:{sname}"))
        picked = await ask(layer.ask_choice, "選擇 MCP 操作：", choices, default="status")
        if not picked:
            return Result()
        if picked == "reload":
            parts = ["reload"]
        elif picked.startswith("reconnect:"):
            parts = ["reconnect", picked.split(":", 1)[1]]
        else:
            parts = ["status"]
    if parts and parts[0].lower() in ("reconnect", "reload", "restart"):
        target = parts[1] if len(parts) > 1 else None
        statuses = await mgr.reconnect(app.agent.scope.tools, name=target)
        for st in statuses:
            if st.connected:
                c.print(Text(f"MCP {st.name} 已重新連線（{st.tool_count} 個延遲工具）", style="green"))
            else:
                c.print(Text(f"MCP {st.name} 連線失敗：{st.error}", style="red"))
        return Result()
    rows: list[list[object]] = []
    for st in mgr.status_list():
        rows.append([
            st.name,
            "connected" if st.connected else "disconnected",
            str(st.tool_count),
            st.error or "—",
        ])
    c.print(section(c, "MCP 伺服器狀態",
                    data_table(["名稱", "狀態", "工具數", "備註"], rows, align="left")))
    return None


def _auto_classifier_notice(app: App) -> str:
    perms = getattr(app.agent.services, "permissions", None)
    if perms is None or getattr(perms, "classifier", None) is not None:
        return ""
    reason = str(getattr(perms, "classifier_disabled_reason", "") or "").strip()
    if reason:
        return reason
    judges_on = bool(
        getattr(getattr(app, "cfg", None), "llm_judges_enabled", False)
        or getattr(getattr(app.agent, "config", None), "llm_judges_enabled", False)
    )
    return CLASSIFIER_DISABLED_JUDGES_REASON if not judges_on else CLASSIFIER_UNAVAILABLE_ROUTE_REASON


def _print_auto_classifier_notice(app: App, mode: str) -> None:
    if mode != "auto":
        return
    notice = _auto_classifier_notice(app)
    if notice:
        app.console.print(diagnostic_warning(notice, console=app.console), soft_wrap=True)


@command("/mode", "", "切換權限模式", "perm")
async def cmd_mode(app: App, args: str) -> Result | None:
    c = app.console
    want = args.strip()
    layer = app.input_layer
    if not want:
        if can_prompt(app) and layer is not None:
            choices = [Choice(str(i), m, MODE_LABELS[m], value=m) for i, m in enumerate(MODES, 1)]
            want = await ask(layer.ask_choice, "選擇權限模式：", choices, default=app.agent.config.mode)
            if not want:
                return Result()
        else:
            c.print(f"目前權限模式：{app.agent.config.mode}")
            _print_auto_classifier_notice(app, app.agent.config.mode)
            c.print(mode_table())
            return Result()
    try:
        mode = normalize_mode(want)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
        c.print(mode_table())
        return Result()
    set_mode(app, mode, "/mode")
    screen = getattr(layer, "screen", None)
    invalidate = getattr(screen, "invalidate_status", None)
    if callable(invalidate):
        invalidate()
    c.print(f"權限模式：{app.agent.config.mode}")
    _print_auto_classifier_notice(app, app.agent.config.mode)
    return None


@command("/permissions", "", "列出權限模式與 allow / ask / deny 規則", "perm", aliases=("/perm", "/rules"))
def cmd_permissions(app: App, args: str) -> Result | None:
    p, c = app.agent.services.permissions, app.console
    mode = app.agent.config.mode
    c.print(f"權限模式：{mode}")
    c.print(Text(f"  {MODE_LABELS[mode]}", style="dim"))
    _print_auto_classifier_notice(app, mode)
    for label, rules in (
        ("allow", p.allow),
        ("本次對話 allow", p.session_allow),
        ("ask", p.ask),
        ("deny", p.deny),
    ):
        c.print(f"  {label}：", end="")
        c.print((Text("、".join(r.with_source_label() for r in rules)) if rules else Text("無", style="dim")), soft_wrap=True)
    if p.local_settings:
        c.print(Text(f"「一律允許」寫入：{p.local_settings}", style="dim"))
    return None


def _add_permission_rule(app: App, raw: str, target: list[Rule], label: str, key: str, source: str) -> Result:
    try:
        rule = parse_rule(raw.strip(), "session")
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
    return _add_permission_rule(app, args, app.agent.services.permissions.session_allow, "一律允許", "permissions.allow", "/allow")


@command("/deny", "<規則>", "本次對話一律拒絕，例：/deny Bash(rm *)", "perm")
def cmd_deny(app: App, args: str) -> Result:
    return _add_permission_rule(app, args, app.agent.services.permissions.deny, "一律拒絕", "permissions.deny", "/deny")


@command("/tools", "", "列出已註冊的工具", "perm")
def cmd_tools(app: App, args: str) -> Result | None:
    c = app.console
    tools = sorted(app.agent.scope.tools.tools.values(), key=lambda t: t.name)
    rows: list[list[object]] = [
        [t.name, "唯讀" if t.read_only else t.kind, Text(t.description.splitlines()[0], style="dim")]
        for t in tools
    ]
    c.print(section(
        c,
        f"工具（{len(tools)} 個）",
        data_table(["名稱", "種類", "說明"], rows, align="left", wrap_columns=(2,)),
    ))
    return None


@command("/hooks", "", "列出已載入的 hooks", "config")
def cmd_hooks(app: App, args: str) -> Result | None:
    c = app.console
    if not app.agent.services.hooks.specs:
        c.print("沒有設定任何 hook")
    for spec in app.agent.services.hooks.specs:
        m = f"[{spec.matcher}] " if spec.matcher else ""
        c.print(f"  {spec.event:<17} {m}{spec.name}  ({spec.source})", soft_wrap=True)
    return None


@command("/jobs", "", "開啟背景活動檢視器（檢視背景子代理、背景 Shell 與系統活動）", "config")
def cmd_jobs(app: App, args: str) -> Result | None:
    arg = args.strip().lower()
    c = app.console
    if arg:
        c.print(Text("未知的選項，請直接輸入 /jobs 開啟背景活動檢視器", style="yellow"))
        return Result(error=True)
    screen = getattr(getattr(app, "input_layer", None), "screen", None)
    open_viewer = getattr(screen, "open_activity_viewer", None)
    if callable(open_viewer) and open_viewer():
        return Result()
    now = time.monotonic()
    reg = getattr(app.agent.services, "agent_registry", None)
    jobs_mgr = getattr(app.agent.services, "jobs", None)
    reg_rows = [r for r in (reg.snapshot(now) if reg is not None else ()) if r.name != MAIN]
    sh_rows = project_shell_rows(jobs_mgr.jobs, now) if jobs_mgr is not None else []
    rows_all = [*reg_rows, *sh_rows]
    if not rows_all:
        c.print(Text("目前沒有背景活動紀錄", style="dim"))
        return Result()
    table_rows: list[list[object]] = [
        [r.title or r.name, r.kind, r.status, r.activity or "—"]
        for r in rows_all
    ]
    c.print(section(
        c,
        f"背景活動摘要（{len(table_rows)} 項）",
        data_table(["名稱", "類型", "狀態", "活動"], table_rows, align="left", wrap_columns=(3,)),
    ))
    return Result()


@command("/agents", "", "列出所有具名代理（Named Agents）定義", "config")
def cmd_agents(app: App, args: str) -> Result | None:
    arg = args.strip().lower()
    c = app.console
    if arg not in ("", "list", "--defs"):
        c.print(Text("未知的選項，請輸入 /agents 列出具名代理，或輸入 /jobs 開啟背景活動檢視器", style="yellow"))
        return Result(error=True)
    refresh_project(app)
    defs = app.agent.services.agent_defs
    if defs is None or not (defs.agents or defs.errors):
        c.print("沒有任何具名 agent（放在 ~/.penna/agents 或 <專案>/.penna/agents 的 <名稱>.md，"
                "frontmatter 要有 description，name 缺省時使用檔名）")
        return Result()
    if defs.agents:
        labels = {"builtin": "內建", "user": "使用者", "project": "專案", "plugin": "外掛套件"}
        rows: list[list[object]] = [
            [a.name, labels.get(a.source, a.source), a.description]
            for a in (defs.agents[n] for n in defs.names())
        ]
        c.print(section(
            c,
            f"具名 agent（{len(rows)} 個）",
            data_table(["名稱", "來源", "說明"], rows, align="left", wrap_columns=(2,)),
            subtitle="Agent 工具的 subagent_type 參數用名稱呼叫 · 已自動熱重載",
        ))
    for err in defs.errors:
        c.print(Text(f"載入問題：{err}", style="yellow"), soft_wrap=True)
    return Result()


@command("/worktrees", "", "列出任務的 worktree", "config")
def cmd_worktrees(app: App, args: str) -> Result | None:
    c = app.console
    wt_mgr = app.agent.services.worktrees
    if wt_mgr is None:
        c.print("worktree 功能已關閉（AGENT_WORKTREES=false）")
        return Result()
    if not isinstance(wt_mgr, WorktreeManager):
        active = app.agent.scope.active_worktree
        if active is not None and active.is_remote:
            c.print(f"目前位於遠端 SSH worktree：{active.path}（分支 {active.branch}）")
        else:
            c.print("遠端 SSH worktree 可由 EnterWorktree / ExitWorktree / MergeWorktree 管理")
        return Result()
    wts = wt_mgr.list()
    if not wts:
        c.print("沒有任務 worktree" + ("" if wt_mgr.is_git() else "（工作目錄不是 git repo）"))
        return Result()
    rows: list[list[object]] = [[f"#{w.task_id}", w.branch, str(w.path)] for w in wts]
    c.print(section(
        c,
        f"任務 worktree（{len(wts)} 個）",
        data_table(["任務", "分支", "路徑"], rows, align="left", wrap_columns=(2,)),
    ))
    return None


@command("/tasks", "", "列出任務清單", "plan")
def cmd_tasks(app: App, args: str) -> Result | None:
    if app.agent.services.tasks is None:
        app.console.print("這個工作階段尚未啟用任務清單。")
        return Result()
    app.console.print(app.agent.services.tasks.render(), soft_wrap=True)
    return None


@command("/trust", "", "檢視或管理本專案資料夾的信任狀態（使用者層的 trust.json）", "perm")
async def cmd_trust(app: App, args: str) -> Result | None:
    sub = args.strip().lower()
    store = TrustStore.load()
    remote = getattr(app.agent.services, "remote", None)
    layer = app.input_layer
    if remote is not None:
        trust_uri = remote.canonical_uri
        if not sub and can_prompt(app) and layer is not None:
            trusted = store.is_trusted(trust_uri)
            state_label = "已信任" if trusted else "未信任"
            choices = [
                Choice("trust", "信任此遠端工作區", f"寫入 {trust_uri}", value="add"),
                Choice("untrust", "撤銷信任", f"移除 {trust_uri} 信任記錄", value="remove"),
                Choice("cancel", "取消", value="cancel"),
            ]
            sub = (await ask(
                layer.ask_choice,
                f"遠端工作區信任狀態：{state_label}（{trust_uri}）",
                choices,
                default="cancel" if trusted else "trust",
            )).lower()
            if not sub or sub == "cancel":
                return Result()
        if sub in ("add", "yes", "on"):
            ok = store.trust(trust_uri)
            if not ok:
                app.console.print(Text("寫入失敗", style="red"))
                return Result()
            if app.cfg is not None:
                app.cfg.restrict_project = False
            app.console.print(Text(f"已信任 {trust_uri} 並寫入 {store.path}。", style="green"), soft_wrap=True)
            return Result()
        if sub in ("remove", "rm", "revoke", "off"):
            ok = store.untrust(trust_uri)
            msg = f"已移除信任記錄（{store.path}）" if ok else "更新失敗"
            app.console.print(Text(msg, style="yellow" if ok else "red"))
            return Result()
        if sub:
            app.console.print(Text("無效的選項，請直接輸入 /trust 開啟選單", style="yellow"))
            return Result()
        trusted = store.is_trusted(trust_uri)
        rows = [
            ("遠端工作區", trust_uri),
            ("信任狀態", "已信任（持久化）" if trusted else "未持久化"),
            ("狀態檔位置", str(store.path)),
        ]
        app.console.print(section(app.console, "遠端工作區信任狀態", kv_table(rows)))
        return Result()
    workdir = app.agent.scope.workdir
    trust_root = project_trust_root(workdir)
    if not sub and can_prompt(app) and layer is not None:
        trusted = store.is_trusted(workdir)
        state_label = "已信任" if trusted else "未信任"
        choices = [
            Choice("trust", "信任此工作區", f"寫入 {normalize_dir(trust_root)}", value="add"),
            Choice("untrust", "撤銷信任", f"移除 {normalize_dir(trust_root)} 信任記錄", value="remove"),
            Choice("cancel", "取消", value="cancel"),
        ]
        sub = (await ask(
            layer.ask_choice,
            f"工作區信任狀態：{state_label}（{normalize_dir(trust_root)}）",
            choices,
            default="cancel" if trusted else "trust",
        )).lower()
        if not sub or sub == "cancel":
            return Result()
    if sub in ("add", "yes", "on"):
        ok = store.trust(trust_root)
        if not ok:
            app.console.print(Text("寫入失敗", style="red"))
            return Result()
        if app.cfg is not None:
            app.cfg.restrict_project = False
        if callable(getattr(app.agent, "reconfigure", None)):
            app.agent.reconfigure(memory_read_only=False)
        project = app.agent.services.project
        if project is not None:
            loaded = settings_reload_inputs(project)
            if loaded is None:
                fresh = project.reloaded(trusted=True)
            else:
                skill_paths, plugin_paths, disabled_plugins = loaded
                fresh = project.reloaded(
                    skill_paths=skill_paths,
                    plugin_paths=plugin_paths,
                    disabled_plugins=disabled_plugins,
                    trusted=True,
                )
            app.agent.use_project(fresh)
            reload_agent_defs(app, fresh)
            sync_slash_commands(app, fresh)
        risks = scan_workspace_risks(workdir, cwd=workdir)
        restart_kinds = {item.kind for item in risks.items} & {"hook", "hooks", "mcp", "endpoint", "env", "permissions", "constants"}
        tail = "專案的 .env、hook、MCP 或端點設定要重新啟動 penna 才會載入。" if restart_kinds else ""
        msg = f"已信任 {normalize_dir(trust_root)} 並寫入 {store.path}；專案 Skill、Agent 與記憶已即時重載。{tail}"
        app.console.print(Text(msg, style="green"), soft_wrap=True)
        return Result()
    if sub in ("remove", "rm", "revoke", "off"):
        ok = store.untrust(trust_root)
        if normalize_dir(workdir) != normalize_dir(trust_root):
            ok = store.untrust(workdir) and ok
        msg = f"已移除信任記錄（{store.path}）" if ok else "更新失敗"
        app.console.print(Text(msg, style="yellow" if ok else "red"))
        return Result()
    if sub:
        app.console.print(Text("無效的選項，請直接輸入 /trust 開啟選單", style="yellow"))
        return Result()

    trusted = store.is_trusted(workdir)
    rows = [
        ("目前工作區", normalize_dir(workdir)),
        ("信任根目錄", normalize_dir(trust_root)),
        ("信任狀態", "已信任（持久化）" if trusted else "未持久化（沒有信任記錄；專案有風險資產時受限）"),
        ("狀態檔位置", str(store.path)),
    ]
    app.console.print(section(app.console, "工作區信任狀態", kv_table(rows)))
    return None
