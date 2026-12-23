from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from penna.cli.commands import apply_config, config_rows, live_config_value
from penna.config.sources import SourceInputs
from penna.config.specs import CONFIG_SPECS, THINKING_DISPLAY_CHOICES
from penna.context.config import SETTING_DEFS, Config, resolve_config_settings
from penna.context.settings import load_settings
from penna.context.user_file import builtin_defaults, slot_for_setting
from penna.model.providers.anthropic import AnthropicModel
from penna.model.sampling import Sampling
from penna.runtime.core.loop import query
from penna.utils import events as ev
from tests.agent_factory import make_agent
from tests.fake import FakeModel, call
from tests.helpers.state_and_config import make_app


def _anthropic_sse(*events: dict[str, Any]) -> httpx.MockTransport:
    body = "".join(f"data: {json.dumps(evt, ensure_ascii=False)}\n\n" for evt in events)
    return httpx.MockTransport(
        lambda _req: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode("utf-8"))
    )


async def _collect_anthropic(events: list[dict[str, Any]]) -> list[ev.Event]:
    model = AnthropicModel(
        base_url="https://api.anthropic.com/v1",
        api_key="sk-ant-test",
        model="claude-opus-4-7",
        transport=_anthropic_sse(*events),
    )
    try:
        return [e async for e in model.stream([{"role": "user", "content": "hi"}], [])]
    finally:
        await model.http.aclose()


# ---- Settings schema & coercion -----------------------------------------------------------------


