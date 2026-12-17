"""Global declarative Plugin Packs discovery, containment, and local pack management (ADR 0013).

Plugin Packs are a strictly user-global declarative distribution layer feeding Penna's
existing Skills and Named Agents surfaces under mandatory `<Prefix>:<name>` namespaces.
Executable surfaces (`hooks`, `mcpServers`) are never executed and always emit visible notices.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import TracebackType
from typing import Any, Literal

from ..permission.modes import normalize_mode
from ..tools.shell import spawn_tree
from ..utils.file_lock import file_lock
from .config import penna_home
from .frontmatter import parse_simple_frontmatter, strip_frontmatter

PluginSource = Literal["penna_plugins", "project_plugins", "plugin_paths", "claude_installed"]
PluginScope = Literal["user", "project"]
NoticeSeverity = Literal["info", "warning", "error"]
SkillAssetKind = Literal["skill", "command"]

MAX_PLUGIN_PREFIX_LEN = 64
PREFIX_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
ITEM_NAME_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
PLUGIN_QUALIFIED_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*:[A-Za-z0-9][A-Za-z0-9._-]*$")

_WINDOWS_RESERVED_DEVICE_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})

_ALLOWED_GIT_SCHEMES = ("https://", "http://", "ssh://")
_GIT_SCP_RX = re.compile(r"^git@[A-Za-z0-9][A-Za-z0-9._-]*:[^\s]+$")
_WIN_DRIVE_RX = re.compile(r"^[A-Za-z]:[\\/]")
_GITHUB_SHORTHAND_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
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
    scope: PluginScope = "user"
    skills: tuple[PluginSkillAsset, ...] = ()
    agents: tuple[PluginAgentAsset, ...] = ()
    notices: tuple[PluginNotice, ...] = ()
    has_hooks: bool = False
    has_mcp: bool = False
    hooks_approved: bool = False
    mcp_approved: bool = False
    hooks_config: dict[str, Any] = field(default_factory=dict)
    mcp_servers: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MarketplaceEntry:
    name: str
    marketplace: str
    description: str = ""
    version: str = ""
    source_url: str = ""
    source_path: str = ""
    local_root: Path | None = None


@dataclass(frozen=True)
class PluginMarketplace:
    name: str
    root: Path
    source: str = ""
    entries: tuple[MarketplaceEntry, ...] = ()
    error: str = ""


@dataclass(frozen=True)
class PluginDiscoveryResult:
    packs: tuple[PluginPack, ...] = ()
    skills: dict[str, PluginSkillAsset] = field(default_factory=dict)
    agents: dict[str, PluginAgentAsset] = field(default_factory=dict)
    notices: tuple[PluginNotice, ...] = ()


def valid_plugin_prefix(prefix: str) -> bool:
    if not isinstance(prefix, str) or not prefix or len(prefix) > MAX_PLUGIN_PREFIX_LEN:
        return False
    if prefix in (".", "..") or prefix.endswith(".") or not PREFIX_RX.fullmatch(prefix):
        return False
    stem = prefix.split(".", 1)[0].casefold()
    return stem not in _WINDOWS_RESERVED_DEVICE_NAMES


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
        if key not in manifest or manifest[key] is None:
            continue
        val = manifest[key]
        paths: list[str] = []
        if isinstance(val, str):
            if val.strip():
                paths.append(val.strip())
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    paths.append(item.strip())
                else:
                    notices.append(PluginNotice(
                        code="error",
                        pack=prefix,
                        path=pack_root,
                        message=f"Invalid manifest {key!r} entry {item!r}: expected non-empty path string.",
                        severity="error",
                    ))
        else:
            notices.append(PluginNotice(
                code="error",
                pack=prefix,
                path=pack_root,
                message=f"Invalid manifest {key!r}: expected path string or list of path strings, got {type(val).__name__}.",
                severity="error",
            ))
            continue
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


def _read_contained_json_dict(
    pack_root: Path,
    candidate: Path,
) -> tuple[dict[str, Any] | None, Literal["ok", "missing", "containment", "error"], str | None]:
    try:
        resolved_root = pack_root.resolve(strict=True)
        logical_cand = candidate.resolve(strict=False)
        lexically_outside = not logical_cand.is_relative_to(resolved_root)
    except (OSError, RuntimeError, ValueError):
        lexically_outside = True
    if lexically_outside:
        return None, "containment", f"escapes pack root {pack_root}"
    if not os.path.lexists(candidate):
        return None, "missing", f"file does not exist: {candidate}"
    resolved = resolve_contained(pack_root, candidate)
    if resolved is None:
        return None, "containment", f"resolves outside pack root {pack_root}"
    if not resolved.is_file():
        return None, "error", f"not a regular file: {resolved}"
    try:
        raw = json.loads(resolved.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        return None, "error", str(exc)
    if not isinstance(raw, dict):
        return None, "error", f"expected JSON object, got {type(raw).__name__}"
    return raw, "ok", None


def _load_json_contained(pack_root: Path, candidate: Path) -> dict[str, Any] | None:
    data, status, _ = _read_contained_json_dict(pack_root, candidate)
    return data if status == "ok" else None


def _extract_exec_surface_config(
    pack_root: Path,
    prefix: str,
    *,
    kind: Literal["hooks", "mcpServers"],
    default_file: Path,
    default_dir: Path | None,
    manifest_val: Any,
    notices: list[PluginNotice],
) -> tuple[bool, dict[str, Any], str, Path | None]:
    cfg: dict[str, Any] = {}
    has_surface = False
    src_label = ""
    src_path: Path | None = None

    if default_dir is not None and os.path.lexists(default_dir) and resolve_contained(pack_root, default_dir) is None:
        notices.append(PluginNotice(
            code="security:containment",
            pack=prefix,
            path=default_dir,
            message=f"Rejected {kind} directory {default_dir}: escapes pack root {pack_root}.",
            severity="error",
        ))
    elif os.path.lexists(default_file):
        parsed, status, err = _read_contained_json_dict(pack_root, default_file)
        if status == "containment":
            notices.append(PluginNotice(
                code="security:containment",
                pack=prefix,
                path=default_file,
                message=f"Rejected {kind} file {default_file}: {err}.",
                severity="error",
            ))
        elif status != "ok" or parsed is None:
            notices.append(PluginNotice(
                code="error",
                pack=prefix,
                path=default_file,
                message=f"Invalid {kind} file {default_file}: {err}",
                severity="error",
            ))
        else:
            if kind in parsed:
                inner = parsed[kind]
                if not isinstance(inner, dict):
                    notices.append(PluginNotice(
                        code="error",
                        pack=prefix,
                        path=default_file,
                        message=f"Invalid {kind} field in {default_file}: expected JSON object, got {type(inner).__name__}.",
                        severity="error",
                    ))
                elif inner:
                    cfg = dict(inner)
                    has_surface = True
                    src_label = str(default_file)
                    src_path = default_file
            elif parsed:
                cfg = dict(parsed)
                has_surface = True
                src_label = str(default_file)
                src_path = default_file

    if manifest_val is not None:
        if isinstance(manifest_val, dict):
            if kind in manifest_val and len(manifest_val) == 1:
                inner_m = manifest_val[kind]
                if not isinstance(inner_m, dict):
                    notices.append(PluginNotice(
                        code="error",
                        pack=prefix,
                        path=pack_root,
                        message=f"Invalid manifest {kind!r}: expected JSON object, got {type(inner_m).__name__}.",
                        severity="error",
                    ))
                elif inner_m and not has_surface:
                    cfg = dict(inner_m)
                    has_surface = True
                    src_label = f"manifest.{kind}"
            elif manifest_val and not has_surface:
                cfg = dict(manifest_val)
                has_surface = True
                src_label = f"manifest.{kind}"
        elif isinstance(manifest_val, str):
            raw_ref = manifest_val.strip()
            if raw_ref:
                cand = Path(raw_ref) if Path(raw_ref).is_absolute() else (pack_root / raw_ref)
                parsed, status, err = _read_contained_json_dict(pack_root, cand)
                if status == "containment":
                    notices.append(PluginNotice(
                        code="security:containment",
                        pack=prefix,
                        path=cand,
                        message=f"Rejected manifest {kind!r} path {raw_ref!r}: {err}.",
                        severity="error",
                    ))
                elif status != "ok" or parsed is None:
                    notices.append(PluginNotice(
                        code="error",
                        pack=prefix,
                        path=cand,
                        message=f"Invalid manifest {kind!r} file {raw_ref!r}: {err}",
                        severity="error",
                    ))
                else:
                    if kind in parsed:
                        inner_f = parsed[kind]
                        if not isinstance(inner_f, dict):
                            notices.append(PluginNotice(
                                code="error",
                                pack=prefix,
                                path=cand,
                                message=f"Invalid {kind} field in {cand}: expected JSON object, got {type(inner_f).__name__}.",
                                severity="error",
                            ))
                        elif inner_f and not has_surface:
                            cfg = dict(inner_f)
                            has_surface = True
                            src_label = f"manifest.{kind}"
                            src_path = cand
                    elif parsed and not has_surface:
                        cfg = dict(parsed)
                        has_surface = True
                        src_label = f"manifest.{kind}"
                        src_path = cand
        else:
            notices.append(PluginNotice(
                code="error",
                pack=prefix,
                path=pack_root,
                message=(
                    f"Invalid manifest {kind!r}: expected JSON object or file path string, "
                    f"got {type(manifest_val).__name__}."
                ),
                severity="error",
            ))

    return has_surface, cfg, src_label, src_path


def _detect_executable_surfaces(
    pack_root: Path,
    prefix: str,
    manifest: dict[str, Any],
    *,
    approved: bool = False,
) -> tuple[list[PluginNotice], bool, bool, dict[str, Any], dict[str, Any]]:
    notices: list[PluginNotice] = []

    has_hooks, hooks_cfg, hooks_src, hooks_path = _extract_exec_surface_config(
        pack_root,
        prefix,
        kind="hooks",
        default_file=pack_root / "hooks" / "hooks.json",
        default_dir=pack_root / "hooks",
        manifest_val=manifest.get("hooks"),
        notices=notices,
    )
    if has_hooks and not approved:
        notices.append(PluginNotice(
            code="skipped:hooks",
            pack=prefix,
            path=hooks_path,
            message=(
                f"Skipped executable hooks in plugin pack {prefix!r} ({hooks_src}); "
                f"hooks require explicit approval (/plugins trust {prefix})."
            ),
            severity="warning",
        ))

    has_mcp, mcp_cfg, mcp_src, mcp_path = _extract_exec_surface_config(
        pack_root,
        prefix,
        kind="mcpServers",
        default_file=pack_root / ".mcp.json",
        default_dir=None,
        manifest_val=manifest.get("mcpServers"),
        notices=notices,
    )
    if has_mcp and not approved:
        notices.append(PluginNotice(
            code="skipped:mcpServers",
            pack=prefix,
            path=mcp_path,
            message=(
                f"Skipped executable mcpServers in plugin pack {prefix!r} ({mcp_src}); "
                f"MCP servers require explicit approval (/plugins trust {prefix})."
            ),
            severity="warning",
        ))
    return notices, has_hooks, has_mcp, hooks_cfg, mcp_cfg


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


def _declared_dirs(pack_root: Path, manifest: dict[str, Any], key: str, defaults: tuple[str, ...]) -> list[Path]:
    raw = manifest.get(key)
    rels: list[str] = []
    if isinstance(raw, str) and raw.strip():
        rels.append(raw.strip())
    elif isinstance(raw, list):
        rels.extend(v.strip() for v in raw if isinstance(v, str) and v.strip())
    for d in defaults:
        if d not in rels:
            rels.append(d)
    out: list[Path] = []
    seen: set[str] = set()
    for rel in rels:
        cand = Path(rel) if Path(rel).is_absolute() else (pack_root / rel)
        k = os.path.normcase(str(cand))
        if k not in seen:
            seen.add(k)
            out.append(cand)
    return out


def _load_pack_skills(
    pack_root: Path,
    prefix: str,
    notices: list[PluginNotice],
    manifest: dict[str, Any] | None = None,
) -> tuple[PluginSkillAsset, ...]:
    assets: list[PluginSkillAsset] = []
    seen_folds: dict[str, PluginSkillAsset] = {}
    manifest = manifest or {}

    skill_roots = _declared_dirs(pack_root, manifest, "skills", ("skills", ".agents/skills", ".claude/skills"))
    for skills_dir in skill_roots:
        if not os.path.lexists(skills_dir):
            continue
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
            candidates: list[Path] = []
            if os.path.lexists(skills_dir / "SKILL.md"):
                candidates.append(skills_dir)
            for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name.casefold()):
                if entry.name.startswith("."):
                    continue
                candidates.append(entry)
            for entry in candidates:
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

    command_roots = _declared_dirs(pack_root, manifest, "commands", ("commands",))
    for commands_dir in command_roots:
        if not os.path.lexists(commands_dir):
            continue
        resolved_cmds = resolve_contained(pack_root, commands_dir)
        if resolved_cmds is None:
            notices.append(PluginNotice(
                code="security:containment",
                pack=prefix,
                path=commands_dir,
                message=f"Rejected commands directory {commands_dir}: escapes pack root {pack_root}.",
                severity="error",
            ))
            continue
        cmd_entries: list[Path]
        if resolved_cmds.is_dir():
            cmd_entries = sorted(commands_dir.iterdir(), key=lambda p: p.name.casefold())
        elif resolved_cmds.is_file() and resolved_cmds.suffix.lower() == ".md":
            cmd_entries = [commands_dir]
        else:
            continue
        for entry in cmd_entries:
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
    manifest: dict[str, Any] | None = None,
) -> tuple[PluginAgentAsset, ...]:
    assets: list[PluginAgentAsset] = []
    seen_folds: dict[str, PluginAgentAsset] = {}
    manifest = manifest or {}

    agent_dirs = _declared_dirs(pack_root, manifest, "agents", ("agents", ".claude/agents"))
    entries: list[Path] = []
    for agents_dir in agent_dirs:
        if not os.path.lexists(agents_dir):
            continue
        resolved_agents = resolve_contained(pack_root, agents_dir)
        if resolved_agents is None:
            notices.append(PluginNotice(
                code="security:containment",
                pack=prefix,
                path=agents_dir,
                message=f"Rejected agents directory {agents_dir}: escapes pack root {pack_root}.",
                severity="error",
            ))
            continue
        if not resolved_agents.is_dir():
            continue
        entries.extend(sorted(agents_dir.iterdir(), key=lambda p: p.name.casefold()))

    for entry in entries:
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
    scope: PluginScope = "user",
    exec_approved: bool = False,
) -> tuple[PluginPack | None, list[PluginNotice]]:
    """Load a single Plugin Pack directory with strict containment and trust-gated hooks/MCP."""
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
    if "name" in manifest and raw_prefix is not None and (not isinstance(raw_prefix, str) or not raw_prefix.strip()):
        notices.append(PluginNotice(
            code="error",
            pack=resolved_root.name,
            path=manifest_path or resolved_root,
            message=f"Invalid manifest 'name': expected non-empty string, got {type(raw_prefix).__name__}.",
            severity="error",
        ))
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

    for str_field in ("version", "description"):
        if str_field in manifest and manifest[str_field] is not None and not isinstance(manifest[str_field], str):
            notices.append(PluginNotice(
                code="error",
                pack=prefix,
                path=manifest_path or resolved_root,
                message=f"Invalid manifest {str_field!r}: expected string, got {type(manifest[str_field]).__name__}.",
                severity="error",
            ))
    if "author" in manifest and manifest["author"] is not None and not isinstance(manifest["author"], (str, dict)):
        notices.append(PluginNotice(
            code="error",
            pack=prefix,
            path=manifest_path or resolved_root,
            message=f"Invalid manifest 'author': expected string or object, got {type(manifest['author']).__name__}.",
            severity="error",
        ))

    notices.extend(_check_manifest_declared_paths(resolved_root, prefix, manifest))
    exec_notices, has_hooks, has_mcp, hooks_cfg, mcp_cfg = _detect_executable_surfaces(
        resolved_root, prefix, manifest, approved=exec_approved
    )
    notices.extend(exec_notices)
    skills = _load_pack_skills(resolved_root, prefix, notices, manifest=manifest)
    agents = _load_pack_agents(resolved_root, prefix, notices, manifest=manifest)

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
        name=raw_prefix.strip() if isinstance(raw_prefix, str) and raw_prefix.strip() else prefix,
        version=manifest["version"] if isinstance(manifest.get("version"), str) else "",
        description=manifest["description"] if isinstance(manifest.get("description"), str) else "",
        manifest_path=manifest_path,
        enabled=enabled,
        removable=removable,
        scope=scope,
        skills=skills,
        agents=agents,
        notices=tuple(notices),
        has_hooks=has_hooks,
        has_mcp=has_mcp,
        hooks_approved=has_hooks and exec_approved,
        mcp_approved=has_mcp and exec_approved,
        hooks_config=hooks_cfg if (has_hooks and exec_approved) else {},
        mcp_servers=mcp_cfg if (has_mcp and exec_approved) else {},
    )
    return pack, notices


def _is_exec_approved(
    prefix: str,
    scope: PluginScope,
    approved_folds: set[str],
    *,
    workdir: Path | None = None,
) -> bool:
    p_fold = prefix.casefold()
    if scope == "project":
        if f"project:{p_fold}" in approved_folds:
            return True
        if workdir is not None:
            try:
                wd_norm = os.path.normcase(str(Path(workdir).resolve())).casefold()
            except OSError:
                wd_norm = os.path.normcase(str(workdir)).casefold()
            if f"project:{wd_norm}:{p_fold}" in approved_folds:
                return True
        return False
    return p_fold in approved_folds or f"user:{p_fold}" in approved_folds


def _iter_contained_project_plugin_dirs(
    workdir: Path,
    *,
    notices: list[PluginNotice] | None = None,
) -> list[Path]:
    """Return contained `<workdir>/.penna/plugins/<dir>` directories, rejecting symlink/junction escapes."""
    proj_dir = Path(workdir) / ".penna" / "plugins"
    if not os.path.lexists(proj_dir):
        return []
    try:
        resolved_work = Path(workdir).resolve(strict=True)
        resolved_proj_dir = proj_dir.resolve(strict=True)
    except (OSError, RuntimeError):
        if notices is not None and _is_link(proj_dir):
            notices.append(PluginNotice(
                code="security:containment",
                path=proj_dir,
                message=f"Rejected project plugins directory {proj_dir}: broken link or cannot resolve.",
                severity="error",
            ))
        return []
    if not resolved_proj_dir.is_relative_to(resolved_work):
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
        if not (entry.is_dir() or _is_link(entry)):
            continue
        try:
            resolved_entry = entry.resolve(strict=True)
        except (OSError, RuntimeError):
            if notices is not None and _is_link(entry):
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
    rejected_scope_paths: Sequence[tuple[str, Any]] = (),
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

    # 2. <workdir>/.penna/plugins/<dir>/ (workspace-trust gated + strict containment)
    if workdir is not None:
        proj_dir = Path(workdir) / ".penna" / "plugins"
        if os.path.lexists(proj_dir):
            if trusted:
                for entry in _iter_contained_project_plugin_dirs(Path(workdir), notices=all_notices):
                    raw_candidates.append((entry, "project_plugins", entry.name, True, "project"))
            elif proj_dir.is_dir() or _is_link(proj_dir):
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

        # Never pre-approve by folder name / plugin_id; only check normalized pack.prefix with scope isolation.
        pack, pack_notices = load_plugin_pack(
            root,
            source=source,
            plugin_id=plugin_id,
            enabled=True,
            removable=removable,
            scope=scope,
            exec_approved=False,
        )
        if pack is None:
            all_notices.extend(pack_notices)
            continue
        if _is_exec_approved(pack.prefix, scope, approved_folds, workdir=workdir):
            pack, pack_notices = load_plugin_pack(
                root,
                source=source,
                plugin_id=plugin_id,
                enabled=True,
                removable=removable,
                scope=scope,
                exec_approved=True,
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


# ---- Local pack install / remove helpers -------------------------------------------

def _validate_git_url(raw: str) -> str:
    """Strictly validate remote git URLs against an explicit scheme whitelist."""
    cleaned = raw.strip()
    if not cleaned:
        raise PluginInstallError("Git source URL cannot be empty")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        raise PluginInstallError(f"Unsafe git source URL (control or whitespace characters): {raw!r}")
    if cleaned.startswith("-"):
        raise PluginInstallError(f"Rejected option-like git source URL: {raw!r}")
    low = cleaned.lower()
    if low.startswith(("file://", "ext::")) or "::" in low.split("/", 1)[0]:
        raise PluginInstallError(f"Disallowed git URL scheme: {raw!r}")
    if _WIN_DRIVE_RX.match(cleaned) or cleaned.startswith(("/", "\\")):
        raise PluginInstallError(f"Local filesystem path is not allowed as git URL: {raw!r}")
    if ".." in re.split(r"[/\\]", cleaned):
        raise PluginInstallError(f"Path traversal '..' is not allowed in git URL: {raw!r}")
    if low.startswith(_ALLOWED_GIT_SCHEMES):
        after_scheme = cleaned.split("://", 1)[1]
        host_part = after_scheme.split("/", 1)[0]
        if not host_part or host_part.startswith(("-", ".")):
            raise PluginInstallError(f"Invalid host in git URL: {raw!r}")
        return cleaned
    if _GIT_SCP_RX.fullmatch(cleaned):
        _, _, repo_part = cleaned.partition(":")
        if repo_part.startswith("-") or ".." in re.split(r"[/\\]", repo_part):
            raise PluginInstallError(f"Unsafe SCP-style git URL: {raw!r}")
        return cleaned
    raise PluginInstallError(
        f"Disallowed git source URL {raw!r}; only https://, http://, ssh://, and git@ are permitted"
    )


@contextmanager
def _temp_clone_dir(prefix: str) -> Iterator[Path]:
    """Create a temporary clone directory and always clean it up (including read-only .git objects)."""
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield tmp
    finally:
        try:
            _remove_path(tmp)
        except OSError:
            pass


def _clone_repo(url: str, into: Path) -> None:
    safe_url = _validate_git_url(url)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(
            ["git", "clone", "--depth", "1", "--quiet", "--", safe_url, str(into)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=300,
        )
    except FileNotFoundError:
        raise PluginInstallError("git is required to install a Plugin Pack from a git URL") from None
    except subprocess.TimeoutExpired:
        try:
            _remove_path(into)
        except OSError:
            pass
        raise PluginInstallError(f"git clone {safe_url} timed out after 300s") from None
    if proc.returncode != 0:
        try:
            _remove_path(into)
        except OSError:
            pass
        raise PluginInstallError(f"git clone {safe_url} failed: {(proc.stderr or proc.stdout).strip()}")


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
    delays = (0.05, 0.1, 0.2, 0.25, 0.3)
    for attempt in range(len(delays) + 1):
        try:
            if _is_link(path):
                try:
                    path.unlink()
                except OSError:
                    os.rmdir(path)
            elif path.is_dir():
                if sys.version_info >= (3, 12):
                    shutil.rmtree(path, onexc=_clear_readonly)
                else:
                    shutil.rmtree(path, onerror=_clear_readonly)
            elif path.exists():
                path.unlink()
            return
        except OSError:
            if not path.exists() and not _is_link(path):
                return
            if attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


async def async_clone_repo(url: str, into: Path, *, timeout: float = 120.0) -> None:
    """Non-blocking, cancellable git clone with process-tree termination and bounded timeout (ADR 0009/0013)."""
    safe_url = _validate_git_url(url)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc, tree = await spawn_tree(
            "git", "clone", "--depth", "1", "--quiet", "--", safe_url, str(into),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except FileNotFoundError:
        raise PluginInstallError("git is required to install a Plugin Pack from a git URL") from None

    async def _reap_after_kill() -> None:
        tree.kill()
        try:
            async with asyncio.timeout(2.0):
                await proc.wait()
        except (TimeoutError, OSError, asyncio.CancelledError):
            pass

    def _cleanup_partial() -> None:
        try:
            if into.exists() or _is_link(into):
                _remove_path(into)
        except OSError:
            pass

    try:
        async with asyncio.timeout(timeout):
            out_b, err_b = await proc.communicate()
    except asyncio.CancelledError:
        await _reap_after_kill()
        _cleanup_partial()
        raise
    except TimeoutError:
        await _reap_after_kill()
        _cleanup_partial()
        raise PluginInstallError(f"git clone {safe_url} timed out after {int(timeout)}s") from None
    finally:
        tree.kill()

    if proc.returncode != 0:
        _cleanup_partial()
        msg = (err_b or out_b).decode("utf-8", errors="replace").strip()
        raise PluginInstallError(f"git clone {safe_url} failed: {msg}")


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


def _normalize_plugin_hooks_dict(raw: dict[str, Any]) -> dict[str, Any]:
    raw_inner = raw.get("hooks")
    inner: dict[str, Any] = raw_inner if isinstance(raw_inner, dict) else raw
    normalized: dict[str, Any] = {}
    for event_name, groups in inner.items():
        if not isinstance(event_name, str):
            continue
        mapped = _CLAUDE_HOOK_EVENT_MAP.get(event_name, event_name)
        if mapped in normalized and isinstance(normalized[mapped], list) and isinstance(groups, list):
            normalized[mapped] = [*normalized[mapped], *groups]
        else:
            normalized[mapped] = groups
    return normalized


def approved_plugin_hooks(discovery: PluginDiscoveryResult) -> list[tuple[str, dict[str, Any]]]:
    """Return approved bundled hook configs as (source_label, hooks_dict) pairs."""
    out: list[tuple[str, dict[str, Any]]] = []
    for p in discovery.packs:
        if p.enabled and p.hooks_approved and p.hooks_config:
            out.append((f"plugin:{p.prefix}", _normalize_plugin_hooks_dict(p.hooks_config)))
    return out


def approved_plugin_mcp(discovery: PluginDiscoveryResult) -> dict[str, dict[str, Any]]:
    """Return approved bundled MCP server configs keyed by `<prefix>:<server_name>`."""
    out: dict[str, dict[str, Any]] = {}
    for p in discovery.packs:
        if p.enabled and p.mcp_approved and p.mcp_servers:
            for sname, cfg in p.mcp_servers.items():
                if isinstance(cfg, dict):
                    out[f"{p.prefix}:{sname}"] = dict(cfg)
    return out


# ---- Plugin Marketplaces (.claude-plugin/marketplace.json) -------------------------

def default_marketplaces_dir(home: Path | None = None) -> Path:
    return penna_home(home) / "marketplaces"


def _normalize_git_url(raw: str) -> str:
    cleaned = raw.strip()
    if _GITHUB_SHORTHAND_RX.fullmatch(cleaned):
        owner, repo = cleaned.split("/", 1)
        if owner not in (".", "..") and repo not in (".", ".."):
            return f"https://github.com/{cleaned}"
    return cleaned


def parse_marketplace_manifest(root: Path) -> tuple[str, tuple[MarketplaceEntry, ...]]:
    """Parse `.claude-plugin/marketplace.json` or `marketplace.json` inside a marketplace directory."""
    resolved = root.resolve(strict=True)
    manifest_path = next(
        (p for p in (resolved / ".claude-plugin" / "marketplace.json", resolved / "marketplace.json") if p.is_file()),
        None,
    )
    if manifest_path is None:
        raise PluginInstallError(f"No .claude-plugin/marketplace.json found in {root}")
    if resolve_contained(resolved, manifest_path) is None:
        raise PluginInstallError(f"Marketplace manifest escapes root: {manifest_path}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        raise PluginInstallError(f"Invalid marketplace.json in {root}: {exc}") from exc
    if not isinstance(data, dict):
        raise PluginInstallError(f"marketplace.json must be a JSON object in {root}")
    mname = str(data.get("name") or resolved.name).strip()
    if not valid_plugin_prefix(mname):
        raise PluginInstallError(f"Invalid marketplace name {mname!r}")
    raw_plugins = data.get("plugins") or []
    if not isinstance(raw_plugins, list):
        raise PluginInstallError(f"marketplace.json 'plugins' must be a list in {root}")
    entries: list[MarketplaceEntry] = []
    for item in raw_plugins:
        if not isinstance(item, dict):
            continue
        pname = str(item.get("name") or "").strip()
        if not valid_plugin_prefix(pname):
            continue
        desc = str(item.get("description") or "").strip()
        ver = str(item.get("version") or "").strip()
        src = item.get("source")
        src_url = ""
        src_path = ""
        local_root: Path | None = None
        if isinstance(src, str) and src.strip():
            s = src.strip()
            s_low = s.lower()
            if s_low.startswith(("http://", "https://", "git@", "ssh://")):
                src_url = _validate_git_url(s)
            elif s.startswith("-") or s_low.startswith(("file://", "ext::")) or "::" in s_low.split("/", 1)[0]:
                raise PluginInstallError(f"Rejected unsafe marketplace source URL for {pname!r}: {s!r}")
            else:
                cand = resolve_contained(resolved, resolved / s)
                if cand is not None and cand.is_dir():
                    local_root = cand
                    src_path = s
        elif isinstance(src, dict):
            stype = str(src.get("type") or src.get("source") or "").strip().lower()
            if stype == "github" and isinstance(src.get("repo"), str) and src["repo"].strip():
                src_url = _validate_git_url(_normalize_git_url(src["repo"]))
            elif isinstance(src.get("url"), str) and src["url"].strip():
                src_url = _validate_git_url(src["url"])
            elif stype in ("git", "url", "github"):
                raise PluginInstallError(f"Marketplace entry {pname!r} ({stype!r}) is missing a valid remote URL")
            if isinstance(src.get("path"), str) and src["path"].strip():
                src_path = src["path"].strip()
                if not src_url:
                    cand = resolve_contained(resolved, resolved / src_path)
                    if cand is not None and cand.is_dir():
                        local_root = cand
        entries.append(MarketplaceEntry(
            name=pname,
            marketplace=mname,
            description=desc,
            version=ver,
            source_url=src_url,
            source_path=src_path,
            local_root=local_root,
        ))
    return mname, tuple(entries)


def list_marketplaces(home: Path | None = None) -> tuple[PluginMarketplace, ...]:
    """Cached-first read of installed local marketplaces under `~/.penna/marketplaces/`."""
    mdir = default_marketplaces_dir(home)
    if not mdir.is_dir():
        return ()
    out: list[PluginMarketplace] = []
    for entry in sorted(mdir.iterdir(), key=lambda p: p.name.casefold()):
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        meta_file = entry / ".penna-marketplace.json"
        source = ""
        if meta_file.is_file():
            try:
                meta_data = json.loads(meta_file.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, RecursionError):
                meta_data = None
            if isinstance(meta_data, dict):
                source = str(meta_data.get("source") or "")
        try:
            mname, items = parse_marketplace_manifest(entry)
            out.append(PluginMarketplace(name=mname, root=entry, source=source, entries=items))
        except PluginInstallError as exc:
            out.append(PluginMarketplace(name=entry.name, root=entry, source=source, error=str(exc)))
    return tuple(out)


def _install_marketplace_from_dir(src_dir: Path, source_label: str, *, home: Path | None, force: bool) -> PluginMarketplace:
    mname, _ = parse_marketplace_manifest(src_dir)
    mdir = default_marketplaces_dir(home)
    mdir.mkdir(parents=True, exist_ok=True)
    target = mdir / mname
    with file_lock(mdir / f".{mname.casefold()}.lock", 15.0):
        if (target.exists() or _is_link(target)) and not force:
            raise PluginInstallError(f"Marketplace {mname!r} is already installed (use --force to update)")
        _replace_pack_tree(src_dir.resolve(), target)
        try:
            (target / ".penna-marketplace.json").write_text(
                json.dumps({"source": source_label, "updated_at": time.time()}, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass
    mname2, entries = parse_marketplace_manifest(target)
    return PluginMarketplace(name=mname2, root=target, source=source_label, entries=entries)


def add_marketplace(source: str | Path, *, home: Path | None = None, force: bool = False) -> PluginMarketplace:
    raw = str(source).strip()
    if not raw:
        raise PluginInstallError("Marketplace source path or URL cannot be empty")
    local = Path(raw).expanduser()
    if local.is_dir():
        return _install_marketplace_from_dir(local.resolve(), str(local.resolve()), home=home, force=force)
    url = _validate_git_url(_normalize_git_url(raw))
    with _temp_clone_dir("penna-mkt-") as tmp:
        checkout = tmp / "marketplace"
        _clone_repo(url, checkout)
        return _install_marketplace_from_dir(checkout, url, home=home, force=force)


async def async_add_marketplace(
    source: str | Path,
    *,
    home: Path | None = None,
    force: bool = False,
    timeout: float = 120.0,
) -> PluginMarketplace:
    raw = str(source).strip()
    if not raw:
        raise PluginInstallError("Marketplace source path or URL cannot be empty")
    local = Path(raw).expanduser()
    if local.is_dir():
        return await asyncio.to_thread(_install_marketplace_from_dir, local.resolve(), str(local.resolve()), home=home, force=force)
    url = _validate_git_url(_normalize_git_url(raw))
    with _temp_clone_dir("penna-mkt-") as tmp:
        checkout = tmp / "marketplace"
        await async_clone_repo(url, checkout, timeout=timeout)
        return await asyncio.to_thread(_install_marketplace_from_dir, checkout, url, home=home, force=force)


def remove_marketplace(name: str, *, home: Path | None = None) -> bool:
    cleaned = name.strip()
    if not valid_plugin_prefix(cleaned):
        raise PluginInstallError(f"Invalid marketplace name: {name!r}")
    mdir = default_marketplaces_dir(home)
    if not mdir.is_dir():
        return False
    with file_lock(mdir / f".{cleaned.casefold()}.lock", 15.0):
        if not mdir.is_dir():
            return False
        match = next((e for e in mdir.iterdir() if not e.name.startswith(".") and e.name.casefold() == cleaned.casefold()), None)
        if match is None:
            return False
        _remove_path(match)
    return True


async def async_refresh_marketplaces(home: Path | None = None, *, timeout: float = 60.0) -> tuple[list[str], list[str]]:
    """Refresh all installed marketplaces in background without blocking the TUI."""
    refreshed: list[str] = []
    errors: list[str] = []
    for mkt in list_marketplaces(home):
        if not mkt.source:
            continue
        try:
            await async_add_marketplace(mkt.source, home=home, force=True, timeout=timeout)
            refreshed.append(mkt.name)
        except (PluginInstallError, OSError) as exc:
            errors.append(f"{mkt.name}: {exc}")
    return refreshed, errors


def resolve_marketplace_entry(spec: str, *, home: Path | None = None) -> MarketplaceEntry | None:
    """Resolve `<plugin>@<marketplace>` or an unambiguous `<plugin>` across cached marketplaces."""
    raw = spec.strip()
    if not raw or "://" in raw or raw.startswith(("/", ".", "~")):
        return None
    marketplaces = list_marketplaces(home)
    if "@" in raw and "/" not in raw:
        pname, _, mname = raw.partition("@")
        for m in marketplaces:
            if m.name.casefold() == mname.casefold():
                for e in m.entries:
                    if e.name.casefold() == pname.casefold():
                        return e
        raise PluginInstallError(f"Plugin {pname!r} not found in marketplace {mname!r}")
    if "/" not in raw and valid_plugin_prefix(raw):
        matches = [e for m in marketplaces for e in m.entries if e.name.casefold() == raw.casefold()]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(f"{e.name}@{e.marketplace}" for e in matches)
            raise PluginInstallError(f"Ambiguous plugin {raw!r}; specify one of: {names}")
    return None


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

    retired_moved = False
    try:
        shutil.copytree(src, staging, ignore=_ignore)
        if target.exists() or _is_link(target):
            _remove_path(retired)
            target.rename(retired)
            retired_moved = True
            staging.rename(target)
            retired_moved = False
            try:
                _remove_path(retired)
            except OSError:
                pass
        else:
            staging.rename(target)
    except BaseException:
        if retired_moved and (retired.exists() or _is_link(retired)) and not (target.exists() or _is_link(target)):
            try:
                retired.rename(target)
            except OSError:
                pass
        try:
            if staging.exists() or _is_link(staging):
                _remove_path(staging)
        except OSError:
            pass
        raise


def _install_from_dir(src_root: Path, plugins_dir: Path, *, force: bool) -> PluginPack:
    pack, notices = load_plugin_pack(src_root, source="penna_plugins", removable=True)
    if pack is None:
        detail = "; ".join(n.message for n in notices) or f"invalid plugin pack at {src_root}"
        raise PluginInstallError(detail)
    error_notices = [n for n in notices if n.severity == "error"]
    if error_notices:
        raise PluginInstallError("; ".join(n.message for n in error_notices))
    if not pack.skills and not pack.agents and pack.manifest_path is None:
        raise PluginInstallError(f"{src_root} does not contain a plugin manifest, skills, commands, or agents")

    plugins_dir.mkdir(parents=True, exist_ok=True)
    resolved_src = src_root.resolve()
    resolved_dest = plugins_dir.resolve()
    if resolved_dest.is_relative_to(resolved_src):
        raise PluginInstallError(f"Destination {plugins_dir} cannot be inside source directory {src_root}")

    with file_lock(plugins_dir / f".{pack.prefix.casefold()}.lock", 15.0):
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


def install_plugin_pack(source: str | Path, plugins_dir: Path, *, force: bool = False, home: Path | None = None) -> PluginPack:
    """Install a Plugin Pack from a marketplace spec, local folder, or git URL into `plugins_dir`."""
    raw = str(source).strip()
    if not raw:
        raise PluginInstallError("Plugin source path or URL cannot be empty")
    entry = resolve_marketplace_entry(raw, home=home)
    if entry is not None:
        if entry.local_root is not None:
            return _install_from_dir(entry.local_root, plugins_dir, force=force)
        if entry.source_url:
            with _temp_clone_dir("penna-plugin-") as tmp:
                checkout = tmp / (entry.name if valid_plugin_prefix(entry.name) else "plugin")
                _clone_repo(entry.source_url, checkout)
                sub = (checkout / entry.source_path) if entry.source_path else checkout
                if resolve_contained(checkout, sub) is None or not sub.is_dir():
                    raise PluginInstallError(f"Marketplace entry {entry.name!r} path {entry.source_path!r} is invalid")
                return _install_from_dir(sub, plugins_dir, force=force)
        raise PluginInstallError(f"Marketplace entry {entry.name!r} has no installable source")
    local = Path(raw).expanduser()
    if local.is_dir():
        return _install_from_dir(local.resolve(), plugins_dir, force=force)
    with _temp_clone_dir("penna-plugin-") as tmp:
        url = _validate_git_url(_normalize_git_url(raw))
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        repo_name = tail[:-4] if tail.endswith(".git") else tail
        checkout_name = repo_name if valid_plugin_prefix(repo_name) else "plugin"
        checkout = tmp / checkout_name
        _clone_repo(url, checkout)
        return _install_from_dir(checkout, plugins_dir, force=force)


async def async_install_plugin_pack(
    source: str | Path,
    plugins_dir: Path,
    *,
    force: bool = False,
    home: Path | None = None,
    timeout: float = 120.0,
) -> PluginPack:
    """Non-blocking, cancellable Plugin Pack installation supporting marketplace specs and git URLs."""
    raw = str(source).strip()
    if not raw:
        raise PluginInstallError("Plugin source path or URL cannot be empty")
    entry = resolve_marketplace_entry(raw, home=home)
    if entry is not None:
        if entry.local_root is not None:
            return await asyncio.to_thread(_install_from_dir, entry.local_root, plugins_dir, force=force)
        if entry.source_url:
            with _temp_clone_dir("penna-plugin-") as tmp:
                checkout = tmp / (entry.name if valid_plugin_prefix(entry.name) else "plugin")
                await async_clone_repo(entry.source_url, checkout, timeout=timeout)
                sub = (checkout / entry.source_path) if entry.source_path else checkout
                if resolve_contained(checkout, sub) is None or not sub.is_dir():
                    raise PluginInstallError(f"Marketplace entry {entry.name!r} path {entry.source_path!r} is invalid")
                return await asyncio.to_thread(_install_from_dir, sub, plugins_dir, force=force)
        raise PluginInstallError(f"Marketplace entry {entry.name!r} has no installable source")
    local = Path(raw).expanduser()
    if local.is_dir():
        return await asyncio.to_thread(_install_from_dir, local.resolve(), plugins_dir, force=force)
    with _temp_clone_dir("penna-plugin-") as tmp:
        url = _validate_git_url(_normalize_git_url(raw))
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        repo_name = tail[:-4] if tail.endswith(".git") else tail
        checkout_name = repo_name if valid_plugin_prefix(repo_name) else "plugin"
        checkout = tmp / checkout_name
        await async_clone_repo(url, checkout, timeout=timeout)
        return await asyncio.to_thread(_install_from_dir, checkout, plugins_dir, force=force)


def _revoke_approved_exec_in_file(settings_path: Path, target_keys_folded: set[str]) -> None:
    if not target_keys_folded or not settings_path.is_file():
        return
    from ..utils.temp_files import sibling_temp

    with file_lock(settings_path.with_name(f"{settings_path.name}.lock"), 10.0):
        if not settings_path.is_file():
            return
        raw_data = json.loads(settings_path.read_text(encoding="utf-8-sig") or "{}")
        if not isinstance(raw_data, dict):
            return
        approved_raw = raw_data.get("approvedPluginExec")
        if not isinstance(approved_raw, list):
            return
        kept: list[Any] = []
        changed = False
        for item in approved_raw:
            if isinstance(item, str) and item.strip().casefold() in target_keys_folded:
                changed = True
                continue
            kept.append(item)
        if not changed:
            return
        if kept:
            raw_data["approvedPluginExec"] = kept
        else:
            del raw_data["approvedPluginExec"]
        tmp = sibling_temp(settings_path.parent, ".tmp")
        try:
            tmp.write_text(json.dumps(raw_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, settings_path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise


def _sync_revoke_plugin_exec(prefixes: Collection[str], plugins_dir: Path, *, home: Path | None = None) -> None:
    """Best-effort removal of uninstalled plugin prefixes from user settings' `approvedPluginExec`."""
    try:
        resolved_plugins = plugins_dir.resolve()
        user_penna = penna_home(home)
        try:
            resolved_user_plugins = (user_penna / "plugins").resolve()
        except OSError:
            resolved_user_plugins = user_penna / "plugins"
        is_user_plugins_dir = os.path.normcase(str(resolved_plugins)) == os.path.normcase(str(resolved_user_plugins))

        proj_wd_norm = ""
        if not is_user_plugins_dir and resolved_plugins.parent.name == ".penna":
            proj_wd_norm = os.path.normcase(str(resolved_plugins.parent.parent)).casefold()

        def _keys_for(as_user_dir: bool) -> set[str]:
            keys: set[str] = set()
            for p in prefixes:
                pf = p.strip().casefold()
                if not pf:
                    continue
                if as_user_dir:
                    keys.add(pf)
                    keys.add(f"user:{pf}")
                else:
                    keys.add(f"project:{pf}")
                    if proj_wd_norm:
                        keys.add(f"project:{proj_wd_norm}:{pf}")
                    user_counterpart = (
                        resolved_user_plugins.is_dir()
                        and any(
                            not e.name.startswith(".") and e.name.casefold() == pf
                            for e in resolved_user_plugins.iterdir()
                        )
                    )
                    if not user_counterpart:
                        keys.add(pf)
            return keys

        targets: list[tuple[Path, bool]] = []
        user_settings_path = user_penna / "settings.json"
        if user_settings_path.is_file():
            targets.append((user_settings_path, is_user_plugins_dir))
        if home is None and not is_user_plugins_dir and resolved_plugins.parent.name == ".penna":
            sibling_settings = resolved_plugins.parent / "settings.json"
            if sibling_settings.is_file() and all(
                os.path.normcase(str(p.resolve())) != os.path.normcase(str(sibling_settings.resolve()))
                for p, _ in targets
            ):
                targets.append((sibling_settings, True))

        for sp, as_user_dir in targets:
            try:
                _revoke_approved_exec_in_file(sp, _keys_for(as_user_dir))
            except (OSError, ValueError, RecursionError, RuntimeError):
                continue
    except (OSError, ValueError, RecursionError, RuntimeError):
        return


