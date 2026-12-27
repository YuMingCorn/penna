"""Behavioral tests for ADR 0014 Phase 04: Single-source spill-to-disk pipeline."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.render.cards import spill_if_needed, spill_output
from penna.cli.render.renderer import Renderer
from penna.config.defaults import int_constant
from penna.context.compact import CompactionConfig
from penna.context.compact_clearing import OVERSIZED_TOOL_INPUT_CHARS, clear_old_tool_outputs
from penna.context.session import Session
from penna.permission.engine import PermissionEngine
from penna.runtime.core.compaction import ToolOutputClearer, _input_spill_dir, _lazy_spill_for
from penna.runtime.core.compaction import Env as CompactEnv
from penna.runtime.core.compaction import Pass as CompactPass
from penna.runtime.core.compaction import Tokens as CompactTokens
from penna.runtime.core.executor import StreamingToolExecutor
from penna.runtime.core.hooks import HookDispatcher, outcome_from_json
from penna.runtime.subagent.transcript import ToolItem
from penna.tools import default_tools
from penna.tools.base import Tool, ToolContext, ToolOutput
from penna.trace.recorder import spill_ephemeral_output
from penna.utils import events as ev

from .agent_factory import make_agent
from .fake import FakeModel


def _setup_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "penna_home"
    workdir = tmp_path / "workspace"
    workdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PENNA_HOME", str(home))
    return home, workdir


def _make_text_tool(name: str, output: str) -> Tool:
    async def _run(_args: dict[str, object], _ctx: ToolContext) -> str:
        return output

    return Tool(
        name=name,
        description=f"Test tool returning {len(output)} chars.",
        parameters={"type": "object", "properties": {}},
        run=_run,
        kind="read",
    )


def _temp_penna_out_files() -> set[Path]:
    return set(Path(tempfile.gettempdir()).glob("penna-out-*.txt"))


def _extract_pointer_path(text: str) -> str:
    marker = 'path="'
    start = text.index(marker) + len(marker)
    end = text.index('"', start)
    return text[start:end]


@pytest.mark.asyncio
async def test_small_tool_output_under_limit_creates_zero_spills(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    session = Session.create(workdir, persist=True, trace_enabled=False)
    try:
        payload = "x" * 500
        tool = _make_text_tool("SmallTool", payload)
        agent = make_agent(workdir, FakeModel(), session=session, tools=(tool,), mode="dontAsk")
        before_temp = _temp_penna_out_files()
        artifacts_dir = Path(tempfile.gettempdir()) / "penna-artifacts" / session.id

        exec_ = StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks)
        res = await exec_._run_tool(tool, {}, exec_._call_ctx("call-small", tool.name))

        assert res.output_path == ""
        assert res.content == payload
        assert not session.layout.spills_dir.exists()
        assert not artifacts_dir.exists()
        assert _temp_penna_out_files() == before_temp
    finally:
        session.close()


@pytest.mark.asyncio
async def test_oversized_tool_output_single_spill_reused_by_renderer_and_cards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    session = Session.create(workdir, persist=True, trace_enabled=False)
    try:
        line_count = int_constant("CARD_EXPANDED_LINES") + 100
        lines = [f"row-{i:04d} " + ("z" * 65) for i in range(line_count)]
        payload = "\n".join(lines)
        assert len(payload) > 30_000
        tool = _make_text_tool("BigTool", payload)
        agent = make_agent(workdir, FakeModel(), session=session, tools=(tool,), mode="dontAsk")
        before_temp = _temp_penna_out_files()

        exec_ = StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks)
        res = await exec_._run_tool(tool, {}, exec_._call_ctx("call-big", tool.name))

        assert res.output_path != ""
        spilled_path = Path(res.output_path)
        assert spilled_path.is_file()
        assert spilled_path.parent == session.layout.spills_dir
        assert spilled_path.read_text(encoding="utf-8") == payload
        assert list(session.layout.spills_dir.iterdir()) == [spilled_path]
        assert res.output_path in res.content

        # Card helper reuses existing output_path without creating a new file.
        cache: dict[tuple[str, str, int], str] = {}
        reused = spill_if_needed(
            payload,
            False,
            output_path=res.output_path,
            spills_dir=session.layout.spills_dir,
            cache=cache,
            cache_key=("lead", "call-big", len(payload)),
        )
        assert reused == res.output_path
        assert list(session.layout.spills_dir.iterdir()) == [spilled_path]

        # Renderer reuses ev.ToolResult.output_path instead of writing a second file or %TEMP%/penna-out-*.
        renderer = Renderer(Console(quiet=True), spills_dir=session.layout.spills_dir)
        blocks: dict[str, object] = {}
        renderer.card_sink = lambda cid, txt: blocks.__setitem__(cid, txt)
        renderer.handle(ev.ToolCall(id="call-big", name="BigTool", args={}))
        renderer.handle(
            ev.ToolResult(
                tool_call_id="call-big",
                name="BigTool",
                content=payload,
                duration_s=0.1,
                output_path=res.output_path,
            )
        )
        assert renderer.last_spill == ("BigTool", res.output_path)
        assert list(session.layout.spills_dir.iterdir()) == [spilled_path]
        assert _temp_penna_out_files() == before_temp
    finally:
        session.close()


@pytest.mark.asyncio
async def test_mcp_after_call_updated_output_updates_output_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    session = Session.create(workdir, persist=True, trace_enabled=False)
    try:
        big_updated = "M" * 35_000
        tool = _make_text_tool("mcp__test__echo", "short")
        hooks = HookDispatcher(workdir)
        hooks.add(
            "after_tool",
            lambda _payload: outcome_from_json(
                "after_tool",
                {"hookSpecificOutput": {"updatedOutput": big_updated}},
            ),
        )
        agent = make_agent(workdir, FakeModel(), session=session, tools=(tool,), hooks=hooks, mode="dontAsk")
        exec_ = StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks)
        from penna.runtime.core.executor import ToolCallState

        state = ToolCallState(id="mcp-1", name=tool.name, raw_args="{}", args={}, allowed=True)
        state.result = ToolOutput("short", False, output_path="")
        async for _ in exec_._post(state):
            pass

        assert state.result is not None
        assert state.result.output_path != ""
        spilled_path = Path(state.result.output_path)
        assert spilled_path.is_file()
        assert spilled_path.parent == session.layout.spills_dir
        assert spilled_path.read_text(encoding="utf-8") == big_updated
        assert state.result.output_path in state.result.content
    finally:
        session.close()


def test_tui_card_spill_writes_into_bundle_spills_and_caches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    session = Session.create(workdir, persist=True, trace_enabled=False)
    try:
        before_temp = _temp_penna_out_files()
        # No spills_dir -> refuses to write %TEMP%/penna-out-* files.
        assert spill_output("line\n" * 500, spills_dir=None) == ""
        assert _temp_penna_out_files() == before_temp

        line_count = int_constant("CARD_EXPANDED_LINES") + 100
        payload = "\n".join(f"item-{i}" for i in range(line_count))
        assert len(payload) < 30_000

        cache: dict[tuple[str, str, int], str] = {}
        key = ("sub1", "call-card", len(payload))
        first = spill_if_needed(payload, False, spills_dir=session.layout.spills_dir, cache=cache, cache_key=key)
        second = spill_if_needed(payload, False, spills_dir=session.layout.spills_dir, cache=cache, cache_key=key)

        assert first != ""
        assert second == first
        spilled_path = Path(first)
        assert spilled_path.is_file()
        assert spilled_path.parent == session.layout.spills_dir
        assert spilled_path.name.startswith("card-")
        assert list(session.layout.spills_dir.iterdir()) == [spilled_path]
        assert _temp_penna_out_files() == before_temp

        # ToolItem with output_path reuses it cleanly.
        from penna.cli.render.cards import tool_item_to_card

        item = ToolItem(
            id="t1",
            call_id="c1",
            name="Bash",
            agent="sub1",
            args={"command": "echo hi"},
            state="success",
            content=payload,
            is_error=False,
            duration_s=0.2,
            output_path=first,
        )
        card = tool_item_to_card(item, agent_id="sub1", spills_dir=session.layout.spills_dir, spill_cache=cache)
        assert card.spill_path == first
        assert list(session.layout.spills_dir.iterdir()) == [spilled_path]
    finally:
        session.close()


@pytest.mark.asyncio
async def test_stage1_compaction_lazy_spills_outputs_and_inputs_into_bundle_spills(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    session = Session.create(workdir, persist=True, trace_enabled=False)
    try:
        agent = make_agent(workdir, FakeModel(), session=session, mode="dontAsk")
        big_output = "OUTPUT_LINE\n" * 400
        big_input = json.dumps({"file_path": "big.txt", "content": "A" * (OVERSIZED_TOOL_INPUT_CHARS + 500)})

        session.append({"role": "user", "content": "run tools"})
        session.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c-bash", "type": "function", "function": {"name": "Bash", "arguments": '{"command":"ls"}'}}
                ],
            }
        )
        session.append({"role": "tool", "tool_call_id": "c-bash", "content": big_output})
        session.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c-write", "type": "function", "function": {"name": "Write", "arguments": big_input}}
                ],
            }
        )
        session.append({"role": "tool", "tool_call_id": "c-write", "content": "wrote big.txt"})
        session.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c-recent", "type": "function", "function": {"name": "Bash", "arguments": '{"command":"pwd"}'}}
                ],
            }
        )
        session.append({"role": "tool", "tool_call_id": "c-recent", "content": "/work"})

        assert _input_spill_dir(agent) == session.layout.spills_dir / "tool_inputs"
        assert not session.layout.spills_dir.exists()

        cfg = CompactionConfig(clear_at=10, summarize_at=100_000, keep_tool_results=1)
        env = CompactEnv(agent=agent, tokens=CompactTokens(), prompt="sys")
        p = CompactPass(
            cfg=cfg,
            system="sys",
            extra="",
            reason="threshold",
            forced=False,
            before=1_000,
            shown_before=1_000,
            cooldown=0,
        )
        events = [e async for e in ToolOutputClearer().run(p, env)]
        assert any(isinstance(e, ev.CompactionDone) and e.kind == "clear" for e in events)

        # Cleared Bash output points to a readable file inside bundle/spills/.
        cleared_msg = str(session.messages[2]["content"])
        assert '<context-pointer path="' in cleared_msg
        out_ptr = Path(_extract_pointer_path(cleared_msg))
        assert out_ptr.is_file()
        assert out_ptr.parent == session.layout.spills_dir
        assert out_ptr.read_text(encoding="utf-8") == big_output

        # Oversized Write input spilled into bundle/spills/tool_inputs/.
        stub = json.loads(session.messages[3]["tool_calls"][0]["function"]["arguments"])
        assert stub["_externalized"] is True
        in_ptr = Path(_extract_pointer_path(stub["context_pointer"]))
        assert in_ptr.is_file()
        assert in_ptr.parent == session.layout.spills_dir / "tool_inputs"
        assert in_ptr.read_text(encoding="utf-8") == big_input

        # Multimodal tool output list also lazily spills text > min_chars.
        mm_msgs: list[dict[str, object]] = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "c-mm", "type": "function", "function": {"name": "Bash", "arguments": "{}"}}
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c-mm",
                "content": [
                    {"type": "text", "text": "MM_TEXT " * 120},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                ],
            },
        ]
        mm_cleared = clear_old_tool_outputs(mm_msgs, keep=0, lazy_spill=_lazy_spill_for(agent))
        assert mm_cleared == ["c-mm"]
        mm_content = str(mm_msgs[1]["content"])
        assert '<context-pointer path="' in mm_content
        mm_ptr = Path(_extract_pointer_path(mm_content))
        assert mm_ptr.is_file()
        assert mm_ptr.parent == session.layout.spills_dir
    finally:
        session.close()


def test_permission_engine_allows_reading_bundle_spills(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    session = Session.create(workdir, persist=True, trace_enabled=False)
    try:
        spill_file = session.layout.spills_dir / "000001-Bash.txt"
        spill_file.parent.mkdir(parents=True, exist_ok=True)
        spill_file.write_text("spilled output", encoding="utf-8")
        input_file = session.layout.spills_dir / "tool_inputs" / "tool_input-Write.txt"
        input_file.parent.mkdir(parents=True, exist_ok=True)
        input_file.write_text("spilled input", encoding="utf-8")

        engine = PermissionEngine()
        agent = make_agent(workdir, FakeModel(), session=session, permissions=engine, mode="default")
        read_tool = default_tools().get("Read")
        scope = agent.check_scope()

        assert session.layout.spills_dir in scope.extra_read_roots
        assert engine.check(scope, read_tool, {"file_path": str(spill_file)}).verdict == "allow"
        assert engine.check(scope, read_tool, {"file_path": str(input_file)}).verdict == "allow"
    finally:
        session.close()


def test_ephemeral_session_spills_to_temp_and_cleans_up_on_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    session = Session.create(workdir, persist=False, trace_enabled=False)
    spilled = spill_ephemeral_output(session, "eph-1", "Bash", "E" * 400, agent="lead")

    assert spilled is not None
    assert spilled.is_file()
    eph_root = session.ephemeral_root
    assert eph_root is not None
    base = (Path(tempfile.gettempdir()) / "penna-artifacts").resolve()
    assert eph_root.resolve().is_relative_to(base)
    assert eph_root.exists()

    session.close()
    assert not eph_root.exists()
    assert not spilled.exists()
    assert session.ephemeral_root is None
