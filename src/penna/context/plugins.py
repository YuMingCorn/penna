"""Global declarative Plugin Packs discovery, containment, and local pack management (ADR 0013).

Plugin Packs are a strictly user-global declarative distribution layer feeding Penna's
existing Skills and Named Agents surfaces under mandatory `<Prefix>:<name>` namespaces.
Executable surfaces (`hooks`, `mcpServers`) are never executed and always emit visible notices.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Literal

from ..permission.modes import normalize_mode
from .config import penna_home
from .frontmatter import parse_simple_frontmatter, strip_frontmatter

PluginSource = Literal["penna_plugins", "plugin_paths", "claude_installed"]
NoticeSeverity = Literal["info", "warning", "error"]
SkillAssetKind = Literal["skill", "command"]

PREFIX_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
ITEM_NAME_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
PLUGIN_QUALIFIED_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*:[A-Za-z0-9][A-Za-z0-9._-]*$")

_GITHUB_SHORTHAND_RX = re.compile(r"[\w.-]+/[\w.-]+")
_PAREN_RX = re.compile(r"\([^)]*\)")
_IGNORED_COPY_NAMES = shutil.ignore_patterns(".git", "__pycache__")

_PLATFORM_ALIASES: dict[str, tuple[str, ...]] = {
    "windows": ("windows",), "win": ("windows",), "win32": ("windows",), "win64": ("windows",),
    "macos": ("macos",), "mac": ("macos",), "darwin": ("macos",), "osx": ("macos",),
    "linux": ("linux",), "posix": ("linux", "macos"), "unix": ("linux", "macos"),
}

_AGENT_KNOWN_FIELDS = frozenset({
    "name", "description", "tools", "disallowedTools", "model", "permissionMode", "maxTurns",
})
_RESERVED_AGENT_NAMES_FOLDED = frozenset({
    "general", "general-purpose", "explore", "plan", "worker",
})


class PluginInstallError(RuntimeError):
    """Raised when installing or removing a local Plugin Pack fails validation or I/O."""


@dataclass(frozen=True)
class PluginNotice:
    code: str
    message: str
    pack: str = ""
    path: Path | None = None
    severity: NoticeSeverity = "warning"


@dataclass(frozen=True)
class PluginSkillAsset:
    qualified_name: str
    prefix: str
    item_name: str
    description: str
    path: Path
    pack_root: Path
    asset_kind: SkillAssetKind = "skill"
    platforms: tuple[str, ...] = ()
    requires_tools: tuple[str, ...] = ()
    companion_scripts: tuple[Path, ...] = ()


@dataclass(frozen=True)
class PluginAgentAsset:
    qualified_name: str
    prefix: str
    item_name: str
    description: str
    prompt: str
    path: Path
    pack_root: Path
    tools: tuple[str, ...] | None = None
    disallowed_tools: tuple[str, ...] = ()
    model: str = ""
    permission_mode: str = ""
    max_turns: int | None = None


@dataclass(frozen=True)
class PluginPack:
    prefix: str
    root: Path
    source: PluginSource
    plugin_id: str = ""
    name: str = ""
    version: str = ""
    description: str = ""
    manifest_path: Path | None = None
    enabled: bool = True
    removable: bool = False
    skills: tuple[PluginSkillAsset, ...] = ()
    agents: tuple[PluginAgentAsset, ...] = ()
    notices: tuple[PluginNotice, ...] = ()


@dataclass(frozen=True)
class PluginDiscoveryResult:
    packs: tuple[PluginPack, ...] = ()
    skills: dict[str, PluginSkillAsset] = field(default_factory=dict)
    agents: dict[str, PluginAgentAsset] = field(default_factory=dict)
    notices: tuple[PluginNotice, ...] = ()


def valid_plugin_prefix(prefix: str) -> bool:
    return bool(PREFIX_RX.fullmatch(prefix)) and prefix not in (".", "..")


def valid_plugin_item_name(name: str) -> bool:
    return bool(ITEM_NAME_RX.fullmatch(name)) and name not in (".", "..")


def valid_plugin_qualified_name(name: str) -> bool:
    return bool(PLUGIN_QUALIFIED_RX.fullmatch(name))


def default_plugins_dir(home: Path | None = None) -> Path:
    return penna_home(home) / "plugins"


def _effective_user_home(home: Path | None = None) -> Path | None:
    if home is not None:
        return Path(home)
    try:
        return Path.home()
    except (RuntimeError, KeyError, OSError):
        return None


def _frontmatter_list(value: str) -> list[str]:
    items: list[str] = []
    for token in re.split(r"[,\s]+", value or ""):
        token = token.strip("[]\"'")
        if token and token != "-":
            items.append(token)
    return items


def _tool_list(raw: str) -> tuple[str, ...]:
    return tuple(_frontmatter_list(_PAREN_RX.sub("", raw or "")))


def _is_link(path: Path) -> bool:
    """Detect symlink or Windows NTFS junction without following it."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(tag) and tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


