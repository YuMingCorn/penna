from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Callable, Iterable

from .frontmatter import parse_simple_frontmatter

_NAME_RX = re.compile(r"[\w][\w.-]*")
_GITHUB_SHORTHAND_RX = re.compile(r"[\w.-]+/[\w.-]+")
_IGNORED_NAMES = shutil.ignore_patterns(".git", "__pycache__")
MAX_SKILL_NAME_LEN = 64
_WIN_RESERVED_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})


class SkillInstallError(RuntimeError):
    ...


@dataclass
class InstallReport:
    installed: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)


def valid_skill_name(name: str) -> bool:
    if not name or len(name) > MAX_SKILL_NAME_LEN or name in (".", ".."):
        return False
    if name.endswith((".", " ")):
        return False
    if not _NAME_RX.fullmatch(name):
        return False
    stem = name.split(".", 1)[0].lower()
    return stem not in _WIN_RESERVED_NAMES


def find_skill_dirs(root: Path) -> list[Path]:
    root_md = root / "SKILL.md"
    if not _is_link(root) and not _is_link(root_md) and root_md.is_file():
        return [root]
    try:
        root_resolved = Path(os.path.realpath(root))
    except OSError:
        return []
    found: list[Path] = []
    visited: set[str] = {os.path.normcase(str(root_resolved))}
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        if _is_link(current):
            continue
        try:
            it = os.scandir(current)
        except OSError:
            continue
        subdirs: list[Path] = []
        has_skill = False
        with it:
            for e in it:
                p = Path(e.path)
                if _is_link(p):
                    continue
                if e.name == "SKILL.md":
                    try:
                        if e.is_file(follow_symlinks=False) and Path(os.path.realpath(p)).is_relative_to(root_resolved):
                            has_skill = True
                    except OSError:
                        pass
                elif e.name != ".git":
                    try:
                        if e.is_dir(follow_symlinks=False):
                            subdirs.append(p)
                    except OSError:
                        pass
        if has_skill:
            try:
                if Path(os.path.realpath(current)).is_relative_to(root_resolved):
                    found.append(current)
            except OSError:
                pass
            continue
        for sub in subdirs:
            try:
                sub_real = Path(os.path.realpath(sub))
            except OSError:
                continue
            if not sub_real.is_relative_to(root_resolved):
                continue
            key = os.path.normcase(str(sub_real))
            if key not in visited:
                visited.add(key)
                stack.append(sub)
    return sorted(found)


def _clone(url: str, into: Path) -> None:
    try:
        proc = subprocess.run(["git", "clone", "--depth", "1", "--quiet", "--", url, str(into)],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    except FileNotFoundError:
        raise SkillInstallError("找不到 git：從網址安裝需要先安裝 git") from None
    except subprocess.TimeoutExpired:
        raise SkillInstallError(f"git clone {url} 超過 300 秒") from None
    if proc.returncode != 0:
        raise SkillInstallError(f"git clone {url} 失敗：{(proc.stderr or proc.stdout).strip()}")


def _is_link(path: Path) -> bool:
    """symlink 或 Windows junction。Python 3.11 沒有 os.path.isjunction，改看 reparse tag。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(tag) and tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


def _clear_readonly(func: Callable[..., Any], path: str,
                    exc: BaseException | tuple[type[BaseException], BaseException, TracebackType | None]) -> None:
    if func not in (os.unlink, os.remove, os.rmdir):
        raise exc[1] if isinstance(exc, tuple) else exc
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _remove(path: Path) -> None:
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


def _replace_tree(src: Path, target: Path) -> None:
    if _is_link(src):
        raise SkillInstallError(f"來源不能是符號連結或 junction：{src}")
    src_resolved = Path(os.path.realpath(src))
    dest_resolved = Path(os.path.realpath(target.parent))
    if _is_link(target.parent) or not target.name or target.name in (".", ".."):
        raise SkillInstallError(f"目標路徑不安全：{target}")
    staging = target.with_name(f".{target.name}.installing")
    retired = target.with_name(f".{target.name}.old")
    _remove(staging)

    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored = set(_IGNORED_NAMES(directory, names))
        for n in names:
            p = Path(directory, n)
            if _is_link(p):
                ignored.add(n)
                continue
            try:
                if not Path(os.path.realpath(p)).is_relative_to(src_resolved):
                    ignored.add(n)
            except OSError:
                ignored.add(n)
        return ignored

    shutil.copytree(src, staging, ignore=_ignore)
    if not Path(os.path.realpath(staging)).is_relative_to(dest_resolved):
        _remove(staging)
        raise SkillInstallError(f"安裝路徑超出目的地範圍：{target}")
    if target.exists() or _is_link(target):
        _remove(retired)
        target.rename(retired)
        staging.rename(target)
        try:
            _remove(retired)
        except OSError:
            pass
    else:
        staging.rename(target)


def _install_from(root: Path, dest: Path, only: set[str], force: bool) -> InstallReport:
    report = InstallReport()
    candidates = find_skill_dirs(root)
    if not candidates:
        raise SkillInstallError(f"{root} 裡沒有任何 SKILL.md")
    root_resolved = Path(os.path.realpath(root))
    for d in candidates:
        meta = parse_simple_frontmatter((d / "SKILL.md").read_text(encoding="utf-8-sig", errors="replace"))
        name = (meta.get("name") or d.name).strip()
        if only and name not in only and d.name not in only:
            continue
        if not valid_skill_name(name):
            report.skipped.append((name, "名稱只能用英數字、底線、點與連字號"))
            continue
        if not meta.get("description"):
            report.skipped.append((name, "frontmatter 缺少 description，penna 不會載入"))
            continue
        if _is_link(d) or not Path(os.path.realpath(d)).is_relative_to(root_resolved):
            report.skipped.append((name, "來源包含不安全的連結或超出來源目錄"))
            continue
        target = dest / name
        if not _is_link(target) and target.exists() and target.resolve() == d.resolve():
            report.skipped.append((name, "來源就是已安裝的位置"))
            continue
        if dest.resolve().is_relative_to(d.resolve()):
            report.skipped.append((name, f"安裝位置 {dest} 在這個 Skill 的資料夾裡面，無法複製"))
            continue
        if (target.exists() or _is_link(target)) and not force:
            report.skipped.append((name, f"{target} 已存在（加 --force 覆蓋）"))
            continue
        _replace_tree(d, target)
        report.installed.append(name)
    missing = sorted(only - set(report.installed) - {n for n, _ in report.skipped})
    report.skipped += [(n, "來源裡沒有這個 Skill") for n in missing]
    return report


def install_skills(source: str, dest: Path, *, only: Iterable[str] = (), force: bool = False) -> InstallReport:
    wanted = {n.strip() for n in only if n.strip()}
    local = Path(source).expanduser()
    if local.is_dir():
        return _install_from(local.resolve(), dest, wanted, force)
    with tempfile.TemporaryDirectory(prefix="penna-skill-", ignore_cleanup_errors=True) as tmp:
        checkout = Path(tmp) / "src"
        _clone(f"https://github.com/{source}" if _GITHUB_SHORTHAND_RX.fullmatch(source) else source, checkout)
        return _install_from(checkout, dest, wanted, force)


def remove_skill(name: str, dest: Path) -> bool:
    if not valid_skill_name(name):
        raise SkillInstallError(f"不合法的 Skill 名稱 {name!r}")
    target = dest / name
    if not (target / "SKILL.md").is_file():
        return False
    _remove(target)
    return True
