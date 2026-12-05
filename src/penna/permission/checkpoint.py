"""Turn-level git-tree checkpointing for safe workspace rewind.

Snapshots the working tree using an isolated temporary `GIT_INDEX_FILE`
(`git add -A` + `git write-tree`) so the user's real git index, staged changes,
branches, and commit history (`HEAD`) are never modified.

The harness's own records (`.agent/sessions/`, `.agent/traces/`) are excluded from both the
snapshot and the restore: a rewind must never delete the transcript or trace of the run it rewinds.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

# 不進快照、也不會被 rewind 刪掉的執行紀錄（任何深度的 .agent，工作目錄可能是 repo 的子資料夾）
RECORD_EXCLUDES = (":(exclude,glob)**/.agent/sessions/**", ":(exclude,glob)**/.agent/traces/**")
SUMMARY_FILES = 50   # 檔案摘要最多列幾個路徑
TREE_ID = re.compile(r"[0-9a-f]{1,64}")


@dataclass(frozen=True)
class Checkpoint:
    id: int
    tree_sha: str
    label: str
    turn: int = 0
    files: tuple[str, ...] = ()   # 快照和 HEAD 不同的檔案（最多 SUMMARY_FILES 個）；沒有 commit 時是快照裡的檔案
    file_count: int = 0           # 不同的檔案總數

    def record(self) -> dict[str, Any]:
        """寫進對話存檔的欄位（checkpoint 紀錄）。"""
        return {**asdict(self), "files": list(self.files)}


class CheckpointManager:
    """Manages non-invasive git tree snapshots for a workspace."""

    def __init__(self, workdir: Path, git: str = "git"):
        self.workdir = Path(workdir).resolve()
        self.git_cmd = git
        self._checkpoints: list[Checkpoint] = []
        self._next_id: int = 1

    def _git(
        self,
        *args: str,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess | None:
        try:
            return subprocess.run(
                [self.git_cmd, *args],
                cwd=str(cwd or self.workdir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return None

    def _toplevel(self) -> Path | None:
        p = self._git("rev-parse", "--show-toplevel")
        if p is None or p.returncode != 0:
            return None
        out = p.stdout.strip()
        return Path(out).resolve() if out else None

    def _git_dir(self, toplevel: Path) -> Path | None:
        p = self._git("rev-parse", "--git-dir", cwd=toplevel)
        if p is None or p.returncode != 0:
            return None
        raw = p.stdout.strip()
        if not raw:
            return None
        gdir = Path(raw)
        return gdir.resolve() if gdir.is_absolute() else (toplevel / gdir).resolve()

    def is_git(self) -> bool:
        return self._toplevel() is not None

    def snapshot(self, label: str = "", turn: int = 0) -> Checkpoint | None:
        """Snapshot the current working tree into a git tree object.

        Returns None safely if workdir is not a git repository.
        """
        toplevel = self._toplevel()
        if toplevel is None:
            return None

        git_dir = self._git_dir(toplevel)
        with tempfile.TemporaryDirectory(prefix="agent-cp-") as tmpdir:
            temp_index = Path(tmpdir) / "index"
            if git_dir is not None:
                real_index = git_dir / "index"
                if real_index.is_file():
                    try:
                        shutil.copy2(real_index, temp_index)
                    except OSError:
                        pass

            env = {**os.environ, "GIT_INDEX_FILE": str(temp_index)}
            add_res = self._git("add", "-A", "--", ".", *RECORD_EXCLUDES, cwd=toplevel, env=env)
            if add_res is None or add_res.returncode != 0:
                return None

            tree_res = self._git("write-tree", cwd=toplevel, env=env)
            if tree_res is None or tree_res.returncode != 0:
                return None

            tree_sha = tree_res.stdout.strip()
            if not tree_sha:
                return None

        files = self._changed_files(toplevel, tree_sha)
        cp = Checkpoint(id=self._next_id, tree_sha=tree_sha, label=label, turn=turn,
                        files=tuple(files[:SUMMARY_FILES]), file_count=len(files))
        self._next_id += 1
        self._checkpoints.append(cp)
        return cp

    def _changed_files(self, toplevel: Path, tree_sha: str) -> list[str]:
        """快照和 HEAD 不同的檔案；還沒有 commit 時是快照裡的所有檔案；git 失敗時是空的。"""
        res = self._git("diff-tree", "-r", "--name-only", "--no-commit-id", "HEAD", tree_sha, cwd=toplevel)
        if res is None or res.returncode != 0:
            res = self._git("ls-tree", "-r", "--name-only", tree_sha, cwd=toplevel)
        if res is None or res.returncode != 0:
            return []
        return [line for line in res.stdout.splitlines() if line]

    def adopt(self, records: Iterable[Mapping[str, Any]]) -> None:
        """換成某段對話存檔裡的檢查點（啟動時接續、/new、/resume），重啟後 /rewind 也找得到；之後拍的 id 接在後面。
        缺 id 或 tree_sha 的紀錄略過。"""
        adopted: list[Checkpoint] = []
        for r in records:
            try:
                tree_sha = str(r["tree_sha"])
                if not TREE_ID.fullmatch(tree_sha):
                    continue
                adopted.append(Checkpoint(id=int(r["id"]), tree_sha=tree_sha, label=str(r.get("label") or ""),
                                          turn=int(r.get("turn") or 0), files=tuple(str(f) for f in r.get("files") or ()),
                                          file_count=int(r.get("file_count") or 0)))
            except (KeyError, TypeError, ValueError):
                continue
        self._checkpoints = adopted
        self._next_id = max((c.id for c in adopted), default=0) + 1

    def rewind(self, checkpoint_id: int | None = None) -> Checkpoint | None:
        """Restore the working tree to the specified (or latest) checkpoint.

        Leaves git HEAD and the user's real git index untouched.
        """
        if not self._checkpoints:
            return None

        target: Checkpoint | None
        if checkpoint_id is None:
            target = self._checkpoints[-1]
        else:
            target = next((c for c in self._checkpoints if c.id == checkpoint_id), None)
        if target is None:
            return None

        toplevel = self._toplevel()
        if toplevel is None:
            return None

        with tempfile.TemporaryDirectory(prefix="agent-cp-") as tmpdir:
            temp_index = Path(tmpdir) / "index"
            env = {**os.environ, "GIT_INDEX_FILE": str(temp_index)}

            # Populate temp index with current working tree so read-tree --reset -u
            # accurately updates modified files, recreates deleted files, and removes
            # files created after the checkpoint.
            add_res = self._git("add", "-A", "--", ".", *RECORD_EXCLUDES, cwd=toplevel, env=env)
            if add_res is None or add_res.returncode != 0:
                return None

            reset_res = self._git("read-tree", "--reset", "-u", target.tree_sha, cwd=toplevel, env=env)
            if reset_res is None or reset_res.returncode != 0:
                return None

        return target

    def list(self) -> list[Checkpoint]:
        return list(self._checkpoints)
