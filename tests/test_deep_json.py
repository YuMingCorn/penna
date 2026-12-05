from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from penna.context.compact import collect_kept
from penna.context.memory import _extract_json
from penna.model.client import UNNAMED_INLINE_CALL, OpenAIModel, _error_message, extract_inline_tool_calls, repair_tool_json
from penna.runtime import events as ev
from penna.runtime.hooks import _loads_object
from penna.runtime.loop import query
from penna.tools.base import Tool
from penna.tools.files import _syntax_diagnostic
from penna.tools.mcp import MCPError, MCPHttpClient
from penna.utils.json_text import loads_untrusted

from .agent_factory import make_agent
from .fake import FakeModel, call, text

DEPTH = 50_000
DEEP_ARRAY = "[" * DEPTH + "]" * DEPTH
DEEP_ARGUMENTS = '{"file_path": ' + DEEP_ARRAY + "}"


def test_a_deeply_nested_tool_argument_string_gives_an_error_result_and_the_run_continues(tmp_path):
    async def main() -> list[ev.Event]:
        agent = make_agent(tmp_path, FakeModel(call("Read", DEEP_ARGUMENTS, "c1"), text("done")))
        return [e async for e in query("go", agent)]

    events = asyncio.run(main())
    [result] = [e for e in events if isinstance(e, ev.ToolResult)]
    assert "invalid arguments for Read" in result.content
    assert events[-1].final_text == "done"


@pytest.mark.parametrize("raw", [DEEP_ARRAY, DEEP_ARGUMENTS], ids=["array", "object"])
def test_repair_tool_json_reports_a_deeply_nested_string_as_a_value_error(raw):
    with pytest.raises(ValueError):
        repair_tool_json(raw)


def test_an_inline_tool_call_with_deeply_nested_arguments_comes_back_unparsed_for_an_error_reply():
    assert extract_inline_tool_calls(f"<tool_call>{DEEP_ARGUMENTS}</tool_call>") == [
        (UNNAMED_INLINE_CALL, DEEP_ARGUMENTS.strip())]


@pytest.mark.parametrize("data", ["{not json", DEEP_ARRAY], ids=["malformed", "deeply_nested"])
def test_a_stream_chunk_that_cannot_be_parsed_ends_the_stream_with_a_value_error(data):
    model = OpenAIModel(base_url="http://stream.invalid/v1", api_key="k", model="m")

    async def main() -> None:
        response = httpx.Response(200, content=f"data: {data}\n\n".encode())
        [_ async for _ in model._read(response)]

    with pytest.raises(ValueError):
        asyncio.run(main())


def test_a_memory_selection_reply_with_deeply_nested_json_is_reported_as_no_json():
    with pytest.raises(ValueError, match="no JSON"):
        _extract_json(DEEP_ARRAY)


def test_a_hook_reply_with_deeply_nested_json_is_not_an_object():
    assert _loads_object(DEEP_ARRAY) is None


def test_compaction_skips_the_deeply_nested_arguments_of_an_old_tool_call():
    messages = [{"role": "assistant", "content": "",
                 "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Skill", "arguments": DEEP_ARGUMENTS}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "Error: bad arguments"}]
    assert collect_kept(messages) == []


def test_a_deeply_nested_json_file_gets_no_syntax_diagnostic():
    assert _syntax_diagnostic(Path("data.json"), DEEP_ARRAY) == ""


@pytest.mark.parametrize("content_type, body", [
    ("application/json", DEEP_ARRAY),
    ("text/event-stream", f"data: {DEEP_ARRAY}\n\n"),
], ids=["json", "event_stream"])
def test_an_mcp_http_reply_with_deeply_nested_json_is_an_mcp_error(content_type, body):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": content_type}, content=body.encode())

    async def main() -> None:
        client = MCPHttpClient("remote", "https://h.example/mcp", timeout=5.0)
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            await client.request("ping")
        finally:
            await client._client.aclose()

    with pytest.raises(MCPError):
        asyncio.run(main())


def test_an_error_reply_with_deeply_nested_json_is_shown_as_text():
    response = httpx.Response(500, content=DEEP_ARRAY.encode())
    assert _error_message(response).startswith("[[[")


def test_a_model_server_reply_with_deeply_nested_json_does_not_stop_the_probe():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=DEEP_ARRAY.encode())

    model = OpenAIModel(base_url="http://stream.invalid/v1", api_key="k", model="m",
                        transport=httpx.MockTransport(handler))
    probe = asyncio.run(model.probe_engine())
    assert probe.models == () and probe.context_tokens is None


BETWEEN_LIMITS_DEPTH = 10_800
BETWEEN_LIMITS_ARRAY = "[" * BETWEEN_LIMITS_DEPTH + "]" * BETWEEN_LIMITS_DEPTH
BETWEEN_LIMITS_ARGUMENTS = '{"name": "Read", "arguments": ' + BETWEEN_LIMITS_ARRAY + "}"


def test_json_nested_deeper_than_it_can_be_written_back_is_a_value_error():
    with pytest.raises(ValueError):
        loads_untrusted(BETWEEN_LIMITS_ARRAY)


def test_json_nested_deeply_but_writable_is_still_read():
    assert loads_untrusted("[" * 2000 + "]" * 2000)


def test_an_inline_tool_call_nested_between_the_read_and_write_limits_comes_back_unparsed():
    assert extract_inline_tool_calls(f"<tool_call>{BETWEEN_LIMITS_ARGUMENTS}</tool_call>") == [
        ("Read", BETWEEN_LIMITS_ARGUMENTS)]


def test_a_free_form_tool_argument_nested_between_the_read_and_write_limits_gives_an_error_result(tmp_path):
    async def echo(args, ctx):
        return "ran"

    free_form = Tool("mcp__srv__echo", "d", {"type": "object", "additionalProperties": True}, echo, read_only=True)
    raw = '{"payload": ' + BETWEEN_LIMITS_ARRAY + "}"

    async def main() -> list[ev.Event]:
        agent = make_agent(tmp_path, FakeModel(call("mcp__srv__echo", raw, "c1"), text("done")), tools=[free_form])
        return [e async for e in query("go", agent)]

    events = asyncio.run(main())
    [result] = [e for e in events if isinstance(e, ev.ToolResult)]
    assert result.is_error
    assert events[-1].final_text == "done"
