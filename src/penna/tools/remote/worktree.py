"""Remote SSH git worktree lifecycle manager backed by RemoteWorkspace shell execution."""

from __future__ import annotations

import builtins
import posixpath
import shlex
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass

from penna.task.store import is_valid_task_id
from penna.task.worktree import MergeResult, WorktreeError
from penna.tools.remote.backend import RemoteWorkspace
from penna.tools.remote.transport import RemoteConnectionError, RemoteRpcError
from penna.utils.remote import normalize_remote_posix

__all__ = [
    "RemoteWorktree",
    "RemoteWorktreeManager",
]

_WIN_CMD_META_CHARS: frozenset[str] = frozenset(' \t&|<>^()%"!')


def _check_task_id(task_id: str) -> str:
    if not is_valid_task_id(task_id):
        raise WorktreeError(f"不合法的任務 ID：{task_id!r}")
    return task_id


def _win_quote_arg(arg: str) -> str:
    if not arg:
        return '""'
    if not any(ch in _WIN_CMD_META_CHARS for ch in arg):
        return arg
    quoted = subprocess.list2cmdline([arg])
    if not (quoted.startswith('"') and quoted.endswith('"')):
        return '"' + quoted.replace('"', '\\"') + '"'
    return quoted


def _format_git_command(git_cmd: str, argv: Sequence[str], *, platform: str) -> str:
    full_argv = [git_cmd, *argv]
    if platform == "win32":
        return " ".join(_win_quote_arg(tok) for tok in full_argv)
    return shlex.join(full_argv)


def _to_wire_posix(raw_path: str, *, platform: str) -> str:
    cleaned = raw_path.strip()
    if platform == "win32":
        cleaned = cleaned.replace("\\", "/")
        if len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha():
            cleaned = "/" + cleaned
    return normalize_remote_posix("/", cleaned)


def _to_git_arg_path(wire_path: str, *, platform: str) -> str:
    if (
        platform == "win32"
        and len(wire_path) >= 3
        and wire_path[0] == "/"
        and wire_path[2] == ":"
        and wire_path[1].isalpha()
    ):
        return wire_path[1:]
    return wire_path


def _path_key(wire_path: str, *, platform: str) -> str:
    norm = normalize_remote_posix("/", wire_path)
    return norm.lower() if platform == "win32" else norm


@dataclass(frozen=True)
class RemoteWorktree:
    """Metadata for a single git worktree managed on a Remote Target."""

    task_id: str
    path: str
    branch: str
    base: str


