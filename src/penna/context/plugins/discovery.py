"""Plugin Pack discovery across user, project, plugin_paths, and Claude sources."""

from __future__ import annotations

import os
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from pathlib import Path

from penna.context.plugins.loader import load_plugin_pack, read_json_dict
from penna.context.plugins.models import (
    PluginAgentAsset,
    PluginDiscoveryResult,
    PluginNotice,
    PluginPack,
    PluginScope,
    PluginSkillAsset,
    PluginSource,
    default_plugins_dir,
    effective_user_home,
    filter_plugin_paths_by_scope,
)
from penna.utils.path_safety import is_link


def _read_claude_enabled_plugins(claude_home: Path) -> tuple[dict[str, bool], list[PluginNotice]]:
    settings_path = claude_home / "settings.json"
    if not settings_path.is_file():
        return {}, []
    data, err = read_json_dict(settings_path)
    if err is not None or data is None:
        return {}, [PluginNotice(
            code="error",
            message=f"Could not parse {settings_path}: {err}",
            path=settings_path,
            severity="error",
        )]
    raw_enabled = data.get("enabledPlugins")
    if not isinstance(raw_enabled, dict):
        return {}, []
    out: dict[str, bool] = {}
    for k, v in raw_enabled.items():
        if isinstance(k, str) and isinstance(v, bool):
            out[k] = v
    return out, []


def _iter_claude_installed_candidates(
    home: Path | None,
) -> tuple[list[tuple[Path, str]], list[PluginNotice]]:
    user_home_dir = effective_user_home(home)
    if user_home_dir is None:
        return [], []
    claude_home = user_home_dir / ".claude"
    installed_path = claude_home / "plugins" / "installed_plugins.json"
    if not installed_path.is_file():
        return [], []

    notices: list[PluginNotice] = []
    enabled_map, settings_notices = _read_claude_enabled_plugins(claude_home)
    notices.extend(settings_notices)

    data, err = read_json_dict(installed_path)
    if err is not None or data is None:
        notices.append(PluginNotice(
            code="error",
            message=f"Could not parse {installed_path}: {err}",
            path=installed_path,
            severity="error",
        ))
        return [], notices

    raw_plugins = data.get("plugins")
    if not isinstance(raw_plugins, dict):
        return [], notices

    version = data.get("version")
    candidates: list[tuple[Path, str]] = []
    for plugin_id, entry in sorted(raw_plugins.items(), key=lambda kv: str(kv[0]).casefold()):
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            continue
        if enabled_map.get(plugin_id) is False:
            notices.append(PluginNotice(
                code="skipped:disabled",
                pack=plugin_id,
                path=claude_home / "settings.json",
                message=f"Skipped Claude plugin {plugin_id!r}: disabled in ~/.claude/settings.json enabledPlugins.",
                severity="info",
            ))
            continue

        records: list[object]
        if isinstance(entry, list):
            records = entry
        elif isinstance(entry, dict):
            records = [entry]
        else:
            notices.append(PluginNotice(
                code="warning",
                pack=plugin_id,
                path=installed_path,
                message=f"Skipped Claude plugin {plugin_id!r}: unrecognized install record format.",
                severity="warning",
            ))
            continue

        accepted = False
        for rec in records:
            if not isinstance(rec, dict):
                notices.append(PluginNotice(
                    code="warning",
                    pack=plugin_id,
                    path=installed_path,
                    message=f"Skipped invalid install record for {plugin_id!r}.",
                    severity="warning",
                ))
                continue
            scope = rec.get("scope")
            if scope != "user":
                scope_label = repr(scope) if scope is not None else "missing"
                notices.append(PluginNotice(
                    code="skipped:scope",
                    pack=plugin_id,
                    path=installed_path,
                    message=(
                        f"Skipped Claude plugin {plugin_id!r} (schema v{version or '?'}): "
                        f"scope {scope_label} is not 'user'."
                    ),
                    severity="info",
                ))
                continue
            install_path = rec.get("installPath")
            if not isinstance(install_path, str) or not install_path.strip():
                notices.append(PluginNotice(
                    code="warning",
                    pack=plugin_id,
                    path=installed_path,
                    message=f"Skipped Claude plugin {plugin_id!r}: empty installPath.",
                    severity="warning",
                ))
                continue
            root = Path(install_path).expanduser()
            if not root.is_dir():
                notices.append(PluginNotice(
                    code="warning",
                    pack=plugin_id,
                    path=root,
                    message=f"Skipped Claude plugin {plugin_id!r}: installPath {root} does not exist.",
                    severity="warning",
                ))
                continue
            if not accepted:
                candidates.append((root, plugin_id))
                accepted = True
    return candidates, notices


