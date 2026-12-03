"""Coverage-gap tests for context.memory: scan error reporting, CJK tokens, model reply parsing."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_harness.context import memory as memory_mod
from agent_harness.context.memory import (
    keyword_select,
    render_selected_memories,
    scan_memory_dirs,
    select_relevant_memories,
)
from agent_harness.runtime import events as ev

from .fake import FakeModel, text


def _md(path: Path, name: str, description: str, body: str = "body", **extra: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = "".join(f"{k}: {v}\n" for k, v in extra.items())
    path.write_text(f"---\nname: {name}\ndescription: {description}\n{meta}---\n\n{body}\n", encoding="utf-8")
    return path


@pytest.fixture
def entries(tmp_path):
    d = tmp_path / "mem"
    _md(d / "alpha.md", "alpha", "first topic")
    _md(d / "beta.md", "beta", "second topic")
    _md(d / "gamma.md", "gamma", "third topic")
    return scan_memory_dirs({"project": d})


async def _pick(entries, reply, prompt="gamma", max_selected=5):
    picked = await select_relevant_memories(entries, prompt, FakeModel(text(reply)), max_selected=max_selected)
    return [e.slug for e in picked.entries]


# ---------- scanning ----------


def test_scan_ignores_unknown_scope_and_missing_directory(tmp_path):
    d = tmp_path / "mem"
    _md(d / "a.md", "a", "d")
    errors: list[str] = []
    found = scan_memory_dirs({"bogus": d, "team": tmp_path / "absent", "project": d}, errors)
    assert [e.slug for e in found] == ["a"]
    assert errors == []  # a plain missing directory is not an error


def test_scan_reports_unreadable_file_and_keeps_scanning(tmp_path, monkeypatch):
    d = tmp_path / "mem"
    _md(d / "good.md", "good", "d")
    bad = _md(d / "bad.md", "bad", "d")
    real = Path.read_text

    def selective(self, *a, **k):
        if self == bad.resolve() or self.name == "bad.md":
            raise PermissionError("denied")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", selective)
    errors: list[str] = []
    found = scan_memory_dirs({"project": d}, errors)
    assert [e.slug for e in found] == ["good"]
    assert len(errors) == 1 and "bad.md" in errors[0] and "denied" in errors[0]
    assert [e.slug for e in scan_memory_dirs({"project": d})] == ["good"]  # errors=None is tolerated


def test_scan_reports_dangling_directory_link_when_errors_requested(tmp_path):
    target = tmp_path / "gone"
    link = tmp_path / "team"
    target.mkdir()
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    target.rmdir()
    errors: list[str] = []
    assert scan_memory_dirs({"team": link}, errors) == []
    assert len(errors) == 1 and "team" in errors[0]
    assert scan_memory_dirs({"team": link}) == []


def test_scan_skips_files_that_cannot_be_resolved(tmp_path, monkeypatch):
    d = tmp_path / "mem"
    _md(d / "a.md", "a", "d")
    real_resolve = Path.resolve

    def flaky(self, strict=False):
        if strict and self.name == "a.md":
            raise OSError("vanished")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", flaky)
    assert scan_memory_dirs({"project": d}) == []


# ---------- keyword selection ----------


def test_keyword_select_single_cjk_character_and_zero_limit(tmp_path):
    d = tmp_path / "mem"
    _md(d / "tea.md", "茶", "喝茶筆記")
    _md(d / "other.md", "other", "unrelated")
    found = scan_memory_dirs({"project": d})
    assert [e.slug for e in keyword_select(found, "茶", 5)] == ["tea"]
    assert keyword_select(found, "茶", 0) == []
    assert keyword_select(found, "!!!", 5) == []


# ---------- model reply parsing ----------


@pytest.mark.asyncio
async def test_stream_ignores_non_text_events_from_model(entries):
    model = FakeModel([ev.ToolCallStart(index=0, id="x", name="n"), *text("[0]")])
    picked = await select_relevant_memories(entries, "gamma", model)
    assert [e.slug for e in picked.entries] == ["alpha"]


@pytest.mark.asyncio
async def test_reply_with_brackets_around_text_falls_through_to_object(entries):
    assert await _pick(entries, 'see [notes] then {"selected": [1]}') == ["beta"]


@pytest.mark.asyncio
async def test_object_items_by_index_or_slug_and_scope_qualified_keys(entries):
    assert await _pick(entries, '{"indices": [{"index": 0}, {"slug": "beta"}]}') == ["alpha", "beta"]
    assert await _pick(entries, '["project:gamma", "alpha"]') == ["gamma", "alpha"]
    assert await _pick(entries, '{"memories": ["gamma"]}') == ["gamma"]


@pytest.mark.asyncio
async def test_digit_strings_booleans_and_duplicates(entries):
    assert await _pick(entries, '["1", " 2 "]') == ["beta", "gamma"]
    assert await _pick(entries, "[true, 0]") == ["alpha"]
    assert await _pick(entries, "[0, 0, 0]") == ["alpha"]


@pytest.mark.asyncio
async def test_reply_shapes_that_cannot_be_used_fall_back_to_keywords(entries):
    assert await _pick(entries, '{"unknown": [0]}') == ["gamma"]  # object without a known key
    assert await _pick(entries, '"just a string"') == ["gamma"]  # not a list
    assert await _pick(entries, '["99"]') == ["gamma"]  # out-of-range digit string matches nothing
    assert await _pick(entries, "[-1, 7]") == ["gamma"]  # out-of-range ints match nothing
    assert await _pick(entries, "[]") == []  # an explicit empty list is respected


@pytest.mark.asyncio
async def test_selection_is_capped_by_available_room(entries):
    assert await _pick(entries, "[0, 1, 2]", max_selected=2) == ["alpha", "beta"]


# ---------- rendering ----------


def test_render_selected_memories_escapes_attributes_and_handles_empty(tmp_path):
    d = tmp_path / "mem"
    _md(d / "q.md", 'a "q" <b> & c', "d", body="BODY TEXT")
    out = render_selected_memories(scan_memory_dirs({"project": d}))
    assert 'name="a &quot;q&quot; &lt;b> &amp; c"' in out
    assert "BODY TEXT" in out and out.startswith("<selected-memories>")
    assert render_selected_memories([]) == ""
    assert memory_mod.INDEX_NAME == "MEMORY.md"
