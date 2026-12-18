from __future__ import annotations

from collections.abc import Callable, Iterable
import asyncio
import inspect
import json
import os
import re
import shlex
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.console import Console, Group
from rich.text import Text

from ..config.defaults import CONSTANTS, Constant, GROUPS, constant, constant_overrides, int_constant, set_constant_overrides
from ..config.sources import (JSON_SOURCES, RANK, Candidate, effective_rank, Resolved, resolve, SourceInputs, describe, scoped_value_notice, shadow_summary,
                              short_label, visible_shadowed, written_value_notice)
from ..context.config import (CONFIG_FIELD, CONFIG_SPECS, LOCAL_PROVIDER, PROFILE_REGISTRY, SAMPLING_ENV_KEYS,
                              USER_SCOPE_KEYS, activate_user_env_var, compaction_for, config_value, mask_api_key,
                              mask_extra_body, legacy_memory_hints, mask_url_password, node_key_env_name, parse_token_count,
                              profile_guards, project_dir, remove_user_env_var, resolve_config_settings,
                              set_user_env_var, valid_env_name)
from ..context.settings import (SCOPES, load_settings, reset_constant, reset_setting, save_constant, save_setting,
                                settings_path_for_scope)
from ..context.user_file import slot_for_setting
from ..model.repetition import RepetitionConfig
from ..permission.modes import MODES, normalize_mode
from ..cli.render import Renderer, data_table, fmt_n, kv_table, safe, section

if TYPE_CHECKING:
    from ..cli.panel import ConfigRow, ConstantRow
    from ..context.project import ProjectContext
    from ..context.session import Session
    from ..runtime.agent import Agent


@dataclass
class App:
    console: Console
    agent: Agent
    renderer: Renderer
    cfg: Any = None
    input_layer: Any = None
    slash_commands: list[tuple[str, str]] | None = None    # 上次送給輸入框補全的指令清單（含 /<skill>）
    _bg_tasks: set[asyncio.Task[Any]] = field(default_factory=set, repr=False)

    def spawn_background_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def drain_background_tasks(self) -> None:
        while self._bg_tasks:
            pending = tuple(self._bg_tasks)
            await asyncio.gather(*pending, return_exceptions=True)


def repetition_config(cfg: Any, base: RepetitionConfig | None = None) -> RepetitionConfig:
    return replace(base or RepetitionConfig(), enabled=bool(cfg.repetition_guard),
                   max_repeats=int(cfg.repetition_max_repeats),
                   max_channel_chars=int(cfg.repetition_max_chars))


def _can_prompt(app: App) -> bool:
    layer = app.input_layer
    if layer is None:
        return False
    return bool(getattr(layer, "is_interactive_tty", True))


async def _ask(ask, *args, **kwargs) -> str:
    try:
        return (await ask(*args, **kwargs)).strip()
    except EOFError:
        return ""


@dataclass
class Result:
    exit: bool = False
    run_prompt: str = ""
    error: bool = False


def _reload_agent_defs(app: App, project: Any) -> None:
    """重新載入 AgentDefs（含 Plugin Pack 具名代理）並同步 Agent 工具；僅在代理已啟用子代理時更新工具。"""
    from ..runtime.agent_defs import load_agent_defs

    agent = app.agent
    services = getattr(agent, "services", None)
    if services is None:
        return
    tools = getattr(getattr(agent, "scope", None), "tools", None)
    has_subagents = (
        getattr(services, "agent_defs", None) is not None
        or (tools is not None and tools.get("Agent") is not None)
    )
    if not has_subagents:
        return
    trusted = getattr(project, "trusted", not bool(getattr(app.cfg, "restrict_project", False)))
    defs = load_agent_defs(
        project.workdir,
        project.home,
        trusted=trusted,
        plugin_paths=getattr(project, "plugin_paths", ()),
        disabled_plugins=getattr(project, "disabled_plugins", ()),
        include_plugins=getattr(project, "include_plugins", True),
        plugin_discovery=getattr(project, "plugin_discovery", None),
    )
    max_turns = int(getattr(app.cfg, "subagent_max_turns", 50) or 50)
    if callable(getattr(agent, "enable_subagents", None)):
        agent.enable_subagents(max_turns, defs)
    else:
        services.agent_defs = defs


def _settings_reload_inputs(project: Any) -> tuple[tuple[Path, ...], tuple[str, ...], tuple[str, ...]] | None:
    """設定檔目前的 skillPaths / pluginPaths / disabledPlugins。設定檔無法讀取時回 None：沿用原設定。"""
    workdir = getattr(project, "workdir", None)
    if workdir is None:
        return None
    try:
        trusted = bool(getattr(project, "trusted", True))
        settings = load_settings(workdir, getattr(project, "home", None), restrict_project=not trusted)
    except (OSError, ValueError):
        return None
    if settings.unreadable:
        return None
    skill_paths = (
        tuple(Path(p).expanduser() for p in settings.skill_paths)
        if not settings.errors
        else tuple(getattr(project, "skill_paths", ()))
    )
    return skill_paths, settings.plugin_paths, settings.disabled_plugins


def _settings_skill_paths(project: Any) -> tuple[Path, ...] | None:
    """設定檔目前的 skillPaths（和啟動時一樣展開 ~）。設定檔讀不了或有錯時回 None：沿用專案載入時的位置，
    不會因為一個寫到一半的設定檔就把額外的 Skill 丟掉。"""
    loaded = _settings_reload_inputs(project)
    return None if loaded is None else loaded[0]


def refresh_project(app: App) -> bool:
    """說明檔、SKILL.md、Plugin Packs 或設定檔有變就重新載入專案，新的 Skill 與 Agent 馬上能用；只印出這次新出現的讀取問題。
    也把內建指令加上 /<skill> 同步到輸入框的補全清單。回傳是否重新載入。"""
    project = app.agent.services.project
    if project is None:
        return False
    loaded = _settings_reload_inputs(project)
    if loaded is None:
        stale = project.is_stale()
    else:
        skill_paths, plugin_paths, disabled_plugins = loaded
        stale = project.is_stale(
            skill_paths=skill_paths,
            plugin_paths=plugin_paths,
            disabled_plugins=disabled_plugins,
        )
    if stale:
        if loaded is None:
            fresh = project.reloaded()
        else:
            skill_paths, plugin_paths, disabled_plugins = loaded
            fresh = project.reloaded(
                skill_paths=skill_paths,
                plugin_paths=plugin_paths,
                disabled_plugins=disabled_plugins,
            )
        app.agent.use_project(fresh)
        _reload_agent_defs(app, fresh)
        console = getattr(app, "console", None)
        if console is not None:
            for err in fresh.errors:
                if err not in project.errors:
                    console.print(Text(f"Skill 讀取問題：{err}", style="yellow"), soft_wrap=True)
        project = fresh
    sync_slash_commands(app, project)
    return stale


def all_slash_commands(project: ProjectContext | None) -> list[tuple[str, str]]:
    """補全用的指令清單：內建指令，加上每個 Skill（/名稱，說明前面標 [skill]）。
    和內建指令或別名同名的 Skill 不列，因為輸入時內建指令優先。只差大小寫的 Skill 只列第一個。"""
    out = [(c.name, c.desc) for c in COMMANDS]
    if project is None:
        return out
    seen = {name.lower() for name, _ in out} | {k.lower() for k in HANDLERS} | {k.lower() for k in ALIASES}
    for name in sorted(project.skills, key=str.casefold):
        slash = f"/{name}"
        if not name or any(ch.isspace() for ch in name) or slash.lower() in seen:
            continue
        seen.add(slash.lower())
        desc = " ".join(str(project.skills[name].description).split())
        out.append((slash, f"[skill] {desc}"))
    return out


def sync_slash_commands(app: Any, project: Any) -> None:
    """把 all_slash_commands 送給有 set_commands 的輸入元件（app.screen、app.input、輸入層與它的全螢幕畫面）。
    清單和上次送的一樣就不送。"""
    layer = getattr(app, "input_layer", None)
    targets: list[Any] = []
    for obj in (getattr(app, "screen", None), getattr(app, "input", None), layer, getattr(layer, "screen", None)):
        if obj is not None and callable(getattr(obj, "set_commands", None)) and all(obj is not t for t in targets):
            targets.append(obj)
    if not targets:
        return
    commands = all_slash_commands(project)
    if commands == getattr(app, "slash_commands", None):
        return
    for obj in targets:
        obj.set_commands(list(commands))
    app.slash_commands = commands


def _masked(key: str, value: Any) -> Any:
    spec = CONFIG_SPECS.get(key)
    if spec is not None and spec.secret:
        return spec.format(value)
    if key == "base_url" and isinstance(value, str):
        return mask_url_password(value)
    if key == "extra_body":
        return mask_extra_body(value)
    return value


def record_setting(app: App, scope: str, key: str, old: Any, new: Any, source: str) -> None:
    from ..runtime import events as ev

    app.agent.scope.session.record(ev.SettingChanged(scope=scope, key=key, old=_masked(key, old), new=_masked(key, new),
                                         source=source))


def mode_changes(current: str, mode: str) -> dict[str, Any]:
    """換權限模式時 reconfigure 要一起改的欄位：從別的模式進 plan 才記下原本的模式（/build 回得去），
    已經在 plan 就不覆蓋；離開 plan 就清掉。每一條換模式的路（/plan、/mode、/config、Shift+Tab）都走這裡。"""
    if mode == "plan":
        return {} if current == "plan" else {"pre_plan_mode": current}
    return {"pre_plan_mode": None}


def _set_mode(app: App, mode: str, source: str, **also: Any) -> None:
    old = app.agent.config.mode
    app.agent.reconfigure(mode=mode, **mode_changes(old, mode), **also)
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
    def _wrap(fn: Callable[[App, str], Any]):
        COMMANDS.append(Cmd(name, args, desc, group, aliases=aliases, interactive_empty=interactive_empty))
        HANDLERS[name] = fn
        for alias in aliases:
            ALIASES[alias] = name
        return fn
    return _wrap


HELP_TITLE = "指令："
KEY_NOTES = (
    "Esc  中斷目前的請求或指令（不清空輸入框草稿）",
    "Ctrl-C  輸入框有字時清空；空白時中斷請求（全螢幕：閒置時連按兩次離開）",
    "Ctrl-D  輸入框空白時離開（全螢幕：連按兩次）",
)
SKILL_NOTE = "/<skill 名稱> [文字]  直接載入該 skill 再執行（/skills 列出可用的）"


def print_help(console: Console) -> None:
    from rich.table import Table

    from .theme import current_theme

    console.print(HELP_TITLE)
    table = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0), expand=False)
    table.add_column(no_wrap=True)
    table.add_column(overflow="fold")
    for group in sorted({c.group for c in COMMANDS}, key=lambda g: _GROUP_ORDER.get(g, len(_GROUP_ORDER))):
        table.add_row(Text(GROUP_LABELS.get(group, group), style=f"bold {current_theme().accent}"), "")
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
    for note in KEY_NOTES:
        console.print(note)


@command("/help", "", "顯示說明", "general")
def cmd_help(app: App, args: str) -> Result | None:
    print_help(app.console)


def _live_background_count(app: App) -> int:
    services = getattr(app.agent, "services", None)
    if services is None:
        return 0
    bg_tasks = getattr(services, "background_tasks", None)
    jobs = getattr(services, "jobs", None)
    n_tasks = bg_tasks.live_count() if bg_tasks is not None and callable(getattr(bg_tasks, "live_count", None)) else 0
    n_jobs = jobs.live_count() if jobs is not None and callable(getattr(jobs, "live_count", None)) else 0
    return int(n_tasks) + int(n_jobs)


@command("/exit", "", "離開（空白輸入框按 Ctrl-D 也行，全螢幕要連按兩次）", "general", aliases=("/quit", "/q"))
async def cmd_exit(app: App, args: str) -> Result:
    n = _live_background_count(app)
    if n > 0 and app.input_layer is not None and bool(getattr(app.input_layer, "is_interactive_tty", False)):
        from .input_layer import Choice

        ans = await _ask(
            app.input_layer.ask_choice,
            f"尚有 {n} 個背景工作執行中，確定強制中止並離開？",
            [Choice("n", "返回對話"), Choice("y", "強制中止並離開")],
            default="n",
        )
        if ans.lower() == "y":
            return Result(exit=True)
        app.console.print(Text("已取消離開", style="dim"))
        return Result()
    return Result(exit=True)


@command("/pager", "[路徑]", "以分頁器檢視超長工具輸出（預設開啟最近一次落盤的輸出檔）", "general")
async def cmd_pager(app: App, args: str) -> Result:
    from .pager import PagerPanel

    target = args.strip()
    title = ""
    if target:
        path = Path(target).expanduser()
        if not path.is_absolute():
            path = app.agent.scope.workdir / path
        title = path.name
    else:
        last_spill = getattr(app.renderer, "last_spill", None)
        if not last_spill:
            app.console.print(Text("目前沒有落盤的超長工具輸出可檢視；也可指定檔案路徑：/pager <路徑>", style="dim"))
            return Result()
        title, raw_path = last_spill
        path = Path(raw_path)

    if not path.is_file():
        app.console.print(Text(f"找不到檔案：{path}", style="red"))
        return Result(error=True)

    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        app.console.print(Text(f"無法讀取檔案 {path}：{e}", style="red"))
        return Result(error=True)

    opener = getattr(app.input_layer, "open_panel", None) or getattr(_active_screen(app), "open_panel", None)
    if callable(opener) and (_can_prompt(app) or getattr(app, "screen", None) is not None):
        panel = PagerPanel(title or path.name, lambda: lines, lambda: f"{len(lines):,} 行 · {path}")
        panel.live = False
        panel.top = 0
        if await opener(panel):
            return Result()
    app.console.print(Text(f"檔案：{path}（共 {len(lines):,} 行）", style="dim"))
    for ln in lines:
        app.console.print(ln, soft_wrap=True)
    return Result()


@command("/select", "", "切換終端機原生滑鼠選取模式（同 F2）", "general")
def cmd_select(app: App, args: str) -> Result:
    screen = _active_screen(app)
    toggle = getattr(screen, "toggle_select_mode", None)
    if not callable(toggle):
        app.console.print(Text("原生選取模式僅在全螢幕 TUI 有效", style="dim"))
        return Result()
    selecting = bool(toggle())
    msg = "已切換為原生選取模式（再執行 /select 或按 F2 恢復滑鼠捲動）" if selecting else "已恢復滑鼠捲動模式"
    app.console.print(Text(msg, style="dim"))
    return Result()


@command("/approve", "", "展開待核准的背景子代理權限請求（同 Alt+A）", "perm")
def cmd_approve(app: App, args: str) -> Result:
    screen = _active_screen(app)
    opener = getattr(screen, "open_deferred_approval", None)
    if not callable(opener):
        app.console.print(Text("目前沒有待核准的背景權限請求", style="dim"))
        return Result()
    if opener():
        app.console.print(Text("已展開待核准的背景權限請求", style="dim"))
    else:
        app.console.print(Text("目前沒有待核准的背景權限請求", style="dim"))
    return Result()


@command("/usage", "", "token 用量與上下文使用率（開啟 Settings 頁的 Usage 分頁）", "info",
         aliases=("/tokens", "/cost"))
async def cmd_usage(app: App, args: str) -> Result | None:
    if not await open_settings(app, "Usage"):
        from .views import usage_view

        _print_all(app, usage_view(app, app.console))


@command("/status", "", "目前模型、模式、上下文等狀態（開啟 Settings 頁的 Status 分頁）", "info")
async def cmd_status(app: App, args: str) -> Result | None:
    if not await open_settings(app, "Status"):
        from .views import status_view

        _print_all(app, status_view(app, app.console))


@command("/stats", "", "這個工作目錄所有對話的累計統計與每日活動（開啟 Settings 頁的 Stats 分頁）", "info")
async def cmd_stats(app: App, args: str) -> Result | None:
    if not await open_settings(app, "Stats"):
        from .views import stats_view

        _print_all(app, stats_view(app, app.console))


def _print_all(app: App, renderables: list) -> None:
    for r in renderables:
        app.console.print(r)


def _list_sessions(workdir: Path) -> list[Path]:
    from ..context.session import sessions_dir

    return sorted(
        (p for p in sessions_dir(workdir).glob("*.jsonl") if "." not in p.stem),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


@command("/sessions", "", "列出這個工作目錄的對話存檔", "session", aliases=("/ls-sessions",))
def cmd_sessions(app: App, args: str) -> Result | None:
    from ..context.session import sessions_dir

    c = app.console
    d = sessions_dir(app.agent.scope.workdir)
    files = _list_sessions(app.agent.scope.workdir)
    if not files:
        c.print("這個工作目錄還沒有對話存檔")
        return Result()
    c.print(f"對話存檔（{d}）：")
    for p in files[:20]:
        mark = "← 目前" if p.stem == app.agent.scope.session.id else ""
        when = time.strftime("%m-%d %H:%M", time.localtime(p.stat().st_mtime))
        size = p.stat().st_size
        c.print(f"  {p.stem:<28} {when}  {size / 1024:.0f} KB  {mark}", soft_wrap=True)
    if len(files) > 20:
        c.print(Text(f"  … 只列最近 20 個（共 {len(files)} 個）", style="dim"))
    c.print(Text("接續：/resume <id>", style="dim"))


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(p for p in parts if p)
    return ""


def last_assistant_text(messages: Iterable[dict[str, Any]]) -> str | None:
    """回傳對話裡最後一則非空白的助理回覆文字；沒有時回傳 None。"""
    for m in reversed(list(messages)):
        if m.get("role") != "assistant":
            continue
        body = _message_text(m.get("content")).strip()
        if body:
            return body
    return None


_FENCED_CODE_RX = re.compile(r"```[^\n`]*\n(.*?)```", re.DOTALL)


def last_assistant_code_block(messages: Iterable[dict[str, Any]]) -> str | None:
    """回傳對話裡最後一段助理回覆中的 fenced code block 內容；沒有時回傳 None。"""
    for m in reversed(list(messages)):
        if m.get("role") != "assistant":
            continue
        body = _message_text(m.get("content"))
        matches = _FENCED_CODE_RX.findall(body)
        if matches:
            return matches[-1].rstrip("\r\n")
    return None


def _one_line_snippet(text: str, limit: int = 48) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: max(1, limit - 1)] + "…"


def _truncate_replay(text: str, *, max_lines: int = 3, max_chars: int = 240) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    lines = cleaned.splitlines()
    clipped = False
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        clipped = True
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[: max(1, max_chars - 1)].rstrip()
        clipped = True
    return out + "…" if clipped else out


def _session_preview(path: Path) -> tuple[int, str, bool]:
    """唯讀重播對話存檔的 message／compact 紀錄，回傳 (有效訊息數, 主題摘要片段, 是否經 /clear 清空)。"""
    messages: list[dict[str, Any]] = []
    had_messages = False
    was_cleared = False
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0, "", False
    for line in raw_lines:
        if '"message"' not in line and '"compact"' not in line and '"rewind"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        kind = rec.get("kind")
        if kind == "message" and isinstance(rec.get("message"), dict):
            messages.append(rec["message"])
            had_messages = True
        elif kind == "compact":
            new_msgs = list(rec.get("messages") or [])
            if not new_msgs and (messages or had_messages):
                was_cleared = True
            elif new_msgs:
                was_cleared = False
            messages = new_msgs
        elif kind == "rewind":
            messages = list(rec.get("messages") or [])
            was_cleared = False
    snippet = ""
    for role in ("user", "assistant"):
        for m in messages:
            if m.get("role") == role:
                txt = _message_text(m.get("content")).strip()
                if txt:
                    snippet = _one_line_snippet(txt, 48)
                    break
        if snippet:
            break
    return len(messages), snippet, (was_cleared or (len(messages) == 0 and had_messages))


def _recent_replay_messages(messages: list[dict[str, Any]], max_turns: int = 4) -> tuple[list[tuple[str, str]], int]:
    """取出最近 max_turns 輪的 user／assistant 文字訊息，回傳 (清單, 前面略過的訊息數)。"""
    items: list[tuple[str, str]] = []
    for m in messages:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        body = _message_text(m.get("content")).strip()
        if not body:
            continue
        items.append((role, body))
    if not items:
        return [], 0
    user_indices = [i for i, (role, _) in enumerate(items) if role == "user"]
    if user_indices:
        start = user_indices[-max_turns] if len(user_indices) > max_turns else 0
    else:
        start = max(0, len(items) - max_turns)
    return items[start:], start


def _active_screen(app: App) -> Any:
    return getattr(app, "screen", None) or getattr(getattr(app, "input_layer", None), "screen", None)


RECAP_RESUME_HINT = "提示：輸入 /recap 可產生這段對話的完整摘要回顧。"


async def _switch_session(app: App, new: Session) -> Result:
    for e in await app.agent.end_session("other"):      # 舊對話的 session_end 要在換掉它之前跑
        app.renderer.handle(e)
    app.agent.adopt_session(new)
    if new.messages:
        screen = _active_screen(app)
        if screen is not None and callable(getattr(screen, "clear_transcript", None)):
            screen.clear_transcript()
    app.console.print(f"目前對話：{new.id}（{len(new.messages)} 則訊息）  {new.path}", soft_wrap=True)
    for line in new.recovery.notices():
        app.console.print(Text(line, style="yellow"), soft_wrap=True)
    if new.messages:
        recent, omitted = _recent_replay_messages(new.messages, max_turns=4)
        if omitted > 0:
            app.console.print(Text(f"…（前面略過 {omitted} 則較早的訊息）", style="dim"))
        for role, body in recent:
            snippet = _truncate_replay(body, max_lines=3, max_chars=240)
            if role == "user":
                app.console.print(Text(f"> {snippet}", style="bold"), soft_wrap=True)
            else:
                app.console.print(Text(f"  {snippet}", style="dim"), soft_wrap=True)
        app.console.print(Text(RECAP_RESUME_HINT, style="dim italic"), soft_wrap=True)
    for e in await app.agent.begin_session("resume" if new.messages else "startup"):
        app.renderer.handle(e)
    return Result()


@command("/new", "", "展開新對話（保留舊存檔）", "session")
async def cmd_new(app: App, args: str) -> Result:
    from ..context.session import Session

    old = app.agent.scope.session
    return await _switch_session(app, Session.create(app.agent.scope.workdir, persist=old.persist,
                                                     traces_root=old.traces_root))