def _is_exec_approved(
    prefix: str,
    scope: PluginScope,
    approved_folds: set[str],
    *,
    workdir: Path | None = None,
    workdir_norm: str | None = None,
) -> bool:
    p_fold = prefix.casefold()
    if scope == "project":
        if f"project:{p_fold}" in approved_folds:
            return True
        wd_norm = workdir_norm
        if wd_norm is None and workdir is not None:
            try:
                wd_norm = os.path.normcase(str(Path(workdir).resolve())).casefold()
            except OSError:
                wd_norm = os.path.normcase(str(workdir)).casefold()
        if wd_norm is not None and f"project:{wd_norm}:{p_fold}" in approved_folds:
            return True
        return False
    return p_fold in approved_folds or f"user:{p_fold}" in approved_folds


def _iter_contained_project_plugin_dirs(
    workdir: Path,
    *,
    notices: list[PluginNotice] | None = None,
    resolved_work: Path | None = None,
) -> list[Path]:
    """Return contained `<workdir>/.penna/plugins/<dir>` directories, rejecting symlink/junction escapes."""
    proj_dir = Path(workdir) / ".penna" / "plugins"
    if not os.path.lexists(proj_dir):
        return []
    try:
        resolved_wd = resolved_work if resolved_work is not None else Path(workdir).resolve(strict=True)
        resolved_proj_dir = proj_dir.resolve(strict=True)
    except (OSError, RuntimeError):
        if notices is not None and is_link(proj_dir):
            notices.append(PluginNotice(
                code="security:containment",
                path=proj_dir,
                message=f"Rejected project plugins directory {proj_dir}: broken link or cannot resolve.",
                severity="error",
            ))
        return []
    if not resolved_proj_dir.is_relative_to(resolved_wd):
        if notices is not None:
            notices.append(PluginNotice(
                code="security:containment",
                path=proj_dir,
                message=f"Rejected project plugins directory {proj_dir}: resolves outside workspace {workdir}.",
                severity="error",
            ))
        return []
    if not resolved_proj_dir.is_dir():
        return []

    out: list[Path] = []
    for entry in sorted(proj_dir.iterdir(), key=lambda p: p.name.casefold()):
        if entry.name.startswith("."):
            continue
        if not (entry.is_dir() or is_link(entry)):
            continue
        try:
            resolved_entry = entry.resolve(strict=True)
        except (OSError, RuntimeError):
            if notices is not None and is_link(entry):
                notices.append(PluginNotice(
                    code="security:containment",
                    pack=entry.name,
                    path=entry,
                    message=f"Rejected project plugin directory {entry}: broken link or escapes {proj_dir}.",
                    severity="error",
                ))
            continue
        if not resolved_entry.is_relative_to(resolved_proj_dir):
            if notices is not None:
                notices.append(PluginNotice(
                    code="security:containment",
                    pack=entry.name,
                    path=entry,
                    message=f"Rejected project plugin directory {entry}: escapes {proj_dir} (resolves to {resolved_entry}).",
                    severity="error",
                ))
            continue
        if resolved_entry.is_dir():
            out.append(entry)
    return out