def resolve_contained(pack_root: Path, candidate: Path) -> Path | None:
    """Resolve `candidate` strictly and verify it remains inside `pack_root`."""
    try:
        resolved_root = pack_root.resolve(strict=True)
        resolved_candidate = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if not resolved_candidate.is_relative_to(resolved_root):
        return None
    return resolved_candidate


def resolve_sibling_reference(pack_root: Path, base_dir: Path, ref: str | Path) -> Path | None:
    """Resolve a sibling reference relative to `base_dir`, enforcing `pack_root` containment."""
    raw = str(ref).strip()
    if not raw or "\0" in raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    return resolve_contained(pack_root, candidate)


def filter_plugin_paths_by_scope(
    raw_paths: Any,
    *,
    scope: str = "user",
    home: Path | None = None,
) -> tuple[list[Path], list[PluginNotice]]:
    """Boundary validator rejecting project/local `pluginPaths` and normalizing user-scope paths."""
    notices: list[PluginNotice] = []
    if scope != "user":
        if raw_paths:
            notices.append(PluginNotice(
                code="skipped:scope",
                message=f"Rejected pluginPaths from {scope!r} scope; Plugin Packs are strictly user-global.",
                severity="warning",
            ))
        return [], notices
    if raw_paths is None:
        return [], notices
    if not isinstance(raw_paths, (list, tuple)):
        notices.append(PluginNotice(
            code="warning",
            message=f"Ignored user pluginPaths: expected a list of paths, got {type(raw_paths).__name__}.",
            severity="warning",
        ))
        return [], notices
    base = _effective_user_home(home) or penna_home(home)
    resolved_paths: list[Path] = []
    for item in raw_paths:
        if not isinstance(item, (str, Path)) or not str(item).strip():
            notices.append(PluginNotice(
                code="warning",
                message=f"Ignored invalid pluginPaths entry: {item!r}.",
                severity="warning",
            ))
            continue
        p = Path(str(item).strip()).expanduser()
        if not p.is_absolute():
            p = base / p
        resolved_paths.append(p)
    return resolved_paths, notices


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        return None, str(exc)
    if not isinstance(raw, dict):
        return None, f"expected JSON object, got {type(raw).__name__}"
    return raw, None


def _read_claude_enabled_plugins(claude_home: Path) -> tuple[dict[str, bool], list[PluginNotice]]:
    settings_path = claude_home / "settings.json"
    if not settings_path.is_file():
        return {}, []
    data, err = _read_json_dict(settings_path)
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
    user_home_dir = _effective_user_home(home)
    if user_home_dir is None:
        return [], []
    claude_home = user_home_dir / ".claude"
    installed_path = claude_home / "plugins" / "installed_plugins.json"
    if not installed_path.is_file():
        return [], []

    notices: list[PluginNotice] = []
    enabled_map, settings_notices = _read_claude_enabled_plugins(claude_home)
    notices.extend(settings_notices)

    data, err = _read_json_dict(installed_path)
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

        records: list[Any]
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


def _load_manifest(pack_root: Path) -> tuple[dict[str, Any] | None, Path | None, list[PluginNotice]]:
    notices: list[PluginNotice] = []
    for rel in (Path(".claude-plugin") / "plugin.json", Path("plugin.json")):
        candidate = pack_root / rel
        if not os.path.lexists(candidate):
            continue
        resolved = resolve_contained(pack_root, candidate)
        if resolved is None:
            notices.append(PluginNotice(
                code="security:containment",
                path=candidate,
                message=f"Rejected manifest {candidate}: resolves outside pack root {pack_root}.",
                severity="error",
            ))
            return None, None, notices
        if not resolved.is_file():
            continue
        data, err = _read_json_dict(resolved)
        if err is not None or data is None:
            notices.append(PluginNotice(
                code="error",
                path=resolved,
                message=f"Invalid plugin manifest {resolved}: {err}",
                severity="error",
            ))
            return None, resolved, notices
        return data, resolved, notices
    return {}, None, notices


def _check_manifest_declared_paths(pack_root: Path, prefix: str, manifest: dict[str, Any]) -> list[PluginNotice]:
    notices: list[PluginNotice] = []
    for key in ("skills", "commands", "agents"):
        val = manifest.get(key)
        paths: list[str] = []
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
        elif isinstance(val, list):
            paths.extend(v.strip() for v in val if isinstance(v, str) and v.strip())
        for raw in paths:
            candidate = Path(raw) if Path(raw).is_absolute() else (pack_root / raw)
            if resolve_contained(pack_root, candidate) is None:
                notices.append(PluginNotice(
                    code="security:containment",
                    pack=prefix,
                    path=candidate,
                    message=f"Rejected manifest {key!r} path {raw!r}: escapes pack root {pack_root}.",
                    severity="error",
                ))
    return notices