def test_config_specs_and_defaults_for_telemetry_and_thinking_display(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_SHOW_TURN_TELEMETRY", raising=False)
    monkeypatch.delenv("AGENT_THINKING_DISPLAY", raising=False)

    assert THINKING_DISPLAY_CHOICES == ("hidden", "collapsed", "summary", "full")

    cfg = Config.from_env()
    assert cfg.show_turn_telemetry is False
    assert cfg.thinking_display == "collapsed"

    # Registered in CONFIG_SPECS, SETTING_DEFS, and User file slots
    for key in ("show_turn_telemetry", "thinking_display"):
        assert key in CONFIG_SPECS
        assert key in SETTING_DEFS
        slot = slot_for_setting(key)
        assert slot is not None
        assert slot.block == "config"

    defaults = builtin_defaults()
    assert defaults["config.show_turn_telemetry"] is False
    assert defaults["config.thinking_display"] == "collapsed"

    # show_turn_telemetry coercion
    tele_spec = CONFIG_SPECS["show_turn_telemetry"]
    assert tele_spec.kind == "bool"
    assert tele_spec.coerce(True) is True
    assert tele_spec.coerce(False) is False
    assert tele_spec.coerce("true") is True
    assert tele_spec.coerce("on") is True
    assert tele_spec.coerce("0") is False
    with pytest.raises(ValueError):
        tele_spec.coerce("maybe")

    # thinking_display coercion (all 4 choices + case normalization + rejection)
    td_spec = CONFIG_SPECS["thinking_display"]
    assert td_spec.kind == "str"
    assert td_spec.choices == THINKING_DISPLAY_CHOICES
    assert td_spec.allow_empty is False
    for choice in THINKING_DISPLAY_CHOICES:
        assert td_spec.coerce(choice) == choice
        assert td_spec.coerce(choice.upper()) == choice
    for bad in ("", "   ", "verbose", "raw", "omitted"):
        with pytest.raises(ValueError):
            td_spec.coerce(bad)


def test_settings_json_config_loading_and_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    workdir = tmp_path / "project"
    workdir.mkdir()
    user_dir = home / ".penna"
    user_dir.mkdir(parents=True)
    (user_dir / "settings.json").write_text(
        json.dumps({"config": {"show_turn_telemetry": True, "thinking_display": "summary"}}),
        encoding="utf-8",
    )

    monkeypatch.delenv("AGENT_SHOW_TURN_TELEMETRY", raising=False)
    monkeypatch.delenv("AGENT_THINKING_DISPLAY", raising=False)

    settings = load_settings(workdir, home=home)
    assert not settings.errors
    resolved = resolve_config_settings(SourceInputs(), settings.layers, settings.generated_settings())
    cfg = Config.from_resolved(resolved)
    assert cfg.show_turn_telemetry is True
    assert cfg.thinking_display == "summary"

    # Real env overrides user settings.json cleanly
    env_inputs = SourceInputs(real_env={"AGENT_SHOW_TURN_TELEMETRY": "false", "AGENT_THINKING_DISPLAY": "full"})
    resolved_env = resolve_config_settings(env_inputs, settings.layers, settings.generated_settings())
    cfg_env = Config.from_resolved(resolved_env)
    assert cfg_env.show_turn_telemetry is False
    assert cfg_env.thinking_display == "full"


def test_apply_config_live_updates_renderer_and_config_rows(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    rows_by_key = {row.key: row for row in config_rows(app)}
    assert "show_turn_telemetry" in rows_by_key
    assert rows_by_key["show_turn_telemetry"].kind == "bool"
    assert "thinking_display" in rows_by_key
    assert rows_by_key["thinking_display"].kind == "slider"
    assert rows_by_key["thinking_display"].slider is not None
    assert rows_by_key["thinking_display"].choices == THINKING_DISPLAY_CHOICES

    assert apply_config(app, "show_turn_telemetry", True) == ""
    assert app.cfg.show_turn_telemetry is True
    assert live_config_value(app, "show_turn_telemetry") is True
    assert getattr(app.renderer, "show_turn_telemetry") is True

    assert apply_config(app, "show_turn_telemetry", False) == ""
    assert app.cfg.show_turn_telemetry is False
    assert getattr(app.renderer, "show_turn_telemetry") is False

    for mode in THINKING_DISPLAY_CHOICES:
        assert apply_config(app, "thinking_display", mode) == ""
        assert app.cfg.thinking_display == mode
        assert live_config_value(app, "thinking_display") == mode
        assert getattr(app.renderer, "thinking_display") == mode

    # Safe when renderer is None
    app.renderer = None  # type: ignore[assignment]
    assert apply_config(app, "show_turn_telemetry", True) == ""
    assert app.cfg.show_turn_telemetry is True
    assert apply_config(app, "thinking_display", "hidden") == ""
    assert app.cfg.thinking_display == "hidden"


# ---- Anthropic omitted / redacted / summarized thinking -----------------------------------------


@pytest.mark.asyncio
async def test_anthropic_omitted_thinking_emits_marker_and_preserves_signature_replay() -> None:
    sse = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 100, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig_omitted_47"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Read"}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"path":"a.py"}'}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 42}},
        {"type": "message_stop"},
    ]
    events = await _collect_anthropic(sse)

    thinking = [e for e in events if isinstance(e, ev.ThinkingDelta)]
    assert thinking == [ev.ThinkingDelta(text="", omitted=True)]

    starts = [e for e in events if isinstance(e, ev.ToolCallStart)]
    assert len(starts) == 1
    assert starts[0].extra_content == {
        "anthropic": {"before": [{"type": "thinking", "thinking": "", "signature": "sig_omitted_47"}]}
    }

    # Verify multi-turn tool replay keeps the empty-text signed thinking block intact
    model = AnthropicModel(base_url="https://api.anthropic.com/v1", api_key="sk-ant-test", model="claude-opus-4-7")
    try:
        body = model.build_body(
            [
                {"role": "user", "content": "read a.py"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "toolu_1",
                            "type": "function",
                            "function": {"name": "Read", "arguments": '{"path":"a.py"}'},
                            "extra_content": starts[0].extra_content,
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "toolu_1", "content": "print(1)"},
            ],
            [],
            Sampling(),
        )
    finally:
        await model.http.aclose()

    assistant_blocks = body["messages"][1]["content"]
    assert assistant_blocks[0] == {"type": "thinking", "thinking": "", "signature": "sig_omitted_47"}
    assert assistant_blocks[1]["type"] == "tool_use"


@pytest.mark.asyncio
async def test_anthropic_redacted_thinking_emits_omitted_marker_and_preserves_data() -> None:
    sse = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 50, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "redacted_thinking", "data": "opaque_blob_99"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_2", "name": "Glob"}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 20}},
        {"type": "message_stop"},
    ]
    events = await _collect_anthropic(sse)

    thinking = [e for e in events if isinstance(e, ev.ThinkingDelta)]
    assert thinking == [ev.ThinkingDelta(text="", omitted=True)]

    starts = [e for e in events if isinstance(e, ev.ToolCallStart)]
    assert len(starts) == 1
    assert starts[0].extra_content == {
        "anthropic": {"before": [{"type": "redacted_thinking", "data": "opaque_blob_99"}]}
    }

    model = AnthropicModel(base_url="https://api.anthropic.com/v1", api_key="sk-ant-test", model="claude-opus-4-7")
    try:
        body = model.build_body(
            [
                {"role": "user", "content": "find files"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "toolu_2",
                            "type": "function",
                            "function": {"name": "Glob", "arguments": "{}"},
                            "extra_content": starts[0].extra_content,
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "toolu_2", "content": "a.py"},
            ],
            [],
            Sampling(),
        )
    finally:
        await model.http.aclose()

    assistant_blocks = body["messages"][1]["content"]
    assert assistant_blocks[0] == {"type": "redacted_thinking", "data": "opaque_blob_99"}
    assert assistant_blocks[1]["type"] == "tool_use"