def discover_plugins(
    *,
    home: Path | None = None,
    plugin_paths: Sequence[str | Path] = (),
    disabled_plugins: Collection[str] = (),
    rejected_scope_paths: Sequence[tuple[str, object]] = (),
    workdir: Path | None = None,
    trusted: bool = False,
    approved_plugin_exec: Collection[str] = (),
) -> PluginDiscoveryResult:
    """Discover Plugin Packs in deterministic precedence order.

    Precedence (highest to lowest):
      1. ~/.penna/plugins/<dir>/ (user scope)
      2. <workdir>/.penna/plugins/<dir>/ (project scope, only when workspace is trusted)
      3. User-scope `plugin_paths`
      4. ~/.claude/plugins/installed_plugins.json (user-scope records only)
    """
    all_notices: list[PluginNotice] = []
    disabled_folds = {d.strip().casefold() for d in disabled_plugins if isinstance(d, str) and d.strip()}
    approved_folds = {a.strip().casefold() for a in approved_plugin_exec if isinstance(a, str) and a.strip()}

    for bad_scope, bad_raw in rejected_scope_paths:
        _, scope_notices = filter_plugin_paths_by_scope(bad_raw, scope=bad_scope, home=home)
        all_notices.extend(scope_notices)

    raw_candidates: list[tuple[Path, PluginSource, str, bool, PluginScope]] = []

    # 1. ~/.penna/plugins/<dir>/
    local_dir = default_plugins_dir(home)
    if local_dir.is_dir():
        for entry in sorted(local_dir.iterdir(), key=lambda p: p.name.casefold()):
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                raw_candidates.append((entry, "penna_plugins", entry.name, True, "user"))

    workdir_norm: str | None = None
    resolved_work: Path | None = None
    if workdir is not None:
        wd_path = Path(workdir)
        try:
            resolved_work = wd_path.resolve(strict=True)
            workdir_norm = os.path.normcase(str(resolved_work)).casefold()
        except (OSError, RuntimeError):
            try:
                workdir_norm = os.path.normcase(str(wd_path.resolve())).casefold()
            except (OSError, RuntimeError):
                workdir_norm = os.path.normcase(str(wd_path)).casefold()

    # 2. <workdir>/.penna/plugins/<dir>/ (workspace-trust gated + strict containment)
    if workdir is not None:
        proj_dir = Path(workdir) / ".penna" / "plugins"
        if os.path.lexists(proj_dir):
            if trusted:
                for entry in _iter_contained_project_plugin_dirs(
                    Path(workdir), notices=all_notices, resolved_work=resolved_work
                ):
                    raw_candidates.append((entry, "project_plugins", entry.name, True, "project"))
            elif proj_dir.is_dir() or is_link(proj_dir):
                all_notices.append(PluginNotice(
                    code="skipped:untrusted",
                    path=proj_dir,
                    message=f"Skipped project plugins in {proj_dir}: workspace is not trusted.",
                    severity="warning",
                ))

    # 3. User-scope plugin_paths
    norm_paths, path_notices = filter_plugin_paths_by_scope(list(plugin_paths), scope="user", home=home)
    all_notices.extend(path_notices)
    for p in norm_paths:
        raw_candidates.append((p, "plugin_paths", p.name, False, "user"))

    # 4. ~/.claude/plugins/installed_plugins.json
    claude_candidates, claude_notices = _iter_claude_installed_candidates(home)
    all_notices.extend(claude_notices)
    for p, plugin_id in claude_candidates:
        raw_candidates.append((p, "claude_installed", plugin_id, False, "user"))

    packs: list[PluginPack] = []
    seen_roots: set[str] = set()
    seen_prefixes: dict[str, PluginPack] = {}
    skills: dict[str, PluginSkillAsset] = {}
    skill_folds: dict[str, PluginSkillAsset] = {}
    agents: dict[str, PluginAgentAsset] = {}
    agent_folds: dict[str, PluginAgentAsset] = {}

    for root, source, plugin_id, removable, scope in raw_candidates:
        try:
            resolved_root = root.resolve(strict=True)
        except (OSError, RuntimeError):
            all_notices.append(PluginNotice(
                code="warning",
                pack=plugin_id,
                path=root,
                message=f"Skipped plugin path {root}: directory does not exist.",
                severity="warning",
            ))
            continue
        root_key = os.path.normcase(str(resolved_root))
        if root_key in seen_roots:
            continue
        seen_roots.add(root_key)
        if not resolved_root.is_dir():
            all_notices.append(PluginNotice(
                code="warning",
                pack=plugin_id,
                path=root,
                message=f"Skipped plugin path {root}: directory does not exist.",
                severity="warning",
            ))
            continue

        def _check_approved(prefix: str, _scope: PluginScope = scope) -> bool:
            return _is_exec_approved(prefix, _scope, approved_folds, workdir_norm=workdir_norm)

        # Never pre-approve by folder name / plugin_id; callback checks normalized manifest prefix with scope isolation.
        pack, pack_notices = load_plugin_pack(
            resolved_root,
            source=source,
            plugin_id=plugin_id,
            enabled=True,
            removable=removable,
            scope=scope,
            exec_approved_fn=_check_approved,
            resolved_root=resolved_root,
        )
        if pack is None:
            all_notices.extend(pack_notices)
            continue

        is_disabled = (
            pack.prefix.casefold() in disabled_folds
            or pack.plugin_id.casefold() in disabled_folds
        )
        if is_disabled:
            disabled_notice = PluginNotice(
                code="skipped:disabled",
                pack=pack.prefix,
                path=pack.root,
                message=f"Plugin pack {pack.prefix!r} is disabled in user settings.",
                severity="info",
            )
            pack = replace(
                pack,
                enabled=False,
                hooks_approved=False,
                mcp_approved=False,
                hooks_config={},
                mcp_servers={},
                notices=(*pack.notices, disabled_notice),
            )
            pack_notices = [*pack_notices, disabled_notice]

        prefix_fold = pack.prefix.casefold()
        if prefix_fold in seen_prefixes:
            winner = seen_prefixes[prefix_fold]
            collision_notice = PluginNotice(
                code="collision",
                pack=pack.prefix,
                path=pack.root,
                message=(
                    f"Plugin prefix collision for {pack.prefix!r} ({source}): "
                    f"kept {winner.prefix!r} from {winner.source} ({winner.root})."
                ),
                severity="warning",
            )
            all_notices.append(collision_notice)
            continue

        seen_prefixes[prefix_fold] = pack
        packs.append(pack)
        all_notices.extend(pack_notices)

        if not pack.enabled:
            continue

        for skill_asset in pack.skills:
            sfold = skill_asset.qualified_name.casefold()
            if sfold in skill_folds:
                prev = skill_folds[sfold]
                all_notices.append(PluginNotice(
                    code="collision",
                    pack=pack.prefix,
                    path=skill_asset.path,
                    message=(
                        f"Plugin skill collision for {skill_asset.qualified_name!r}: "
                        f"kept {prev.qualified_name!r}."
                    ),
                    severity="warning",
                ))
                continue
            skill_folds[sfold] = skill_asset
            skills[skill_asset.qualified_name] = skill_asset

        for agent_asset in pack.agents:
            afold = agent_asset.qualified_name.casefold()
            if afold in agent_folds:
                prev_agent = agent_folds[afold]
                all_notices.append(PluginNotice(
                    code="collision",
                    pack=pack.prefix,
                    path=agent_asset.path,
                    message=(
                        f"Plugin agent collision for {agent_asset.qualified_name!r}: "
                        f"kept {prev_agent.qualified_name!r}."
                    ),
                    severity="warning",
                ))
                continue
            agent_folds[afold] = agent_asset
            agents[agent_asset.qualified_name] = agent_asset

    return PluginDiscoveryResult(
        packs=tuple(packs),
        skills=skills,
        agents=agents,
        notices=tuple(all_notices),
    )