def _detect_executable_surfaces(pack_root: Path, prefix: str, manifest: dict[str, Any]) -> list[PluginNotice]:
    notices: list[PluginNotice] = []
    hooks_file = pack_root / "hooks" / "hooks.json"
    has_hooks_file = os.path.lexists(hooks_file)
    has_manifest_hooks = bool(manifest.get("hooks"))
    if has_hooks_file or has_manifest_hooks:
        src = str(hooks_file) if has_hooks_file else "manifest.hooks"
        notices.append(PluginNotice(
            code="skipped:hooks",
            pack=prefix,
            path=hooks_file if has_hooks_file else None,
            message=f"Skipped executable hooks in plugin pack {prefix!r} ({src}); hooks are never auto-loaded.",
            severity="warning",
        ))

    mcp_file = pack_root / ".mcp.json"
    has_mcp_file = os.path.lexists(mcp_file)
    has_manifest_mcp = bool(manifest.get("mcpServers"))
    if has_mcp_file or has_manifest_mcp:
        src = str(mcp_file) if has_mcp_file else "manifest.mcpServers"
        notices.append(PluginNotice(
            code="skipped:mcpServers",
            pack=prefix,
            path=mcp_file if has_mcp_file else None,
            message=f"Skipped executable mcpServers in plugin pack {prefix!r} ({src}); MCP servers are never auto-loaded.",
            severity="warning",
        ))
    return notices


def _scan_skill_siblings(
    pack_root: Path,
    skill_dir: Path,
    prefix: str,
    notices: list[PluginNotice],
) -> tuple[Path, ...]:
    """Validate sibling files in a skill folder for containment and collect companion scripts without executing them."""
    scripts: list[Path] = []
    scripts_dir = skill_dir / "scripts"
    for dirpath, dirnames, filenames in os.walk(skill_dir, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames, key=str.casefold):
            if dname.startswith("."):
                continue
            sub = current / dname
            if resolve_contained(pack_root, sub) is None:
                notices.append(PluginNotice(
                    code="security:containment",
                    pack=prefix,
                    path=sub,
                    message=f"Rejected sibling directory {sub}: escapes pack root {pack_root}.",
                    severity="error",
                ))
                continue
            if _is_link(sub):
                # Contained symlink dir: do not descend recursively to avoid symlink cycles.
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames, key=str.casefold):
            if fname.startswith(".") or fname == "SKILL.md":
                continue
            fpath = current / fname
            resolved = resolve_contained(pack_root, fpath)
            if resolved is None:
                notices.append(PluginNotice(
                    code="security:containment",
                    pack=prefix,
                    path=fpath,
                    message=f"Rejected sibling file {fpath}: escapes pack root {pack_root}.",
                    severity="error",
                ))
                continue
            try:
                if scripts_dir.is_dir() and resolved.is_relative_to(scripts_dir.resolve(strict=True)):
                    scripts.append(resolved)
            except OSError:
                pass
    return tuple(scripts)


def _parse_platforms(raw: str, md: Path, prefix: str, notices: list[PluginNotice]) -> tuple[str, ...]:
    platforms: list[str] = []
    for token in _frontmatter_list(raw):
        known = _PLATFORM_ALIASES.get(token.lower())
        if known is None:
            notices.append(PluginNotice(
                code="warning",
                pack=prefix,
                path=md,
                message=f"{md}: unrecognized platform {token!r} in frontmatter.",
                severity="warning",
            ))
            known = (f"unknown:{token}",)
        for item in known:
            if item not in platforms:
                platforms.append(item)
    return tuple(platforms)