@pytest.mark.asyncio
async def test_anthropic_summarized_thinking_upgrades_from_omitted_marker_to_text() -> None:
    sse = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 60, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Inspect config. "}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Return answer."}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig_sum_1"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "All good."}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 30}},
        {"type": "message_stop"},
    ]
    events = await _collect_anthropic(sse)

    thinking = [e for e in events if isinstance(e, ev.ThinkingDelta)]
    assert thinking == [
        ev.ThinkingDelta(text="", omitted=True),
        ev.ThinkingDelta(text="Inspect config. ", omitted=False),
        ev.ThinkingDelta(text="Return answer.", omitted=False),
    ]
    texts = [e.text for e in events if isinstance(e, ev.TextDelta)]
    assert texts == ["All good."]


@pytest.mark.asyncio
async def test_anthropic_non_empty_initial_thinking_does_not_emit_omitted_marker() -> None:
    sse = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 10, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "Immediate"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    events = await _collect_anthropic(sse)
    thinking = [e for e in events if isinstance(e, ev.ThinkingDelta)]
    assert thinking == [ev.ThinkingDelta(text="Immediate", omitted=False)]


# ---- Loop persistence guard for omitted ThinkingDelta -------------------------------------------


@pytest.mark.asyncio
async def test_loop_yields_omitted_thinking_without_persisting_empty_thinking_field(tmp_path: Path) -> None:
    model = FakeModel([ev.ThinkingDelta(text="", omitted=True), ev.TextDelta(text="Done.")])
    agent = make_agent(tmp_path, model)

    emitted = [e async for e in query("hello", agent)]

    omitted_events = [e for e in emitted if isinstance(e, ev.ThinkingDelta)]
    assert omitted_events == [ev.ThinkingDelta(text="", omitted=True)]

    assistant_msgs = [m for m in agent.scope.session.messages if m.get("role") == "assistant"]
    assert len(assistant_msgs) == 1
    assert assistant_msgs[0]["content"] == "Done."
    assert "_thinking" not in assistant_msgs[0]


@pytest.mark.asyncio
async def test_loop_persists_real_thinking_when_omitted_marker_is_followed_by_text(tmp_path: Path) -> None:
    model = FakeModel([
        ev.ThinkingDelta(text="", omitted=True),
        ev.ThinkingDelta(text="Step 1. "),
        ev.ThinkingDelta(text="Step 2."),
        ev.TextDelta(text="Result."),
    ])
    agent = make_agent(tmp_path, model)

    emitted = [e async for e in query("solve", agent)]

    thinking_events = [e for e in emitted if isinstance(e, ev.ThinkingDelta)]
    assert [(e.text, e.omitted) for e in thinking_events] == [
        ("", True),
        ("Step 1. ", False),
        ("Step 2.", False),
    ]

    assistant_msgs = [m for m in agent.scope.session.messages if m.get("role") == "assistant"]
    assert len(assistant_msgs) == 1
    assert assistant_msgs[0]["_thinking"] == "Step 1. Step 2."


@pytest.mark.asyncio
async def test_subagent_wrapup_omitted_thinking_does_not_persist_empty_thinking(tmp_path: Path) -> None:
    # Turn 1 calls an unknown tool so max_turns=1 triggers subagent wrapup; Turn 2 is wrapup with omitted thinking.
    model = FakeModel(
        call("NoSuchTool", {}),
        [ev.ThinkingDelta(text="", omitted=True), ev.TextDelta(text="Wrapup summary.")],
    )
    agent = make_agent(tmp_path, model, max_turns=1, depth=1)

    emitted = [e async for e in query("work", agent)]

    omitted_events = [e for e in emitted if isinstance(e, ev.ThinkingDelta)]
    assert any(e.text == "" and e.omitted is True for e in omitted_events)

    assistant_msgs = [m for m in agent.scope.session.messages if m.get("role") == "assistant"]
    wrapup_msg = assistant_msgs[-1]
    assert wrapup_msg["content"] == "Wrapup summary."
    assert "_thinking" not in wrapup_msg
