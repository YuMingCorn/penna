"""Git clone helpers and Plugin Marketplace management (.claude-plugin/marketplace.json)."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from penna.config.primitives import env_copy, penna_home
from penna.context.plugins.models import (
    MarketplaceEntry,
    PluginInstallError,
    PluginMarketplace,
    remove_path,
    resolve_contained,
    valid_plugin_prefix,
)
from penna.utils.file_lock import file_lock
from penna.utils.path_safety import is_link
from penna.utils.shell import spawn_tree

_ALLOWED_GIT_SCHEMES = ("https://", "http://", "ssh://")
_GIT_SCP_RX = re.compile(r"^git@[A-Za-z0-9][A-Za-z0-9._-]*:[^\s]+$")
_WIN_DRIVE_RX = re.compile(r"^[A-Za-z]:[\\/]")
_GITHUB_SHORTHAND_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")


def validate_git_url(raw: str) -> str:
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
def temp_clone_dir(prefix: str) -> Iterator[Path]:
    """Create a temporary clone directory and always clean it up (including read-only .git objects)."""
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield tmp
    finally:
        try:
            remove_path(tmp)
        except OSError:
            pass


def clone_repo(url: str, into: Path) -> None:
    safe_url = validate_git_url(url)
    env = env_copy({"GIT_TERMINAL_PROMPT": "0"})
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
            remove_path(into)
        except OSError:
            pass
        raise PluginInstallError(f"git clone {safe_url} timed out after 300s") from None
    if proc.returncode != 0:
        try:
            remove_path(into)
        except OSError:
            pass
        raise PluginInstallError(f"git clone {safe_url} failed: {(proc.stderr or proc.stdout).strip()}")


async def async_clone_repo(url: str, into: Path, *, timeout: float = 120.0) -> None:
    """Non-blocking, cancellable git clone with process-tree termination and bounded timeout (ADR 0007/0006)."""
    safe_url = validate_git_url(url)
    env = env_copy({"GIT_TERMINAL_PROMPT": "0"})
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
            if into.exists() or is_link(into):
                remove_path(into)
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


def default_marketplaces_dir(home: Path | None = None) -> Path:
    return penna_home(home) / "marketplaces"


def normalize_git_url(raw: str) -> str:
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
                src_url = validate_git_url(s)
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
                src_url = validate_git_url(normalize_git_url(src["repo"]))
            elif isinstance(src.get("url"), str) and src["url"].strip():
                src_url = validate_git_url(src["url"])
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
        if (target.exists() or is_link(target)) and not force:
            raise PluginInstallError(f"Marketplace {mname!r} is already installed (use --force to update)")
        from penna.context.plugins.models import replace_pack_tree

        replace_pack_tree(src_dir.resolve(), target)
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
    url = validate_git_url(normalize_git_url(raw))
    with temp_clone_dir("penna-mkt-") as tmp:
        checkout = tmp / "marketplace"
        clone_repo(url, checkout)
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
    url = validate_git_url(normalize_git_url(raw))
    with temp_clone_dir("penna-mkt-") as tmp:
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
        remove_path(match)
    return True


def _find_marketplace(name: str, *, home: Path | None = None) -> PluginMarketplace | None:
    target = name.strip().casefold()
    if not target:
        return None
    return next((m for m in list_marketplaces(home) if m.name.casefold() == target), None)


def marketplace_name_for_spec(spec: str, *, home: Path | None = None) -> str | None:
    """Return the marketplace name referenced by `<plugin>@<marketplace>` or an unambiguous `<plugin>`."""
    raw = spec.strip()
    if not raw or "://" in raw or raw.startswith(("/", ".", "~")):
        return None
    if "@" in raw and "/" not in raw:
        _, _, mname = raw.partition("@")
        cleaned = mname.strip()
        return cleaned or None
    if "/" not in raw and valid_plugin_prefix(raw):
        matches = [
            e.marketplace
            for m in list_marketplaces(home)
            for e in m.entries
            if e.name.casefold() == raw.casefold()
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def refresh_marketplace(name: str, *, home: Path | None = None) -> PluginMarketplace | None:
    """Refresh a single installed marketplace from its recorded source, or return None if missing/sourceless."""
    mkt = _find_marketplace(name, home=home)
    if mkt is None or not mkt.source:
        return None
    return add_marketplace(mkt.source, home=home, force=True)


async def async_refresh_marketplace(
    name: str,
    *,
    home: Path | None = None,
    timeout: float = 60.0,
) -> PluginMarketplace | None:
    """Asynchronously refresh a single installed marketplace from its recorded source."""
    mkt = await asyncio.to_thread(_find_marketplace, name, home=home)
    if mkt is None or not mkt.source:
        return None
    return await async_add_marketplace(mkt.source, home=home, force=True, timeout=timeout)


def refresh_marketplaces(home: Path | None = None) -> tuple[list[str], list[str]]:
    """Synchronously refresh all installed marketplaces from their recorded sources."""
    refreshed: list[str] = []
    errors: list[str] = []
    for mkt in list_marketplaces(home):
        if not mkt.source:
            continue
        try:
            add_marketplace(mkt.source, home=home, force=True)
            refreshed.append(mkt.name)
        except (PluginInstallError, OSError) as exc:
            errors.append(f"{mkt.name}: {exc}")
    return refreshed, errors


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