def _accepts_kwarg(fn: Any, kw: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kw in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


@command("/clear", "", "清空目前對話的上下文", "session")
async def cmd_clear(app: App, args: str) -> Result | None:
    session = app.agent.scope.session
    old_messages = list(getattr(session, "messages", ()))

    if _accepts_kwarg(session.replace, "defer_disk"):
        session.replace([], defer_disk=True)
    else:
        session.replace([])
    app.agent.scope.injected_memories.clear()
    app.agent.services.memory_extractor.reset(0)
    if _accepts_kwarg(app.agent.discard_sidecar, "defer_disk"):
        pending_sidecar_write = app.agent.discard_sidecar("/clear", defer_disk=True)   # 背景摘要寫的是剛清掉的那段
    else:
        pending_sidecar_write = app.agent.discard_sidecar("/clear")
    app.agent.scope.usage.reset()
    reset_cards = getattr(app.renderer, "reset_cards", None)
    if callable(reset_cards):
        reset_cards()

    screen = _active_screen(app)
    if screen is not None:
        screen.clear_transcript()            # 全螢幕：畫面上的舊內容一起清掉，再重繪歡迎畫面
    elif getattr(app.console, "is_terminal", False):
        stream = getattr(app.console, "file", None)
        if stream is not None and callable(getattr(stream, "write", None)):
            stream.write("\x1b[2J\x1b[H")
            flush = getattr(stream, "flush", None)
            if callable(flush):
                flush()
        else:
            app.console.rule(style="dim")
    else:
        app.console.rule(style="dim")        # 非 TTY：畫一條分隔線，線以上是已經清掉的對話
    from .. import __version__
    from ..tools.shell import current_shell
    from .banner import print_welcome
    from .views import effective_window, window_fact

    pool = getattr(app.agent.services, "model_pool", None)
    configured = bool(getattr(pool, "is_configured", True)) if pool is not None else True
    active_lead = getattr(app.agent, "lead_model", None) or getattr(app.agent.scope, "model", None)
    model_name = str(getattr(active_lead, "name", "") or getattr(app.cfg, "model", "") or "")
    base_url = str(getattr(active_lead, "base_url", "") or getattr(app.cfg, "base_url", "") or "")
    try:
        fact = window_fact(app.agent)
    except Exception:  # noqa: BLE001
        fact = None
    try:
        ctx_tokens = effective_window(app.agent, app.cfg) if configured else 0
    except Exception:  # noqa: BLE001
        ctx_tokens = 0
    print_welcome(
        app.console,
        version=__version__,
        model=model_name,
        base_url=base_url,
        context_tokens=ctx_tokens,
        context_source=fact.label if fact else "",
        workdir=str(app.agent.scope.workdir),
        mode=app.agent.config.mode,
        session_id=session.id,
        resumed_messages=0,
        shell=current_shell().label,
        model_configured=configured,
        restricted=bool(getattr(app.cfg, "restrict_project", False)),
    )
    app.console.print("已清空畫面與對話上下文")
    if screen is not None:
        flush_now = getattr(screen, "flush_now", None)
        if callable(flush_now):
            flush_now()

    prev_tasks = tuple(app._bg_tasks)

    async def _teardown() -> None:
        if prev_tasks:
            await asyncio.gather(*prev_tasks, return_exceptions=True)
        try:
            if callable(pending_sidecar_write):
                await asyncio.to_thread(pending_sidecar_write)
            flush_sidecar = getattr(app.agent, "flush_pending_sidecar_disk", None)
            if callable(flush_sidecar):
                await asyncio.to_thread(flush_sidecar)
            flush_pending = getattr(session, "flush_pending_disk", None)
            if callable(flush_pending):
                await asyncio.to_thread(flush_pending)
            if _accepts_kwarg(app.agent.end_session, "snapshot_messages"):
                end_events = await app.agent.end_session("clear", snapshot_messages=old_messages)
            else:
                end_events = await app.agent.end_session("clear")
            for e in end_events or ():
                app.renderer.handle(e)
            begin_events = await app.agent.begin_session("clear")
            for e in begin_events or ():
                app.renderer.handle(e)
            app.agent.refresh_system_prompt()
            sys_prompt_fn = getattr(app.agent, "system_prompt", None)
            if callable(sys_prompt_fn):
                await asyncio.to_thread(sys_prompt_fn)
            if screen is not None:
                mark_dirty = getattr(screen, "mark_dirty", None)
                if callable(mark_dirty):
                    mark_dirty("status")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass

    app.spawn_background_task(_teardown())


@command("/resume", "<id>", "接續指定的對話存檔", "session", interactive_empty=True)
async def cmd_resume(app: App, args: str) -> Result:
    from ..context.session import Session

    target = args.strip()
    if not target:
        if not _can_prompt(app):
            app.console.print(Text("用法：/resume <id>（/sessions 看清單）", style="red"))
            return Result()
        files = _list_sessions(app.agent.scope.workdir)[:20]
        if not files:
            app.console.print("這個工作目錄還沒有對話存檔")
            return Result()
        from .input_layer import Choice

        choices = []
        for i, p in enumerate(files, 1):
            when = time.strftime("%m-%d %H:%M", time.localtime(p.stat().st_mtime))
            count, snippet, cleared = _session_preview(p)
            count_label = "0 則訊息（已清空）" if count == 0 and cleared else f"{count} 則訊息"
            mark = "（目前）" if p.stem == app.agent.scope.session.id else ""
            parts = [when, count_label]
            if snippet:
                parts.append(f"「{snippet}」")
            desc = " · ".join(parts) + mark
            choices.append(Choice(str(i), p.stem, desc, value=p.stem))
        target = await _ask(app.input_layer.ask_choice, "選擇要接續的對話存檔：", choices)
        if not target:
            return Result()
    try:
        s = Session.load(app.agent.scope.workdir, target, app.agent.scope.session.traces_root)
    except FileNotFoundError as e:
        app.console.print(Text(str(e), style="red"))
        return Result()
    return await _switch_session(app, s)


@command("/copy", "[last|code]", "複製最後一則助理回覆（/copy code 複製最後一段程式碼區塊）", "session")
def cmd_copy(app: App, args: str) -> Result | None:
    from .clipboard import copy_text

    c = app.console
    mode = args.strip().lower() or "last"
    if mode not in ("last", "code"):
        c.print(Text("用法：/copy [last|code]", style="yellow"))
        return Result(error=True)
    msgs = app.agent.scope.session.messages
    text = last_assistant_code_block(msgs) if mode == "code" else last_assistant_text(msgs)
    if not text:
        what = "程式碼區塊" if mode == "code" else "助理回覆"
        c.print(Text(f"目前對話裡沒有可複製的{what}", style="yellow"))
        return Result(error=True)
    screen = _active_screen(app)
    stream = getattr(getattr(screen, "app", None), "output", None) if screen is not None else None
    ok, info = copy_text(text, stream=stream)
    if not ok:
        c.print(Text(f"複製失敗：{info}", style="red"), soft_wrap=True)
        return Result(error=True)
    what = "最後一段程式碼區塊" if mode == "code" else "最後一則助理回覆"
    c.print(Text(f"已複製{what}（{len(text):,} 字，{info}）", style="green"))
    return Result()


@command("/compact", "[指示]", "立刻摘要壓縮目前對話", "session")
async def cmd_compact(app: App, args: str) -> Result | None:
    if not app.agent.scope.session.messages:
        app.console.print("還沒有對話可以壓縮")
        return Result()
    extra = args.strip()
    if not extra and _can_prompt(app):
        from .input_layer import Choice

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
    from ..runtime.compaction import compact_now

    async for e in compact_now(app.agent, extra=extra):
        app.renderer.handle(e)


@command("/recap", "[重點]", "整理目前對話的摘要：目標、做了什麼、改了哪些檔、未完成任務、下一步（唯讀）", "session")
async def cmd_recap(app: App, args: str) -> Result | None:
    from rich.markdown import Markdown

    from ..context.recap import RECAP_TITLE, build_recap, pick_models
    from ..runtime.events import stream_text

    c = app.console
    messages = app.agent.scope.session.messages
    if not messages:
        c.print("還沒有對話可以摘要；先聊幾句或做點事，再用 /recap 回顧。")
        return Result()
    focus = args.strip()
    store = app.agent.services.tasks
    try:
        tasks = store.list() if store is not None else []
    except Exception:                    # 任務清單讀不到時照樣摘要
        tasks = []
    models = pick_models(app.agent.services.model_pool, app.agent.scope.model)
    c.print(Text("正在整理對話摘要…", style="dim"))
    recap = await build_recap(list(messages), tasks, models, stream_text, focus,
                               edit_tools=app.agent.scope.tools.edit_names())
    subtitle = f"重點：{focus}" if focus else ""
    c.print(section(c, RECAP_TITLE, Markdown(recap.text), subtitle=subtitle))
    if recap.fallback_reason:
        c.print(Text(f"模型摘要失敗（{recap.fallback_reason}），以上是本機整理的摘要", style="dim"), soft_wrap=True)
    return Result()


def _plan_path(app: App) -> Path:
    return project_dir(app.agent.scope.workdir) / "plans" / f"{app.agent.scope.session.id}.md"


@command("/plan", "[需求]", "切到 plan 模式並請模型提出計畫（唯讀，存檔至 .penna/plans/）", "plan")
def cmd_plan(app: App, args: str) -> Result:
    _set_mode(app, "plan", "/plan")
    plan_file = _plan_path(app)
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    ask = args.strip() or "根據目前對話的脈絡，提出接下來的執行計畫。"
    if not plan_file.exists():
        plan_file.write_text(f"# Plan ({app.agent.scope.session.id})\n\nRequest: {ask}\n", encoding="utf-8")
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
    target = app.agent.scope.workdir / "AGENTS.md"
    guide = INIT_GUIDE.format(limit=app.cfg.instruction_max_chars, language=app.agent.config.language or "English")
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
    import asyncio

    cfg = app.agent.config
    was_plan = cfg.mode == "plan"
    mgr = app.agent.services.checkpoints
    if mgr is not None:   # 先拍檢查點再換模式：Esc 落在等待快照時，仍留在 plan 模式
        cp = await asyncio.to_thread(mgr.snapshot, "pre-build", len(app.agent.scope.session.messages))
        if cp is not None:
            app.agent.scope.session.log("checkpoint", **cp.record())
            app.console.print(Text(f"· 已建立 pre-build 檢查點 #{cp.id}（可用 /rewind {cp.id} 還原）", style="dim"))
    if was_plan:
        back = cfg.pre_plan_mode or "default"
        _set_mode(app, back, "/build")
        app.console.print(f"已切回 {back} 模式"
                          + ("（寫入類工具會再詢問）" if back == "default" else ""))
    plan_file = _plan_path(app)
    has_assistant_plan = False
    if was_plan:
        from ..runtime.loop import ERROR_NOTE, INTERRUPTED_NOTE

        for m in reversed(app.agent.scope.session.messages):
            if m.get("role") == "assistant" and str(m.get("content") or "").strip() \
                    and m.get("content") not in (INTERRUPTED_NOTE, ERROR_NOTE):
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
def cmd_diff(app: App, args: str) -> Result | None:
    import subprocess
    from rich.syntax import Syntax

    c = app.console
    stat_only = args.strip().lower() in ("stat", "--stat", "-s")
    cmd = ["git", "diff", "--stat"] if stat_only else ["git", "diff"]
    try:
        r = subprocess.run(cmd, cwd=str(app.agent.scope.workdir), capture_output=True, text=True,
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


@command("/mcp", "[status|reconnect|reload|restart] [名稱]", "檢視或重新連線設定好的 MCP 伺服器", "config")
async def cmd_mcp(app: App, args: str) -> Result | None:
    c = app.console
    mgr = app.agent.services.mcp
    if mgr is None or not getattr(mgr, "configs", None):
        c.print("尚未設定任何 MCP 伺服器（可在 .penna/mcp.json 或 .penna/settings.json 新增 mcpServers）")
        return Result()
    raw = args.strip()
    parts = raw.split()
    if parts and parts[0].lower() in ("reconnect", "reload", "restart"):
        target = parts[1] if len(parts) > 1 else None
        statuses = await mgr.reconnect(app.agent.scope.tools, name=target)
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
    c.print(Text("用法：/mcp | /mcp reconnect|reload|restart [名稱]", style="dim"))


@command("/mode", "[模式]", "切換權限模式（不給參數＝列出六種模式）", "perm")
async def cmd_mode(app: App, args: str) -> Result | None:
    from ..permission.engine import MODE_LABELS, mode_table

    c = app.console
    want = args.strip()
    if not want:
        if _can_prompt(app):
            from .input_layer import Choice

            choices = [Choice(str(i), m, MODE_LABELS[m], value=m) for i, m in enumerate(MODES, 1)]
            want = await _ask(app.input_layer.ask_choice, "選擇權限模式：", choices, default=app.agent.config.mode)
            if not want:
                return Result()
        else:
            c.print(f"目前權限模式：{app.agent.config.mode}")
            c.print(mode_table())
            return Result()
    try:
        mode = normalize_mode(want)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
        c.print(mode_table())
        return Result()
    _set_mode(app, mode, "/mode")
    screen = getattr(getattr(app, "input_layer", None), "screen", None)
    invalidate = getattr(screen, "invalidate_status", None)
    if callable(invalidate):
        invalidate()
    c.print(f"權限模式：{app.agent.config.mode}")


@command("/permissions", "", "列出權限模式與 allow / ask / deny 規則", "perm", aliases=("/perm", "/rules"))
def cmd_permissions(app: App, args: str) -> Result | None:
    from ..permission.engine import MODE_LABELS

    p, c = app.agent.services.permissions, app.console
    mode = app.agent.config.mode
    c.print(f"權限模式：{mode}")
    c.print(Text(f"  {MODE_LABELS[mode]}", style="dim"))
    for label, rules in (("allow", p.allow), ("本次對話 allow", p.session_allow),
                         ("ask", p.ask), ("deny", p.deny)):
        c.print(f"  {label}：", end="")
        c.print((Text("、".join(r.with_source_label() for r in rules)) if rules else Text("無", style="dim")), soft_wrap=True)
    if p.local_settings:
        c.print(Text(f"「一律允許」寫入：{p.local_settings}", style="dim"))
    c.print(Text("新增規則：/allow Bash(git *) 或 /deny Edit(src/**)", style="dim"))


def _add_permission_rule(app: App, raw: str, target: list, label: str, key: str, source: str) -> Result:
    from ..permission.rules import parse_rule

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
    rows = [[t.name, "唯讀" if t.read_only else t.kind, t.description.splitlines()[0]] for t in tools]
    c.print(section(c, f"工具（{len(tools)} 個）",
                    data_table(["名稱", "種類", "說明"],
                               [[r[0], r[1], Text(r[2], style="dim")] for r in rows],
                               align="left", wrap_columns=(2,))))


async def _reprobe_node(app: App, model: Any) -> None:
    refresh = getattr(model, "refresh_probe", None)
    if refresh is None:
        return
    info = await refresh()
    fact = model.window
    app.console.print(Text(f"· 上下文視窗 {fact.tokens:,} tokens（{fact.label}）", style="dim"))
    if fact.warning:
        app.console.print(Text(fact.warning, style="yellow"), soft_wrap=True)
    elif not info.healthy:
        app.console.print(Text(f"無法探測 {mask_url_password(model.base_url)}（{info.error or '沒有回應'}）", style="yellow"),
                          soft_wrap=True)


_MODEL_ADD_USAGE = ("用法：/model add <節點名稱> <位址> [模型名稱] [tier1|tier2] "
                    "[--provider openai|anthropic|gemini|codex] [--key-env 環境變數名稱 | --api-key 金鑰] [--ctx 視窗tokens] "
                    "[--engine 引擎] [--timeout 秒] [--scope user|project|local]\n"
                    "寫入哪一層：預設 user（~/.penna/settings.json，每個專案都用得到）；project 是專案共用的設定，local 只在這台機器的這個專案。\n"
                    "互動模式下只打 /model add（不帶參數）會開啟節點表單（或逐步提問）。\n"
                    "本機範例：\n"
                    "  Ollama：/model add ollama http://127.0.0.1:11434/v1 qwen2.5-coder:32b\n"
                    "  vLLM / LM Studio / llama.cpp：/model add local http://127.0.0.1:8000/v1 "
                    "Qwen/Qwen2.5-Coder-32B-Instruct tier1\n"
                    "雲端範例（位址寫 - 表示用官方端點）：\n"
                    "  Anthropic：/model add claude - claude-sonnet-4-5 --provider anthropic --key-env ANTHROPIC_API_KEY\n"
                    "  Gemini：/model add gemini - gemini-2.5-pro --provider gemini --key-env GEMINI_API_KEY\n"
                    "  OpenAI：/model add openai - gpt-5 --provider codex --key-env OPENAI_API_KEY\n"
                    "API key 建議放在環境變數，用 --key-env 指給節點（設定檔只記變數名稱）；"
                    "也可以用 --api-key 直接給金鑰，它只會寫進 ~/.penna/.env 的 PENNA_KEY_<節點名稱>，設定檔只記變數名稱，畫面上只顯示遮罩。"
                    "雲端 provider 兩個都沒給時讀它慣用的變數，例如 ANTHROPIC_API_KEY。")
_valid_env_name = valid_env_name
_parse_tokens = parse_token_count


def _parse_model_add(tokens: list[str]) -> tuple[list[str], dict, str]:
    from ..model.dialect import parse_engine

    flags = {"--key-env": "api_key_env", "--api-key": "api_key", "--ctx": "context_tokens", "--engine": "engine",
             "--timeout": "timeout_s", "--provider": "provider"}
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
            if not _valid_env_name(value):
                return [], {}, "--key-env 要填環境變數的名稱（例如 OPENAI_API_KEY），不是金鑰本身。"
            opts[key] = value
        elif key == "api_key":
            if not value.strip() or value.strip() == "local":
                return [], {}, "--api-key 後面要接金鑰本身；金鑰放在環境變數的話改用 --key-env 變數名稱。"
            opts[key] = value.strip()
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
        elif key == "provider":
            try:
                opts[key] = CONFIG_SPECS["provider"].coerce(value)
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
    if "api_key" in opts and "api_key_env" in opts:
        return [], {}, "--api-key 和 --key-env 只能擇一：金鑰直接給（寫進 ~/.penna/.env），或從你指定的環境變數讀。"
    return positional, opts, ""


def _key_label(ncfg: Any) -> str:
    """節點金鑰的顯示方式：env:變數名稱、遮罩後的字面金鑰（sk-***1234），或 —。絕不顯示原始金鑰。"""
    if ncfg.api_key_env:
        return f"env:{ncfg.api_key_env}"
    return mask_api_key(ncfg.api_key) or "—"


CLASSIFIER_DISABLED_JUDGES_REASON = "auto 模式：llm_judges_enabled 未啟用（請至使用者設定開啟），改回詢問"
CLASSIFIER_UNAVAILABLE_ROUTE_REASON = "auto 模式：未設定或無可用的分類器路由，改回詢問"


def _classifier_timeout(app: App) -> float:
    from ..context.config import Config

    val = getattr(app.cfg, "classifier_timeout", None)
    if val is None:
        val = getattr(getattr(app.agent, "config", None), "classifier_timeout", None)
    return float(val) if val is not None else float(Config.classifier_timeout)


def resolve_classifier_model(pool: Any, cfg: Any, *, rep_cfg: Any = None) -> Any | None:
    """Resolve the runtime classifier model.

    Precedence: explicit `models.routing.classifier` Role Route > legacy `cfg.classifier_model` > pool fallback.
    """
    if pool is None or not getattr(pool, "is_configured", False):
        return None
    explicit = (pool.routing.get("classifier") or "").strip() if hasattr(pool, "routing") else ""
    if explicit and explicit in getattr(pool, "models", {}):
        return pool.for_role("classifier")
    legacy = (getattr(cfg, "classifier_model", "") or "").strip() if cfg is not None else ""
    lead_model = pool.for_role("lead")
    lead_name = getattr(lead_model, "name", "") or (getattr(cfg, "model", "") if cfg is not None else "")
    if legacy and legacy != lead_name:
        from ..model.endpoint import endpoint_key
        from ..model.providers import make_model

        base_lead = getattr(lead_model, "base", lead_model)
        target_base_url = getattr(base_lead, "base_url", "") or (getattr(cfg, "base_url", "") if cfg is not None else "")
        target_key = endpoint_key(target_base_url)
        for attached in getattr(pool, "attached", ()):
            if (
                getattr(attached, "name", "") == legacy
                and endpoint_key(getattr(attached, "base_url", "")) == target_key
            ):
                attached.concurrency_setting = getattr(base_lead, "concurrency_setting", None)
                ep = getattr(attached, "endpoint", None)
                if ep is not None and hasattr(ep, "refresh"):
                    ep.refresh()
                return attached
        effective_rep = rep_cfg if rep_cfg is not None else getattr(pool, "repetition_config", None)
        inline_tc = (getattr(cfg, "inline_tool_calls", getattr(pool, "inline_tool_calls", True))
                     if cfg is not None else getattr(pool, "inline_tool_calls", True))
        clf_model = make_model(
            getattr(base_lead, "provider", "") or (getattr(cfg, "provider", "") if cfg is not None else ""),
            base_url=target_base_url,
            api_key=getattr(base_lead, "api_key", "") or (getattr(cfg, "api_key", "") if cfg is not None else ""),
            model=legacy,
            temperature=0.0,
            max_concurrency=getattr(base_lead, "concurrency_setting", None),
            engine=getattr(base_lead, "engine", getattr(cfg, "engine", "auto") if cfg is not None else "auto"),
            repetition_config=effective_rep,
            inline_tool_calls=inline_tc,
        )
        pool.attach(clf_model)
        return clf_model
    return pool.for_role("classifier")


def _model_setting_value(node_name: str, model: Any) -> str:
    name = str(getattr(model, "name", "") or "")
    node = (node_name or "").strip()
    if node and name and node != name:
        return f"{node}:{name}"
    return name or node or ""


def _sync_agent_models(app: App, reason: str = "/model") -> None:
    """同步 agent.scope.model、classifier、sidecar 與 cfg，支援從空池新增第一個節點或刪光全部節點。"""
    from ..model.endpoint import endpoint_key

    pool = app.agent.services.model_pool
    perms = getattr(app.agent.services, "permissions", None)
    judges_on = bool(getattr(app.cfg, "llm_judges_enabled", False)
                     or getattr(getattr(app.agent, "config", None), "llm_judges_enabled", False))
    if pool.is_configured:
        new_lead = pool.for_role("lead")
        if app.agent.scope.model is not new_lead:
            app.agent.discard_sidecar(reason)
        app.agent.scope.model = new_lead
        base_lead = getattr(new_lead, "base", new_lead)
        lead_key = endpoint_key(getattr(base_lead, "base_url", ""))
        lead_conc = getattr(base_lead, "concurrency_setting", None)
        for att in getattr(pool, "attached", ()):
            if endpoint_key(getattr(att, "base_url", "")) == lead_key:
                att.concurrency_setting = lead_conc
        if app.cfg is not None:
            app.cfg.base_url = getattr(new_lead, "base_url", "") or getattr(app.cfg, "base_url", "")
            app.cfg.model = getattr(new_lead, "name", "") or getattr(app.cfg, "model", "")
        if perms is not None:
            if not judges_on:
                perms.classifier = None
                perms.classifier_disabled_reason = CLASSIFIER_DISABLED_JUDGES_REASON
            else:
                clf_model = resolve_classifier_model(pool, app.cfg)
                timeout = _classifier_timeout(app)
                if clf_model is None:
                    perms.classifier = None
                    perms.classifier_disabled_reason = CLASSIFIER_UNAVAILABLE_ROUTE_REASON
                elif perms.classifier is not None:
                    perms.classifier.model = clf_model
                    perms.classifier.timeout = timeout
                    perms.classifier_disabled_reason = ""
                else:
                    from ..model.classifier import PermissionClassifier

                    perms.classifier = PermissionClassifier(clf_model, timeout=timeout, pool=pool)
                    perms.classifier.on_usage = lambda p, c: app.agent.scope.usage.root().child("classifier").call(p, c)
                    perms.classifier.activity_registry = app.agent.services.agent_registry
                    perms.classifier_disabled_reason = ""
        if hasattr(pool, "wire"):
            pool.wire()
    else:
        if app.agent.scope.model is not None:
            app.agent.discard_sidecar(reason)
        app.agent.scope.model = None
        if app.cfg is not None:
            app.cfg.base_url = ""
            app.cfg.model = ""
        if perms is not None:
            perms.classifier = None
            perms.classifier_disabled_reason = (
                CLASSIFIER_DISABLED_JUDGES_REASON if not judges_on else CLASSIFIER_UNAVAILABLE_ROUTE_REASON
            )
    services = getattr(app.agent, "services", None)
    if services is not None and hasattr(services, "sync_concurrency"):
        sync_cfg = app.cfg if hasattr(app.cfg, "max_background_tasks") else getattr(app.agent, "config", app.cfg)
        services.sync_concurrency(
            pool=pool,
            cfg=sync_cfg,
            fg_slots=getattr(getattr(app.agent, "scope", None), "subagent_slots", None),
        )
    refresh_screen(app)


def _print_model_table(app: App) -> None:
    from ..context.config import LOCAL_PROVIDER
    from ..model.pool import VALID_ROLES

    pool, c = app.agent.services.model_pool, app.console
    if not pool.configs:
        c.print(Text("尚未設定任何模型節點。請輸入 /model 開啟管理面板新增節點，或使用 /model add <名稱> <位址> [模型]。",
                     style="yellow"), soft_wrap=True)
        c.print(Text("用法：/model | /model add <名稱> <位址> [模型] [層級] [--provider openai|anthropic|gemini|codex] "
                     "[--key-env 變數 | --api-key 金鑰] [--scope user|project|local]", style="dim"))
        return
    rows = []
    any_cloud = any(n.provider != LOCAL_PROVIDER for n in pool.configs.values())      # 有雲端節點才多一欄供應商
    any_key = any(_key_label(n) != "—" for n in pool.configs.values())                 # 有節點設了金鑰才多一欄（只顯示遮罩）
    for nname, ncfg in pool.configs.items():
        m = pool.models[nname]
        roles = [r for r in VALID_ROLES if pool.role_node_name(r) == nname]
        cloud = ncfg.provider != LOCAL_PROVIDER
        dialect = getattr(m, "dialect", None)
        engine = ncfg.engine if ncfg.engine != "auto" or dialect is None else f"auto→{dialect.name}"
        rows.append([
            nname,
            *([ncfg.provider] if any_cloud else []),
            "—" if cloud else engine,
            ncfg.tier,
            m.name or "(自動)",
            mask_url_password(m.base_url),
            *([_key_label(ncfg)] if any_key else []),
            ", ".join(roles) or "—",
            pool.circuit_label(nname),
        ])
    headers = ["節點", *(["供應商"] if any_cloud else []), "引擎", "層級", "模型", "位址", *(["金鑰"] if any_key else []),
               "角色", "狀態"]
    c.print(section(c, "模型節點與角色分流", data_table(headers, rows, align="left")))
    c.print(Text("用法：/model <節點或模型> | /model use <節點或模型> | /model test [節點] | "
                 "/model add（互動模式不帶參數會一步步問）| /model add <名稱> <位址> [模型] [層級] "
                 "[--provider openai|anthropic|gemini|codex] [--key-env 變數 | --api-key 金鑰] [--ctx N] [--engine 名稱] "
                 "[--timeout 秒] | /model remove <節點> | /model route <角色> <節點>（add、remove、route 可加 "
                 "--scope user|project|local，預設 user）", style="dim"))


async def _probe_infos(app: App, names: list[str]) -> dict[str, Any]:
    """探測這幾個節點（空清單＝全部），回傳 節點 → 探測結果；不支援探測的節點不在結果裡。什麼都不印。"""
    pool = app.agent.services.model_pool
    if not names:
        return await pool.probe_all()
    found = {}
    for nname in names:
        refresh = getattr(pool.models.get(nname), "refresh_probe", None)
        if refresh is not None:
            found[nname] = await refresh()
    return found


async def _probe_nodes(app: App, names: list[str]) -> Result:
    """/model test（或 probe）：不給名稱就探測全部節點，給了名稱只探測那幾個。"""
    from .panel import probe_status

    pool, c = app.agent.services.model_pool, app.console
    if not pool.models and not names:
        c.print(Text("尚未設定任何模型節點，沒有可探測的節點。請先輸入 /model 新增節點。", style="yellow"))
        return Result()
    unknown = [n for n in names if n not in pool.models]
    if unknown:
        c.print(Text(f"找不到節點 {unknown[0]!r}；用 /model list 看有哪些節點", style="red"))
        return Result(error=True)
    found = await _probe_infos(app, names)
    rows = []
    for nname, info in found.items():
        status = probe_status(info)
        ctx_s = f"{info.context_tokens:,}" if info.context_tokens else "—"
        models_s = ", ".join(info.models[:3]) + ("…" if len(info.models) > 3 else "")
        rows.append([nname, info.dialect, pool.configs[nname].tier, ctx_s, models_s or "(無)", status])
    c.print(section(c, "節點健康與引擎探測",
                    data_table(["節點", "引擎", "層級", "視窗", "可用模型", "狀態"], rows, align="left")))
    return Result()


MODEL_SCOPE_DEFAULT = "user"        # Q7：/model add|remove|route 與舊的 /settings ip|api-key|model 預設寫進 User Scope


def _scope_path(app: App, scope: str) -> Path:
    """The settings file of a scope. Local follows the file the permission system was started with."""
    if scope == "local":
        local = getattr(getattr(app.agent.services, "permissions", None), "local_settings", None)
        if local:
            return Path(local)
    return settings_path_for_scope(scope, app.agent.scope.workdir)


def _scope_layers(app: App, attr: str, name: str) -> dict[str, Any]:
    """What each JSON layer holds right now for one node (`node_layers`) or one role's route (`routing_layers`)."""
    settings = load_settings(app.agent.scope.workdir, restrict_project=bool(getattr(app.cfg, "restrict_project", False)))
    return dict(getattr(settings, attr).get(name, {}))


def _all_node_layers(app: App) -> dict[str, dict[str, Any]]:
    settings = load_settings(app.agent.scope.workdir, restrict_project=bool(getattr(app.cfg, "restrict_project", False)))
    return settings.node_layers


def _node_summary(entry: Any) -> str:
    if not isinstance(entry, dict):
        return str(entry)
    return str(entry.get("model") or entry.get("base_url") or entry.get("provider") or "(未指定)")


def _node_shadow(app: App, name: str, scope: str, entry: dict[str, Any]) -> str:
    """Why a node written to `scope` is not the one in force (empty when it is): the resolver's sentence."""
    layers = _scope_layers(app, "node_layers", name)
    layers[scope] = entry
    notice = scoped_value_notice(f"models.nodes.{name}", layers, scope, _node_summary)
    if name != "default":
        return notice
    # 主端點的欄位還有環境變數、命令列旗標和別的設定值要比：順位不低於這個範圍的來源會蓋過節點的值（模型池用同一個順位）
    resolved = effective_sources(app)
    present = {"base_url": str(entry.get("base_url") or entry.get("url") or entry.get("ip") or "").strip(), "model": str(entry.get("model") or entry.get("name") or "").strip(),
               "api_key": str(entry.get("api_key_env") or entry.get("api_key") or "").strip()}
    above = [f"{field}（{describe(r)}）" for field, value in present.items()
             if value and (r := resolved.get(field)) is not None and r.source != "default" and not r.generated
             and effective_rank(r) >= RANK[scope]]
    if not above:
        return notice
    extra = f"但主端點的 {'、'.join(above)} 優先，節點裡的同名欄位不生效"
    return f"{notice}；{extra}" if notice else extra


def _node_still_defined(app: App, name: str, scope: str) -> str:
    """The highest scope other than `scope` that still defines node `name` ("" when none does)."""
    others = [s for s in _scope_layers(app, "node_layers", name) if s != scope]
    return max(others, key=SCOPES.index) if others else ""


def _route_shadow(app: App, role: str, scope: str, node: str) -> str:
    layers = _scope_layers(app, "routing_layers", role)
    layers[scope] = node
    return scoped_value_notice(f"models.routing.{role}", layers, scope)


def _store_node_key(app: App, ncfg: Any) -> tuple[Any, str, str]:
    """Q21: a key given as text goes to ~/.penna/.env as PENNA_KEY_<NODE> and the node keeps only `api_key_env`.
    Returns (node config without the key, error text, note text). The key is never printed; the session sees it at once."""
    secret = (ncfg.api_key or "").strip()
    if not mask_api_key(secret):
        return ncfg, "", ""
    env_name = node_key_env_name(ncfg.name)
    pool = app.agent.services.model_pool
    taken = [n for n, c in pool.configs.items() if n != ncfg.name and c.api_key_env == env_name]
    taken += [n for n, layers in _all_node_layers(app).items()
              if n != ncfg.name and any(v.get("api_key_env") == env_name for v in layers.values())]
    if taken or (ncfg.name != "default" and env_name == node_key_env_name("default")):
        who = taken[0] if taken else "default（主端點）"
        return ncfg, (f"沒有新增節點：變數 {env_name} 已經是節點 {who} 的金鑰，兩個名稱整理成同一個變數；"
                      "請換一個節點名稱，或改用 --key-env 指定另一個環境變數"), ""
    try:
        set_user_env_var(env_name, secret)
    except ValueError as e:
        return ncfg, f"沒有新增節點：{e}", ""
    except OSError as e:
        return ncfg, f"沒有新增節點：金鑰寫不進 ~/.penna/.env（{e.strerror or type(e).__name__}）", ""
    note = "" if activate_user_env_var(env_name, secret) else (
        f"但行程裡已經有真實的環境變數 {env_name}，它優先於 ~/.penna/.env 的這一行；這次對話用的是環境變數的值")
    child_env = getattr(app.agent.services, "child_env", None)
    if child_env is not None:
        child_env.register_credential(secret)
        child_env.dotenv_names.add(env_name)
    return replace(ncfg, api_key="local", api_key_env=env_name), "", note


async def _register_node(app: App, scope: str, ncfg: Any) -> None:
    """指令列與引導式 /model add 共用：金鑰另存 ~/.penna/.env、寫進選定範圍的設定檔、加進模型池、重新綁定用到它的角色、
    印出確認並重新探測。高一層的範圍已經有同名節點時，只寫檔並說明生效的是哪一份，這次對話的模型池不動。"""
    from ..context.settings import save_local_node

    pool, c = app.agent.services.model_pool, app.console
    nname = ncfg.name
    path = _scope_path(app, scope)
    ncfg, key_error, key_warning = _store_node_key(app, ncfg)
    if key_error:
        c.print(Text(key_error, style="red"), soft_wrap=True)
        return
    where = f"{scope}：{path}"
    stored = ncfg.api_key_env == node_key_env_name(nname) and ncfg.api_key_env != ""
    shadow = _node_shadow(app, nname, scope, ncfg.to_dict())
    if shadow:
        saved = save_local_node(path, nname, ncfg.to_dict())
        head = f"已寫入 {where}" if saved else f"寫不進 {path}（設定檔格式異常）"
        c.print(Text(f"{head}；{shadow}。這次對話沿用生效的那份，新設定下次啟動才換。", style="yellow"), soft_wrap=True)
        return
    old_lead = pool.lead_node_name()
    old_lead_value = _model_setting_value(old_lead, app.agent.scope.model)
    warned = len(pool.warnings)
    pool.add_node(ncfg)
    for warning in pool.warnings[warned:]:
        c.print(Text(warning, style="yellow"), soft_wrap=True)
    if not pool.routing.lead:
        pool.routing.set("lead", nname)
    _sync_agent_models(app, "/model add")
    saved = save_local_node(path, nname, pool.configs[nname].to_dict())
    new_lead = pool.lead_node_name()
    new_lead_value = _model_setting_value(new_lead, app.agent.scope.model)
    if new_lead_value != old_lead_value:
        record_setting(app, scope if saved else "session", "model", old_lead_value, new_lead_value, "/model add")
    note = f"（已寫入 {where}）" if saved else "（僅本次對話有效）"
    key_note = ""
    if ncfg.api_key_env:
        key_note = f"，API key 讀自環境變數 {ncfg.api_key_env}" + ("（你給的金鑰存在 ~/.penna/.env）" if stored else "")
    shown = mask_url_password(pool.configs[nname].base_url or pool.models[nname].base_url)   # 雲端官方端點：設定是空的
    c.print(Text(f"已新增節點 {nname} → {shown} [{ncfg.tier}]{key_note} {note}", style="green"))
    if key_warning:
        c.print(Text(key_warning, style="yellow"), soft_wrap=True)
    await _reprobe_node(app, pool.models[nname])


def _forget_node_key(app: App, key_var: str) -> str:
    """The notice after a node is removed: its PENNA_KEY_<NODE> line leaves ~/.penna/.env unless a node that is still
    defined (this session's pool, or any scope's file) names the same variable. Never prints the key."""
    pool = app.agent.services.model_pool
    users = [n for n, c in pool.configs.items() if c.api_key_env == key_var]
    users += [n for n, layers in _all_node_layers(app).items() if n not in pool.configs
              and any(v.get("api_key_env") == key_var for v in layers.values())]
    if users:
        return f"金鑰變數 {key_var} 還有節點 {users[0]} 在用，所以留在 ~/.penna/.env。"
    try:
        removed = remove_user_env_var(key_var)
    except (OSError, UnicodeDecodeError) as e:   # 不是 UTF-8 的 .env 也只是刪不掉，不讓 /model remove 半途當掉
        why = (e.strerror if isinstance(e, OSError) else "") or type(e).__name__
        return f"節點的金鑰還留在 ~/.penna/.env 的 {key_var}，刪不掉（{why}）；請自己編輯那個檔案。"
    return (f"已把金鑰那一行 {key_var} 從 ~/.penna/.env 刪掉。" if removed
            else f"~/.penna/.env 裡本來就沒有 {key_var}。")


def _remove_node(app: App, scope: str, args: list[str]) -> Result:
    from ..context.settings import remove_local_node

    pool, c = app.agent.services.model_pool, app.console
    if len(args) != 1:
        c.print(Text("用法：/model remove <節點名稱>（/model list 看有哪些節點）", style="yellow"))
        return Result()
    name = args[0]
    if name not in pool.configs:
        c.print(Text(f"找不到節點 {name!r}；用 /model list 看有哪些節點", style="red"))
        return Result(error=True)
    path = _scope_path(app, scope)
    dropped = remove_local_node(path, name)
    elsewhere = _node_still_defined(app, name, scope)
    if elsewhere:
        # 其他範圍還定義著這個節點：它仍然生效，不能從模型池拿掉（下次啟動也還在）
        head = f"已從 {scope}：{path} 移除 {name}" if dropped else f"{scope} 範圍的設定檔裡沒有節點 {name}"
        c.print(Text(f"{head}；但 {elsewhere} 範圍仍有同名節點，它還是生效的，沒有從這次對話拿掉。"
                     f"要連它一起移除請加 --scope {elsewhere}（Penna 不會自己改動那個檔案）", style="yellow"), soft_wrap=True)
        return Result()
    old_lead = pool.lead_node_name()
    old_lead_value = _model_setting_value(old_lead, app.agent.scope.model)
    key_var = pool.configs[name].api_key_env
    pool.remove_node(name)
    _sync_agent_models(app, "/model remove")
    new_lead = pool.lead_node_name()
    new_lead_value = _model_setting_value(new_lead, app.agent.scope.model)
    if new_lead_value != old_lead_value:
        record_setting(app, scope if dropped else "session", "model", old_lead_value, new_lead_value, "/model remove")
    if key_var and key_var == node_key_env_name(name):
        c.print(Text(_forget_node_key(app, key_var), style="dim"), soft_wrap=True)
    if dropped:
        note = f"（已從 {scope}：{path} 移除）"
    else:
        note = f"（{scope} 範圍的設定檔裡沒有它；它不在其他範圍的設定檔，下次啟動不會出現）"
    c.print(Text(f"已移除節點 {name}{note}", style="green"))
    if not pool.is_configured:
        c.print(Text("目前模型池已無任何節點；輸入 /model 可重新新增節點。", style="dim"))
    return Result()


_ADD_KEYS_HINT = "↑↓ 選擇 · Enter 確認 · Esc 取消"
_OFFICIAL_ENDPOINT = "(官方端點)"
_ASK_ATTEMPTS = 3


def _node_presets() -> tuple[Any, ...]:
    from .model_panel import PROVIDER_TEMPLATES, ProviderTemplate

    return (
        *PROVIDER_TEMPLATES,
        ProviderTemplate(
            key="custom",
            label="Other OpenAI-compatible URL",
            note="自己輸入位址，例如區網主機或其他 OpenAI 相容服務",
            provider=LOCAL_PROVIDER,
            base_url="",
            model="",
            tier="tier2",
            auth_mode="none",
            api_key_env="",
            default_name="custom",
        ),
    )


_TIER_CHOICES = (("tier1", "主力模型（優先）"), ("tier2", "輕量／輔助溢流模型"))


class _AddCancelled(Exception):
    """引導式 /model add 裡按了 Esc（或輸入已經結束）。"""


async def _ask_step(ask: Any, prompt: str, *args: Any, **kwargs: Any) -> str:
    try:
        answer = await ask(prompt, *args, **kwargs)
    except EOFError as exc:
        raise _AddCancelled from exc
    return str(answer or "").strip()


async def _ask_node_name(app: App, preset: Any) -> str:
    pool, c, layer = app.agent.services.model_pool, app.console, app.input_layer
    default, n = preset.default_name, 2
    while default in pool.configs:
        default, n = f"{preset.default_name}-{n}", n + 1
    for _ in range(_ASK_ATTEMPTS):
        name = await _ask_step(layer.ask_text, f"輸入節點名稱（Enter 套用預設 {default}，Esc 取消）",
                               default=default) or default
        if not any(ch.isspace() or ch == ":" for ch in name):
            return name
        c.print(Text("節點名稱不能有空白或冒號，請再輸入一次。", style="yellow"))
    raise _AddCancelled


async def _ask_node_url(app: App, preset: Any) -> str:
    """雲端預設是官方端點（回傳空字串，使用者不必知道 - 的寫法）；本機預設是類型的位址；自訂類型一定要輸入位址。"""
    c, layer = app.console, app.input_layer
    if preset.cloud:
        raw = await _ask_step(layer.ask_text, "服務位址（Enter 使用官方端點；要自訂就輸入位址，Esc 取消）",
                              default=_OFFICIAL_ENDPOINT)
        return "" if raw in ("", "-", _OFFICIAL_ENDPOINT) else raw
    if preset.base_url:
        raw = await _ask_step(layer.ask_text, f"服務位址（Enter 套用預設 {preset.base_url}，Esc 取消）",
                              default=preset.base_url)
        return preset.base_url if raw in ("", "-") else raw
    for _ in range(_ASK_ATTEMPTS):
        raw = await _ask_step(layer.ask_text, "服務位址（OpenAI 相容的端點，例如 http://192.168.1.20:8000/v1；Esc 取消）",
                              default="")
        if raw and raw != "-":
            return raw
        c.print(Text("這個類型一定要填服務位址。", style="yellow"))
    raise _AddCancelled


async def _ask_key_env(app: App, preset: Any) -> str:
    """雲端一定問（預設是慣用的變數）；自訂位址可以留空；本機伺服器不問。只收變數名稱，貼上金鑰會被擋下，也不會顯示。"""
    if not preset.cloud and preset.key != "custom":
        return ""
    c, layer = app.console, app.input_layer
    if preset.cloud:
        prompt = (f"API key 的環境變數名稱（Enter 套用預設 {preset.api_key_env}，Esc 取消）。"
                  "penna 每次從這個環境變數讀金鑰，不會把金鑰寫進設定檔")
    else:
        prompt = ("API key 的環境變數名稱（服務不需要金鑰就留空，Esc 取消）。"
                  "penna 從這個環境變數讀金鑰，不會把金鑰寫進設定檔")
    for _ in range(_ASK_ATTEMPTS):
        raw = await _ask_step(layer.ask_text, prompt, default=preset.api_key_env)
        if not raw:
            return preset.api_key_env
        if _valid_env_name(raw):
            return raw
        c.print(Text("要填環境變數的名稱（例如 OPENAI_API_KEY），不是金鑰本身。", style="yellow"))
    raise _AddCancelled


async def _ask_window(app: App) -> int:
    c, layer = app.console, app.input_layer
    for _ in range(_ASK_ATTEMPTS):
        raw = await _ask_step(layer.ask_text, "上下文視窗 tokens（64000 / 128000 / 256000，留空自動偵測；Esc 取消）",
                              default="")
        if not raw:
            return 0
        tokens = _parse_tokens(raw.replace(",", "").replace("_", ""))
        if tokens is not None:
            return tokens
        c.print(Text("上下文視窗要填 1024 以上的 tokens 數（例如 128000 或 128k）。", style="yellow"))
    raise _AddCancelled


async def _guided_model_add(app: App, scope: str) -> None:
    """不帶參數的 /model add：一步步問類型、名稱、位址、模型、層級，雲端再問金鑰的環境變數，最後問上下文視窗。
    預覽之後走和指令列同一條路新增（_register_node）。任何一步按 Esc 都會取消，什麼都不寫。"""
    from ..model.pool import ModelNodeConfig, node_base_url, provider_default
    from .input_layer import Choice

    c, layer = app.console, app.input_layer
    pool = app.agent.services.model_pool
    c.print(Text("新增模型節點：每一步按 Enter 套用預設值，按 Esc 取消。", style="dim"))
    presets = _node_presets()
    try:
        key = await _ask_step(layer.ask_choice, f"選擇類型（{_ADD_KEYS_HINT}）",
                              [Choice(p.key, p.label, p.note) for p in presets], default=presets[0].key)
        preset = next((p for p in presets if p.key == key), None)
        if preset is None:
            raise _AddCancelled
        name = await _ask_node_name(app, preset)
        url = await _ask_node_url(app, preset)
        example = f"例如 {preset.example}，" if preset.example else ""
        hint = (f"留空用預設模型 {provider_default(preset.provider, 'default_model')}" if preset.cloud
                else "留空自動偵測")
        model = await _ask_step(layer.ask_text, f"模型名稱（{example}{hint}）", default="")
        tier = await _ask_step(layer.ask_choice, f"層級（{_ADD_KEYS_HINT}）",
                               [Choice(t, t, d) for t, d in _TIER_CHOICES], default="tier1")
        if tier not in {t for t, _ in _TIER_CHOICES}:
            raise _AddCancelled
        key_env = await _ask_key_env(app, preset)
        window = await _ask_window(app)
        shown = mask_url_password(node_base_url(preset.provider, url))
        rows = [
            ("類型", preset.label),
            ("名稱", name + ("（會取代現有的同名節點）" if name in pool.configs else "")),
            ("位址", shown + ("（官方端點）" if preset.cloud and not url else "")),
            ("模型", model or ("供應商的預設模型" if preset.cloud else "自動偵測")),
            ("層級", tier),
            ("API key", f"每次從環境變數 {key_env} 讀取，設定檔只記變數名稱" if key_env else "不需要"),
            ("上下文視窗", f"{window:,} tokens" if window else "自動偵測"),
        ]
        c.print(Text("即將新增的模型節點：", style="bold"))
        for label, value in rows:
            c.print(Text(f"  {label}：{value}"), soft_wrap=True)
        confirm = await _ask_step(layer.ask_choice, f"確認新增？（{_ADD_KEYS_HINT}）",
                                  [Choice("yes", "新增", f"寫入 {scope} 範圍"), Choice("no", "取消", "什麼都不寫")],
                                  default="yes")
        if confirm != "yes":
            raise _AddCancelled
    except _AddCancelled:
        c.print(Text("已取消新增模型", style="yellow"))
        return
    opts: dict[str, Any] = {"provider": preset.provider}
    if key_env:
        opts["api_key_env"] = key_env
    if window:
        opts["context_tokens"] = window
    await _register_node(app, scope, ModelNodeConfig(name=name, base_url=url, model=model, tier=tier, **opts))
    c.print(Text(f"要讓主模型改用這個節點：/model use {name}；指定給某個角色：/model route <角色> {name}", style="dim"))


async def _panel_model_add(app: App, scope: str, edit: str = "") -> bool:
    """互動的 /model add：統一開啟 NodeForm（全螢幕與行內 TTY 皆可）。開不了面板就回傳 False，改走逐步提問。
    edit 是既有節點的名稱時，預填該節點設定進入編輯模式。"""
    from .model_panel import NodeForm, blank_node_draft, draft_from_node

    opener = getattr(app.input_layer, "open_panel", None)
    if opener is None:
        return False
    c, pool = app.console, app.agent.services.model_pool
    targets = {s: str(_scope_path(app, s)) for s in SCOPES}
    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if edit and edit in pool.configs:
        panel = NodeForm(
            draft_from_node(pool.configs[edit]),
            mode="edit",
            original_name=edit,
            existing=set(pool.configs),
            scope=scope,
            targets=targets,
            probe_config=lambda ncfg: _probe_node_config(app, ncfg),
            loop=loop,
        )
    else:
        panel = NodeForm(
            blank_node_draft(),
            mode="add",
            existing=set(pool.configs),
            scope=scope,
            targets=targets,
            probe_config=lambda ncfg: _probe_node_config(app, ncfg),
            loop=loop,
        )
    if not await opener(panel):
        return False
    if panel.result is None:
        c.print(Text("已取消新增模型", style="yellow"))
        return True
    await _register_node(app, panel.scope or scope, panel.result)
    name = panel.result.name
    c.print(Text(f"要讓主模型改用這個節點：/model use {name}；指定給某個角色：/model route <角色> {name}", style="dim"))
    return True


def _scope_paths_map(app: App) -> dict[str, Path]:
    return {s: _scope_path(app, s) for s in SCOPES}


def _models_snapshot(app: App) -> Any:
    from ..context.settings import node_owning_scope
    from ..model.pool import VALID_ROLES
    from .panel import ModelNodeRow, ModelsSnapshot, probe_status

    pool = app.agent.services.model_pool
    scope_paths = _scope_paths_map(app)
    workdir = app.agent.scope.workdir
    lead_name = pool.lead_node_name()
    nodes = []
    for nname, ncfg in pool.configs.items():
        if nname not in pool.models:
            continue
        m = pool.models[nname]
        slots, slot_source = pool.node_slot_info(nname)
        last_probe = getattr(m, "last_probe", None)
        status = probe_status(last_probe) if last_probe is not None else pool.circuit_label(nname)
        roles = tuple(
            r for r in VALID_ROLES
            if (r == "lead" and lead_name == nname) or (r != "lead" and (pool.routing.get(r) or "") == nname)
        )
        owning = node_owning_scope(nname, workdir, scope_paths=scope_paths) or ""
        nodes.append(ModelNodeRow(
            name=nname,
            provider=ncfg.provider,
            tier=ncfg.tier,
            model=getattr(m, "name", "") or ncfg.model or "",
            url=mask_url_password(getattr(m, "base_url", "") or ncfg.base_url),
            roles=roles,
            status=status,
            slots=slots,
            slot_source=slot_source,
            scope=owning,
            config=ncfg,
        ))
    routes = tuple(
        (r, (lead_name if r == "lead" else (pool.routing.get(r) or "")))
        for r in VALID_ROLES
    )
    return ModelsSnapshot(nodes=tuple(nodes), routes=routes)


async def _probe_node_config(app: App, ncfg: Any) -> Any:
    """唯讀探測單一節點設定（絕不先修改 live ModelPool，由呼叫端驗證 generation 後才套用）。"""
    from ..model.pool import node_base_url, resolve_api_key
    from ..model.providers import make_model
    from .panel import config_fingerprint

    pool = app.agent.services.model_pool
    existing_cfg = pool.configs.get(ncfg.name)
    existing_model = pool.models.get(ncfg.name)
    if existing_cfg is not None and config_fingerprint(existing_cfg) == config_fingerprint(ncfg) and existing_model is not None:
        probe_fn = getattr(existing_model, "probe_engine", None)
        if probe_fn is not None:
            return await probe_fn()
    api_key, _ = resolve_api_key(ncfg)
    temp = make_model(
        ncfg.provider,
        base_url=node_base_url(ncfg.provider, ncfg.base_url),
        api_key=api_key,
        timeout_s=ncfg.timeout_s,
        model=ncfg.model,
        temperature=ncfg.temperature,
        max_concurrency=ncfg.max_concurrency,
        engine=ncfg.engine,
    )
    try:
        probe_fn = getattr(temp, "probe_engine", None)
        if probe_fn is not None:
            return await probe_fn()
        refresh = getattr(temp, "refresh_probe", None)
        if refresh is not None:
            return await refresh()
        raise LookupError("這個節點不支援探測")
    finally:
        aclose = getattr(temp, "aclose", None)
        if callable(aclose):
            await aclose()


def _apply_node_probe(app: App, name: str, ncfg: Any, info: Any) -> None:
    """Apply a fresh probe result to live ModelPool only if the node config still matches."""
    from ..model.dialect import EngineProbe
    from .panel import config_fingerprint

    pool = app.agent.services.model_pool
    cur_cfg = pool.configs.get(name)
    if cur_cfg is None or config_fingerprint(cur_cfg) != config_fingerprint(ncfg):
        return
    model = pool.models.get(name)
    if model is None:
        return
    apply_fn = getattr(model, "apply_probe", None)
    if callable(apply_fn) and isinstance(info, EngineProbe):
        apply_fn(info)
    if getattr(info, "healthy", False):
        pool.breaker(name).success()
    if hasattr(pool, "wire"):
        pool.wire()
    services = getattr(app.agent, "services", None)
    if services is not None and hasattr(services, "sync_concurrency"):
        sync_cfg = app.cfg if hasattr(app.cfg, "max_background_tasks") else getattr(app.agent, "config", app.cfg)
        services.sync_concurrency(
            pool=pool,
            cfg=sync_cfg,
            fg_slots=getattr(getattr(app.agent, "scope", None), "subagent_slots", None),
        )


def _save_model_node_instant(app: App, ncfg: Any, scope: str, original_name: str = "") -> tuple[bool, str, str]:
    """Validate, atomically persist one node to `scope`, and sync live ModelPool (rollback-safe on disk failure)."""
    from ..context.settings import rename_node_across_scopes, save_local_node
    from ..model.pool import VALID_ROLES

    pool = app.agent.services.model_pool
    clean_cfg, key_err, key_warn = _store_node_key(app, ncfg)
    if key_err:
        return False, key_err, "red"
    path = _scope_path(app, scope)
    scope_paths = _scope_paths_map(app)
    node_dict = clean_cfg.to_dict()
    shadow = _node_shadow(app, clean_cfg.name, scope, node_dict)

    if original_name and original_name != clean_cfg.name:
        ok, err = rename_node_across_scopes(
            original_name, clean_cfg.name, node_dict, scope, app.agent.scope.workdir, scope_paths=scope_paths,
        )
        if not ok:
            return False, f"儲存節點失敗：{err}", "red"
    else:
        if not save_local_node(path, clean_cfg.name, node_dict):
            return False, f"無法寫入 {scope} 設定檔：{path}", "red"

    if shadow:
        return True, f"已寫入 {scope}；{shadow}（本次對話沿用生效的設定）", "yellow"

    old_lead = pool.lead_node_name()
    old_lead_value = _model_setting_value(old_lead, app.agent.scope.model)
    if original_name and original_name != clean_cfg.name:
        repointed = [r for r in VALID_ROLES if pool.routing.get(r) == original_name]
        pool.add_node(clean_cfg)
        for r in repointed:
            pool.routing.set(r, clean_cfg.name)
        if not _node_still_defined(app, original_name, scope):
            pool.remove_node(original_name)
    else:
        pool.add_node(clean_cfg)
        if not pool.routing.lead:
            pool.routing.set("lead", clean_cfg.name)

    _sync_agent_models(app, "/settings models")
    new_lead = pool.lead_node_name()
    new_lead_value = _model_setting_value(new_lead, app.agent.scope.model)
    if new_lead_value != old_lead_value:
        record_setting(app, scope, "model", old_lead_value, new_lead_value, "model_panel")
    if key_warn:
        return True, f"已儲存節點 {clean_cfg.name}（{scope}）；{key_warn}", "yellow"
    return True, f"已儲存節點 {clean_cfg.name}（{scope}）", "green"


def _inspect_model_delete(app: App, name: str) -> tuple[str, list[tuple[str, str]]]:
    """Inspect owning scope and all `(scope, role)` routes across all scopes & live pool referencing `name`."""
    from ..context.settings import find_node_route_references, node_owning_scopes
    from ..model.pool import VALID_ROLES

    scope_paths = _scope_paths_map(app)
    workdir = app.agent.scope.workdir
    owners = node_owning_scopes(name, workdir, scope_paths=scope_paths)
    owning_scope = owners[-1] if owners else ""
    if len(owners) > 1:
        # Deleting the highest-precedence override reveals a lower-scope node; routes stay valid
        return owning_scope, []
    refs: list[tuple[str, str]] = list(find_node_route_references(name, workdir, scope_paths=scope_paths))
    seen_roles = {role for _, role in refs}
    pool = app.agent.services.model_pool
    for role in VALID_ROLES:
        if (pool.routing.get(role) or "") == name and role not in seen_roles:
            refs.append((owning_scope or "session", role))
    return owning_scope, refs


def _delete_model_node_instant(app: App, name: str) -> tuple[bool, str, str]:
    """Atomically delete `name` from its owning scope, sweep dangling routes across all scopes, and sync ModelPool."""
    from ..context.settings import delete_node_across_scopes
    from ..model.pool import ModelPool

    pool = app.agent.services.model_pool
    scope_paths = _scope_paths_map(app)
    workdir = app.agent.scope.workdir
    res = delete_node_across_scopes(name, workdir, scope_paths=scope_paths)
    if not res.ok:
        return False, f"刪除節點 {name} 失敗：{res.error}", "red"

    old_lead = pool.lead_node_name()
    old_lead_value = _model_setting_value(old_lead, app.agent.scope.model)
    if res.still_defined_in is not None:
        fresh_settings = load_settings(workdir, restrict_project=bool(getattr(app.cfg, "restrict_project", False)))
        if app.cfg is not None:
            rebuilt = ModelPool.from_settings(fresh_settings, app.cfg)
            if name in rebuilt.configs:
                pool.add_node(rebuilt.configs[name])
        _sync_agent_models(app, "/settings models delete")
        new_lead = pool.lead_node_name()
        new_lead_value = _model_setting_value(new_lead, app.agent.scope.model)
        if new_lead_value != old_lead_value:
            record_setting(app, res.deleted_from or "session", "model", old_lead_value, new_lead_value, "model_panel")
        return True, f"已從 {res.deleted_from} 移除 {name}（改由 {res.still_defined_in} 範圍的同名節點生效）", "yellow"

    old_cfg = pool.configs.get(name)
    key_var = old_cfg.api_key_env if old_cfg is not None else ""
    pool.remove_node(name)
    _sync_agent_models(app, "/settings models delete")
    new_lead = pool.lead_node_name()
    new_lead_value = _model_setting_value(new_lead, app.agent.scope.model)
    if new_lead_value != old_lead_value:
        record_setting(app, res.deleted_from or "session", "model", old_lead_value, new_lead_value, "model_panel")
    if key_var and key_var == node_key_env_name(name):
        _forget_node_key(app, key_var)

    cleared_text = (
        f"（已清除懸空路由：{'、'.join(f'{sc}:{r}' for sc, r in res.cleared_routes)}）"
        if res.cleared_routes else ""
    )
    where = f"（{res.deleted_from}）" if res.deleted_from else ""
    if not pool.is_configured or not pool.routing.lead:
        return True, f"已刪除節點 {name}{where}{cleared_text}；注意：lead 目前未指派", "yellow"
    return True, f"已刪除節點 {name}{where}{cleared_text}", "green"


CLASSIFIER_FAIL_CLOSED_REMINDER = (
    "提醒：llm_judges_enabled 目前關閉，請至使用者層 Config 分頁開啟後才啟用 auto 模式與 prompt hook"
)


def _set_model_route_instant(app: App, role: str, node_name: str, scope: str) -> tuple[bool, str, str]:
    """Atomically save one Role Route to `scope` and sync live ModelPool (strict ADR 0005 fail-closed)."""
    from ..context.settings import save_local_routing
    from ..model.pool import VALID_ROLES
    from .panel import AUTO_ROUTE_LABEL, UNASSIGNED

    if role not in VALID_ROLES:
        return False, f"未知角色 {role!r}", "red"
    pool = app.agent.services.model_pool
    target = (node_name or "").strip()
    if target and target not in pool.models:
        return False, f"找不到節點 {target!r}", "red"
    path = _scope_path(app, scope)
    if not save_local_routing(path, role, target):
        return False, f"無法寫入 {scope} 設定檔：{path}", "red"
    if target:
        shadow = _route_shadow(app, role, scope, target)
        if shadow:
            return True, f"已寫入 {scope}；{shadow}（本次對話分流未變）", "yellow"

    old_target = pool.lead_node_name() if role == "lead" else (pool.routing.get(role) or "")
    old_value = _model_setting_value(old_target, pool.models.get(old_target) if old_target else None)
    pool.routing.set(role, target)
    if role in ("lead", "compact"):
        app.agent.discard_sidecar(f"/settings route {role}")
    _sync_agent_models(app, f"/settings route {role}")
    setting_key = "model" if role == "lead" else f"model.{role}"
    new_value = _model_setting_value(target, pool.models.get(target) if target else None)
    record_setting(app, scope, setting_key, old_value, new_value, "model_panel")

    shown = target or (UNASSIGNED if role == "lead" else AUTO_ROUTE_LABEL)
    judges_on = bool(getattr(app.cfg, "llm_judges_enabled", False)
                     or getattr(getattr(app.agent, "config", None), "llm_judges_enabled", False))
    if role == "classifier" and target and not judges_on:
        return True, f"已將 classifier 設為 {shown}（{scope}）；{CLASSIFIER_FAIL_CLOSED_REMINDER}", "yellow"
    return True, f"已將 {role} 設為 {shown}（{scope}）", "green"


def _build_models_callbacks(app: App) -> Any:
    from .panel import ModelsCallbacks

    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    return ModelsCallbacks(
        snapshot=lambda: _models_snapshot(app),
        on_save_node=lambda cfg, scope, orig: _save_model_node_instant(app, cfg, scope, orig),
        on_delete_node=lambda name: _delete_model_node_instant(app, name),
        on_set_route=lambda role, node, scope: _set_model_route_instant(app, role, node, scope),
        inspect_delete=lambda name: _inspect_model_delete(app, name),
        probe_node=lambda _name, cfg: _probe_node_config(app, cfg),
        apply_probe=lambda name, cfg, info: _apply_node_probe(app, name, cfg, info),
        probe_config=lambda cfg: _probe_node_config(app, cfg),
        targets={s: str(_scope_path(app, s)) for s in SCOPES},
        loop=loop,
        default_scope=MODEL_SCOPE_DEFAULT,
    )


@command("/model", "[名稱]", "顯示或切換模型", "config")
async def cmd_model(app: App, args: str) -> Result | None:
    from ..context.config import LOCAL_PROVIDER
    from ..model.pool import ModelNodeConfig, VALID_ROLES, parse_tier_hint
    from ..context.settings import save_local_routing

    raw = args.strip()
    pool = app.agent.services.model_pool
    c = app.console
    parts = raw.split()
    sub = parts[0].lower() if parts else ""
    scope = MODEL_SCOPE_DEFAULT
    if sub in ("add", "remove", "route"):           # Q7：寫檔的子指令可選範圍；use 只換這次對話，什麼都不寫
        try:
            words, scope = _parse_scope(" ".join(parts[1:]), MODEL_SCOPE_DEFAULT)
        except ValueError as e:
            c.print(Text(str(e), style="red"))
            return Result(error=True)
        parts = [parts[0], *words]

    if sub == "" and _can_prompt(app) and await open_settings(app, "Models"):
        return Result()
    if sub in ("", "list"):
        _print_model_table(app)
        return Result()

    if sub in ("probe", "test"):
        return await _probe_nodes(app, parts[1:])

    if sub == "add":
        if len(parts) == 1:
            if _can_prompt(app):
                if not await _panel_model_add(app, scope):
                    await _guided_model_add(app, scope)
            else:
                c.print(Text(_MODEL_ADD_USAGE, style="yellow"))
            return Result()
        positional, opts, bad = _parse_model_add(parts[1:])
        if bad:
            c.print(Text(bad, style="yellow"))
            return Result()
        if len(positional) < 2 or len(positional) > 4:
            c.print(Text(_MODEL_ADD_USAGE, style="yellow"))
            return Result()
        nname, nurl = positional[0], positional[1]
        if nurl == "-":
            if opts.get("provider", LOCAL_PROVIDER) == LOCAL_PROVIDER:
                c.print(Text("位址寫 - 只適用雲端 provider（--provider anthropic、gemini 或 codex）。", style="yellow"))
                return Result()
            nurl = ""
        nmodel = positional[2] if len(positional) >= 3 else ""
        if len(positional) >= 4:
            parsed_tier = parse_tier_hint(positional[3])
            if parsed_tier is None:
                c.print(Text(f"未知層級 {positional[3]!r}；可用 tier1、tier2（相容 primary、fast、low）", style="yellow"))
                return Result()
            ntier = parsed_tier
        else:
            ntier = "tier1"
        await _register_node(app, scope, ModelNodeConfig(name=nname, base_url=nurl, model=nmodel, tier=ntier, **opts))
        return Result()

    if sub == "remove":
        return _remove_node(app, scope, parts[1:])

    if sub == "use":
        if len(parts) < 2:
            c.print(Text("用法：/model use <節點或模型>（例如 /model use ollama；/model list 看有哪些節點）", style="yellow"))
            return Result()
        raw = raw.split(None, 1)[1].strip()

    if sub == "route":
        if len(parts) != 3 or parts[1] not in VALID_ROLES:
            c.print(Text(f"用法：/model route <{'|'.join(VALID_ROLES)}> <節點名稱>", style="yellow"))
            return Result()
        if not pool.models:
            c.print(Text("尚未設定任何模型節點；先用 /model 或 /model add 新增", style="red"))
            return Result(error=True)
        role, target = parts[1], parts[2]
        if target not in pool.models:
            c.print(Text(f"找不到節點 {target!r}；先用 /model add 新增", style="red"))
            return Result()
        path = _scope_path(app, scope)
        if shadow := _route_shadow(app, role, scope, target):
            saved = save_local_routing(path, role, target)
            head = f"已寫入 {scope}：{path}" if saved else f"寫不進 {path}（設定檔格式異常）"
            c.print(Text(f"{head}；{shadow}。這次對話的分流沒有改，新設定下次啟動才換。", style="yellow"), soft_wrap=True)
            return Result()
        old_target = pool.lead_node_name() if role == "lead" else (pool.routing.get(role) or "")
        old_value = _model_setting_value(old_target, pool.models.get(old_target) if old_target else None)
        node_name, new_model = pool.switch_role(role, target)
        if role in ("lead", "compact"):   # 背景摘要用的是這兩個角色的模型
            app.agent.discard_sidecar(f"/model route {role}")
        _sync_agent_models(app, f"/model route {role}")
        saved = save_local_routing(path, role, node_name)
        setting_key = "model" if role == "lead" else f"model.{role}"
        record_setting(
            app,
            scope if saved else "session",
            setting_key,
            old_value,
            _model_setting_value(node_name, new_model),
            "/model route",
        )
        note = f"（已寫入 {scope}：{path}）" if saved else "（僅本次對話有效）"
        c.print(Text(f"已將角色 {role} 分流至節點 {node_name}（{new_model.name or mask_url_password(new_model.base_url)}）{note}",
                     style="green"))
        if role == "classifier" and not bool(getattr(app.cfg, "llm_judges_enabled", False)):
            c.print(Text(CLASSIFIER_FAIL_CLOSED_REMINDER, style="yellow"), soft_wrap=True)
        await _reprobe_node(app, new_model)
        return Result()

    if not pool.is_configured:
        c.print(Text("尚未設定任何模型節點；請先用 /model 或 /model add 新增節點。", style="yellow"))
        return Result(error=True)

    if raw not in pool.models:
        prefix, sep, rest = raw.partition(":")
        target_node = prefix if sep and prefix in pool.models and rest.strip() else pool.role_node_name("lead")
        wanted = rest.strip() if target_node == prefix and sep else raw
        target = pool.models.get(target_node)
        if hasattr(target, "check_model"):           # 雲端：和 Claude Code 一樣先認別名、先確認模型存在再換
            wanted = target.full_name(wanted)
            refused = await target.check_model(wanted)
            if refused:
                cur_name = getattr(app.agent.scope.model, "name", "") or "(未設定)"
                c.print(Text(f"沒有切換：找不到模型 {wanted}（{refused}）；仍使用 {cur_name}",
                             style="red"), soft_wrap=True)
                return Result(error=True)
            raw = f"{target_node}:{wanted}" if target_node == prefix and sep else wanted
    known = set(pool.configs)
    from ..model.pool import NoModelConfiguredError

    old_node = pool.role_node_name("lead")
    old_value = _model_setting_value(old_node, app.agent.scope.model)
    try:
        node_name, new_model = pool.switch_role("lead", raw)
    except NoModelConfiguredError as e:
        c.print(Text(str(e), style="yellow"))
        return Result(error=True)
    app.agent.discard_sidecar("/model")   # 換了模型：背景摘要的快取前綴與模型都不同了
    app.agent.scope.model = new_model
    classifier = getattr(app.agent.services.permissions, "classifier", None)
    if classifier is not None and getattr(app.cfg, "classifier_model", "") == "" and not pool.routing.classifier:
        classifier.model = pool.for_role("classifier")
    record_setting(app, "session", "model", old_value, _model_setting_value(node_name, new_model), "/model")
    # 狀態全部改完才等網路：Esc 落在這裡時，lead 與分類器已經一致，只少了確認訊息
    resolve = getattr(new_model, "resolve_name", None)
    name = await resolve() if resolve else new_model.name
    c.print(f"已切換模型：{name}（節點 {node_name}）")
    if node_name not in known:
        c.print(Text(f"其他角色仍使用原節點的模型，沒有被改到（lead 改用複製出來的節點 {node_name}）。", style="dim"))
    await _reprobe_node(app, new_model)
    return Result()


@command("/effort", "[程度]", "檢視或切換模型推論程度（若目前 provider 支援）", "config")
async def cmd_effort(app: App, args: str) -> Result | None:
    from .views import model_effort_levels

    c = app.console
    model = app.agent.scope.model
    levels = model_effort_levels(model)
    if not levels:
        name = getattr(model, "name", "") or "目前模型"
        c.print(Text(f"目前的 provider／模型（{name}）不支援調整推論程度。", style="yellow"))
        return Result()
    current = getattr(app.cfg, "effort", None)
    want = args.strip().lower()
    if not want:
        if _can_prompt(app):
            from .input_layer import Choice

            choices = [Choice("default", "default", "回復 provider 預設", value="default")]
            choices.extend(Choice(lv, lv, value=lv) for lv in levels)
            default_choice = current if current in levels else "default"
            want = (await _ask(app.input_layer.ask_choice, "選擇模型推論程度：", choices,
                               default=default_choice)).lower()
            if not want:
                return Result()
        else:
            shown = current or "預設"
            c.print(f"目前推論程度：{shown}")
            c.print(Text(f"支援的程度：{', '.join(levels)}（或 default 回復預設）", style="dim"))
            return Result()
    if want in ("default", "auto", "reset"):
        _apply_and_record(app, "effort", None, "local", "/effort")
        c.print(Text("推論程度已回復為預設（由模型／provider 自行決定）。", style="green"))
        return Result()
    if want in levels:
        _apply_and_record(app, "effort", want, "local", "/effort")
        c.print(Text(f"推論程度已切換為 {want}", style="green"))
        return Result()
    c.print(Text(f"不支援的推論程度 {want!r}；目前模型支援：{', '.join(levels)}（或 default 回復預設）", style="red"))
    return Result(error=True)


@command("/language", "[語言]", "顯示或切換回覆語言（留空 = 關閉）", "config")
async def cmd_language(app: App, args: str) -> Result | None:
    raw = args.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        # /language '' 或 /language "" 是關閉；引號包住的值去掉引號
        app.agent.reconfigure(language=raw[1:-1].strip())
        app.console.print(f"回覆語言：{app.agent.config.language or '（未設定，用模型預設）'}（下一輪起生效）")
        return Result()
    if not raw:
        if _can_prompt(app):
            from .input_layer import Choice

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
                                                             default=app.agent.config.language)).strip()
                except EOFError:
                    return Result()
            app.agent.reconfigure(language=picked)
            app.console.print(
                f"回覆語言：{app.agent.config.language or '（未設定，用模型預設）'}（下一輪起生效；/language '' 關閉）"
            )
            return Result()
        app.console.print(f"回覆語言：{app.agent.config.language or '（未設定，用模型預設）'}")
        return Result()
    app.agent.reconfigure(language=raw)
    app.console.print(f"回覆語言：{app.agent.config.language}（下一輪起生效；/language '' 關閉）")