class RemoteWorktreeManager:
    """Manage git worktrees on a Remote Target by executing escaped git commands over RemoteWorkspace."""

    def __init__(self, remote: RemoteWorkspace, *, git: str = "git") -> None:
        self._remote: RemoteWorkspace = remote
        self._git_cmd: str = git
        self._toplevel_cache: str | None = None

    @property
    def remote(self) -> RemoteWorkspace:
        return self._remote

    async def _git(
        self,
        *args: str,
        cwd: str | None = None,
        check: bool = True,
    ) -> tuple[int, str]:
        info = await self._remote.ensure_connected()
        run_cwd = cwd if cwd is not None else self._remote.base_cwd
        cmd = _format_git_command(self._git_cmd, args, platform=info.platform)
        try:
            res = await self._remote.run_bash(cmd, cwd=run_cwd, timeout=120.0)
        except (RemoteConnectionError, RemoteRpcError) as err:
            raise WorktreeError(f"remote git {' '.join(args)} failed: {err}") from err
        if res.timed_out:
            raise WorktreeError(f"remote git {' '.join(args)} timed out")
        if res.cancelled:
            raise WorktreeError(f"remote git {' '.join(args)} cancelled")
        rc = res.exit_code if res.exit_code is not None else 1
        if check and rc != 0:
            raise WorktreeError(f"remote git {' '.join(args)} failed: {res.output.strip()}")
        return rc, res.output

    async def toplevel(self) -> str:
        """Return the normalized wire POSIX path of the remote git repository root."""
        if self._toplevel_cache is not None:
            return self._toplevel_cache
        info = await self._remote.ensure_connected()
        rc, out = await self._git(
            "rev-parse",
            "--show-toplevel",
            "--verify",
            "HEAD",
            cwd=self._remote.base_cwd,
            check=False,
        )
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        if rc != 0:
            if lines and not lines[0].lower().startswith("fatal:"):
                raise WorktreeError("remote git repo has no commits yet; create an initial commit first")
            raise WorktreeError(
                f"remote directory {self._remote.base_cwd} is not a git repo (or has no initial commit)"
            )
        if len(lines) < 2:
            raise WorktreeError("remote git repo has no commits yet; create an initial commit first")
        top = _to_wire_posix(lines[0], platform=info.platform)
        self._toplevel_cache = top
        return top

    async def is_git(self) -> bool:
        """Return True iff the remote workspace is a git repository with at least one commit."""
        try:
            await self.toplevel()
            return True
        except WorktreeError:
            return False

    def branch_for(self, task_id: str) -> str:
        """Return the canonical branch name for a worktree task id."""
        tid = _check_task_id(task_id)
        return f"agent/task-{tid}"

    async def path_for(self, task_id: str) -> str:
        """Return the canonical remote wire POSIX worktree path for task_id."""
        tid = _check_task_id(task_id)
        top = await self.toplevel()
        return posixpath.join(top, ".penna", "worktrees", f"task-{tid}")

    async def resolve_worktree_path(self, raw_path: str) -> str:
        """Normalize a user-provided remote worktree path against active_cwd into wire POSIX form."""
        info = await self._remote.ensure_connected()
        cleaned = raw_path.strip()
        if info.platform == "win32":
            cleaned = cleaned.replace("\\", "/")
            if len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha():
                cleaned = "/" + cleaned
        return normalize_remote_posix(self._remote.active_cwd, cleaned, home=info.home)

    async def _registered(self) -> dict[str, tuple[str, str]]:
        info = await self._remote.ensure_connected()
        _, out = await self._git("worktree", "list", "--porcelain", cwd=self._remote.base_cwd)
        res: dict[str, tuple[str, str]] = {}
        cur: str | None = None
        for line in out.splitlines():
            if line.startswith("worktree "):
                wt_wire = _to_wire_posix(line[9:].strip(), platform=info.platform)
                cur = _path_key(wt_wire, platform=info.platform)
                res[cur] = (wt_wire, "")
            elif line.startswith("branch ") and cur is not None:
                res[cur] = (res[cur][0], line[7:].strip().removeprefix("refs/heads/"))
        return res

    async def list_all_worktrees(self) -> list[tuple[str, str]]:
        """Return (wire_posix_path, branch_name) for all registered worktrees of the remote repo."""
        return list((await self._registered()).values())

    async def list(self) -> list[RemoteWorktree]:
        """Return all Penna-managed worktrees under <toplevel>/.penna/worktrees/task-*."""
        try:
            top = await self.toplevel()
        except WorktreeError:
            return []
        info = await self._remote.ensure_connected()
        root_key = _path_key(posixpath.join(top, ".penna", "worktrees"), platform=info.platform)
        out: list[RemoteWorktree] = []
        for path, branch in (await self._registered()).values():
            parent_dir = posixpath.dirname(path)
            base_name = posixpath.basename(path)
            if _path_key(parent_dir, platform=info.platform) == root_key and base_name.startswith("task-"):
                out.append(RemoteWorktree(task_id=base_name[5:], path=path, branch=branch, base=top))
        return out

    async def get(self, task_id: str) -> RemoteWorktree | None:
        """Return the registered RemoteWorktree for task_id, or None if absent."""
        top = await self.toplevel()
        path = await self.path_for(task_id)
        info = await self._remote.ensure_connected()
        reg = await self._registered()
        entry = reg.get(_path_key(path, platform=info.platform))
        if entry is None:
            return None
        wt_path, branch = entry
        return RemoteWorktree(
            task_id=task_id,
            path=wt_path,
            branch=branch or self.branch_for(task_id),
            base=top,
        )

    async def _add_agent_dir_to_git_exclude(self, top: str) -> None:
        info = await self._remote.ensure_connected()
        _, common_raw = await self._git("rev-parse", "--git-common-dir", cwd=top)
        common_s = common_raw.strip()
        if not common_s:
            return
        norm_common_in = common_s.replace("\\", "/") if info.platform == "win32" else common_s
        is_abs_win = (
            info.platform == "win32"
            and len(norm_common_in) >= 2
            and norm_common_in[1] == ":"
            and norm_common_in[0].isalpha()
        )
        if norm_common_in.startswith("/") or is_abs_win:
            common_wire = _to_wire_posix(norm_common_in, platform=info.platform)
        else:
            common_wire = normalize_remote_posix(top, norm_common_in)
        exclude_path = posixpath.join(common_wire, "info", "exclude")
        text = ""
        try:
            read_res = await self._remote.read_file(exclude_path)
            if read_res.data is not None:
                text = read_res.data.decode("utf-8", errors="replace")
        except RemoteRpcError as err:
            if err.code != "not_found":
                return
        except RemoteConnectionError:
            return
        if not any(line.strip() in (".penna/", ".penna", "/.penna/") for line in text.splitlines()):
            prefix = "" if (text.endswith("\n") or not text) else "\n"
            try:
                await self._remote.write_file(
                    exclude_path,
                    text + prefix + ".penna/\n",
                    create_parents=True,
                )
            except (RemoteConnectionError, RemoteRpcError):
                return

    async def ensure(self, task_id: str) -> RemoteWorktree:
        """Create or reuse the isolated remote git worktree for task_id."""
        top = await self.toplevel()
        existing = await self.get(task_id)
        if existing is not None:
            return existing
        path = await self.path_for(task_id)
        branch = self.branch_for(task_id)
        try:
            st = await self._remote.stat(path)
        except (RemoteConnectionError, RemoteRpcError) as err:
            raise WorktreeError(f"failed to stat remote worktree path {path}: {err}") from err
        if st.exists:
            if not st.is_dir:
                raise WorktreeError(f"{path} already exists and is not a directory")
            try:
                entries = await self._remote.listdir(path)
            except (RemoteConnectionError, RemoteRpcError) as err:
                raise WorktreeError(f"failed to inspect existing path {path}: {err}") from err
            if entries:
                raise WorktreeError(f"{path} already exists and is not a registered worktree of this repo")
        await self._add_agent_dir_to_git_exclude(top)
        info = await self._remote.ensure_connected()
        git_path = _to_git_arg_path(path, platform=info.platform)
        rc, _ = await self._git(
            "rev-parse",
            "--verify",
            "-q",
            f"refs/heads/{branch}",
            cwd=top,
            check=False,
        )
        if rc == 0:
            await self._git("worktree", "add", git_path, branch, cwd=top)
        else:
            await self._git("worktree", "add", "-b", branch, git_path, "HEAD", cwd=top)
        wt = await self.get(task_id)
        if wt is None:
            raise WorktreeError(f"worktree {path} was not found in git worktree list after creation")
        return wt

    async def dirty_path(self, path: str) -> builtins.list[str]:
        """Return uncommitted porcelain paths inside the given remote working tree path."""
        _, out = await self._git("status", "--porcelain", cwd=path)
        return [line[3:] for line in out.splitlines() if line.strip()]

    async def dirty(self, task_id: str) -> builtins.list[str]:
        """Return uncommitted porcelain paths inside the remote worktree for task_id."""
        wt = await self.get(task_id)
        if wt is None:
            return []
        return await self.dirty_path(wt.path)

    async def commits_ahead(self, task_id: str) -> int:
        """Return the number of commits on task_id's branch ahead of HEAD."""
        top = await self.toplevel()
        rc, out = await self._git(
            "rev-list",
            "--count",
            f"HEAD..{self.branch_for(task_id)}",
            cwd=top,
            check=False,
        )
        return int(out.strip() or 0) if rc == 0 else 0

    async def merge(self, task_id: str) -> MergeResult:
        """Merge task_id's branch into the main remote working tree with git merge --no-ff."""
        top = await self.toplevel()
        branch = self.branch_for(task_id)
        rc, _ = await self._git(
            "rev-parse",
            "--verify",
            "-q",
            f"refs/heads/{branch}",
            cwd=top,
            check=False,
        )
        if rc != 0:
            raise WorktreeError(f"找不到分支 {branch}")
        dirty = await self.dirty(task_id)
        if dirty:
            raise WorktreeError(f"worktree 還有未 commit 的變更：{', '.join(dirty[:10])}")
        _, main_dirty_out = await self._git(
            "status",
            "--porcelain",
            "--untracked-files=no",
            cwd=top,
        )
        main_dirty = main_dirty_out.strip()
        if main_dirty:
            raise WorktreeError("主目錄有未 commit 的變更，請先 commit 或 stash 再合併：\n" + main_dirty)
        ahead = await self.commits_ahead(task_id)
        if ahead == 0:
            return MergeResult(True, f"{branch} 沒有新的 commit，不需要合併", [])
        merge_rc, merge_out = await self._git(
            "merge",
            "--no-ff",
            "--no-edit",
            "-m",
            f"Merge task #{task_id} ({branch})",
            branch,
            cwd=top,
            check=False,
        )
        if merge_rc != 0:
            _, conf_out = await self._git(
                "diff",
                "--name-only",
                "--diff-filter=U",
                cwd=top,
                check=False,
            )
            conflicts = conf_out.split()
            await self._git("merge", "--abort", cwd=top, check=False)
            detail = merge_out.strip().splitlines()
            return MergeResult(False, "\n".join(detail[-5:]), conflicts)
        _, sha_out = await self._git("rev-parse", "--short", "HEAD", cwd=top)
        commit = sha_out.strip()
        return MergeResult(True, f"已把 {branch} 的 {ahead} 個 commit 合併進主目錄（{commit}）", [], commit)

    async def _delete_branch_if_unused(self, branch: str, *, top: str, force: bool) -> None:
        if not branch:
            return
        reg = await self._registered()
        if any(b == branch for _, b in reg.values()):
            return
        rc, _ = await self._git(
            "rev-parse",
            "--verify",
            "-q",
            f"refs/heads/{branch}",
            cwd=top,
            check=False,
        )
        if rc != 0:
            return
        await self._git("branch", "-D" if force else "-d", branch, cwd=top, check=False)

    async def remove(self, task_id: str, *, force: bool = False) -> bool:
        """Remove a remote worktree by task_id; when force=True also delete its branch."""
        wt = await self.get(task_id)
        if wt is None:
            return False
        info = await self._remote.ensure_connected()
        top = await self.toplevel()
        git_path = _to_git_arg_path(wt.path, platform=info.platform)
        if not force:
            dirty = await self.dirty_path(wt.path)
            if dirty:
                raise WorktreeError(f"worktree 有未 commit 的變更，不刪除：{', '.join(dirty[:10])}")
            await self._git("worktree", "remove", git_path, cwd=top)
        else:
            await self._git("worktree", "remove", "--force", git_path, cwd=top)
            await self._delete_branch_if_unused(wt.branch, top=top, force=True)
        return True

    async def remove_path(self, path: str, branch: str = "", *, force: bool = False) -> bool:
        """Remove a registered remote git worktree by wire POSIX path."""
        info = await self._remote.ensure_connected()
        top = await self.toplevel()
        norm = _to_wire_posix(path, platform=info.platform)
        key = _path_key(norm, platform=info.platform)
        reg = await self._registered()
        entry = reg.get(key)
        if entry is None:
            return False
        if key == _path_key(top, platform=info.platform):
            raise WorktreeError("無法刪除主 repo 工作目錄")
        wt_path, reg_branch = entry
        git_path = _to_git_arg_path(wt_path, platform=info.platform)
        if not force:
            dirty = await self.dirty_path(wt_path)
            if dirty:
                raise WorktreeError(f"worktree 有未 commit 的變更，不刪除：{', '.join(dirty[:10])}")
            await self._git("worktree", "remove", git_path, cwd=top)
        else:
            await self._git("worktree", "remove", "--force", git_path, cwd=top)
        target_branch = branch or reg_branch
        if target_branch:
            await self._delete_branch_if_unused(target_branch, top=top, force=force)
        return True
