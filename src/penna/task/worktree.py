from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from penna.task.store import is_valid_task_id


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
        try:
            p = subprocess.run([self.git_cmd, *args], cwd=str(cwd or self.workdir), capture_output=True,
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

    def path_for(self, task_id: str) -> Path:
        tid = _check_task_id(task_id)
        return self.workdir / ".penna" / "worktrees" / f"task-{tid}"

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
        path = self.path_for(task_id).resolve()
        registered = _registered if _registered is not None else self._registered()
        if self._key(path) not in registered:
            return None
        return Worktree(task_id, path, self._sub(path, _top), self.branch_for(task_id))

    def _sub(self, wt_root: Path, top: Path | None = None) -> Path:
        resolved_top = top if top is not None else self.toplevel()
        try:
            rel = self.workdir.relative_to(resolved_top)
        except ValueError:      # Windows 大小寫不同
            rel = Path(os.path.relpath(self._key(self.workdir), self._key(resolved_top)))
            rel = Path() if str(rel) == "." else rel
        return wt_root / rel

    def _add_agent_dir_to_git_exclude(self) -> None:
        common = self._git("rev-parse", "--git-common-dir").stdout.strip()
        exclude = (self.workdir / common).resolve() / "info" / "exclude" if not Path(common).is_absolute() \
            else Path(common) / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if not any(line.strip() in (".penna/", ".penna", "/.penna/") for line in text.splitlines()):
            exclude.write_text(text + ("" if text.endswith("\n") or not text else "\n") + ".penna/\n", encoding="utf-8")

    def ensure(self, task_id: str) -> Worktree:
        self.toplevel()
        existing = self.get(task_id)
        if existing is not None:
            return existing
        path, branch = self.path_for(task_id), self.branch_for(task_id)
        if path.exists() and any(path.iterdir()):
            raise WorktreeError(f"{path} 已存在但不是這個 repo 的 worktree；請手動處理後再認領")
        self._add_agent_dir_to_git_exclude()
        path.parent.mkdir(parents=True, exist_ok=True)
        has_branch = self._git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).returncode == 0
        if has_branch:
            self._git("worktree", "add", str(path), branch)
        else:
            self._git("worktree", "add", "-b", branch, str(path), "HEAD")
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

    def remove(self, task_id: str, *, force: bool = False) -> bool:
        """刪除 worktree（force=False 時保留分支且有未 commit 變更時拒絕；force=True 時強制移除並刪除分支）。"""
        wt = self.get(task_id)
        if wt is None:
            return False
        if not force:
            dirty = self.dirty_path(wt.path)
            if dirty:
                raise WorktreeError(f"worktree 有未 commit 的變更，不刪除：{', '.join(dirty[:10])}")
            self._git("worktree", "remove", str(wt.path))
        else:
            self._git("worktree", "remove", "--force", str(wt.path))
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
            self._git("worktree", "remove", str(wt_path))
        else:
            self._git("worktree", "remove", "--force", str(wt_path))
        target_branch = branch or reg_branch
        if target_branch:
            self._delete_branch_if_unused(target_branch, force=force)
        return True

    def list(self) -> list[Worktree]:
        try:
            top = self.toplevel()
        except WorktreeError:
            return []
        root = self._key(self.workdir / ".penna" / "worktrees")
        out = []
        for path, branch in self._registered().values():
            if self._key(path.parent) == root and path.name.startswith("task-"):
                out.append(Worktree(path.name[5:], path, self._sub(path, top), branch))
        return out
