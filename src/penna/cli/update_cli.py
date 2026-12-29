"""Lazy-loaded CLI handler for ``penna update`` self-updates from GitHub Releases."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, TextIO

import httpx

from penna import __version__
from penna.config.primitives import (
    DEFAULT_UPDATE_REPO,
    update_repo_from_env,
    update_skip_checksum_from_env,
)

DEFAULT_API_BASE = "https://api.github.com"
DEFAULT_DOWNLOAD_BASE = "https://github.com"
_CHUNK_SIZE = 65536
_PRE_STAGE_ORDER: dict[str, int] = {
    "dev": 0,
    "a": 1,
    "alpha": 1,
    "b": 2,
    "beta": 2,
    "rc": 3,
    "pre": 3,
    "preview": 3,
}
_PRE_NUM_CAP = 1_000_000
_SEMVER_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)"
    r"(?:[-.]?(dev|a|alpha|b|beta|rc|pre|preview|post)[-.]?(\d+)?)?"
    r"(?:\+[0-9A-Za-z.-]+)?$",
    re.IGNORECASE,
)
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_TAG_SAFE_RE = re.compile(r"^[A-Za-z0-9._+-]+$")
_STALE_BACKUP_PATTERNS: tuple[str, ...] = ("penna.exe.old*", "_internal.old*", "penna.old*")

InstallMethod = Literal["frozen", "uv_tool", "editable", "pip"]


class UpdateError(RuntimeError):
    """Raised when checking, downloading, verifying, or applying a Penna update fails."""


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    """Parsed GitHub Release metadata for a target Penna version."""

    tag_name: str
    version: str
    html_url: str
    published_at: str


@dataclass(frozen=True, slots=True)
class UpdatePlan:
    """Resolved update plan comparing the installed version against the target release."""

    current_version: str
    target_tag: str
    target_version: str
    install_method: InstallMethod
    already_latest: bool
    asset_name: str | None
    release_url: str


def _validate_repo(repo: str) -> str:
    cleaned = repo.strip()
    if not _REPO_RE.fullmatch(cleaned):
        raise UpdateError(f"Invalid repository {repo!r}: expected 'owner/repo'.")
    owner, name = cleaned.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise UpdateError(f"Invalid repository {repo!r}: path segments '.' and '..' are not allowed.")
    return cleaned


def _normalize_target_tag(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise UpdateError("Version cannot be empty")
    if cleaned.lower() == "latest":
        return "latest"
    if cleaned[0].isdigit():
        cleaned = f"v{cleaned}"
    if not _TAG_SAFE_RE.fullmatch(cleaned) or ".." in cleaned:
        raise UpdateError(f"Invalid release tag: {raw!r}")
    return cleaned


def parse_semver(raw: str) -> tuple[int, int, int, int, int]:
    """Parse a release version string into a sortable 5-tuple (pre < final < post)."""
    cleaned = raw.strip()
    match = _SEMVER_RE.fullmatch(cleaned)
    if match is None:
        raise UpdateError(f"Invalid version string: {raw!r}")
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3))
    stage = match.group(4)
    if stage is None:
        return (major, minor, patch, 1, 0)
    pre_num_raw = match.group(5)
    pre_num = int(pre_num_raw) if pre_num_raw is not None else 0
    stage_lower = stage.lower()
    if pre_num >= _PRE_NUM_CAP:
        label = "Post-release" if stage_lower == "post" else "Pre-release"
        raise UpdateError(f"{label} number too large in version string: {raw!r}")
    if stage_lower == "post":
        return (major, minor, patch, 2, pre_num)
    stage_weight = _PRE_STAGE_ORDER[stage_lower]
    return (major, minor, patch, 0, stage_weight * _PRE_NUM_CAP + pre_num)


def is_newer_version(current: str, target: str) -> bool:
    """Return True if ``target`` is strictly newer than ``current``."""
    return parse_semver(target) > parse_semver(current)


def resolve_release_asset(system: str, machine: str) -> str:
    """Return the GitHub Release archive filename for the given OS and CPU architecture."""
    sys_norm = system.strip().lower()
    mach_norm = machine.strip().lower()
    if sys_norm == "windows" and mach_norm in ("amd64", "x86_64", "x64"):
        return "penna-windows-x64.zip"
    if sys_norm == "linux" and mach_norm in ("x86_64", "amd64"):
        return "penna-linux-x64.tar.gz"
    if sys_norm == "darwin" and mach_norm in ("arm64", "aarch64"):
        return "penna-macos-arm64.tar.gz"
    raise UpdateError(
        f"No prebuilt release binary for {system}/{machine}. "
        "Install or upgrade via: uv tool install --force penna"
    )


def parse_sha256sums(text: str, asset_name: str) -> str | None:
    """Extract the lowercase 64-char SHA-256 hex digest for ``asset_name`` from SHA256SUMS.txt text."""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.match(line)
        if match is None:
            continue
        digest, name = match.group(1), match.group(2).strip().removeprefix("./")
        if name == asset_name:
            return digest.lower()
    return None


def verify_file_sha256(path: Path, expected_hex: str) -> bool:
    """Return True if ``path`` matches the expected 64-char hex SHA-256 digest."""
    expected = expected_hex.strip().lower()
    if not _HEX64_RE.fullmatch(expected):
        return False
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hmac.compare_digest(hasher.hexdigest(), expected)


def detect_install_method(executable: Path, *, frozen: bool, package_file: Path) -> InstallMethod:
    """Detect whether Penna is running as a frozen bundle, editable checkout, uv tool, or pip install."""
    if frozen:
        return "frozen"
    resolved_pkg = package_file.resolve()
    pkg_parts = {part.lower() for part in resolved_pkg.parts}
    if "site-packages" not in pkg_parts and "dist-packages" not in pkg_parts:
        for parent in resolved_pkg.parents:
            if (parent / "pyproject.toml").is_file() and (parent / ".git").exists():
                return "editable"
    parts = [part.lower() for part in executable.resolve().parts]
    if "uv" in parts and "tools" in parts:
        return "uv_tool"
    return "pip"


def _validate_archive_member_path(member_name: str) -> PurePosixPath:
    if not member_name or "\x00" in member_name:
        raise UpdateError(f"Unsafe archive entry path: {member_name!r}")
    normalized = member_name.replace("\\", "/")
    if normalized.startswith("/") or _DRIVE_PREFIX_RE.match(normalized):
        raise UpdateError(f"Archive entry uses an absolute path: {member_name!r}")
    posix_path = PurePosixPath(normalized)
    if ".." in posix_path.parts:
        raise UpdateError(f"Archive entry escapes destination directory: {member_name!r}")
    return posix_path


def _ensure_within_dest(root: Path, candidate: Path, member_name: str) -> Path:
    resolved = candidate.resolve()
    if resolved != root and not resolved.is_relative_to(root):
        raise UpdateError(f"Archive entry escapes destination directory: {member_name!r}")
    return resolved


def _extract_zip(archive_path: Path, root: Path) -> None:
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                rel = _validate_archive_member_path(info.filename)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise UpdateError(f"Archive contains unsupported symlink entry: {info.filename!r}")
                if not rel.parts:
                    continue
                target = _ensure_within_dest(root, root.joinpath(*rel.parts), info.filename)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=_CHUNK_SIZE)
                file_mode = stat.S_IMODE(mode)
                if file_mode:
                    try:
                        os.chmod(target, file_mode)
                    except OSError:
                        pass
    except zipfile.BadZipFile as exc:
        raise UpdateError(f"Invalid zip archive {archive_path}: {exc}") from exc


def _validate_link_target(root: Path, link_dir: Path, linkname: str, member_name: str, *, is_hardlink: bool) -> Path:
    if not linkname or "\x00" in linkname:
        raise UpdateError(f"Unsafe link target in archive entry {member_name!r}: {linkname!r}")
    normalized = linkname.replace("\\", "/")
    if normalized.startswith("/") or _DRIVE_PREFIX_RE.match(normalized):
        raise UpdateError(f"Archive link escapes destination directory: {member_name!r} -> {linkname!r}")
    base = root if is_hardlink else link_dir
    rel = PurePosixPath(normalized)
    candidate = base.joinpath(*rel.parts)
    return _ensure_within_dest(root, candidate, f"{member_name} -> {linkname}")


def _extract_tar_gz(archive_path: Path, root: Path) -> None:
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf.getmembers():
                rel = _validate_archive_member_path(member.name)
                if not rel.parts:
                    continue
                if member.isdev():
                    raise UpdateError(f"Archive contains unsupported device entry: {member.name!r}")
                target = _ensure_within_dest(root, root.joinpath(*rel.parts), member.name)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if member.issym():
                    _validate_link_target(root, target.parent, member.linkname, member.name, is_hardlink=False)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    try:
                        os.symlink(member.linkname, target)
                    except OSError as exc:
                        raise UpdateError(f"Failed to create symlink for {member.name!r}: {exc}") from exc
                    continue
                if member.islnk():
                    link_target = _validate_link_target(
                        root,
                        target.parent,
                        member.linkname,
                        member.name,
                        is_hardlink=True,
                    )
                    if not link_target.exists():
                        raise UpdateError(f"Hardlink target missing in archive: {member.name!r} -> {member.linkname!r}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    try:
                        os.link(link_target, target)
                    except OSError:
                        shutil.copy2(link_target, target)
                    continue
                if not member.isfile():
                    continue
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise UpdateError(f"Unable to read archive entry: {member.name!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with extracted, target.open("wb") as dst:
                    shutil.copyfileobj(extracted, dst, length=_CHUNK_SIZE)
                file_mode = stat.S_IMODE(member.mode)
                if file_mode:
                    try:
                        os.chmod(target, file_mode)
                    except OSError:
                        pass
    except tarfile.TarError as exc:
        raise UpdateError(f"Invalid tar.gz archive {archive_path}: {exc}") from exc


def _locate_extracted_binary(dest_dir: Path, *, asset_name: str) -> Path:
    bin_name = "penna.exe" if "windows" in asset_name.lower() else "penna"
    direct = dest_dir / bin_name
    if direct.is_file():
        candidate = direct
    else:
        nested = sorted(
            path
            for child in dest_dir.iterdir()
            if child.is_dir()
            for path in (child / bin_name,)
            if path.is_file()
        )
        if not nested:
            raise UpdateError(f"Extracted archive {asset_name} does not contain expected binary {bin_name!r}.")
        candidate = nested[0]
    if candidate.stat().st_size <= 0:
        raise UpdateError(f"Extracted binary {candidate} is empty.")
    return candidate.resolve()


def safe_extract_archive(archive_path: Path, dest_dir: Path, *, asset_name: str) -> Path:
    """Safely extract a release ``.zip`` or ``.tar.gz`` archive and return the extracted binary path."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    root = dest_dir.resolve()
    name_lower = asset_name.lower()
    if name_lower.endswith(".zip"):
        _extract_zip(archive_path, root)
    elif name_lower.endswith((".tar.gz", ".tgz")):
        _extract_tar_gz(archive_path, root)
    else:
        raise UpdateError(f"Unsupported release archive format: {asset_name!r}")
    return _locate_extracted_binary(root, asset_name=asset_name)