def _short(path, workdir) -> str:
    from ..context.project import user_home

    s = str(path)
    try:
        return str(Path(s).relative_to(workdir))
    except (ValueError, TypeError):
        pass
    home_dir = user_home()
    home = str(home_dir) if home_dir is not None else ""
    if home and s.startswith(home):
        return "~" + s[len(home):]
    parts = Path(s).parts
    return "\\".join(parts[-2:]) if len(parts) > 2 else s


@command("/context", "[--all]", "上下文用量分布：各來源佔多少 token，以及專案說明檔、Skill、記憶（--all 展開全部 Skill）", "info")
def cmd_context(app: App, args: str) -> Result | None:
    from ..context.compact import estimate_text, estimate_tokens
    from .views import build_context_skill_rows, context_panel, context_parts, effective_window, window_fact

    flags = {tok.lower() for tok in args.split()}
    show_all = bool(flags & {"--all", "-a", "--verbose", "-v"})

    refresh_project(app)
    agent, session, c = app.agent, app.agent.scope.session, app.console
    window = effective_window(agent, app.cfg)
    panel = context_panel(
        c,
        context_parts(agent),
        window,
        agent.effective_compaction().summarize_at if window else 0,
        fact=window_fact(agent),
    )
    parts: list[Any] = [panel]

    msgs = session.messages
    by_role: dict[str, list[int]] = {}
    for m in session.model_messages():
        n_count = by_role.setdefault(m.get("role", "?"), [0, 0])
        n_count[0] += 1
        n_count[1] += estimate_tokens([m])
    sub = [[f"{role} × {by_role[role][0]}", fmt_n(by_role[role][1])]
           for role in ("user", "assistant", "tool", "system") if by_role.get(role)]
    if sub:
        parts.append(section(c, "對話訊息依角色", data_table(["角色", "tokens"], sub)))

    think_chars = sum(len(m.get("_thinking") or "") for m in msgs)
    notes = []
    if think_chars:
        notes.append(f"思考內容 {fmt_n(think_chars)} 字只存進對話存檔，不會送回模型")
    if agent.scope.usage.compactions:
        notes.append(f"已壓縮 {agent.scope.usage.compactions} 次（/compact 手動壓縮）")
    if notes:
        parts.append(section(c, "不在上下文裡", kv_table([("·", n) for n in notes])))

    p = agent.services.project
    detail: list[list] = []
    for path, text in p.instruction_sizes():
        detail.append([_short(path, agent.scope.workdir), fmt_n(estimate_text(text))])
    if detail:
        parts.append(section(c, f"專案說明檔（{len(p.instructions)} 個，依優先度由低到高）",
                             data_table(["檔案", "tokens"], detail)))
    total_skills = len(p.skills)
    if total_skills:
        skill_rows, hidden_skills = build_context_skill_rows(
            p.skills.values(),
            show_all=show_all,
            max_per_prefix=int_constant("SKILL_LISTING_MAX_PER_PREFIX"),
        )
        skill_title = (
            f"Skill（{total_skills} 個，只送名稱與說明；尚有 {hidden_skills} 個已摺疊，輸入 /context --all 展開）"
            if hidden_skills > 0
            else f"Skill（{total_skills} 個，只送名稱與說明）"
        )
        parts.append(section(c, skill_title, data_table(["名稱", "說明"], skill_rows, align="left")))
    if p.memory_stores:
        counts = (p.memory_counts_by_scope() if hasattr(p, "memory_counts_by_scope")
                  else {store.scope: len(store.headers()) for store in p.memory_stores})
        mem_rows = [[store.scope, store.source, f"{counts.get(store.scope, 0)} 個主題", _short(store.root, agent.scope.workdir)]
                    for store in p.memory_stores]
        parts.append(section(c, "記憶", data_table(["層", "來源", "主題數", "資料夾"], mem_rows, align="left")))
    hints = legacy_memory_hints(agent.scope.workdir)
    if hints:
        _print_all(app, parts)       # 搬移指令要整行複製：用 soft_wrap 印，不讓 rich 在中間插換行
        parts = []
        for hint in hints:
            c.print(Text(f"· {hint}", style="yellow"), soft_wrap=True)
    parts.append(section(c, "Hook", kv_table([("已載入", f"{agent.services.hooks.count()} 個（/hooks 查看）")])))

    _print_all(app, parts)


