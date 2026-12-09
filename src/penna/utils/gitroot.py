from __future__ import annotations

import os
from pathlib import Path


def _key(folder: Path) -> str:
    """資料夾的比對用名稱：跟著符號連結走、大小寫與斜線照平台規則（Windows 不分大小寫）。"""
    return os.path.normcase(folder.resolve())


def _main_repo_root(dotgit: Path) -> Path:
    """.git 是檔案（git worktree 或 submodule）：照 gitdir 與 commondir 找到主 repo 的根。
    worktree 的 gitdir 是 <主>/.git/worktrees/<名>，裡面的 commondir 指回 <主>/.git，根就是它的上一層。
    .git 檔案是資料夾裡的普通內容，歸檔或複製都會帶走，所以只有「登記資料夾也承認這個 worktree」才算數：
    登記資料夾直接放在 <commondir>/worktrees/ 底下，而且它的 gitdir 檔案（git 自己寫的）指回這個資料夾的 .git。
    任何一條對不上，這個資料夾自己就是根，不然誰都能用一份偽造的 .git 檔案借用別的專案的記憶資料夾。
    沒有 commondir（submodule、--separate-git-dir）、commondir 不是名叫 .git 的資料夾（bare repo）、
    或檔案讀不到、看不懂：這個資料夾自己就是根。"""
    here = dotgit.parent
    try:
        first = (dotgit.read_text(encoding="utf-8", errors="replace").strip().splitlines() or [""])[0]
        raw = first.removeprefix("gitdir:").strip() if first.startswith("gitdir:") else ""
        if not raw:
            return here
        gitdir = (here / raw).resolve(strict=True)
        common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8", errors="replace").strip()).resolve()
        if common.name != ".git" or not common.is_dir() or _key(gitdir.parent) != _key(common / "worktrees"):
            return here
        # 相對路徑從登記資料夾算起（git 的 worktree.useRelativePaths）；只解析 .git 所在的資料夾，不跟著 .git 檔案本身的符號連結走。
        link = gitdir / (gitdir / "gitdir").read_text(encoding="utf-8", errors="replace").strip()
        return common.parent if _key(link.parent) == _key(here) and os.path.normcase(link.name) == os.path.normcase(".git") else here
    except (OSError, ValueError):
        return here


def git_repo_root(workdir: Path | str) -> Path:
    start = Path(workdir).resolve()
    for d in (start, *start.parents):
        dotgit = d / ".git"
        try:
            if dotgit.is_dir():
                return d
            if dotgit.is_file():
                return _main_repo_root(dotgit)
        except OSError:
            continue
    return start
