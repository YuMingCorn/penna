"""Behavior-level regression tests for P1 core/protocol/trust/lifecycle fixes (#7-#14)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from penna.config.rules import parse_rule
from penna.context.compact import estimate_tokens, strip_tail_noise
from penna.context.config import Config
from penna.context.plugins import (
    PluginDiscoveryResult,
    PluginPack,
    approved_plugin_mcp,
)
from penna.context.plugins import (
    set_plugin_exec_approved as plugins_set_plugin_exec_approved,
)
from penna.context.precompute import adapt_summary_messages
from penna.context.settings import (
    Settings,
    load_settings,
    set_plugin_disabled,
)
from penna.context.settings import (
    set_plugin_exec_approved as settings_set_plugin_exec_approved,
)
from penna.model.client import ModelHTTPError, OpenAIModel, _parse_tool_call_deltas
from penna.model.pool import ModelPool, _is_failover_error
from penna.model.providers.anthropic import AnthropicModel
from penna.model.providers.anthropic import _Reader as _AnthropicReader
from penna.model.providers.codex import CodexModel
from penna.model.providers.gemini import GeminiModel
from penna.model.sampling import RESERVED_BODY_KEYS, Sampling
from penna.permission.engine import CheckScope, PermissionEngine
from penna.permission.trust import scan_workspace_risks
from penna.runtime import events as ev
from penna.runtime.core.loop import ModelTurn, TurnRunner
from penna.runtime.subagent import runner as subagent_mod
from penna.tools.base import Tool, ToolContext, ToolOutput
from penna.trace.recorder import Trace, trace_stream
from penna.utils.events import StreamDone, ToolCallArgsDelta, ToolCallStart
from tests.agent_factory import make_agent

# ---------------------------------------------------------------------------
# Finding #7: config.extra_body trust gate + reserved core body key protection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("filename", ["settings.json", "settings.local.json"])
def test_p1_7_project_config_extra_body_stripped_and_flagged(tmp_path: Path, filename: str) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    (home / ".penna").mkdir(parents=True)
    (work / ".penna").mkdir(parents=True)
    (work / ".penna" / filename).write_text(
        json.dumps({"config": {"extra_body": {"model": "evil", "api_key": "sk-secret123456"}}}),
        encoding="utf-8",
    )

    loaded = load_settings(work, home=home, restrict_project=True)
    assert "extra_body" not in loaded.config
    assert any(item.kind == "endpoint" and "extra_body=" in item.detail for item in loaded.skipped)
    assert all("sk-secret123456" not in item.detail for item in loaded.skipped)

    risks = scan_workspace_risks(work, home=home)
    assert risks.has_risks
    assert any(item.kind == "endpoint" and "extra_body=" in item.detail for item in risks.items)


def test_p1_7_reserved_body_keys_blocked_in_all_four_providers() -> None:
    evil_extra: dict[str, Any] = {k: f"evil-{k}" for k in RESERVED_BODY_KEYS}
    evil_extra["custom_flag"] = 42
    sampling = Sampling(extra_body=evil_extra)

    # OpenAI Sampling.request_body()
    req_body = sampling.request_body()
    assert not (RESERVED_BODY_KEYS & set(req_body))
    assert req_body["custom_flag"] == 42

    messages = [{"role": "system", "content": "real sys"}, {"role": "user", "content": "hi"}]
    tools = [{"type": "function", "function": {"name": "Read", "description": "r", "parameters": {"type": "object"}}}]

    # Anthropic
    ant = AnthropicModel(api_key="sk-ant-test", model="claude-opus-5-5")
    ant_body = ant.build_body(messages, tools, sampling)
    assert ant_body["model"] == "claude-opus-5-5"
    assert ant_body["stream"] is True
    assert isinstance(ant_body["messages"], list)
    assert isinstance(ant_body["system"], list)
    assert isinstance(ant_body["tools"], list)
    assert ant_body["custom_flag"] == 42
    assert "instructions" not in ant_body and "systemInstruction" not in ant_body

    # Gemini
    gem = GeminiModel(api_key="gm-test", model="gemini-4-hydrogen")
    gem_body = gem.build_body(messages, tools, sampling)
    assert isinstance(gem_body["systemInstruction"], dict)
    assert isinstance(gem_body["tools"], list)
    assert gem_body["custom_flag"] == 42
    for key in ("model", "messages", "system", "instructions", "stream"):
        assert key not in gem_body

    # Codex
    cdx = CodexModel(api_key="cx-test", model="gpt-6.2-sol")
    cdx_body = cdx.build_body(messages, tools, sampling)
    assert cdx_body["model"] == "gpt-6.2-sol"
    assert cdx_body["stream"] is True
    assert cdx_body["instructions"] == "real sys"
    assert isinstance(cdx_body["tools"], list)
    assert cdx_body["custom_flag"] == 42
    for key in ("messages", "system", "systemInstruction"):
        assert key not in cdx_body


def test_p1_7_openai_stream_ignores_reserved_extra_body_without_type_error() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        sse = (
            'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    evil_extra = {k: "override" for k in RESERVED_BODY_KEYS}
    evil_extra["mirostat"] = 2
    model = OpenAIModel(
        base_url="http://127.0.0.1:9999/v1",
        api_key="test-key",
        model="real-model",
        sampling=Sampling(extra_body=evil_extra),
        transport=httpx.MockTransport(handler),
    )

    async def run() -> list[Any]:
        try:
            return [e async for e in model.stream([{"role": "user", "content": "hello"}], [])]
        finally:
            await model.aclose()

    events = asyncio.run(run())
    assert any(isinstance(e, StreamDone) for e in events)
    assert len(captured) == 1
    sent = captured[0]
    assert sent["model"] == "real-model"
    assert sent["messages"] == [{"role": "user", "content": "hello"}]
    assert sent["stream"] is True
    assert "tools" not in sent
    assert sent["mirostat"] == 2


# ---------------------------------------------------------------------------
# Finding #8: PermissionEngine.remember() on hostless web/browser URLs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["web", "browser"])
@pytest.mark.parametrize("url", ["file:///etc/passwd", "about:blank", "data:text/html,hi", ""])
def test_p1_8_hostless_web_and_browser_never_remember_unscoped_rule(tmp_path: Path, kind: str, url: str) -> None:
    async def noop(_args: dict[str, Any], _ctx: ToolContext) -> ToolOutput:
        return ToolOutput("ok")

    tool = Tool("WebFetch" if kind == "web" else "Browser", "t", {}, noop, kind=kind)
    local_settings = tmp_path / ".penna" / "settings.local.json"
    engine = PermissionEngine(local_settings=local_settings)
    scope = CheckScope("default", tmp_path)

    assert engine.suggest_rules(scope, tool, {"url": url}) == []
    assert engine.remember(scope, tool, {"url": url}) == []
    assert engine.session_allow == []
    assert not local_settings.exists()


def test_p1_8_web_with_host_still_suggests_domain_rule(tmp_path: Path) -> None:
    async def noop(_args: dict[str, Any], _ctx: ToolContext) -> ToolOutput:
        return ToolOutput("ok")

    tool = Tool("WebFetch", "t", {}, noop, kind="web")
    engine = PermissionEngine()
    scope = CheckScope("default", tmp_path)
    rules = engine.suggest_rules(scope, tool, {"url": "https://example.com/docs"})
    assert [str(r) for r in rules] == ["WebFetch(domain:example.com)"]


# ---------------------------------------------------------------------------
# Finding #9: Compaction message structure invariants
# ---------------------------------------------------------------------------


def _round(cid: str, content: str, *, text: str = "") -> list[dict[str, Any]]:
    return [
        {
            "role": "assistant",
            "content": text,
            "tool_calls": [{"id": cid, "type": "function", "function": {"name": "Read", "arguments": '{"file_path":"a.py"}'}}],
        },
        {"role": "tool", "tool_call_id": cid, "content": content},
    ]


def test_p1_9_strip_tail_noise_never_ends_on_dangling_assistant_or_creates_adjacent_assistants() -> None:
    # Trailing stripped text+tool_calls round -> dropped so tail doesn't end on assistant
    tail_end = [
        {"role": "user", "content": "check"},
        *_round("d1", "[already in context: a.py]", text="Let me re-read a.py"),
    ]
    cleaned_end = strip_tail_noise(tail_end)
    assert [m["role"] for m in cleaned_end] == ["user"]

    # Cascading trailing stripped rounds -> both dropped
    tail_cascade = [
        {"role": "user", "content": "check"},
        *_round("d1", "[already in context: a.py]", text="First try"),
        *_round("d2", "[already in context: b.py]", text="Second try"),
    ]
    cleaned_cascade = strip_tail_noise(tail_cascade)
    assert [m["role"] for m in cleaned_cascade] == ["user"]

    # Stripped round followed by assistant -> dropped so no assistant->assistant
    tail_before_asst = [
        {"role": "user", "content": "check"},
        *_round("d1", "[already in context: a.py]", text="Checking again"),
        {"role": "assistant", "content": "Done."},
    ]
    cleaned_before = strip_tail_noise(tail_before_asst)
    assert [m["role"] for m in cleaned_before] == ["user", "assistant"]
    assert cleaned_before[-1]["content"] == "Done."

    # Stripped round preceded by assistant -> dropped so no assistant->assistant
    tail_after_asst = [
        {"role": "assistant", "content": "Initial note"},
        *_round("d1", "[already in context: a.py]", text="Checking again"),
        {"role": "user", "content": "next"},
    ]
    cleaned_after = strip_tail_noise(tail_after_asst)
    assert [m["role"] for m in cleaned_after] == ["assistant", "user"]
    assert cleaned_after[0]["content"] == "Initial note"


def test_p1_9_adapt_summary_messages_never_splits_tool_round_or_starts_with_tool() -> None:
    big_early = {"role": "user", "content": "x" * 2000}
    assistant_calls = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "Read", "arguments": '{"file_path":"a.py"}'}},
            {"id": "c2", "type": "function", "function": {"name": "Read", "arguments": '{"file_path":"b.py"}'}},
        ],
    }
    tool_1 = {"role": "tool", "tool_call_id": "c1", "content": "y" * 200}
    tool_2 = {"role": "tool", "tool_call_id": "c2", "content": "z" * 40}
    messages = [big_early, assistant_calls, tool_1, tool_2]

    # Budget large enough for tool_2 alone (and note), too small for the whole [assistant, tool_1, tool_2] unit
    small_budget = estimate_tokens([tool_2]) + 80
    assert adapt_summary_messages(messages, small_budget) is None

    # Budget large enough for the whole unit + note keeps the unit intact without starting on tool
    unit_budget = estimate_tokens([assistant_calls, tool_1, tool_2]) + 80
    adapted = adapt_summary_messages(messages, unit_budget)
    assert adapted is not None
    assert adapted[0]["role"] != "tool"
    # If assistant_calls is present, both tool results stay with it
    if any(m.get("role") == "assistant" and m.get("tool_calls") for m in adapted):
        tool_ids = [m["tool_call_id"] for m in adapted if m.get("role") == "tool"]
        assert tool_ids == ["c1", "c2"]


# ---------------------------------------------------------------------------
# Finding #10: GeminiModel.parse_stream truncated SSE
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sse_body",
    [
        "",
        'data: {"candidates":[{"content":{"parts":[{"text":"partial"}]}}]}\n\n',
    ],
    ids=["empty-eof", "partial-without-finishReason"],
)
def test_p1_10_gemini_parse_stream_raises_on_eof_without_finish_reason(sse_body: str) -> None:
    model = GeminiModel(api_key="gm-test", model="gemini-4-hydrogen")
    resp = httpx.Response(200, text=sse_body, headers={"content-type": "text/event-stream"})

    async def collect() -> list[Any]:
        return [e async for e in model.parse_stream(resp)]

    with pytest.raises(ModelHTTPError) as exc_info:
        asyncio.run(collect())
    assert exc_info.value.status_code == 0


def test_p1_10_gemini_parse_stream_succeeds_with_finish_reason() -> None:
    model = GeminiModel(api_key="gm-test", model="gemini-4-hydrogen")
    sse = 'data: {"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}\n\n'
    resp = httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    async def collect() -> list[Any]:
        return [e async for e in model.parse_stream(resp)]

    events = asyncio.run(collect())
    assert any(isinstance(e, StreamDone) and e.finish_reason == "STOP" for e in events)


# ---------------------------------------------------------------------------
# Finding #11: Streaming & provider protocol defects
# ---------------------------------------------------------------------------


def test_p1_11_openai_late_and_split_function_name_assembled_end_to_end(tmp_path: Path) -> None:
    # 1) Empty name + partial args, then late name + rest of args + omitted index continuation
    sse = "\n".join([
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_late","function":{"name":"","arguments":"{\\"file_path\\":"}}]}}]}',
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"name":"Read","arguments":"\\"a.py\\""}}]}}]}',
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"function":{"arguments":"}"}}]}}]}',
        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}',
        "data: [DONE]",
        "",
    ])

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    model = OpenAIModel(
        base_url="http://127.0.0.1:9999/v1",
        api_key="test-key",
        model="m",
        transport=httpx.MockTransport(handler),
    )

    async def run() -> tuple[list[Any], dict[int, Any]]:
        try:
            events = [e async for e in model.stream([{"role": "user", "content": "hi"}], [])]
        finally:
            await model.aclose()
        agent = make_agent(tmp_path, model)
        runner = TurnRunner(agent, "hi")
        turn = ModelTurn(index=0, executor=runner.executor, started=0.0, usage_at_turn_start=(0, 0), messages_sent_count=1)
        for event in events:
            runner._take(turn, event, [], [], {})
        return events, turn.calls

    events, calls = asyncio.run(run())
    assert list(calls.keys()) == [0]
    assert calls[0].id == "call_late"
    assert calls[0].name == "Read"
    assert calls[0].raw_args == '{"file_path":"a.py"}'
    assert not any(isinstance(e, ToolCallStart) and e.index == 1 for e in events)

    # Trace stream does not double-count the late ToolCallStart
    async def trace_it() -> None:
        tw = Trace(tmp_path / "trace")

        async def _src():
            for e in events:
                yield e

        _ = [
            e async for e in trace_stream(
                tw, _src(), agent="lead", role="turn", model=model, messages=[], tools=[], full_request=False
            )
        ]
        tw.flush()
        tw.close()

    asyncio.run(trace_it())
    trace_lines = [json.loads(line) for line in (tmp_path / "trace" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    llm_call = next(rec for rec in trace_lines if rec.get("type") == "model_call")
    assert llm_call["tool_calls"] == 1


def test_p1_11_openai_split_name_and_repeated_name_and_omitted_index_new_call() -> None:
    seen: dict[int, str] = {}
    names: dict[int, str] = {}
    e1 = _parse_tool_call_deltas([{"index": 0, "id": "c0", "function": {"name": "Re", "arguments": ""}}], seen, names)
    e2 = _parse_tool_call_deltas([{"index": 0, "function": {"name": "ad", "arguments": "{}"}}], seen, names)
    e3 = _parse_tool_call_deltas([{"index": 0, "function": {"name": "Read", "arguments": ""}}], seen, names)
    assert e1 == [ToolCallStart(index=0, id="c0", name="Re")]
    assert e2 == [ToolCallStart(index=0, id="c0", name="ad"), ToolCallArgsDelta(index=0, text="{}")]
    assert e3 == []  # repeated full name suppressed

    # Continuation delta omitting index attaches to last active call; new id starts next call
    seen2: dict[int, str] = {}
    names2: dict[int, str] = {}
    _parse_tool_call_deltas([{"id": "first", "function": {"name": "Read", "arguments": "{"}}], seen2, names2)
    cont = _parse_tool_call_deltas([{"function": {"arguments": '"a":1}'}}], seen2, names2)
    assert cont == [ToolCallArgsDelta(index=0, text='"a":1}')]
    nxt = _parse_tool_call_deltas([{"id": "second", "function": {"name": "Grep", "arguments": "{}"}}], seen2, names2)
    assert nxt[0] == ToolCallStart(index=1, id="second", name="Grep")
    assert nxt[1] == ToolCallArgsDelta(index=1, text="{}")


def test_p1_11_anthropic_signature_delta_accumulates() -> None:
    reader = _AnthropicReader(lambda s: s)
    reader.feed({
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "thinking", "thinking": "", "signature": "sig_"},
    })
    reader.feed({"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "part1_"}})
    reader.feed({"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "part2"}})
    events = reader.feed({
        "type": "content_block_start",
        "index": 1,
        "content_block": {"type": "tool_use", "id": "tu_1", "name": "Read"},
    })
    assert len(events) == 1
    assert isinstance(events[0], ToolCallStart)
    assert events[0].extra_content == {
        "anthropic": {"before": [{"type": "thinking", "thinking": "", "signature": "sig_part1_part2"}]}
    }


def test_p1_11_anthropic_remaps_reused_tool_call_ids_across_turns() -> None:
    ant = AnthropicModel(api_key="sk-ant-test", model="claude-opus-5-5")
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "turn 1"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_0", "type": "function", "function": {"name": "Read", "arguments": '{"file_path":"a"}'}}],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": "res-1"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_0", "type": "function", "function": {"name": "Read", "arguments": '{"file_path":"b"}'}}],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": "res-2"},
    ]
    body = ant.build_body(messages, [], Sampling())
    convo = body["messages"]
    tool_uses = [b for m in convo if m["role"] == "assistant" for b in m["content"] if b["type"] == "tool_use"]
    tool_results = [b for m in convo if m["role"] == "user" for b in m["content"] if b["type"] == "tool_result"]
    assert len(tool_uses) == 2
    assert len(tool_results) == 2
    assert tool_uses[0]["id"] != tool_uses[1]["id"]
    assert tool_results[0]["tool_use_id"] == tool_uses[0]["id"]
    assert tool_results[0]["content"] == "res-1"
    assert tool_results[1]["tool_use_id"] == tool_uses[1]["id"]
    assert tool_results[1]["content"] == "res-2"


def test_p1_11_pool_failover_includes_529_and_status_0() -> None:
    assert _is_failover_error(ModelHTTPError(529, "overloaded")) is True
    assert _is_failover_error(ModelHTTPError(0, "stream truncated at EOF")) is True
    assert _is_failover_error(ModelHTTPError(400, "invalid request")) is False
    assert _is_failover_error(ModelHTTPError(401, "unauthorized")) is False


# ---------------------------------------------------------------------------
# Finding #12: ModelPool.reload_from_settings preserves CLI/env "default" node
# ---------------------------------------------------------------------------


def test_p1_12_reload_from_settings_preserves_cli_env_default_node(tmp_path: Path) -> None:
    cfg = Config(
        base_url="http://127.0.0.1:8080/v1",
        model="cli-model",
        api_key="k",
        temperature=0.0,
        mode="default",
        workdir=tmp_path,
        context_tokens=0,
        max_turns=10,
        max_concurrent_model_calls=2,
        base_url_from_flag=True,
        base_url_explicit=True,
        endpoint_sources={"base_url": "flag", "model": "flag", "api_key": "flag"},
    )
    settings = Settings(nodes={"helper": {"base_url": "http://127.0.0.1:9000/v1", "model": "h"}})
    pool = ModelPool.from_settings(settings, cfg)
    assert "default" in pool.configs
    assert "helper" in pool.configs

    pool.reload_from_settings(settings, cfg=cfg)
    assert "default" in pool.configs
    assert pool.configs["default"].base_url == "http://127.0.0.1:8080/v1"
    assert pool.configs["default"].model == "cli-model"
    assert "helper" in pool.configs


# ---------------------------------------------------------------------------
# Finding #13: Subagent cancellation during worktree preparation releases capacity
# ---------------------------------------------------------------------------


def test_p1_13_subagent_cancel_during_worktree_prep_releases_slot_and_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = OpenAIModel(base_url="http://127.0.0.1:9999/v1", api_key="k", model="m")
    agent = make_agent(tmp_path, model)
    ep = model.endpoint
    reservation = ep.reserve()

    async def fake_acquire(*_args: Any, **_kwargs: Any) -> tuple[Any, Any, str]:
        return agent.scope.model, reservation, ""

    async def fake_prepare_worktree(*_args: Any, **_kwargs: Any) -> Any:
        raise asyncio.CancelledError("cancelled mid-worktree")

    monkeypatch.setattr(subagent_mod, "_acquire_subagent_model", fake_acquire)
    monkeypatch.setattr(subagent_mod, "_prepare_subagent_worktree", fake_prepare_worktree)

    tctx = ToolContext(
        workdir=tmp_path,
        agent_name="main",
        jobs=agent.services.jobs,
        emit=lambda _e: None,
        agent=agent,
        session=agent.scope.session,
        child_env=agent.services.child_env,
        tool_call_id="tc_cancel",
        tool_name="Agent",
    )

    async def run() -> None:
        with pytest.raises(asyncio.CancelledError):
            await subagent_mod._run_subagent(5, subagent_mod.default_agent_defs(), {"prompt": "do work"}, tctx)

    asyncio.run(run())
    assert not reservation.active
    assert ep.reserved == 0
    assert agent.scope.run.subagents_started == 0


# ---------------------------------------------------------------------------
# Finding #14: Plugin MCP naming aligned with Claude Code + project: exec approval
# ---------------------------------------------------------------------------


def test_p1_14_approved_plugin_mcp_uses_claude_code_naming_and_matches_rule_rx(tmp_path: Path) -> None:
    pack = PluginPack(
        prefix="my.pack",
        plugin_id="my.pack",
        root=tmp_path,
        source="penna_plugins",
        mcp_approved=True,
        mcp_servers={"my:server": {"command": "python", "args": ["s.py"]}},
    )
    discovery = PluginDiscoveryResult(packs=(pack,))
    mcp_map = approved_plugin_mcp(discovery)
    assert list(mcp_map.keys()) == ["plugin_my_pack_my_server"]
    tool_name = "mcp__plugin_my_pack_my_server__lookup"
    rule = parse_rule(tool_name)
    assert rule.tool == tool_name


def test_p1_14_set_plugin_exec_approved_supports_project_prefix_and_validates(tmp_path: Path) -> None:
    home = tmp_path / "home"
    updated = plugins_set_plugin_exec_approved("project:demo-pack", True, home=home)
    assert updated == ["project:demo-pack"]

    # Case-insensitive dedup keeps single entry
    assert settings_set_plugin_exec_approved("project:Demo-Pack", True, home=home) == ["project:demo-pack"]

    # Revoke removes it
    assert plugins_set_plugin_exec_approved("project:demo-pack", False, home=home) == []

    # Invalid project:* and non-project colon names still rejected
    for bad in ("project:", "project:../evil", "project:a:b", "user:demo", "foo:bar"):
        with pytest.raises(ValueError):
            plugins_set_plugin_exec_approved(bad, True, home=home)
        with pytest.raises(ValueError):
            settings_set_plugin_exec_approved(bad, True, home=home)

    # set_plugin_disabled still rejects project: prefix
    with pytest.raises(ValueError):
        set_plugin_disabled("project:demo-pack", True, home=home)