def set_plugin_enabled(prefix: str, enabled: bool, *, home: Path | None = None) -> list[str]:
    """Enable or disable a Plugin Pack in user settings' `disabledPlugins`."""
    from .settings import set_plugin_disabled

    cleaned = str(prefix or "").strip()
    if not valid_plugin_prefix(cleaned):
        raise ValueError(f"Invalid plugin prefix: {prefix!r}")
    return set_plugin_disabled(cleaned, not enabled, home=home)


def set_plugin_exec_approved(prefix: str, approved: bool, *, home: Path | None = None) -> list[str]:
    """Approve or revoke bundled hooks/MCP execution for a Plugin Pack in user settings."""
    from .settings import set_plugin_exec_approved as _set_exec_approved

    cleaned = str(prefix or "").strip()
    if not valid_plugin_prefix(cleaned):
        raise ValueError(f"Invalid plugin prefix: {prefix!r}")
    return _set_exec_approved(cleaned, approved, home=home)


def remove_plugin_pack(prefix: str, plugins_dir: Path, *, home: Path | None = None) -> bool:
    """Remove a locally installed Plugin Pack from `plugins_dir` with locking, containment, and exec-approval cleanup."""
    cleaned = prefix.strip()
    if not valid_plugin_prefix(cleaned):
        raise PluginInstallError(f"Invalid plugin prefix: {prefix!r}")
    if not plugins_dir.is_dir():
        return False
    revoked_prefixes: set[str] = {cleaned}
    with file_lock(plugins_dir / f".{cleaned.casefold()}.lock", 15.0):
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
        revoked_prefixes.add(match.name)
        if not _is_link(match):
            resolved_target = match.resolve(strict=True)
            if not resolved_target.is_relative_to(resolved_dir) or resolved_target == resolved_dir:
                raise PluginInstallError(f"Refusing to remove path outside {plugins_dir}: {match}")
            manifest, _, _ = _load_manifest(resolved_target)
            if isinstance(manifest, dict) and isinstance(manifest.get("name"), str) and manifest["name"].strip():
                revoked_prefixes.add(manifest["name"].strip())
        _remove_path(match)
    _sync_revoke_plugin_exec(revoked_prefixes, plugins_dir, home=home)
    return True
