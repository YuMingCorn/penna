"""Plugin Pack data models, constants, validation, and path-containment helpers."""

from __future__ import annotations

import os
import re
import shutil
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from penna.config.primitives import penna_home
from penna.context.frontmatter import AGENT_FOREIGN_KNOWN_FIELDS
from penna.utils.path_safety import clear_readonly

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

FOREIGN_KNOWN_FIELDS = AGENT_FOREIGN_KNOWN_FIELDS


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
    default_background: bool = False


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


def effective_user_home(home: Path | None = None) -> Path | None:
    if home is not None:
        return Path(home)
    try:
        return Path.home()
    except (RuntimeError, KeyError, OSError):
        return None


def is_link(path: Path) -> bool:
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
    base = effective_user_home(home) or penna_home(home)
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


def remove_path(path: Path) -> None:
    delays = (0.05, 0.1, 0.2, 0.25, 0.3)
    for attempt in range(len(delays) + 1):
        try:
            if is_link(path):
                try:
                    path.unlink()
                except OSError:
                    os.rmdir(path)
            elif path.is_dir():
                if sys.version_info >= (3, 12):
                    shutil.rmtree(path, onexc=clear_readonly)
                else:
                    shutil.rmtree(path, onerror=clear_readonly)
            elif path.exists():
                path.unlink()
            return
        except OSError:
            if not path.exists() and not is_link(path):
                return
            if attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


_IGNORED_COPY_NAMES = shutil.ignore_patterns(".git", "__pycache__")


def replace_pack_tree(src: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f".{target.name}.installing")
    retired = target.with_name(f".{target.name}.old")
    remove_path(staging)

    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored = set(_IGNORED_COPY_NAMES(directory, names))
        for n in names:
            if is_link(Path(directory, n)):
                ignored.add(n)
        return ignored

    retired_moved = False
    try:
        shutil.copytree(src, staging, ignore=_ignore)
        if target.exists() or is_link(target):
            remove_path(retired)
            target.rename(retired)
            retired_moved = True
            staging.rename(target)
            retired_moved = False
            try:
                remove_path(retired)
            except OSError:
                pass
        else:
            staging.rename(target)
    except BaseException:
        if retired_moved and (retired.exists() or is_link(retired)) and not (target.exists() or is_link(target)):
            try:
                retired.rename(target)
            except OSError:
                pass
        try:
            if staging.exists() or is_link(staging):
                remove_path(staging)
        except OSError:
            pass
        raise
