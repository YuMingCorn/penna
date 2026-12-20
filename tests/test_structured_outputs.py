"""Behavioral tests for ADR 0024 Part 1: capability-negotiated structured outputs."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from rich.console import Console

import penna
from penna.cli.app import _run_print_mode
from penna.cli.args import parse_args
from penna.cli.render.json_out import JsonOutput
from penna.context.config import Config
from penna.context.memory.store import (
    MEMORY_SELECT_OUTPUT_SCHEMA,
    MemoryHeader,
    select_relevant_memories,
)
from penna.context.session import Session
from penna.model import (
    OutputSchema,
    extract_structured_json,
    load_output_schema,
    validate_json_schema,
)
from penna.model.capabilities import capabilities_for_node
from penna.model.classifier import (
    CLASSIFIER_OUTPUT_SCHEMA,
    PermissionClassifier,
    parse_verdict,
)
from penna.model.client import OpenAIModel
from penna.model.dialect import EngineProbe
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.model.providers.anthropic import AnthropicModel
from penna.model.providers.codex import CodexModel
from penna.model.providers.gemini import GeminiModel
from penna.runtime.agent.agent import Agent, RuntimeServices
from penna.runtime.core.hooks import (
    PROMPT_HOOK_OUTPUT_SCHEMA,
    ask_model,
    decision_outcome,
)
from penna.runtime.core.loop import query
from penna.runtime.events import StreamDone, TextDelta
from penna.tools.base import Tool, ToolContext, ToolOutput
from penna.trace.recorder import traced

SAMPLE_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "fail"]},
        "count": {"type": "integer", "minimum": 0},
    },
    "required": ["status", "count"],
    "additionalProperties": False,
}


def _openai_sse(text: str) -> bytes:
    chunks = [
        {"choices": [{"delta": {"content": text}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}},
    ]
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode("utf-8") + b"data: [DONE]\n\n"


def _anthropic_sse(text: str) -> bytes:
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 10}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode("utf-8")


def _gemini_sse(text: str) -> bytes:
    chunk = {
        "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15},
    }
    return f"data: {json.dumps(chunk)}\n\n".encode("utf-8")


def _codex_sse(text: str) -> bytes:
    events = [
        {"type": "response.output_text.delta", "item_id": "msg_1", "delta": text},
        {
            "type": "response.completed",
            "response": {"usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}},
        },
    ]
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode("utf-8")


async def _collect_text(stream: Any) -> str:
    parts: list[str] = []
    async for event in stream:
        if isinstance(event, TextDelta):
            parts.append(event.text)
    return "".join(parts)


def _dummy_tool() -> Tool:
    async def _run(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        return ToolOutput(content="ok")

    return Tool(name="Write", description="Dummy write tool", parameters={"type": "object", "properties": {}}, run=_run, kind="edit")


def _make_cfg(workdir: Path) -> Config:
    return Config(
        base_url="http://local.test/v1",
        api_key="test",
        model="qwen-local",
        temperature=0.0,
        mode="default",
        context_tokens=32768,
        max_turns=10,
        max_concurrent_model_calls=2,
        workdir=workdir,
    )


class _SchemaRecordingModel:
    name = "fake-schema-model"

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[tuple[list[dict[str, Any]], OutputSchema | None]] = []

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        output_schema: OutputSchema | None = None,
    ):
        self.calls.append((messages, output_schema))
        yield TextDelta(text=self.reply)
        yield StreamDone(finish_reason="stop")


class _LegacyTwoArgModel:
    name = "legacy-two-arg"

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls = 0

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
        self.calls += 1
        yield TextDelta(text=self.reply)
        yield StreamDone(finish_reason="stop")


# ---------------------------------------------------------------------------
# 1. OutputSchema contract, file loader, JSON extraction & validation
# ---------------------------------------------------------------------------


def test_output_schema_exported_and_immutable():
    assert penna.OutputSchema is OutputSchema
    raw = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    spec = OutputSchema(name="test_out", schema=raw, strict=True)
    raw["properties"]["b"] = {"type": "integer"}
    assert "b" not in spec.schema

    fmt = spec.to_openai_response_format()
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["name"] == "test_out"
    assert fmt["json_schema"]["strict"] is True
    fmt["json_schema"]["schema"]["properties"]["c"] = {"type": "boolean"}
    assert "c" not in spec.schema

    with pytest.raises(ValueError):
        OutputSchema(name="  ", schema={})
    with pytest.raises(ValueError):
        OutputSchema(name="bad", schema=["not", "a", "dict"])  # type: ignore[arg-type]


def test_load_output_schema_errors_and_name_sanitization(tmp_path: Path):
    schema_file = tmp_path / "my report.schema.json"
    schema_file.write_text(json.dumps(SAMPLE_SCHEMA), encoding="utf-8")
    loaded = load_output_schema(schema_file)
    assert loaded.name == "my_report_schema"
    assert loaded.schema == SAMPLE_SCHEMA

    with pytest.raises(FileNotFoundError):
        load_output_schema(tmp_path / "missing.json")

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid JSON"):
        load_output_schema(bad_json)

    arr_json = tmp_path / "array.json"
    arr_json.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        load_output_schema(arr_json)


def test_validate_json_schema_core_keywords():
    assert validate_json_schema({"status": "ok", "count": 3}, SAMPLE_SCHEMA) == []
    assert validate_json_schema({"status": "bad", "count": 3}, SAMPLE_SCHEMA)
    assert validate_json_schema({"status": "ok", "count": -1}, SAMPLE_SCHEMA)
    assert validate_json_schema({"status": "ok", "count": True}, SAMPLE_SCHEMA)
    assert validate_json_schema({"status": "ok"}, SAMPLE_SCHEMA)
    assert validate_json_schema({"status": "ok", "count": 1, "extra": 2}, SAMPLE_SCHEMA)

    complex_schema = {
        "type": "object",
        "properties": {
            "tags": {"type": "array", "items": {"type": "string", "minLength": 2}, "minItems": 1, "maxItems": 2},
            "code": {"type": "string", "pattern": r"^[A-Z]{2}-\d+$"},
            "tag": {"const": "v1"},
            "val": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "xor": {"oneOf": [{"type": "integer", "minimum": 10}, {"type": "integer", "maximum": 5}]},
        },
        "allOf": [{"required": ["tags"]}],
    }
    assert validate_json_schema({"tags": ["ab"], "code": "OK-1", "tag": "v1", "val": None, "xor": 12}, complex_schema) == []
    assert validate_json_schema({"tags": ["a"], "code": "bad", "tag": "v2", "val": "x", "xor": 7}, complex_schema)


def test_extract_structured_json_variants():
    assert extract_structured_json('{"a": 1}') == {"a": 1}
    assert extract_structured_json('Here you go:\n```json\n{"a": 1,}\n```') == {"a": 1}
    assert extract_structured_json("Result: [1, 2, 3,] done") == [1, 2, 3]
    assert extract_structured_json(json.dumps('{"nested": true}')) == {"nested": True}
    with pytest.raises(ValueError):
        extract_structured_json("no json anywhere")


# ---------------------------------------------------------------------------
# 2. Dialect mappings & ServerCapabilities
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dialect", ["openai", "vllm", "sglang", "llamacpp", "lmstudio", "generic"])
def test_openai_compatible_dialects_send_response_format(dialect: str):
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, content=_openai_sse('{"status":"ok","count":1}'))

    engine = "auto" if dialect == "openai" else dialect
    model = OpenAIModel(
        base_url="http://local.test/v1",
        api_key="test",
        model="qwen-local",
        engine=engine,
        transport=httpx.MockTransport(handler),
    )
    spec = OutputSchema(name="report", schema=SAMPLE_SCHEMA, strict=True)
    text = asyncio.run(_collect_text(model.stream([{"role": "user", "content": "hi"}], [], output_schema=spec)))
    assert text == '{"status":"ok","count":1}'
    assert captured[0]["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "report", "schema": SAMPLE_SCHEMA, "strict": True},
    }
    assert "format" not in captured[0]


def test_ollama_dialect_sends_format_schema():
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, content=_openai_sse('{"status":"ok","count":2}'))

    model = OpenAIModel(
        base_url="http://local.test/v1",
        api_key="test",
        model="qwen3:8b",
        engine="ollama",
        transport=httpx.MockTransport(handler),
    )
    spec = OutputSchema(name="report", schema=SAMPLE_SCHEMA)
    text = asyncio.run(_collect_text(model.stream([{"role": "user", "content": "hi"}], [], output_schema=spec)))
    assert text == '{"status":"ok","count":2}'
    assert captured[0]["format"] == SAMPLE_SCHEMA
    assert "response_format" not in captured[0]


def test_gemini_sends_response_schema_and_mime_type():
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, content=_gemini_sse('{"status":"ok","count":4}'))

    model = GeminiModel(api_key="test-key", model="gemini-4-hydrogen", transport=httpx.MockTransport(handler))
    spec = OutputSchema(name="report", schema=SAMPLE_SCHEMA)
    text = asyncio.run(_collect_text(model.stream([{"role": "user", "content": "hi"}], [], output_schema=spec)))
    assert text == '{"status":"ok","count":4}'
    gen_cfg = captured[0]["generationConfig"]
    assert gen_cfg["responseMimeType"] == "application/json"
    expected_schema = {k: v for k, v in SAMPLE_SCHEMA.items() if k != "$schema"}
    assert gen_cfg["responseSchema"] == expected_schema


def test_codex_sends_text_format_json_schema():
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, content=_codex_sse('{"status":"ok","count":7}'))

    model = CodexModel(api_key="test-key", model="gpt-6.2-sol", transport=httpx.MockTransport(handler))
    spec = OutputSchema(name="report", schema=SAMPLE_SCHEMA, strict=True)
    text = asyncio.run(_collect_text(model.stream([{"role": "user", "content": "hi"}], [], output_schema=spec)))
    assert text == '{"status":"ok","count":7}'
    assert captured[0]["text"]["format"] == {
        "type": "json_schema",
        "name": "report",
        "schema": SAMPLE_SCHEMA,
        "strict": True,
    }


def test_anthropic_uses_prompt_fallback_without_response_format():
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, content=_anthropic_sse('{"status":"ok","count":5}'))

    model = AnthropicModel(api_key="test-key", model="claude-sonnet-5-5", transport=httpx.MockTransport(handler))
    spec = OutputSchema(name="report", schema=SAMPLE_SCHEMA)
    text = asyncio.run(_collect_text(model.stream([{"role": "user", "content": "hi"}], [], output_schema=spec)))
    assert text == '{"status":"ok","count":5}'
    assert "response_format" not in captured[0]
    assert "format" not in captured[0]
    sys_text = " ".join(b.get("text", "") for b in captured[0]["system"])
    assert "report" in sys_text and "valid JSON only" in sys_text
    assert capabilities_for_node("anthropic", model_name="claude-sonnet-5-5").supports_structured_outputs is False


# ---------------------------------------------------------------------------
# 3. Automatic HTTP 400 / 422 degradation & Observed State caching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "error_msg"),
    [
        (400, "Unsupported parameter: 'response_format' of type json_schema is not supported"),
        (422, "Unprocessable entity: invalid json_schema in response_format"),
    ],
)
def test_openai_degrades_on_rejected_response_format_and_caches(status_code: int, error_msg: str):
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if "response_format" in body:
            return httpx.Response(status_code, json={"error": {"message": error_msg}})
        return httpx.Response(200, content=_openai_sse('{"status":"ok","count":9}'))

    model = OpenAIModel(
        base_url="http://local.test/v1",
        api_key="test",
        model="legacy-vllm",
        engine="vllm",
        transport=httpx.MockTransport(handler),
    )
    spec = OutputSchema(name="report", schema=SAMPLE_SCHEMA)

    # First call hits 400/422, drops response_format, injects instruction, retries, and succeeds.
    first = asyncio.run(_collect_text(model.stream([{"role": "user", "content": "hi"}], [], output_schema=spec)))
    assert first == '{"status":"ok","count":9}'
    assert len(captured) == 2
    assert "response_format" in captured[0]
    assert "response_format" not in captured[1]
    assert any(m["role"] == "system" and "report" in m["content"] for m in captured[1]["messages"])
    assert "response_format" in model.rejected_params
    assert not model.supports_structured_outputs()
    caps = capabilities_for_node("openai", dialect="vllm", model_name="legacy-vllm", rejected_params=model.rejected_params)
    assert caps.supports_structured_outputs is False

    # Second call omits response_format immediately (only 1 HTTP request).
    second = asyncio.run(_collect_text(model.stream([{"role": "user", "content": "again"}], [], output_schema=spec)))
    assert second == '{"status":"ok","count":9}'
    assert len(captured) == 3
    assert "response_format" not in captured[2]

    # Switching model clears observed rejection state (ADR 0020).
    model.name = "newer-vllm"
    assert model.supports_structured_outputs()
    assert "response_format" not in model.rejected_params


def test_ollama_degrades_on_rejected_format_and_caches():
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if "format" in body:
            return httpx.Response(400, json={"error": {"message": "unknown field: format"}})
        return httpx.Response(200, content=_openai_sse('{"status":"ok","count":3}'))

    model = OpenAIModel(
        base_url="http://local.test/v1",
        api_key="test",
        model="old-ollama",
        engine="ollama",
        transport=httpx.MockTransport(handler),
    )
    spec = OutputSchema(name="report", schema=SAMPLE_SCHEMA)
    out = asyncio.run(_collect_text(model.stream([{"role": "user", "content": "hi"}], [], output_schema=spec)))
    assert out == '{"status":"ok","count":3}'
    assert len(captured) == 2
    assert "format" in captured[0] and "format" not in captured[1]
    assert "format" in model.rejected_params
    assert not capabilities_for_node("openai", dialect="ollama", rejected_params=model.rejected_params).supports_structured_outputs


def test_gemini_degrades_on_rejected_response_schema_and_caches():
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        if "responseSchema" in body.get("generationConfig", {}):
            return httpx.Response(400, json={"error": {"message": "Unknown name \"responseSchema\": cannot find field."}})
        return httpx.Response(200, content=_gemini_sse('{"status":"ok","count":8}'))

    model = GeminiModel(api_key="k", model="gemini-2.5-flash", transport=httpx.MockTransport(handler))
    spec = OutputSchema(name="report", schema=SAMPLE_SCHEMA)
    out = asyncio.run(_collect_text(model.stream([{"role": "user", "content": "hi"}], [], output_schema=spec)))
    assert out == '{"status":"ok","count":8}'
    assert len(captured) == 2
    assert "responseSchema" in captured[0]["generationConfig"]
    assert "responseSchema" not in captured[1]["generationConfig"]
    assert "responseMimeType" not in captured[1]["generationConfig"]
    sys_parts = captured[1]["systemInstruction"]["parts"]
    assert any("report" in p.get("text", "") for p in sys_parts)
    assert "responseSchema" in model.rejected_params


# ---------------------------------------------------------------------------
# 4. Auxiliary roles: classifier, memory_select, hook_prompt
# ---------------------------------------------------------------------------


def test_classifier_passes_schema_and_parses_json_or_legacy():
    model = _SchemaRecordingModel('{"verdict": "DENY", "reason": "destructive command"}')
    clf = PermissionClassifier(model=model)  # type: ignore[arg-type]
    verdict, reason = asyncio.run(clf.classify(_dummy_tool(), {"file_path": "a.py"}, []))
    assert (verdict, reason) == ("deny", "destructive command")
    assert len(model.calls) == 1
    assert model.calls[0][1] == CLASSIFIER_OUTPUT_SCHEMA

    # Legacy plain-text fallback still works.
    assert parse_verdict("ALLOW safe workspace edit") == ("allow", "safe workspace edit")
    # Fenced / trailing-comma JSON fallback works.
    assert parse_verdict('```json\n{"verdict": "ASK", "reason": "ambiguous",}\n```') == ("ask", "ambiguous")

    legacy_model = _LegacyTwoArgModel("ALLOW legacy model")
    legacy_clf = PermissionClassifier(model=legacy_model)  # type: ignore[arg-type]
    assert asyncio.run(legacy_clf.classify(_dummy_tool(), {}, [])) == ("allow", "legacy model")
    assert legacy_model.calls == 1


def test_memory_select_passes_schema_and_parses_object_or_list():
    headers = [
        MemoryHeader(rel="a.md", name="Alpha", description="first", type="project", mtime=1.0),
        MemoryHeader(rel="b.md", name="Beta", description="second", type="project", mtime=2.0),
    ]
    model = _SchemaRecordingModel('{"selected": [1]}')
    selection = asyncio.run(select_relevant_memories(headers, "check beta", model))
    assert selection.method == "model"
    assert [h.rel for h in selection.headers] == ["b.md"]
    assert len(model.calls) == 1
    assert model.calls[0][1] == MEMORY_SELECT_OUTPUT_SCHEMA

    legacy = _LegacyTwoArgModel("[0]")
    legacy_sel = asyncio.run(select_relevant_memories(headers, "check alpha", legacy))
    assert legacy_sel.method == "model"
    assert [h.rel for h in legacy_sel.headers] == ["a.md"]


def test_hook_prompt_passes_schema_and_repairs_json(tmp_path: Path):
    model = _SchemaRecordingModel('{"ok": false, "reason": "policy block"}')
    reply = asyncio.run(ask_model(model, "check edit"))
    outcome = decision_outcome("before_tool", reply)
    assert outcome.block is True
    assert outcome.reason == "policy block"
    assert len(model.calls) == 1
    assert model.calls[0][1] == PROMPT_HOOK_OUTPUT_SCHEMA

    # Trailing-comma repair fallback.
    repaired = decision_outcome("before_tool", '```json\n{"ok": false, "reason": "bad",}\n```')
    assert repaired.block is True and repaired.reason == "bad"

    # TracedAuxModel forwards output_schema cleanly.
    session = Session.create(tmp_path / "sessions", persist=True, traces_root=tmp_path / "traces", trace_enabled=True)
    assert session.trace is not None
    wrapped_model = _SchemaRecordingModel('{"ok": true}')
    traced_model = traced(wrapped_model, session, "hook_prompt", "lead")
    reply2 = asyncio.run(ask_model(traced_model, "check again"))
    assert decision_outcome("before_tool", reply2).block is False
    assert wrapped_model.calls[0][1] == PROMPT_HOOK_OUTPUT_SCHEMA


# ---------------------------------------------------------------------------
# 5. ModelPool / SDK query() forwarding
# ---------------------------------------------------------------------------


def test_pool_and_sdk_query_forward_output_schema(tmp_path: Path):
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, content=_openai_sse('{"status":"ok","count":42}'))

    model = OpenAIModel(
        base_url="http://local.test/v1",
        api_key="test",
        model="qwen-local",
        engine="vllm",
        transport=httpx.MockTransport(handler),
    )
    pool = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url="http://local.test/v1", model="qwen-local", engine="vllm")},
        RoleRouting(lead="lead"),
        instances={"lead": model},
    )
    session = Session.create(tmp_path / "sessions")
    agent = Agent.create(tmp_path, pool.for_role("lead"), session, services=RuntimeServices.minimal(tmp_path, model_pool=pool))
    spec = OutputSchema(name="answer", schema=SAMPLE_SCHEMA)

    async def _run() -> str:
        final = ""
        async for ev in query("return json", agent, output_schema=spec):
            if hasattr(ev, "final_text"):
                final = ev.final_text
        return final

    result = asyncio.run(_run())
    assert result == '{"status":"ok","count":42}'
    assert captured[0]["response_format"] == spec.to_openai_response_format()


# ---------------------------------------------------------------------------
# 6. Headless CLI: penna -p --output-schema <file>
# ---------------------------------------------------------------------------


def test_cli_args_output_schema_and_acp_epilog(capsys: pytest.CaptureFixture[str]):
    args = parse_args(["-p", "hi", "--output-schema", "schema.json", "--output-format", "json"])
    assert args.output_schema == "schema.json"
    assert args.output_format == "json"

    with pytest.raises(SystemExit):
        parse_args(["--help"])
    help_text = capsys.readouterr().out
    assert "--output-schema" in help_text
    assert "penna acp" in help_text


@pytest.mark.parametrize(
    ("server_reply", "expected_rc", "expected_ok", "expect_structured"),
    [
        ('{"status":"ok","count":3}', 0, True, {"status": "ok", "count": 3}),
        ('{"status":"invalid","count":3}', 1, False, None),
        ("not json at all", 1, False, None),
    ],
)
def test_cli_print_mode_output_schema_validation(
    tmp_path: Path,
    server_reply: str,
    expected_rc: int,
    expected_ok: bool,
    expect_structured: Any,
):
    schema_file = tmp_path / "out_schema.json"
    schema_file.write_text(json.dumps(SAMPLE_SCHEMA), encoding="utf-8")
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, content=_openai_sse(server_reply))

    model = OpenAIModel(
        base_url="http://local.test/v1",
        api_key="test",
        model="qwen-local",
        engine="vllm",
        transport=httpx.MockTransport(handler),
    )
    pool = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url="http://local.test/v1", model="qwen-local", engine="vllm")},
        RoleRouting(lead="lead"),
        instances={"lead": model},
    )
    session = Session.create(tmp_path / "sessions")
    agent = Agent.create(tmp_path, model, session, services=RuntimeServices.minimal(tmp_path, model_pool=pool))
    args = parse_args(["-p", "produce structured output", "--output-format", "json", "--output-schema", str(schema_file)])
    emitted: list[dict[str, Any]] = []
    out = JsonOutput(stream=False, session_id=session.id, write=lambda line: emitted.append(json.loads(line)))
    console = Console(file=io.StringIO())
    cfg = _make_cfg(tmp_path)

    rc = asyncio.run(_run_print_mode(args, console, agent, cfg, out, json_out=True))
    assert rc == expected_rc
    assert len(emitted) == 1
    assert emitted[0]["ok"] is expected_ok
    if expected_ok:
        assert emitted[0]["structured_output"] == expect_structured
    else:
        assert emitted[0]["stop_reason"] == "schema_validation_failed"
    assert captured[0]["response_format"]["type"] == "json_schema"


def test_cli_print_mode_stream_json_emits_structured_output_on_done(tmp_path: Path):
    schema_file = tmp_path / "out_schema.json"
    schema_file.write_text(json.dumps(SAMPLE_SCHEMA), encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_openai_sse('{"status":"ok","count":6}'))

    model = OpenAIModel(
        base_url="http://local.test/v1",
        api_key="test",
        model="qwen-local",
        engine="vllm",
        transport=httpx.MockTransport(handler),
    )
    pool = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url="http://local.test/v1", model="qwen-local", engine="vllm")},
        RoleRouting(lead="lead"),
        instances={"lead": model},
    )
    session = Session.create(tmp_path / "sessions")
    agent = Agent.create(tmp_path, model, session, services=RuntimeServices.minimal(tmp_path, model_pool=pool))
    args = parse_args(["-p", "produce structured output", "--output-format", "stream-json", "--output-schema", str(schema_file)])
    emitted: list[dict[str, Any]] = []
    out = JsonOutput(stream=True, session_id=session.id, write=lambda line: emitted.append(json.loads(line)))
    console = Console(file=io.StringIO())
    cfg = _make_cfg(tmp_path)

    rc = asyncio.run(_run_print_mode(args, console, agent, cfg, out, json_out=True))
    assert rc == 0
    done_events = [item for item in emitted if item.get("type") == "done"]
    assert len(done_events) == 1
    assert done_events[0]["structured_output"] == {"status": "ok", "count": 6}


def test_cli_print_mode_stream_json_schema_failure_omits_done(tmp_path: Path):
    schema_file = tmp_path / "out_schema.json"
    schema_file.write_text(json.dumps(SAMPLE_SCHEMA), encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_openai_sse('{"status":"invalid","count":6}'))

    model = OpenAIModel(
        base_url="http://local.test/v1",
        api_key="test",
        model="qwen-local",
        engine="vllm",
        transport=httpx.MockTransport(handler),
    )
    pool = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url="http://local.test/v1", model="qwen-local", engine="vllm")},
        RoleRouting(lead="lead"),
        instances={"lead": model},
    )
    session = Session.create(tmp_path / "sessions")
    agent = Agent.create(tmp_path, model, session, services=RuntimeServices.minimal(tmp_path, model_pool=pool))
    args = parse_args(["-p", "bad structured output", "--output-format", "stream-json", "--output-schema", str(schema_file)])
    emitted: list[dict[str, Any]] = []
    out = JsonOutput(stream=True, session_id=session.id, write=lambda line: emitted.append(json.loads(line)))
    console = Console(file=io.StringIO())
    cfg = _make_cfg(tmp_path)

    rc = asyncio.run(_run_print_mode(args, console, agent, cfg, out, json_out=True))
    assert rc == 1
    assert not any(item.get("type") == "done" for item in emitted)
    err_events = [item for item in emitted if item.get("type") == "error"]
    assert len(err_events) == 1
    assert err_events[0]["stop_reason"] == "schema_validation_failed"


def test_cli_print_mode_invalid_schema_file_returns_2(tmp_path: Path):
    bad_file = tmp_path / "bad.json"
    bad_file.write_text('["not", "an", "object"]', encoding="utf-8")
    model = OpenAIModel(base_url="http://local.test/v1", api_key="test", model="qwen-local")
    session = Session.create(tmp_path / "sessions")
    agent = Agent.create(tmp_path, model, session, services=RuntimeServices.minimal(tmp_path, model))
    args = parse_args(["-p", "hi", "--output-format", "json", "--output-schema", str(bad_file)])
    emitted: list[dict[str, Any]] = []
    out = JsonOutput(stream=False, session_id=session.id, write=lambda line: emitted.append(json.loads(line)))
    console = Console(file=io.StringIO())
    cfg = _make_cfg(tmp_path)

    rc = asyncio.run(_run_print_mode(args, console, agent, cfg, out, json_out=True))
    assert rc == 2
    assert len(emitted) == 1
    assert emitted[0]["ok"] is False
    assert emitted[0]["stop_reason"] == "invalid_input"


def test_cli_print_mode_degraded_400_still_validates(tmp_path: Path):
    schema_file = tmp_path / "out_schema.json"
    schema_file.write_text(json.dumps(SAMPLE_SCHEMA), encoding="utf-8")
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        if "response_format" in body:
            return httpx.Response(400, json={"error": {"message": "unsupported parameter: response_format"}})
        return httpx.Response(200, content=_openai_sse('{"status":"ok","count":11}'))

    model = OpenAIModel(
        base_url="http://local.test/v1",
        api_key="test",
        model="legacy-local",
        engine="generic",
        transport=httpx.MockTransport(handler),
    )
    pool = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url="http://local.test/v1", model="legacy-local", engine="generic")},
        RoleRouting(lead="lead"),
        instances={"lead": model},
    )
    session = Session.create(tmp_path / "sessions")
    agent = Agent.create(tmp_path, model, session, services=RuntimeServices.minimal(tmp_path, model_pool=pool))
    args = parse_args(["-p", "hi", "--output-format", "json", "--output-schema", str(schema_file)])
    emitted: list[dict[str, Any]] = []
    out = JsonOutput(stream=False, session_id=session.id, write=lambda line: emitted.append(json.loads(line)))
    console = Console(file=io.StringIO())
    cfg = _make_cfg(tmp_path)

    rc = asyncio.run(_run_print_mode(args, console, agent, cfg, out, json_out=True))
    assert rc == 0
    assert calls == 2
    assert emitted[0]["ok"] is True
    assert emitted[0]["structured_output"] == {"status": "ok", "count": 11}
    assert "response_format" in model.rejected_params


def test_engine_probe_default_structured_capability():
    probe = EngineProbe(dialect="llamacpp", source="detected", context_tokens=8192, context_exact=True)
    assert capabilities_for_node("openai", dialect="llamacpp", probe=probe).supports_structured_outputs is True
    assert capabilities_for_node(
        "openai", dialect="llamacpp", probe=probe, rejected_params={"response_format"}
    ).supports_structured_outputs is False