def _fallback_command_description(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped[:120]
    return ""


def _load_pack_skills(
    pack_root: Path,
    prefix: str,
    notices: list[PluginNotice],
) -> tuple[PluginSkillAsset, ...]:
    assets: list[PluginSkillAsset] = []
    seen_folds: dict[str, PluginSkillAsset] = {}

    skills_dir = pack_root / "skills"
    if os.path.lexists(skills_dir):
        resolved_skills = resolve_contained(pack_root, skills_dir)
        if resolved_skills is None:
            notices.append(PluginNotice(
                code="security:containment",
                pack=prefix,
                path=skills_dir,
                message=f"Rejected skills directory {skills_dir}: escapes pack root {pack_root}.",
                severity="error",
            ))
        elif resolved_skills.is_dir():
            for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name.casefold()):
                if entry.name.startswith("."):
                    continue
                resolved_entry = resolve_contained(pack_root, entry)
                if resolved_entry is None:
                    notices.append(PluginNotice(
                        code="security:containment",
                        pack=prefix,
                        path=entry,
                        message=f"Rejected skill directory {entry}: escapes pack root {pack_root}.",
                        severity="error",
                    ))
                    continue
                if not resolved_entry.is_dir():
                    continue
                md = entry / "SKILL.md"
                if not os.path.lexists(md):
                    continue
                resolved_md = resolve_contained(pack_root, md)
                if resolved_md is None:
                    notices.append(PluginNotice(
                        code="security:containment",
                        pack=prefix,
                        path=md,
                        message=f"Rejected skill file {md}: escapes pack root {pack_root}.",
                        severity="error",
                    ))
                    continue
                if not resolved_md.is_file():
                    continue
                try:
                    raw_text = resolved_md.read_text(encoding="utf-8-sig", errors="replace")
                except OSError as exc:
                    notices.append(PluginNotice(
                        code="error", pack=prefix, path=resolved_md,
                        message=f"Could not read {resolved_md}: {exc}", severity="error",
                    ))
                    continue
                meta = parse_simple_frontmatter(raw_text)
                item_name = (meta.get("name") or entry.name).strip()
                if not valid_plugin_item_name(item_name):
                    notices.append(PluginNotice(
                        code="warning", pack=prefix, path=resolved_md,
                        message=f"Skipped skill {item_name!r} in {prefix!r}: invalid item name.",
                        severity="warning",
                    ))
                    continue
                desc = meta.get("description", "").strip()
                if not desc:
                    notices.append(PluginNotice(
                        code="warning", pack=prefix, path=resolved_md,
                        message=f"Skipped skill {item_name!r} in {prefix!r}: missing frontmatter description.",
                        severity="warning",
                    ))
                    continue
                qualified = f"{prefix}:{item_name}"
                if not valid_plugin_qualified_name(qualified):
                    notices.append(PluginNotice(
                        code="warning", pack=prefix, path=resolved_md,
                        message=f"Skipped skill {qualified!r}: invalid qualified name.",
                        severity="warning",
                    ))
                    continue
                fold = item_name.casefold()
                if fold in seen_folds:
                    prev = seen_folds[fold]
                    notices.append(PluginNotice(
                        code="collision", pack=prefix, path=resolved_md,
                        message=(
                            f"Case-insensitive skill collision in {prefix!r}: {qualified!r} "
                            f"skipped because {prev.qualified_name!r} already registered."
                        ),
                        severity="warning",
                    ))
                    continue
                scripts = _scan_skill_siblings(pack_root, resolved_entry, prefix, notices)
                platforms = _parse_platforms(meta.get("platforms", ""), resolved_md, prefix, notices)
                tools = tuple(_frontmatter_list(meta.get("requires-tools") or meta.get("requires_tools", "")))
                asset = PluginSkillAsset(
                    qualified_name=qualified,
                    prefix=prefix,
                    item_name=item_name,
                    description=desc,
                    path=resolved_md,
                    pack_root=pack_root.resolve(),
                    asset_kind="skill",
                    platforms=platforms,
                    requires_tools=tools,
                    companion_scripts=scripts,
                )
                seen_folds[fold] = asset
                assets.append(asset)

    commands_dir = pack_root / "commands"
    if os.path.lexists(commands_dir):
        resolved_cmds = resolve_contained(pack_root, commands_dir)
        if resolved_cmds is None:
            notices.append(PluginNotice(
                code="security:containment",
                pack=prefix,
                path=commands_dir,
                message=f"Rejected commands directory {commands_dir}: escapes pack root {pack_root}.",
                severity="error",
            ))
        elif resolved_cmds.is_dir():
            for entry in sorted(commands_dir.iterdir(), key=lambda p: p.name.casefold()):
                if entry.name.startswith(".") or entry.suffix.lower() != ".md":
                    continue
                resolved_md = resolve_contained(pack_root, entry)
                if resolved_md is None:
                    notices.append(PluginNotice(
                        code="security:containment",
                        pack=prefix,
                        path=entry,
                        message=f"Rejected command file {entry}: escapes pack root {pack_root}.",
                        severity="error",
                    ))
                    continue
                if not resolved_md.is_file():
                    continue
                try:
                    raw_text = resolved_md.read_text(encoding="utf-8-sig", errors="replace")
                except OSError as exc:
                    notices.append(PluginNotice(
                        code="error", pack=prefix, path=resolved_md,
                        message=f"Could not read {resolved_md}: {exc}", severity="error",
                    ))
                    continue
                meta = parse_simple_frontmatter(raw_text)
                body = strip_frontmatter(raw_text).strip()
                item_name = (meta.get("name") or entry.stem).strip()
                if not valid_plugin_item_name(item_name):
                    notices.append(PluginNotice(
                        code="warning", pack=prefix, path=resolved_md,
                        message=f"Skipped command {item_name!r} in {prefix!r}: invalid item name.",
                        severity="warning",
                    ))
                    continue
                desc = meta.get("description", "").strip() or _fallback_command_description(body)
                if not desc:
                    notices.append(PluginNotice(
                        code="warning", pack=prefix, path=resolved_md,
                        message=f"Skipped command {item_name!r} in {prefix!r}: missing description.",
                        severity="warning",
                    ))
                    continue
                qualified = f"{prefix}:{item_name}"
                if not valid_plugin_qualified_name(qualified):
                    continue
                fold = item_name.casefold()
                if fold in seen_folds:
                    prev = seen_folds[fold]
                    reason = (
                        f"skills/{prev.item_name} wins over commands/{entry.name}"
                        if prev.asset_kind == "skill"
                        else f"command {prev.qualified_name!r} already registered"
                    )
                    notices.append(PluginNotice(
                        code="collision", pack=prefix, path=resolved_md,
                        message=f"Collision in {prefix!r}: skipped {qualified!r} ({reason}).",
                        severity="warning",
                    ))
                    continue
                platforms = _parse_platforms(meta.get("platforms", ""), resolved_md, prefix, notices)
                tools = tuple(_frontmatter_list(meta.get("requires-tools") or meta.get("requires_tools", "")))
                asset = PluginSkillAsset(
                    qualified_name=qualified,
                    prefix=prefix,
                    item_name=item_name,
                    description=desc,
                    path=resolved_md,
                    pack_root=pack_root.resolve(),
                    asset_kind="command",
                    platforms=platforms,
                    requires_tools=tools,
                )
                seen_folds[fold] = asset
                assets.append(asset)

    return tuple(assets)


