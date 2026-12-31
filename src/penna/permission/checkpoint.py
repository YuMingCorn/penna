"""Temporary-index Git workspace snapshots and rewind checkpoint manager."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from penna.config.primitives import env_copy

RECORD_EXCLUDES = (":(exclude,glob)**/.penna/traces/**",)
MAX_SUMMARY_PATHS = 50
TREE_ID = re.compile(r"[0-9a-f]{1,64}")


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _as_int(raw: object) -> int:
    if isinstance(raw, (int, float, str, bytes, bytearray)):
        return int(raw)
    raise TypeError(f"expected int-convertible value, got {type(raw).__name__}")


class _CheckpointRecordBase(TypedDict):
    id: int
    tree_sha: str
    label: str
    turn: int
    files: list[str]
    file_count: int
    undo: bool


class CheckpointRecord(_CheckpointRecordBase, total=False):
    msg_index: int
    epoch: int


@dataclass(frozen=True)
class Checkpoint:
    id: int
    tree_sha: str
    label: str
    turn: int = 0
    files: tuple[str, ...] = ()
    file_count: int = 0
    undo: bool = False          # /rewind 回溯之前存下的狀態；「最新」檢查點不算它，不然連續回溯會在兩個狀態之間來回跳
    msg_index: int | None = None
    epoch: int = 0

    def record(self) -> CheckpointRecord:
        out: CheckpointRecord = {
            "id": self.id,
            "tree_sha": self.tree_sha,
            "label": self.label,
            "turn": self.turn,
            "files": list(self.files),
            "file_count": self.file_count,
            "undo": self.undo,
        }
        if self.msg_index is not None:
            out["msg_index"] = self.msg_index
        if self.epoch:
            out["epoch"] = self.epoch
        return out

    @classmethod
    def from_record(cls, r: Mapping[str, object]) -> Checkpoint | None:
        try:
            tree_sha = str(r["tree_sha"])
            if not TREE_ID.fullmatch(tree_sha):
                return None
            raw_msg_index = r.get("msg_index")
            if raw_msg_index is None:
                msg_index: int | None = None
            elif isinstance(raw_msg_index, bool):
                return None
            else:
                msg_index = _as_int(raw_msg_index)
            raw_epoch = r.get("epoch", 0)
            if raw_epoch is None:
                epoch = 0
            elif isinstance(raw_epoch, bool):
                return None
            else:
                epoch = _as_int(raw_epoch)
            raw_files = r.get("files")
            if not raw_files:
                files: tuple[str, ...] = ()
            elif isinstance(raw_files, Iterable) and not isinstance(raw_files, (str, bytes)):
                files = tuple(str(f) for f in raw_files)
            else:
                return None
            return cls(
                id=_as_int(r["id"]),
                tree_sha=tree_sha,
                label=str(r.get("label") or ""),
                turn=_as_int(r.get("turn") or 0),
                files=files,
                file_count=_as_int(r.get("file_count") or 0),
                undo=bool(r.get("undo")),
                msg_index=msg_index,
                epoch=epoch,
            )
        except (KeyError, TypeError, ValueError):
            return None


NOT_FOUND = "not_found"
NOT_GIT = "not_git"
GIT_FAILED = "git_failed"
CANNOT_RUN_GIT = "無法執行 git（找不到 git，或超過時間）"


@dataclass(frozen=True)
class RewindResult:
    """checkpoint 是還原到的快照；undo 是還原之前存下的目前狀態（/rewind <undo.id> 回到回溯前）。
    problem 為空表示成功，否則是 NOT_FOUND、NOT_GIT 或 GIT_FAILED，detail 是 git 的第一行錯誤訊息。"""
    checkpoint: Checkpoint | None = None
    undo: Checkpoint | None = None
    problem: str = ""
    detail: str = ""


class CheckpointManager:
    def __init__(self, workdir: Path, git: str = "git", *, disabled_reason: str = "") -> None:
        self._disabled_reason = disabled_reason
        self.workdir = workdir if disabled_reason else Path(workdir).resolve()
        self.git_cmd = git
        self._checkpoints: list[Checkpoint] = []
        self._next_id: int = 1
        self._last_error = ""       # 最近一次失敗的 git 指令的第一行錯誤訊息；成功的指令把它清空

    @property
    def disabled_reason(self) -> str:
        return self._disabled_reason

    def set_workdir(self, workdir: Path) -> None:
        """Update the target workspace directory for subsequent checkpoints."""
        self.workdir = workdir if self._disabled_reason else Path(workdir).resolve()

    def _git(
        self,
        *args: str,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str] | None:
        try:
            done = subprocess.run(
                [self.git_cmd, "-c", "core.longpaths=true", *args],
                cwd=str(cwd or self.workdir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            self._last_error = CANNOT_RUN_GIT
            return None
        self._last_error = "" if done.returncode == 0 else _first_line(done.stderr)
        return done

    def _repo_paths(self) -> tuple[Path, Path | None] | None:
        p = self._git("rev-parse", "--show-toplevel", "--git-dir")
        if p is None or p.returncode != 0:
            return None
        lines = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
        if not lines:
            return None
        toplevel = Path(lines[0]).resolve()
        if len(lines) < 2:
            return toplevel, None
        gdir = Path(lines[1])
        git_dir = gdir.resolve() if gdir.is_absolute() else (self.workdir / gdir).resolve()
        return toplevel, git_dir

    def _toplevel(self) -> Path | None:
        paths = self._repo_paths()
        return paths[0] if paths is not None else None

    def is_git(self) -> bool:
        if self._disabled_reason:
            return False
        return self._toplevel() is not None

    def snapshot(self, label: str = "", turn: int = 0, *, undo: bool = False,
                 msg_index: int | None = None, epoch: int = 0) -> Checkpoint | None:
        if self._disabled_reason:
            return None
        paths = self._repo_paths()
        if paths is None:
            return None
        return self._snapshot_with_paths(
            paths[0], paths[1], label=label, turn=turn, undo=undo, msg_index=msg_index, epoch=epoch,
        )

    def _snapshot_with_paths(
        self,
        toplevel: Path,
        git_dir: Path | None,
        *,
        label: str = "",
        turn: int = 0,
        undo: bool = False,
        msg_index: int | None = None,
        epoch: int = 0,
    ) -> Checkpoint | None:
        with tempfile.TemporaryDirectory(prefix="agent-cp-") as tmpdir:
            temp_index = Path(tmpdir) / "index"
            if git_dir is not None:
                real_index = git_dir / "index"
                if real_index.is_file():
                    try:
                        shutil.copy2(real_index, temp_index)
                    except OSError:
                        pass

            env = env_copy({"GIT_INDEX_FILE": str(temp_index)})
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
                        files=tuple(files[:MAX_SUMMARY_PATHS]), file_count=len(files), undo=undo,
                        msg_index=msg_index, epoch=epoch)
        self._next_id += 1
        self._checkpoints.append(cp)
        return cp

    def _changed_files(self, toplevel: Path, tree_sha: str) -> list[str]:
        res = self._git("diff-tree", "-r", "--name-only", "--no-commit-id", "HEAD", tree_sha, cwd=toplevel)
        if res is None or res.returncode != 0:
            res = self._git("ls-tree", "-r", "--name-only", tree_sha, cwd=toplevel)
        if res is None or res.returncode != 0:
            return []
        return [line for line in res.stdout.splitlines() if line]

    def adopt(self, records: Iterable[Mapping[str, object]]) -> None:
        adopted: list[Checkpoint] = []
        for r in records:
            cp = Checkpoint.from_record(r)
            if cp is not None:
                adopted.append(cp)
        self._checkpoints = adopted
        self._next_id = max((c.id for c in adopted), default=0) + 1

    def rewind(self, checkpoint_id: int | None = None) -> Checkpoint | None:
        """還原到快照，失敗回 None；要知道原因、或要先存下目前狀態才能復原，用 restore。"""
        return self.restore(checkpoint_id).checkpoint

    def restore(self, checkpoint_id: int | None = None, *, undo_label: str | None = None,
                undo_turn: int = 0) -> RewindResult:
        """把工作區還原到快照（None＝最新一個）。給了 undo_label 就先把目前的工作區存成新快照（result.undo），
        那個快照存不下來就不還原。找不到快照、不是 git repo、git 失敗是三種不同的結果（result.problem）。"""
        if self._disabled_reason:
            return RewindResult(problem=NOT_GIT, detail=self._disabled_reason)
        target: Checkpoint | None
        if not self._checkpoints:
            target = None
        elif checkpoint_id is None:
            target = next((c for c in reversed(self._checkpoints) if not c.undo), None)
        else:
            target = next((c for c in self._checkpoints if c.id == checkpoint_id), None)
        paths = self._repo_paths()
        if paths is None:
            if self._last_error == CANNOT_RUN_GIT:
                return RewindResult(problem=GIT_FAILED, detail=CANNOT_RUN_GIT)
            return RewindResult(problem=NOT_GIT, detail=self._last_error)
        toplevel, git_dir = paths
        if target is None:
            return RewindResult(problem=NOT_FOUND)

        undo: Checkpoint | None = None
        if undo_label is not None:       # 目標先決定再拍：不然 latest 會指到剛拍的這一張
            undo = self._snapshot_with_paths(toplevel, git_dir, label=undo_label, turn=undo_turn, undo=True)
            if undo is None:
                return RewindResult(problem=GIT_FAILED,
                                    detail=f"還原前存不下目前的工作區，沒有動任何檔案（{self._last_error or '原因不明'}）")

        with tempfile.TemporaryDirectory(prefix="agent-cp-") as tmpdir:
            temp_index = Path(tmpdir) / "index"
            env = env_copy({"GIT_INDEX_FILE": str(temp_index)})

            # Populate temp index with current working tree so read-tree --reset -u
            # accurately updates modified files, recreates deleted files, and removes
            # files created after the checkpoint.
            add_res = self._git("add", "-A", "--", ".", *RECORD_EXCLUDES, cwd=toplevel, env=env)
            if add_res is None or add_res.returncode != 0:
                return RewindResult(undo=undo, problem=GIT_FAILED, detail=self._last_error)

            reset_res = self._git("read-tree", "--reset", "-u", target.tree_sha, cwd=toplevel, env=env)
            if reset_res is None or reset_res.returncode != 0:
                return RewindResult(undo=undo, problem=GIT_FAILED, detail=self._last_error)

        return RewindResult(checkpoint=target, undo=undo)

    def list(self) -> list[Checkpoint]:
        if self._disabled_reason:
            return []
        return list(self._checkpoints)
