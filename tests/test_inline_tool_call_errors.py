from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.model.client import OpenAIModel
from penna.runtime import events as ev
from tests.agent_factory import make_agent, run_query
from tests.fake import chunk, sse_transport


def _model(*replies, requests: list) -> OpenAIModel:
    return OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="local", model="m", inline_tool_calls=True,
                       transport=sse_transport(*replies, requests=requests))


async def _tool_replies_the_model_saw(tmp_path: Path, first_reply_text: str) -> list[str]:
    requests: list[dict] = []
    model = _model([chunk(first_reply_text, finish="stop")], [chunk("done", finish="stop")], requests=requests)
    agent = make_agent(tmp_path, model, mode="bypassPermissions")
    try:
        async for _ in run_query("go", agent):
            pass
    finally:
        await model.http.aclose()
    assert len(requests) == 2
    return [str(m.get("content")) for m in requests[1]["messages"] if m.get("role") == "tool"]


@pytest.mark.asyncio
async def test_an_inline_call_with_broken_json_reaches_the_model_as_an_invalid_arguments_error(tmp_path):
    replies = await _tool_replies_the_model_saw(
        tmp_path, '<tool_call>{"name": "Read", "arguments": {"file_path": broken</tool_call>')
    assert len(replies) == 1
    assert "invalid arguments for Read" in replies[0]
    assert "valid JSON object" in replies[0]


@pytest.mark.asyncio
async def test_an_inline_call_whose_arguments_are_not_json_reaches_the_model_as_an_error(tmp_path):
    replies = await _tool_replies_the_model_saw(
        tmp_path, '<tool_call>{"name": "RepoMap", "arguments": "bad json"}</tool_call>')
    assert len(replies) == 1
    assert "invalid arguments for RepoMap" in replies[0]


@pytest.mark.asyncio
async def test_an_inline_call_whose_arguments_are_a_number_still_reaches_the_executor(tmp_path):
    # RepoMap 沒有必填參數；裸數字不帶任何參數資訊，executor 當成 {} 用預設值執行（Phase 1：零必填工具的退化 payload）
    replies = await _tool_replies_the_model_saw(
        tmp_path, '<tool_call>{"name": "RepoMap", "arguments": 123}</tool_call>')
    assert len(replies) == 1
    assert "invalid arguments" not in replies[0]


@pytest.mark.asyncio
async def test_an_inline_block_that_is_not_json_at_all_reaches_the_model_as_an_error(tmp_path):
    replies = await _tool_replies_the_model_saw(tmp_path, "<tool_call>not json</tool_call>")
    assert len(replies) == 1
    assert "Error" in replies[0] and "Available tools" in replies[0]


@pytest.mark.asyncio
async def test_an_inline_block_without_a_name_reaches_the_model_as_an_error(tmp_path):
    replies = await _tool_replies_the_model_saw(tmp_path, '<tool_call>{"arguments": {}}</tool_call>')
    assert len(replies) == 1
    assert "Error" in replies[0] and "Available tools" in replies[0]


@pytest.mark.asyncio
async def test_a_good_inline_call_next_to_a_broken_one_still_runs(tmp_path):
    (tmp_path / "a.py").write_text("print('hi')\n", encoding="utf-8")
    replies = await _tool_replies_the_model_saw(
        tmp_path,
        '<tool_call>{"name": "Read", "arguments": {"file_path": "a.py"}}</tool_call>'
        '<tool_call>{"name": "Read", "arguments": {oops</tool_call>')
    assert len(replies) == 2
    assert "print('hi')" in replies[0]
    assert "invalid arguments for Read" in replies[1]


@pytest.mark.asyncio
async def test_inline_calls_with_none_or_empty_arguments_still_run_as_calls_without_arguments():
    requests: list[dict] = []
    model = _model([chunk('<tool_call>{"name": "RepoMap", "arguments": null}</tool_call>'
                          '<tool_call>{"name": "RepoMap", "arguments": ""}</tool_call>', finish="stop")],
                   requests=requests)
    try:
        events = [e async for e in model.stream([{"role": "user", "content": "hi"}], [])]
    finally:
        await model.http.aclose()
    deltas = [e.text for e in events if isinstance(e, ev.ToolCallArgsDelta)]
    assert [json.loads(text) for text in deltas] == [{}, {}]


@pytest.mark.asyncio
@pytest.mark.parametrize("recovered,block", [
    ("Read", '<tool_call>{"name": "Read", "arguments": {oops</tool_call>'),
    ("mcp__files__read-file", '<tool_call>{"name": "mcp__files__read-file", "arguments": {oops</tool_call>'),
    ("tool_call", '<tool_call>{"name": "a b", "arguments": {oops</tool_call>'),
    ("tool_call", '<tool_call>{"name": "a\nb", "arguments": {oops</tool_call>'),
    ("tool_call", '<tool_call>{"name": "x' + "y" * 80 + '", "arguments": {oops</tool_call>'),
])
async def test_the_name_of_a_broken_inline_call_is_a_plain_tool_name_or_the_placeholder(recovered, block):
    model = _model([chunk(block, finish="stop")], requests=[])
    try:
        events = [e async for e in model.stream([{"role": "user", "content": "hi"}], [])]
    finally:
        await model.http.aclose()
    assert [e.name for e in events if isinstance(e, ev.ToolCallStart)] == [recovered]
