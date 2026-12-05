"""Coverage-gap tests for context.memory: CJK tokens, model reply parsing, rendering of selected memories."""

from __future__ import annotations

import pytest

from penna.context import memory as memory_mod
from penna.context.memory import (
    keyword_select,
    render_selected_memories,
    scan_headers,
    select_relevant_memories,
)
from penna.runtime import events as ev

from .fake import FakeModel, text
from .memory_helpers import layout_at, write_md


@pytest.fixture
def layout(tmp_path):
    d = tmp_path / "mem"
    write_md(d / "alpha.md", name="alpha", description="first topic")
    write_md(d / "beta.md", name="beta", description="second topic")
    write_md(d / "gamma.md", name="gamma", description="third topic")
    return layout_at(d)


@pytest.fixture
def headers(layout):
    return sorted(scan_headers(layout), key=lambda h: h.rel)


async def _pick(headers, reply, prompt="gamma", max_selected=5):
    picked = await select_relevant_memories(headers, prompt, FakeModel(text(reply)), max_selected=max_selected)
    return [h.rel for h in picked.headers]


# ---------- keyword selection ----------


def test_keyword_select_single_cjk_character_and_zero_limit(tmp_path):
    d = tmp_path / "mem"
    write_md(d / "tea.md", name="茶", description="喝茶筆記")
    write_md(d / "other.md", name="other", description="unrelated")
    found = scan_headers(layout_at(d))
    assert [h.rel for h in keyword_select(found, "茶", 5)] == ["tea.md"]
    assert keyword_select(found, "茶", 0) == []
    assert keyword_select(found, "!!!", 5) == []


# ---------- model reply parsing ----------


@pytest.mark.asyncio
async def test_stream_ignores_non_text_events_from_model(headers):
    model = FakeModel([ev.ToolCallStart(index=0, id="x", name="n"), *text("[0]")])
    picked = await select_relevant_memories(headers, "gamma", model)
    assert [h.rel for h in picked.headers] == ["alpha.md"]


@pytest.mark.asyncio
async def test_reply_with_brackets_around_text_falls_through_to_object(headers):
    assert await _pick(headers, 'see [notes] then {"selected": [1]}') == ["beta.md"]


@pytest.mark.asyncio
async def test_object_items_by_index_or_rel_and_names_without_the_extension(headers):
    assert await _pick(headers, '{"indices": [{"index": 0}, {"slug": "beta.md"}]}') == ["alpha.md", "beta.md"]
    assert await _pick(headers, '["gamma", "alpha.md"]') == ["gamma.md", "alpha.md"]
    assert await _pick(headers, '{"memories": ["gamma"]}') == ["gamma.md"]


@pytest.mark.asyncio
async def test_digit_strings_booleans_and_duplicates(headers):
    assert await _pick(headers, '["1", " 2 "]') == ["beta.md", "gamma.md"]
    assert await _pick(headers, "[true, 0]") == ["alpha.md"]
    assert await _pick(headers, "[0, 0, 0]") == ["alpha.md"]


@pytest.mark.asyncio
async def test_reply_names_that_are_not_a_header_rel_are_dropped(headers):
    assert await _pick(headers, '["../secret.md", "alpha.md"]') == ["alpha.md"]    # 回傳值必須等於某個標題的 rel（防幻覺）
    assert await _pick(headers, '["../secret.md"]') == ["gamma.md"]                # 全都對不上：視為無效回覆，退回關鍵字


@pytest.mark.asyncio
async def test_reply_shapes_that_cannot_be_used_fall_back_to_keywords(headers):
    assert await _pick(headers, '{"unknown": [0]}') == ["gamma.md"]  # object without a known key
    assert await _pick(headers, '"just a string"') == ["gamma.md"]  # not a list
    assert await _pick(headers, '["99"]') == ["gamma.md"]  # out-of-range digit string matches nothing
    assert await _pick(headers, "[-1, 7]") == ["gamma.md"]  # out-of-range ints match nothing
    assert await _pick(headers, "[]") == []  # an explicit empty list is respected


@pytest.mark.asyncio
async def test_selection_is_capped_by_available_room(headers):
    assert await _pick(headers, "[0, 1, 2]", max_selected=2) == ["alpha.md", "beta.md"]


# ---------- rendering ----------


def test_render_selected_memories_escapes_attributes_and_handles_empty(tmp_path):
    d = tmp_path / "mem"
    write_md(d / "q.md", "BODY TEXT", name='a "q" <b> & c', description="d")
    found = scan_headers(layout_at(d))
    out = render_selected_memories(found)
    assert 'name="a &quot;q&quot; &lt;b> &amp; c"' in out
    assert "BODY TEXT" in out and out.startswith("<selected-memories>")
    assert render_selected_memories([]) == ""
    assert memory_mod.INDEX_NAME == "MEMORY.md"