def plugin_stamp_paths(
    *,
    home: Path | None = None,
    plugin_paths: Sequence[str | Path] = (),
    workdir: Path | None = None,
    trusted: bool = False,
) -> list[Path]:
    """Return existing plugin files/configs used for staleness checks."""
    out: list[Path] = []
    local_dir = default_plugins_dir(home)
    roots: list[Path] = []
    if local_dir.is_dir():
        for entry in sorted(local_dir.iterdir(), key=lambda p: p.name.casefold()):
            if not entry.name.startswith(".") and entry.is_dir():
                roots.append(entry)

    if workdir is not None and trusted:
        roots.extend(_iter_contained_project_plugin_dirs(Path(workdir)))

    norm_paths, _ = filter_plugin_paths_by_scope(list(plugin_paths), scope="user", home=home)
    roots.extend(p for p in norm_paths if p.is_dir())

    user_home_dir = effective_user_home(home)
    if user_home_dir is not None:
        claude_home = user_home_dir / ".claude"
        for cfg in (claude_home / "plugins" / "installed_plugins.json", claude_home / "settings.json"):
            if cfg.is_file():
                out.append(cfg)
        claude_candidates, _ = _iter_claude_installed_candidates(home)
        roots.extend(p for p, _ in claude_candidates if p.is_dir())

    seen: set[str] = set()
    for root in roots:
        try:
            key = os.path.normcase(str(root.resolve(strict=True)))
        except (OSError, RuntimeError):
            continue
        if key in seen:
            continue
        seen.add(key)
        for rel in (
            Path(".claude-plugin") / "plugin.json",
            Path("plugin.json"),
            Path("hooks") / "hooks.json",
            Path(".mcp.json"),
        ):
            mf = root / rel
            if mf.is_file():
                out.append(mf)
        for sub_glob in (
            "skills/*/SKILL.md",
            ".agents/skills/*/SKILL.md",
            ".claude/skills/*/SKILL.md",
            "commands/*.md",
            "agents/*.md",
            ".claude/agents/*.md",
        ):
            out.extend(sorted(p for p in root.glob(sub_glob) if p.is_file()))
    return out


