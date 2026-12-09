"""/rewind keeps the state it replaces as a checkpoint (so the rewind can be undone) and says why it failed."""

from __future__ import annotations

import re

import pytest

from penna.cli.commands import dispatch
from penna.permission.checkpoint import (GIT_FAILED, NOT_FOUND, NOT_GIT, Checkpoint, CheckpointManager)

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


@pytest.mark.asyncio
async def test_the_undo_checkpoint_is_listed_labelled_and_survives_a_resume(tmp_path):
    repo = git_repo(tmp_path)
    app = repo_app(repo, persist=True)
    first = app.agent.services.checkpoints.snapshot("first", 1)
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    reset_out(app)
    await dispatch(f"/rewind {first.id}", app)
    undo = undo_id(out(app))

    reset_out(app)
    await dispatch("/rewind", app)
    assert f"#{undo}" in out(app) and "rewind 前的狀態" in out(app)

    fresh = CheckpointManager(repo)
    fresh.adopt(app.agent.scope.session.checkpoint_records())
    assert undo in [cp.id for cp in fresh.list()]


@pytest.mark.asyncio
async def test_rewind_latest_never_picks_an_undo_snapshot(tmp_path):
    repo = git_repo(tmp_path)
    app = repo_app(repo)
    mgr = app.agent.services.checkpoints
    mgr.snapshot("first", 1)
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    second = mgr.snapshot("second", 2)
    (repo / "a.txt").write_text("three\n", encoding="utf-8")
    reset_out(app)

    await dispatch("/rewind latest", app)
    assert (repo / "a.txt").read_text(encoding="utf-8") == "two\n"
    assert f"#{second.id} " in out(app)
    assert undo_id(out(app)) == second.id + 1

    (repo / "a.txt").write_text("four\n", encoding="utf-8")        # "latest" again: still the checkpoint, not the undo snapshot
    reset_out(app)
    await dispatch("/rewind latest", app)
    assert (repo / "a.txt").read_text(encoding="utf-8") == "two\n"
    assert f"#{second.id} " in out(app)


@pytest.mark.asyncio
async def test_the_undo_flag_survives_a_resume_so_latest_still_skips_it(tmp_path):
    repo = git_repo(tmp_path)
    app = repo_app(repo, persist=True)
    mgr = app.agent.services.checkpoints
    first = mgr.snapshot("first", 1)
    session = app.agent.scope.session
    session.log("checkpoint", **first.record())
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    await dispatch("/rewind latest", app)

    fresh = CheckpointManager(repo)
    fresh.adopt(session.checkpoint_records())
    assert [(c.label, c.undo) for c in fresh.list()] == [("first", False), ("rewind 前的狀態", True)]
    (repo / "a.txt").write_text("three\n", encoding="utf-8")
    assert fresh.restore().checkpoint.id == first.id


@pytest.mark.asyncio
async def test_rewind_outside_a_git_repo_says_so_instead_of_not_found(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/rewind 1", app)
    assert "不是 git repo" in out(app) and "找不到檢查點快照" not in out(app)


@pytest.mark.asyncio
async def test_rewind_of_an_unknown_id_in_a_repo_says_not_found(tmp_path):
    app = make_app(git_repo(tmp_path))
    await dispatch("/rewind 999", app)
    assert "找不到檢查點快照：999" in out(app)
    assert "git 執行失敗" not in out(app) and "不是 git repo" not in out(app)


@pytest.mark.asyncio
async def test_rewind_reports_the_first_line_of_the_git_error_and_where_the_undo_is(tmp_path):
    repo = git_repo(tmp_path)
    app = repo_app(repo)
    mgr = app.agent.services.checkpoints
    mgr._checkpoints.append(Checkpoint(id=7, tree_sha="deadbeef" * 5, label="broken", turn=0))
    mgr._next_id = 8
    (repo / "a.txt").write_text("edited\n", encoding="utf-8")
    reset_out(app)

    await dispatch("/rewind 7", app)
    text = out(app)
    assert re.search(r"git 執行失敗：\S.*", text) and "已回溯" not in text
    assert (repo / "a.txt").read_text(encoding="utf-8") == "edited\n"
    assert "用 /rewind 8 還原" in text            # the state before the failed attempt is a checkpoint too


@pytest.mark.asyncio
async def test_rewind_reports_a_missing_git_binary_as_a_git_failure(tmp_path):
    app = make_app(tmp_path)
    app.agent.services.checkpoints = CheckpointManager(tmp_path, git="no-such-git-binary-xyz")
    await dispatch("/rewind 1", app)
    assert "git 執行失敗：無法執行 git" in out(app) and "不是 git repo" not in out(app)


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