def _load_pack_agents(
    pack_root: Path,
    prefix: str,
    notices: list[PluginNotice],
) -> tuple[PluginAgentAsset, ...]:
    assets: list[PluginAgentAsset] = []
    seen_folds: dict[str, PluginAgentAsset] = {}

    agents_dir = pack_root / "agents"
    if not os.path.lexists(agents_dir):
        return ()
    resolved_agents = resolve_contained(pack_root, agents_dir)
    if resolved_agents is None:
        notices.append(PluginNotice(
            code="security:containment",
            pack=prefix,
            path=agents_dir,
            message=f"Rejected agents directory {agents_dir}: escapes pack root {pack_root}.",
            severity="error",
        ))
        return ()
    if not resolved_agents.is_dir():
        return ()

    for entry in sorted(agents_dir.iterdir(), key=lambda p: p.name.casefold()):
        if entry.name.startswith(".") or entry.suffix.lower() != ".md":
            continue
        resolved_md = resolve_contained(pack_root, entry)
        if resolved_md is None:
            notices.append(PluginNotice(
                code="security:containment",
                pack=prefix,
                path=entry,
                message=f"Rejected agent file {entry}: escapes pack root {pack_root}.",
                severity="error",
            ))
            continue
        if not resolved_md.is_file():
            continue
        try:
            raw_text = resolved_md.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            notices.append(PluginNotice(
                code="error", pack=prefix, path=resolved_md,
                message=f"Could not read {resolved_md}: {exc}", severity="error",
            ))
            continue
        meta = parse_simple_frontmatter(raw_text)
        item_name = (meta.get("name") or entry.stem).strip()
        desc = meta.get("description", "").strip()
        if not item_name or not desc:
            notices.append(PluginNotice(
                code="warning", pack=prefix, path=resolved_md,
                message=f"Skipped agent {resolved_md.name} in {prefix!r}: missing name or description.",
                severity="warning",
            ))
            continue
        if not valid_plugin_item_name(item_name):
            notices.append(PluginNotice(
                code="warning", pack=prefix, path=resolved_md,
                message=f"Skipped agent {item_name!r} in {prefix!r}: invalid item name.",
                severity="warning",
            ))
            continue
        qualified = f"{prefix}:{item_name}"
        if not valid_plugin_qualified_name(qualified) or qualified.casefold() in _RESERVED_AGENT_NAMES_FOLDED:
            notices.append(PluginNotice(
                code="warning", pack=prefix, path=resolved_md,
                message=f"Skipped agent {qualified!r}: invalid or reserved agent name.",
                severity="warning",
            ))
            continue

        if unknown := sorted(set(meta) - _AGENT_KNOWN_FIELDS):
            notices.append(PluginNotice(
                code="warning", pack=prefix, path=resolved_md,
                message=f"{resolved_md}: unsupported agent frontmatter fields ignored: {', '.join(unknown)}.",
                severity="warning",
            ))

        mode = ""
        if meta.get("permissionMode"):
            try:
                mode = normalize_mode(meta["permissionMode"].strip())
            except ValueError as exc:
                notices.append(PluginNotice(
                    code="warning", pack=prefix, path=resolved_md,
                    message=f"{resolved_md}: ignored invalid permissionMode ({exc}).",
                    severity="warning",
                ))

        turns: int | None = None
        if meta.get("maxTurns"):
            try:
                turns = int(meta["maxTurns"])
                if turns < 1:
                    raise ValueError
            except ValueError:
                turns = None
                notices.append(PluginNotice(
                    code="warning", pack=prefix, path=resolved_md,
                    message=f"{resolved_md}: ignored invalid maxTurns ({meta['maxTurns']!r}).",
                    severity="warning",
                ))

        fold = item_name.casefold()
        if fold in seen_folds:
            prev = seen_folds[fold]
            notices.append(PluginNotice(
                code="collision", pack=prefix, path=resolved_md,
                message=(
                    f"Case-insensitive agent collision in {prefix!r}: {qualified!r} "
                    f"skipped because {prev.qualified_name!r} already registered."
                ),
                severity="warning",
            ))
            continue

        tools = _tool_list(meta.get("tools", ""))
        asset = PluginAgentAsset(
            qualified_name=qualified,
            prefix=prefix,
            item_name=item_name,
            description=desc,
            prompt=strip_frontmatter(raw_text).strip(),
            path=resolved_md,
            pack_root=pack_root.resolve(),
            tools=tools or None,
            disallowed_tools=_tool_list(meta.get("disallowedTools", "")),
            model=meta.get("model", "").strip(),
            permission_mode=mode,
            max_turns=turns,
        )
        seen_folds[fold] = asset
        assets.append(asset)

    return tuple(assets)


