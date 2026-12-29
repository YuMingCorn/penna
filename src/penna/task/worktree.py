"""Git worktree manager for isolated task branches, dirty status checks, merging, and cleanup."""

from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from penna.config.primitives import penna_home
from penna.task.store import is_valid_task_id
from penna.utils.project_paths import user_project_dir

_WIN_LONG_PATH_THRESHOLD = 180
_WIN_WORKTREE_FALLBACK_LEN = 240


def _win_short_path(path: Path) -> str:
    raw = str(path)
    if os.name != "nt" or len(raw) < _WIN_LONG_PATH_THRESHOLD:
        return raw
    win_dll = getattr(ctypes, "WinDLL", None)
    if not callable(win_dll):
        return raw
    kernel32 = win_dll("kernel32", use_last_error=True)
    get_short = getattr(kernel32, "GetShortPathNameW", None)
    if not callable(get_short):
        return raw
    buf = ctypes.create_unicode_buffer(4096)
    query = f"\\\\?\\{raw}" if len(raw) >= 248 and not raw.startswith("\\\\?\\") else raw
    n = get_short(query, buf, len(buf))
    if isinstance(n, int) and 0 < n < len(buf):
        short = buf.value.removeprefix("\\\\?\\")
        if short:
            return short
    return raw


class WorktreeError(RuntimeError):
    ...


def _check_task_id(task_id: str) -> str:
    if not is_valid_task_id(task_id):
        raise WorktreeError(f"不合法的任務 ID：{task_id!r}")
    return task_id


@dataclass
class Worktree:
    task_id: str
    path: Path
    workdir: Path
    branch: str
    created: bool = False


@dataclass(frozen=True)
class ActiveWorktreeState:
    worktree_id: str
    path: str
    branch: str
    original_workdir: str
    is_remote: bool = False
    created_by_enter: bool = True


@dataclass
class MergeResult:
    ok: bool
    message: str
    conflicts: list[str]
    commit: str = ""