_MEMORY_USAGE = "用法：/memory [list | status | show <檔案或名稱> [--scope project|user] | delete <檔案或名稱> [--scope project|user] | verify | rehash | consolidate]"
_MEMORY_SCOPE_LABELS = {"project": "專案記憶（project）", "user": "使用者記憶（user）"}


def _parse_memory_scope_args(rest: str) -> tuple[list[str], str | None]:
    words: list[str] = []
    scope: str | None = None
    it = iter(rest.split())
    for tok in it:
        if tok == "--scope":
            scope = next(it, "")
        elif tok.startswith("--scope="):
            scope = tok.split("=", 1)[1]
        else:
            words.append(tok)
    if scope is not None and scope not in ("project", "user"):
        raise ValueError(f"記憶只有 project 與 user 兩個範圍，收到 {scope!r}")
    return words, scope


def _memory_integrity_label(report: Any) -> Text:
    bits: list[str] = []
    if report.modified:
        bits.append(f"外部修改 {len(report.modified)} 個")
    if report.untracked:
        bits.append(f"未追蹤 {len(report.untracked)} 個")
    if report.missing:
        bits.append(f"遺失 {len(report.missing)} 個")
    if not bits:
        return Text("相符", style="green")
    style = "red" if (report.modified or report.missing) else "yellow"
    return Text("、".join(bits), style=style)


