"""Focused tests for layered timeout relaxation across defaults, memory consolidation, and compaction."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest

import penna.context.memory.wal as wal_mod
import penna.runtime.core.compaction as compaction_mod
from penna.config.defaults import (
    CONSTANTS,
    constant_overrides,
    float_constant,
    set_constant_overrides,
    without_overrides,
)
from penna.context.compact import CompactionConfig
from penna.context.memory.extract import consolidate_project_store
from penna.context.memory.wal import resolve_memory_timeout_s
from penna.context.memory.store import FileMemoryStore, write_memory_checked
from penna.context.precompute import SidecarState
from penna.context.session import Session
from penna.model.dialect import WindowFact
from penna.runtime.core.compaction import (
    Tokens,
    _effective_summary_timeout_s,
    compact_context,
)
from penna.utils import events as ev

from .agent_factory import make_agent


class _SlowModel:
    """Fake streaming model simulating slow remote/local inference with configurable timeout_s."""

    name = "slow-model"

    def __init__(
        self,
        reply: str,
        *,
        delay_s: float = 0.0,
        timeout_s: float | None = None,
        window_tokens: int = 64_000,
    ) -> None:
        self.reply = reply
        self.delay_s = delay_s
        self.timeout_s = timeout_s
        self.calls = 0
        self.window = (
            WindowFact(tokens=window_tokens, source="setting", engine_tokens=None, setting_tokens=window_tokens)
            if window_tokens > 0
            else None
        )

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> AsyncIterator[ev.Event]:
        self.calls += 1
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        yield ev.TextDelta(text=self.reply)
        yield ev.StreamDone(finish_reason="stop")


def _make_project_store(root: Path) -> FileMemoryStore:
    root.mkdir(parents=True, exist_ok=True)
    store = FileMemoryStore(root=root, scope="project", source="default")
    for idx in range(2):
        body = (
            f"---\nname: Topic {idx}\ndescription: Desc {idx}\ntype: project\n---\n\n"
            f"Project note {idx}.\n"
        )
        write_memory_checked(store, f"topic_{idx}.md", body)
    return store


def _conversation_messages() -> list[dict[str, object]]:
    return [
        {"role": "user", "content": "Refactor module " + ("details " * 600)},
        {"role": "assistant", "content": "First pass done " + ("output " * 600)},
        {"role": "user", "content": "Keep going."},
    ]


def test_timeout_defaults_and_override_bounds() -> None:
    saved = constant_overrides()
    try:
        with without_overrides():
            assert float_constant("MEMORY_EXTRACTION_TIMEOUT_S") == 120.0
            assert float_constant("PRE_COMPACT_EXTRACTION_TIMEOUT_S") == 15.0
            assert float_constant("COMPACT_SUMMARY_TIMEOUT_S") == 120.0

        mem_spec = CONSTANTS["MEMORY_EXTRACTION_TIMEOUT_S"]
        assert (mem_spec.default, mem_spec.minimum, mem_spec.maximum, mem_spec.group, mem_spec.restart_bound) == (
            120.0, 1.0, 600.0, "memory", False,
        )
        pre_spec = CONSTANTS["PRE_COMPACT_EXTRACTION_TIMEOUT_S"]
        assert (pre_spec.default, pre_spec.minimum, pre_spec.maximum, pre_spec.group, pre_spec.restart_bound) == (
            15.0, 1.0, 120.0, "memory", False,
        )
        sum_spec = CONSTANTS["COMPACT_SUMMARY_TIMEOUT_S"]
        assert (sum_spec.default, sum_spec.minimum, sum_spec.maximum, sum_spec.group, sum_spec.restart_bound) == (
            120.0, 5.0, 600.0, "compaction", False,
        )

        set_constant_overrides({
            "MEMORY_EXTRACTION_TIMEOUT_S": 240.0,
            "PRE_COMPACT_EXTRACTION_TIMEOUT_S": 30.0,
            "COMPACT_SUMMARY_TIMEOUT_S": 180.0,
        })
        assert float_constant("MEMORY_EXTRACTION_TIMEOUT_S") == 240.0
        assert float_constant("PRE_COMPACT_EXTRACTION_TIMEOUT_S") == 30.0
        assert float_constant("COMPACT_SUMMARY_TIMEOUT_S") == 180.0

        for name, bad_value in (
            ("MEMORY_EXTRACTION_TIMEOUT_S", 0.5),
            ("MEMORY_EXTRACTION_TIMEOUT_S", 601.0),
            ("PRE_COMPACT_EXTRACTION_TIMEOUT_S", 0.5),
            ("PRE_COMPACT_EXTRACTION_TIMEOUT_S", 121.0),
            ("COMPACT_SUMMARY_TIMEOUT_S", 4.9),
            ("COMPACT_SUMMARY_TIMEOUT_S", 601.0),
            ("COMPACT_SUMMARY_TIMEOUT_S", True),
            ("COMPACT_SUMMARY_TIMEOUT_S", float("nan")),
        ):
            with pytest.raises(ValueError):
                set_constant_overrides({name: bad_value})
    finally:
        set_constant_overrides(saved)


def test_timeout_helpers_honor_overrides_and_larger_node_timeout() -> None:
    saved = constant_overrides()
    try:
        set_constant_overrides({
            "MEMORY_EXTRACTION_TIMEOUT_S": 150.0,
            "COMPACT_SUMMARY_TIMEOUT_S": 180.0,
        })
        assert resolve_memory_timeout_s(_SlowModel("", timeout_s=None)) == 150.0
        assert resolve_memory_timeout_s(_SlowModel("", timeout_s=60.0)) == 150.0
        assert resolve_memory_timeout_s(_SlowModel("", timeout_s=240.0)) == 240.0
        assert resolve_memory_timeout_s(_SlowModel("", timeout_s=240.0), explicit_timeout_s=12.0) == 12.0

        class _BoolTimeout:
            timeout_s = True

        assert resolve_memory_timeout_s(_BoolTimeout()) == 150.0
        assert _effective_summary_timeout_s(_BoolTimeout()) == 180.0
        assert _effective_summary_timeout_s(_SlowModel("", timeout_s=None)) == 180.0
        assert _effective_summary_timeout_s(_SlowModel("", timeout_s=60.0)) == 180.0
        assert _effective_summary_timeout_s(_SlowModel("", timeout_s=240.0)) == 240.0
    finally:
        set_constant_overrides(saved)


def test_consolidate_project_store_honors_memory_constant_and_larger_model_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_project_store(tmp_path / "mem")
    monkeypatch.setattr(wal_mod, "float_constant", lambda name: 0.05 if name == "MEMORY_EXTRACTION_TIMEOUT_S" else 1.0)
    empty_json = json.dumps({"updates": [], "deletes": []})

    # Without a larger model.timeout_s, MEMORY_EXTRACTION_TIMEOUT_S (0.05s here) times out cleanly.
    slow_default = _SlowModel(empty_json, delay_s=0.25, timeout_s=None)
    res_timeout = asyncio.run(consolidate_project_store(store, model=slow_default))
    assert res_timeout.skipped_reason == "model_error"

    # With model.timeout_s=240.0 > 0.05s, consolidation waits past 0.05s and succeeds.
    slow_node = _SlowModel(empty_json, delay_s=0.15, timeout_s=240.0)
    res_ok = asyncio.run(consolidate_project_store(store, model=slow_node))
    assert res_ok.skipped_reason == ""


def test_pre_compact_extraction_honors_constant_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run_case(timeout_s: float, sleep_s: float) -> tuple[bool, list[ev.Event]]:
        monkeypatch.setattr(
            compaction_mod,
            "float_constant",
            lambda name: timeout_s if name == "PRE_COMPACT_EXTRACTION_TIMEOUT_S" else float_constant(name),
        )
        model = _SlowModel("Concise summary.", window_tokens=64_000)
        cfg = CompactionConfig.for_window(64_000, strategy="sync")
        agent = make_agent(tmp_path / f"case-{timeout_s}", model, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent.config = replace(agent.config, memory_extraction=True, memory_read_only=False)
        agent.scope.session.messages = _conversation_messages()
        finished = False

        async def _fake_extraction(boundary: str) -> None:
            nonlocal finished
            assert boundary == "pre_compact"
            await asyncio.sleep(sleep_s)
            finished = True

        monkeypatch.setattr(agent, "run_memory_extraction", _fake_extraction)
        events = [e async for e in compact_context(agent, Tokens(), "Keep going.", force_reason="manual")]
        return finished, events

    # Short override cancels pre_compact extraction without breaking compaction.
    finished_short, events_short = asyncio.run(_run_case(0.05, 0.25))
    assert finished_short is False
    assert any(isinstance(e, ev.CompactionDone) and e.kind == "summary" for e in events_short)

    # Larger override allows pre_compact extraction to complete before compaction finishes.
    finished_long, events_long = asyncio.run(_run_case(0.5, 0.12))
    assert finished_long is True
    assert any(isinstance(e, ev.CompactionDone) and e.kind == "summary" for e in events_long)


def test_sidecar_summarizer_honors_summary_timeout_and_marks_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        compaction_mod,
        "float_constant",
        lambda name: 0.05 if name == "COMPACT_SUMMARY_TIMEOUT_S" else float_constant(name),
    )

    async def _run() -> None:
        window = 64_000
        cfg = CompactionConfig.for_window(window, strategy="precompute")

        # 1. Timeout triggers SidecarState.FAILED and emits SidecarFailed without crashing.
        slow_timeout = _SlowModel("Should time out", delay_s=0.25, timeout_s=None, window_tokens=window)
        agent1 = make_agent(tmp_path / "sc1", slow_timeout, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent1.services.model_pool = None
        agent1.scope.session.messages = _conversation_messages()
        start_events = await compaction_mod._start_sidecar(agent1, cfg, agent1.system_prompt(), cfg.precompute_at)
        assert any(isinstance(e, ev.SidecarStarted) for e in start_events)
        assert agent1.sidecar is not None and agent1.sidecar.task is not None
        await asyncio.wait_for(agent1.sidecar.task, timeout=2.0)
        assert agent1.sidecar.state is SidecarState.FAILED
        assert "TimeoutError" in agent1.sidecar.error
        assert "0.05s" in agent1.sidecar.error
        news = compaction_mod._sidecar_news(agent1)
        assert len(news) == 1 and isinstance(news[0], ev.SidecarFailed)

        # 2. Larger model.timeout_s lets the sidecar complete past COMPACT_SUMMARY_TIMEOUT_S.
        reply = (
            "## 1. Primary Request and Intent\nRefactor\n\n"
            "## 6. All user messages\n<all-user-messages>\n<user-message>\nRefactor\n</user-message>\n</all-user-messages>"
        )
        slow_ok = _SlowModel(reply, delay_s=0.15, timeout_s=240.0, window_tokens=window)
        agent2 = make_agent(tmp_path / "sc2", slow_ok, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent2.services.model_pool = None
        agent2.scope.session.messages = _conversation_messages()
        await compaction_mod._start_sidecar(agent2, cfg, agent2.system_prompt(), cfg.precompute_at)
        assert agent2.sidecar is not None and agent2.sidecar.task is not None
        await asyncio.wait_for(agent2.sidecar.task, timeout=2.0)
        assert agent2.sidecar.state is SidecarState.READY

    asyncio.run(_run())


def test_llm_summarizer_honors_summary_timeout_and_degrades_gracefully(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        compaction_mod,
        "float_constant",
        lambda name: 0.05 if name == "COMPACT_SUMMARY_TIMEOUT_S" else float_constant(name),
    )

    async def _run() -> None:
        window = 64_000
        cfg = CompactionConfig.for_window(window, strategy="sync")

        # 1. Manual compaction timeout keeps conversation unchanged and reports timeout detail.
        model_timeout = _SlowModel("Never arrives", delay_s=0.25, timeout_s=None, window_tokens=window)
        agent1 = make_agent(tmp_path / "llm1", model_timeout, compaction=cfg, session=Session.create(tmp_path, persist=False))
        orig = _conversation_messages()
        agent1.scope.session.messages = list(orig)
        events1 = [e async for e in compact_context(agent1, Tokens(), "Keep going.", force_reason="manual")]
        done1 = [e for e in events1 if isinstance(e, ev.CompactionDone)]
        assert len(done1) == 1
        assert done1[0].tokens_after == done1[0].tokens_before
        assert "摘要逾時（0.05s）" in done1[0].detail
        assert agent1.scope.session.messages == orig

        # 2. Larger model.timeout_s lets LLMSummarizer finish past COMPACT_SUMMARY_TIMEOUT_S.
        model_ok = _SlowModel("Concise summary.", delay_s=0.15, timeout_s=240.0, window_tokens=window)
        agent2 = make_agent(tmp_path / "llm2", model_ok, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent2.scope.session.messages = _conversation_messages()
        events2 = [e async for e in compact_context(agent2, Tokens(), "Keep going.", force_reason="manual")]
        done2 = [e for e in events2 if isinstance(e, ev.CompactionDone)]
        assert len(done2) == 1
        assert done2[0].tokens_after < done2[0].tokens_before

        # 3. Overflow compaction timeout degrades gracefully without crashing.
        model_ovf = _SlowModel("Never arrives", delay_s=0.25, timeout_s=None, window_tokens=window)
        agent3 = make_agent(tmp_path / "llm3", model_ovf, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent3.scope.session.messages = _conversation_messages()
        events3 = [e async for e in compact_context(agent3, Tokens(), "Keep going.", force_reason="overflow")]
        done3 = [e for e in events3 if isinstance(e, ev.CompactionDone)]
        assert len(done3) == 1
        assert "摘要逾時（0.05s）" in done3[0].detail

    asyncio.run(_run())
