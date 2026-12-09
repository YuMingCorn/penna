"""MemoryStore 介面：同一組情境在檔案實作（FileMemoryStore）和記憶體實作（tests/memory_helpers.InMemoryStore）上各跑一次。
情境只透過介面（scope、headers、read、index_text）、合併（merge_headers）、挑選與輸出到提示詞，所以換儲存後端不必改它們。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

import pytest

from penna.config import defaults
from penna.context.memory import (FileMemoryStore, MemoryStore, display_path, keyword_select, merge_headers,
                                  render_selected_memories, select_relevant_memories)

from .memory_helpers import InMemoryStore


@dataclass(frozen=True)
class Topic:
    rel: str
    text: str
    mtime: float


def doc(name: str, description: str, kind: str, body: str = "body") -> str:
    return f"---\nname: {name}\ndescription: {description}\ntype: {kind}\n---\n\n{body}\n"


def build(kind: str, tmp_path: Path, scope: str, topics: list[Topic], index: str = "") -> MemoryStore:
    """kind 是 "file" 或 "memory"：同樣的主題與索引，放進資料夾或放進記憶體。"""
    if kind == "memory":
        return InMemoryStore(scope, {t.rel: (t.text, t.mtime) for t in topics}, index)  # type: ignore[arg-type]
    root = tmp_path / scope
    for t in topics:
        path = root / t.rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(t.text, encoding="utf-8")
        os.utime(path, (t.mtime, t.mtime))
    if index:
        (root / "MEMORY.md").write_text(index, encoding="utf-8")
    return FileMemoryStore(root, scope)  # type: ignore[arg-type]


@pytest.fixture(params=["file", "memory"])
def kind(request) -> str:
    return request.param


def test_headers_describe_each_topic_newest_first_and_carry_neither_a_path_nor_an_ownership(kind, tmp_path):
    store = build(kind, tmp_path, "project", [
        Topic("feedback_old.md", doc("Old rule", "an old rule", "feedback"), 1_000),
        Topic("project_new.md", doc("New plan", "the plan\n  is new", "project"), 2_000),
        Topic("odd.md", doc("Odd", "d", "not-a-type"), 1_500)])
    got = store.headers()
    assert [h.rel for h in got] == ["project_new.md", "odd.md", "feedback_old.md"]
    new, odd, old = got
    assert (new.name, new.description, new.type, new.scope, new.mtime) == ("New plan", "the plan is new", "project", "project", 2_000)
    assert odd.type is None and old.type == "feedback"
    assert not hasattr(new, "path") and not hasattr(new, "ownership")
    assert store.scope == "project"


def test_a_topic_without_frontmatter_is_named_after_its_file(kind, tmp_path):
    store = build(kind, tmp_path, "user", [Topic("plain_notes.md", "no frontmatter at all\n", 1_000)])
    [h] = store.headers()
    assert (h.name, h.description, h.type, h.scope) == ("plain_notes", "", None, "user")


def test_read_gives_the_whole_text_of_a_topic_and_none_for_one_that_is_missing(kind, tmp_path):
    text = doc("Deploy", "how to deploy", "project", "run make deploy")
    store = build(kind, tmp_path, "project", [Topic("project_deploy.md", text, 1_000)])
    assert store.read("project_deploy.md") == text
    for missing in ("nope.md", "sub/nope.md", "../outside.md"):
        assert store.read(missing) is None, missing


def test_a_topic_in_a_subfolder_is_listed_and_read_by_its_relative_path(kind, tmp_path):
    text = doc("Nested", "d", "reference")
    store = build(kind, tmp_path, "project", [Topic("sub/ref_nested.md", text, 1_000)])
    assert [h.rel for h in store.headers()] == ["sub/ref_nested.md"] and store.read("sub/ref_nested.md") == text


def test_index_text_is_empty_without_an_index_gives_the_lines_when_there_is_one_and_never_writes(kind, tmp_path):
    topics = [Topic("a.md", doc("A", "d", "user"), 1_000)]
    bare = build(kind, tmp_path / "bare", "project", topics)
    before = _state(bare)
    assert bare.index_text() == "" and _state(bare) == before            # 沒有索引：回空字串，也不會替它建一份

    indexed = build(kind, tmp_path / "indexed", "project", topics, index="# Notes\n- [A](a.md) — d\n")
    before = _state(indexed)
    assert indexed.index_text().splitlines() == ["# Notes", "- [A](a.md) — d"]
    assert _state(indexed) == before


def _state(store: MemoryStore) -> object:
    """store 現在的樣子（用來確認讀取沒有改動它）：資料夾裡的檔案與內容，或記憶體裡的字典。"""
    if isinstance(store, FileMemoryStore):
        return sorted((str(p.relative_to(store.root)), p.read_bytes()) for p in store.root.rglob("*") if p.is_file()) \
            if store.root.exists() else None
    assert isinstance(store, InMemoryStore)
    return dict(store.topics), store.index


def _two_scopes(kind: str, tmp_path: Path) -> tuple[MemoryStore, MemoryStore]:
    project = build(kind, tmp_path, "project", [
        Topic("feedback_Testing.md", doc("Testing", "project says pytest", "feedback", "project says pytest"), 1_000),
        Topic("project_a.md", doc("A", "a", "project"), 3_000)])
    user = build(kind, tmp_path, "user", [
        Topic("feedback_testing.md", doc("Testing", "user says unittest", "feedback", "user says unittest"), 2_000),
        Topic("user_role.md", doc("Role", "data scientist", "user", "I am a data scientist"), 4_000)])
    return project, user


def test_merge_puts_the_newest_first_and_the_project_wins_a_file_name_clash_ignoring_case(kind, tmp_path):
    project, user = _two_scopes(kind, tmp_path)
    got = merge_headers([project, user])
    assert [(h.rel, h.scope) for h in got] == [("user_role.md", "user"), ("project_a.md", "project"),
                                               ("feedback_Testing.md", "project")]
    # 順序就是優先順序：把使用者層排前面，勝出的就換成使用者層那一份
    assert [(h.rel, h.scope) for h in merge_headers([user, project])] == [
        ("user_role.md", "user"), ("project_a.md", "project"), ("feedback_testing.md", "user")]


def test_merge_of_no_stores_is_empty_and_the_cap_cuts_the_oldest(kind, tmp_path):
    assert merge_headers([]) == []
    project, user = _two_scopes(kind, tmp_path)
    with mock.patch.dict(defaults._overrides, {"MEMORY_MAX_HEADERS": 2}):
        assert [h.rel for h in merge_headers([project, user])] == ["user_role.md", "project_a.md"]


def test_keyword_selection_and_rendering_work_through_the_store_alone(kind, tmp_path):
    project, user = _two_scopes(kind, tmp_path)
    headers = merge_headers([project, user])
    [picked] = keyword_select(headers, "what is my role as a data scientist", 1)
    assert picked.rel == "user_role.md"
    block = render_selected_memories([picked], [project, user])
    assert block.startswith("<selected-memories>") and block.endswith("</selected-memories>")
    assert "I am a data scientist" in block and "name: " not in block              # 內文在，frontmatter 不進內文
    assert '<memory scope="user" name="Role"' in block and "以專案的為準" in block


@pytest.mark.asyncio
async def test_a_model_pick_goes_through_the_same_headers(kind, tmp_path):
    from .fake import FakeModel, text

    project, user = _two_scopes(kind, tmp_path)
    headers = merge_headers([project, user])
    model = FakeModel(text('["project_a.md"]'))
    chosen = await select_relevant_memories(headers, "anything", model)
    assert chosen.method == "model" and [h.rel for h in chosen.headers] == ["project_a.md"]
    assert '"slug": "project_a.md"' in model.requests[0][1]["content"]
    assert "path" not in model.requests[0][1]["content"].split("<memories>")[1].split("</memories>")[0]


def test_rendering_names_the_path_a_model_can_read_for_files_and_the_relative_path_otherwise(kind, tmp_path):
    project, user = _two_scopes(kind, tmp_path)
    [h] = [h for h in project.headers() if h.rel == "project_a.md"]
    block = render_selected_memories([h], [project, user])
    shown = str(project.root / "project_a.md") if kind == "file" else "project_a.md"       # type: ignore[attr-defined]
    assert display_path(project, "project_a.md") == shown and f'path="{shown}"' in block


def test_rendering_skips_a_header_the_store_no_longer_has_or_whose_scope_has_no_store(kind, tmp_path):
    project, user = _two_scopes(kind, tmp_path)
    headers = merge_headers([project, user])
    [gone] = [h for h in headers if h.rel == "project_a.md"]
    if isinstance(project, FileMemoryStore):
        (project.root / "project_a.md").unlink()
    else:
        del project.topics["project_a.md"]                                     # type: ignore[attr-defined]
    assert render_selected_memories([gone], [project, user]) == ""             # 掃描之後被刪掉：略過，不丟錯
    [role] = [h for h in headers if h.rel == "user_role.md"]
    assert render_selected_memories([role], [project]) == ""                   # 沒有使用者層的 store：略過
    assert render_selected_memories([role], []) == ""                          # 沒有任何 store（記憶關閉）
