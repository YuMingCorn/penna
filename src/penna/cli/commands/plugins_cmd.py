"""Slash command handlers and CLI subcommands for managing skills and plugin packs."""

from __future__ import annotations

import asyncio
import shlex
import time
from pathlib import Path
from typing import TYPE_CHECKING

from rich.console import Console, Group
from rich.text import Text

from penna.cli.commands.registry import (
    REMOTE_PROJECT_SETTINGS_DISABLED_MSG,
    App,
    Result,
    active_screen,
    can_prompt,
    command,
    is_remote_app,
    print_all,
    refresh_project,
    reload_agent_defs,
    sync_slash_commands,
)
from penna.cli.panels.plugins import PluginsPanel
from penna.cli.render import data_table, kv_table, section
from penna.context.plugins import (
    NEW_SESSION_NOTICE,
    PluginDiscoveryResult,
    PluginInstallError,
    PluginPack,
    PluginUpdateOutcome,
    add_marketplace,
    approved_plugin_hooks,
    approved_plugin_mcp,
    async_add_marketplace,
    async_install_plugin_pack,
    async_refresh_marketplaces,
    async_update_all_plugins,
    async_update_plugin,
    default_plugins_dir,
    discover_plugins,
    install_plugin_pack,
    list_marketplaces,
    refresh_marketplaces,
    remove_marketplace,
    remove_plugin_pack,
    set_plugin_enabled,
    set_plugin_exec_approved,
    update_all_plugins,
    update_plugin,
    valid_plugin_prefix,
)
from penna.context.project import safe_resolve, skill_dirs, skill_unmet, user_home
from penna.context.settings import load_settings
from penna.context.skills.install import SkillInstallError, install_skills, remove_skill

if TYPE_CHECKING:
    from penna.context.project import ProjectContext, Skill
    from penna.context.skills.usage import SkillUse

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

def _skill_path(path: Path | str | None, project: ProjectContext | None) -> str:
    """Skill 路徑的顯示文字：在專案裡就給相對路徑，在家目錄裡就用 ~ 開頭；路徑不明時回 SKILL_PATH_UNKNOWN，絕不丟例外。"""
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

def _skill_status(sk: Skill, tool_names: list[str]) -> Text:
    unmet = skill_unmet(sk, tool_names=tool_names)
    return Text("不可用：" + "；".join(unmet), style="yellow") if unmet else Text("可用", style="green")

def _skill_detail(app: App, sk: Skill, use: SkillUse | None) -> Result:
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
    project = app.agent.services.project
    user_dir, project_dir = skill_dirs(app.agent.scope.workdir, project.home if project is not None else None)
    return words, user_dir if scope == "user" else project_dir, force

async def _skills_add(app: App, rest: str) -> Result:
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
    c = app.console
    try:
        words, dest, _ = _skills_target(app, rest)
        if len(words) != 1:
            raise ValueError(SKILLS_USAGE)
        project = app.agent.services.project
        sk = project.find_skill(words[0]) if project is not None else None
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
    print_all(app, parts)
    return Result()

PLUGINS_USAGE = "用法：/plugin(s) [list | add|install <來源> [--scope user|project] [--force] | update [<前綴>|--all] [--scope user|project] [--source <來源>] | remove <前綴> | enable|disable <前綴> | trust|untrust <前綴> | marketplace <add|list|remove|update>]"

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

def _reload_plugins_live(app: App) -> PluginDiscoveryResult:
    """強制重新讀取使用者設定、ProjectContext、AgentDefs、Hooks、MCP 與斜線補全，回傳最新 PluginDiscoveryResult。"""
    project = app.agent.services.project
    home = getattr(project, "home", None) if project is not None else None
    workdir = getattr(project, "workdir", None) or app.agent.scope.workdir
    is_remote = is_remote_app(app) or (project is not None and getattr(project, "remote_workdir", None) is not None)
    restricted = True if is_remote else bool(getattr(app.cfg, "restrict_project", False))
    settings = load_settings(workdir, home=home, restrict_project=restricted, include_project=not is_remote)
    if project is not None:
        fresh = project.reloaded(
            skill_paths=settings.skill_paths if not settings.unreadable else None,
            plugin_paths=settings.plugin_paths,
            disabled_plugins=settings.disabled_plugins,
            approved_plugin_exec=settings.approved_plugin_exec,
        )
        app.agent.use_project(fresh)
        reload_agent_defs(app, fresh)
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
                    if callable(getattr(mcp_mgr, "drop_server", None)):
                        mcp_mgr.drop_server(name)
                    else:
                        mcp_mgr.clients.pop(name, None)
                        mcp_mgr.statuses.pop(name, None)
                    if tools_reg is not None and hasattr(tools_reg, "tools"):
                        prefix = f"mcp__{name}__"
                        for tname in [k for k in tools_reg.tools if k.startswith(prefix)]:
                            tools_reg.tools.pop(tname, None)
                mcp_mgr.configs = mcp_configs
        return fresh.plugin_discovery or PluginDiscoveryResult()
    return discover_plugins(
        home=home,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        workdir=None if is_remote else workdir,
        trusted=False if is_remote else not restricted,
        approved_plugin_exec=settings.approved_plugin_exec,
    )