def load_plugin_pack(
    pack_root: Path,
    *,
    source: PluginSource,
    plugin_id: str = "",
    enabled: bool = True,
    removable: bool = False,
) -> tuple[PluginPack | None, list[PluginNotice]]:
    """Load a single Plugin Pack directory with strict containment and non-executable guarantees."""
    notices: list[PluginNotice] = []
    if not pack_root.is_dir():
        notices.append(PluginNotice(
            code="warning", path=pack_root,
            message=f"Skipped plugin path {pack_root}: directory does not exist.",
            severity="warning",
        ))
        return None, notices

    try:
        resolved_root = pack_root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        notices.append(PluginNotice(
            code="error", path=pack_root,
            message=f"Could not resolve plugin root {pack_root}: {exc}",
            severity="error",
        ))
        return None, notices

    manifest, manifest_path, manifest_notices = _load_manifest(resolved_root)
    notices.extend(manifest_notices)
    if manifest is None:
        return None, notices

    raw_prefix = manifest.get("name")
    prefix = raw_prefix.strip() if isinstance(raw_prefix, str) and raw_prefix.strip() else resolved_root.name
    if not valid_plugin_prefix(prefix):
        notices.append(PluginNotice(
            code="warning",
            pack=prefix,
            path=resolved_root,
            message=f"Skipped plugin pack at {resolved_root}: invalid prefix {prefix!r}.",
            severity="warning",
        ))
        return None, notices

    notices.extend(_check_manifest_declared_paths(resolved_root, prefix, manifest))
    notices.extend(_detect_executable_surfaces(resolved_root, prefix, manifest))
    skills = _load_pack_skills(resolved_root, prefix, notices)
    agents = _load_pack_agents(resolved_root, prefix, notices)

    if not enabled:
        notices.append(PluginNotice(
            code="skipped:disabled",
            pack=prefix,
            path=resolved_root,
            message=f"Plugin pack {prefix!r} is disabled in user settings.",
            severity="info",
        ))

    pack = PluginPack(
        prefix=prefix,
        root=resolved_root,
        source=source,
        plugin_id=plugin_id or prefix,
        name=str(manifest.get("name") or prefix),
        version=str(manifest.get("version") or ""),
        description=str(manifest.get("description") or ""),
        manifest_path=manifest_path,
        enabled=enabled,
        removable=removable,
        skills=skills,
        agents=agents,
        notices=tuple(notices),
    )
    return pack, notices


