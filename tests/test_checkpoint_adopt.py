from __future__ import annotations

import subprocess

import pytest

from penna.permission.checkpoint import CheckpointManager


def record(tree_sha: str, id_: int = 1) -> dict:
    return {"id": id_, "tree_sha": tree_sha, "label": "x", "turn": 1, "files": [], "file_count": 0}


@pytest.mark.parametrize("tree_sha", ["--help", "-u", "--index-output=evil", "HEAD", "abc def", "abc;rm", "../x", ""])
def test_a_saved_checkpoint_whose_tree_is_not_a_hex_id_is_not_adopted(tmp_path, tree_sha):
    manager = CheckpointManager(tmp_path)

    manager.adopt([record(tree_sha)])

    assert manager.list() == []


def test_a_saved_checkpoint_with_a_hex_tree_id_is_adopted(tmp_path):
    manager = CheckpointManager(tmp_path)
    sha = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

    manager.adopt([record(sha), record("--help", id_=2)])

    assert [c.tree_sha for c in manager.list()] == [sha]


def test_rewinding_never_hands_a_saved_option_to_git(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    manager = CheckpointManager(tmp_path)
    manager.adopt([record("--index-output=" + str(tmp_path / "planted"))])

    assert manager.rewind() is None
    assert not (tmp_path / "planted").exists()
