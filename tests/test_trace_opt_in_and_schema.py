from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from penna.cli.args import _subcommand_help_text, parse_args
from penna.config.specs import CONFIG_SPECS
from penna.context.config import (
    Config,
    SourceInputs,
    flags_from_args,
    resolve_config_settings,
    traces_root,
    user_project_dir,
)
from penna.context.session import Session
from penna.model.client import ModelHTTPError
from penna.model.providers.anthropic import AnthropicModel
from penna.model.providers.gemini import GeminiModel
from penna.runtime.agent.agent import Agent, child_session
from penna.trace.recorder import trace_stream
from penna.utils import events as ev


def _read_events(trace_root: Path) -> list[dict[str, Any]]:
    events_file = trace_root / "events.jsonl"
    assert events_file.is_file()
    return [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]


def _sse_response(lines: list[str]) -> httpx.Response:
    body = ("\n".join(lines) + "\n").encode("utf-8")
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)


def test_trace_config_defaults_and_env_aliases(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PENNA_TRACE", raising=False)
    monkeypatch.delenv("AGENT_TRACE", raising=False)

    cfg = Config.from_env()
    assert cfg.trace_enabled is False
    assert cfg.trace_dir == "user"
    assert "trace_enabled" in CONFIG_SPECS
    assert CONFIG_SPECS["trace_enabled"].kind == "bool"
    assert traces_root(tmp_path / "work", cfg.trace_dir) == user_project_dir(tmp_path / "work") / "traces"

    # PENNA_TRACE enables trace
    r_penna = resolve_config_settings(SourceInputs(real_env={"PENNA_TRACE": "1"}))
    assert r_penna["trace_enabled"].value is True

    # AGENT_TRACE alias also enables trace
    r_agent = resolve_config_settings(SourceInputs(real_env={"AGENT_TRACE": "true"}))
    assert r_agent["trace_enabled"].value is True

    # Explicit PENNA_TRACE wins over AGENT_TRACE in the same source
    r_both = resolve_config_settings(SourceInputs(real_env={"PENNA_TRACE": "0", "AGENT_TRACE": "1"}))
    assert r_both["trace_enabled"].value is False


def test_cli_trace_flag_and_help_text() -> None:
    ns_off = parse_args([])
    assert ns_off.trace is False
    assert "trace_enabled" not in flags_from_args(ns_off)

    ns_on = parse_args(["--trace"])
    assert ns_on.trace is True
    assert flags_from_args(ns_on)["trace_enabled"] is True

    trace_help = _subcommand_help_text("trace")
    assert "--format sft|atif" in trace_help
    assert "--no-redact" in trace_help


def test_session_default_off_keeps_wal_on_and_creates_no_trace_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    work = tmp_path / "work"
    work.mkdir()
    root = traces_root(work, "user")

    session = Session.create(work, traces_root=root)
    assert session.persist is True
    assert session.trace_enabled is False
    assert session.trace is None
    assert not root.exists()

    session.append({"role": "user", "content": "hello wal"})
    assert session.path.is_file()
    assert not root.exists()

    loaded = Session.load(work, session.id, root)
    assert loaded.trace_enabled is False
    assert loaded.trace is None
    assert not root.exists()

    latest = Session.latest(work, root)
    assert latest.trace_enabled is False
    assert latest.trace is None
    assert not root.exists()


def test_session_trace_enabled_and_idempotent_runtime_toggle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    work = tmp_path / "work"
    work.mkdir()
    root = traces_root(work, "user")

    # Eagerly attached when trace_enabled=True
    s1 = Session.create(work, traces_root=root, trace_enabled=True)
    assert s1.trace is not None
    assert (s1.trace.root / "manifest.json").is_file()
    assert s1.trace.root.parent == user_project_dir(work) / "traces"
    s1.disable_trace()

    # Runtime toggle on a session created with default off
    s2 = Session.create(work, traces_root=root)
    assert s2.trace is None
    assert s2.enable_trace() is s2.trace
    first = s2.trace
    assert first is not None
    # Idempotent enable
    assert s2.enable_trace() is first
    seq1 = first.record("custom", val=1)

    # Disable flushes/closes and detaches; calling again is safe
    s2.disable_trace()
    assert s2.trace is None
    assert s2.trace_enabled is False
    s2.disable_trace()

    # Re-enabling gets a live Trace continuing seq monotonically
    second = s2.enable_trace()
    assert second is not None
    seq2 = second.record("custom", val=2)
    assert seq2 > seq1
    s2.disable_trace()

    rows = _read_events(first.root)
    seqs = [r["seq"] for r in rows]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))

    # persist=False is a no-op
    ephemeral = Session.create(work, persist=False, traces_root=root)
    assert ephemeral.enable_trace() is None
    assert ephemeral.trace is None


def test_subagent_inherits_trace_and_parent_linkage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    work = tmp_path / "work"
    work.mkdir()
    root = traces_root(work, "user")

    lead_off = Session.create(work, traces_root=root, trace_enabled=False)
    child_off = child_session(lead_off, "sub1")
    assert child_off.trace_enabled is False
    assert child_off.trace is None

    lead_on = Session.create(work, traces_root=root, trace_enabled=True)
    assert lead_on.trace is not None
    parent_agent = Agent.create(work, None, lead_on)
    child_agent = parent_agent.spawn_child("sub1", parent_tool_call_id="call_abc")
    assert child_agent.scope.parent_agent == "lead"
    assert child_agent.scope.parent_tool_call_id == "call_abc"
    assert child_agent.scope.session.trace_enabled is True
    assert child_agent.scope.session.trace is lead_on.trace

    lead_on.disable_trace()