def _print_plugins_summary(console: Console, discovery: PluginDiscoveryResult) -> None:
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
) -> tuple[PluginPack | None, bool]:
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
    console.print(Text(NEW_SESSION_NOTICE, style="yellow"), soft_wrap=True)
    return pack, False

def _plugins_remove_core(
    console: Console,
    rest: str,
    *,
    home: Path | None = None,
    workdir: Path | None = None,
    is_remote: bool = False,
) -> tuple[str | None, bool]:
    try:
        words, _, scope = _parse_plugin_install_args(rest)
        if is_remote and scope == "project":
            console.print(Text(REMOTE_PROJECT_SETTINGS_DISABLED_MSG, style="red"), soft_wrap=True)
            return None, True
        if len(words) != 1:
            console.print(Text(PLUGINS_USAGE, style="yellow"))
            return None, True
        user_dir = default_plugins_dir(home)
        project_dir = None if is_remote else ((Path(workdir) / ".penna" / "plugins") if workdir is not None else None)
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
    console.print(Text(NEW_SESSION_NOTICE, style="yellow"), soft_wrap=True)
    return words[0], False


def _parse_plugin_update_args(rest: str) -> tuple[str | None, bool, str, str | None]:
    tokens = [
        t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t
        for t in shlex.split(rest, posix=False)
    ]
    update_all = False
    scope = "user"
    source: str | None = None
    words: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--all":
            update_all = True
        elif tok == "--scope":
            if i + 1 >= len(tokens):
                raise ValueError("--scope 需要指定 user 或 project")
            scope = tokens[i + 1].strip().lower()
            i += 1
        elif tok.startswith("--scope="):
            scope = tok.split("=", 1)[1].strip().lower()
        elif tok == "--source":
            if i + 1 >= len(tokens):
                raise ValueError("--source 需要指定來源路徑或 URL")
            source = tokens[i + 1].strip()
            i += 1
        elif tok.startswith("--source="):
            source = tok.split("=", 1)[1].strip()
        else:
            words.append(tok)
        i += 1
    if scope not in ("user", "project"):
        raise ValueError(f"無效的 scope {scope!r}（僅支援 user 或 project）")
    if update_all and words:
        raise ValueError("--all 不能與指定外掛前綴同時使用")
    if len(words) > 1:
        raise ValueError(PLUGINS_USAGE)
    prefix = words[0] if words else None
    return prefix, (update_all or prefix is None), scope, source


def _print_update_outcomes(
    console: Console,
    outcomes: tuple[PluginUpdateOutcome, ...],
    *,
    show_notice: bool,
) -> bool:
    if not outcomes:
        console.print(Text("目前沒有已安裝的本機 Plugin Pack。", style="dim"))
        return False
    style_map = {"updated": "green", "unchanged": "dim", "skipped": "yellow", "error": "red"}
    has_error = False
    for outcome in outcomes:
        if outcome.status == "error":
            has_error = True
        label = outcome.message or outcome.status
        console.print(Text(f"· {outcome.prefix}: {label}", style=style_map.get(outcome.status, "dim")), soft_wrap=True)
    if show_notice:
        console.print(Text(NEW_SESSION_NOTICE, style="yellow"), soft_wrap=True)
    return has_error


def _plugins_update_sync(
    console: Console,
    rest: str,
    *,
    home: Path | None = None,
    workdir: Path | None = None,
    is_remote: bool = False,
) -> bool:
    try:
        prefix, update_all, scope, source = _parse_plugin_update_args(rest)
        if is_remote and scope == "project":
            console.print(Text(REMOTE_PROJECT_SETTINGS_DISABLED_MSG, style="red"), soft_wrap=True)
            return True
        dest = (Path(workdir) / ".penna" / "plugins") if (scope == "project" and workdir is not None) else default_plugins_dir(home)
        if update_all:
            result = update_all_plugins(dest, home=home)
            return _print_update_outcomes(console, result.outcomes, show_notice=result.requires_new_session)
        if prefix is None:
            console.print(Text(PLUGINS_USAGE, style="yellow"))
            return True
        outcome = update_plugin(prefix, dest, source=source, home=home)
        return _print_update_outcomes(console, (outcome,), show_notice=outcome.requires_new_session)
    except (ValueError, PluginInstallError, OSError) as exc:
        console.print(Text(str(exc), style="red"), soft_wrap=True)
        return True