def _find_memory_targets(stores: list[Any], target: str, scope: str | None = None) -> list[tuple[Any, str, str]]:
    """在記憶 store 尋找目標，回傳 [(store, rel, name), ...]。比對相對路徑（含/不含 .md）或主題名稱。"""
    from ..context.memory import PathTraversalError, validate_memory_path

    needle = target.strip().replace("\\", "/")
    low = needle.lower()
    low_md = low if low.endswith(".md") else f"{low}.md"
    chosen = [s for s in stores if scope is None or s.scope == scope]
    matches: list[tuple[Any, str, str]] = []
    for store in chosen:
        headers = store.headers()
        hit = next((h for h in headers if h.rel.lower() in (low, low_md)), None)
        if hit is None:
            hit = next((h for h in headers if h.name.lower() == low), None)
        if hit is not None:
            matches.append((store, hit.rel, hit.name))
            continue
        for cand in (needle, f"{needle}.md") if not low.endswith(".md") else (needle,):
            try:
                p = validate_memory_path(cand, store.root)
            except PathTraversalError:
                continue
            if p.is_file():
                rel = p.relative_to(store.root.resolve()).as_posix() if p.is_relative_to(store.root.resolve()) else cand
                matches.append((store, rel, p.stem))
                break
    return matches


def _memory_status_rows(app: App) -> list[tuple[str, str]]:
    agent = app.agent
    recall = agent.config.effective_memory_recall()
    st = agent.services.memory_extractor.status(
        agent.services.model_pool,
        enabled=agent.config.memory_extraction,
        read_only=agent.config.memory_read_only,
    )
    if st.read_only:
        ext_label = "停用（唯讀模式：未信任工作區或 -p 預設）"
    elif not st.enabled:
        ext_label = "停用（memory_extraction=false）"
    elif st.route and st.node_name:
        ext_label = f"啟用（路由 {st.route} → 節點 {st.node_name}）"
    else:
        ext_label = "待機（未綁定 classifier 或 compact 路由；不自動搶佔 lead）"
    rows: list[tuple[str, str]] = [
        ("召回模式", recall),
        ("寫入權限", "唯讀" if st.read_only else "專案自動寫入／使用者需確認（子代理一律唯讀）"),
        ("背景萃取", ext_label),
        ("外部汙染防護", "開啟（跳過含 WebFetch / Browser / MCP 的片段）" if st.skip_external_taint else "關閉"),
        ("萃取水位線", f"第 {st.watermark} 則訊息（每 {st.turn_batch_turns} 輪批次觸發）"),
    ]
    if st.last_boundary:
        outcome = st.last_skipped_reason or "已執行"
        rows.append(("最近一次萃取", f"{st.last_boundary}：{outcome}"))
    return rows


@command("/memory", "[list|status|show|delete|verify|rehash|consolidate]",
         "檢視與管理專案／使用者記憶（含狀態診斷、SHA-256 完整性驗證、重建雜湊與專案記憶整併）", "info")
async def cmd_memory(app: App, args: str) -> Result | None:
    from ..context.memory import (PathTraversalError, delete_memory, file_sha256, rehash_store,
                                  validate_memory_path, verify_memory_hashes)

    c = app.console
    p = app.agent.services.project
    stores = list(p.memory_stores) if p is not None else []
    if not stores:
        c.print("記憶功能目前未啟用（auto_memory=false）。")
        return Result()

    raw = args.strip()
    sub, _, rest = raw.partition(" ")
    sub_l = sub.lower() if sub else "list"

    if sub_l == "status":
        c.print(section(c, "記憶運作狀態", kv_table(_memory_status_rows(app))))
        return Result()

    if sub_l == "consolidate":
        from ..context.memory_extract import consolidate_project_store, resolve_extraction_route

        if app.agent.config.memory_read_only:
            c.print(Text("目前模式對記憶為唯讀，無法執行整併。", style="yellow"))
            return Result(error=True)
        proj_store = next((s for s in stores if s.scope == "project"), None)
        if proj_store is None:
            c.print(Text("找不到專案記憶資料夾。", style="red"))
            return Result(error=True)
        role, node, model = resolve_extraction_route(app.agent.services.model_pool)
        if model is None:
            c.print(Text("尚未綁定 classifier 或 compact 路由，無法執行專案記憶整併（請先用 /model route 設定）。",
                         style="yellow"), soft_wrap=True)
            return Result(error=True)
        c.print(Text(f"正在使用 {role} 路由（{node}）整併專案記憶…", style="dim"), soft_wrap=True)
        res = await consolidate_project_store(proj_store, model)
        if res.skipped_reason:
            c.print(Text(f"未執行整併：{res.skipped_reason}", style="yellow"))
            return Result()
        if hasattr(p, "rescan_memories"):
            p.rescan_memories()
        summary = f"整併完成：更新 {len(res.updated)} 個、刪除 {len(res.deleted)} 個"
        if res.skipped_conflicts:
            summary += f"、衝突略過 {len(res.skipped_conflicts)} 個"
        if res.skipped_unsafe:
            summary += f"、安全攔截 {len(res.skipped_unsafe)} 個"
        c.print(Text(summary, style="green"), soft_wrap=True)
        return Result()

    if sub_l == "list":
        parts = [section(c, "記憶運作狀態", kv_table(_memory_status_rows(app)))]
        for store in stores:
            label = _MEMORY_SCOPE_LABELS.get(store.scope, store.scope)
            headers = store.headers()
            report = verify_memory_hashes(store)
            mod_set = {x.lower() for x in report.modified}
            untracked_set = {x.lower() for x in report.untracked}
            badge = _memory_integrity_label(report)
            sub_text = f"資料夾 {_short(store.root, app.agent.scope.workdir)} · SHA-256：{badge.plain}"
            if not headers:
                body: Any = Text(f"（尚無記憶主題）  SHA-256：{badge.plain}", style="dim")
            else:
                rows = []
                for h in headers:
                    if h.rel.lower() in mod_set:
                        st = Text("外部修改", style="red")
                    elif h.rel.lower() in untracked_set:
                        st = Text("未追蹤", style="yellow")
                    else:
                        st = Text("相符", style="green")
                    title = f"{h.name} ({h.rel})" if h.name != h.rel else h.rel
                    rows.append([h.scope, title, h.type or "—", h.description or "—", st])
                body = data_table(["範圍", "名稱 / 檔案", "類型", "說明", "SHA-256"], rows, align="left",
                                  wrap_columns=(1, 3))
            parts.append(section(c, f"{label}（{len(headers)} 個主題）", body, subtitle=sub_text))
        _print_all(app, parts)
        c.print(Text(_MEMORY_USAGE, style="dim"))
        return Result()

    if sub_l == "verify":
        any_issue = False
        for store in stores:
            label = _MEMORY_SCOPE_LABELS.get(store.scope, store.scope)
            report = verify_memory_hashes(store)
            where = _short(store.root, app.agent.scope.workdir)
            if not report.modified and not report.untracked and not report.missing:
                c.print(Text(f"{label}（{where}）：全部相符", style="green"), soft_wrap=True)
                continue
            any_issue = True
            rows: list[tuple[str, str | Text]] = []
            if report.modified:
                rows.append(("外部修改 (modified)", Text(", ".join(report.modified), style="red")))
            if report.untracked:
                rows.append(("未追蹤 (untracked)", Text(", ".join(report.untracked), style="yellow")))
            if report.missing:
                rows.append(("遺失 (missing)", Text(", ".join(report.missing), style="red")))
            c.print(section(c, f"{label}（{where}）", kv_table(rows)))
        if any_issue:
            c.print(Text("提示：確認手動編輯無誤後，可執行 /memory rehash 更新 .hashes.json。", style="dim"))
        return Result()

    if sub_l == "rehash":
        if bool(getattr(app.agent.config, "memory_read_only", False)):
            c.print(Text("目前模式對記憶為唯讀（未信任工作區或 -p 預設），無法執行 /memory rehash。", style="yellow"))
            return Result(error=True)
        for store in stores:
            label = _MEMORY_SCOPE_LABELS.get(store.scope, store.scope)
            where = _short(store.root, app.agent.scope.workdir)
            hashed = rehash_store(store)
            c.print(Text(f"{label}（{where}）：已更新 .hashes.json（共 {len(hashed)} 個主題檔）", style="green"),
                    soft_wrap=True)
        return Result()

    if sub_l in ("show", "delete"):
        if sub_l == "delete" and bool(getattr(app.agent.config, "memory_read_only", False)):
            c.print(Text("目前模式對記憶為唯讀（未信任工作區或 -p 預設），無法執行 /memory delete。", style="yellow"))
            return Result(error=True)
        try:
            words, scope = _parse_memory_scope_args(rest)
        except ValueError as e:
            c.print(Text(str(e), style="red"))
            return Result(error=True)
        if not words:
            c.print(Text(_MEMORY_USAGE, style="yellow"))
            return Result(error=True)
        target = " ".join(words)
        matches = _find_memory_targets(stores, target, scope=scope)
        if not matches:
            c.print(Text(f"找不到記憶主題 {target!r}（用 /memory list 查看現有主題）", style="red"))
            return Result(error=True)
        if sub_l == "delete" and len(matches) > 1 and scope is None:
            scopes_found = "、".join(m[0].scope for m in matches)
            c.print(Text(f"在多個範圍（{scopes_found}）都找到 {target!r}；請加上 --scope project 或 --scope user 指定要刪除哪一份。",
                         style="yellow"), soft_wrap=True)
            return Result(error=True)
        store, rel, name = matches[0]
        if sub_l == "show":
            body = store.read(rel)
            if body is None:
                c.print(Text(f"無法讀取記憶檔案：{rel}", style="red"))
                return Result(error=True)
            try:
                digest = file_sha256(validate_memory_path(rel, store.root))
            except (PathTraversalError, OSError):
                digest = "(無法計算)"
            meta = kv_table([
                ("範圍", store.scope),
                ("檔案", rel),
                ("名稱", name),
                ("SHA-256", digest),
            ])
            c.print(section(c, f"記憶：{name}", Group(meta, Text(""), Text(body.strip()))))
            return Result()
        try:
            delete_memory(store, rel)
        except (FileNotFoundError, ValueError, PathTraversalError, IsADirectoryError, OSError) as e:
            c.print(Text(f"刪除失敗：{e}", style="red"), soft_wrap=True)
            return Result(error=True)
        if hasattr(p, "rescan_memories"):
            p.rescan_memories()
        c.print(Text(f"已刪除 {store.scope} 記憶：{rel}（已同步 MEMORY.md 與 .hashes.json）", style="green"),
                soft_wrap=True)
        return Result()

    c.print(Text(f"未知子指令 {sub!r}。{_MEMORY_USAGE}", style="yellow"))
    return Result(error=True)


_SOURCE_LABELS = {
    "project": "專案端",
    "personal": "個人端",
    "agents_project": "專案 (.agents)",
    "agents_personal": "個人 (.agents)",
    "claude_project": "專案 (.claude)",
    "claude_personal": "個人 (.claude)",
    "gemini_project": "專案 (.gemini)",
    "gemini_personal": "個人 (.gemini)",
    "extra": "skillPaths",
    "plugin": "外掛套件",
    "bundled": "內建",
}


SKILL_PATH_UNKNOWN = "（未設定）"
SKILL_PATH_MISSING = "（找不到 skill 路徑）"


def _skill_path(path, project) -> str:
    """Skill 路徑的顯示文字：在專案裡就給相對路徑，在家目錄裡就用 ~ 開頭；路徑不明時回 SKILL_PATH_UNKNOWN，絕不丟例外。"""
    from ..context.project import safe_resolve, user_home

    if path is None or not str(path).strip():
        return SKILL_PATH_UNKNOWN
    target = safe_resolve(path)
    if target is None:
        return str(path)
    home = getattr(project, "home", None)
    for root, prefix in ((getattr(project, "workdir", None), ""), (home if home is not None else user_home(), "~")):
        base = safe_resolve(root)
        if base is None:
            continue
        try:
            return str(Path(prefix) / target.relative_to(base))
        except (ValueError, TypeError, OSError):
            continue
    return str(path)


def _skill_status(sk, tool_names: list[str]) -> Text:
    from ..context.project import skill_unmet

    unmet = skill_unmet(sk, tool_names=tool_names)
    return Text("不可用：" + "；".join(unmet), style="yellow") if unmet else Text("可用", style="green")


def _skill_detail(app: App, sk, use) -> Result:
    c, p = app.console, app.agent.services.project
    has_path = sk.path is not None and bool(str(sk.path).strip())
    rows = [("來源", _SOURCE_LABELS.get(sk.source, sk.source)),
            ("路徑", _skill_path(sk.path, p) if has_path else SKILL_PATH_MISSING),
            ("說明", sk.description),
            ("平台", ", ".join(sk.platforms) or "不限"), ("需要的工具", ", ".join(sk.requires_tools) or "無"),
            ("載入次數", str(use.count if use else 0))]
    if not has_path:
        body = [SKILL_PATH_MISSING]
    else:
        try:
            body = sk.body().strip().splitlines()
        except OSError as e:
            body = [f"（無法讀取：{e}）"]
    preview = Text("\n".join(body[:SKILL_PREVIEW_LINES]), style="dim")
    if len(body) > SKILL_PREVIEW_LINES:
        preview.append(f"\n… 還有 {len(body) - SKILL_PREVIEW_LINES} 行", style="dim italic")
    status = _skill_status(sk, app.agent.scope.tools.names())
    c.print(section(c, f"Skill：{sk.name}", Group(kv_table(rows), Text(""), status, Text(""), preview),
                    subtitle=f"/{sk.name} [文字] 直接載入"))
    return Result()


SKILL_PREVIEW_LINES = 12


SKILLS_USAGE = ("用法：/skills add <git 網址|owner/repo|本機資料夾> [名稱…] [--scope user|project] [--force]　"
                "/skills remove <名稱> [--scope user|project]")


def _skills_target(app: App, rest: str) -> tuple[list[str], Path, bool]:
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
    user_dir, project_dir = skill_dirs(app.agent.scope.workdir, app.agent.services.project.home)
    return words, user_dir if scope == "user" else project_dir, force


async def _skills_add(app: App, rest: str) -> Result:
    from ..context.skill_install import SkillInstallError, install_skills

    c = app.console
    try:
        words, dest, force = _skills_target(app, rest)
        if not words:
            raise ValueError(SKILLS_USAGE)
        c.print(Text(f"從 {words[0]} 非同步安裝 Skill 到 {dest} …", style="dim"), soft_wrap=True)
        report = await asyncio.to_thread(install_skills, words[0], dest, only=words[1:], force=force)
    except asyncio.CancelledError:
        c.print(Text("已取消安裝 Skill。", style="yellow"))
        return Result(error=True)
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
    from ..context.project import safe_resolve
    from ..context.skill_install import SkillInstallError, remove_skill

    c = app.console
    try:
        words, dest, _ = _skills_target(app, rest)
        if len(words) != 1:
            raise ValueError(SKILLS_USAGE)
        sk = app.agent.services.project.find_skill(words[0])
        folder = words[0]
        if sk is not None and sk.path is not None and str(sk.path).strip():
            skill_root, dest_root = safe_resolve(Path(sk.path).parent.parent), safe_resolve(dest)
            if skill_root is not None and skill_root == dest_root:
                folder = Path(sk.path).parent.name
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
async def cmd_skills(app: App, args: str) -> Result | None:
    refresh_project(app)
    c, p = app.console, app.agent.services.project
    verb, _, rest = args.strip().partition(" ")
    if verb == "add" and p is not None:
        return await _skills_add(app, rest)
    if verb == "remove" and p is not None:
        return _skills_remove(app, rest)
    if p is None or not p.skills:
        c.print("沒有任何 Skill（可放在 .penna、.agents、.claude 或 .gemini 底下的 skills/<名稱>/SKILL.md"
                "（個人端 ~/<目錄>/skills 或專案端 <專案>/<目錄>/skills），或用 penna skills add <git 網址> 安裝）")
        return Result(error=bool(args.strip()))
    totals = {src: p.skill_usage(src) for src in _SOURCE_LABELS}
    name = args.strip().lstrip("/")
    if name:
        sk = p.find_skill(name)
        if sk is None:
            c.print(Text(f"找不到 Skill {name}；可用：{', '.join(sorted(p.skills))}", style="red"), soft_wrap=True)
            return Result(error=True)
        return _skill_detail(app, sk, totals.get(sk.source, {}).get(sk.name))
    tool_names = app.agent.scope.tools.names()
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
    _print_all(app, parts)


PLUGINS_USAGE = "用法：/plugin(s) [list | add|install <來源> [--scope user|project] [--force] | remove <前綴> | enable|disable <前綴> | trust|untrust <前綴> | marketplace <add|list|remove|update>]"
_PLUGIN_SOURCE_LABELS = {
    "penna_plugins": "penna",
    "plugin_paths": "path",
    "claude_installed": "claude",
}


def _parse_plugin_tokens(rest: str) -> tuple[list[str], bool]:
    import shlex

    tokens = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t
              for t in shlex.split(rest, posix=False)]
    force = "--force" in tokens
    words = [t for t in tokens if t != "--force"]
    return words, force


def _reload_plugins_live(app: App) -> Any:
    """強制重新讀取使用者設定、ProjectContext、AgentDefs、Hooks、MCP 與斜線補全，回傳最新 PluginDiscoveryResult。"""
    from ..context.plugins import PluginDiscoveryResult, approved_plugin_hooks, approved_plugin_mcp, discover_plugins

    project = app.agent.services.project
    home = getattr(project, "home", None) if project is not None else None
    workdir = getattr(project, "workdir", None) or app.agent.scope.workdir
    restricted = bool(getattr(app.cfg, "restrict_project", False))
    settings = load_settings(workdir, home=home, restrict_project=restricted)
    if project is not None:
        fresh = project.reloaded(
            skill_paths=settings.skill_paths if not settings.unreadable else None,
            plugin_paths=settings.plugin_paths,
            disabled_plugins=settings.disabled_plugins,
            approved_plugin_exec=settings.approved_plugin_exec,
        )
        app.agent.use_project(fresh)
        _reload_agent_defs(app, fresh)
        sync_slash_commands(app, fresh)
        if fresh.plugin_discovery is not None:
            merged_hooks = [*settings.hooks, *approved_plugin_hooks(fresh.plugin_discovery)]
            hooks_mgr = getattr(app.agent.services, "hooks", None)
            if hooks_mgr is not None:
                if hasattr(hooks_mgr, "specs") and isinstance(hooks_mgr.specs, list):
                    hooks_mgr.specs.clear()
                if hasattr(hooks_mgr, "errors") and isinstance(hooks_mgr.errors, list):
                    hooks_mgr.errors.clear()
                hooks_mgr.load_settings(merged_hooks)
            mcp_mgr = getattr(app.agent.services, "mcp", None)
            if mcp_mgr is not None:
                mcp_configs = dict(settings.mcp_servers)
                for mname, mcfg in approved_plugin_mcp(fresh.plugin_discovery).items():
                    if mname not in mcp_configs:
                        mcp_configs[mname] = mcfg
                removed_servers = [name for name in list(mcp_mgr.clients) if name not in mcp_configs]
                tools_reg = getattr(getattr(app.agent, "scope", None), "tools", None)
                for name in removed_servers:
                    client = mcp_mgr.clients.pop(name, None)
                    mcp_mgr.statuses.pop(name, None)
                    if tools_reg is not None and hasattr(tools_reg, "tools"):
                        prefix = f"mcp__{name}__"
                        for tname in [k for k in tools_reg.tools if k.startswith(prefix)]:
                            tools_reg.tools.pop(tname, None)
                    if client is not None:
                        try:
                            loop = asyncio.get_running_loop()
                            loop.create_task(client.close())
                        except RuntimeError:
                            proc = getattr(client, "_proc", None)
                            if proc is not None and proc.returncode is None:
                                try:
                                    proc.kill()
                                except OSError:
                                    pass
                mcp_mgr.configs = mcp_configs
        return fresh.plugin_discovery or PluginDiscoveryResult()
    return discover_plugins(
        home=home,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        workdir=workdir,
        trusted=not restricted,
        approved_plugin_exec=settings.approved_plugin_exec,
    )


def _print_plugins_summary(console: Console, discovery: Any) -> None:
    packs = getattr(discovery, "packs", ())
    notices = getattr(discovery, "notices", ())
    if not packs:
        console.print(
            "尚未載入任何 Plugin Pack（可放在 ~/.penna/plugins/、使用者 settings.json 的 pluginPaths，"
            "或用 penna plugin|plugins add <git 網址|本機資料夾> 安裝）"
        )
    else:
        enabled_n = sum(1 for p in packs if p.enabled)
        rows = []
        for p in packs:
            status = Text("啟用", style="green") if p.enabled else Text("停用", style="dim")
            src = _PLUGIN_SOURCE_LABELS.get(p.source, p.source)
            codes = sorted({n.code for n in p.notices if n.code})
            rows.append([
                p.prefix,
                status,
                src,
                str(len(p.skills)),
                str(len(p.agents)),
                ", ".join(codes) if codes else "—",
            ])
        console.print(section(
            console,
            f"Plugin Packs（{len(packs)} 套，{enabled_n} 啟用）",
            data_table(["前綴", "狀態", "來源", "Skills", "Agents", "通知"], rows, align="left", wrap_columns=(5,)),
            subtitle=PLUGINS_USAGE,
        ))
    for n in notices:
        if n.code in ("skipped:hooks", "skipped:mcpServers", "skipped:scope", "collision") or n.code.startswith("security:") or n.severity == "error":
            style = "red" if n.severity == "error" else ("yellow" if n.severity == "warning" else "dim")
            console.print(Text(f"· [{n.code}] {n.message}", style=style), soft_wrap=True)


def _plugins_add_core(
    console: Console,
    rest: str,
    *,
    home: Path | None = None,
    workdir: Path | None = None,
) -> tuple[Any | None, bool]:
    from ..context.plugins import PluginInstallError, default_plugins_dir, install_plugin_pack

    try:
        words, force, scope = _parse_plugin_install_args(rest)
        if len(words) != 1:
            console.print(Text(PLUGINS_USAGE, style="yellow"))
            return None, True
        dest = (Path(workdir) / ".penna" / "plugins") if (scope == "project" and workdir is not None) else default_plugins_dir(home)
        pack = install_plugin_pack(words[0], dest, force=force, home=home)
    except (ValueError, PluginInstallError, OSError) as e:
        console.print(Text(str(e), style="red"), soft_wrap=True)
        return None, True
    console.print(
        Text(
            f"已安裝 Plugin Pack {pack.prefix} → {pack.root}（{len(pack.skills)} 個 skill、{len(pack.agents)} 個 agent）",
            style="green",
        ),
        soft_wrap=True,
    )
    for n in pack.notices:
        if n.code in ("skipped:hooks", "skipped:mcpServers") or n.code.startswith("security:") or n.severity == "error":
            style = "red" if n.severity == "error" else "yellow"
            console.print(Text(f"· [{n.code}] {n.message}", style=style), soft_wrap=True)
    return pack, False