@pytest.mark.asyncio
async def test_trace_schema_parent_linkage_tito_and_verifier_signal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    work = tmp_path / "work"
    work.mkdir()
    session = Session.create(work, traces_root=traces_root(work, "user"), trace_enabled=True)
    trace = session.trace
    assert trace is not None

    # Clean records omit empty optional keys
    trace.request(agent="lead", prompt="hi")
    trace.request(agent="sub1", parent_agent="lead", parent_tool_call_id="call_1", prompt="sub hi")

    # model_call with tito filters to known keys and omits when absent
    trace.model_call(agent="lead", role="turn", finish="stop")
    trace.model_call(
        agent="sub1",
        role="turn",
        parent_agent="lead",
        parent_tool_call_id="call_1",
        tito={
            "prompt_token_ids": [1, 2, 3],
            "completion_token_ids": [4, 5],
            "logprobs": [-0.1, -0.2],
            "ignored": "nope",
        },
        finish="stop",
    )

    # trace_stream passes optional parent linkage & tito through
    async def one_turn():
        yield ev.TextDelta(text="ok")
        yield ev.StreamDone(finish_reason="end_turn")

    model = SimpleNamespace(name="claude-test", base_url="http://127.0.0.1:1/v1")
    async for _ in trace_stream(
        trace,
        one_turn(),
        agent="sub2",
        role="turn",
        model=model,
        messages=[{"role": "user", "content": "hi"}],
        tools=[],
        full_request=False,
        parent_agent="lead",
        parent_tool_call_id="call_2",
        tito={"prompt_token_ids": [10], "completion_token_ids": [20]},
    ):
        pass

    trace.record_verifier_signal(True, score=0.95, source="pytest", details={"tests": 12})
    trace.record_verifier_signal(None, source="manual")
    session.disable_trace()

    rows = _read_events(trace.root)
    reqs = [r for r in rows if r["type"] == "request"]
    assert "parent_agent" not in reqs[0] and "parent_tool_call_id" not in reqs[0]
    assert reqs[1]["parent_agent"] == "lead" and reqs[1]["parent_tool_call_id"] == "call_1"

    calls = [r for r in rows if r["type"] == "model_call"]
    assert "parent_agent" not in calls[0] and "tito" not in calls[0]
    assert calls[1]["parent_agent"] == "lead" and calls[1]["parent_tool_call_id"] == "call_1"
    assert calls[1]["tito"] == {
        "prompt_token_ids": [1, 2, 3],
        "completion_token_ids": [4, 5],
        "logprobs": [-0.1, -0.2],
    }
    assert calls[2]["agent"] == "sub2"
    assert calls[2]["parent_agent"] == "lead"
    assert calls[2]["parent_tool_call_id"] == "call_2"
    assert calls[2]["finish"] == "end_turn"
    assert calls[2]["tito"] == {"prompt_token_ids": [10], "completion_token_ids": [20]}

    signals = [r for r in rows if r["type"] == "verifier_signal"]
    assert signals[0]["passed"] is True
    assert signals[0]["score"] == 0.95
    assert signals[0]["source"] == "pytest"
    assert signals[0]["details"] == {"tests": 12}
    assert signals[1]["passed"] is None
    assert signals[1]["source"] == "manual"
    assert "score" not in signals[1] and "details" not in signals[1]


@pytest.mark.asyncio
async def test_anthropic_emits_stream_done_on_normal_and_truncated_stop_reasons() -> None:
    model = AnthropicModel(base_url="https://api.anthropic.com/v1", api_key="sk-test", model="claude-opus-5-5")

    for stop_reason, expect_notice in (("end_turn", False), ("tool_use", False), ("max_tokens", True)):
        resp = _sse_response([
            'data: {"type":"message_start","message":{"usage":{"input_tokens":10,"output_tokens":0}}}',
            'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":"hi"}}',
            f'data: {{"type":"message_delta","delta":{{"stop_reason":"{stop_reason}"}},"usage":{{"output_tokens":5}}}}',
            'data: {"type":"message_stop"}',
        ])
        events = [e async for e in model.parse_stream(resp)]
        dones = [e for e in events if isinstance(e, ev.StreamDone)]
        notices = [e for e in events if isinstance(e, ev.Notice)]
        assert [d.finish_reason for d in dones] == [stop_reason]
        assert bool(notices) is expect_notice


@pytest.mark.asyncio
async def test_gemini_emits_stream_done_on_normal_and_truncated_finish_reasons() -> None:
    model = GeminiModel(base_url="https://generativelanguage.googleapis.com/v1beta", api_key="gm-test", model="gemini-4-hydrogen")

    resp_stop = _sse_response([
        'data: {"candidates":[{"content":{"parts":[{"text":"hello"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":4,"candidatesTokenCount":2,"totalTokenCount":6}}',
    ])
    ev_stop = [e async for e in model.parse_stream(resp_stop)]
    assert [e.finish_reason for e in ev_stop if isinstance(e, ev.StreamDone)] == ["STOP"]
    assert not any(isinstance(e, ev.Notice) for e in ev_stop)

    resp_trunc = _sse_response([
        'data: {"candidates":[{"content":{"parts":[{"text":"cut"}]},"finishReason":"MAX_TOKENS"}]}',
    ])
    ev_trunc = [e async for e in model.parse_stream(resp_trunc)]
    assert [e.finish_reason for e in ev_trunc if isinstance(e, ev.StreamDone)] == ["max_tokens"]
    assert any(isinstance(e, ev.Notice) for e in ev_trunc)

    resp_fail = _sse_response([
        'data: {"candidates":[{"content":{"parts":[{"text":"nope"}]},"finishReason":"SAFETY"}]}',
    ])
    with pytest.raises(ModelHTTPError):
        _ = [e async for e in model.parse_stream(resp_fail)]
