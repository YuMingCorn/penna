"""Local Plugin Pack installation, removal, enable/trust toggles, and exec-approval cleanup."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import Collection
from pathlib import Path
from typing import Any

from ...utils.file_lock import file_lock
from ...utils.temp_files import sibling_temp
from ..config import penna_home
from .loader import load_manifest, load_plugin_pack
from .marketplace import (
    async_clone_repo,
    clone_repo,
    normalize_git_url,
    resolve_marketplace_entry,
    temp_clone_dir,
    validate_git_url,
)
from .models import (
    PluginInstallError,
    PluginPack,
    is_link,
    remove_path,
    resolve_contained,
    valid_plugin_prefix,
)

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
        if target.exists() and not is_link(target) and target.resolve() == resolved_src:
            raise PluginInstallError(f"Plugin pack {pack.prefix!r} is already at its installed location")
        if (target.exists() or is_link(target)) and not force:
            raise PluginInstallError(f"Plugin pack {pack.prefix!r} is already installed at {target} (use force=True to replace)")
        replace_pack_tree(resolved_src, target)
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
            with temp_clone_dir("penna-plugin-") as tmp:
                checkout = tmp / (entry.name if valid_plugin_prefix(entry.name) else "plugin")
                clone_repo(entry.source_url, checkout)
                sub = (checkout / entry.source_path) if entry.source_path else checkout
                if resolve_contained(checkout, sub) is None or not sub.is_dir():
                    raise PluginInstallError(f"Marketplace entry {entry.name!r} path {entry.source_path!r} is invalid")
                return _install_from_dir(sub, plugins_dir, force=force)
        raise PluginInstallError(f"Marketplace entry {entry.name!r} has no installable source")
    local = Path(raw).expanduser()
    if local.is_dir():
        return _install_from_dir(local.resolve(), plugins_dir, force=force)
    with temp_clone_dir("penna-plugin-") as tmp:
        url = validate_git_url(normalize_git_url(raw))
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        repo_name = tail[:-4] if tail.endswith(".git") else tail
        checkout_name = repo_name if valid_plugin_prefix(repo_name) else "plugin"
        checkout = tmp / checkout_name
        clone_repo(url, checkout)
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
            with temp_clone_dir("penna-plugin-") as tmp:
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
    with temp_clone_dir("penna-plugin-") as tmp:
        url = validate_git_url(normalize_git_url(raw))
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        repo_name = tail[:-4] if tail.endswith(".git") else tail
        checkout_name = repo_name if valid_plugin_prefix(repo_name) else "plugin"
        checkout = tmp / checkout_name
        await async_clone_repo(url, checkout, timeout=timeout)
        return await asyncio.to_thread(_install_from_dir, checkout, plugins_dir, force=force)


def _revoke_approved_exec_in_file(settings_path: Path, target_keys_folded: set[str]) -> None:
    if not target_keys_folded or not settings_path.is_file():
        return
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
    from ..settings import set_plugin_disabled

    cleaned = str(prefix or "").strip()
    if not valid_plugin_prefix(cleaned):
        raise ValueError(f"Invalid plugin prefix: {prefix!r}")
    return set_plugin_disabled(cleaned, not enabled, home=home)


def set_plugin_exec_approved(prefix: str, approved: bool, *, home: Path | None = None) -> list[str]:
    """Approve or revoke bundled hooks/MCP execution for a Plugin Pack in user settings."""
    from ..settings import set_plugin_exec_approved as _set_exec_approved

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
        if not is_link(match):
            resolved_target = match.resolve(strict=True)
            if not resolved_target.is_relative_to(resolved_dir) or resolved_target == resolved_dir:
                raise PluginInstallError(f"Refusing to remove path outside {plugins_dir}: {match}")
            manifest, _, _ = load_manifest(resolved_target)
            if isinstance(manifest, dict) and isinstance(manifest.get("name"), str) and manifest["name"].strip():
                revoked_prefixes.add(manifest["name"].strip())
        remove_path(match)
    _sync_revoke_plugin_exec(revoked_prefixes, plugins_dir, home=home)
    return True