def _plugins_remove_core(
    console: Console,
    rest: str,
    *,
    home: Path | None = None,
    workdir: Path | None = None,
) -> tuple[str | None, bool]:
    from ..context.plugins import PluginInstallError, default_plugins_dir, remove_plugin_pack

    try:
        words, _, scope = _parse_plugin_install_args(rest)
        if len(words) != 1:
            console.print(Text(PLUGINS_USAGE, style="yellow"))
            return None, True
        user_dir = default_plugins_dir(home)
        project_dir = (Path(workdir) / ".penna" / "plugins") if workdir is not None else None
        if scope == "project" and project_dir is not None:
            dest = project_dir
            removed = remove_plugin_pack(words[0], dest, home=home)
        else:
            dest = user_dir
            removed = remove_plugin_pack(words[0], dest, home=home)
            if not removed and project_dir is not None:
                if remove_plugin_pack(words[0], project_dir, home=home):
                    dest = project_dir
                    removed = True
    except (ValueError, PluginInstallError, OSError) as e:
        console.print(Text(str(e), style="red"), soft_wrap=True)
        return None, True
    if not removed:
        console.print(Text(f"{dest} 裡沒有本機安裝的 Plugin Pack {words[0]!r}", style="yellow"), soft_wrap=True)
        return None, True
    console.print(Text(f"已移除 Plugin Pack {words[0]}（{dest}）", style="green"), soft_wrap=True)
    return words[0], False


def run_plugin_subcommand(
    sub: str,
    rest: str,
    console: Console,
    *,
    home: Path | None = None,
    workdir: Path | None = None,
    trusted: bool = False,
) -> int:
    """Headless CLI entrypoint for `penna plugin [list|add|remove|disable|enable|trust|untrust|marketplace]`."""
    from ..context.plugins import (
        PluginInstallError,
        add_marketplace,
        discover_plugins,
        list_marketplaces,
        remove_marketplace,
        set_plugin_enabled,
        set_plugin_exec_approved,
        valid_plugin_prefix,
    )

    sub_l = (sub or "").strip().lower()
    wd = workdir if workdir is not None else Path.cwd()
    if sub_l in ("", "list"):
        settings = load_settings(wd, home=home, restrict_project=not trusted)
        discovery = discover_plugins(
            home=home,
            plugin_paths=settings.plugin_paths,
            disabled_plugins=settings.disabled_plugins,
            workdir=wd,
            trusted=trusted,
            approved_plugin_exec=settings.approved_plugin_exec,
        )
        _print_plugins_summary(console, discovery)
        return 0
    if sub_l in ("add", "install"):
        _, err = _plugins_add_core(console, rest, home=home, workdir=wd)
        return 1 if err else 0
    if sub_l in ("remove", "rm", "uninstall"):
        _, err = _plugins_remove_core(console, rest, home=home, workdir=wd)
        return 1 if err else 0
    if sub_l in ("enable", "disable"):
        prefix = rest.strip()
        if not prefix:
            console.print(Text(f"用法：penna plugin {sub_l} <前綴>", style="yellow"))
            return 1
        if not valid_plugin_prefix(prefix):
            console.print(Text(f"無效的 Plugin Pack 前綴：{prefix!r}", style="red"), soft_wrap=True)
            return 1
        try:
            set_plugin_enabled(prefix, sub_l == "enable", home=home)
        except (ValueError, OSError) as exc:
            console.print(Text(str(exc), style="red"), soft_wrap=True)
            return 1
        console.print(Text(f"已{'啟用' if sub_l == 'enable' else '停用'} Plugin Pack {prefix}。", style="green"))
        return 0
    if sub_l in ("trust", "untrust"):
        prefix = rest.strip()
        if not prefix:
            console.print(Text(f"用法：penna plugin {sub_l} <前綴>", style="yellow"))
            return 1
        if not valid_plugin_prefix(prefix):
            console.print(Text(f"無效的 Plugin Pack 前綴：{prefix!r}", style="red"), soft_wrap=True)
            return 1
        try:
            set_plugin_exec_approved(prefix, sub_l == "trust", home=home)
        except (ValueError, OSError) as exc:
            console.print(Text(str(exc), style="red"), soft_wrap=True)
            return 1
        verb = "授權啟用" if sub_l == "trust" else "撤銷授權"
        console.print(Text(f"已{verb} Plugin Pack {prefix} 的 bundled hooks/MCP。", style="green"))
        return 0
    if sub_l in ("marketplace", "mkt"):
        msub, _, mrest = rest.strip().partition(" ")
        msub_l = msub.lower()
        if msub_l in ("", "list"):
            mkts = list_marketplaces(home)
            if not mkts:
                console.print("尚未加入任何 Marketplace")
            else:
                for m in mkts:
                    detail = f"錯誤：{m.error}" if m.error else f"{len(m.entries)} 套外掛（{m.source or m.root}）"
                    console.print(f"· {m.name}：{detail}")
            return 0
        if msub_l == "add":
            words, force = _parse_plugin_tokens(mrest)
            if len(words) != 1:
                console.print(Text("用法：penna plugin marketplace add <來源> [--force]", style="yellow"))
                return 1
            try:
                mkt = add_marketplace(words[0], home=home, force=force)
            except (PluginInstallError, ValueError, OSError) as exc:
                console.print(Text(str(exc), style="red"), soft_wrap=True)
                return 1
            console.print(Text(f"已加入 Marketplace {mkt.name}（收錄 {len(mkt.entries)} 套外掛）", style="green"))
            return 0
        if msub_l in ("remove", "rm"):
            target = mrest.strip()
            try:
                removed = bool(target) and remove_marketplace(target, home=home)
            except (PluginInstallError, ValueError, OSError) as exc:
                console.print(Text(str(exc), style="red"), soft_wrap=True)
                return 1
            if not removed:
                console.print(Text(f"找不到 Marketplace {target!r}", style="yellow"))
                return 1
            console.print(Text(f"已移除 Marketplace {target}", style="green"))
            return 0
        console.print(Text(f"未知 marketplace 子指令 {msub!r}（支援 list/add/remove）", style="yellow"))
        return 1
    if sub_l in ("-h", "--help", "help"):
        console.print(
            "用法：penna plugin|plugins [list | add|install <來源> [--scope user|project] [--force] | "
            "remove|rm|uninstall <前綴> | enable <前綴> | disable <前綴> | trust <前綴> | untrust <前綴> | "
            "marketplace <list|add|remove>]"
        )
        return 0
    console.print(
        Text(
            f"未知子指令 {sub!r}。用法：penna plugin|plugins [list | add|install <來源> [--force] | "
            "remove <前綴> | enable/disable/trust/untrust | marketplace]",
            style="yellow",
        )
    )
    return 1


def _parse_plugin_install_args(rest: str) -> tuple[list[str], bool, str]:
    tokens = [
        t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t
        for t in shlex.split(rest, posix=False)
    ]
    force = False
    scope = "user"
    words: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--force":
            force = True
        elif tok == "--scope":
            if i + 1 >= len(tokens):
                raise ValueError("--scope 需要指定 user 或 project")
            scope = tokens[i + 1].strip().lower()
            i += 1
        elif tok.startswith("--scope="):
            scope = tok.split("=", 1)[1].strip().lower()
        else:
            words.append(tok)
        i += 1
    if scope not in ("user", "project"):
        raise ValueError(f"無效的 scope {scope!r}（僅支援 user 或 project）")
    return words, force, scope


async def _plugins_add_async(
    console: Console,
    rest: str,
    *,
    home: Path | None = None,
    workdir: Path | None = None,
) -> tuple[Any | None, bool]:
    from ..context.plugins import PluginInstallError, async_install_plugin_pack, default_plugins_dir

    try:
        words, force, scope = _parse_plugin_install_args(rest)
        if len(words) != 1:
            console.print(Text(PLUGINS_USAGE, style="yellow"))
            return None, True
        dest = (Path(workdir) / ".penna" / "plugins") if (scope == "project" and workdir is not None) else default_plugins_dir(home)
        console.print(Text(f"正在非同步安裝 Plugin Pack {words[0]} → {dest}（按 Esc 可取消）…", style="dim"), soft_wrap=True)
        pack = await async_install_plugin_pack(words[0], dest, force=force, home=home)
    except asyncio.CancelledError:
        console.print(Text("已取消安裝 Plugin Pack。", style="yellow"))
        return None, True
    except (ValueError, PluginInstallError, OSError) as e:
        console.print(Text(str(e), style="red"), soft_wrap=True)
        return None, True
    console.print(
        Text(
            f"已安裝 Plugin Pack {pack.prefix} → {pack.root}（{len(pack.skills)} 個 skill、{len(pack.agents)} 個 agent）",
            style="green",
        ),
        soft_wrap=True,
    )
    for n in pack.notices:
        if n.code in ("skipped:hooks", "skipped:mcpServers") or n.code.startswith("security:") or n.severity == "error":
            style = "red" if n.severity == "error" else "yellow"
            console.print(Text(f"· [{n.code}] {n.message}", style=style), soft_wrap=True)
    return pack, False


@command("/plugins", "[list|add|install|remove|…]",
         "管理 Plugin Packs 與 Marketplace（別名 /plugin）", "config", aliases=("/plugin",))
async def cmd_plugins(app: App, args: str) -> Result:
    from ..context.plugins import (
        PluginInstallError,
        PluginPack,
        async_add_marketplace,
        async_refresh_marketplaces,
        default_plugins_dir,
        install_plugin_pack,
        list_marketplaces,
        remove_marketplace,
        remove_plugin_pack,
        valid_plugin_prefix,
    )
    from ..context.settings import set_plugin_disabled, set_plugin_exec_approved

    raw = args.strip()
    sub, _, rest = raw.partition(" ")
    sub_l = sub.lower()
    project = app.agent.services.project
    home = getattr(project, "home", None) if project is not None else None
    workdir = getattr(project, "workdir", None) or app.agent.scope.workdir

    if not raw:
        opener = getattr(app.input_layer, "open_panel", None) or getattr(_active_screen(app), "open_panel", None)
        if opener is not None and (_can_prompt(app) or getattr(app, "screen", None) is not None):
            from .plugins_panel import PluginsPanel

            def _on_toggle(pack: PluginPack | str, enabled: bool) -> tuple[bool, str]:
                prefix = pack.prefix if isinstance(pack, PluginPack) else str(pack)
                set_plugin_disabled(prefix, not enabled, home=home)
                _reload_plugins_live(app)
                verb = "啟用" if enabled else "停用"
                return True, f"已{verb} Plugin Pack {prefix}"

            def _on_remove(pack: PluginPack | str) -> tuple[bool, str]:
                prefix = pack.prefix if isinstance(pack, PluginPack) else str(pack)
                target_dir = (
                    (Path(workdir) / ".penna" / "plugins")
                    if isinstance(pack, PluginPack) and pack.scope == "project"
                    else default_plugins_dir(home)
                )
                removed = remove_plugin_pack(prefix, target_dir)
                if not removed:
                    return False, f"找不到本機 Plugin Pack {prefix}"
                _reload_plugins_live(app)
                return True, f"已移除 Plugin Pack {prefix}"

            def _on_trust(pack: PluginPack | str, approved: bool) -> tuple[bool, str]:
                prefix = pack.prefix if isinstance(pack, PluginPack) else str(pack)
                set_plugin_exec_approved(prefix, approved, home=home)
                _reload_plugins_live(app)
                verb = "授權啟用" if approved else "撤銷授權"
                return True, f"已{verb} {prefix} 的 hooks/MCP"

            pending_install: list[str] = []

            def _on_install(spec: str) -> tuple[bool, str]:
                pending_install.append(spec)
                panel.closed = True
                return True, f"已排入非同步安裝：{spec}"

            panel = PluginsPanel(
                fetch_discovery=lambda: _reload_plugins_live(app),
                on_toggle=_on_toggle,
                on_remove=_on_remove,
                on_trust=_on_trust,
                on_install=_on_install,
                fetch_marketplaces=lambda: list_marketplaces(home),
            )
            if await opener(panel):
                if pending_install:
                    _, err = await _plugins_add_async(
                        app.console,
                        f"{pending_install[0]} --force",
                        home=home,
                        workdir=workdir,
                    )
                    if not err:
                        _reload_plugins_live(app)
                    return Result(error=err)
                return Result()
        discovery = _reload_plugins_live(app)
        _print_plugins_summary(app.console, discovery)
        return Result()

    if sub_l in ("-h", "--help", "help"):
        app.console.print(Text(PLUGINS_USAGE, style="dim"))
        return Result()

    if sub_l in ("list", "reload"):
        discovery = _reload_plugins_live(app)
        if sub_l == "reload":
            app.console.print(Text(f"已重新載入 Plugin Packs（{len(discovery.packs)} 套）。", style="green"))
        else:
            _print_plugins_summary(app.console, discovery)
        return Result()

    if sub_l in ("add", "install"):
        _, err = await _plugins_add_async(app.console, rest, home=home, workdir=workdir)
        if err:
            return Result(error=True)
        _reload_plugins_live(app)
        return Result()

    if sub_l in ("remove", "rm", "uninstall"):
        _, err = _plugins_remove_core(app.console, rest, home=home, workdir=workdir)
        if err:
            return Result(error=True)
        _reload_plugins_live(app)
        return Result()

    if sub_l in ("enable", "disable"):
        prefix = rest.strip()
        if not prefix:
            app.console.print(Text(f"用法：/plugin {sub_l} <前綴>", style="yellow"))
            return Result(error=True)
        if not valid_plugin_prefix(prefix):
            app.console.print(Text(f"無效的 Plugin Pack 前綴：{prefix!r}", style="red"), soft_wrap=True)
            return Result(error=True)
        try:
            set_plugin_disabled(prefix, sub_l == "disable", home=home)
        except (ValueError, OSError) as exc:
            app.console.print(Text(str(exc), style="red"), soft_wrap=True)
            return Result(error=True)
        _reload_plugins_live(app)
        verb = "啟用" if sub_l == "enable" else "停用"
        app.console.print(Text(f"已{verb} Plugin Pack {prefix}。", style="green"))
        return Result()

    if sub_l in ("trust", "untrust"):
        prefix = rest.strip()
        if not prefix:
            app.console.print(Text("用法：/plugins trust <前綴> 或 /plugins untrust <前綴>", style="yellow"))
            return Result(error=True)
        if not valid_plugin_prefix(prefix):
            app.console.print(Text(f"無效的 Plugin Pack 前綴：{prefix!r}", style="red"), soft_wrap=True)
            return Result(error=True)
        approved = sub_l == "trust"
        try:
            set_plugin_exec_approved(prefix, approved, home=home)
        except (ValueError, OSError) as exc:
            app.console.print(Text(str(exc), style="red"), soft_wrap=True)
            return Result(error=True)
        _reload_plugins_live(app)
        verb = "授權啟用" if approved else "撤銷授權"
        app.console.print(Text(f"已{verb} Plugin Pack {prefix} 的 bundled hooks/MCP。", style="green"))
        return Result()

    if sub_l in ("marketplace", "mkt"):
        msub, _, mrest = rest.strip().partition(" ")
        msub_l = msub.lower()
        if msub_l in ("", "list"):
            mkts = list_marketplaces(home)
            if not mkts:
                app.console.print("尚未加入任何 Marketplace（可用 /plugins marketplace add <owner/repo|本機路徑> 加入）")
            else:
                for m in mkts:
                    detail = f"錯誤：{m.error}" if m.error else f"{len(m.entries)} 套外掛（{m.source or m.root}）"
                    app.console.print(f"· {m.name}：{detail}")
            return Result()
        if msub_l == "add":
            words, force = _parse_plugin_tokens(mrest)
            if len(words) != 1:
                app.console.print(Text("用法：/plugins marketplace add <owner/repo|git網址|本機路徑> [--force]", style="yellow"))
                return Result(error=True)
            app.console.print(Text(f"正在非同步加入 Marketplace {words[0]} …", style="dim"), soft_wrap=True)
            try:
                mkt = await async_add_marketplace(words[0], home=home, force=force)
            except (PluginInstallError, OSError) as exc:
                app.console.print(Text(str(exc), style="red"), soft_wrap=True)
                return Result(error=True)
            app.console.print(Text(f"已加入 Marketplace {mkt.name}（收錄 {len(mkt.entries)} 套外掛）", style="green"))
            return Result()
        if msub_l in ("remove", "rm"):
            target = mrest.strip()
            try:
                removed = bool(target) and remove_marketplace(target, home=home)
            except (PluginInstallError, ValueError, OSError) as exc:
                app.console.print(Text(str(exc), style="red"), soft_wrap=True)
                return Result(error=True)
            if not removed:
                app.console.print(Text(f"找不到 Marketplace {target!r}", style="yellow"))
                return Result(error=True)
            app.console.print(Text(f"已移除 Marketplace {target}", style="green"))
            return Result()
        if msub_l in ("update", "refresh"):
            app.console.print(Text("正在非同步更新所有 Marketplace 目錄…", style="dim"))
            ok_list, errs = await async_refresh_marketplaces(home=home)
            if ok_list:
                app.console.print(Text(f"已更新 Marketplace：{', '.join(ok_list)}", style="green"))
            for e in errs:
                app.console.print(Text(f"· 更新失敗：{e}", style="red"), soft_wrap=True)
            return Result(error=bool(errs) and not ok_list)
        app.console.print(Text(f"未知 marketplace 子指令 {msub!r}（支援 list/add/remove/update）", style="yellow"))
        return Result(error=True)

    app.console.print(Text(f"未知子指令 {sub!r}。{PLUGINS_USAGE}", style="yellow"))
    return Result(error=True)


@command("/hooks", "", "列出已載入的 hooks", "config")
def cmd_hooks(app: App, args: str) -> Result | None:
    c = app.console
    if not app.agent.services.hooks.specs:
        c.print("沒有設定任何 hook")
    for spec in app.agent.services.hooks.specs:
        m = f"[{spec.matcher}] " if spec.matcher else ""
        c.print(f"  {spec.event:<17} {m}{spec.name}  ({spec.source})", soft_wrap=True)


@command("/agents", "[list|--defs]", "開啟背景活動檢視器（History Inspector）；/agents list 列出具名 agent 定義", "config")
def cmd_agents(app: App, args: str) -> Result | None:
    arg = args.strip().lower()
    c = app.console
    if not arg:
        screen = getattr(getattr(app, "input_layer", None), "screen", None)
        open_viewer = getattr(screen, "open_activity_viewer", None)
        if callable(open_viewer) and open_viewer():
            return Result()
        from ..runtime.agent_registry import MAIN
        from .app import project_shell_rows

        now = time.monotonic()
        reg = getattr(app.agent.services, "agent_registry", None)
        jobs_mgr = getattr(app.agent.services, "jobs", None)
        reg_rows = [r for r in (reg.snapshot(now) if reg is not None else ()) if r.name != MAIN]
        sh_rows = project_shell_rows(jobs_mgr.jobs, now) if jobs_mgr is not None else []
        rows_all = [*reg_rows, *sh_rows]
        if not rows_all:
            c.print(Text("目前沒有背景活動紀錄（用 /agents list 查看具名 agent 定義）", style="dim"))
            return Result()
        table_rows = [
            [r.title or r.name, r.kind, r.status, r.activity or "—"]
            for r in rows_all
        ]
        c.print(section(c, f"背景活動摘要（{len(table_rows)} 項）",
                        data_table(["名稱", "類型", "狀態", "活動"], table_rows, align="left", wrap_columns=(3,)),
                        subtitle="用 /agents list 查看具名 agent 定義"))
        return Result()
    if arg not in ("list", "--defs"):
        c.print(Text("用法：/agents（開啟背景活動檢視）或 /agents list（列出具名 agent 定義）", style="yellow"))
        return Result(error=True)
    refresh_project(app)
    defs = app.agent.services.agent_defs
    if defs is None or not (defs.agents or defs.errors):
        c.print("沒有任何具名 agent（放在 ~/.penna/agents 或 <專案>/.penna/agents 的 <名稱>.md，"
                "frontmatter 要有 description，name 缺省時使用檔名）")
        return Result()
    if defs.agents:
        labels = {"builtin": "內建", "user": "使用者", "project": "專案", "plugin": "外掛套件"}
        rows = [[a.name, labels.get(a.source, a.source), a.description] for a in (defs.agents[n] for n in defs.names())]
        c.print(section(c, f"具名 agent（{len(rows)} 個）",
                        data_table(["名稱", "來源", "說明"], rows, align="left", wrap_columns=(2,)),
                        subtitle="Agent 工具的 subagent_type 參數用名稱呼叫 · 已自動熱重載"))
    for err in defs.errors:
        c.print(Text(f"載入問題：{err}", style="yellow"), soft_wrap=True)
    return Result()


@command("/worktrees", "", "列出任務的 worktree", "config")
def cmd_worktrees(app: App, args: str) -> Result | None:
    c = app.console
    wts = app.agent.services.worktrees.list() if app.agent.services.worktrees else []
    if app.agent.services.worktrees is None:
        c.print("worktree 功能已關閉（AGENT_WORKTREES=false）")
        return Result()
    if not wts:
        c.print("沒有任務 worktree" + ("" if app.agent.services.worktrees.is_git() else "（工作目錄不是 git repo）"))
        return Result()
    rows = [[f"#{w.task_id}", w.branch, str(w.path)] for w in wts]
    c.print(section(c, f"任務 worktree（{len(wts)} 個）",
                    data_table(["任務", "分支", "路徑"], rows, align="left", wrap_columns=(2,))))


@command("/tasks", "", "列出任務清單", "plan")
def cmd_tasks(app: App, args: str) -> Result | None:
    if app.agent.services.tasks is None:
        app.console.print("這個工作階段尚未啟用任務清單。")
        return Result()
    app.console.print(app.agent.services.tasks.render(), soft_wrap=True)


@command("/session", "", "顯示對話存檔位置", "info")
def cmd_session(app: App, args: str) -> Result | None:
    app.console.print(str(app.agent.scope.session.path), soft_wrap=True)


@command("/theme", "[名稱]", "檢視或切換 TUI 配色主題（nebula / sunset / forest / sakura；存到使用者設定）", "config")
async def cmd_theme(app: App, args: str) -> Result | None:
    from .quill import quill
    from .theme import THEMES, current_theme, list_themes, set_theme

    name = args.strip().lower()
    if not name and _can_prompt(app):
        from .input_layer import Choice

        start = current_theme()
        choices = [Choice(th.name, th.name, th.label, value=th.name) for th in list_themes()]

        def preview(choice: Choice) -> None:
            set_theme(choice.resolved_value())          # 上下移動就換顏色；Esc 時換回 start
            refresh_screen(app)

        name = await _ask(app.input_layer.ask_choice, "選擇 TUI 主題：", choices, default=start.name,
                          on_highlight=preview)
        if not name:
            set_theme(start.name)
            refresh_screen(app)
            return Result()
    if not name:
        cur = current_theme()
        app.console.print(Text(f"目前主題：{cur.name}（{cur.label}）", style=f"bold {cur.accent}"))
        for th in list_themes():
            mark = safe(app.console, "● ") if th.name == cur.name else safe(app.console, "○ ")
            row = Text()
            row.append("  " + mark, style=th.accent if th.name == cur.name else "dim")
            row.append(f"{th.name:<8}", style=f"bold {th.accent}" if th.name == cur.name else th.accent)
            for col in th.brand_colors:
                row.append(safe(app.console, "█"), style=col)
            row.append(f"  {th.label}", style="dim")
            app.console.print(row)
        app.console.print(Text("用 /theme <名稱> 切換並存到使用者設定（~/.penna/settings.json）；"
                               "環境變數 PENNA_THEME 優先。", style="dim"))
        return Result()
    if name not in THEMES:
        names = " / ".join(t.name for t in list_themes())
        app.console.print(Text(f"未知主題：{name}。可用主題：{names}", style="yellow"))
        return Result(error=True)
    ch = change_config(app, "theme", name, "user", "/theme")
    if ch.error:
        app.console.print(Text(ch.message, style="red"), soft_wrap=True)
        return Result(error=True)
    th = current_theme()
    app.console.print(quill(app.console.encoding, ascii_style=f"bold {th.accent}"))
    app.console.print(Text(f"已切換 TUI 主題為 {th.name}（{th.label}）", style=f"bold {th.accent}"))
    app.console.print(Text(ch.message, style="dim" if ch.style == "green" else ch.style), soft_wrap=True)
    return Result()


