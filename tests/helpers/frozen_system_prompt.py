"""Helpers moved out of tests/test_frozen_system_prompt.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

from pathlib import Path

import pytest

from penna.context.memory.store import resolve_stores
from penna.context.project import ProjectContext

from tests.agent_factory import make_agent
from tests.fake import FakeModel


OLD_LINE = "- [t](t.md) — 測試用 pytest -q"
NEW_LINE = "- [new](new.md) — 剛存下來的記憶"


@pytest.fixture(autouse=True)
def _no_index_sync(monkeypatch):
    """這裡驗的是系統提示何時重建；索引行指向的主題檔不存在，關掉 sync_index，索引照測試寫的內容顯示。"""
    monkeypatch.setattr("penna.context.project.sync_index", lambda store: None)   # 換掉 project 匯入的那一份
    monkeypatch.setattr("penna.tools.files.sync_store_for_path", lambda path, stores: None)


def _tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    """(home, repo, MEMORY.md)：repo 有一個索引行 OLD_LINE 的記憶資料夾。"""
    home = tmp_path / "home"
    repo = home / "repo"
    repo.mkdir(parents=True)
    memory = resolve_stores(repo)[0].root
    memory.mkdir(parents=True)
    index = memory / "MEMORY.md"
    index.write_text(OLD_LINE, encoding="utf-8")
    return home, repo, index


def _agent(repo: Path, home: Path, model: FakeModel, **kw):
    agent = make_agent(repo, model, **kw)
    agent.use_project(ProjectContext.load(repo, home))
    return agent


def _save_memory(index: Path) -> None:
    """模型存了一則新記憶：索引多一行（和 Write 工具寫的結果相同的檔案內容）。"""
    index.write_text(f"{OLD_LINE}\n{NEW_LINE}", encoding="utf-8")


def _systems(model: FakeModel) -> list[str]:
    return [req[0]["content"] for req in model.requests]