def cleanup_stale_backups(install_dir: Path) -> None:
    """Best-effort removal of stale ``*.old*`` backup entries left by previous updates."""
    if not install_dir.is_dir():
        return
    for pattern in _STALE_BACKUP_PATTERNS:
        for entry in install_dir.glob(pattern):
            try:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink(missing_ok=True)
            except OSError:
                pass


def _build_http_client() -> httpx.Client:
    return httpx.Client(
        follow_redirects=True,
        verify=True,
        timeout=httpx.Timeout(60.0, connect=15.0),
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"penna/{__version__}",
        },
    )


def fetch_release_info(
    repo: str,
    *,
    target_version: str = "latest",
    api_base: str = DEFAULT_API_BASE,
    client: httpx.Client | None = None,
) -> ReleaseInfo:
    """Fetch and parse GitHub Release metadata for ``latest`` or a specific tag."""
    valid_repo = _validate_repo(repo)
    tag = _normalize_target_tag(target_version)
    base = api_base.rstrip("/")
    if tag == "latest":
        url = f"{base}/repos/{valid_repo}/releases/latest"
    else:
        url = f"{base}/repos/{valid_repo}/releases/tags/{tag}"

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"penna/{__version__}",
    }
    try:
        if client is not None:
            response = client.get(url, headers=headers)
        else:
            with _build_http_client() as owned:
                response = owned.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise UpdateError(f"Failed to query GitHub Releases ({url}): {exc}") from exc

    if response.status_code == 404:
        raise UpdateError(f"Release not found at {url}.")
    if response.status_code in (403, 429):
        raise UpdateError(f"GitHub API rate limit or access denied (HTTP {response.status_code}) at {url}.")
    if response.status_code >= 400:
        raise UpdateError(f"GitHub API error (HTTP {response.status_code}) at {url}.")

    try:
        payload: object = response.json()
    except ValueError as exc:
        raise UpdateError(f"Invalid JSON response from {url}: {exc}") from exc
    if not isinstance(payload, dict):
        raise UpdateError(f"Unexpected release metadata shape from {url}.")

    tag_name = payload.get("tag_name")
    if not isinstance(tag_name, str) or not tag_name.strip():
        raise UpdateError(f"Release metadata missing tag_name at {url}.")
    html_url = payload.get("html_url")
    published_at = payload.get("published_at")
    tag_clean = tag_name.strip()
    parse_semver(tag_clean)
    return ReleaseInfo(
        tag_name=tag_clean,
        version=tag_clean.lstrip("vV"),
        html_url=html_url if isinstance(html_url, str) else "",
        published_at=published_at if isinstance(published_at, str) else "",
    )


