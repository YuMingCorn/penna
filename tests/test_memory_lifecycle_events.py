"""Tests for memory lifecycle events, consolidation activity wiring, runtime emission, and trace parity."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from penna.cli.interactive import prepare_startup_memory
from penna.context.config import Config
from penna.context.memory.extract import (
    ConsolidationResult,
    MemoryExtractor,
    consolidate_project_store,
    maybe_consolidate_project_store,
)
from penna.context.memory.store import (
    ConsolidationState,
    FileMemoryStore,
    save_consolidation_state,
    write_memory_checked,
)
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime.agent import Agent
from penna.runtime.core.loop import TurnRunner, query
from penna.runtime.subagent.registry import AgentRegistry
from penna.utils import events as ev
from penna.web.manager import SessionManager
from penna.web.server import create_app


def _make_store(root: Path) -> FileMemoryStore:
    root.mkdir(parents=True, exist_ok=True)
    return FileMemoryStore(root=root, scope="project", source="default")


def _write_topic(store: FileMemoryStore, filename: str, body: str, *, name: str = "Topic", desc: str = "Summary") -> Path:
    content = f"---\nname: {name}\ndescription: {desc}\ntype: project\n---\n\n{body}\n"
    write_memory_checked(store, filename, content)
    return store.root / filename


class _FakeModel:
    """Minimal fake streaming model for memory extraction, consolidation, and lead turns."""

    def __init__(
        self,
        replies: str | Sequence[str],
        *,
        name: str = "fake-memory-model",
        gate: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
        fail: bool = False,
    ) -> None:
        self.name = name
        self._replies = [replies] if isinstance(replies, str) else list(replies)
        self._idx = 0
        self.gate = gate
        self.started = started
        self.fail = fail
        self.calls: list[tuple[list[dict[str, object]], list[object]]] = []

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[object],
    ) -> AsyncIterator[ev.Event]:
        self.calls.append((messages, list(tools)))
        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise RuntimeError("model boom")
        reply = self._replies[min(self._idx, len(self._replies) - 1)]
        self._idx += 1
        yield ev.TextDelta(text=reply)
        yield ev.StreamDone(finish_reason="stop")


@dataclass
class _FakeReservation:
    endpoint: object = None
    held: int = 0
    released: int = 0

    @asynccontextmanager
    async def hold(self, *, shared_with_lead: bool = False, background: bool = False) -> AsyncIterator[None]:
        _ = (shared_with_lead, background)
        self.held += 1
        yield

    def release(self) -> None:
        self.released += 1


@dataclass
class _FakeDecision:
    model: _FakeModel
    reservation: _FakeReservation
    node_name: str = "aux-node"
    overflowed: bool = False


class _FakePool:
    def __init__(self, model: _FakeModel) -> None:
        self.is_configured = True
        self._model = model
        self.reservations: list[_FakeReservation] = []

    async def dispatch_auxiliary(
        self,
        role: str,
        *,
        deferrable: bool = False,
        min_context_tokens: int = 0,
        background: bool = False,
    ) -> _FakeDecision:
        _ = (role, deferrable, min_context_tokens, background)
        res = _FakeReservation()
        self.reservations.append(res)
        return _FakeDecision(model=self._model, reservation=res)

    def preview_auxiliary(
        self,
        role: str,
        *,
        deferrable: bool = False,
        min_context_tokens: int = 0,
        background: bool = False,
    ) -> _FakeDecision:
        _ = (role, deferrable, min_context_tokens, background)
        return _FakeDecision(model=self._model, reservation=_FakeReservation())


# ── 1. Typed Event Definitions ────────────────────────────────────────────────


def test_memory_lifecycle_event_dataclasses() -> None:
    ext = ev.MemoryExtracted(
        created=("new_topic.md",),
        updated=("existing.md",),
        deleted=(),
        boundary="turn_batch",
        skipped_reason=None,
        model="local-qwen",
    )
    assert isinstance(ext, ev.Event)
    assert ext.type == "memory_extracted"
    assert ext.is_delta is False
    assert ext.agent == "lead"
    assert not hasattr(ext, "__dict__")
    ext_dict = ext.to_dict()
    assert ext_dict == {
        "type": "memory_extracted",
        "agent": "lead",
        "created": ("new_topic.md",),
        "updated": ("existing.md",),
        "deleted": (),
        "boundary": "turn_batch",
        "skipped_reason": None,
        "model": "local-qwen",
    }
    assert json.loads(json.dumps(ext_dict))["created"] == ["new_topic.md"]

    ext_default = ev.MemoryExtracted()
    assert ext_default.created == ()
    assert ext_default.updated == ()
    assert ext_default.deleted == ()
    assert ext_default.boundary == ""
    assert ext_default.skipped_reason is None
    assert ext_default.model == ""
    assert ext_default.agent == "lead"

    cons = ev.MemoryConsolidated(
        updated=("merged.md",),
        deleted=("stale.md",),
        trigger="manual",
        model="local-qwen",
    )
    assert isinstance(cons, ev.Event)
    assert cons.type == "memory_consolidated"
    assert cons.is_delta is False
    assert cons.agent == "lead"
    assert not hasattr(cons, "__dict__")
    cons_dict = cons.to_dict()
    assert cons_dict == {
        "type": "memory_consolidated",
        "agent": "lead",
        "updated": ("merged.md",),
        "deleted": ("stale.md",),
        "trigger": "manual",
        "model": "local-qwen",
    }
    assert ev.MemoryConsolidated().trigger == "auto"


# ── 2. Consolidation Activity Registry & Event Emission ───────────────────────


@pytest.mark.asyncio
async def test_consolidate_registers_transient_memory_activity_and_emits_on_mutation(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")
    _write_topic(store, "alpha.md", "Keep this fact.", name="Alpha")
    _write_topic(store, "dup.md", "Duplicate of alpha.", name="Dup")

    reply = json.dumps({
        "updates": [{
            "filename": "alpha.md",
            "name": "Alpha Consolidated",
            "description": "Merged alpha and dup",
            "type": "project",
            "body": "Keep this consolidated fact.",
        }],
        "deletes": ["dup.md"],
    })
    started = asyncio.Event()
    gate = asyncio.Event()
    model = _FakeModel(reply, name="consolidator-v1", gate=gate, started=started)
    registry = AgentRegistry()
    emitted: list[ev.MemoryConsolidated] = []

    task = asyncio.create_task(
        consolidate_project_store(
            store,
            model=model,
            activity_registry=registry,
            trigger="manual",
            on_consolidated=emitted.append,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)

    # While running: transient kind="memory" activity (long_lived=False -> never Live Task Dock).
    live_rows = registry.snapshot(pause_eviction=True)
    assert len(live_rows) == 1
    row = live_rows[0]
    assert row.kind == "memory"
    assert row.long_lived is False
    assert row.status == "running"
    assert row.model == "consolidator-v1"
    assert row.stoppable is True

    gate.set()
    res = await task
    assert res.updated == ("alpha.md",)
    assert res.deleted == ("dup.md",)
    assert res.model == "consolidator-v1"

    done_rows = registry.snapshot(pause_eviction=True)
    assert len(done_rows) == 1
    assert done_rows[0].status == "done"
    assert "更新 1 則" in done_rows[0].activity
    assert "刪除 1 則" in done_rows[0].activity

    assert len(emitted) == 1
    assert emitted[0] == ev.MemoryConsolidated(
        updated=("alpha.md",),
        deleted=("dup.md",),
        trigger="manual",
        model="consolidator-v1",
    )


@pytest.mark.asyncio
async def test_consolidate_noop_and_precheck_skips_stay_silent(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")
    _write_topic(store, "only.md", "Single topic.")
    registry = AgentRegistry()
    emitted: list[ev.MemoryConsolidated] = []

    # Pre-check skip: too_few_topics -> no activity registered, no event emitted.
    res_few = await consolidate_project_store(
        store,
        model=_FakeModel('{"updates": [], "deletes": []}'),
        activity_registry=registry,
        on_consolidated=emitted.append,
    )
    assert res_few.skipped_reason == "too_few_topics"
    assert registry.snapshot(pause_eviction=True) == []
    assert emitted == []

    # Add second topic, then run executed no-op -> activity finalized done ("無需整合"), NO event emitted.
    _write_topic(store, "second.md", "Second topic.")
    res_noop = await consolidate_project_store(
        store,
        model=_FakeModel('{"updates": [], "deletes": []}'),
        activity_registry=registry,
        on_consolidated=emitted.append,
    )
    assert res_noop.updated == ()
    assert res_noop.deleted == ()
    assert res_noop.skipped_reason == ""
    rows = registry.snapshot(pause_eviction=True)
    assert len(rows) == 1
    assert rows[0].kind == "memory"
    assert rows[0].status == "done"
    assert rows[0].activity == "無需整合"
    assert emitted == []


@pytest.mark.asyncio
async def test_consolidate_inline_cancel_and_task_cancel_finalize_stopped(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")
    _write_topic(store, "a.md", "Fact A")
    _write_topic(store, "b.md", "Fact B")

    # 1. Inline cancel via registry.cancel_activity(act_id) -> returns skipped_reason="cancelled".
    started = asyncio.Event()
    gate = asyncio.Event()
    registry = AgentRegistry()
    emitted: list[ev.MemoryConsolidated] = []
    task = asyncio.create_task(
        consolidate_project_store(
            store,
            model=_FakeModel('{"updates": [], "deletes": []}', gate=gate, started=started),
            activity_registry=registry,
            on_consolidated=emitted.append,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)
    act_id = registry.snapshot(pause_eviction=True)[0].id
    assert registry.cancel_activity(act_id) is True
    res = await task
    assert res.skipped_reason == "cancelled"
    assert registry.snapshot(pause_eviction=True)[0].status == "stopped"
    assert emitted == []

    # 2. External task cancellation -> finalizes stopped and re-raises CancelledError.
    started2 = asyncio.Event()
    gate2 = asyncio.Event()
    registry2 = AgentRegistry()
    task2 = asyncio.create_task(
        consolidate_project_store(
            store,
            model=_FakeModel('{"updates": [], "deletes": []}', gate=gate2, started=started2),
            activity_registry=registry2,
            on_consolidated=emitted.append,
        )
    )
    await asyncio.wait_for(started2.wait(), timeout=2.0)
    task2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task2
    rows2 = registry2.snapshot(pause_eviction=True)
    assert len(rows2) == 1
    assert rows2[0].status == "stopped"
    assert emitted == []


@pytest.mark.asyncio
async def test_consolidate_error_paths_finalize_failed_and_stay_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path / "mem")
    _write_topic(store, "a.md", "Fact A")
    _write_topic(store, "b.md", "Fact B")
    emitted: list[ev.MemoryConsolidated] = []

    # 1. Model stream error -> failed.
    reg_err = AgentRegistry()
    res_err = await consolidate_project_store(
        store,
        model=_FakeModel("", fail=True),
        activity_registry=reg_err,
        on_consolidated=emitted.append,
    )
    assert res_err.skipped_reason == "model_error"
    assert reg_err.snapshot(pause_eviction=True)[0].status == "failed"

    # 2. Invalid JSON response -> failed.
    reg_bad = AgentRegistry()
    res_bad = await consolidate_project_store(
        store,
        model=_FakeModel("not json at all"),
        activity_registry=reg_bad,
        on_consolidated=emitted.append,
    )
    assert res_bad.skipped_reason == "invalid_response"
    assert reg_bad.snapshot(pause_eviction=True)[0].status == "failed"

    # 3. Unexpected exception during apply -> finalized failed, re-raised, never leaked as running.
    reg_apply = AgentRegistry()

    def _boom(*_args: object, **_kwargs: object) -> ConsolidationResult:
        raise OSError("disk full")

    monkeypatch.setattr("penna.context.memory.consolidation.apply_consolidation_ops", _boom)
    with pytest.raises(OSError, match="disk full"):
        await consolidate_project_store(
            store,
            model=_FakeModel('{"updates": [], "deletes": []}'),
            activity_registry=reg_apply,
            on_consolidated=emitted.append,
        )
    rows_apply = reg_apply.snapshot(pause_eviction=True)
    assert len(rows_apply) == 1
    assert rows_apply[0].status == "failed"
    assert "OSError" in rows_apply[0].activity
    assert emitted == []


@pytest.mark.asyncio
async def test_maybe_consolidate_wires_activity_and_auto_trigger(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")
    _write_topic(store, "a.md", "Fact A")
    _write_topic(store, "b.md", "Fact B")
    registry = AgentRegistry()
    emitted: list[ev.MemoryConsolidated] = []

    # Below threshold -> silent, no activity registered.
    save_consolidation_state(store, ConsolidationState(last_consolidated_at=0.0, sessions_since_last=1))
    res_skip = await maybe_consolidate_project_store(
        store,
        _FakePool(_FakeModel('{"updates": [], "deletes": []}')),
        now=1_000_000.0,
        activity_registry=registry,
        on_consolidated=emitted.append,
    )
    assert res_skip.skipped_reason == "below_threshold"
    assert registry.snapshot(pause_eviction=True) == []
    assert emitted == []

    # Threshold met -> registers kind="memory" and emits trigger="auto".
    save_consolidation_state(store, ConsolidationState(last_consolidated_at=0.0, sessions_since_last=6))
    reply = json.dumps({"updates": [], "deletes": ["b.md"]})
    res_auto = await maybe_consolidate_project_store(
        store,
        _FakePool(_FakeModel(reply, name="auto-model")),
        now=1_000_000.0,
        activity_registry=registry,
        on_consolidated=emitted.append,
    )
    assert res_auto.deleted == ("b.md",)
    rows = registry.snapshot(pause_eviction=True)
    assert len(rows) == 1
    assert rows[0].kind == "memory"
    assert rows[0].status == "done"
    assert emitted == [
        ev.MemoryConsolidated(updated=(), deleted=("b.md",), trigger="auto", model="auto-model")
    ]


# ── 3. MemoryExtractor Event Emission & Silence ───────────────────────────────


@pytest.mark.asyncio
async def test_memory_extractor_emits_created_and_updated_and_stays_silent_on_noop(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")
    _write_topic(store, "existing.md", "Initial fact.", name="Existing")

    extract_reply = json.dumps({
        "memories": [
            {
                "scope": "project",
                "filename": "brand_new.md",
                "name": "Brand New",
                "description": "Created topic",
                "type": "project",
                "body": "Durable new project fact.",
            },
            {
                "scope": "project",
                "filename": "existing.md",
                "name": "Existing",
                "description": "Updated topic",
                "type": "project",
                "body": "Updated existing project fact.",
            },
        ]
    })
    merge_reply = json.dumps({
        "name": "Existing",
        "description": "Merged description",
        "type": "project",
        "body": "Initial fact.\n\nUpdated existing project fact.",
    })
    extractor = MemoryExtractor(turn_batch_turns=1)
    messages: list[dict[str, object]] = [
        {"role": "user", "content": "Remember that deploy requires Python 3.12."},
        {"role": "assistant", "content": "Noted."},
    ]
    res = await extractor.extract(
        messages=messages,
        stores=[store],
        pool=None,
        boundary="turn_batch",
        model_override=_FakeModel([extract_reply, merge_reply], name="extract-model"),
    )
    assert res.created_project == ("brand_new.md",)
    assert res.updated_project == ("existing.md",)
    assert res.model == "extract-model"

    events = extractor.take_events()
    assert events == [
        ev.MemoryExtracted(
            created=("brand_new.md",),
            updated=("existing.md",),
            deleted=(),
            boundary="turn_batch",
            skipped_reason=None,
            model="extract-model",
        )
    ]
    assert extractor.take_events() == []

    # Next pass with empty memories -> silent (no event).
    messages.extend([
        {"role": "user", "content": "Just saying hi."},
        {"role": "assistant", "content": "Hello!"},
    ])
    res_empty = await extractor.extract(
        messages=messages,
        stores=[store],
        pool=None,
        boundary="turn_batch",
        model_override=_FakeModel('{"memories": []}', name="extract-model"),
    )
    assert res_empty.written_project == ()
    assert extractor.take_events() == []

    # Next pass with model error -> silent (no event).
    messages.extend([
        {"role": "user", "content": "Another turn."},
        {"role": "assistant", "content": "Sure."},
    ])
    res_err = await extractor.extract(
        messages=messages,
        stores=[store],
        pool=None,
        boundary="turn_batch",
        model_override=_FakeModel("", fail=True),
    )
    assert res_err.skipped_reason == "model_error"
    assert extractor.take_events() == []


@pytest.mark.asyncio
async def test_memory_extractor_schedule_propagates_consolidation_context(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")
    _write_topic(store, "seed.md", "Seed topic.")
    save_consolidation_state(store, ConsolidationState(last_consolidated_at=0.0, sessions_since_last=6))

    registry = AgentRegistry()
    extractor = MemoryExtractor(turn_batch_turns=1, activity_registry=registry)
    extract_reply = json.dumps({
        "memories": [{
            "scope": "project",
            "filename": "second.md",
            "name": "Second",
            "description": "Second topic",
            "type": "project",
            "body": "Another fact.",
        }]
    })
    consolidate_reply = json.dumps({"updates": [], "deletes": ["seed.md"]})
    consolidate_tasks: list[asyncio.Task[ConsolidationResult]] = []

    def _on_written(_res: object) -> None:
        # Mirrors Agent._schedule_post_extraction_consolidation: does NOT pass activity_registry directly.
        consolidate_tasks.append(
            asyncio.create_task(
                maybe_consolidate_project_store(
                    store,
                    _FakePool(_FakeModel(consolidate_reply, name="auto-cons-model")),
                    now=1_000_000.0,
                )
            )
        )

    bg_task = extractor.schedule(
        messages=[
            {"role": "user", "content": "Note this durable fact."},
            {"role": "assistant", "content": "Recorded."},
        ],
        stores=[store],
        pool=None,
        boundary="turn_batch",
        model_override=_FakeModel(extract_reply, name="bg-extract-model"),
        on_written=_on_written,
    )
    assert bg_task is not None
    await bg_task
    assert len(consolidate_tasks) == 1
    await consolidate_tasks[0]

    queued = extractor.take_events()
    assert queued == [
        ev.MemoryExtracted(
            created=("second.md",),
            updated=(),
            deleted=(),
            boundary="turn_batch",
            skipped_reason=None,
            model="bg-extract-model",
        ),
        ev.MemoryConsolidated(
            updated=(),
            deleted=("seed.md",),
            trigger="auto",
            model="auto-cons-model",
        ),
    ]
    rows = registry.snapshot(pause_eviction=True)
    assert len(rows) == 2
    assert all(r.kind == "memory" and r.status == "done" for r in rows)


# ── 4. Runtime Loop Emission & Trace Parity ───────────────────────────────────


@pytest.mark.asyncio
async def test_query_emits_pending_memory_events_and_records_trace(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    session_path = tmp_path / "sessions" / "s1" / "events.jsonl"
    traces_root = tmp_path / "traces"
    session = Session(session_path, workdir=workdir, traces_root=traces_root, trace_enabled=True)
    try:
        assert session.trace is not None

        lead_model = _FakeModel("All good.", name="lead-fake")
        agent = Agent.create(workdir=workdir, model=lead_model, session=session)
        agent.services.memory_extractor.enqueue_event(
            ev.MemoryExtracted(
                created=("a.md",),
                updated=("b.md",),
                deleted=(),
                boundary="turn_batch",
                skipped_reason=None,
                model="aux-extract",
            )
        )
        agent.services.memory_extractor.enqueue_event(
            ev.MemoryConsolidated(
                updated=("b.md",),
                deleted=("old.md",),
                trigger="auto",
                model="aux-consolidate",
            )
        )

        emitted: list[ev.Event] = []
        async for event in query("hello", agent):
            emitted.append(event)

        extracted = [e for e in emitted if isinstance(e, ev.MemoryExtracted)]
        consolidated = [e for e in emitted if isinstance(e, ev.MemoryConsolidated)]
        assert len(extracted) == 1
        assert extracted[0].created == ("a.md",)
        assert extracted[0].updated == ("b.md",)
        assert extracted[0].agent == "lead"
        assert len(consolidated) == 1
        assert consolidated[0].deleted == ("old.md",)
        assert consolidated[0].trigger == "auto"

        trace_path = session.trace.root / "events.jsonl"
        session.disable_trace()
        rows = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        ext_rows = [r for r in rows if r["type"] == "memory_extracted"]
        cons_rows = [r for r in rows if r["type"] == "memory_consolidated"]
        assert len(ext_rows) == 1
        assert ext_rows[0]["created"] == ["a.md"]
        assert ext_rows[0]["updated"] == ["b.md"]
        assert ext_rows[0]["deleted"] == []
        assert ext_rows[0]["boundary"] == "turn_batch"
        assert ext_rows[0]["model"] == "aux-extract"
        assert len(cons_rows) == 1
        assert cons_rows[0]["updated"] == ["b.md"]
        assert cons_rows[0]["deleted"] == ["old.md"]
        assert cons_rows[0]["trigger"] == "auto"
        assert cons_rows[0]["model"] == "aux-consolidate"
    finally:
        session.close()


def test_trace_recorder_memory_events_parity(tmp_path: Path) -> None:
    session = Session(
        tmp_path / "sessions" / "s-trace" / "events.jsonl",
        workdir=tmp_path,
        traces_root=tmp_path / "traces",
        trace_enabled=True,
    )
    try:
        tr = session.trace
        assert tr is not None
        tr.event(
            ev.MemorySelected(
                memories=[{"scope": "project", "slug": "a.md", "name": "A", "path": "a.md"}],
                candidates=2,
                method="keyword",
            )
        )
        tr.event(
            ev.MemoryExtracted(
                created=("c.md",),
                updated=("u.md",),
                deleted=("d.md",),
                boundary="pre_compact",
                skipped_reason=None,
                model="m-ext",
            )
        )
        tr.event(
            ev.MemoryConsolidated(
                updated=("u.md",),
                deleted=("old.md",),
                trigger="manual",
                model="m-cons",
            )
        )
        events_path = tr.root / "events.jsonl"
        session.disable_trace()
    finally:
        session.close()

    rows = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    by_type = {r["type"]: r for r in rows}
    assert 0 < by_type["memory_selected"]["seq"] < by_type["memory_extracted"]["seq"] < by_type["memory_consolidated"]["seq"]
    assert by_type["memory_extracted"]["created"] == ["c.md"]
    assert by_type["memory_extracted"]["updated"] == ["u.md"]
    assert by_type["memory_extracted"]["deleted"] == ["d.md"]
    assert by_type["memory_extracted"]["boundary"] == "pre_compact"
    assert by_type["memory_extracted"]["skipped_reason"] is None
    assert by_type["memory_extracted"]["model"] == "m-ext"
    assert by_type["memory_consolidated"]["updated"] == ["u.md"]
    assert by_type["memory_consolidated"]["deleted"] == ["old.md"]
    assert by_type["memory_consolidated"]["trigger"] == "manual"
    assert by_type["memory_consolidated"]["model"] == "m-cons"


@pytest.mark.asyncio
async def test_turn_runner_compaction_emits_pre_compact_memory_extracted_before_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    session_path = tmp_path / "sessions" / "s-compact" / "events.jsonl"
    session = Session(session_path, workdir=workdir, traces_root=tmp_path / "traces", trace_enabled=True)
    try:
        agent = Agent.create(workdir=workdir, model=_FakeModel("ok"), session=session)

        async def _fake_compact_context(
            target_agent: Agent,
            tokens: object,
            prompt: str,
            *,
            force_reason: str | None = None,
            effective_window_override: int | None = None,
        ) -> AsyncIterator[ev.Event]:
            _ = (tokens, prompt, force_reason, effective_window_override)
            yield ev.CompactionStarted(kind="summary", reason="threshold", tokens_before=1000)
            # Simulates pre_compact extraction finishing before CompactionDone and subsequent reset().
            target_agent.services.memory_extractor.enqueue_event(
                ev.MemoryExtracted(
                    created=("pre_compact_fact.md",),
                    updated=(),
                    deleted=(),
                    boundary="pre_compact",
                    skipped_reason=None,
                    model="compact-mem-model",
                )
            )
            yield ev.CompactionDone(kind="summary", tokens_before=1000, tokens_after=200, detail="ok")
            target_agent.services.memory_extractor.reset(2)

        monkeypatch.setattr("penna.runtime.core.loop.compact_context", _fake_compact_context)
        runner = TurnRunner(agent, "compact now")
        emitted = [event async for event in runner._run_compaction(force_reason="threshold")]

        extracted = [e for e in emitted if isinstance(e, ev.MemoryExtracted)]
        assert len(extracted) == 1
        assert extracted[0].boundary == "pre_compact"
        assert extracted[0].created == ("pre_compact_fact.md",)
        assert extracted[0].model == "compact-mem-model"
        assert agent.services.memory_extractor.take_events() == []
        session.disable_trace()
    finally:
        session.close()


# ── 5. CLI & Web Consolidation Activity Wiring ────────────────────────────────


@pytest.mark.asyncio
async def test_cli_prepare_startup_memory_binds_activity_registry_and_event_queue(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    store = _make_store(tmp_path / "mem")
    _write_topic(store, "a.md", "Fact A")
    _write_topic(store, "b.md", "Fact B")
    save_consolidation_state(store, ConsolidationState(last_consolidated_at=0.0, sessions_since_last=6))

    session = Session(tmp_path / "sessions" / "cli-s1" / "events.jsonl", workdir=workdir)
    try:
        agent = Agent.create(workdir=workdir, model=_FakeModel("ok"), session=session)
        agent.services.project = ProjectContext(workdir=workdir, memory_stores=[store])
        pool = _FakePool(_FakeModel(json.dumps({"updates": [], "deletes": ["b.md"]}), name="startup-model"))
        cfg = Config.from_env()
        cfg.workdir = workdir
        cfg.auto_memory = True
        cfg.memory_extraction = True
        cfg.restrict_project = False

        # 1. Scheduler signature WITHOUT activity_registry (mirrors cli/app.py _schedule_startup_memory_consolidation).
        def _legacy_scheduler(
            proj_store: FileMemoryStore,
            _model_pool: object,
            *,
            workspace_root: Path | None = None,
            session: object = None,
        ) -> asyncio.Task[ConsolidationResult]:
            _ = session
            return asyncio.create_task(
                maybe_consolidate_project_store(
                    proj_store,
                    pool,
                    workspace_root=workspace_root,
                    now=1_000_000.0,
                )
            )

        task = prepare_startup_memory(agent, cfg, schedule_consolidation_fn=_legacy_scheduler)
        assert task is not None
        res = await task
        assert res.deleted == ("b.md",)
        rows = agent.services.agent_registry.snapshot(pause_eviction=True)
        assert len(rows) == 1
        assert rows[0].kind == "memory"
        assert rows[0].status == "done"
        assert agent.services.memory_extractor.take_events() == [
            ev.MemoryConsolidated(updated=(), deleted=("b.md",), trigger="auto", model="startup-model")
        ]

        # 2. Scheduler signature WITH activity_registry receives it explicitly.
        received_reg: list[object] = []

        def _modern_scheduler(
            proj_store: FileMemoryStore,
            model_pool: object,
            *,
            workspace_root: Path | None = None,
            session: object = None,
            activity_registry: object = None,
        ) -> None:
            _ = (proj_store, model_pool, workspace_root, session)
            received_reg.append(activity_registry)

        prepare_startup_memory(agent, cfg, schedule_consolidation_fn=_modern_scheduler)
        assert received_reg == [agent.services.agent_registry]
    finally:
        session.close()


def test_web_consolidate_route_wires_activity_registry_and_records_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "settings.json").write_text(
        json.dumps({
            "models": {
                "nodes": {
                    "local-fake": {
                        "provider": "openai",
                        "base_url": "http://127.0.0.1:19999/v1",
                        "model": "fake-qwen",
                    }
                },
                "routing": {"lead": "local-fake", "memory": "local-fake"},
            }
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("PENNA_HOME", str(cfg_dir))

    app = create_app(initial_workdir=repo, config_dir=cfg_dir)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        mgr: SessionManager = app.state.manager
        pid = client.get("/api/projects").json()["projects"][0]["id"]
        sid = client.post(f"/api/projects/{pid}/sessions").json()["sessionId"]
        managed = mgr.get_or_load_session(pid, sid)

        # Seed two topics in the project's memory store.
        from penna.web.routes_manage import _project_memory_store

        store = _project_memory_store(repo)
        _write_topic(store, "keep.md", "Keep fact.", name="Keep")
        _write_topic(store, "drop.md", "Stale fact.", name="Drop")

        fake_pool = _FakePool(_FakeModel(json.dumps({"updates": [], "deletes": ["drop.md"]}), name="web-cons"))
        monkeypatch.setattr(mgr, "get_shared_pool", lambda _w: fake_pool)

        recorded: list[ev.Event] = []
        orig_record = managed.agent.scope.session.record

        def _spy_record(event: ev.Event, *, trace: bool = True) -> None:
            recorded.append(event)
            orig_record(event, trace=trace)

        monkeypatch.setattr(managed.agent.scope.session, "record", _spy_record)

        resp = client.post(f"/api/projects/{pid}/memory/consolidate", json={"sessionId": sid})
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["deleted"] == ["drop.md"]

        # Activity registered and finalized as done in loaded session's AgentRegistry.
        rows = managed.agent.services.agent_registry.snapshot(pause_eviction=True)
        mem_rows = [r for r in rows if r.kind == "memory"]
        assert len(mem_rows) == 1
        assert mem_rows[0].status == "done"
        assert mem_rows[0].long_lived is False

        # MemoryConsolidated(trigger="manual") recorded on session.
        cons_events = [e for e in recorded if isinstance(e, ev.MemoryConsolidated)]
        assert cons_events == [
            ev.MemoryConsolidated(updated=(), deleted=("drop.md",), trigger="manual", model="web-cons")
        ]

        # Re-run as no-op (add back second topic, return empty ops) -> no new MemoryConsolidated recorded.
        _write_topic(store, "keep2.md", "Second fact.", name="Keep2")
        fake_pool_noop = _FakePool(_FakeModel('{"updates": [], "deletes": []}', name="web-cons"))
        monkeypatch.setattr(mgr, "get_shared_pool", lambda _w: fake_pool_noop)
        recorded.clear()

        resp2 = client.post(f"/api/projects/{pid}/memory/consolidate", json={"sessionId": sid})
        assert resp2.status_code == 200
        assert [e for e in recorded if isinstance(e, ev.MemoryConsolidated)] == []
