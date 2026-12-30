"""Regression tests for 20+ memory files scale/UX, slot cleanup, cancellation isolation, and context bounds."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from penna.cli.panels.memory import (
    MemoryEntry,
    MemoryPanel,
    MemorySnapshot,
    MemoryStatusSummary,
)
from penna.context.compact import estimate_tokens
from penna.context.memory import extract as extract_mod
from penna.context.memory.extract import (
    MAX_CONSOLIDATION_CHARS,
    MAX_CONSOLIDATION_FILES,
    MEMORY_OUTPUT_RESERVE_TOKENS,
    MemoryCandidate,
    MemoryExtractor,
    _acquire_extraction_model,
    _merge_with_existing,
    consolidate_project_store,
    maybe_consolidate_project_store,
)
from penna.context.memory.store import (
    INDEX_NAME,
    ConsolidationState,
    FileMemoryStore,
    load_consolidation_state,
    save_consolidation_state,
    write_memory_checked,
)
from penna.utils import events as ev


def _make_store(root: Path) -> FileMemoryStore:
    root.mkdir(parents=True, exist_ok=True)
    return FileMemoryStore(root=root, scope="project", source="default")


def _write_topic(
    store: FileMemoryStore,
    filename: str,
    body: str,
    *,
    name: str = "Topic",
    desc: str = "Summary",
    mtime: float | None = None,
) -> Path:
    content = f"---\nname: {name}\ndescription: {desc}\ntype: project\n---\n\n{body}\n"
    write_memory_checked(store, filename, content)
    path = store.root / filename
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class _RecordingModel:
    def __init__(
        self,
        reply: str,
        *,
        window_tokens: int = 0,
        started: asyncio.Event | None = None,
        gate: asyncio.Event | None = None,
    ) -> None:
        self.name = "fake-memory-model"
        self.reply = reply
        self.window = SimpleNamespace(tokens=window_tokens)
        self.started = started
        self.gate = gate
        self.calls: list[tuple[list[dict[str, object]], list[object]]] = []

    async def stream(
        self, messages: list[dict[str, object]], tools: list[object]
    ) -> AsyncIterator[ev.Event]:
        self.calls.append((messages, list(tools)))
        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        yield ev.TextDelta(text=self.reply)


@dataclass
class _FakeReservation:
    endpoint: object = None
    held: int = 0
    released: int = 0

    @asynccontextmanager
    async def hold(
        self, *, shared_with_lead: bool = False, background: bool = False
    ) -> AsyncIterator[None]:
        self.held += 1
        yield

    def release(self) -> None:
        self.released += 1


@dataclass
class _FakeDecision:
    model: _RecordingModel
    reservation: _FakeReservation
    node_name: str = "tier1-local"
    overflowed: bool = False


class _FakePool:
    def __init__(
        self,
        model: _RecordingModel | None,
        *,
        lead_model: _RecordingModel | None = None,
        slots: int = 2,
    ) -> None:
        self.is_configured = True
        self._model = model
        self._lead_model = lead_model
        self._slots = slots
        self.reservations: list[_FakeReservation] = []

    def total_slots(self) -> int:
        return self._slots

    def lead_node_name(self) -> str:
        return "lead-node"

    def for_role(self, role: str) -> _RecordingModel:
        if role == "lead" and self._lead_model is not None:
            return self._lead_model
        raise RuntimeError(f"unexpected role: {role}")

    def preview_auxiliary(
        self,
        role: str,
        *,
        deferrable: bool = False,
        min_context_tokens: int = 0,
        background: bool = False,
    ) -> _FakeDecision | None:
        if self._model is None:
            return None
        win = self._model.window.tokens
        if min_context_tokens > 0 and 0 < win < min_context_tokens:
            return None
        return _FakeDecision(model=self._model, reservation=_FakeReservation())

    async def dispatch_auxiliary(
        self,
        role: str,
        *,
        deferrable: bool = False,
        min_context_tokens: int = 0,
        background: bool = False,
    ) -> _FakeDecision | None:
        if self._model is None:
            return None
        win = self._model.window.tokens
        if min_context_tokens > 0 and 0 < win < min_context_tokens:
            return None
        res = _FakeReservation()
        self.reservations.append(res)
        return _FakeDecision(model=self._model, reservation=res)


@dataclass
class _FakeActivity:
    activity_id: str
    kind: str
    model: str
    summary: str
    cancel_fn: object
    status: str = "running"


@dataclass
class _FakeActivityRegistry:
    registered: list[_FakeActivity] = field(default_factory=list)
    finished: list[tuple[str, str, str]] = field(default_factory=list)

    def register_activity(
        self,
        activity_id: str,
        *,
        kind: str,
        model: str = "",
        summary: str = "",
        cancel_fn: object = None,
    ) -> str:
        self.registered.append(
            _FakeActivity(activity_id, kind, model, summary, cancel_fn)
        )
        return activity_id

    def finish_activity(
        self,
        activity_id: str,
        *,
        status: str = "",
        summary: str = "",
    ) -> None:
        self.finished.append((activity_id, status, summary))


def _plain(fragments: list[tuple[str, str]]) -> str:
    return "".join(text for _, text in fragments)


# ---------------------------------------------------------------------------
# 1. Consolidation adaptive per-file budgets & omission notices
# ---------------------------------------------------------------------------


def test_consolidation_includes_all_25_topics_with_adaptive_budget(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")
    filler = "durable repository fact line. " * 80  # ~2.4 KB per topic
    for i in range(25):
        _write_topic(
            store,
            f"topic_{i:02d}.md",
            f"UNIQUE_HEADER_{i:02d}: {filler}",
            name=f"Topic {i:02d}",
        )

    model = _RecordingModel(json.dumps({"updates": [], "deletes": []}))
    res = asyncio.run(consolidate_project_store(store, model=model, today="2026-12-28"))

    assert res.skipped_reason == ""
    assert res.omitted_topics == ()
    assert len(model.calls) == 1
    user_prompt = str(model.calls[0][0][1]["content"])
    for i in range(25):
        assert f'path="topic_{i:02d}.md"' in user_prompt
        assert f"UNIQUE_HEADER_{i:02d}" in user_prompt
    assert "<omitted-topics" not in user_prompt
    assert len(user_prompt) <= MAX_CONSOLIDATION_CHARS + 4096


def test_consolidation_reports_omitted_topics_and_preserves_state_when_over_cap(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path / "mem")
    total_files = MAX_CONSOLIDATION_FILES + 5
    for i in range(total_files):
        _write_topic(store, f"t_{i:02d}.md", f"Fact {i}.", name=f"Topic {i:02d}")

    initial_state = ConsolidationState(last_consolidated_at=1000.0, sessions_since_last=5)
    save_consolidation_state(store, initial_state)

    model = _RecordingModel(json.dumps({"updates": [], "deletes": []}))
    pool = _FakePool(model)
    res = asyncio.run(maybe_consolidate_project_store(store, pool, now=90_000.0))

    assert res.skipped_reason == ""
    assert res.omitted_topics == tuple(
        f"t_{i:02d}.md" for i in range(MAX_CONSOLIDATION_FILES, total_files)
    )
    user_prompt = str(model.calls[0][0][1]["content"])
    assert '<omitted-topics count="5">' in user_prompt
    for rel in res.omitted_topics:
        assert rel in user_prompt
    # Do not reset state when the store was only partially consolidated
    assert load_consolidation_state(store) == initial_state


# ---------------------------------------------------------------------------
# 2. Reservation release on mid-flight snapshot error / cancellation
# ---------------------------------------------------------------------------


def test_extract_releases_reservation_on_snapshot_error_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _make_store(tmp_path / "mem")
    messages: list[dict[str, object]] = [{"role": "user", "content": "Save decision A."}]

    def _boom(_store: FileMemoryStore) -> tuple[dict[str, str], dict[str, str]]:
        raise RuntimeError("disk failure")

    monkeypatch.setattr(extract_mod, "snapshot_topic_files", _boom)
    model = _RecordingModel('{"memories": []}')
    pool = _FakePool(model)
    extractor = MemoryExtractor(turn_batch_turns=1)

    with pytest.raises(RuntimeError, match="disk failure"):
        asyncio.run(
            extractor.extract(
                messages=messages, stores=[store], pool=pool, boundary="pre_compact"
            )
        )
    assert len(pool.reservations) == 1
    assert pool.reservations[0].released == 1

    def _cancel(_store: FileMemoryStore) -> tuple[dict[str, str], dict[str, str]]:
        raise asyncio.CancelledError()

    monkeypatch.setattr(extract_mod, "snapshot_topic_files", _cancel)
    pool2 = _FakePool(model)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            extractor.extract(
                messages=messages, stores=[store], pool=pool2, boundary="pre_compact"
            )
        )
    assert len(pool2.reservations) == 1
    assert pool2.reservations[0].released == 1


# ---------------------------------------------------------------------------
# 3. Cancel-wrong-task isolation & stale extraction reset
# ---------------------------------------------------------------------------


def test_inline_extract_cancel_does_not_cancel_caller_task(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")
    messages: list[dict[str, object]] = [{"role": "user", "content": "Remember X."}]

    async def _run() -> None:
        started = asyncio.Event()
        gate = asyncio.Event()
        model = _RecordingModel(
            json.dumps({
                "memories": [{
                    "scope": "project",
                    "filename": "should_not_write.md",
                    "name": "No",
                    "description": "No",
                    "type": "project",
                    "body": "Should not be persisted.",
                }]
            }),
            started=started,
            gate=gate,
        )
        pool = _FakePool(model)
        reg = _FakeActivityRegistry()
        extractor = MemoryExtractor(turn_batch_turns=1, activity_registry=reg)

        # Direct call to _register_extract_activity with no owned bg task must not capture current_task
        extractor._register_extract_activity(model, "pre_compact")
        assert reg.registered[0].cancel_fn is None
        reg.registered.clear()

        caller_task = asyncio.create_task(
            extractor.extract(
                messages=messages, stores=[store], pool=pool, boundary="pre_compact"
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)
        assert len(reg.registered) == 1
        cancel_fn = reg.registered[0].cancel_fn
        assert callable(cancel_fn)
        cancel_fn()

        # Caller task completes cleanly without CancelledError
        res = await asyncio.wait_for(caller_task, timeout=5.0)
        assert res.skipped_reason == "cancelled"
        assert pool.reservations[0].released == 1
        assert reg.finished[-1][1] == "stopped"
        assert not (store.root / "should_not_write.md").exists()

    asyncio.run(_run())


def test_reset_cancels_in_flight_background_extraction(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")
    messages: list[dict[str, object]] = [{"role": "user", "content": "Old pre-compact fact."}]

    async def _run() -> None:
        started = asyncio.Event()
        gate = asyncio.Event()
        model = _RecordingModel(
            json.dumps({
                "memories": [{
                    "scope": "project",
                    "filename": "stale_bg.md",
                    "name": "Stale",
                    "description": "Should be cancelled",
                    "type": "project",
                    "body": "Stale body.",
                }]
            }),
            started=started,
            gate=gate,
        )
        pool = _FakePool(model)
        extractor = MemoryExtractor(turn_batch_turns=1)

        task = extractor.schedule(
            messages=messages, stores=[store], pool=pool, boundary="turn_batch"
        )
        assert task is not None
        await asyncio.wait_for(started.wait(), timeout=5.0)

        extractor.reset(message_count=1)
        assert extractor._in_flight is None
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5.0)
        assert pool.reservations[0].released == 1
        assert not (store.root / "stale_bg.md").exists()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Small-window merge bounding & lead fallback context check
# ---------------------------------------------------------------------------


def test_merge_with_existing_bounds_large_body_for_small_context_window() -> None:
    huge_existing = (
        "---\nname: Big\ndescription: Huge doc\ntype: project\n---\n\n"
        + ("中文字測試內容保留關鍵資訊。" * 800)  # large CJK body > 4K tokens
    )
    cand = MemoryCandidate(
        filename="big.md",
        name="Big",
        description="Updated",
        kind="project",
        body="New concise decision.",
    )
    small_ctx = 4096
    model = _RecordingModel(
        json.dumps({
            "name": "Big",
            "description": "Updated",
            "type": "project",
            "body": "Merged concise body.",
        }),
        window_tokens=small_ctx,
    )

    merged = asyncio.run(_merge_with_existing(model, huge_existing, cand, timeout_s=5.0))
    assert merged.body == "Merged concise body."
    assert len(model.calls) == 1
    sent_messages = model.calls[0][0]
    assert estimate_tokens(sent_messages) + MEMORY_OUTPUT_RESERVE_TOKENS <= small_ctx


def test_acquire_extraction_model_checks_lead_context_window() -> None:
    tiny_lead = _RecordingModel("{}", window_tokens=2048)
    pool_tiny = _FakePool(model=None, lead_model=tiny_lead, slots=1)
    # Single-slot pre_compact defers off Lead KV slots; session_end enforces lead context window.
    model_pc, res_pc, err_pc = asyncio.run(
        _acquire_extraction_model(
            pool_tiny, boundary="pre_compact", min_context_tokens=8192, model_override=None
        )
    )
    assert model_pc is None
    assert res_pc is None
    assert err_pc == "single_slot_limited"

    model, res, err = asyncio.run(
        _acquire_extraction_model(
            pool_tiny, boundary="session_end", min_context_tokens=8192, model_override=None
        )
    )
    assert model is None
    assert res is None
    assert err == "context_too_small"

    big_lead = _RecordingModel("{}", window_tokens=32768)
    pool_big = _FakePool(model=None, lead_model=big_lead, slots=1)
    model2, res2, err2 = asyncio.run(
        _acquire_extraction_model(
            pool_big, boundary="session_end", min_context_tokens=8192, model_override=None
        )
    )
    assert model2 is big_lead
    assert res2 is None
    assert err2 == ""


# ---------------------------------------------------------------------------
# 5. Index patch overflow orders newest topics first
# ---------------------------------------------------------------------------


def test_patch_index_upsert_reorders_newest_first_when_over_line_limit(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")
    base_ts = time.time() - 10_000
    lines: list[str] = []
    for i in range(200):
        rel = f"old_{i:03d}.md"
        _write_topic(store, rel, f"Old {i}", name=f"Old {i}", desc="Old entry", mtime=base_ts + i)
        lines.append(f"- [Old {i}]({rel}) — Old entry")
    (store.root / INDEX_NAME).write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Adding the 201st topic via write_memory_checked(patch_index=True) overflows MEMORY_INDEX_MAX_LINES (200)
    _write_topic(
        store,
        "brand_new.md",
        "Fresh critical decision.",
        name="Brand New",
        desc="Newest entry",
    )
    # Re-write with patch_index=True so _patch_index_upsert_unlocked runs on the full index
    write_memory_checked(
        store,
        "brand_new.md",
        "---\nname: Brand New\ndescription: Newest entry\ntype: project\n---\n\nFresh critical decision.\n",
        patch_index=True,
    )

    index_text = store.index_text()
    assert "brand_new.md" in index_text
    first_line = index_text.splitlines()[0]
    assert "brand_new.md" in first_line


# ---------------------------------------------------------------------------
# 6. CLI MemoryPanel paging & scroll position indicator for 30+ entries
# ---------------------------------------------------------------------------


def test_memory_panel_paging_and_scroll_position_indicator() -> None:
    entries = tuple(
        MemoryEntry(
            scope="project",
            rel=f"topic_{i:02d}.md",
            name=f"Topic {i:02d}",
            type="project",
            integrity="ok",
        )
        for i in range(30)
    )
    snap = MemorySnapshot(
        status=MemoryStatusSummary(recall="auto", read_only=False, extraction_label="停用"),
        entries=entries,
    )
    panel = MemoryPanel(lambda: snap)

    top_view = _plain(panel.render(100, 14))
    assert "第 1–" in top_view
    assert "/ 30 筆" in top_view
    assert panel.cursor == 0

    # Retired paging keys must remain no-ops (ADR-0012 6-key D-pad contract)
    for retired in ("pageup", "pagedown", "home", "end"):
        panel.handle(retired)
    assert panel.cursor == 0

    # Arrow-key down scrolls cleanly through all 30 entries and updates indicator
    for _ in range(29):
        panel.handle("down")
    assert panel.cursor == 29
    end_view = _plain(panel.render(100, 14))
    assert "–30 / 30 筆" in end_view

    # Arrow-key up scrolls back to the top
    for _ in range(29):
        panel.handle("up")
    assert panel.cursor == 0
    back_top_view = _plain(panel.render(100, 14))
    assert "第 1–" in back_top_view
    assert "/ 30 筆" in back_top_view

    # When viewport fits all entries, no overflow indicator is shown
    small_snap = MemorySnapshot(status=snap.status, entries=entries[:3])
    small_panel = MemoryPanel(lambda: small_snap)
    small_view = _plain(small_panel.render(100, 20))
    assert "/ 3 筆" not in small_view
