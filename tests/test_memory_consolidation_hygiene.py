"""Behavior tests for memory hygiene, date injection, missing-disk pre-flight, and gated consolidation (ADR 0007)."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from penna.context.memory.extract import (
    CONSOLIDATION_SYSTEM_PROMPT,
    EXTRACTION_SYSTEM_PROMPT,
    annotate_missing_disk_paths,
    build_extraction_messages,
    consolidate_project_store,
    maybe_consolidate_project_store,
    sanitize_topic_filename,
    should_consolidate,
    should_consolidate_project_store,
)
from penna.context.memory.store import (
    CONSOLIDATION_LOCK_NAME,
    CONSOLIDATION_STATE_NAME,
    HASH_MANIFEST_NAME,
    INDEX_LOCK_NAME,
    INDEX_NAME,
    PENDING_EXTRACT_WAL_NAME,
    RESERVED_MEMORY_FILES,
    ConsolidationState,
    FileMemoryStore,
    LayoutSource,
    MemoryHeader,
    Scope,
    delete_memory,
    iter_topic_files,
    load_consolidation_state,
    record_session_for_consolidation,
    save_consolidation_state,
    store_topic_rel,
    write_memory_checked,
)
from penna.utils import events as ev
from penna.utils.file_lock import file_lock


def _make_store(root: Path, *, scope: Scope = "project", source: LayoutSource = "default") -> FileMemoryStore:
    root.mkdir(parents=True, exist_ok=True)
    return FileMemoryStore(root=root, scope=scope, source=source)


def _write_topic(store: FileMemoryStore, filename: str, body: str, *, name: str = "Topic", desc: str = "Summary") -> Path:
    content = f"---\nname: {name}\ndescription: {desc}\ntype: project\n---\n\n{body}\n"
    write_memory_checked(store, filename, content)
    return store.root / filename


class _RecordingModel:
    """Fake streaming model that records received messages and tools and returns a canned reply."""

    def __init__(self, reply: str, *, gate: asyncio.Event | None = None, started: asyncio.Event | None = None,
                 fail: bool = False) -> None:
        self.name = "fake-memory-model"
        self.reply = reply
        self.gate = gate
        self.started = started
        self.fail = fail
        self.calls: list[tuple[list[dict[str, Any]], list[Any]]] = []

    async def stream(self, messages: list[dict[str, Any]], tools: list[Any]):
        self.calls.append((messages, list(tools)))
        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise RuntimeError("boom")
        yield ev.TextDelta(text=self.reply)


@dataclass
class _FakeReservation:
    endpoint: object = None
    held: int = 0
    released: int = 0

    @asynccontextmanager
    async def hold(self, *, shared_with_lead: bool = False, background: bool = False):
        self.held += 1
        yield

    def release(self) -> None:
        self.released += 1


@dataclass
class _FakeDispatchDecision:
    model: Any
    reservation: _FakeReservation
    node_name: str = "tier1-local"
    overflowed: bool = False


class _FakeAuxPool:
    """Fake ModelPool implementing dispatch_auxiliary for background consolidation."""

    def __init__(self, model: _RecordingModel) -> None:
        self.is_configured = True
        self._model = model
        self.dispatch_calls: list[dict[str, Any]] = []
        self.reservations: list[_FakeReservation] = []

    async def dispatch_auxiliary(
        self,
        role: str,
        *,
        deferrable: bool = False,
        min_context_tokens: int = 0,
        background: bool = False,
    ) -> _FakeDispatchDecision:
        self.dispatch_calls.append({
            "role": role,
            "deferrable": deferrable,
            "min_context_tokens": min_context_tokens,
            "background": background,
        })
        res = _FakeReservation()
        self.reservations.append(res)
        return _FakeDispatchDecision(model=self._model, reservation=res)


# ---------------------------------------------------------------------------
# 1. Reserved consolidation metadata & state model
# ---------------------------------------------------------------------------


def test_reserved_memory_files_blocks_writes_deletes_and_excludes_from_topics(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")
    assert RESERVED_MEMORY_FILES == frozenset({
        INDEX_NAME,
        INDEX_LOCK_NAME,
        HASH_MANIFEST_NAME,
        CONSOLIDATION_LOCK_NAME,
        CONSOLIDATION_STATE_NAME,
        PENDING_EXTRACT_WAL_NAME,
    })

    _write_topic(store, "real_topic.md", "Durable project decision.")
    save_consolidation_state(store, ConsolidationState(last_consolidated_at=1000.0, sessions_since_last=2))
    (store.root / CONSOLIDATION_LOCK_NAME).write_text("", encoding="utf-8")

    # All reserved files are non-topic and excluded from iter_topic_files() and headers()
    for name in RESERVED_MEMORY_FILES:
        assert store_topic_rel(store.root / name, store) is None
        assert sanitize_topic_filename(name) == ""
        with pytest.raises(ValueError):
            write_memory_checked(store, name, "injected")
        if (store.root / name).exists():
            with pytest.raises(ValueError):
                delete_memory(store, name)

    rels = [rel for rel, _ in iter_topic_files(store)]
    assert rels == ["real_topic.md"]
    assert [h.rel for h in store.headers()] == ["real_topic.md"]


def test_consolidation_state_atomic_roundtrip_and_corruption_recovery(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem")

    # Default when absent
    assert load_consolidation_state(store) == ConsolidationState(0.0, 0)

    # Atomic increment via record_session_for_consolidation
    s1 = record_session_for_consolidation(store)
    assert s1 == ConsolidationState(0.0, 1)
    s2 = record_session_for_consolidation(store)
    assert s2 == ConsolidationState(0.0, 2)

    # Explicit save + reload preserves timestamp and resets count
    assert save_consolidation_state(store, ConsolidationState(last_consolidated_at=1700000000.5, sessions_since_last=0))
    assert load_consolidation_state(store) == ConsolidationState(1700000000.5, 0)

    s3 = record_session_for_consolidation(store)
    assert s3 == ConsolidationState(1700000000.5, 1)

    # Malformed or invalid JSON falls back cleanly to zeroed state
    (store.root / CONSOLIDATION_STATE_NAME).write_text("{corrupt json", encoding="utf-8")
    assert load_consolidation_state(store) == ConsolidationState(0.0, 0)

    (store.root / CONSOLIDATION_STATE_NAME).write_text(
        json.dumps({"last_consolidated_at": -5, "sessions_since_last": True}),
        encoding="utf-8",
    )
    assert load_consolidation_state(store) == ConsolidationState(0.0, 0)


# ---------------------------------------------------------------------------
# 2. Extraction anti-pollution boundary & authoritative date injection
# ---------------------------------------------------------------------------


def test_extraction_prompt_enforces_anti_pollution_and_authoritative_date() -> None:
    for required_term in (
        "compaction",
        "loop_guard",
        "context-pointer",
        "subagent max_turns",
        "token_budget",
        "AGENTS.md",
        "CLAUDE.md",
        "git log",
        "YYYY-MM-DD",
    ):
        assert required_term in EXTRACTION_SYSTEM_PROMPT

    # Must forbid ephemeral batch progress / closed task lists / next steps and require updating existing files
    low = EXTRACTION_SYSTEM_PROMPT.lower()
    assert "next steps" in low
    assert "batch progress" in low
    assert "duplicate" in low

    expected_today = datetime.now().astimezone().strftime("%Y-%m-%d")
    msgs = build_extraction_messages(
        [{"role": "user", "content": "We decided to freeze releases starting today."}],
        existing_headers=[MemoryHeader(rel="release.md", name="Release", description="Policy", type="project", mtime=1.0)],
    )
    assert msgs[0]["role"] == "system"
    assert msgs[0]["content"] == EXTRACTION_SYSTEM_PROMPT
    user_msg = msgs[1]["content"]
    assert f"<current-date>{expected_today}</current-date>" in user_msg
    assert re.search(r"<current-date>\d{4}-\d{2}-\d{2}</current-date>", user_msg)
    assert "release.md" in user_msg

    # Explicit date override works deterministically
    msgs_explicit = build_extraction_messages(
        [{"role": "user", "content": "Note from yesterday."}],
        today="2026-12-16",
    )
    assert "<current-date>2026-12-16</current-date>" in msgs_explicit[1]["content"]


# ---------------------------------------------------------------------------
# 3. Deterministic [MISSING ON DISK] pre-flight check & zero-tool guarantee
# ---------------------------------------------------------------------------


def test_annotate_missing_disk_paths_flags_missing_and_ignores_existing_urls_and_globs(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    (ws / "src" / "foo").mkdir(parents=True)
    (ws / "src" / "foo" / "exists.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "wiki" / "concepts").mkdir(parents=True)
    (ws / "wiki" / "concepts" / "live.md").write_text("# Live\n", encoding="utf-8")

    body = (
        "Existing file: `src/foo/exists.py` and [live doc](wiki/concepts/live.md#section).\n"
        "Missing files: `src/foo/bar.py`, wiki/concepts/x.md, "
        "[decision](result/rca/decision_summary.md:42), and ./src/foo/bar.py.\n"
        "Ignore URLs: https://example.com/src/fake/url_file.py and http://localhost:8000/api/v1/item.json.\n"
        "Ignore bare host URL: github.com/org/repo/blob/main/missing.py.\n"
        "Ignore globs: `src/**/*.py`, `tests/test_*.py`, `docs/adr/000?.md`, `src/file[0-9].py`.\n"
        "Ignore absolute & traversal: /etc/missing.conf, C:/Windows/missing.ini, ../outside/secret.py.\n"
        "Ignore ratios/versions/MIME: HTTP/1.1, application/json, 2026/12/16, read/write.\n"
    )

    missing = annotate_missing_disk_paths(body, ws)
    assert missing == [
        "src/foo/bar.py",
        "wiki/concepts/x.md",
        "result/rca/decision_summary.md",
    ]
    assert annotate_missing_disk_paths(body, None) == []


def test_consolidate_project_store_injects_missing_disk_and_stays_zero_tool(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    (ws / "src" / "app").mkdir(parents=True)
    (ws / "src" / "app" / "keep.py").write_text("pass\n", encoding="utf-8")

    store = _make_store(tmp_path / "mem")
    _write_topic(
        store,
        "stale_refs.md",
        "Uses `src/app/keep.py` and old `result/rca/decision_summary.md`.",
        name="Stale Refs",
    )
    _write_topic(
        store,
        "clean_refs.md",
        "Only references `src/app/keep.py` and https://example.com/nonexistent/page.html.",
        name="Clean Refs",
    )

    model = _RecordingModel(json.dumps({
        "updates": [{
            "filename": "stale_refs.md",
            "name": "Updated Refs",
            "description": "Pruned missing path",
            "type": "project",
            "body": "Uses `src/app/keep.py` (verified 2026-12-16).",
        }],
        "deletes": [],
    }))

    res = asyncio.run(consolidate_project_store(store, model=model, workspace_root=ws, today="2026-12-16"))
    assert res.skipped_reason == ""
    assert res.updated == ("stale_refs.md",)
    assert len(model.calls) == 1

    sent_messages, sent_tools = model.calls[0]
    assert sent_tools == []  # ADR 0007 zero-tool security boundary
    assert sent_messages[0]["content"] == CONSOLIDATION_SYSTEM_PROMPT
    assert "[MISSING ON DISK]" in CONSOLIDATION_SYSTEM_PROMPT
    assert "loop_guard" in CONSOLIDATION_SYSTEM_PROMPT

    user_prompt = sent_messages[1]["content"]
    assert "<current-date>2026-12-16</current-date>" in user_prompt
    assert "[MISSING ON DISK]: result/rca/decision_summary.md" in user_prompt
    assert "src/app/keep.py" not in user_prompt.split("[MISSING ON DISK]:")[1].splitlines()[0]

    # Backward-compatible default workspace_root=None omits [MISSING ON DISK]
    model_no_ws = _RecordingModel(json.dumps({"updates": [], "deletes": []}))
    res_no_ws = asyncio.run(consolidate_project_store(store, model=model_no_ws))
    assert res_no_ws.skipped_reason == ""
    assert "[MISSING ON DISK]" not in model_no_ws.calls[0][0][1]["content"]


# ---------------------------------------------------------------------------
# 4. Pure threshold & cooldown predicate (should_consolidate)
# ---------------------------------------------------------------------------


def test_should_consolidate_enforces_both_size_and_cooldown_gates() -> None:
    now = 1_000_000.0
    fresh_state = ConsolidationState(last_consolidated_at=0.0, sessions_since_last=0)
    first_five_sessions = ConsolidationState(last_consolidated_at=0.0, sessions_since_last=5)
    recent_five_sessions = ConsolidationState(last_consolidated_at=now - 3600.0, sessions_since_last=5)
    old_few_sessions = ConsolidationState(last_consolidated_at=now - 86_400.0, sessions_since_last=4)
    old_five_sessions = ConsolidationState(last_consolidated_at=now - 86_400.0, sessions_since_last=5)
    almost_old = ConsolidationState(last_consolidated_at=now - 86_399.0, sessions_since_last=5)

    # First run: do not consolidate on session 1 with small index; open at >= 5 sessions OR >= 80% index.
    assert should_consolidate(2, 0, 1000, fresh_state, now) is False
    assert should_consolidate(20, 799, 1000, fresh_state, now) is False
    assert should_consolidate(2, 800, 1000, fresh_state, now) is True
    assert should_consolidate(2, 0, 1000, first_five_sessions, now) is True

    # Subsequent runs: require (>= 24h AND >= 5 sessions) OR (index >= 80%).
    assert should_consolidate(25, 799, 1000, recent_five_sessions, now) is False
    assert should_consolidate(25, 799, 1000, old_few_sessions, now) is False
    assert should_consolidate(25, 799, 1000, almost_old, now) is False
    assert should_consolidate(2, 0, 1000, old_five_sessions, now) is True
    assert should_consolidate(2, 800, 1000, recent_five_sessions, now) is True
    assert should_consolidate(2, 800, 1000, old_few_sessions, now) is True


# ---------------------------------------------------------------------------
# 5. Threshold- and lock-gated maybe_consolidate_project_store
# ---------------------------------------------------------------------------


def _populate_topics(store: FileMemoryStore, count: int, *, missing_ref: str = "") -> None:
    for idx in range(count):
        extra = f" Missing ref: `{missing_ref}`." if (idx == 0 and missing_ref) else ""
        _write_topic(store, f"topic_{idx:02d}.md", f"Fact #{idx}.{extra}", name=f"Topic {idx}")


def test_maybe_consolidate_skips_below_threshold_and_non_project_with_zero_llm_calls(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem", scope="project")
    _populate_topics(store, 5)
    model = _RecordingModel(json.dumps({"updates": [], "deletes": []}))
    pool = _FakeAuxPool(model)

    assert should_consolidate_project_store(store, now=10_000.0) is False
    res = asyncio.run(maybe_consolidate_project_store(store, pool, now=10_000.0))
    assert res.skipped_reason == "below_threshold"
    assert pool.dispatch_calls == []
    assert model.calls == []

    # User-scope stores are never consolidated even with >= 20 topics
    user_store = _make_store(tmp_path / "user_mem", scope="user")
    _populate_topics(user_store, 20)
    res_user = asyncio.run(maybe_consolidate_project_store(user_store, pool, now=10_000.0))
    assert res_user.skipped_reason == "non_project_store"
    assert pool.dispatch_calls == []


def test_maybe_consolidate_respects_lock_against_concurrent_entry_and_resets_state(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    store = _make_store(tmp_path / "mem", scope="project")
    _populate_topics(store, 20, missing_ref="src/deleted/old.py")
    save_consolidation_state(store, ConsolidationState(last_consolidated_at=1000.0, sessions_since_last=5))

    async def _run() -> None:
        started = asyncio.Event()
        gate = asyncio.Event()
        model = _RecordingModel(
            json.dumps({"updates": [], "deletes": ["topic_19.md"]}),
            gate=gate,
            started=started,
        )
        pool = _FakeAuxPool(model)

        # Launch first consolidation; pause it inside model.stream while holding .consolidation.lock
        t1 = asyncio.create_task(
            maybe_consolidate_project_store(store, pool, workspace_root=ws, now=90_000.0, today="2026-12-16")
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)

        # Second concurrent caller must skip immediately as locked without touching the pool
        res2 = await maybe_consolidate_project_store(store, pool, workspace_root=ws, now=90_000.0, today="2026-12-16")
        assert res2.skipped_reason == "locked"
        assert len(pool.dispatch_calls) == 1

        gate.set()
        res1 = await t1
        assert res1.skipped_reason == ""
        assert res1.deleted == ("topic_19.md",)
        assert len(model.calls) == 1
        assert model.calls[0][1] == []
        assert "[MISSING ON DISK]: src/deleted/old.py" in model.calls[0][0][1]["content"]
        assert pool.dispatch_calls[0]["role"] == "memory"
        assert pool.dispatch_calls[0]["deferrable"] is True
        assert pool.dispatch_calls[0]["background"] is True

        # State was updated: last_consolidated_at=90_000.0 and sessions_since_last=0
        state = load_consolidation_state(store)
        assert state == ConsolidationState(last_consolidated_at=90_000.0, sessions_since_last=0)

        # Immediate re-entry now skips via cooldown gate
        res3 = await maybe_consolidate_project_store(store, pool, workspace_root=ws, now=90_010.0)
        assert res3.skipped_reason == "below_threshold"
        assert len(pool.dispatch_calls) == 1

    asyncio.run(_run())


def test_maybe_consolidate_skips_when_external_lock_held_and_preserves_state_on_model_error(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "mem", scope="project")
    _populate_topics(store, 20)
    initial_state = ConsolidationState(last_consolidated_at=1000.0, sessions_since_last=6)
    save_consolidation_state(store, initial_state)

    model = _RecordingModel("{}", fail=True)
    pool = _FakeAuxPool(model)

    # Pre-held .consolidation.lock blocks entry
    lock_path = store.root / CONSOLIDATION_LOCK_NAME
    with file_lock(lock_path, 1.0):
        res_locked = asyncio.run(maybe_consolidate_project_store(store, pool, now=90_000.0))
        assert res_locked.skipped_reason == "locked"
        assert pool.dispatch_calls == []

    # After external lock releases, model failure must release lock in finally AND preserve prior state
    res_err = asyncio.run(maybe_consolidate_project_store(store, pool, now=90_000.0))
    assert res_err.skipped_reason == "model_error"
    assert load_consolidation_state(store) == initial_state

    # Lock is released so a subsequent healthy run succeeds and resets state
    ok_model = _RecordingModel(json.dumps({"updates": [], "deletes": []}))
    ok_pool = _FakeAuxPool(ok_model)
    res_ok = asyncio.run(maybe_consolidate_project_store(store, ok_pool, now=90_005.0))
    assert res_ok.skipped_reason == ""
    assert load_consolidation_state(store) == ConsolidationState(last_consolidated_at=90_005.0, sessions_since_last=0)