def download_file(url: str, dest: Path, *, client: httpx.Client | None = None) -> None:
    """Download ``url`` into ``dest`` via a sibling ``.part`` file and atomic ``os.replace``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest.with_name(f"{dest.name}.part")
    headers = {"User-Agent": f"penna/{__version__}"}
    try:
        if client is not None:
            _stream_to_part(client, url, part_path, headers=headers)
        else:
            with _build_http_client() as owned:
                _stream_to_part(owned, url, part_path, headers=headers)
        os.replace(part_path, dest)
    except UpdateError:
        _unlink_quiet(part_path)
        raise
    except (httpx.HTTPError, OSError) as exc:
        _unlink_quiet(part_path)
        raise UpdateError(f"Failed to download {url}: {exc}") from exc


def _stream_to_part(client: httpx.Client, url: str, part_path: Path, *, headers: dict[str, str]) -> None:
    with client.stream("GET", url, headers=headers) as response:
        if response.status_code >= 400:
            raise UpdateError(f"Download failed with HTTP {response.status_code}: {url}")
        with part_path.open("wb") as fh:
            for chunk in response.iter_bytes(chunk_size=_CHUNK_SIZE):
                if chunk:
                    fh.write(chunk)


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _rmtree_quiet(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
    except OSError:
        pass


def _verify_binary_runs(binary_path: Path) -> None:
    try:
        res = subprocess.run(
            [str(binary_path), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(f"Failed to run {binary_path} --version: {exc}") from exc
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise UpdateError(
            f"Verification failed for {binary_path} --version (exit {res.returncode})"
            + (f": {detail}" if detail else ".")
        )


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _build_windows_swap_script(
    *,
    pid: int,
    target_exe: Path,
    new_exe: Path,
    old_exe: Path,
    target_internal: Path,
    new_internal: Path,
    old_internal: Path,
    swap_internal: bool,
) -> str:
    swap_internal_lit = "$true" if swap_internal else "$false"
    lines = [
        "$ErrorActionPreference = 'Stop'",
        f"$parentPid = {pid}",
        f"$targetExe = {_ps_quote(str(target_exe))}",
        f"$newExe = {_ps_quote(str(new_exe))}",
        f"$oldExe = {_ps_quote(str(old_exe))}",
        f"$targetInternal = {_ps_quote(str(target_internal))}",
        f"$newInternal = {_ps_quote(str(new_internal))}",
        f"$oldInternal = {_ps_quote(str(old_internal))}",
        f"$swapInternal = {swap_internal_lit}",
        "Wait-Process -Id $parentPid -ErrorAction SilentlyContinue",
        "$swapped = $false",
        "for ($i = 0; $i -lt 30; $i++) {",
        "    $movedOldInternal = $false",
        "    $movedNewInternal = $false",
        "    $movedOldExe = $false",
        "    $movedNewExe = $false",
        "    try {",
        "        if (Test-Path -LiteralPath $oldInternal) { Remove-Item -LiteralPath $oldInternal -Recurse -Force }",
        "        if (Test-Path -LiteralPath $oldExe) { Remove-Item -LiteralPath $oldExe -Force }",
        "        if ($swapInternal) {",
        "            if (Test-Path -LiteralPath $targetInternal) {",
        "                Move-Item -LiteralPath $targetInternal -Destination $oldInternal -Force",
        "                $movedOldInternal = $true",
        "            }",
        "            if (Test-Path -LiteralPath $newInternal) {",
        "                Move-Item -LiteralPath $newInternal -Destination $targetInternal -Force",
        "                $movedNewInternal = $true",
        "            }",
        "        }",
        "        if (Test-Path -LiteralPath $targetExe) {",
        "            Move-Item -LiteralPath $targetExe -Destination $oldExe -Force",
        "            $movedOldExe = $true",
        "        }",
        "        Move-Item -LiteralPath $newExe -Destination $targetExe -Force",
        "        $movedNewExe = $true",
        "        $swapped = $true",
        "        break",
        "    } catch {",
        "        if ($movedNewExe -and (Test-Path -LiteralPath $targetExe)) {",
        "            Move-Item -LiteralPath $targetExe -Destination $newExe -Force -ErrorAction SilentlyContinue",
        "        }",
        "        if ($movedOldExe -and (Test-Path -LiteralPath $oldExe)) {",
        "            Move-Item -LiteralPath $oldExe -Destination $targetExe -Force -ErrorAction SilentlyContinue",
        "        }",
        "        if ($movedNewInternal -and (Test-Path -LiteralPath $targetInternal)) {",
        "            Move-Item -LiteralPath $targetInternal -Destination $newInternal -Force -ErrorAction SilentlyContinue",
        "        }",
        "        if ($movedOldInternal -and (Test-Path -LiteralPath $oldInternal)) {",
        "            Move-Item -LiteralPath $oldInternal -Destination $targetInternal -Force -ErrorAction SilentlyContinue",
        "        }",
        "        Start-Sleep -Milliseconds 300",
        "    }",
        "}",
        "if ($swapped) {",
        "    if (Test-Path -LiteralPath $oldInternal) { Remove-Item -LiteralPath $oldInternal -Recurse -Force -ErrorAction SilentlyContinue }",
        "    if (Test-Path -LiteralPath $oldExe) { Remove-Item -LiteralPath $oldExe -Force -ErrorAction SilentlyContinue }",
        "} else {",
        "    if (Test-Path -LiteralPath $newInternal) { Remove-Item -LiteralPath $newInternal -Recurse -Force -ErrorAction SilentlyContinue }",
        "    if (Test-Path -LiteralPath $newExe) { Remove-Item -LiteralPath $newExe -Force -ErrorAction SilentlyContinue }",
        "}",
        "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue",
    ]
    return "\r\n".join(lines) + "\r\n"


def _launch_windows_swap_helper(script_text: str) -> Path:
    fd, raw_path = tempfile.mkstemp(prefix="penna-update-", suffix=".ps1")
    script_path = Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as fh:
            fh.write(script_text)
    except OSError as exc:
        _unlink_quiet(script_path)
        raise UpdateError(f"Failed to write Windows update helper script: {exc}") from exc

    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    try:
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creationflags,
        )
    except OSError as exc:
        _unlink_quiet(script_path)
        raise UpdateError(f"Failed to launch Windows update helper script: {exc}") from exc
    return script_path


def _rollback_swap(
    *,
    target_exe: Path,
    new_exe: Path,
    old_exe: Path,
    target_internal: Path,
    new_internal: Path,
    old_internal: Path,
    moved_new_exe: bool,
    moved_old_exe: bool,
    moved_new_internal: bool,
    moved_old_internal: bool,
) -> None:
    pairs = (
        (moved_new_exe, target_exe, new_exe),
        (moved_old_exe, old_exe, target_exe),
        (moved_new_internal, target_internal, new_internal),
        (moved_old_internal, old_internal, target_internal),
    )
    for moved, src, dst in pairs:
        if moved and src.exists():
            try:
                os.replace(src, dst)
            except OSError:
                pass


def _swap_frozen_bundle(
    *,
    extracted_bin: Path,
    target_exe: Path,
    is_windows: bool,
) -> bool:
    """Install the extracted bundle into ``target_exe``'s directory.

    Returns ``True`` when the swap is deferred to a detached Windows helper script.
    """
    install_dir = target_exe.parent
    install_dir.mkdir(parents=True, exist_ok=True)
    cleanup_stale_backups(install_dir)

    src_dir = extracted_bin.parent
    src_internal = src_dir / "_internal"
    target_internal = install_dir / "_internal"
    has_src_internal = src_internal.is_dir()
    has_dst_internal = target_internal.is_dir()
    swap_internal = has_src_internal or has_dst_internal

    pid = os.getpid()
    bin_name = target_exe.name
    new_exe = install_dir / f"{bin_name}.new.{pid}"
    old_exe = install_dir / f"{bin_name}.old.{pid}"
    new_internal = install_dir / f"_internal.new.{pid}"
    old_internal = install_dir / f"_internal.old.{pid}"

    _unlink_quiet(new_exe)
    _rmtree_quiet(new_internal)
    shutil.copy2(extracted_bin, new_exe)
    if not is_windows:
        os.chmod(new_exe, 0o755)
    if has_src_internal:
        shutil.copytree(src_internal, new_internal, symlinks=True)

    moved_old_internal = False
    moved_new_internal = False
    moved_old_exe = False
    moved_new_exe = False
    try:
        if swap_internal:
            if has_dst_internal:
                os.replace(target_internal, old_internal)
                moved_old_internal = True
            if has_src_internal:
                os.replace(new_internal, target_internal)
                moved_new_internal = True
        if target_exe.exists():
            os.replace(target_exe, old_exe)
            moved_old_exe = True
        os.replace(new_exe, target_exe)
        moved_new_exe = True
    except OSError as exc:
        _rollback_swap(
            target_exe=target_exe,
            new_exe=new_exe,
            old_exe=old_exe,
            target_internal=target_internal,
            new_internal=new_internal,
            old_internal=old_internal,
            moved_new_exe=moved_new_exe,
            moved_old_exe=moved_old_exe,
            moved_new_internal=moved_new_internal,
            moved_old_internal=moved_old_internal,
        )
        if is_windows:
            script_text = _build_windows_swap_script(
                pid=pid,
                target_exe=target_exe,
                new_exe=new_exe,
                old_exe=old_exe,
                target_internal=target_internal,
                new_internal=new_internal,
                old_internal=old_internal,
                swap_internal=swap_internal,
            )
            _launch_windows_swap_helper(script_text)
            return True
        _unlink_quiet(new_exe)
        _rmtree_quiet(new_internal)
        raise UpdateError(f"Failed to replace {target_exe}: {exc}") from exc

    try:
        _verify_binary_runs(target_exe)
    except UpdateError:
        _rollback_swap(
            target_exe=target_exe,
            new_exe=new_exe,
            old_exe=old_exe,
            target_internal=target_internal,
            new_internal=new_internal,
            old_internal=old_internal,
            moved_new_exe=moved_new_exe,
            moved_old_exe=moved_old_exe,
            moved_new_internal=moved_new_internal,
            moved_old_internal=moved_old_internal,
        )
        _unlink_quiet(new_exe)
        _rmtree_quiet(new_internal)
        raise

    _unlink_quiet(old_exe)
    _rmtree_quiet(old_internal)
    return False


def _apply_frozen_update(
    *,
    repo: str,
    release: ReleaseInfo,
    asset_name: str,
    target_exe: Path,
    skip_checksum: bool,
    download_base: str,
    client: httpx.Client | None,
    err: TextIO,
) -> bool:
    """Download, verify, extract, and install a frozen release bundle.

    Returns ``True`` if the Windows swap was deferred until after process exit.
    """
    dl_base = download_base.rstrip("/")
    asset_url = f"{dl_base}/{repo}/releases/download/{release.tag_name}/{asset_name}"
    sums_url = f"{dl_base}/{repo}/releases/download/{release.tag_name}/SHA256SUMS.txt"

    with tempfile.TemporaryDirectory(prefix="penna-update-") as tmp_raw:
        tmp_dir = Path(tmp_raw)
        archive_path = tmp_dir / asset_name
        download_file(asset_url, archive_path, client=client)

        if skip_checksum:
            err.write("warning: skipping SHA-256 checksum verification.\n")
        else:
            sums_path = tmp_dir / "SHA256SUMS.txt"
            download_file(sums_url, sums_path, client=client)
            try:
                sums_text = sums_path.read_text(encoding="utf-8")
            except OSError as exc:
                raise UpdateError(f"Failed to read SHA256SUMS.txt: {exc}") from exc
            expected = parse_sha256sums(sums_text, asset_name)
            if expected is None:
                raise UpdateError(f"SHA256SUMS.txt does not contain an entry for {asset_name!r}.")
            if not verify_file_sha256(archive_path, expected):
                raise UpdateError(f"SHA-256 checksum mismatch for {asset_name!r}. Refusing to install.")

        extract_dir = tmp_dir / "extract"
        extracted_bin = safe_extract_archive(archive_path, extract_dir, asset_name=asset_name)
        _verify_binary_runs(extracted_bin)
        return _swap_frozen_bundle(
            extracted_bin=extracted_bin,
            target_exe=target_exe,
            is_windows="windows" in asset_name.lower(),
        )


def _run_package_manager(cmd: list[str]) -> None:
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise UpdateError(f"Failed to run {' '.join(cmd)}: {exc}") from exc
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise UpdateError(
            f"Update command failed (exit {res.returncode}): {' '.join(cmd)}"
            + (f"\n{detail}" if detail else "")
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="penna update",
        description="Check for or install a newer version of Penna from GitHub Releases.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check for updates without installing.",
    )
    parser.add_argument(
        "--version",
        dest="target_version",
        metavar="TAG",
        default="latest",
        help="Install a specific release tag (for example v0.14.0).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Reinstall even if already at the target version.",
    )
    parser.add_argument(
        "--skip-checksum",
        action="store_true",
        help="Skip SHA-256 checksum verification (not recommended).",
    )
    parser.add_argument(
        "--repo",
        metavar="OWNER/REPO",
        default=None,
        help=f"GitHub repository to check (default: {DEFAULT_UPDATE_REPO}).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def _emit_result(
    out: TextIO,
    *,
    as_json: bool,
    plan: UpdatePlan,
    status: str,
    message: str,
) -> None:
    if as_json:
        payload = {
            "current_version": plan.current_version,
            "target_tag": plan.target_tag,
            "target_version": plan.target_version,
            "install_method": plan.install_method,
            "already_latest": plan.already_latest,
            "update_available": not plan.already_latest,
            "asset_name": plan.asset_name,
            "release_url": plan.release_url,
            "status": status,
            "message": message,
        }
        out.write(json.dumps(payload, ensure_ascii=False) + "\n")
    else:
        out.write(
            f"Current: {plan.current_version} | Target: {plan.target_tag} | Method: {plan.install_method}\n"
        )
        out.write(f"{message}\n")
    out.flush()


def _emit_error(out: TextIO, err: TextIO, *, as_json: bool, message: str) -> None:
    if as_json:
        out.write(json.dumps({"status": "error", "message": message}, ensure_ascii=False) + "\n")
        out.flush()
    else:
        err.write(f"penna update failed: {message}\n")
        err.flush()


def run_update_cli(
    argv: Sequence[str] | None = None,
    *,
    stream: TextIO | None = None,
    err_stream: TextIO | None = None,
    api_base: str = DEFAULT_API_BASE,
    download_base: str = DEFAULT_DOWNLOAD_BASE,
    executable: Path | None = None,
    frozen: bool | None = None,
    package_file: Path | None = None,
    current_version: str | None = None,
    client: httpx.Client | None = None,
) -> int:
    """Execute ``penna update`` arguments and return a process exit code."""
    out = stream if stream is not None else sys.stdout
    err = err_stream if err_stream is not None else sys.stderr
    parser = _build_parser()
    try:
        ns = parser.parse_args(list(argv) if argv is not None else [])
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    as_json = bool(ns.as_json)
    try:
        repo = _validate_repo(ns.repo) if ns.repo else _validate_repo(update_repo_from_env())
        skip_checksum = bool(ns.skip_checksum) or update_skip_checksum_from_env()
        exe_path = executable if executable is not None else Path(sys.executable)
        is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
        pkg_path = package_file if package_file is not None else Path(__file__)
        installed_version = current_version if current_version is not None else __version__

        method = detect_install_method(exe_path, frozen=is_frozen, package_file=pkg_path)
        release = fetch_release_info(
            repo,
            target_version=str(ns.target_version),
            api_base=api_base,
            client=client,
        )
        cur_tuple = parse_semver(installed_version)
        tgt_tuple = parse_semver(release.tag_name)
        explicit_tag = str(ns.target_version).strip().lower() not in ("", "latest")
        already_latest = (tgt_tuple == cur_tuple) if explicit_tag else (tgt_tuple <= cur_tuple)

        asset_name: str | None = None
        if method == "frozen":
            asset_name = resolve_release_asset(platform.system(), platform.machine())

        plan = UpdatePlan(
            current_version=installed_version,
            target_tag=release.tag_name,
            target_version=release.version,
            install_method=method,
            already_latest=already_latest,
            asset_name=asset_name,
            release_url=release.html_url,
        )

        if ns.check:
            if already_latest:
                msg = f"Already up to date ({installed_version})."
                _emit_result(out, as_json=as_json, plan=plan, status="up_to_date", message=msg)
            elif explicit_tag and tgt_tuple < cur_tuple:
                msg = f"Pinned version (downgrade): {installed_version} -> {release.tag_name}."
                _emit_result(out, as_json=as_json, plan=plan, status="update_available", message=msg)
            else:
                msg = f"Update available: {installed_version} -> {release.tag_name}."
                _emit_result(out, as_json=as_json, plan=plan, status="update_available", message=msg)
            return 0

        if already_latest and not ns.force:
            msg = f"Already up to date ({installed_version}). Use --force to reinstall."
            _emit_result(out, as_json=as_json, plan=plan, status="up_to_date", message=msg)
            return 0

        if method == "editable":
            msg = (
                f"Editable source checkout detected ({installed_version} -> {release.tag_name}). "
                "Update manually with: git pull && uv sync"
            )
            _emit_result(out, as_json=as_json, plan=plan, status="manual_update_required", message=msg)
            return 0

        if method == "frozen":
            if asset_name is None:
                raise UpdateError("Could not resolve release archive for frozen installation.")
            deferred = _apply_frozen_update(
                repo=repo,
                release=release,
                asset_name=asset_name,
                target_exe=exe_path,
                skip_checksum=skip_checksum,
                download_base=download_base,
                client=client,
                err=err,
            )
            if deferred:
                msg = (
                    f"Update {release.tag_name} is staged and will finish swapping "
                    "as soon as penna update exits."
                )
                _emit_result(out, as_json=as_json, plan=plan, status="deferred", message=msg)
            else:
                msg = f"Updated Penna to {release.tag_name}."
                _emit_result(out, as_json=as_json, plan=plan, status="updated", message=msg)
            return 0

        git_ref = f"git+https://github.com/{repo}.git@{release.tag_name}"
        if method == "uv_tool":
            _run_package_manager(["uv", "tool", "install", "--force", "--from", git_ref, "penna"])
        else:
            _run_package_manager([str(exe_path), "-m", "pip", "install", "--upgrade", git_ref])
        msg = f"Updated Penna to {release.tag_name}."
        _emit_result(out, as_json=as_json, plan=plan, status="updated", message=msg)
        return 0
    except (UpdateError, ValueError) as exc:
        _emit_error(out, err, as_json=as_json, message=str(exc))
        return 1


__all__ = [
    "InstallMethod",
    "ReleaseInfo",
    "UpdateError",
    "UpdatePlan",
    "cleanup_stale_backups",
    "detect_install_method",
    "download_file",
    "fetch_release_info",
    "is_newer_version",
    "parse_semver",
    "parse_sha256sums",
    "resolve_release_asset",
    "run_update_cli",
    "safe_extract_archive",
    "verify_file_sha256",
]