class WorktreeManager:
    def __init__(self, workdir: Path, git: str = "git"):
        self.workdir = Path(workdir).resolve()
        self.git_cmd = git
        self._toplevel_cache: Path | None = None

    def _git(self, *args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        run_cwd = _win_short_path(cwd or self.workdir)
        try:
            p = subprocess.run([self.git_cmd, "-c", "core.longpaths=true", *args], cwd=run_cwd, capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=120)
        except FileNotFoundError as e:
            raise WorktreeError("找不到 git 指令；worktree 隔離需要安裝 git") from e
        except subprocess.TimeoutExpired as e:
            raise WorktreeError(f"git {' '.join(args)} 逾時") from e
        if check and p.returncode != 0:
            raise WorktreeError(f"git {' '.join(args)} 失敗：{(p.stderr or p.stdout).strip()}")
        return p

    def toplevel(self) -> Path:
        if self._toplevel_cache is not None:
            return self._toplevel_cache
        p = self._git("rev-parse", "--show-toplevel", "--verify", "HEAD", check=False)
        lines = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
        if p.returncode != 0:
            if lines:
                raise WorktreeError("git repo 還沒有任何 commit，無法建立 worktree；請先 commit 一次")
            raise WorktreeError(f"工作目錄 {self.workdir} 不是 git repo，無法建立隔離工作區（不會退回主目錄工作）")
        if len(lines) < 2:
            raise WorktreeError("git repo 還沒有任何 commit，無法建立 worktree；請先 commit 一次")
        top = Path(lines[0]).resolve()
        self._toplevel_cache = top
        return top

    def is_git(self) -> bool:
        try:
            self.toplevel()
            return True
        except WorktreeError:
            return False

    def branch_for(self, task_id: str) -> str:
        tid = _check_task_id(task_id)
        return f"agent/task-{tid}"

    @staticmethod
    def _short_worktree_root(top: Path) -> Path:
        digest = hashlib.sha256(str(top).encode("utf-8", errors="replace")).hexdigest()[:16]
        return penna_home() / "worktrees" / digest

    def path_for(self, task_id: str) -> Path:
        tid = _check_task_id(task_id)
        top = self.toplevel()
        preferred = user_project_dir(top) / "worktrees" / f"task-{tid}"
        if os.name == "nt" and len(str(preferred)) >= _WIN_WORKTREE_FALLBACK_LEN:
            return self._short_worktree_root(top) / f"task-{tid}"
        return preferred

    def _worktree_roots(self, top: Path) -> tuple[Path, ...]:
        roots: list[Path] = [user_project_dir(top) / "worktrees"]
        if os.name == "nt":
            roots.append(self._short_worktree_root(top))
        roots.append(self.workdir / ".penna" / "worktrees")
        roots.append(top / ".penna" / "worktrees")
        return tuple(roots)

    @staticmethod
    def _key(p: Path) -> str:
        """比較路徑用：git 在 Windows 回傳 D:/a/b，Python 可能是 d:\\a\\b。"""
        return os.path.normcase(str(Path(p).resolve()))

    def _registered(self) -> dict[str, tuple[Path, str]]:
        out = self._git("worktree", "list", "--porcelain").stdout
        res, cur = {}, None
        for line in out.splitlines():
            if line.startswith("worktree "):
                path = Path(line[9:]).resolve()
                cur = self._key(path)
                res[cur] = (path, "")
            elif line.startswith("branch ") and cur is not None:
                res[cur] = (res[cur][0], line[7:].removeprefix("refs/heads/"))
        return res

    def list_all_worktrees(self) -> list[tuple[Path, str]]:
        """Return (resolved_path, branch_name) for all registered worktrees of this repo."""
        return list(self._registered().values())

    def dirty_path(self, path: Path) -> list[str]:
        """Return uncommitted porcelain paths inside the given working tree path."""
        out = self._git("status", "--porcelain", cwd=Path(path).resolve()).stdout
        return [line[3:] for line in out.splitlines() if line.strip()]

    def get(
        self,
        task_id: str,
        *,
        _registered: dict[str, tuple[Path, str]] | None = None,
        _top: Path | None = None,
    ) -> Worktree | None:
        tid = _check_task_id(task_id)
        top = _top if _top is not None else self.toplevel()
        registered = _registered if _registered is not None else self._registered()
        for root in self._worktree_roots(top):
            cand = (root / f"task-{tid}").resolve()
            entry = registered.get(self._key(cand))
            if entry is not None:
                reg_path, reg_branch = entry
                return Worktree(task_id, reg_path, self._sub(reg_path, top), reg_branch or self.branch_for(task_id))
        return None

    def _sub(self, wt_root: Path, top: Path | None = None) -> Path:
        resolved_top = top if top is not None else self.toplevel()
        try:
            rel = self.workdir.relative_to(resolved_top)
        except ValueError:      # Windows 大小寫不同
            rel = Path(os.path.relpath(self._key(self.workdir), self._key(resolved_top)))
            rel = Path() if str(rel) == "." else rel
        return wt_root / rel

    def ensure(self, task_id: str) -> Worktree:
        self.toplevel()
        existing = self.get(task_id)
        if existing is not None:
            return existing
        path, branch = self.path_for(task_id), self.branch_for(task_id)
        if path.exists() and any(path.iterdir()):
            raise WorktreeError(f"{path} 已存在但不是這個 repo 的 worktree；請手動處理後再認領")
        path.parent.mkdir(parents=True, exist_ok=True)
        has_branch = self._git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).returncode == 0
        branch_args = (branch,) if has_branch else ("-b", branch)
        ref_args = () if has_branch else ("HEAD",)
        target_arg = str(Path(_win_short_path(path.parent)) / path.name) if os.name == "nt" and len(str(path)) >= _WIN_LONG_PATH_THRESHOLD else str(path)
        self._git("worktree", "add", *branch_args, target_arg, *ref_args)
        wt = self.get(task_id)
        if wt is None:
            raise WorktreeError(f"建立 worktree 後在 git worktree list 找不到 {path}")
        wt.created = True
        return wt

    def _parse_main_dirty(self, out: str) -> list[str]:
        items: list[str] = []
        for line in out.splitlines():
            if not line.strip():
                continue
            entry = line[3:].strip()
            norm = entry.replace("\\", "/")
            if norm == ".penna" or norm.startswith(".penna/"):
                continue
            items.append(entry)
        return items

    def main_dirty(self) -> list[str]:
        """Return uncommitted changes in the main working tree (excluding `.penna/`)."""
        top = self.toplevel()
        out = self._git("status", "--porcelain", cwd=top).stdout
        return self._parse_main_dirty(out)

    def repo_status(self) -> tuple[bool, list[str]]:
        """Check git+HEAD validity and fresh uncommitted changes in the main working tree.

        Reuses cached immutable ``toplevel()`` without caching mutable dirty state.
        """
        try:
            top = self.toplevel()
        except WorktreeError:
            return False, []
        out = self._git("status", "--porcelain", cwd=top).stdout
        return True, self._parse_main_dirty(out)

    def dirty(
        self,
        task_id: str,
        *,
        _registered: dict[str, tuple[Path, str]] | None = None,
        _top: Path | None = None,
    ) -> list[str]:
        wt = self.get(task_id, _registered=_registered, _top=_top)
        if wt is None:
            return []
        out = self._git("status", "--porcelain", cwd=wt.path).stdout
        return [line[3:] for line in out.splitlines() if line.strip()]

    def commits_ahead(self, task_id: str) -> int:
        out = self._git("rev-list", "--count", f"HEAD..{self.branch_for(task_id)}", check=False)
        return int(out.stdout.strip() or 0) if out.returncode == 0 else 0

    def merge(self, task_id: str) -> MergeResult:
        top = self.toplevel()
        branch = self.branch_for(task_id)
        if self._git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).returncode != 0:
            raise WorktreeError(f"找不到分支 {branch}")
        dirty = self.dirty(task_id, _top=top)
        if dirty:
            raise WorktreeError(f"worktree 還有未 commit 的變更：{', '.join(dirty[:10])}")
        main_dirty = self._git("status", "--porcelain", "--untracked-files=no", cwd=top).stdout.strip()
        if main_dirty:
            raise WorktreeError("主目錄有未 commit 的變更，請先 commit 或 stash 再合併：\n" + main_dirty)
        ahead = self.commits_ahead(task_id)
        if ahead == 0:
            return MergeResult(True, f"{branch} 沒有新的 commit，不需要合併", [])
        p = self._git("merge", "--no-ff", "--no-edit", "-m", f"Merge task #{task_id} ({branch})", branch,
                      cwd=top, check=False)
        if p.returncode != 0:
            conflicts = self._git("diff", "--name-only", "--diff-filter=U", cwd=top, check=False).stdout.split()
            self._git("merge", "--abort", cwd=top, check=False)
            detail = (p.stdout + p.stderr).strip().splitlines()
            return MergeResult(False, "\n".join(detail[-5:]), conflicts)
        commit = self._git("rev-parse", "--short", "HEAD", cwd=top).stdout.strip()
        return MergeResult(True, f"已把 {branch} 的 {ahead} 個 commit 合併進主目錄（{commit}）", [], commit)

    def _delete_branch_if_unused(self, branch: str, *, force: bool = False) -> None:
        if not branch:
            return
        if any(b == branch for _, b in self._registered().values()):
            return
        if self._git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).returncode != 0:
            return
        self._git("branch", "-D" if force else "-d", branch, check=False)

    def _git_remove_worktree(self, wt_path: Path, *, already_clean: bool) -> None:
        target = _win_short_path(wt_path)
        if already_clean and not (os.name == "nt" and len(str(wt_path)) >= _WIN_LONG_PATH_THRESHOLD):
            self._git("worktree", "remove", target)
        else:
            self._git("worktree", "remove", "--force", target)

    def remove(self, task_id: str, *, force: bool = False) -> bool:
        """刪除 worktree（force=False 時保留分支且有未 commit 變更時拒絕；force=True 時強制移除並刪除分支）。"""
        wt = self.get(task_id)
        if wt is None:
            return False
        if not force:
            dirty = self.dirty_path(wt.path)
            if dirty:
                raise WorktreeError(f"worktree 有未 commit 的變更，不刪除：{', '.join(dirty[:10])}")
            self._git_remove_worktree(wt.path, already_clean=True)
        else:
            self._git_remove_worktree(wt.path, already_clean=False)
            self._delete_branch_if_unused(wt.branch, force=True)
        return True

    def remove_path(self, path: Path, branch: str = "", *, force: bool = False) -> bool:
        """Remove a registered git worktree by path, optionally deleting its branch if unused."""
        target = Path(path).resolve()
        registered = self._registered()
        entry = registered.get(self._key(target))
        if entry is None:
            return False
        if self._key(target) == self._key(self.toplevel()):
            raise WorktreeError("無法刪除主 repo 工作目錄")
        wt_path, reg_branch = entry
        if not force:
            dirty = self.dirty_path(wt_path)
            if dirty:
                raise WorktreeError(f"worktree 有未 commit 的變更，不刪除：{', '.join(dirty[:10])}")
            self._git_remove_worktree(wt_path, already_clean=True)
        else:
            self._git_remove_worktree(wt_path, already_clean=False)
        target_branch = branch or reg_branch
        if target_branch:
            self._delete_branch_if_unused(target_branch, force=force)
        return True

    def list(self) -> list[Worktree]:
        try:
            top = self.toplevel()
        except WorktreeError:
            return []
        roots = {self._key(root) for root in self._worktree_roots(top)}
        out = []
        for path, branch in self._registered().values():
            if self._key(path.parent) in roots and path.name.startswith("task-"):
                out.append(Worktree(path.name[5:], path, self._sub(path, top), branch))
        return out