def discover_plugins(
    *,
    home: Path | None = None,
    plugin_paths: Sequence[str | Path] = (),
    disabled_plugins: Collection[str] = (),
    rejected_scope_paths: Sequence[tuple[str, Any]] = (),
) -> PluginDiscoveryResult:
    """Discover all user-global Plugin Packs in deterministic precedence order.

    Precedence (highest to lowest):
      1. ~/.penna/plugins/<dir>/
      2. User-scope `plugin_paths`
      3. ~/.claude/plugins/installed_plugins.json (user-scope records only)
    """
    all_notices: list[PluginNotice] = []
    disabled_folds = {d.strip().casefold() for d in disabled_plugins if isinstance(d, str) and d.strip()}

    for bad_scope, bad_raw in rejected_scope_paths:
        _, scope_notices = filter_plugin_paths_by_scope(bad_raw, scope=bad_scope, home=home)
        all_notices.extend(scope_notices)

    raw_candidates: list[tuple[Path, PluginSource, str, bool]] = []

    # 1. ~/.penna/plugins/<dir>/
    local_dir = default_plugins_dir(home)
    if local_dir.is_dir():
        for entry in sorted(local_dir.iterdir(), key=lambda p: p.name.casefold()):
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                raw_candidates.append((entry, "penna_plugins", entry.name, True))

    # 2. User-scope plugin_paths
    norm_paths, path_notices = filter_plugin_paths_by_scope(list(plugin_paths), scope="user", home=home)
    all_notices.extend(path_notices)
    for p in norm_paths:
        raw_candidates.append((p, "plugin_paths", p.name, False))

    # 3. ~/.claude/plugins/installed_plugins.json
    claude_candidates, claude_notices = _iter_claude_installed_candidates(home)
    all_notices.extend(claude_notices)
    for p, plugin_id in claude_candidates:
        raw_candidates.append((p, "claude_installed", plugin_id, False))

    packs: list[PluginPack] = []
    seen_roots: set[str] = set()
    seen_prefixes: dict[str, PluginPack] = {}
    skills: dict[str, PluginSkillAsset] = {}
    skill_folds: dict[str, PluginSkillAsset] = {}
    agents: dict[str, PluginAgentAsset] = {}
    agent_folds: dict[str, PluginAgentAsset] = {}

    for root, source, plugin_id, removable in raw_candidates:
        try:
            root_key = os.path.normcase(str(root.resolve(strict=True)))
        except (OSError, RuntimeError):
            all_notices.append(PluginNotice(
                code="warning",
                pack=plugin_id,
                path=root,
                message=f"Skipped plugin path {root}: directory does not exist.",
                severity="warning",
            ))
            continue
        if root_key in seen_roots:
            continue
        seen_roots.add(root_key)

        pack, pack_notices = load_plugin_pack(
            root,
            source=source,
            plugin_id=plugin_id,
            enabled=True,
            removable=removable,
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
            pack = PluginPack(
                prefix=pack.prefix,
                root=pack.root,
                source=pack.source,
                plugin_id=pack.plugin_id,
                name=pack.name,
                version=pack.version,
                description=pack.description,
                manifest_path=pack.manifest_path,
                enabled=False,
                removable=pack.removable,
                skills=pack.skills,
                agents=pack.agents,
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
) -> list[Path]:
    """Return existing plugin files/configs used for staleness checks."""
    out: list[Path] = []
    local_dir = default_plugins_dir(home)
    roots: list[Path] = []
    if local_dir.is_dir():
        for entry in sorted(local_dir.iterdir(), key=lambda p: p.name.casefold()):
            if not entry.name.startswith(".") and entry.is_dir():
                roots.append(entry)

    norm_paths, _ = filter_plugin_paths_by_scope(list(plugin_paths), scope="user", home=home)
    roots.extend(p for p in norm_paths if p.is_dir())

    user_home_dir = _effective_user_home(home)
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
        for rel in (Path(".claude-plugin") / "plugin.json", Path("plugin.json")):
            mf = root / rel
            if mf.is_file():
                out.append(mf)
        for sub_glob in ("skills/*/SKILL.md", "commands/*.md", "agents/*.md"):
            out.extend(sorted(p for p in root.glob(sub_glob) if p.is_file()))
    return out


# ---- Local pack install / remove helpers -------------------------------------------

def _clone_repo(url: str, into: Path) -> None:
    try:
        proc = subprocess.run(
            ["git", "clone", "--depth", "1", "--quiet", "--", url, str(into)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
    except FileNotFoundError:
        raise PluginInstallError("git is required to install a Plugin Pack from a git URL") from None
    except subprocess.TimeoutExpired:
        raise PluginInstallError(f"git clone {url} timed out after 300s") from None
    if proc.returncode != 0:
        raise PluginInstallError(f"git clone {url} failed: {(proc.stderr or proc.stdout).strip()}")


def _clear_readonly(
    func: Callable[..., Any],
    path: str,
    exc: BaseException | tuple[type[BaseException], BaseException, TracebackType | None],
) -> None:
    if func not in (os.unlink, os.remove, os.rmdir):
        raise exc[1] if isinstance(exc, tuple) else exc
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _remove_path(path: Path) -> None:
    if _is_link(path):
        try:
            path.unlink()
        except OSError:
            os.rmdir(path)
    elif path.is_dir():
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_clear_readonly)
            else:
                shutil.rmtree(path, onerror=_clear_readonly)
        except OSError:
            if not path.exists():
                raise
            os.rmdir(path)
    elif path.exists():
        path.unlink()


def _replace_pack_tree(src: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f".{target.name}.installing")
    retired = target.with_name(f".{target.name}.old")
    _remove_path(staging)

    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored = set(_IGNORED_COPY_NAMES(directory, names))
        for n in names:
            if _is_link(Path(directory, n)):
                ignored.add(n)
        return ignored

    shutil.copytree(src, staging, ignore=_ignore)
    if target.exists() or _is_link(target):
        _remove_path(retired)
        target.rename(retired)
        staging.rename(target)
        try:
            _remove_path(retired)
        except OSError:
            pass
    else:
        staging.rename(target)


def _install_from_dir(src_root: Path, plugins_dir: Path, *, force: bool) -> PluginPack:
    pack, notices = load_plugin_pack(src_root, source="penna_plugins", removable=True)
    if pack is None:
        detail = "; ".join(n.message for n in notices) or f"invalid plugin pack at {src_root}"
        raise PluginInstallError(detail)
    if not pack.skills and not pack.agents and pack.manifest_path is None:
        raise PluginInstallError(f"{src_root} does not contain a plugin manifest, skills, commands, or agents")

    plugins_dir.mkdir(parents=True, exist_ok=True)
    resolved_src = src_root.resolve()
    resolved_dest = plugins_dir.resolve()
    if resolved_dest.is_relative_to(resolved_src):
        raise PluginInstallError(f"Destination {plugins_dir} cannot be inside source directory {src_root}")

    existing_match = next(
        (
            entry
            for entry in plugins_dir.iterdir()
            if not entry.name.startswith(".") and entry.name.casefold() == pack.prefix.casefold()
        ),
        None,
    )
    target = existing_match if existing_match is not None else (plugins_dir / pack.prefix)
    if target.exists() and not _is_link(target) and target.resolve() == resolved_src:
        raise PluginInstallError(f"Plugin pack {pack.prefix!r} is already at its installed location")
    if (target.exists() or _is_link(target)) and not force:
        raise PluginInstallError(f"Plugin pack {pack.prefix!r} is already installed at {target} (use force=True to replace)")

    _replace_pack_tree(resolved_src, target)
    installed, installed_notices = load_plugin_pack(target, source="penna_plugins", removable=True)
    if installed is None:
        detail = "; ".join(n.message for n in installed_notices) or "installed pack failed validation"
        raise PluginInstallError(detail)
    return installed


def install_plugin_pack(source: str | Path, plugins_dir: Path, *, force: bool = False) -> PluginPack:
    """Install a declarative Plugin Pack from a local folder or git URL into `plugins_dir`."""
    raw = str(source).strip()
    if not raw:
        raise PluginInstallError("Plugin source path or URL cannot be empty")
    local = Path(raw).expanduser()
    if local.is_dir():
        return _install_from_dir(local.resolve(), plugins_dir, force=force)
    with tempfile.TemporaryDirectory(prefix="penna-plugin-", ignore_cleanup_errors=True) as tmp:
        url = f"https://github.com/{raw}" if _GITHUB_SHORTHAND_RX.fullmatch(raw) else raw
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        repo_name = tail[:-4] if tail.endswith(".git") else tail
        checkout_name = repo_name if valid_plugin_prefix(repo_name) else "plugin"
        checkout = Path(tmp) / checkout_name
        _clone_repo(url, checkout)
        return _install_from_dir(checkout, plugins_dir, force=force)


def remove_plugin_pack(prefix: str, plugins_dir: Path) -> bool:
    """Remove a locally installed Plugin Pack from `plugins_dir` with strict containment checks."""
    cleaned = prefix.strip()
    if not valid_plugin_prefix(cleaned):
        raise PluginInstallError(f"Invalid plugin prefix: {prefix!r}")
    if not plugins_dir.is_dir():
        return False
    resolved_dir = plugins_dir.resolve(strict=True)
    match = next(
        (
            entry
            for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.casefold())
            if not entry.name.startswith(".") and entry.name.casefold() == cleaned.casefold()
        ),
        None,
    )
    if match is None:
        return False
    # Containment guard: parent must resolve to plugins_dir; if target is a symlink/junction, remove the link only.
    if match.parent.resolve(strict=True) != resolved_dir:
        raise PluginInstallError(f"Refusing to remove path outside {plugins_dir}: {match}")
    if not _is_link(match):
        resolved_target = match.resolve(strict=True)
        if not resolved_target.is_relative_to(resolved_dir) or resolved_target == resolved_dir:
            raise PluginInstallError(f"Refusing to remove path outside {plugins_dir}: {match}")
    _remove_path(match)
    return True
