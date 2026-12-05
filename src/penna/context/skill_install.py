"""安裝與移除別人寫的 Skill（roadmap A）。

來源可以是本機資料夾、GitHub 簡寫（owner/repo）或任何 git 網址。來源裡每個含 SKILL.md 的資料夾
都是一個 Skill；可以只裝指定名稱的幾個。裝到 <專案>/.agent/skills 或 ~/.agent/skills，名稱取 frontmatter
的 name（沒有就用資料夾名）。不複製 .git；已存在的同名 Skill 要加 force 才覆蓋。
"""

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

from .project import parse_frontmatter

_NAME_RX = re.compile(r"[\w][\w.-]*")
_GITHUB_SHORTHAND_RX = re.compile(r"[\w.-]+/[\w.-]+")
_IGNORED_NAMES = shutil.ignore_patterns(".git", "__pycache__")


def _ignored(directory: str, names: list[str]) -> set[str]:
    """不複製 .git、__pycache__ 與符號連結：連結可能指向 Skill 外面的檔案（例如 ~/.ssh），複製後模型就讀得到。"""
    return set(_IGNORED_NAMES(directory, names)) | {n for n in names if Path(directory, n).is_symlink()}


class SkillInstallError(RuntimeError):
    """來源讀不到、git clone 失敗，或名稱不合法。"""


@dataclass
class InstallReport:
    installed: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)   # (名稱, 原因)


def valid_skill_name(name: str) -> bool:
    return bool(_NAME_RX.fullmatch(name)) and name not in (".", "..")


def find_skill_dirs(root: Path) -> list[Path]:
    """root 本身有 SKILL.md 就只有它；否則找底下所有含 SKILL.md 的資料夾（略過 .git 與巢狀在別的 Skill 裡的）。"""
    if (root / "SKILL.md").is_file():
        return [root]
    found: list[Path] = []
    for md in sorted(root.rglob("SKILL.md")):
        d = md.parent
        if ".git" in d.relative_to(root).parts or any(p in d.parents for p in found):
            continue
        found.append(d)
    return found


def _git_url(source: str) -> str:
    return f"https://github.com/{source}" if _GITHUB_SHORTHAND_RX.fullmatch(source) else source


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
    """rmtree 的錯誤處理：只對「刪不掉」的唯讀檔取消唯讀後重試；其他錯誤照常丟出。"""
    if func not in (os.unlink, os.remove, os.rmdir):
        raise exc[1] if isinstance(exc, tuple) else exc
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _remove(path: Path) -> None:
    """刪掉 path：連結（symlink、Windows junction）只拿掉連結本身，不碰它指向的內容；
    資料夾裡的唯讀檔先取消唯讀再刪；一般檔案直接刪。不存在就什麼都不做。"""
    if _is_link(path):
        try:
            path.unlink()
        except OSError:
            os.rmdir(path)   # Windows 的資料夾連結與 junction
    elif path.is_dir():
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_clear_readonly)
            else:
                shutil.rmtree(path, onerror=_clear_readonly)
        except OSError:
            if not path.exists():
                raise
            os.rmdir(path)   # Python 3.11 不認得 junction，rmtree 會拒絕；junction 用 rmdir 拿掉
    elif path.exists():
        path.unlink()


def _replace_tree(src: Path, target: Path) -> None:
    """先完整複製到旁邊的暫存資料夾再換上：複製中途失敗時，舊版仍完整留著。
    換上之後清不掉舊版不算安裝失敗，下次安裝會再清一次。"""
    staging = target.with_name(f".{target.name}.installing")
    retired = target.with_name(f".{target.name}.old")
    _remove(staging)
    shutil.copytree(src, staging, ignore=_ignored)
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
    for d in candidates:
        meta = parse_frontmatter((d / "SKILL.md").read_text(encoding="utf-8-sig", errors="replace"))
        name = (meta.get("name") or d.name).strip()
        if only and name not in only and d.name not in only:
            continue
        if not valid_skill_name(name):
            report.skipped.append((name, "名稱只能用英數字、底線、點與連字號"))
            continue
        if not meta.get("description"):
            report.skipped.append((name, "frontmatter 缺少 description，penna 不會載入"))
            continue
        target = dest / name
        if target.exists() and target.resolve() == d.resolve():
            report.skipped.append((name, "來源就是已安裝的位置"))
            continue
        if dest.resolve().is_relative_to(d.resolve()):
            report.skipped.append((name, f"安裝位置 {dest} 在這個 Skill 的資料夾裡面，無法複製"))
            continue
        if target.exists() and not force:
            report.skipped.append((name, f"{target} 已存在（加 --force 覆蓋）"))
            continue
        _replace_tree(d, target)
        report.installed.append(name)
    missing = sorted(only - set(report.installed) - {n for n, _ in report.skipped})
    report.skipped += [(n, "來源裡沒有這個 Skill") for n in missing]
    return report


def install_skills(source: str, dest: Path, *, only: Iterable[str] = (), force: bool = False) -> InstallReport:
    """從 source 安裝 Skill 到 dest；回傳裝了哪些、略過哪些與原因。"""
    wanted = {n.strip() for n in only if n.strip()}
    local = Path(source).expanduser()
    if local.is_dir():
        return _install_from(local.resolve(), dest, wanted, force)
    with tempfile.TemporaryDirectory(prefix="penna-skill-", ignore_cleanup_errors=True) as tmp:
        checkout = Path(tmp) / "src"
        _clone(_git_url(source), checkout)
        return _install_from(checkout, dest, wanted, force)


def remove_skill(name: str, dest: Path) -> bool:
    """刪掉 dest/<name>；名稱不合法丟 SkillInstallError，不存在回傳 False。"""
    if not valid_skill_name(name):
        raise SkillInstallError(f"不合法的 Skill 名稱 {name!r}")
    target = dest / name
    if not (target / "SKILL.md").is_file():
        return False
    _remove(target)   # target 是連結時只拿掉連結，不刪它指向的資料夾
    return True