_LIVE_VALUES: dict[str, Callable[[App], Any]] = {
    "model": lambda app: getattr(app.agent.scope.model, "name", "") or config_value(app.cfg, "model"),
    "effort": lambda app: config_value(app.cfg, "effort"),
    "permission_mode": lambda app: app.agent.config.mode,
    "language": lambda app: app.agent.config.language,
    "max_turns": lambda app: app.agent.config.max_turns,
    "theme": lambda app: _current_theme_name(),
}


def _current_theme_name() -> str:
    from .theme import current_theme
    return current_theme().name


def refresh_screen(app: App) -> None:
    """換了主題之類只影響畫面的設定：全螢幕的狀態列、分隔線、提示馬上用新的顏色重畫（行內模式下一次輸出就是新的）。"""
    screen = getattr(app.input_layer, "screen", None)
    if screen is None:
        return
    screen.invalidate_status()
    screen.app.invalidate()
_NEXT_START_KEYS = ("browser", "worktrees", "classifier_model", "provider")
_LEGACY_KEYS = {"ip": "base_url", "host": "base_url", "url": "base_url", "base_url": "base_url",
                "base-url": "base_url", "endpoint": "base_url",
                "api-key": "api_key", "api_key": "api_key", "apikey": "api_key", "key": "api_key",
                "model": "model"}
_LEGACY_MESSAGES = {"base_url": "端點位址已切換為 {}", "api_key": "API Key 已更新為 {}", "model": "模型已切換為 {}"}
CONFIG_USAGE = ("用法：/config list | /config get <鍵> | /config set <鍵> <值> [--scope user|project|local] | "
                "/config reset <鍵> [--scope user|project|local]（預設 user；寫專案檔用 --scope local|project；空字串寫 \"\"）| "
                "/config reload（重新讀設定檔：手動改過 JSON 後用）")


def live_config_value(app: App, key: str) -> Any:
    getter = _LIVE_VALUES.get(key)
    return getter(app) if getter is not None else config_value(app.cfg, key)


def apply_config(app: App, key: str, value: Any) -> str:
    cfg, agent, model = app.cfg, app.agent, app.agent.scope.model
    if key == "base_url" and getattr(model, "provider", ""):
        return (f"（這次對話的模型走雲端 provider {model.provider}，不會在對話中換位址，仍連 {mask_url_password(model.base_url)}："
                "雲端金鑰只送到官方位址，或啟動時 --base-url 指定的位址）")
    if key == "provider":
        return "（下次啟動生效）"
    if key == "theme":
        from .theme import DEFAULT_THEME, set_theme

        if cfg is not None:
            cfg.theme = value
        set_theme(value or DEFAULT_THEME)
        refresh_screen(app)
        return "" if not os.environ.get("PENNA_THEME", "").strip() else "（PENNA_THEME 有設：下次啟動仍以環境變數為準）"
    setattr(cfg, CONFIG_FIELD.get(key, key), value)
    if key in PROFILE_REGISTRY:
        agent.reconfigure(guards=profile_guards(cfg))
        if key == "memory_select":
            cfg.memory_recall = "llm" if value else "index_only"
            agent.reconfigure(memory_select=bool(value), memory_recall=cfg.memory_recall)
    if key == "memory_recall":
        cfg.memory_select = value != "index_only"
        agent.reconfigure(memory_recall=value, memory_select=cfg.memory_select)
    elif key == "memory_extraction":
        agent.reconfigure(memory_extraction=bool(cfg.auto_memory and value and not cfg.restrict_project))
    elif key == "memory_extraction_skip_external":
        agent.reconfigure(memory_extraction_skip_external=bool(value))
    if key in ("model", "base_url", "api_key"):
        if hasattr(model, "reconfigure"):
            model.reconfigure(**{key: value})
            if key == "api_key":
                agent.services.child_env.register_credential(str(value))
            if key == "base_url":
                agent.services.model_pool.wire()
        elif key == "model" and model is not None:
            model.name = value
    elif key == "temperature" and hasattr(model, "temperature"):
        model.temperature = value
    elif key in SAMPLING_ENV_KEYS:
        from ..model.sampling import Sampling

        base = Sampling.from_config(cfg)
        agent.services.model_pool.set_base_sampling(base)
    elif key == "max_turns":
        agent.reconfigure(max_turns=value)
    elif key == "max_query_tokens":
        agent.reconfigure(token_budget=value or "auto")
    elif key in ("context_tokens", "compact_keep_recent", "compact_threshold",
                 "compact_clear_ratio", "compaction_strategy", "compact_precompute_ratio",
                 "compact_swap_cap_tokens", "compact_shard_min_tokens", "compact_user_messages_budget"):
        if key == "context_tokens":
            cfg.context_explicit = value != int_constant("DEFAULT_CONTEXT_WINDOW")
            agent.services.model_pool.set_window_setting(value if cfg.context_explicit else None)
        agent.reconfigure(compaction=compaction_for(cfg))
    elif key == "language":
        agent.reconfigure(language=value)
    elif key == "permission_mode":
        agent.reconfigure(mode=value, **mode_changes(agent.config.mode, value))
    elif key == "llm_judges_enabled":
        enabled = bool(value)
        agent.reconfigure(llm_judges_enabled=enabled)
        hooks_mgr = getattr(agent.services, "hooks", None)
        if hooks_mgr is not None:
            hooks_mgr.prompt_hooks_enabled = enabled
            if not enabled:
                hooks_mgr.prompt_runner = None
            elif getattr(getattr(agent, "scope", None), "tools", None) is not None:
                from ..runtime.loop import install_hook_runners
                install_hook_runners(agent)
        if getattr(getattr(agent, "scope", None), "tools", None) is not None:
            _sync_agent_models(app, "llm_judges_enabled changed")
    elif key.startswith("repetition_"):
        pool = agent.services.model_pool
        pool.set_repetition_config(repetition_config(cfg, pool.repetition_config))
        if hasattr(model, "repetition_config"):
            model.repetition_config = repetition_config(cfg, model.repetition_config)
    elif key == "show_turn_telemetry":
        enabled = bool(value)
        cfg.show_turn_telemetry = enabled
        if app.renderer is not None:
            setattr(app.renderer, "show_turn_telemetry", enabled)
    elif key == "thinking_display":
        mode = str(value)
        cfg.thinking_display = mode
        if app.renderer is not None:
            setattr(app.renderer, "thinking_display", mode)
    elif key in ("thinking_visual", "spinner_preset", "spinner_custom_frames",
                 "spinner_interval_ms", "spinner_ping_pong", "spinner_shimmer",
                 "prefers_reduced_motion"):
        from .spinner import spinner_spec_from_config

        screen = getattr(app.input_layer, "screen", None)
        if screen is not None and hasattr(screen, "set_spinner_spec"):
            screen.set_spinner_spec(spinner_spec_from_config(cfg))
        refresh_screen(app)
    elif key in _NEXT_START_KEYS:
        return "（下次啟動生效）"
    return ""


def remember_applied(app: App, key: str, value: Any) -> None:
    """/config reload applies only the keys a settings file changed: a value written and applied here is not one of them."""
    if isinstance(getattr(app.cfg, "resolved_values", None), dict):
        app.cfg.resolved_values[key] = value


def _apply_and_record(app: App, key: str, value: Any, scope: str, source: str) -> str:
    old = live_config_value(app, key)
    note = apply_config(app, key, value)
    record_setting(app, scope, key, old, value, source)
    remember_applied(app, key, value)
    return note


def _parse_scope(rest: str, default: str = "user") -> tuple[list[str], str]:
    try:
        tokens = shlex.split(rest, posix=False)
    except ValueError:
        tokens = rest.split()
    words, scope, it = [], default, iter(tokens)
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


def effective_sources(app: App) -> dict[str, Resolved]:
    """Effective Source and Shadowed Values of every setting, from the sources captured at startup plus the settings
    files as they are now (so a just-written value shows up)."""
    inputs = getattr(app.cfg, "source_inputs", None) or SourceInputs()
    settings = load_settings(app.agent.scope.workdir, restrict_project=bool(getattr(app.cfg, "restrict_project", False)))
    return resolve_config_settings(inputs, settings.layers, settings.generated_settings())


def profile_default(app: App, key: str) -> Any:
    """A model-profile switch with no source gets its value from the running model profile, not the local default."""
    row = PROFILE_REGISTRY[key]
    return row.local if getattr(app.cfg, "model_profile", "local") == "local" else row.frontier


def _scope_text(source: Resolved) -> str:
    """「project」「環境變數 AGENT_MODEL」「—」: where the value in force comes from."""
    if source.generated:
        return "user（自動產生）"
    return source.source if source.source in JSON_SOURCES else "—" if source.source == "default" else describe(source)


def _source_cell(source: Resolved) -> str:
    """The short source label. A Generated Default reads as 「user（自動產生）」."""
    return short_label(source) + ("*" if visible_shadowed(source) else "")


def _config_list(app: App, rest: str = "") -> Result:
    c = app.console
    sources = effective_sources(app)
    rows = [[key, spec.format(live_config_value(app, key)), _source_cell(sources[key]),
             Text(spec.description, style="dim")] for key, spec in CONFIG_SPECS.items()]
    c.print(section(c, f"可調整的設定（{len(rows)} 個）",
                    data_table(["設定鍵", "目前值", "來源", "說明"], rows, align="left", wrap_columns=(3,)),
                    subtitle="來源由高到低：flag 命令列 > env 環境變數 > local > proj.env 專案 .env > project > user > "
                             "user.env ~/.penna/.env > user（自動產生）> pkg.env > —（內建預設）；* ＝ 有較低來源的值被蓋過，"
                             "用 /config get <鍵> 看細節"))
    c.print(Text(CONFIG_USAGE, style="dim"))
    return Result()


def _config_get(app: App, rest: str) -> Result:
    key = _config_key(app, rest.split(), "用法：/config get <鍵>")
    if key is None:
        return Result(error=True)
    spec = CONFIG_SPECS[key]
    source = effective_sources(app)[key]
    app.console.print(f"{key} = {spec.format(live_config_value(app, key))}（範圍：{_scope_text(source)}）", soft_wrap=True)
    app.console.print(Text(f"  {spec.description}", style="dim"), soft_wrap=True)
    if source.generated:
        app.console.print(Text(f"  user 設定檔裡的 {key} 是 Penna 自動寫的內建預設值，不是你的選擇；"
                               f"/config set {key} <值> --scope user 之後，升級時才不會被新的預設值取代", style="dim"),
                          soft_wrap=True)
    if source.shadowed:
        app.console.print(Text(f"  被蓋過、沒有生效的值：{shadow_summary(source, spec.format)}", style="yellow"),
                          soft_wrap=True)
    return Result()


@dataclass
class ConfigChange:
    message: str
    style: str
    error: bool = False
    changed: bool = False
    value: Any = None
    head: str = ""              # 寫入結果的前半句（「已寫入 user：<路徑>」之類），舊的 /settings 用它組自己的訊息
    live: str = ""              # 套用到這次對話時的附註


def change_config(app: App, key: str, raw: Any, scope: str = "user", source: str = "/config set") -> ConfigChange:
    spec = CONFIG_SPECS[key]
    try:
        if key == "base_url":
            from .app import validate_base_url

            value = validate_base_url(str(raw or ""))
        else:
            value = spec.coerce(raw)
    except ValueError as e:
        return ConfigChange(str(e), "red", error=True)
    workdir = app.agent.scope.workdir
    user_only = key in USER_SCOPE_KEYS
    if user_only and scope != "user":
        if key == "llm_judges_enabled" and not value:
            pass  # 專案/本機設定允許明確關閉 llm_judges_enabled
        else:
            return ConfigChange(f"{key} 只能寫入使用者設定檔（--scope user），不可設定於 {scope}", "red", error=True)
    path = _scope_path(app, scope)
    try:
        saved = save_setting(key, value, scope, workdir, path=path)
    except (ValueError, OSError) as e:                     # 金鑰存不進 ~/.penna/.env（訊息不含金鑰）或設定檔不可寫
        return ConfigChange(str(e), "red", error=True)
    if not saved:
        note = _apply_and_record(app, key, value, "session", source)
        return ConfigChange(f"{key} = {spec.format(value)}（無法寫入設定檔，僅本次對話有效：{path}）{note}", "yellow",
                            error=True, changed=True, value=value, head=f"無法寫入設定檔，僅本次對話有效：{path}", live=note)
    blocked = "" if user_only else written_value_notice(effective_sources(app)[key], scope,
                                                        lambda _v: spec.format(live_config_value(app, key)))
    if blocked:
        return ConfigChange(f"已寫入 {scope}：{path}；{blocked}", "yellow", head=f"已寫入 {scope}：{path}")
    note = _apply_and_record(app, key, value, scope, source)
    where = f"已寫入 {scope}：{path}" + ("；金鑰存在 ~/.penna/.env（PENNA_KEY_DEFAULT）" if key == "api_key" else "")
    return ConfigChange(f"{key} = {spec.format(value)}（{where}）{note}", "green",
                        changed=True, value=value, head=where, live=note)


def _config_set(app: App, rest: str) -> Result:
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
    val_tokens = words[1:]
    raw = " ".join(val_tokens)
    if len(val_tokens) == 1 and len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        raw = raw[1:-1]
    ch = change_config(app, key, raw, scope)
    c.print(Text(ch.message, style=ch.style), soft_wrap=True)
    return Result(error=ch.error)


def _config_reset(app: App, rest: str) -> Result:
    c = app.console
    try:
        words, scope = _parse_scope(rest)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
        return Result(error=True)
    key = _config_key(app, words, "用法：/config reset <鍵> [--scope user|project|local]")
    if key is None:
        return Result(error=True)
    if key in USER_SCOPE_KEYS:
        scope = "user"
    workdir, spec = app.agent.scope.workdir, CONFIG_SPECS[key]
    winner = effective_sources(app)[key].source
    removed = reset_setting(key, scope, workdir)
    kept_in_file = scope == "user" and slot_for_setting(key) is not None       # User 檔保持完整：還原＝寫回內建預設值
    if kept_in_file:
        head = f"已把 {scope} 範圍的 {key} 還原成內建預設值" if removed else f"{scope} 範圍的 {key} 已經是內建預設值"
    else:
        head = f"已從 {scope} 移除 {key}" if removed else f"{scope} 範圍沒有設定 {key}"
    if not removed or winner != scope:
        c.print(Text(f"{head}；目前值維持 {spec.format(live_config_value(app, key))}", style="yellow"),
                soft_wrap=True)
        return Result()
    after = effective_sources(app)[key]
    try:
        value = spec.coerce(profile_default(app, key) if after.source == "default" and key in PROFILE_REGISTRY
                            else after.value)
    except ValueError as e:
        c.print(Text(f"{head}；但回復後的值不合法，目前值維持不變：{e}", style="red"), soft_wrap=True)
        return Result()
    note = _apply_and_record(app, key, value, scope, "/config reset")
    c.print(Text(f"{head}；目前值 {spec.format(value)}{note}", style="green"), soft_wrap=True)
    return Result()


HIDDEN_CONFIG_UI_KEYS: frozenset[str] = frozenset({"model", "base_url", "api_key", "provider", "classifier_model"})


def config_rows(app: App) -> list[ConfigRow]:
    from .panel import ConfigRow

    sources = effective_sources(app)
    rows = []
    for key, spec in CONFIG_SPECS.items():
        if key in HIDDEN_CONFIG_UI_KEYS:
            continue
        live = live_config_value(app, key)
        choices = tuple(MODES) if key == "permission_mode" else spec.choices
        kind = "bool" if spec.kind == "bool" else ("choice" if choices else "text")
        if spec.secret or live is None:
            raw = ""
        else:
            raw = json.dumps(live, ensure_ascii=False) if spec.kind == "json" else str(live)
        rows.append(ConfigRow(key=key, shown=spec.format(live), raw=raw, kind=kind, choices=tuple(choices),
                              current=live, scope=_source_cell(sources[key]), description=spec.description,
                              secret=spec.secret, hidden=shadow_summary(sources[key], spec.format, with_generated=False)))
    return rows


def fmt_constant(spec: Constant, value: int | float) -> str:
    """A constant's value as people read it: 256,000 and 0.72; a float with no fraction reads as an integer."""
    if isinstance(value, float) and not value.is_integer():
        return f"{value:g}"
    return f"{int(value):,}"


def constant_formatter(spec: Constant) -> Callable[[int | float], str]:
    return lambda value: fmt_constant(spec, value)


def _raw_constant(value: int | float) -> str:
    return repr(value) if isinstance(value, float) else str(value)      # 編輯欄預填：不帶千分位，原樣能再解析


def constant_resolutions(app: App) -> tuple[dict[str, Resolved], Any]:
    """Effective Source and Shadowed Values of every Operational Constant, from the settings files as they are now
    (only the three JSON layers carry constants, Q18), plus the loaded Settings (per-scope values and errors)."""
    settings = load_settings(app.agent.scope.workdir, restrict_project=bool(getattr(app.cfg, "restrict_project", False)))
    out = {name: resolve(name, [Candidate("default", spec.default)] +
                         [Candidate(scope, v, name) for scope, v in settings.constant_layers.get(name, {}).items()])
           for name, spec in CONSTANTS.items()}
    return out, settings


def constant_rows(app: App) -> list[ConstantRow]:
    from .panel import ConstantRow

    resolved, settings = constant_resolutions(app)
    rows = []
    for name, spec in CONSTANTS.items():
        r = resolved[name]
        fmt = constant_formatter(spec)
        live = constant(name)
        pending = ""
        if live != r.value:
            pending = (f"執行中仍是 {fmt(live)}，下次啟動才生效" if spec.restart_bound
                       else f"執行中是 {fmt(live)}；/config reload 可套用")
        errors = settings.constant_errors.get(name, {})
        rows.append(ConstantRow(
            name=name, group=GROUPS[spec.group], shown=fmt(r.value), raw=_raw_constant(r.value),
            source=short_label(r) + ("*" if r.shadowed else ""), default=fmt(spec.default),
            bounds=f"{fmt(spec.minimum)} ~ {fmt(spec.maximum)}", restart_bound=spec.restart_bound,
            description=spec.description, kind="int" if spec.kind is int else "float",
            error="；".join(f"{scope} 範圍的值不採用（{msg}）" for scope, msg in errors.items()),
            hidden=shadow_summary(r, fmt), pending=pending, minimum=fmt(spec.minimum), maximum=fmt(spec.maximum)))
    return rows


def _parse_constant_text(spec: Constant, text: str) -> int | float:
    """The text a person typed as the constant's value (thousands separators allowed), checked against the registry."""
    clean = text.strip().replace(",", "").replace("_", "")
    number: int | float
    try:
        number = int(clean)
    except ValueError:
        try:
            number = float(clean)
        except ValueError:
            raise ValueError(f"{spec.name} 必須是{'整數' if spec.kind is int else '數字'}，收到 {text.strip()!r}") from None
    return spec.parse(number)


def _apply_constant(name: str, value: int | float) -> None:
    """Make one constant's new value live without touching the others (an earlier Restart-Bound edit stays pending)."""
    overrides = constant_overrides()
    overrides[name] = value
    set_constant_overrides(overrides)


def change_constant(app: App, name: str, raw: str | None, scope: str = "user", source: str = "settings_panel") -> ConfigChange:
    """Panel edit of one Operational Constant (`raw` None = reset): validate against the registry, write the `constants`
    block of `scope`, apply to this session unless Restart-Bound or shadowed, and say which source wins if it is not
    the one just written."""
    spec = CONSTANTS[name]
    fmt = constant_formatter(spec)
    workdir, path = app.agent.scope.workdir, _scope_path(app, scope)
    before, _ = constant_resolutions(app)
    if raw is None:
        return _reset_constant(app, spec, scope, path, before[name], source)
    try:
        value = _parse_constant_text(spec, raw)
    except ValueError as e:
        return ConfigChange(str(e), "red", error=True)
    try:
        saved = save_constant(name, value, scope, workdir, path=path)
    except ValueError as e:
        return ConfigChange(str(e), "red", error=True)
    if not saved:
        return ConfigChange(f"{scope} 範圍的設定檔讀不進來或寫不進去，沒有修改：{path}", "red", error=True)
    where = f"已寫入 {scope}"                     # 面板的訊息只有一行：路徑不放，重點才不會被截掉
    if scope == "project" and getattr(app.cfg, "restrict_project", False):
        return ConfigChange(f"{name} = {fmt(value)}（{where}；專案尚未受信任，這一層的常數不會生效）", "yellow", head=where)
    after, _ = constant_resolutions(app)
    blocked = written_value_notice(after[name], scope, fmt)
    if blocked:
        return ConfigChange(f"{name}：{where}；{blocked}", "yellow", head=where)
    record_setting(app, scope, name, before[name].value, value, source)
    if spec.restart_bound:
        return ConfigChange(f"{name} = {fmt(value)}（{where}；下次啟動才生效）", "green", changed=True, value=value,
                            head=where, live="下次啟動才生效")
    _apply_constant(name, value)
    return ConfigChange(f"{name} = {fmt(value)}（{where}）", "green", changed=True, value=value, head=where)


def _reset_constant(app: App, spec: Constant, scope: str, path: Path, before: Resolved, source: str) -> ConfigChange:
    """Same meaning as /config reset: User Scope gets the built-in default written back, Project and Local lose the key."""
    name = spec.name
    fmt = constant_formatter(spec)
    removed = reset_constant(name, scope, app.agent.scope.workdir, path=path)
    head = (f"已把 {scope} 範圍的 {name} 還原成內建預設值" if scope == "user" else f"已從 {scope} 移除 {name}") if removed \
        else (f"{scope} 範圍的 {name} 已經是內建預設值" if scope == "user" else f"{scope} 範圍沒有設定 {name}")
    after = constant_resolutions(app)[0][name]
    if not removed or before.source != scope:
        return ConfigChange(f"{head}；目前值維持 {fmt(after.value)}", "yellow", head=head)
    record_setting(app, scope, name, before.value, after.value, source)
    if spec.restart_bound:
        return ConfigChange(f"{head}；目前值 {fmt(after.value)}（下次啟動才生效）", "green", changed=True,
                            value=after.value, head=head, live="下次啟動才生效")
    _apply_constant(name, after.value)
    return ConfigChange(f"{head}；目前值 {fmt(after.value)}", "green", changed=True, value=after.value, head=head)


async def open_settings(app: App, tab: str) -> bool:
    opener = getattr(app.input_layer, "open_panel", None)
    if opener is None or not _can_prompt(app):
        return False
    from .panel import SettingsPanel, rich_lines
    from .views import stats_view, status_view, usage_view

    changes: list[tuple[str, Any]] = []

    def on_set(key: str, raw: Any) -> tuple[bool, str, str]:
        ch = change_config(app, key, raw, "user", "settings_panel")
        if ch.changed:
            changes.append((key, ch.value))
        return not ch.error, ch.message, ch.style

    def view(builder):
        return lambda width: rich_lines(builder(app, _measure_console(app, width)), width)

    constant_changes: list[tuple[str, str, Any, bool]] = []

    def on_constant(name: str, raw: str | None, scope: str) -> tuple[bool, str, str]:
        ch = change_constant(app, name, raw, scope)
        if ch.changed:
            constant_changes.append((scope, name, ch.value, raw is None))
        return not ch.error, ch.message, ch.style

    panel = SettingsPanel(tab=tab, rows=lambda: config_rows(app), on_set=on_set, constants=lambda: constant_rows(app),
                          on_constant=on_constant, models=_build_models_callbacks(app),
                          views={"Status": view(status_view), "Usage": view(usage_view), "Stats": view(stats_view)})
    if not await opener(panel):
        return False
    if changes:
        latest = {k: v for k, v in changes}
        shown = "、".join(f"{k} = {CONFIG_SPECS[k].format(v)}" for k, v in latest.items())
        app.console.print(Text(f"已修改設定（user）：{shown}", style="green"), soft_wrap=True)
    if constant_changes:
        latest_constant = {(scope, name, reset): v for scope, name, v, reset in constant_changes}
        for scope in SCOPES:
            for reset, label, arrow in ((False, "已修改常數", "="), (True, "已還原常數", "→")):
                shown = "、".join(f"{name} {arrow} {fmt_constant(CONSTANTS[name], v)}"
                                 for (sc, name, rs), v in latest_constant.items() if sc == scope and rs == reset)
                if shown:
                    app.console.print(Text(f"{label}（{scope}）：{shown}", style="green"), soft_wrap=True)
    return True


def _measure_console(app: App, width: int) -> Console:
    import io

    enc = getattr(app.console, "encoding", None) or "utf-8"
    file = type("EncodedStringIO", (io.StringIO,), {"encoding": enc})()
    return Console(file=file, width=width, force_terminal=True, highlight=False)