async def _plugins_update_async(
    console: Console,
    rest: str,
    *,
    home: Path | None = None,
    workdir: Path | None = None,
    is_remote: bool = False,
) -> bool:
    try:
        prefix, update_all, scope, source = _parse_plugin_update_args(rest)
        if is_remote and scope == "project":
            console.print(Text(REMOTE_PROJECT_SETTINGS_DISABLED_MSG, style="red"), soft_wrap=True)
            return True
        dest = (Path(workdir) / ".penna" / "plugins") if (scope == "project" and workdir is not None) else default_plugins_dir(home)
        if update_all:
            console.print(Text("正在非同步更新所有 Plugin Packs …", style="dim"))
            result = await async_update_all_plugins(dest, home=home)
            return _print_update_outcomes(console, result.outcomes, show_notice=result.requires_new_session)
        if prefix is None:
            console.print(Text(PLUGINS_USAGE, style="yellow"))
            return True
        console.print(Text(f"正在非同步更新 Plugin Pack {prefix} …", style="dim"), soft_wrap=True)
        outcome = await async_update_plugin(prefix, dest, source=source, home=home)
        return _print_update_outcomes(console, (outcome,), show_notice=outcome.requires_new_session)
    except asyncio.CancelledError:
        console.print(Text("已取消更新 Plugin Pack。", style="yellow"))
        return True
    except (ValueError, PluginInstallError, OSError) as exc:
        console.print(Text(str(exc), style="red"), soft_wrap=True)
        return True

def _plugin_enable_core(
    console: Console,
    sub_l: str,
    rest: str,
    *,
    home: Path | None = None,
    usage_prefix: str = "/plugin",
) -> bool:
    prefix = rest.strip()
    if not prefix:
        console.print(Text(f"用法：{usage_prefix} {sub_l} <前綴>", style="yellow"))
        return True
    if not valid_plugin_prefix(prefix):
        console.print(Text(f"無效的 Plugin Pack 前綴：{prefix!r}", style="red"), soft_wrap=True)
        return True
    enabled = sub_l == "enable"
    try:
        set_plugin_enabled(prefix, enabled, home=home)
    except (ValueError, OSError) as exc:
        console.print(Text(str(exc), style="red"), soft_wrap=True)
        return True
    console.print(Text(f"已{'啟用' if enabled else '停用'} Plugin Pack {prefix}。", style="green"))
    return False

def _plugin_trust_core(
    console: Console,
    sub_l: str,
    rest: str,
    *,
    home: Path | None = None,
    usage: str | None = None,
) -> bool:
    prefix = rest.strip()
    if not prefix:
        msg = usage if usage is not None else f"用法：penna plugin {sub_l} <前綴>"
        console.print(Text(msg, style="yellow"))
        return True
    if not valid_plugin_prefix(prefix):
        console.print(Text(f"無效的 Plugin Pack 前綴：{prefix!r}", style="red"), soft_wrap=True)
        return True
    approved = sub_l == "trust"
    try:
        set_plugin_exec_approved(prefix, approved, home=home)
    except (ValueError, OSError) as exc:
        console.print(Text(str(exc), style="red"), soft_wrap=True)
        return True
    verb = "授權啟用" if approved else "撤銷授權"
    console.print(Text(f"已{verb} Plugin Pack {prefix} 的 bundled hooks/MCP。", style="green"))
    return False

def _marketplace_list(console: Console, *, home: Path | None = None, empty_msg: str) -> None:
    mkts = list_marketplaces(home)
    if not mkts:
        console.print(empty_msg)
        return
    for m in mkts:
        detail = f"錯誤：{m.error}" if m.error else f"{len(m.entries)} 套外掛（{m.source or m.root}）"
        console.print(f"· {m.name}：{detail}")

def _marketplace_remove(console: Console, rest: str, *, home: Path | None = None) -> bool:
    target = rest.strip()
    try:
        removed = bool(target) and remove_marketplace(target, home=home)
    except (PluginInstallError, ValueError, OSError) as exc:
        console.print(Text(str(exc), style="red"), soft_wrap=True)
        return True
    if not removed:
        console.print(Text(f"找不到 Marketplace {target!r}", style="yellow"))
        return True
    console.print(Text(f"已移除 Marketplace {target}", style="green"))
    return False