_CLAUDE_HOOK_EVENT_MAP: dict[str, str] = {
    "PreToolUse": "before_tool",
    "PostToolUse": "after_tool",
    "PostToolUseFailure": "on_error",
    "Stop": "on_stop",
    "SubagentStart": "subagent_start",
    "SubagentStop": "subagent_stop",
    "SessionStart": "session_start",
    "SessionEnd": "session_end",
    "UserPromptSubmit": "user_prompt_submit",
    "PreCompact": "before_compact",
    "PostCompact": "after_compact",
}


def _normalize_plugin_hooks_dict(raw: Mapping[str, object]) -> dict[str, object]:
    raw_inner = raw.get("hooks")
    inner_items = list(raw_inner.items()) if isinstance(raw_inner, dict) else list(raw.items())
    normalized: dict[str, object] = {}
    for event_name, groups in inner_items:
        if not isinstance(event_name, str):
            continue
        mapped = _CLAUDE_HOOK_EVENT_MAP.get(event_name, event_name)
        existing = normalized.get(mapped)
        if isinstance(existing, list) and isinstance(groups, list):
            normalized[mapped] = [*existing, *groups]
        else:
            normalized[mapped] = groups
    return normalized


def approved_plugin_hooks(discovery: PluginDiscoveryResult) -> list[tuple[str, dict[str, object]]]:
    """Return approved bundled hook configs as (source_label, hooks_dict) pairs."""
    out: list[tuple[str, dict[str, object]]] = []
    for p in discovery.packs:
        if p.enabled and p.hooks_approved and p.hooks_config:
            out.append((f"plugin:{p.prefix}", _normalize_plugin_hooks_dict(p.hooks_config)))
    return out


_MCP_NAME_SAFE_RX = re.compile(r"[^A-Za-z0-9_-]")


def _norm_mcp_segment(name: str) -> str:
    return _MCP_NAME_SAFE_RX.sub("_", name)


def approved_plugin_mcp(discovery: PluginDiscoveryResult) -> dict[str, dict[str, object]]:
    """Return approved bundled MCP server configs keyed by `plugin_<prefix>_<server_name>`."""
    out: dict[str, dict[str, object]] = {}
    for p in discovery.packs:
        if p.enabled and p.mcp_approved and p.mcp_servers:
            prefix_norm = _norm_mcp_segment(p.prefix)
            for sname, cfg in p.mcp_servers.items():
                if isinstance(cfg, dict):
                    key = f"plugin_{prefix_norm}_{_norm_mcp_segment(sname)}"
                    if key not in out:
                        out[key] = dict(cfg)
    return out
