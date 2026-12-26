"""Behavior tests for ReadSessionArchive over Penna's append-only Session WAL."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from penna.config.primitives import ChildEnv
from penna.context.session import Session, session_turn_lock
from penna.runtime.agent.agent import Agent
from penna.runtime.core.compaction import _record_sources
from penna.tools import default_tools
from penna.tools.archive import (
    archive_tools,
    extract_archive_turns,
    parse_archive_query,
    read_session_archive_tool,
    render_archive_selection,
    select_archive_turns,
)
from penna.tools.base import ToolContext
from penna.tools.schema import validate_args
from tests.agent_factory import make_agent


def _make_ctx(
    workdir: Path,
    session: object,
    *,
    agent: Agent | None = None,
    child_env: ChildEnv | None = None,
    tool_name: str = "ReadSessionArchive",
) -> ToolContext:
    return ToolContext(
        workdir=workdir,
        agent_name="lead",
        jobs=None,
        agent=agent,
        session=session,
        child_env=child_env if child_env is not None else ChildEnv(),
        tool_name=tool_name,
    )


def _tool_round(
    call_id: str,
    name: str,
    args: dict[str, object],
    output: str,
) -> tuple[dict[str, object], dict[str, object]]:
    assistant_msg: dict[str, object] = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
        ],
    }
    tool_msg: dict[str, object] = {"role": "tool", "tool_call_id": call_id, "content": output}
    return assistant_msg, tool_msg


def _seed_raw_wal(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


@pytest.mark.parametrize("is_remote", [False, True])
def test_default_tools_registers_read_session_archive_deferred(is_remote: bool, tmp_path: Path) -> None:
    reg = default_tools(is_remote=is_remote, remote_shell_label="bash" if is_remote else None)
    tool = reg.get("ReadSessionArchive")
    assert tool is not None
    assert tool.defer is True
    assert tool.read_only is True
    assert tool.auto_allow is True
    assert tool.kind == "other"
    assert len(tool.description) <= 600

    initial_names = {entry["function"]["name"] for entry in reg.schemas(include_deferred=False)}
    assert "ReadSessionArchive" not in initial_names

    search = reg.get("ToolSearch")
    assert search is not None
    ctx = _make_ctx(tmp_path, session=None)
    result = asyncio.run(search.run({"query": "select:ReadSessionArchive"}, ctx))
    assert not result.is_error
    assert "ReadSessionArchive" in result.content

    active_names = {entry["function"]["name"] for entry in reg.schemas(include_deferred=False)}
    assert "ReadSessionArchive" in active_names

    raw_args: dict[str, object] = {"query": None, "around_turn": None, "window": None, "max_chars": None}
    assert tool.normalize_args is not None
    normalized = tool.normalize_args(raw_args)
    checked, errors = validate_args(tool.parameters, normalized)
    assert errors == []
    assert checked == {}


def test_missing_session_and_nonexistent_wal_return_errors(tmp_path: Path) -> None:
    tool = read_session_archive_tool()

    no_session = asyncio.run(tool.run({}, _make_ctx(tmp_path, session=None)))
    assert no_session.is_error is True

    bad_path_session = SimpleNamespace(path=tmp_path / "does-not-exist.jsonl")
    missing_file = asyncio.run(tool.run({}, _make_ctx(tmp_path, session=bad_path_session)))
    assert missing_file.is_error is True

    empty_wal = tmp_path / "empty.jsonl"
    empty_wal.write_text("", encoding="utf-8")
    empty_res = asyncio.run(tool.run({}, _make_ctx(tmp_path, session=SimpleNamespace(path=empty_wal))))
    assert empty_res.is_error is False
    assert "0 turns" in empty_res.content

    lifecycle_only = tmp_path / "lifecycle.jsonl"
    _seed_raw_wal(
        lifecycle_only,
        [
            {"kind": "event", "event": {"type": "done"}},
            {"kind": "tool_started", "tool_call_id": "t1", "read_only": True},
            {"kind": "turn_cancelled"},
            {"kind": "checkpoint", "sha": "abc123"},
            {"kind": "request_lost"},
            {"kind": "bg_task_started", "task_id": "j1", "task_kind": "bash", "name": "build"},
            {"kind": "bg_task_finished", "task_id": "j1", "state": "done"},
            {"kind": "subagent_started", "name": "helper"},
            {"kind": "subagent_finished", "name": "helper"},
            {"kind": "user_shell", "content": "echo hi"},
            {"kind": "user_shell_consumed"},
        ],
    )
    lc_res = asyncio.run(tool.run({}, _make_ctx(tmp_path, session=SimpleNamespace(path=lifecycle_only))))
    assert lc_res.is_error is False
    assert "0 turns" in lc_res.content


def test_parse_archive_query_rejects_invalid_types_and_bounds() -> None:
    assert isinstance(parse_archive_query({"around_turn": True}, max_output_limit=1000), str)
    assert isinstance(parse_archive_query({"window": False}, max_output_limit=1000), str)
    assert isinstance(parse_archive_query({"max_chars": True}, max_output_limit=1000), str)
    assert isinstance(parse_archive_query({"around_turn": 0}, max_output_limit=1000), str)
    assert isinstance(parse_archive_query({"window": -1}, max_output_limit=1000), str)
    assert isinstance(parse_archive_query({"max_chars": 0}, max_output_limit=1000), str)
    assert isinstance(parse_archive_query({"query": 123}, max_output_limit=1000), str)

    spec = parse_archive_query({"query": "   \t  ", "max_chars": 99999}, max_output_limit=500)
    assert not isinstance(spec, str)
    assert spec.query is None
    assert spec.window == 2
    assert spec.max_chars == 500


def test_cross_compact_epoch_retrieval_and_noise_filtering(tmp_path: Path) -> None:
    session = Session.create(tmp_path, persist=True)
    session.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Inspect the database migration BUG_ALPHA_99."},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            ],
            "_internal_trace_id": "INTERNAL_META_LEAK",
        }
    )
    session.append_user_note("<system-reminder>Permission mode: default</system-reminder>")
    session.append_user_note("Extra user clarification on turn 1.")
    a1, t1 = _tool_round(
        "call_1",
        "Read",
        {"file_path": "migrations/001.sql"},
        "CREATE TABLE users (id INT PRIMARY KEY); ORIGINAL_TOOL_OUTPUT_TOKEN",
    )
    a1["_internal_cache_tag"] = "INTERNAL_CACHE_LEAK"
    t1["_internal_note"] = "INTERNAL_TOOL_META_LEAK"
    session.append(a1)
    session.append(t1)

    session.append({"role": "user", "content": "Now check tests."})
    session.append({"role": "assistant", "content": "All tests pass in epoch 0."})

    session.replace(
        [
            {"role": "user", "content": "<conversation-summary>COMPACT_SUMMARY_NOISE</conversation-summary>"},
            {"role": "user", "content": "Now check tests."},
            {"role": "assistant", "content": "All tests pass in epoch 0."},
        ]
    )

    session.append({"role": "user", "content": "Deploy staging check."})
    session.append({"role": "assistant", "content": "Staging looks green."})

    session.clear_outputs(
        [{"index": 0, "tool_call_id": "call_1", "content": "CLEARED_PLACEHOLDER"}]
    )
    session.log("event", event={"type": "done"})
    session.close()

    tool = read_session_archive_tool()
    res = asyncio.run(tool.run({"query": "BUG_ALPHA_99", "window": 1}, _make_ctx(tmp_path, session=session)))
    assert res.is_error is False
    assert "=== Turn 1 (epoch 0) [MATCH] ===" in res.content
    assert "=== Turn 2 (epoch 0) ===" in res.content
    assert "ORIGINAL_TOOL_OUTPUT_TOKEN" in res.content
    assert "[tool_call Read (id=call_1)]" in res.content
    assert "[tool_result Read (id=call_1)]" in res.content
    assert "[image]" in res.content
    assert "Extra user clarification on turn 1." in res.content

    assert "COMPACT_SUMMARY_NOISE" not in res.content
    assert "INTERNAL_META_LEAK" not in res.content
    assert "INTERNAL_CACHE_LEAK" not in res.content
    assert "INTERNAL_TOOL_META_LEAK" not in res.content
    assert "<system-reminder>" not in res.content
    assert res.content.count("All tests pass in epoch 0.") == 1

    tail = asyncio.run(tool.run({"around_turn": 3, "window": 0}, _make_ctx(tmp_path, session=session)))
    assert tail.is_error is False
    assert "=== Turn 3 (epoch 1) [MATCH] ===" in tail.content
    assert "Staging looks green." in tail.content
    assert "across 2 epoch(s)" in tail.content


def test_corrupt_and_partial_wal_lines_are_skipped_without_modifying_file(tmp_path: Path) -> None:
    wal = tmp_path / "partial.jsonl"
    content = (
        json.dumps({"kind": "message", "message": {"role": "user", "content": "Valid turn 1"}}) + "\n"
        + "{not valid json\n"
        + json.dumps(["not", "a", "dict"]) + "\n"
        + '{"kind": "message", "message": {"role": "assistant"'
    )
    wal.write_text(content, encoding="utf-8")

    tool = read_session_archive_tool()
    res = asyncio.run(tool.run({}, _make_ctx(tmp_path, session=SimpleNamespace(path=wal))))
    assert res.is_error is False
    assert "Valid turn 1" in res.content
    assert wal.read_text(encoding="utf-8") == content


def test_query_window_gap_markers_regex_fallback_and_modes(tmp_path: Path) -> None:
    session = Session.create(tmp_path, persist=True)
    for idx in range(1, 9):
        marker = "NEEDLE[unclosed" if idx == 2 else f"payload_{idx}"
        if idx == 7:
            marker = "NEEDLE[unclosed again"
        session.append({"role": "user", "content": f"User turn {idx}: {marker}"})
        session.append({"role": "assistant", "content": f"Assistant turn {idx}."})
    session.close()

    tool = read_session_archive_tool()
    ctx = _make_ctx(tmp_path, session=session)

    fb = asyncio.run(tool.run({"query": "NEEDLE[unclosed", "window": 1}, ctx))
    assert fb.is_error is False
    assert "invalid regex" in fb.content.lower()
    assert "Turn 2 (epoch 0) [MATCH]" in fb.content
    assert "Turn 7 (epoch 0) [MATCH]" in fb.content
    assert "skipped 2 turn(s)" in fb.content

    miss = asyncio.run(tool.run({"query": "NEVER_EXISTS_XYZ"}, ctx))
    assert miss.is_error is False
    assert "No archived turns matched" in miss.content

    oob = asyncio.run(tool.run({"around_turn": 99}, ctx))
    assert oob.is_error is True
    assert "1..8" in oob.content

    scoped_hit = asyncio.run(tool.run({"query": "payload_3", "around_turn": 3, "window": 1}, ctx))
    assert scoped_hit.is_error is False
    assert "Turn 3 (epoch 0) [MATCH]" in scoped_hit.content

    scoped_miss = asyncio.run(tool.run({"query": "payload_8", "around_turn": 3, "window": 1}, ctx))
    assert scoped_miss.is_error is False
    assert "No archived turns matched" in scoped_miss.content

    tail = asyncio.run(tool.run({"window": 1}, ctx))
    assert tail.is_error is False
    assert "Turn 6 (epoch 0)" in tail.content
    assert "Turn 7 (epoch 0)" in tail.content
    assert "Turn 8 (epoch 0)" in tail.content
    assert "Turn 5 (epoch 0)" not in tail.content


def test_secret_redaction_blocks_query_oracle_and_truncation_respects_caps(tmp_path: Path) -> None:
    cred_secret = "custom-cred-9876543210"
    api_secret = "sk-live-secret-abcdef1234567890"
    gh_secret = "ghp_1234567890ABCDEFGHIJ123456"
    pw_secret = "supersecretpass99"
    model_api_secret = "model-api-secret-xyz987654"

    session = Session.create(tmp_path, persist=True)
    session.append(
        {
            "role": "user",
            "content": (
                f"Use {api_secret}, {gh_secret}, password={pw_secret}, "
                f"cred {cred_secret}, and key {model_api_secret}. "
                + ("filler " * 200)
            ),
        }
    )
    session.append({"role": "assistant", "content": "Noted."})
    session.close()

    env = ChildEnv()
    env.register_credential(cred_secret)
    model_stub = SimpleNamespace(api_key=model_api_secret)
    agent = make_agent(tmp_path, model_stub, session=session)
    tool = read_session_archive_tool(max_output=240)
    agent.scope.tools.add(tool)
    ctx = _make_ctx(tmp_path, session=session, agent=agent, child_env=env)

    full = asyncio.run(tool.run({"around_turn": 1, "window": 0, "max_chars": 9999}, ctx))
    assert full.is_error is False
    assert len(full.content) <= 240
    for leaked in (cred_secret, api_secret, gh_secret, pw_secret, model_api_secret):
        assert leaked not in full.content

    for secret in (cred_secret, model_api_secret):
        oracle = asyncio.run(tool.run({"query": secret}, ctx))
        assert oracle.is_error is False
        assert "No archived turns matched" in oracle.content

    turns, epochs = extract_archive_turns(
        [{"kind": "message", "message": {"role": "user", "content": "A" * 500}}]
    )
    spec = parse_archive_query({"max_chars": 80}, max_output_limit=1000)
    assert not isinstance(spec, str)
    sel = select_archive_turns(turns, spec, total_epochs=epochs)
    assert not isinstance(sel, str)
    rendered = render_archive_selection(sel, spec)
    assert len(rendered) <= 80
    assert "truncated" in rendered


def test_async_wal_unflushed_writes_and_deferred_compact_are_visible(tmp_path: Path) -> None:
    tool = read_session_archive_tool()

    async def scenario() -> str:
        session = Session.create(tmp_path, persist=True)
        session.append({"role": "user", "content": "Turn one initial."})
        session.append({"role": "assistant", "content": "Reply one."})
        for idx in range(2, 6):
            session.append({"role": "user", "content": f"Burst turn {idx}."})
            session.append({"role": "assistant", "content": f"Burst reply {idx}."})
        session.replace(
            [{"role": "user", "content": "<conversation-summary>DEFERRED_SUMMARY</conversation-summary>"}],
            defer_disk=True,
        )
        session.append({"role": "user", "content": "Post deferred compact turn 6."})
        session.append({"role": "assistant", "content": "Post deferred compact reply 6."})
        try:
            res = await tool.run({"window": 10}, _make_ctx(tmp_path, session=session))
            assert res.is_error is False
            return res.content
        finally:
            session.close()

    output = asyncio.run(scenario())
    assert "Turn one initial." in output
    for idx in range(2, 6):
        assert f"Burst turn {idx}." in output
    assert "Post deferred compact turn 6." in output
    assert "DEFERRED_SUMMARY" not in output
    assert "across 2 epoch(s)" in output


def test_read_session_archive_under_session_turn_lock_keeps_persistence_and_reads(tmp_path: Path) -> None:
    tool = read_session_archive_tool()

    async def scenario() -> tuple[str, bool]:
        session = Session.create(tmp_path, persist=True)
        try:
            with session_turn_lock(session.path):
                session.append({"role": "user", "content": "Locked turn 1."})
                session.append({"role": "assistant", "content": "Locked reply 1."})
                session.replace([], defer_disk=True)
                session.append({"role": "user", "content": "Locked turn 2."})
                res = await tool.run({"query": "Locked turn"}, _make_ctx(tmp_path, session=session))
                assert res.is_error is False
                return res.content, session.persist
        finally:
            session.close()

    output, still_persisting = asyncio.run(scenario())
    assert still_persisting is True
    assert "Locked turn 1." in output
    assert "Locked turn 2." in output


def test_record_sources_points_to_tool_search_and_archive_without_raw_jsonl(tmp_path: Path) -> None:
    model = SimpleNamespace(name="dummy")

    persisted = Session.create(tmp_path, persist=True, trace_enabled=False)
    agent_persist = make_agent(tmp_path, model, session=persisted)
    text_persist = _record_sources(agent_persist)
    assert "ToolSearch" in text_persist
    assert "ReadSessionArchive" in text_persist
    assert ".jsonl" not in text_persist
    assert "read it with Read" not in text_persist

    traced = Session.create(tmp_path, persist=True, traces_root=tmp_path / "traces", trace_enabled=True)
    try:
        agent_traced = make_agent(tmp_path, model, session=traced)
        text_traced = _record_sources(agent_traced)
        assert "ToolSearch" in text_traced
        assert "ReadSessionArchive" in text_traced
        assert "trace directory" in text_traced
        assert ".jsonl" not in text_traced
    finally:
        traced.disable_trace()
        traced.close()

    ephemeral = Session.create(tmp_path, persist=False, trace_enabled=False)
    agent_ephem = make_agent(tmp_path, model, session=ephemeral)
    assert _record_sources(agent_ephem) == ""


def test_archive_tools_factory_returns_read_session_archive() -> None:
    tools = archive_tools()
    assert len(tools) == 1
    assert tools[0].name == "ReadSessionArchive"
    assert tools[0].defer is True
