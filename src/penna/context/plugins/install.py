"""Local Plugin Pack installation, update, removal, enable/trust toggles, and exec-approval cleanup."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from penna.config.primitives import penna_home
from penna.context.plugins.loader import load_manifest, load_plugin_pack
from penna.context.plugins.marketplace import (
    async_clone_repo,
    async_refresh_marketplace,
    clone_repo,
    marketplace_name_for_spec,
    normalize_git_url,
    refresh_marketplace,
    resolve_marketplace_entry,
    temp_clone_dir,
    validate_git_url,
)
from penna.context.plugins.models import (
    PluginInstallError,
    PluginPack,
    remove_path,
    replace_pack_tree,
    resolve_contained,
    valid_plugin_prefix,
)
from penna.utils.file_lock import file_lock
from penna.utils.path_safety import is_link
from penna.utils.temp_files import sibling_temp

PLUGIN_META_NAME = ".penna-plugin-meta.json"
NEW_SESSION_NOTICE = "Start a new session to apply updated plugins."
_IGNORED_DIGEST_DIRS = frozenset({".git", "__pycache__"})
_IGNORED_DIGEST_FILES = frozenset({PLUGIN_META_NAME})

PluginUpdateStatus = Literal["updated", "unchanged", "skipped", "error"]


@dataclass(frozen=True)
class PluginUpdateOutcome:
    """Typed outcome for a single Plugin Pack update attempt."""

    prefix: str
    status: PluginUpdateStatus
    message: str = ""
    previous_version: str = ""
    new_version: str = ""
    source: str = ""
    hooks_changed: bool = False
    mcp_changed: bool = False
    exec_approval_revoked: bool = False
    requires_new_session: bool = False


@dataclass(frozen=True)
class PluginUpdateResult:
    """Aggregated outcome of updating one or all installed Plugin Packs."""

    outcomes: tuple[PluginUpdateOutcome, ...] = ()
    notice: str = ""

    @property
    def updated_count(self) -> int:
        return sum(1 for o in self.outcomes if o.status == "updated")

    @property
    def error_count(self) -> int:
        return sum(1 for o in self.outcomes if o.status == "error")

    @property
    def requires_new_session(self) -> bool:
        return any(o.requires_new_session for o in self.outcomes)


def _canonical_json_hash(payload: object) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _exec_surface_hashes(pack: PluginPack | None) -> tuple[str, str]:
    """Return deterministic (hooks_sha256, mcp_sha256) for a pack loaded with exec_approved=True."""
    if pack is None:
        return "", ""
    hooks_hash = _canonical_json_hash(pack.hooks_config) if pack.has_hooks else ""
    mcp_hash = _canonical_json_hash(pack.mcp_servers) if pack.has_mcp else ""
    return hooks_hash, mcp_hash


def _tree_digest(root: Path) -> str:
    """Compute a deterministic SHA-256 over relative paths and contents, skipping VCS/cache/meta files."""
    digest = hashlib.sha256()
    if not root.is_dir():
        return digest.hexdigest()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames if d not in _IGNORED_DIGEST_DIRS and not is_link(current / d)
        )
        for fname in sorted(filenames):
            if fname in _IGNORED_DIGEST_FILES:
                continue
            fpath = current / fname
            if is_link(fpath):
                continue
            rel = fpath.relative_to(root).as_posix()
            digest.update(rel.encode("utf-8"))
            digest.update(b"\0")
            try:
                digest.update(fpath.read_bytes())
            except OSError:
                continue
            digest.update(b"\0")
    return digest.hexdigest()


def _write_pack_meta(target: Path, source_label: str) -> None:
    cleaned = source_label.strip()
    if not cleaned:
        return
    meta_path = target / PLUGIN_META_NAME
    tmp = sibling_temp(target, ".meta.tmp")
    try:
        tmp.write_text(
            json.dumps({"source": cleaned, "updated_at": time.time()}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, meta_path)
    except OSError:
        tmp.unlink(missing_ok=True)


def _read_pack_meta_source(target: Path) -> str:
    meta_path = target / PLUGIN_META_NAME
    if not meta_path.is_file():
        return ""
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return ""
    if isinstance(data, dict):
        raw_source = data.get("source")
        if isinstance(raw_source, str):
            return raw_source.strip()
    return ""


def _validate_pack_dir(src_root: Path) -> PluginPack:
    pack, notices = load_plugin_pack(src_root, source="penna_plugins", removable=True, exec_approved=True)
    if pack is None:
        detail = "; ".join(n.message for n in notices) or f"invalid plugin pack at {src_root}"
        raise PluginInstallError(detail)
    error_notices = [n for n in notices if n.severity == "error"]
    if error_notices:
        raise PluginInstallError("; ".join(n.message for n in error_notices))
    if not pack.skills and not pack.agents and pack.manifest_path is None:
        raise PluginInstallError(f"{src_root} does not contain a plugin manifest, skills, commands, or agents")
    return pack


def _install_from_dir(
    src_root: Path,
    plugins_dir: Path,
    *,
    force: bool,
    source_label: str = "",
) -> PluginPack:
    pack = _validate_pack_dir(src_root)
    plugins_dir.mkdir(parents=True, exist_ok=True)
    resolved_src = src_root.resolve()
    resolved_dest = plugins_dir.resolve()
    if resolved_dest.is_relative_to(resolved_src):
        raise PluginInstallError(f"Destination {plugins_dir} cannot be inside source directory {src_root}")

    with file_lock(plugins_dir / f".{pack.prefix.casefold()}.lock", 15.0):
        existing_match = _find_installed_entry(plugins_dir, pack.prefix)
        target = existing_match if existing_match is not None else (plugins_dir / pack.prefix)
        if target.exists() and not is_link(target) and target.resolve() == resolved_src:
            raise PluginInstallError(f"Plugin pack {pack.prefix!r} is already at its installed location")
        if (target.exists() or is_link(target)) and not force:
            raise PluginInstallError(
                f"Plugin pack {pack.prefix!r} is already installed at {target} (use force=True to replace)"
            )
        replace_pack_tree(resolved_src, target)
        _write_pack_meta(target, source_label)
    installed, installed_notices = load_plugin_pack(target, source="penna_plugins", removable=True)
    if installed is None:
        detail = "; ".join(n.message for n in installed_notices) or "installed pack failed validation"
        raise PluginInstallError(detail)
    return installed


def _find_installed_entry(plugins_dir: Path, prefix: str) -> Path | None:
    if not plugins_dir.is_dir():
        return None
    target_fold = prefix.casefold()
    return next(
        (
            entry
            for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.casefold())
            if not entry.name.startswith(".") and entry.name.casefold() == target_fold
        ),
        None,
    )


def _install_from_marketplace_entry_sync(
    entry_name: str,
    source_url: str,
    source_path: str,
    local_root: Path | None,
    plugins_dir: Path,
    *,
    force: bool,
    source_label: str,
) -> PluginPack:
    if local_root is not None:
        return _install_from_dir(local_root, plugins_dir, force=force, source_label=source_label)
    if source_url:
        with temp_clone_dir("penna-plugin-") as tmp:
            checkout = tmp / (entry_name if valid_plugin_prefix(entry_name) else "plugin")
            clone_repo(source_url, checkout)
            sub = (checkout / source_path) if source_path else checkout
            if resolve_contained(checkout, sub) is None or not sub.is_dir():
                raise PluginInstallError(f"Marketplace entry {entry_name!r} path {source_path!r} is invalid")
            return _install_from_dir(sub, plugins_dir, force=force, source_label=source_label)
    raise PluginInstallError(f"Marketplace entry {entry_name!r} has no installable source")


def install_plugin_pack(
    source: str | Path,
    plugins_dir: Path,
    *,
    force: bool = False,
    home: Path | None = None,
) -> PluginPack:
    """Install a Plugin Pack from a marketplace spec, local folder, or git URL into `plugins_dir`."""
    raw = str(source).strip()
    if not raw:
        raise PluginInstallError("Plugin source path or URL cannot be empty")
    entry = resolve_marketplace_entry(raw, home=home)
    if entry is not None:
        label = f"{entry.name}@{entry.marketplace}"
        return _install_from_marketplace_entry_sync(
            entry.name,
            entry.source_url,
            entry.source_path,
            entry.local_root,
            plugins_dir,
            force=force,
            source_label=label,
        )
    local = Path(raw).expanduser()
    if local.is_dir():
        resolved_local = local.resolve()
        return _install_from_dir(resolved_local, plugins_dir, force=force, source_label=str(resolved_local))
    with temp_clone_dir("penna-plugin-") as tmp:
        url = validate_git_url(normalize_git_url(raw))
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        repo_name = tail[:-4] if tail.endswith(".git") else tail
        checkout_name = repo_name if valid_plugin_prefix(repo_name) else "plugin"
        checkout = tmp / checkout_name
        clone_repo(url, checkout)
        return _install_from_dir(checkout, plugins_dir, force=force, source_label=url)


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
        label = f"{entry.name}@{entry.marketplace}"
        if entry.local_root is not None:
            return await asyncio.to_thread(
                _install_from_dir, entry.local_root, plugins_dir, force=force, source_label=label
            )
        if entry.source_url:
            with temp_clone_dir("penna-plugin-") as tmp:
                checkout = tmp / (entry.name if valid_plugin_prefix(entry.name) else "plugin")
                await async_clone_repo(entry.source_url, checkout, timeout=timeout)
                sub = (checkout / entry.source_path) if entry.source_path else checkout
                if resolve_contained(checkout, sub) is None or not sub.is_dir():
                    raise PluginInstallError(f"Marketplace entry {entry.name!r} path {entry.source_path!r} is invalid")
                return await asyncio.to_thread(
                    _install_from_dir, sub, plugins_dir, force=force, source_label=label
                )
        raise PluginInstallError(f"Marketplace entry {entry.name!r} has no installable source")
    local = Path(raw).expanduser()
    if local.is_dir():
        resolved_local = local.resolve()
        return await asyncio.to_thread(
            _install_from_dir, resolved_local, plugins_dir, force=force, source_label=str(resolved_local)
        )
    with temp_clone_dir("penna-plugin-") as tmp:
        url = validate_git_url(normalize_git_url(raw))
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        repo_name = tail[:-4] if tail.endswith(".git") else tail
        checkout_name = repo_name if valid_plugin_prefix(repo_name) else "plugin"
        checkout = tmp / checkout_name
        await async_clone_repo(url, checkout, timeout=timeout)
        return await asyncio.to_thread(_install_from_dir, checkout, plugins_dir, force=force, source_label=url)


def _revoke_approved_exec_in_file(settings_path: Path, target_keys_folded: set[str]) -> bool:
    if not target_keys_folded or not settings_path.is_file():
        return False
    with file_lock(settings_path.with_name(f"{settings_path.name}.lock"), 10.0):
        if not settings_path.is_file():
            return False
        raw_data = json.loads(settings_path.read_text(encoding="utf-8-sig") or "{}")
        if not isinstance(raw_data, dict):
            return False
        approved_raw = raw_data.get("approvedPluginExec")
        if not isinstance(approved_raw, list):
            return False
        kept: list[object] = []
        changed = False
        for item in approved_raw:
            if isinstance(item, str) and item.strip().casefold() in target_keys_folded:
                changed = True
                continue
            kept.append(item)
        if not changed:
            return False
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
        return True


def _approval_keys_for(
    prefixes: Collection[str],
    *,
    as_user_dir: bool,
    proj_wd_norm: str,
    resolved_user_plugins: Path,
) -> set[str]:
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
            user_counterpart = resolved_user_plugins.is_dir() and any(
                not e.name.startswith(".") and e.name.casefold() == pf
                for e in resolved_user_plugins.iterdir()
            )
            if not user_counterpart:
                keys.add(pf)
    return keys


def _sync_revoke_plugin_exec(prefixes: Collection[str], plugins_dir: Path, *, home: Path | None = None) -> bool:
    """Best-effort removal of plugin prefixes from `approvedPluginExec`; returns True if any entry was removed."""
    revoked = False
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
                keys = _approval_keys_for(
                    prefixes,
                    as_user_dir=as_user_dir,
                    proj_wd_norm=proj_wd_norm,
                    resolved_user_plugins=resolved_user_plugins,
                )
                if _revoke_approved_exec_in_file(sp, keys):
                    revoked = True
            except (OSError, ValueError, RecursionError, RuntimeError):
                continue
    except (OSError, ValueError, RecursionError, RuntimeError):
        return revoked
    return revoked


def _resolve_update_source(
    target: Path,
    prefix: str,
    *,
    explicit_source: str | Path | None,
    home: Path | None,
) -> str:
    if explicit_source is not None and str(explicit_source).strip():
        return str(explicit_source).strip()
    recorded = _read_pack_meta_source(target)
    if recorded:
        return recorded
    try:
        entry = resolve_marketplace_entry(prefix, home=home)
    except PluginInstallError:
        return ""
    if entry is not None:
        return f"{entry.name}@{entry.marketplace}"
    return ""


def _apply_pack_update_from_dir(
    target: Path,
    src_root: Path,
    plugins_dir: Path,
    *,
    prefix: str,
    source_label: str,
    home: Path | None,
) -> PluginUpdateOutcome:
    new_pack = _validate_pack_dir(src_root)
    old_pack, _ = load_plugin_pack(target, source="penna_plugins", removable=True, exec_approved=True)
    old_prefix = old_pack.prefix if old_pack is not None else prefix
    old_version = old_pack.version if old_pack is not None else ""
    if new_pack.prefix.casefold() != old_prefix.casefold():
        raise PluginInstallError(
            f"Update source defines plugin prefix {new_pack.prefix!r}, expected {old_prefix!r}"
        )

    old_hooks_hash, old_mcp_hash = _exec_surface_hashes(old_pack)
    new_hooks_hash, new_mcp_hash = _exec_surface_hashes(new_pack)
    hooks_changed = old_hooks_hash != new_hooks_hash
    mcp_changed = old_mcp_hash != new_mcp_hash

    resolved_src = src_root.resolve()
    resolved_target = target.resolve()
    if resolved_src == resolved_target:
        return PluginUpdateOutcome(
            prefix=old_prefix,
            status="unchanged",
            previous_version=old_version,
            new_version=new_pack.version,
            source=source_label,
            message="Already at source location.",
        )

    if not hooks_changed and not mcp_changed and _tree_digest(resolved_src) == _tree_digest(resolved_target):
        _write_pack_meta(target, source_label)
        return PluginUpdateOutcome(
            prefix=old_prefix,
            status="unchanged",
            previous_version=old_version,
            new_version=new_pack.version,
            source=source_label,
            message="Already up to date.",
        )

    with file_lock(plugins_dir / f".{old_prefix.casefold()}.lock", 15.0):
        replace_pack_tree(resolved_src, target)
        _write_pack_meta(target, source_label)

    revoked = False
    if hooks_changed or mcp_changed:
        revoked = _sync_revoke_plugin_exec({old_prefix, target.name, new_pack.prefix}, plugins_dir, home=home)

    detail_parts = [f"Updated {old_prefix}"]
    if old_version and new_pack.version and old_version != new_pack.version:
        detail_parts.append(f"({old_version} -> {new_pack.version})")
    elif new_pack.version:
        detail_parts.append(f"(v{new_pack.version})")
    if revoked:
        detail_parts.append(f"— exec approval revoked (re-approve with /plugins trust {old_prefix})")
    elif hooks_changed or mcp_changed:
        detail_parts.append("— hooks/MCP changed (approval required before execution)")
    return PluginUpdateOutcome(
        prefix=old_prefix,
        status="updated",
        message=" ".join(detail_parts),
        previous_version=old_version,
        new_version=new_pack.version,
        source=source_label,
        hooks_changed=hooks_changed,
        mcp_changed=mcp_changed,
        exec_approval_revoked=revoked,
        requires_new_session=True,
    )


def _installed_pack_prefixes(plugins_dir: Path) -> list[str]:
    if not plugins_dir.is_dir():
        return []
    prefixes: list[str] = []
    for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.casefold()):
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        pack, _ = load_plugin_pack(entry, source="penna_plugins", removable=True)
        prefixes.append(pack.prefix if pack is not None else entry.name)
    return prefixes


def _ensure_marketplace_refreshed(
    spec: str,
    *,
    home: Path | None,
    refreshed: dict[str, str | None] | None,
) -> None:
    mkt_name = marketplace_name_for_spec(spec, home=home)
    if mkt_name is None:
        return
    key = mkt_name.casefold()
    if refreshed is not None and key in refreshed:
        err = refreshed[key]
        if err is not None:
            raise PluginInstallError(err)
        return
    try:
        refresh_marketplace(mkt_name, home=home)
    except (PluginInstallError, ValueError, OSError) as exc:
        msg = f"Failed to refresh marketplace {mkt_name!r}: {exc}"
        if refreshed is not None:
            refreshed[key] = msg
        raise PluginInstallError(msg) from exc
    if refreshed is not None:
        refreshed[key] = None


async def _async_ensure_marketplace_refreshed(
    spec: str,
    *,
    home: Path | None,
    timeout: float,
    refreshed: dict[str, str | None] | None,
) -> None:
    mkt_name = await asyncio.to_thread(marketplace_name_for_spec, spec, home=home)
    if mkt_name is None:
        return
    key = mkt_name.casefold()
    if refreshed is not None and key in refreshed:
        err = refreshed[key]
        if err is not None:
            raise PluginInstallError(err)
        return
    try:
        await async_refresh_marketplace(mkt_name, home=home, timeout=timeout)
    except (PluginInstallError, ValueError, OSError) as exc:
        msg = f"Failed to refresh marketplace {mkt_name!r}: {exc}"
        if refreshed is not None:
            refreshed[key] = msg
        raise PluginInstallError(msg) from exc
    if refreshed is not None:
        refreshed[key] = None


def _update_plugin_impl(
    prefix: str,
    plugins_dir: Path,
    *,
    source: str | Path | None = None,
    home: Path | None = None,
    refreshed: dict[str, str | None] | None = None,
) -> PluginUpdateOutcome:
    cleaned = prefix.strip()
    if not valid_plugin_prefix(cleaned):
        raise PluginInstallError(f"Invalid plugin prefix: {prefix!r}")
    target = _find_installed_entry(plugins_dir, cleaned)
    if target is None:
        return PluginUpdateOutcome(
            prefix=cleaned,
            status="error",
            message=f"Plugin pack {cleaned!r} is not installed in {plugins_dir}.",
        )
    resolved_src_spec = _resolve_update_source(target, cleaned, explicit_source=source, home=home)
    if not resolved_src_spec:
        return PluginUpdateOutcome(
            prefix=cleaned,
            status="skipped",
            message=f"No recorded source or marketplace entry for {cleaned!r}; reinstall or pass an explicit source.",
        )

    try:
        _ensure_marketplace_refreshed(resolved_src_spec, home=home, refreshed=refreshed)
        entry = resolve_marketplace_entry(resolved_src_spec, home=home)
        if entry is not None:
            label = f"{entry.name}@{entry.marketplace}"
            if entry.local_root is not None:
                return _apply_pack_update_from_dir(
                    target, entry.local_root, plugins_dir, prefix=cleaned, source_label=label, home=home
                )
            if entry.source_url:
                with temp_clone_dir("penna-plugin-upd-") as tmp:
                    checkout = tmp / (entry.name if valid_plugin_prefix(entry.name) else "plugin")
                    clone_repo(entry.source_url, checkout)
                    sub = (checkout / entry.source_path) if entry.source_path else checkout
                    if resolve_contained(checkout, sub) is None or not sub.is_dir():
                        raise PluginInstallError(
                            f"Marketplace entry {entry.name!r} path {entry.source_path!r} is invalid"
                        )
                    return _apply_pack_update_from_dir(
                        target, sub, plugins_dir, prefix=cleaned, source_label=label, home=home
                    )
            raise PluginInstallError(f"Marketplace entry {entry.name!r} has no installable source")
        local = Path(resolved_src_spec).expanduser()
        if local.is_dir():
            resolved_local = local.resolve()
            return _apply_pack_update_from_dir(
                target, resolved_local, plugins_dir, prefix=cleaned, source_label=str(resolved_local), home=home
            )
        with temp_clone_dir("penna-plugin-upd-") as tmp:
            url = validate_git_url(normalize_git_url(resolved_src_spec))
            checkout = tmp / (cleaned if valid_plugin_prefix(cleaned) else "plugin")
            clone_repo(url, checkout)
            return _apply_pack_update_from_dir(
                target, checkout, plugins_dir, prefix=cleaned, source_label=url, home=home
            )
    except (PluginInstallError, ValueError, OSError) as exc:
        return PluginUpdateOutcome(prefix=cleaned, status="error", source=resolved_src_spec, message=str(exc))


def update_plugin(
    prefix: str,
    plugins_dir: Path,
    *,
    source: str | Path | None = None,
    home: Path | None = None,
) -> PluginUpdateOutcome:
    """Atomically update a single installed Plugin Pack, revoking exec approval if hooks/MCP change."""
    return _update_plugin_impl(prefix, plugins_dir, source=source, home=home)


async def _async_update_plugin_impl(
    prefix: str,
    plugins_dir: Path,
    *,
    source: str | Path | None = None,
    home: Path | None = None,
    timeout: float = 120.0,
    refreshed: dict[str, str | None] | None = None,
) -> PluginUpdateOutcome:
    cleaned = prefix.strip()
    if not valid_plugin_prefix(cleaned):
        raise PluginInstallError(f"Invalid plugin prefix: {prefix!r}")
    target = await asyncio.to_thread(_find_installed_entry, plugins_dir, cleaned)
    if target is None:
        return PluginUpdateOutcome(
            prefix=cleaned,
            status="error",
            message=f"Plugin pack {cleaned!r} is not installed in {plugins_dir}.",
        )
    resolved_src_spec = await asyncio.to_thread(
        _resolve_update_source, target, cleaned, explicit_source=source, home=home
    )
    if not resolved_src_spec:
        return PluginUpdateOutcome(
            prefix=cleaned,
            status="skipped",
            message=f"No recorded source or marketplace entry for {cleaned!r}; reinstall or pass an explicit source.",
        )

    try:
        await _async_ensure_marketplace_refreshed(
            resolved_src_spec, home=home, timeout=timeout, refreshed=refreshed
        )
        entry = await asyncio.to_thread(resolve_marketplace_entry, resolved_src_spec, home=home)
        if entry is not None:
            label = f"{entry.name}@{entry.marketplace}"
            if entry.local_root is not None:
                return await asyncio.to_thread(
                    _apply_pack_update_from_dir,
                    target,
                    entry.local_root,
                    plugins_dir,
                    prefix=cleaned,
                    source_label=label,
                    home=home,
                )
            if entry.source_url:
                with temp_clone_dir("penna-plugin-upd-") as tmp:
                    checkout = tmp / (entry.name if valid_plugin_prefix(entry.name) else "plugin")
                    await async_clone_repo(entry.source_url, checkout, timeout=timeout)
                    sub = (checkout / entry.source_path) if entry.source_path else checkout
                    if resolve_contained(checkout, sub) is None or not sub.is_dir():
                        raise PluginInstallError(
                            f"Marketplace entry {entry.name!r} path {entry.source_path!r} is invalid"
                        )
                    return await asyncio.to_thread(
                        _apply_pack_update_from_dir,
                        target,
                        sub,
                        plugins_dir,
                        prefix=cleaned,
                        source_label=label,
                        home=home,
                    )
            raise PluginInstallError(f"Marketplace entry {entry.name!r} has no installable source")
        local = Path(resolved_src_spec).expanduser()
        if local.is_dir():
            resolved_local = local.resolve()
            return await asyncio.to_thread(
                _apply_pack_update_from_dir,
                target,
                resolved_local,
                plugins_dir,
                prefix=cleaned,
                source_label=str(resolved_local),
                home=home,
            )
        with temp_clone_dir("penna-plugin-upd-") as tmp:
            url = validate_git_url(normalize_git_url(resolved_src_spec))
            checkout = tmp / (cleaned if valid_plugin_prefix(cleaned) else "plugin")
            await async_clone_repo(url, checkout, timeout=timeout)
            return await asyncio.to_thread(
                _apply_pack_update_from_dir,
                target,
                checkout,
                plugins_dir,
                prefix=cleaned,
                source_label=url,
                home=home,
            )
    except (PluginInstallError, ValueError, OSError) as exc:
        return PluginUpdateOutcome(prefix=cleaned, status="error", source=resolved_src_spec, message=str(exc))


async def async_update_plugin(
    prefix: str,
    plugins_dir: Path,
    *,
    source: str | Path | None = None,
    home: Path | None = None,
    timeout: float = 120.0,
) -> PluginUpdateOutcome:
    """Non-blocking, cancellable update for a single installed Plugin Pack (ADR 0006)."""
    return await _async_update_plugin_impl(prefix, plugins_dir, source=source, home=home, timeout=timeout)


def update_all_plugins(plugins_dir: Path, *, home: Path | None = None) -> PluginUpdateResult:
    """Synchronously update all installed Plugin Packs in `plugins_dir`."""
    refreshed: dict[str, str | None] = {}
    outcomes = tuple(
        _update_plugin_impl(prefix, plugins_dir, home=home, refreshed=refreshed)
        for prefix in _installed_pack_prefixes(plugins_dir)
    )
    notice = NEW_SESSION_NOTICE if any(o.requires_new_session for o in outcomes) else ""
    return PluginUpdateResult(outcomes=outcomes, notice=notice)


async def async_update_all_plugins(
    plugins_dir: Path,
    *,
    home: Path | None = None,
    timeout: float = 120.0,
) -> PluginUpdateResult:
    """Asynchronously update all installed Plugin Packs in `plugins_dir` (ADR 0006)."""
    prefixes = await asyncio.to_thread(_installed_pack_prefixes, plugins_dir)
    refreshed: dict[str, str | None] = {}
    outcomes = [
        await _async_update_plugin_impl(prefix, plugins_dir, home=home, timeout=timeout, refreshed=refreshed)
        for prefix in prefixes
    ]
    notice = NEW_SESSION_NOTICE if any(o.requires_new_session for o in outcomes) else ""
    return PluginUpdateResult(outcomes=tuple(outcomes), notice=notice)


def set_plugin_enabled(prefix: str, enabled: bool, *, home: Path | None = None) -> list[str]:
    """Enable or disable a Plugin Pack in user settings' `disabledPlugins`."""
    from penna.context.settings import set_plugin_disabled

    cleaned = str(prefix or "").strip()
    if not valid_plugin_prefix(cleaned):
        raise ValueError(f"Invalid plugin prefix: {prefix!r}")
    return set_plugin_disabled(cleaned, not enabled, home=home)


def set_plugin_exec_approved(prefix: str, approved: bool, *, home: Path | None = None) -> list[str]:
    """Approve or revoke bundled hooks/MCP execution for a Plugin Pack in user settings."""
    from penna.context import settings as settings_mod

    return settings_mod.set_plugin_exec_approved(prefix, approved, home=home)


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
        match = _find_installed_entry(plugins_dir, cleaned)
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
            if isinstance(manifest, dict):
                raw_name = manifest.get("name")
                if isinstance(raw_name, str) and raw_name.strip():
                    revoked_prefixes.add(raw_name.strip())
        remove_path(match)
    _sync_revoke_plugin_exec(revoked_prefixes, plugins_dir, home=home)
    return True
