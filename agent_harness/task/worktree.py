"""任務綁定的 git worktree（隔離工作區）。

只有 `isolation=worktree` 的任務會用到：
- 認領時在 `<repo>/.agent/worktrees/task-<id>` 從目前的 HEAD 建立分支 `agent/task-<id>`。
  工作目錄不是 git repo（或還沒有任何 commit）時直接失敗，任務改成 needs_attention，不會退回主目錄工作。
- 標成 completed 前，worktree 裡不能有未 commit 的變更。
- 合併由 lead 用 MergeTaskWorktree 提出，每次都要使用者同意（不提供一律允許）：
  `git merge --no-ff agent/task-<id>`；有衝突就 `git merge --abort`，主目錄維持原狀，任務改成 needs_attention。
- 合併成功後刪除 worktree（`git worktree remove`，不加 --force），保留分支。有未 commit 變更的 worktree 永遠不刪。
- 第一次建立 worktree 時把 `.agent/` 加進 `.git/info/exclude`（只影響本機），避免主目錄 `git add .` 把 worktree 當成內嵌 repo 加進去。
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


class WorktreeError(RuntimeError):
    """worktree 操作失敗。訊息直接回給模型。"""


@dataclass
class Worktree:
    task_id: str
    path: Path          # worktree 根目錄
    workdir: Path       # 對應原工作目錄的位置（工作目錄是 repo 子目錄時 = path / 相對路徑）
    branch: str
    created: bool = False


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

    # ---- git ------------------------------------------------------------
    def _git(self, *args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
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
        p = self._git("rev-parse", "--show-toplevel", check=False)
        if p.returncode != 0:
            raise WorktreeError(f"工作目錄 {self.workdir} 不是 git repo，無法建立隔離工作區（不會退回主目錄工作）")
        if self._git("rev-parse", "--verify", "-q", "HEAD", check=False).returncode != 0:
            raise WorktreeError("git repo 還沒有任何 commit，無法建立 worktree；請先 commit 一次")
        return Path(p.stdout.strip()).resolve()

    def is_git(self) -> bool:
        try:
            self.toplevel()
            return True
        except WorktreeError:
            return False

    # ---- 路徑 -----------------------------------------------------------
    def branch_for(self, task_id: str) -> str:
        return f"agent/task-{task_id}"

    def path_for(self, task_id: str) -> Path:
        return self.workdir / ".agent" / "worktrees" / f"task-{task_id}"

    @staticmethod
    def _key(p: Path) -> str:
        """比較路徑用：git 在 Windows 回傳 D:/a/b，Python 可能是 d:\\a\\b。"""
        return os.path.normcase(str(Path(p).resolve()))

    def _registered(self) -> dict[str, tuple[Path, str]]:
        """git worktree list 裡的 {路徑鍵: (路徑, 分支)}。"""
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

    def get(self, task_id: str) -> Worktree | None:
        path = self.path_for(task_id).resolve()
        if self._key(path) not in self._registered():
            return None
        return Worktree(task_id, path, self._sub(path), self.branch_for(task_id))

    def _sub(self, wt_root: Path) -> Path:
        top = self.toplevel()
        try:
            rel = self.workdir.relative_to(top)
        except ValueError:      # Windows 大小寫不同
            rel = Path(os.path.relpath(self._key(self.workdir), self._key(top)))
            rel = Path() if str(rel) == "." else rel
        return wt_root / rel

    def _exclude_agent_dir(self) -> None:
        common = self._git("rev-parse", "--git-common-dir").stdout.strip()
        exclude = (self.workdir / common).resolve() / "info" / "exclude" if not Path(common).is_absolute() \
            else Path(common) / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if not any(line.strip() in (".agent/", ".agent", "/.agent/") for line in text.splitlines()):
            exclude.write_text(text + ("" if text.endswith("\n") or not text else "\n") + ".agent/\n", encoding="utf-8")

    # ---- 操作 -----------------------------------------------------------
    def ensure(self, task_id: str) -> Worktree:
        """取得任務的 worktree，沒有就建立。"""
        self.toplevel()
        existing = self.get(task_id)
        if existing is not None:
            return existing
        path, branch = self.path_for(task_id), self.branch_for(task_id)
        if path.exists() and any(path.iterdir()):
            raise WorktreeError(f"{path} 已存在但不是這個 repo 的 worktree；請手動處理後再認領")
        self._exclude_agent_dir()
        path.parent.mkdir(parents=True, exist_ok=True)
        has_branch = self._git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False).returncode == 0
        if has_branch:      # 之前合併過或中斷過的分支：直接接著用
            self._git("worktree", "add", str(path), branch)
        else:
            self._git("worktree", "add", "-b", branch, str(path), "HEAD")
        wt = self.get(task_id)
        if wt is None:
            raise WorktreeError(f"建立 worktree 後在 git worktree list 找不到 {path}")
        wt.created = True
        return wt

    def dirty(self, task_id: str) -> list[str]:
        wt = self.get(task_id)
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
        dirty = self.dirty(task_id)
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

    def remove(self, task_id: str) -> bool:
        """刪除 worktree（保留分支）。有未 commit 變更時拒絕。回傳是否真的刪了。"""
        wt = self.get(task_id)
        if wt is None:
            return False
        dirty = self.dirty(task_id)
        if dirty:
            raise WorktreeError(f"worktree 有未 commit 的變更，不刪除：{', '.join(dirty[:10])}")
        self._git("worktree", "remove", str(wt.path))
        return True

    def list(self) -> list[Worktree]:
        try:
            self.toplevel()
        except WorktreeError:
            return []
        root = self._key(self.workdir / ".agent" / "worktrees")
        out = []
        for path, branch in self._registered().values():
            if self._key(path.parent) == root and path.name.startswith("task-"):
                out.append(Worktree(path.name[5:], path, self._sub(path), branch))
        return out
