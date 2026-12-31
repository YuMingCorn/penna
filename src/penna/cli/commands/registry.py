"""Slash command registry, App context container, and command dispatch helpers."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, ParamSpec, TypeVar

from rich.console import Console, RenderableType
from rich.text import Text

from penna.cli.render import Renderer
from penna.config.primitives import mask_url_password
from penna.config.sources import Resolved, SourceInputs
from penna.config.specs import CONFIG_SPECS, mask_extra_body
from penna.context.config import resolve_config_settings
from penna.context.project import skill_command_message, skill_unmet, user_home
from penna.context.session_mode import (
    compute_trust_downgrade,
    replayed_permission_mode,
    resolve_replayed_permission_mode,
)
from penna.context.settings import load_settings, settings_path_for_scope
from penna.model.repetition import RepetitionConfig
from penna.runtime.agent.defs import load_agent_defs
from penna.utils import events as ev

if TYPE_CHECKING:
    from penna.cli.input_layer import InputRouter
    from penna.cli.screen.fullscreen import FullScreen
    from penna.context.config import Config
    from penna.context.project import ProjectContext, Skill
    from penna.context.session import Session
    from penna.runtime.agent.agent import Agent
    from penna.utils.attachments import UserAttachment


@dataclass
class App:
    console: Console
    agent: Agent
    renderer: Renderer
    cfg: Config | None = None
    input_layer: InputRouter | None = None
    slash_commands: list[tuple[str, str]] | None = None    # 上次送給輸入框補全的指令清單（含 /<skill>）
    _bg_tasks: set[asyncio.Task[object]] = field(default_factory=set, repr=False)

    def spawn_background_task(self, coro: Coroutine[object, object, object]) -> asyncio.Task[object]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def snapshot_background_tasks(self) -> tuple[asyncio.Task[object], ...]:
        return tuple(self._bg_tasks)

    async def drain_background_tasks(self) -> None:
        while self._bg_tasks:
            pending = tuple(self._bg_tasks)
            await asyncio.gather(*pending, return_exceptions=True)

def repetition_config(cfg: Config, base: RepetitionConfig | None = None) -> RepetitionConfig:
    return replace(base or RepetitionConfig(), enabled=bool(cfg.repetition_guard),
                   max_repeats=int(cfg.repetition_max_repeats),
                   max_channel_chars=int(cfg.repetition_max_chars))

def can_prompt(app: App) -> bool:
    layer = app.input_layer
    if layer is None:
        return False
    return bool(getattr(layer, "is_interactive_tty", True))

_AskP = ParamSpec("_AskP")


async def ask(ask_fn: Callable[_AskP, Awaitable[str]], *args: _AskP.args, **kwargs: _AskP.kwargs) -> str:
    try:
        return (await ask_fn(*args, **kwargs)).strip()
    except EOFError:
        return ""

@dataclass
class Result:
    exit: bool = False
    run_prompt: str = ""
    error: bool = False
    attachments: tuple[UserAttachment, ...] = ()

def reload_agent_defs(app: App, project: ProjectContext) -> None:
    """重新載入 AgentDefs（含 Plugin Pack 具名代理）並同步 Agent 工具；僅在代理已啟用子代理時更新工具。"""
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

REMOTE_PROJECT_SETTINGS_DISABLED_MSG = (
    "遠端 SSH 工作階段在 v1 不支援 project / local 範圍設定"
    "（project settings are disabled on remote SSH targets in v1）；請改用 --scope user。"
)


def is_remote_app(app: App) -> bool:
    """Return True when the active session is attached to a remote SSH workspace."""
    agent = getattr(app, "agent", None)
    if agent is None:
        return False
    if bool(getattr(agent, "is_remote", False)):
        return True
    return getattr(getattr(agent, "services", None), "remote", None) is not None


def settings_reload_inputs(project: ProjectContext) -> tuple[tuple[Path, ...], tuple[str, ...], tuple[str, ...]] | None:
    """設定檔目前的 skillPaths / pluginPaths / disabledPlugins。設定檔無法讀取時回 None：沿用原設定。"""
    workdir = getattr(project, "workdir", None)
    if workdir is None:
        return None
    try:
        is_remote = getattr(project, "remote_workdir", None) is not None
        trusted = bool(getattr(project, "trusted", True))
        settings = load_settings(
            workdir,
            getattr(project, "home", None),
            restrict_project=True if is_remote else not trusted,
            include_project=not is_remote,
        )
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

def _check_and_reload_project(project: ProjectContext) -> ProjectContext | None:
    """Offloadable disk scan: return reloaded ProjectContext when stale, else None."""
    loaded = settings_reload_inputs(project)
    if loaded is None:
        stale = project.is_stale()
    else:
        skill_paths, plugin_paths, disabled_plugins = loaded
        stale = project.is_stale(
            skill_paths=skill_paths,
            plugin_paths=plugin_paths,
            disabled_plugins=disabled_plugins,
        )
    if not stale:
        return None
    if loaded is None:
        return project.reloaded()
    skill_paths, plugin_paths, disabled_plugins = loaded
    return project.reloaded(
        skill_paths=skill_paths,
        plugin_paths=plugin_paths,
        disabled_plugins=disabled_plugins,
    )


def _apply_reloaded_project(app: App, old_project: ProjectContext, fresh: ProjectContext | None) -> bool:
    project = old_project
    if fresh is not None:
        app.agent.use_project(fresh)
        reload_agent_defs(app, fresh)
        console = getattr(app, "console", None)
        if console is not None:
            for err in fresh.errors:
                if err not in old_project.errors:
                    console.print(Text(f"Skill 讀取問題：{err}", style="yellow"), soft_wrap=True)
        project = fresh
    sync_slash_commands(app, project)
    return fresh is not None


def refresh_project(app: App) -> bool:
    """說明檔、SKILL.md、Plugin Packs 或設定檔有變就重新載入專案，新的 Skill 與 Agent 馬上能用；只印出這次新出現的讀取問題。
    也把內建指令加上 /<skill> 同步到輸入框的補全清單。回傳是否重新載入。"""
    project = app.agent.services.project
    if project is None:
        return False
    fresh = _check_and_reload_project(project)
    return _apply_reloaded_project(app, project, fresh)


async def refresh_project_async(app: App) -> bool:
    """Async variant of refresh_project that runs settings/source_stamp disk scans off the event loop."""
    project = app.agent.services.project
    if project is None:
        return False
    fresh = await asyncio.to_thread(_check_and_reload_project, project)
    if app.agent.services.project is not project:
        return False
    return _apply_reloaded_project(app, project, fresh)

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

def sync_slash_commands(app: App, project: ProjectContext | None) -> None:
    """把 all_slash_commands 送給有 set_commands 的輸入元件（app.screen、app.input、輸入層與它的全螢幕畫面）。
    清單和上次送的一樣就不送。"""
    layer = getattr(app, "input_layer", None)
    targets: list[tuple[object, Callable[[list[tuple[str, str]]], object]]] = []
    for obj in (getattr(app, "screen", None), getattr(app, "input", None), layer, getattr(layer, "screen", None)):
        setter = getattr(obj, "set_commands", None)
        if obj is not None and callable(setter) and all(obj is not t for t, _ in targets):
            targets.append((obj, setter))
    if not targets:
        return
    commands = all_slash_commands(project)
    if commands == getattr(app, "slash_commands", None):
        return
    for _, setter in targets:
        setter(list(commands))
    app.slash_commands = commands

def _masked(key: str, value: object) -> object:
    spec = CONFIG_SPECS.get(key)
    if spec is not None and spec.secret:
        return spec.format(value)
    if key == "base_url" and isinstance(value, str):
        return mask_url_password(value)
    if key == "extra_body":
        return mask_extra_body(value)
    return value

def record_setting(app: App, scope: str, key: str, old: object, new: object, source: str) -> None:
    app.agent.scope.session.record(ev.SettingChanged(scope=scope, key=key, old=_masked(key, old), new=_masked(key, new),
                                         source=source))

def mode_changes(current: str, mode: str) -> dict[str, object]:
    """換權限模式時 reconfigure 要一起改的欄位：從別的模式進 plan 才記下原本的模式（/build 回得去），
    已經在 plan 就不覆蓋；離開 plan 就清掉。每一條換模式的路（/plan、/mode、/config、Shift+Tab）都走這裡。"""
    if mode == "plan":
        return {} if current == "plan" else {"pre_plan_mode": current}
    return {"pre_plan_mode": None}

def set_mode(app: App, mode: str, source: str, **also: object) -> None:
    old = app.agent.config.mode
    app.agent.reconfigure(mode=mode, **mode_changes(old, mode), **also)
    record_setting(app, "session", "permission_mode", old, mode, source)


def restore_session_permission_mode(app: App, session: Session) -> str | None:
    """Replay persisted session permission_mode on /resume, clamping unprompted modes when untrusted."""
    replayed = replayed_permission_mode(getattr(session, "path", None))
    if replayed is None:
        return None
    restricted = bool(getattr(app.cfg, "restrict_project", False))
    current = app.agent.config.mode
    target_mode, clamped_from = resolve_replayed_permission_mode(
        current,
        replayed_mode=replayed,
        restricted=restricted,
        explicit_override=False,
    )
    if target_mode != current:
        app.agent.reconfigure(mode=target_mode, **mode_changes(current, target_mode))
        screen = active_screen(app)
        invalidate = getattr(screen, "invalidate_status", None) if screen is not None else None
        if callable(invalidate):
            invalidate()
        if clamped_from is None:
            app.console.print(Text(f"· 已恢復此對話的權限模式：{target_mode}", style="dim"))
    if clamped_from is not None:
        notice = compute_trust_downgrade(
            (),
            restricted=True,
            clamped_session_mode=clamped_from,
        ).tui_notice()
        app.console.print(Text(notice, style="yellow"), soft_wrap=True)
    return clamped_from

GROUP_LABELS = {
    "general": "一般",
    "plan": "規劃",
    "info": "資訊",
    "session": "對話",
    "perm": "權限",
    "config": "設定",
}

GROUP_ORDER = {g: i for i, g in enumerate(GROUP_LABELS)}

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

HANDLERS: dict[str, Callable[[App, str], Result | None | Awaitable[Result | None]]] = {}

_CmdFnT = TypeVar("_CmdFnT", bound=Callable[[App, str], Result | None | Awaitable[Result | None]])

def command(
    name: str,
    args: str = "",
    desc: str = "",
    group: str = "general",
    *,
    aliases: tuple[str, ...] = (),
    interactive_empty: bool = False,
) -> Callable[[_CmdFnT], _CmdFnT]:
    def _wrap(fn: _CmdFnT) -> _CmdFnT:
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

def print_all(app: App, renderables: Iterable[RenderableType]) -> None:
    for r in renderables:
        app.console.print(r)

def one_line_snippet(text: str, limit: int = 48) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: max(1, limit - 1)] + "…"

def active_screen(app: App) -> FullScreen | None:
    return getattr(app, "screen", None) or getattr(getattr(app, "input_layer", None), "screen", None)

MODEL_SCOPE_DEFAULT = "user"        # Q7：/model add|remove|route 與舊的 /settings ip|api-key|model 預設寫進 User Scope

def scope_path(app: App, scope: str) -> Path:
    """The settings file of a scope. Local follows the file the permission system was started with."""
    if scope == "local":
        local = getattr(getattr(app.agent.services, "permissions", None), "local_settings", None)
        if local:
            return Path(local)
        return settings_path_for_scope("local", app.agent.scope.workdir)
    if scope == "user":
        return settings_path_for_scope("user", app.agent.scope.workdir)
    if scope == "project":
        return settings_path_for_scope("project", app.agent.scope.workdir)
    raise ValueError(f"Unknown settings scope: {scope!r}")

def short(path: Path | str, workdir: Path | str) -> str:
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
    project: ProjectContext | None,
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

    matched_spans: list[tuple[int, int, str, Skill]] = []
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

def skill_command_prompt(line: str, project: ProjectContext | None, session: Session, *, tool_names: Iterable[str] | None = None,
                         notify: Callable[[str], None] | None = None) -> str | None:
    """「/名稱 參數」或多 Skill 行內載入，回傳要送給模型的訊息；不是 Skill 時回 None。"""
    stripped = line.strip()
    if project is None or not stripped.startswith("/"):
        return None
    return expand_inline_skills(stripped, project, session, tool_names=tool_names, notify=notify)

async def dispatch(line: str, app: App) -> Result:
    await refresh_project_async(app)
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
            raw_out = fn(app, rest)
            out = await raw_out if isinstance(raw_out, Awaitable) else raw_out
    else:
        raw_out = fn(app, rest)
        out = await raw_out if isinstance(raw_out, Awaitable) else raw_out
    return Result() if out is None else out


def refresh_screen(app: App) -> None:
    """換了主題之類只影響畫面的設定：全螢幕的狀態列、分隔線、提示馬上用新的顏色重畫（行內模式下一次輸出就是新的）。"""
    screen = getattr(app.input_layer, "screen", None)
    if screen is None:
        return
    screen.invalidate_status()
    screen.app.invalidate()


def effective_sources(app: App) -> dict[str, Resolved]:
    """Effective Source and Shadowed Values of every setting, from the sources captured at startup plus the settings
    files as they are now (so a just-written value shows up)."""
    inputs = getattr(app.cfg, "source_inputs", None) or SourceInputs()
    remote = is_remote_app(app)
    settings = load_settings(
        app.agent.scope.workdir,
        restrict_project=True if remote else bool(getattr(app.cfg, "restrict_project", False)),
        include_project=not remote,
    )
    return resolve_config_settings(inputs, settings.layers, settings.generated_settings())
