"""/rewind keeps the state it replaces as a checkpoint (so the rewind can be undone) and says why it failed."""

from __future__ import annotations

import re

import pytest

from penna.cli.commands import dispatch
from penna.permission.checkpoint import GIT_FAILED, NOT_FOUND, NOT_GIT, CheckpointManager

from .helpers.cov_cli_commands import git_repo, make_app, out, reset_out


def repo_app(repo, **kw):
    app = make_app(repo, **kw)
    app.agent.services.checkpoints = CheckpointManager(repo)
    return app


def undo_id(text: str) -> int:
    found = re.search(r"回溯前的狀態已存成檢查點 #(\d+)", text)
    assert found, text
    return int(found.group(1))


@pytest.mark.asyncio
async def test_a_rewind_can_be_undone_with_the_checkpoint_it_prints(tmp_path):
    repo = git_repo(tmp_path)
    app = repo_app(repo, persist=True)
    first = app.agent.services.checkpoints.snapshot("first", 1)
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    (repo / "new.txt").write_text("made after the checkpoint\n", encoding="utf-8")
    reset_out(app)

    await dispatch(f"/rewind {first.id}", app)
    assert (repo / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert not (repo / "new.txt").exists()
    undo = undo_id(out(app))

    reset_out(app)
    await dispatch(f"/rewind {undo}", app)
    assert (repo / "a.txt").read_text(encoding="utf-8") == "two\n"
    assert (repo / "new.txt").read_text(encoding="utf-8") == "made after the checkpoint\n"


def test_restore_separates_the_three_failures_and_never_restores_without_a_pre_snapshot(tmp_path):
    (tmp_path / "repo").mkdir()
    repo = git_repo(tmp_path / "repo")
    mgr = CheckpointManager(repo)
    assert mgr.restore(1).problem == NOT_FOUND
    cp = mgr.snapshot("one")
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    assert mgr.restore(cp.id + 5, undo_label="before").problem == NOT_FOUND
    assert [c.id for c in mgr.list()] == [cp.id]                # a missing target takes no pre-snapshot

    plain = tmp_path / "plain"
    plain.mkdir()
    assert CheckpointManager(plain).restore(1).problem == NOT_GIT
    assert CheckpointManager(plain, git="no-such-git-binary-xyz").restore(1).problem == GIT_FAILED

    mgr.snapshot = lambda *a, **kw: None                        # the pre-snapshot cannot be taken: nothing is restored
    result = mgr.restore(cp.id, undo_label="before")
    assert result.problem == GIT_FAILED and result.checkpoint is None
    assert (repo / "a.txt").read_text(encoding="utf-8") == "changed\n"