def _plugin_marketplace_sync(console: Console, rest: str, *, home: Path | None = None) -> int:
    msub, _, mrest = rest.strip().partition(" ")
    msub_l = msub.lower()
    if msub_l in ("", "list"):
        _marketplace_list(console, home=home, empty_msg="尚未加入任何 Marketplace")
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
        return 1 if _marketplace_remove(console, mrest, home=home) else 0
    if msub_l in ("update", "refresh"):
        ok_list, errs = refresh_marketplaces(home=home)
        if ok_list:
            console.print(Text(f"已更新 Marketplace：{', '.join(ok_list)}", style="green"))
        for e in errs:
            console.print(Text(f"· 更新失敗：{e}", style="red"), soft_wrap=True)
        if not ok_list and not errs:
            console.print(Text("沒有可更新的 Marketplace。", style="dim"))
        return 1 if (errs and not ok_list) else 0
    console.print(Text(f"未知 marketplace 子指令 {msub!r}（支援 list/add/remove/update）", style="yellow"))
    return 1

async def _plugin_marketplace_async(console: Console, rest: str, *, home: Path | None = None) -> Result:
    msub, _, mrest = rest.strip().partition(" ")
    msub_l = msub.lower()
    if msub_l in ("", "list"):
        _marketplace_list(
            console,
            home=home,
            empty_msg="尚未加入任何 Marketplace（可用 /plugins marketplace add <owner/repo|本機路徑> 加入）",
        )
        return Result()
    if msub_l == "add":
        words, force = _parse_plugin_tokens(mrest)
        if len(words) != 1:
            console.print(Text("用法：/plugins marketplace add <owner/repo|git網址|本機路徑> [--force]", style="yellow"))
            return Result(error=True)
        console.print(Text(f"正在非同步加入 Marketplace {words[0]} …", style="dim"), soft_wrap=True)
        try:
            mkt = await async_add_marketplace(words[0], home=home, force=force)
        except (PluginInstallError, OSError) as exc:
            console.print(Text(str(exc), style="red"), soft_wrap=True)
            return Result(error=True)
        console.print(Text(f"已加入 Marketplace {mkt.name}（收錄 {len(mkt.entries)} 套外掛）", style="green"))
        return Result()
    if msub_l in ("remove", "rm"):
        return Result(error=_marketplace_remove(console, mrest, home=home))
    if msub_l in ("update", "refresh"):
        console.print(Text("正在非同步更新所有 Marketplace 目錄…", style="dim"))
        ok_list, errs = await async_refresh_marketplaces(home=home)
        if ok_list:
            console.print(Text(f"已更新 Marketplace：{', '.join(ok_list)}", style="green"))
        for e in errs:
            console.print(Text(f"· 更新失敗：{e}", style="red"), soft_wrap=True)
        return Result(error=bool(errs) and not ok_list)
    console.print(Text(f"未知 marketplace 子指令 {msub!r}（支援 list/add/remove/update）", style="yellow"))
    return Result(error=True)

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
    if sub_l in ("update", "upgrade"):
        return 1 if _plugins_update_sync(console, rest, home=home, workdir=wd) else 0
    if sub_l in ("remove", "rm", "uninstall"):
        _, err = _plugins_remove_core(console, rest, home=home, workdir=wd)
        return 1 if err else 0
    if sub_l in ("enable", "disable"):
        return 1 if _plugin_enable_core(console, sub_l, rest, home=home, usage_prefix="penna plugin") else 0
    if sub_l in ("trust", "untrust"):
        return 1 if _plugin_trust_core(console, sub_l, rest, home=home) else 0
    if sub_l in ("marketplace", "mkt"):
        return _plugin_marketplace_sync(console, rest, home=home)
    if sub_l in ("-h", "--help", "help"):
        console.print(
            "用法：penna plugin|plugins [list | add|install <來源> [--scope user|project] [--force] | "
            "update [<前綴>|--all] [--scope user|project] [--source <來源>] | "
            "remove|rm|uninstall <前綴> | enable <前綴> | disable <前綴> | trust <前綴> | untrust <前綴> | "
            "marketplace <list|add|remove|update>]"
        )
        return 0
    console.print(
        Text(
            f"未知子指令 {sub!r}。用法：penna plugin|plugins [list | add|install <來源> [--force] | "
            "update [<前綴>|--all] | remove <前綴> | enable/disable/trust/untrust | marketplace]",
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
    is_remote: bool = False,
) -> tuple[PluginPack | None, bool]:
    try:
        words, force, scope = _parse_plugin_install_args(rest)
        if is_remote and scope == "project":
            console.print(Text(REMOTE_PROJECT_SETTINGS_DISABLED_MSG, style="red"), soft_wrap=True)
            return None, True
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
    console.print(Text(NEW_SESSION_NOTICE, style="yellow"), soft_wrap=True)
    return pack, False

async def _open_plugins_panel(app: App, *, home: Path | None, workdir: Path) -> Result | None:
    opener = getattr(app.input_layer, "open_panel", None) or getattr(active_screen(app), "open_panel", None)
    if opener is None or not (can_prompt(app) or getattr(app, "screen", None) is not None):
        return None

    def _on_toggle(pack: PluginPack | str, enabled: bool) -> tuple[bool, str]:
        prefix = pack.prefix if isinstance(pack, PluginPack) else str(pack)
        set_plugin_enabled(prefix, enabled, home=home)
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

    async def _on_update(pack: PluginPack) -> tuple[bool, str]:
        if is_remote_app(app) and pack.scope == "project":
            return False, REMOTE_PROJECT_SETTINGS_DISABLED_MSG
        dest = (
            (Path(workdir) / ".penna" / "plugins")
            if pack.scope == "project"
            else default_plugins_dir(home)
        )
        try:
            outcome = await async_update_plugin(pack.prefix, dest, home=home)
        except (ValueError, PluginInstallError, OSError) as exc:
            return False, f"更新 {pack.prefix} 失敗：{exc}"
        _reload_plugins_live(app)
        label = outcome.message or outcome.status
        msg = f"{pack.prefix}: {label} · {NEW_SESSION_NOTICE}" if outcome.requires_new_session else f"{pack.prefix}: {label}"
        return outcome.status != "error", msg

    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    panel = PluginsPanel(
        fetch_discovery=lambda: _reload_plugins_live(app),
        on_toggle=_on_toggle,
        on_remove=_on_remove,
        on_trust=_on_trust,
        on_install=_on_install,
        on_update=_on_update,
        fetch_marketplaces=lambda: list_marketplaces(home),
        loop=loop,
    )
    if not await opener(panel):
        return None
    if pending_install:
        _, err = await _plugins_add_async(
            app.console,
            f"{pending_install[0]} --force",
            home=home,
            workdir=workdir,
            is_remote=is_remote_app(app),
        )
        return Result(error=err)
    return Result()

@command("/plugins", "",
         "管理 Plugin Packs 與 Marketplace（別名 /plugin）", "config", aliases=("/plugin",))
async def cmd_plugins(app: App, args: str) -> Result:
    raw = args.strip()
    sub, _, rest = raw.partition(" ")
    sub_l = sub.lower()
    project = app.agent.services.project
    home = getattr(project, "home", None) if project is not None else None
    workdir = getattr(project, "workdir", None) or app.agent.scope.workdir

    if not raw:
        panel_result = await _open_plugins_panel(app, home=home, workdir=workdir)
        if panel_result is not None:
            return panel_result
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
        _, err = await _plugins_add_async(app.console, rest, home=home, workdir=workdir, is_remote=is_remote_app(app))
        return Result(error=err)

    if sub_l in ("update", "upgrade"):
        err = await _plugins_update_async(app.console, rest, home=home, workdir=workdir, is_remote=is_remote_app(app))
        return Result(error=err)

    if sub_l in ("remove", "rm", "uninstall"):
        _, err = _plugins_remove_core(app.console, rest, home=home, workdir=workdir, is_remote=is_remote_app(app))
        return Result(error=err)

    if sub_l in ("enable", "disable"):
        if _plugin_enable_core(app.console, sub_l, rest, home=home, usage_prefix="/plugin"):
            return Result(error=True)
        _reload_plugins_live(app)
        return Result()

    if sub_l in ("trust", "untrust"):
        usage = "用法：/plugins trust <前綴> 或 /plugins untrust <前綴>"
        if _plugin_trust_core(app.console, sub_l, rest, home=home, usage=usage):
            return Result(error=True)
        _reload_plugins_live(app)
        return Result()

    if sub_l in ("marketplace", "mkt"):
        return await _plugin_marketplace_async(app.console, rest, home=home)

    app.console.print(Text(f"未知子指令 {sub!r}。{PLUGINS_USAGE}", style="yellow"))
    return Result(error=True)