def _config_reload(app: App, rest: str) -> Result:
    """Re-read the settings files and apply what a hand edit changed (no file watcher, Q19). Only keys whose value in
    force changed because of the files are applied: a session-only switch (/language, Shift+Tab) stays as it is."""
    c, cfg = app.console, app.cfg
    constants_before = {name: constant(name) for name in CONSTANTS}
    settings = load_settings(app.agent.scope.workdir, restrict_project=bool(getattr(cfg, "restrict_project", False)))
    for err in settings.errors:
        c.print(Text(f"設定檔讀取失敗：{err}", style="red"), soft_wrap=True)
    if settings.unreadable:         # 讀不進來的檔案會讓它那一層的值全部消失：套用的話會把目前的設定退回較低層
        c.print(Text("有設定檔讀不進來（見上方），這次沒有套用任何變動；修好後再 /config reload", style="red"), soft_wrap=True)
        return Result(error=True)
    live_overrides = constant_overrides()
    applied = {n: v for n, v in settings.constants.items() if not CONSTANTS[n].restart_bound}
    applied.update({n: v for n, v in live_overrides.items() if n in CONSTANTS and CONSTANTS[n].restart_bound})
    set_constant_overrides(applied)         # 重啟才生效的常數維持執行中的值；檔案裡的新值只報告，不套用
    resolved = resolve_config_settings(getattr(cfg, "source_inputs", None) or SourceInputs(), settings.layers,
                                       settings.generated_settings())
    old_global_conc = getattr(cfg, "max_concurrent_model_calls", None) if cfg is not None else None
    new_global_conc = (
        (resolved["max_concurrent_model_calls"].value or None)
        if "max_concurrent_model_calls" in resolved
        else old_global_conc
    )
    if cfg is not None:
        cfg.max_concurrent_model_calls = new_global_conc
    remembered = getattr(cfg, "resolved_values", None)
    if not isinstance(remembered, dict):
        remembered = {}
    lines: list[str] = []
    for key, spec in CONFIG_SPECS.items():
        new = resolved[key].value
        old = live_config_value(app, key)
        if remembered.get(key, old) == new:
            remembered[key] = new
            continue
        if settings.nodes and key in ("base_url", "model", "api_key") and resolved[key].source == "default":
            remembered[key] = new
            continue
        try:
            note = apply_config(app, key, new)
        except (ValueError, TypeError, AttributeError) as e:
            lines.append(f"{key}：新值 {spec.format(new)} 套用失敗（{e}）")
            continue
        record_setting(app, resolved[key].source if resolved[key].source in JSON_SOURCES else "session", key, old, new,
                       "/config reload")
        remembered[key] = new
        lines.append(f"{key}：{spec.format(old)} → {spec.format(new)}{note}")
    if cfg is not None:
        cfg.resolved_values = remembered
    for name, spec in CONSTANTS.items():
        now = constant(name)
        if now != constants_before[name]:
            lines.append(f"常數 {name}：{constants_before[name]} → {now}")
        if spec.restart_bound:
            wanted = settings.constants.get(name, spec.default)
            if wanted != now:
                lines.append(f"常數 {name}：檔案裡是 {wanted}，執行中仍是 {now}（下次啟動才生效，這次沒有套用）")

    new_fg_sub = int_constant("MAX_CONCURRENT_SUBAGENTS")
    new_bg_tasks = int_constant("MAX_BACKGROUND_TASKS")
    new_bg_explicit = "MAX_BACKGROUND_TASKS" in constant_overrides()
    if cfg is not None:
        cfg.max_concurrent_subagents = new_fg_sub
        cfg.max_background_tasks = new_bg_tasks
        cfg.max_background_tasks_explicit = new_bg_explicit
    if hasattr(app.agent, "reconfigure"):
        app.agent.reconfigure(
            max_concurrent_subagents=new_fg_sub,
            max_background_tasks=new_bg_tasks,
            max_background_tasks_explicit=new_bg_explicit,
        )

    pool = getattr(getattr(app.agent, "services", None), "model_pool", None)
    node_changes: list[str] = []
    if pool is not None and hasattr(pool, "reload_from_settings"):
        gc_arg = (new_global_conc or 0) if new_global_conc != old_global_conc else None
        node_changes = pool.reload_from_settings(settings, global_concurrency=gc_arg, cfg=cfg)
        lines.extend(node_changes)

    concurrency_changed = (
        constant("MAX_CONCURRENT_SUBAGENTS") != constants_before["MAX_CONCURRENT_SUBAGENTS"]
        or constant("MAX_BACKGROUND_TASKS") != constants_before["MAX_BACKGROUND_TASKS"]
        or new_global_conc != old_global_conc
    )
    if node_changes or concurrency_changed:
        _sync_agent_models(app, "/config reload")
    if lines:
        c.print(Text("已重新讀取設定檔，有變動的項目：", style="green"))
        for line in lines:
            c.print(Text(f"  {line}", style="green"), soft_wrap=True)
    else:
        c.print(Text("已重新讀取設定檔，沒有需要套用的變動", style="green"))
    c.print(Text("hooks、MCP 伺服器、權限規則與 skillPaths 不會在這裡重讀，改了要重新啟動 penna", style="dim"), soft_wrap=True)
    return Result(error=bool(settings.errors))


_CONFIG_SUBCOMMANDS: dict[str, Callable[[App, str], Result]] = {
    "list": _config_list, "get": _config_get, "set": _config_set, "reset": _config_reset, "reload": _config_reload,
}


def run_config_subcommand(sub: str, rest: str, app: App) -> Result | None:
    handler = _CONFIG_SUBCOMMANDS.get(sub.lower())
    return handler(app, rest) if handler is not None else None


@command("/settings", "[list|get|set|reset|reload] …",
         "開啟 Settings 頁，用方向鍵選設定、Enter 修改；也可用 list/get/set/reset/reload 子指令（別名 /config）", "config", aliases=("/config",))
async def cmd_settings(app: App, args: str) -> Result | None:
    raw = args.strip()
    path = _scope_path(app, MODEL_SCOPE_DEFAULT)
    if not raw and await open_settings(app, "Config"):
        return Result()
    if not raw:
        from .views import effective_window

        clf = app.agent.services.permissions.classifier
        clf_desc = ("self（共用主模型）" if clf is not None and app.agent.scope.model is not None and clf.model is app.agent.scope.model
                    else (getattr(clf.model, "name", "custom") if clf is not None else "未掛載"))
        rows = [
            ("端點位址", mask_url_password(app.cfg.base_url)),
            ("API Key", CONFIG_SPECS["api_key"].format((app.cfg.api_key or "").strip())),
            ("模型", getattr(app.agent.scope.model, "name", "") or app.cfg.model or "(未設定)"),
            ("上下文視窗", f"{effective_window(app.agent, app.cfg):,} tokens"),
            ("分類器", clf_desc),
            ("寫入位置（預設 user）", str(path)),
        ]
        app.console.print(section(app.console, "模型與端點設定", kv_table(rows)))
        app.console.print(Text("用法：/settings ip <主機:埠或網址> | /settings api-key <金鑰> | /settings model <名稱>"
                               "（都可加 --scope user|project|local，預設 user；金鑰只寫進 ~/.penna/.env）", style="dim"))
        return _config_list(app)

    sub, _, val = raw.partition(" ")
    sub_l = sub.lower()
    handler = _CONFIG_SUBCOMMANDS.get(sub_l)
    if handler is not None:
        return handler(app, val)
    try:
        words, scope = _parse_scope(val, MODEL_SCOPE_DEFAULT)
    except ValueError as e:
        app.console.print(Text(str(e), style="red"))
        return Result(error=True)
    val = " ".join(words).strip()
    if not val:
        app.console.print(Text(f"請提供 {sub} 的值，例如：/settings ip 127.0.0.1:8080", style="yellow"))
        return Result(error=True)
    key = _LEGACY_KEYS.get(sub_l)
    if key is None:
        app.console.print(Text(f"未知設定項目 {sub}；支援 ip、api-key、model，或 /config set <鍵> <值>", style="red"))
        return Result(error=True)
    ch = change_config(app, key, val, scope, "/settings")
    if not ch.changed:                      # 值不合格、金鑰存不進 .env，或高一層的來源優先（只寫了檔）
        app.console.print(Text(ch.message, style=ch.style), soft_wrap=True)
        return Result(error=ch.error)
    shown = CONFIG_SPECS[key].format(ch.value)
    if ch.live:
        app.console.print(Text(f"{key} = {shown} （{ch.head}）{ch.live}", style="yellow"), soft_wrap=True)
        return None
    app.console.print(Text(f"{_LEGACY_MESSAGES[key].format(shown)} （{ch.head}）", style="green"), soft_wrap=True)


@command("/trust", "[add|remove]", "檢視或管理本專案資料夾的信任狀態（使用者層的 trust.json）", "perm")
def cmd_trust(app: App, args: str) -> Result | None:
    from ..permission.trust import TrustStore, normalize_dir, project_trust_root, scan_workspace_risks

    sub = args.strip().lower()
    store = TrustStore.load()
    workdir = app.agent.scope.workdir
    trust_root = project_trust_root(workdir)
    if sub in ("add", "yes", "on"):
        ok = store.trust(trust_root)
        if not ok:
            app.console.print(Text("寫入失敗", style="red"))
            return Result()
        app.cfg.restrict_project = False
        if callable(getattr(app.agent, "reconfigure", None)):
            app.agent.reconfigure(memory_read_only=False)
        project = app.agent.services.project
        if project is not None:
            loaded = _settings_reload_inputs(project)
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
            _reload_agent_defs(app, fresh)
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
        app.console.print(Text("用法：/trust [add|remove]", style="yellow"))
        return Result()

    trusted = store.is_trusted(workdir)
    rows = [
        ("目前工作區", normalize_dir(workdir)),
        ("信任根目錄", normalize_dir(trust_root)),
        ("信任狀態", "已信任（持久化）" if trusted else "未持久化（沒有信任記錄；專案有風險資產時受限）"),
        ("狀態檔位置", str(store.path)),
    ]
    app.console.print(section(app.console, "工作區信任狀態", kv_table(rows)))
    app.console.print(Text("用法：/trust add 寫入信任 | /trust remove 移除信任", style="dim"))


REWIND_UNDO_LABEL = "rewind 前的狀態"


@dataclass(frozen=True)
class RewindPoint:
    msg_index: int | None
    label: str
    checkpoint_id: int | None = None
    checkpoint_label: str = ""
    checkpoint_files: int = 0


def _active_regular_checkpoints(
    checkpoints: Iterable[Any],
    branch_cuts: Iterable[tuple[int, int]] = (),
) -> list[Any]:
    """過濾掉 undo 快照與已被 rewind 棄置分岔上的快照，保留目前有效分岔的規則快照。"""
    cuts = tuple(branch_cuts)
    regular: list[Any] = []
    for cp in checkpoints:
        if cp.undo:
            continue
        ep = int(getattr(cp, "epoch", 0) or 0)
        pos = cp.msg_index if cp.msg_index is not None else cp.turn
        if any(ep <= cut_epoch and pos >= cut_at for cut_epoch, cut_at in cuts):
            continue
        regular.append(cp)

    kept_rev: list[Any] = []
    min_msg_index: int | None = None
    for cp in reversed(regular):
        idx = cp.msg_index
        if idx is not None:
            if min_msg_index is not None and min_msg_index <= idx:
                continue
            min_msg_index = idx
        kept_rev.append(cp)
    kept_rev.reverse()
    return kept_rev


def _match_checkpoint_for_turn(
    msg_index: int,
    checkpoints: list[Any],
    *,
    branch_cuts: Iterable[tuple[int, int]] = (),
) -> Any | None:
    """為使用者回合找對應的檔案快照：優先完全符合 msg_index（最新分岔優先），否則取該回合之後最近一張非 undo 快照。"""
    regular = _active_regular_checkpoints(checkpoints, branch_cuts)
    if not regular:
        return None
    exact = next((cp for cp in reversed(regular) if cp.msg_index == msg_index), None)
    if exact is not None:
        return exact
    indexed_after = [cp for cp in regular if cp.msg_index is not None and cp.msg_index > msg_index]
    if indexed_after:
        return min(indexed_after, key=lambda cp: (cp.msg_index, -cp.id))
    legacy_after = [cp for cp in regular if cp.msg_index is None and cp.turn >= msg_index]
    if legacy_after:
        return min(legacy_after, key=lambda cp: (cp.turn, -cp.id))
    return None


def _build_rewind_points(session: Session, checkpoints: list[Any]) -> list[RewindPoint]:
    turns = session.user_turn_points()
    if turns:
        cuts = session.branch_cuts
        points: list[RewindPoint] = []
        for msg_index, preview in turns:
            cp = _match_checkpoint_for_turn(msg_index, checkpoints, branch_cuts=cuts)
            points.append(RewindPoint(
                msg_index=msg_index,
                label=preview,
                checkpoint_id=cp.id if cp is not None else None,
                checkpoint_label=cp.label if cp is not None else "",
                checkpoint_files=cp.file_count if cp is not None else 0,
            ))
        return points
    return [
        RewindPoint(
            msg_index=None,
            label=cp.label or f"檢查點 #{cp.id}",
            checkpoint_id=cp.id,
            checkpoint_label=cp.label,
            checkpoint_files=cp.file_count,
        )
        for cp in checkpoints
    ]


def _restore_checkpoint(app: App, mgr: Any, target_id: int | None, raw_label: str) -> bool:
    from ..permission.checkpoint import GIT_FAILED, NOT_GIT
    from ..runtime import events as ev

    c = app.console
    session = app.agent.scope.session
    res = mgr.restore(target_id, undo_label=REWIND_UNDO_LABEL, undo_turn=len(session.messages))
    if res.undo is not None:
        session.log("checkpoint", **res.undo.record())       # 重開對話後 /rewind 還找得到「回溯前」這一張
    cp = res.checkpoint
    if cp is None:
        if res.problem == NOT_GIT:
            note = f"（{res.detail}）" if res.detail else ""
            c.print(Text(f"工作目錄不是 git repo，無法回溯{note}", style="red"), soft_wrap=True)
        elif res.problem == GIT_FAILED:
            c.print(Text(f"git 執行失敗：{res.detail or '沒有錯誤訊息'}", style="red"), soft_wrap=True)
        else:
            c.print(Text(f"找不到檢查點快照：{raw_label}（用 /rewind 查看清單）", style="red"))
        if res.undo is not None:
            c.print(Text(f"回溯沒有完成，檔案可能只還原了一部分；回溯前的狀態在檢查點 #{res.undo.id}，用 /rewind {res.undo.id} 還原", style="yellow"),
                    soft_wrap=True)
        return False
    session.record(ev.WorkspaceRewound(checkpoint_id=cp.id, label=cp.label, tree_sha=cp.tree_sha, turn=cp.turn))
    label = f"「{cp.label}」" if cp.label else ""
    c.print(Text(f"已回溯工作區至檢查點 #{cp.id} {label}（tree {cp.tree_sha[:8]}，git HEAD 未更動）", style="green"))
    if res.undo is not None:
        c.print(Text(f"· 回溯前的狀態已存成檢查點 #{res.undo.id}，用 /rewind {res.undo.id} 可以取消這次回溯", style="dim"), soft_wrap=True)
    return True


@command("/rewind", "[id]", "回溯對話與工作區檔案到先前回合或檢查點（閒置空白連按兩下 Esc 亦可開啟；不動 git 歷史）", "session")
async def cmd_rewind(app: App, args: str) -> Result | None:
    from ..permission.checkpoint import CheckpointManager

    c = app.console
    mgr = app.agent.services.checkpoints
    if mgr is None:
        mgr = CheckpointManager(app.agent.scope.workdir)
        app.agent.services.checkpoints = mgr

    session = app.agent.scope.session
    raw = args.strip()
    if not raw:
        layer = app.input_layer
        if layer is not None and bool(getattr(layer, "is_interactive_tty", False)):
            from .input_layer import Choice

            points = _build_rewind_points(session, mgr.list())
            if not points:
                c.print("目前沒有可回溯的對話回合或檢查點快照")
                return Result()
            ordered = list(reversed(points))       # 最新回合排在最前面
            turn_choices: list[Choice] = []
            for i, pt in enumerate(ordered, 1):
                if pt.msg_index is not None and pt.checkpoint_id is not None:
                    files_note = f"（{pt.checkpoint_files} 檔）" if pt.checkpoint_files else ""
                    desc = f"含檔案快照 #{pt.checkpoint_id}{files_note}"
                elif pt.msg_index is not None:
                    desc = "僅對話（無對應檔案快照）"
                else:
                    desc = f"僅檔案快照 #{pt.checkpoint_id}"
                turn_choices.append(Choice(str(i), _one_line_snippet(pt.label, 60), desc, value=str(i)))
            try:
                picked = (await layer.ask_choice("選擇要回溯的回合", turn_choices, default="1")).strip()
            except EOFError:
                return Result()
            if not picked or not picked.isdigit():
                return Result()
            pos = int(picked) - 1
            if not (0 <= pos < len(ordered)):
                return Result()
            target = ordered[pos]

            cp_id = target.checkpoint_id
            if target.msg_index is not None and cp_id is not None:
                scope_choices = [
                    Choice("b", "同時回溯對話與檔案", f"截斷對話並還原檔案至檢查點 #{cp_id}"),
                    Choice("c", "只回溯對話（保留檔案）", "保留目前工作區檔案，只退回對話歷史"),
                    Choice("f", "只還原檔案（保留對話）", f"還原檔案至檢查點 #{cp_id}，保留對話紀錄"),
                ]
                scope_default = "b"
            elif target.msg_index is not None:
                scope_choices = [
                    Choice("c", "只回溯對話（無對應檔案快照）", "保留目前工作區檔案，退回對話歷史"),
                ]
                scope_default = "c"
            else:
                scope_choices = [
                    Choice("f", "只還原檔案（保留對話）", f"還原檔案至檢查點 #{cp_id}"),
                ]
                scope_default = "f"

            try:
                scope = (await layer.ask_choice("選擇回溯範圍", scope_choices, default=scope_default)).strip().lower()
            except EOFError:
                return Result()
            if scope not in {ch.key for ch in scope_choices}:
                return Result()

            if scope in ("b", "f") and cp_id is not None:
                if not _restore_checkpoint(app, mgr, cp_id, f"#{cp_id}"):
                    return Result()
            if scope in ("b", "c") and target.msg_index is not None:
                restored = session.rewind(target.msg_index)
                app.agent.scope.injected_memories.clear()
                app.agent.services.memory_extractor.reset(len(session.messages))
                discard = getattr(app.agent, "discard_sidecar", None)
                if callable(discard):
                    discard("/rewind")
                c.print(Text(f"已回溯對話至該回合之前（保留 {len(session.messages)} 則訊息）", style="green"))
                screen = _active_screen(app)
                if restored and screen is not None and callable(getattr(screen, "prefill_draft", None)):
                    screen.prefill_draft(restored)
                    c.print(Text("· 已將該回合的原始提問填回輸入框，可直接修改並重送", style="dim"))
            return Result()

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

    _restore_checkpoint(app, mgr, target_id, raw)
    return Result()


COMMANDS.sort(key=lambda c: _GROUP_ORDER.get(c.group, 99))


def _unmet_warning(name: str, unmet: list[str]) -> str:
    tools: list[str] = []
    bits: list[str] = []
    for item in unmet:
        kind, _, value = item.partition(":")
        if kind == "requires-tools":
            tools.append(value.strip())
        elif kind == "platforms":
            bits.append(f"只適用 {value.strip()} 平台")
        else:
            bits.append(item)
    if tools:
        bits.insert(0, "缺少工具 " + "、".join(tools))
    return f"Skill「{name}」的條件目前不符（{'；'.join(bits)}）；仍照你的指令載入，需要這些條件的步驟可能做不到。"


_INLINE_SLASH_RX = re.compile(r"(?:^|(?<=\s))(/[^\s]+)")


def expand_inline_skills(
    line: str,
    project: Any,
    session: Session,
    *,
    tool_names: Iterable[str] | None = None,
    notify: Callable[[str], None] | None = None,
) -> str | None:
    """Expand one or more known `/<skill>` tokens anywhere in a prompt (Q16).

    Built-in control commands stay single leading commands and are ignored here.
    Unknown `/foo` tokens and filesystem paths like `/usr/bin/python` remain untouched plain text.
    """
    if project is None or "/" not in line:
        return None
    stripped = line.strip()
    if not stripped:
        return None
    first = stripped.split(None, 1)[0]
    if first.startswith("/") and ALIASES.get(first.lower(), first.lower()) in HANDLERS:
        return None
    if project.is_stale():
        project = project.reloaded()

    matched_spans: list[tuple[int, int, str, Any]] = []
    seen_names: set[str] = set()
    for m in _INLINE_SLASH_RX.finditer(line):
        tok = m.group(1)
        if len(tok) < 2:
            continue
        if ALIASES.get(tok.lower(), tok.lower()) in HANDLERS:
            continue
        sk = project.find_skill(tok[1:])
        if sk is None:
            continue
        matched_spans.append((m.start(1), m.end(1), tok, sk))

    if not matched_spans:
        return None

    from ..context.project import skill_command_message, skill_unmet
    from ..runtime import events as ev

    tool_list = None if tool_names is None else list(tool_names)

    # Single leading skill preserves exact legacy skill_command_message format
    if len(matched_spans) == 1 and stripped.startswith(matched_spans[0][2]):
        _, _, tok, sk = matched_spans[0]
        rest = stripped[len(tok):].strip()
        unmet = skill_unmet(sk, tool_names=tool_list)
        if unmet and notify is not None:
            notify(_unmet_warning(sk.name, unmet))
        msg = skill_command_message(sk, tok, rest, unmet)
        project.record_skill_use(sk, via="slash")
        session.record(ev.SkillLoaded(name=sk.name, source=sk.source, path=str(sk.path), via="slash"))
        return msg

    # Multi-skill or mid-prompt skill expansion: render each unique skill block in order, then remaining user prompt
    blocks: list[str] = []
    for _, _, tok, sk in matched_spans:
        key = sk.name
        if key in seen_names:
            continue
        seen_names.add(key)
        unmet = skill_unmet(sk, tool_names=tool_list)
        if unmet and notify is not None:
            notify(_unmet_warning(sk.name, unmet))
        blocks.append(skill_command_message(sk, tok, "", unmet))
        project.record_skill_use(sk, via="slash")
        session.record(ev.SkillLoaded(name=sk.name, source=sk.source, path=str(sk.path), via="slash"))

    # Strip matched /skill tokens while preserving remaining newlines and leading indentation;
    # consume one adjacent horizontal space when removing a mid-line token between two words.
    out_chars = list(line)
    for start, end, _, _ in reversed(matched_spans):
        rm_start, rm_end = start, end
        if rm_start > 0 and rm_end < len(out_chars) and out_chars[rm_start - 1] in (" ", "\t") and out_chars[rm_end] in (" ", "\t"):
            rm_end += 1
        out_chars[rm_start:rm_end] = []
    remainder = "".join(out_chars).strip(" \t\r\n")
    if remainder:
        blocks.append(remainder)
    return "\n\n".join(blocks)


def skill_command_prompt(line: str, project: Any, session: Session, *, tool_names: Iterable[str] | None = None,
                         notify: Callable[[str], None] | None = None) -> str | None:
    """「/名稱 參數」或多 Skill 行內載入，回傳要送給模型的訊息；不是 Skill 時回 None。"""
    stripped = line.strip()
    if project is None or not stripped.startswith("/"):
        return None
    return expand_inline_skills(stripped, project, session, tool_names=tool_names, notify=notify)


async def dispatch(line: str, app: App) -> Result:
    refresh_project(app)
    stripped = line.strip()
    parts = re.split(r"[ \t]+", stripped, maxsplit=1) if stripped else [""]
    cmd, rest = (parts + ["", ""])[:2]
    cmd = ALIASES.get(cmd.lower(), cmd.lower())
    trace = getattr(app.agent.scope.session, "trace", None)
    fn = HANDLERS.get(cmd)
    if fn is None:
        try:
            prompt = skill_command_prompt(
                line, app.agent.services.project, app.agent.scope.session, tool_names=app.agent.scope.tools.names(),
                notify=lambda msg: app.console.print(Text(msg, style="yellow"), soft_wrap=True))
        except OSError as e:
            app.console.print(Text(f"無法讀取 skill：{e}", style="red"))
            return Result()
        if prompt:
            if trace is not None:
                trace.obs.path_checkpoint("command", "skill_slash", "cli", command=cmd)
            return Result(run_prompt=prompt)
        app.console.print(Text(f"未知指令 {cmd}，/help 看說明", style="red"))
        return Result()
    if trace is not None:
        with trace.obs.span("command", "cli", command=cmd):
            out = fn(app, rest)
            if hasattr(out, "__await__"):
                out = await out
    else:
        out = fn(app, rest)
        if hasattr(out, "__await__"):
            out = await out
    return Result() if out is None else out
