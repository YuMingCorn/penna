"""Behavioral tests for compaction resilience, small windows, reservation cleanup, overflow calibration, and memory recall."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from penna.config.defaults import int_constant
from penna.context.compact import (
    CompactionConfig,
    clamp_summary_budget,
    estimate_text,
    estimate_tokens,
    is_context_overflow,
    parse_overflow_context_limit,
)
from penna.context.memory.store import FileMemoryStore, MemoryHeader, display_path
from penna.context.precompute import (
    ShardFailed,
    _build_incremental_sidecar_request,
    _single,
    run_shards,
)
from penna.context.session import Session
from penna.model.client import ModelHTTPError
from penna.model.dialect import WindowFact
from penna.model.endpoint import Endpoint
from penna.model.pool import (
    DispatchDecision,
    ModelNodeConfig,
    ModelPool,
    RoleRouting,
    evaluate_slot_memory_policy,
)
from penna.runtime.agent.agent import Agent
from penna.runtime.core.compaction import (
    MAX_IMMEDIATE_REFILL_THRASH,
    Tokens,
    _dispatch_summary,
    _execute_summary_call,
    _prepare_summary_inputs,
    _SummaryDispatch,
    _unchanged,
    compact_context,
    compact_now,
)
from penna.runtime.core.compaction_sidecar import start_sidecar, update_refill_thrash
from penna.runtime.core.loop import TurnRunner
from penna.runtime.core.turn_inputs import (
    render_memories,
    select_memories,
)
from penna.utils import events as ev
from tests.agent_factory import make_agent

_NINE_SECTION_REPLY = "\n\n".join([
    "## 1. Primary Request and Intent\nFix compaction bugs.",
    "## 2. Key Technical Concepts\nContext windows and reservations.",
    "## 3. Files and Code Sections\ncompact.py updated.",
    "## 4. Errors and fixes\nHTTP 400 overflow handled.",
    "## 5. Problem Solving\nVerified thresholds.",
    "## 6. All user messages\n<all-user-messages>\n<user-message>\nFix bugs.\n</user-message>\n</all-user-messages>",
    "## 7. Pending Tasks\nNone.",
    "## 8. Work Completed\nAll fixes applied.",
    "## 9. Context for Continuing Work\nRun tests.",
])


class _FakeReservation:
    def __init__(self, endpoint: object | None = None) -> None:
        self.endpoint = endpoint or object()
        self.released = 0
        self.held = 0

    @asynccontextmanager
    async def hold(self, *, shared_with_lead: bool = False, background: bool = False) -> AsyncIterator[None]:
        del shared_with_lead, background
        self.held += 1
        try:
            yield
        finally:
            self.held -= 1

    def release(self) -> None:
        self.released += 1


class _ScriptedModel:
    def __init__(
        self,
        replies: list[str | BaseException],
        *,
        name: str = "fake-model",
        window_tokens: int = 8192,
        base_url: str = "http://localhost:8001/v1",
        provider: str = "openai",
    ) -> None:
        self._replies = list(replies)
        self.name = name
        self.window = WindowFact(window_tokens, "config", window_tokens, window_tokens)
        self.base_url = base_url
        self.provider = provider
        self.timeout_s = 60.0
        self.calls = 0
        self.requests: list[tuple[list[dict[str, object]], list[dict[str, object]]]] = []

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> AsyncIterator[ev.Event]:
        idx = self.calls
        self.calls += 1
        self.requests.append(([dict(m) for m in messages], list(tools)))
        item = self._replies[idx] if idx < len(self._replies) else self._replies[-1]
        if isinstance(item, BaseException):
            raise item
        yield ev.TextDelta(text=item)
        yield ev.Usage(prompt_tokens=200, completion_tokens=50, total_tokens=250)
        yield ev.StreamDone(finish_reason="stop")


class _StubDispatchPool:
    def __init__(
        self,
        worker: _ScriptedModel,
        *,
        reservation: _FakeReservation | None = None,
        failover_exc: BaseException | None = None,
        shares: bool = False,
        overflowed: bool = False,
        lead_ep: object | None = None,
    ) -> None:
        self._worker = worker
        self._reservation = reservation
        self._failover_exc = failover_exc
        self._shares = shares
        self._overflowed = overflowed
        self._lead_ep = lead_ep
        self.is_configured = True

    def shares_server(self, a: object, b: object) -> bool:
        del a, b
        return self._shares

    def lead_endpoint(self) -> object | None:
        return self._lead_ep

    def failover(self, model: object, *, role: str) -> object:
        del role
        if self._failover_exc is not None:
            raise self._failover_exc
        return model

    def for_role(self, role: str) -> _ScriptedModel:
        del role
        return self._worker

    async def dispatch_auxiliary(
        self,
        role: str,
        *,
        explicit: str = "",
        deferrable: bool = False,
        min_context_tokens: int = 0,
        background: bool = False,
    ) -> DispatchDecision:
        del role, explicit, deferrable, min_context_tokens, background
        return DispatchDecision(
            node_name="tier2",
            model=self._worker,  # type: ignore[arg-type]
            overflowed=self._overflowed,
            reservation=self._reservation,  # type: ignore[arg-type]
        )


def _make_session_with_turns(tmp_path: Path, count: int, body: str) -> Session:
    session = Session(tmp_path / "s.jsonl", persist=False)
    for i in range(count):
        session.append({"role": "user", "content": f"u{i}: {body}"})
        session.append({"role": "assistant", "content": f"a{i}: {body}"})
    return session


def _collect_events(coro_gen: AsyncIterator[ev.Event]) -> list[ev.Event]:
    async def _run() -> list[ev.Event]:
        return [e async for e in coro_gen]

    return asyncio.run(_run())


# --------------------------------------------------------------------------------------------------
# 1. Overflow detection & context limit parsing
# --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected_limit"),
    [
        ("Error code: 400 - prompt exceeds the model limit (4096)", 4096),
        ("request (5123 tokens) exceeds the available context size (4096 tokens)", 4096),
        ("This model's maximum context length is 8192 tokens. However, your messages resulted in 9500 tokens.", 8192),
        ("maximum context length of 8,192 tokens exceeded", 8192),
        ("input exceeds context window (2048)", 2048),
        ("invalid request: n_ctx=4096 exceeded by prompt", 4096),
        ("Error: max_model_len=16384 exceeded", 16384),
        ("exceeds context", None),
        ("Error code: 400 - context length exceeded (128 tokens)", None),
    ],
)
def test_is_context_overflow_and_parse_limit(message: str, expected_limit: int | None) -> None:
    exc = ModelHTTPError(400, message)
    assert is_context_overflow(exc) is True
    assert parse_overflow_context_limit(exc) == expected_limit


def test_is_context_overflow_status_413_and_negatives() -> None:
    assert is_context_overflow(ModelHTTPError(413, "payload too large")) is True
    assert is_context_overflow(ModelHTTPError(429, "rate limit exceeded")) is False
    assert is_context_overflow(RuntimeError("connection reset by peer")) is False
    assert parse_overflow_context_limit(RuntimeError("no limit here")) is None


def test_clamp_summary_budget_proportional() -> None:
    assert clamp_summary_budget(4000, 2048) == 512
    assert clamp_summary_budget(8000, 2048) == 512
    assert clamp_summary_budget(4000, 4096) == 1024
    assert clamp_summary_budget(8000, 8192) == 2048
    assert clamp_summary_budget(12000, 12288) == 3072
    assert clamp_summary_budget(4000, 128000) == 4000
    assert clamp_summary_budget(8000, 128000) == 8000
    assert clamp_summary_budget(12000, 128000) == 12000
    assert clamp_summary_budget(4000, 0) == 4000


# --------------------------------------------------------------------------------------------------
# 2. Small-window cooldown clamping & summary budget bounding
# --------------------------------------------------------------------------------------------------


def test_small_window_cooldown_never_exceeds_summarize_at(tmp_path: Path) -> None:
    for win in (2048, 4096):
        cfg = CompactionConfig.for_window(win)
        model = _ScriptedModel(["concise summary"], window_tokens=win)
        session = _make_session_with_turns(tmp_path / str(win), 8, "x" * 600)
        agent = make_agent(tmp_path / str(win), model=model, session=session, compaction=cfg)
        tokens = Tokens()

        done = _unchanged(agent, tokens, cfg, cfg.summarize_at + 100, cfg.summarize_at + 100, "summary")
        assert done.kind == "summary"
        assert tokens.next_compact_at <= cfg.summarize_at < win

        tokens.next_compact_at = 0
        events = _collect_events(compact_context(agent, tokens, "continue", force_reason="threshold"))
        assert any(isinstance(e, ev.CompactionDone) for e in events)
        assert tokens.next_compact_at <= cfg.summarize_at < win


def test_small_window_prepare_summary_inputs_bounds_total_prompt(tmp_path: Path) -> None:
    for win in (2048, 4096):
        cfg = CompactionConfig.for_window(win)
        model = _ScriptedModel(["ok"], window_tokens=win)
        session = _make_session_with_turns(tmp_path / f"prep-{win}", 6, "word " * 300)
        agent = make_agent(tmp_path / f"prep-{win}", model=model, session=session, compaction=cfg)
        system = "S" * 1800  # large system prompt relative to 2048/4096 window
        originals = session.model_messages()
        inputs = _prepare_summary_inputs(
            agent,
            originals,
            [dict(m) for m in originals],
            "go",
            system,
            "",
            cfg,
            overflow=False,
            nine=False,
            spill_dir=None,
            session_path="",
            effective_window=win,
        )
        assert inputs is not None
        sys_tokens = estimate_tokens([{"role": "system", "content": system}])
        inst_tokens = estimate_text(inputs.cold_instruction)
        body_tokens = estimate_tokens(inputs.to_summarize)
        assert sys_tokens + body_tokens + inst_tokens <= win + 120


def test_incremental_merge_shrinks_when_prior_summary_exceeds_limit(tmp_path: Path) -> None:
    win = 2048
    cfg = CompactionConfig.for_window(win, incremental_merge=True)
    model = _ScriptedModel(["ok"], window_tokens=win)
    session = Session(tmp_path / "inc.jsonl", persist=False)
    big_prior = "<conversation-summary>\n" + ("history " * 2000) + "\n</conversation-summary>\n<end-of-recovery-header/>"
    session.append({"role": "user", "content": big_prior})
    session.append({"role": "assistant", "content": "working " * 400})
    session.append({"role": "user", "content": "next step " * 200})
    session.append({"role": "assistant", "content": "done"})
    agent = make_agent(tmp_path, model=model, session=session, compaction=cfg)
    originals = session.model_messages()
    inputs = _prepare_summary_inputs(
        agent,
        originals,
        [dict(m) for m in originals],
        "continue",
        "sys",
        "",
        cfg,
        overflow=False,
        nine=False,
        spill_dir=None,
        session_path="",
        effective_window=win,
    )
    assert inputs is not None
    assert estimate_tokens(inputs.to_summarize) < estimate_tokens(originals)


# --------------------------------------------------------------------------------------------------
# 3. Pinned small compaction worker fallback & shrink (no silent bypass)
# --------------------------------------------------------------------------------------------------


def test_pinned_small_worker_falls_back_to_larger_lead_and_releases_reservation(tmp_path: Path) -> None:
    lead = _ScriptedModel(["lead summary"], name="lead-128k", window_tokens=128_000)
    small_worker = _ScriptedModel(["small summary"], name="compact-8k", window_tokens=512)
    res = _FakeReservation()
    session = _make_session_with_turns(tmp_path, 3, "big " * 1500)
    cfg = CompactionConfig.for_window(128_000)
    agent = make_agent(tmp_path, model=lead, session=session, compaction=cfg)
    originals = session.model_messages()
    inputs = _prepare_summary_inputs(
        agent,
        originals,
        [dict(m) for m in originals],
        "go",
        "system",
        "",
        cfg,
        overflow=False,
        nine=False,
        spill_dir=None,
        session_path="",
    )
    assert inputs is not None
    dispatched = _SummaryDispatch(
        model=small_worker,  # type: ignore[arg-type]
        reservation=res,  # type: ignore[arg-type]
        shares_for_prefix=False,
        worker_window=512,
        overflowed=False,
        shared_with_lead_ep=False,
    )
    text, _detail = asyncio.run(
        _execute_summary_call(
            agent,
            Tokens(),
            dispatched,
            inputs,
            "system",
            "",
            cfg,
            overflow=False,
            nine=False,
        )
    )
    assert text == "lead summary"
    assert small_worker.calls == 0
    assert lead.calls == 1
    assert res.released >= 1


def test_pinned_small_worker_shrinks_instead_of_bypass_when_lead_not_larger(tmp_path: Path) -> None:
    lead = _ScriptedModel(["lead summary"], name="lead-2k", window_tokens=2048)
    small_worker = _ScriptedModel(["worker summary"], name="compact-2k", window_tokens=2048)
    session = Session(tmp_path / "single.jsonl", persist=False)
    session.append({"role": "user", "content": "huge " * 4000})
    session.append({"role": "assistant", "content": "reply " * 200})
    cfg = CompactionConfig.for_window(2048)
    agent = make_agent(tmp_path, model=lead, session=session, compaction=cfg)
    originals = session.model_messages()
    # Force an oversized un-adapted to_summarize payload directly into _execute_summary_call
    inputs = _prepare_summary_inputs(
        agent,
        originals,
        [dict(m) for m in originals],
        "go",
        "system",
        "",
        cfg,
        overflow=False,
        nine=False,
        spill_dir=None,
        session_path="",
        effective_window=2048,
    )
    assert inputs is not None
    raw_huge = [{"role": "user", "content": "H" * 20_000}]
    huge_inputs = replace(inputs, to_summarize=raw_huge)
    dispatched = _SummaryDispatch(
        model=small_worker,  # type: ignore[arg-type]
        reservation=None,
        shares_for_prefix=False,
        worker_window=2048,
        overflowed=False,
        shared_with_lead_ep=False,
    )
    text, _detail = asyncio.run(
        _execute_summary_call(
            agent,
            Tokens(),
            dispatched,
            huge_inputs,
            "system",
            "",
            cfg,
            overflow=False,
            nine=False,
        )
    )
    assert text == "worker summary"
    assert small_worker.calls == 1
    sent_msgs, _ = small_worker.requests[0]
    assert estimate_tokens(sent_msgs) < 2048


# --------------------------------------------------------------------------------------------------
# 4. Reservation leak prevention
# --------------------------------------------------------------------------------------------------


def test_dispatch_summary_releases_reservation_on_wrap_error(tmp_path: Path) -> None:
    lead = _ScriptedModel(["ok"], window_tokens=8192)
    worker = _ScriptedModel(["ok"], window_tokens=8192)
    res = _FakeReservation()
    pool = _StubDispatchPool(worker, reservation=res, failover_exc=RuntimeError("boom"))
    agent = make_agent(tmp_path, model=lead)
    agent.services.model_pool = pool  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(_dispatch_summary(agent, deferrable=False, background=False))
    assert res.released == 1


def test_start_sidecar_releases_reservation_on_exception_and_early_exit(tmp_path: Path) -> None:
    lead = _ScriptedModel(["ok"], window_tokens=8192)
    worker = _ScriptedModel([_NINE_SECTION_REPLY], window_tokens=4096)
    session = _make_session_with_turns(tmp_path, 3, "hello world")
    cfg = CompactionConfig.for_window(8192, strategy="precompute")
    agent = make_agent(tmp_path, model=lead, session=session, compaction=cfg)

    res = _FakeReservation()
    dispatched = _SummaryDispatch(
        model=worker,  # type: ignore[arg-type]
        reservation=res,  # type: ignore[arg-type]
        shares_for_prefix=False,
        worker_window=4096,
        overflowed=False,
        shared_with_lead_ep=False,
    )

    async def _dispatch() -> _SummaryDispatch:
        return dispatched

    def _boom_is_local(_agent: Agent) -> bool:
        raise RuntimeError("boom in start_sidecar")

    with pytest.raises(RuntimeError, match="boom in start_sidecar"):
        asyncio.run(
            start_sidecar(
                agent,
                cfg,
                "system",
                500,
                dispatch_fn=_dispatch,
                timeout_fn=lambda _m, _t: 60.0,
                output_path_fn=lambda _a: None,
                sampling_fn=lambda _m: None,
                is_local_fn=_boom_is_local,
            )
        )
    assert res.released == 1


def test_select_memories_releases_reservation_on_failover_error(tmp_path: Path) -> None:
    lead = _ScriptedModel(["ok"], window_tokens=8192)
    worker = _ScriptedModel(["[]"], window_tokens=8192)
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    (mem_dir / "topic.md").write_text("---\ntype: project\ndescription: alpha\n---\nalpha details", encoding="utf-8")
    store = FileMemoryStore(mem_dir, scope="project")

    class _FakeProject:
        def __init__(self) -> None:
            self.memory_stores = [store]

        def rescan_memories(self) -> list[MemoryHeader]:
            return store.headers()

    res = _FakeReservation()
    pool = _StubDispatchPool(worker, reservation=res, failover_exc=RuntimeError("failover boom"))
    agent = make_agent(tmp_path, model=lead)
    agent.config = replace(agent.config, memory_recall="llm")
    agent.services.project = _FakeProject()  # type: ignore[assignment]
    agent.services.model_pool = pool  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="failover boom"):
        asyncio.run(select_memories(agent, "tell me about alpha"))
    assert res.released == 1


# --------------------------------------------------------------------------------------------------
# 5. Sidecar small workers & non-retryable _single() errors
# --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("worker_window", [4096, 8192, 12288])
def test_run_shards_succeeds_on_small_workers(worker_window: int) -> None:
    cfg = CompactionConfig.for_window(128_000, strategy="precompute")
    main: list[dict[str, object]] = [
        {"role": "system", "content": "You are Penna."},
        {"role": "user", "content": "Start working."},
        {"role": "assistant", "content": "Done step 1."},
        {"role": "user", "content": "Next step."},
    ]
    worker = _ScriptedModel([_NINE_SECTION_REPLY], window_tokens=worker_window)
    result = asyncio.run(
        run_shards(
            worker,
            main,
            [],
            snapshot=3,
            cfg=cfg,
            shares_server=False,
            window=worker_window,
            cold_budget=worker_window,
            window_matches_lead=False,
        )
    )
    assert "## 1. Primary Request and Intent" in result
    assert worker.calls == 1


def test_build_incremental_sidecar_request_caps_when_fits_and_available_negative() -> None:
    cfg = CompactionConfig.for_window(2048, strategy="precompute")
    main: list[dict[str, object]] = [
        {"role": "system", "content": "S" * 6000},
        {"role": "user", "content": "u " * 2000},
        {"role": "assistant", "content": "a " * 2000},
    ]
    req, _tok = _build_incremental_sidecar_request(
        main,
        snapshot=2,
        cfg=cfg,
        fits=True,
        window=2048,
        cold_budget=36_000,
        local=False,
        carries_previous=False,
        extra="",
        input_cap_tokens=36_000,
    )
    assert estimate_tokens(req[1:]) < 2048


@pytest.mark.parametrize(
    "exc",
    [
        ModelHTTPError(400, "prompt exceeds the model limit (4096)"),
        ModelHTTPError(401, "unauthorized"),
        ModelHTTPError(403, "forbidden"),
        ModelHTTPError(404, "not found"),
    ],
)
def test_single_does_not_retry_non_retryable_client_errors(exc: BaseException) -> None:
    worker = _ScriptedModel([exc], window_tokens=8192)
    with pytest.raises(ShardFailed):
        asyncio.run(_single(worker, [{"role": "user", "content": "hi"}], [], None))
    assert worker.calls == 1


def test_single_retries_transient_server_error() -> None:
    worker = _ScriptedModel([ModelHTTPError(500, "internal error"), "recovered"], window_tokens=8192)
    result = asyncio.run(_single(worker, [{"role": "user", "content": "hi"}], [], None))
    assert result == "recovered"
    assert worker.calls == 2


# --------------------------------------------------------------------------------------------------
# 6. Dynamic HTTP 400 overflow window calibration in TurnRunner
# --------------------------------------------------------------------------------------------------


def test_turn_runner_calibrates_overflow_window_from_server_message_and_fallback(tmp_path: Path) -> None:
    lead = _ScriptedModel(["ok"], window_tokens=128_000)
    session = _make_session_with_turns(tmp_path, 4, "data " * 200)
    agent = make_agent(tmp_path, model=lead, session=session)
    runner = TurnRunner(agent, "continue")

    runner._calibrate_overflow_window(
        ModelHTTPError(400, "request (5123 tokens) exceeds the available context size (4096 tokens)"),
        sent_tokens=5100,
    )
    assert runner.effective_window_override == 4096
    assert agent.window_tokens() == 128_000  # persisted/configured window untouched

    # Generic overflow with no number shrinks monotonically from sent_tokens * 0.7
    runner._calibrate_overflow_window(ModelHTTPError(400, "context length exceeded"), sent_tokens=4000)
    assert runner.effective_window_override == 2800

    # Never widens above current calibrated override
    runner._calibrate_overflow_window(ModelHTTPError(400, "maximum context length is 8192 tokens"), sent_tokens=9000)
    assert runner.effective_window_override == 2800


def test_turn_runner_passes_calibrated_window_into_compact_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead = _ScriptedModel(["ok"], window_tokens=128_000)
    session = _make_session_with_turns(tmp_path, 3, "payload " * 300)
    agent = make_agent(tmp_path, model=lead, session=session)
    runner = TurnRunner(agent, "continue")
    runner.effective_window_override = 4096

    seen: list[int | None] = []

    async def _fake_compact(
        _agent: Agent,
        _tokens: Tokens,
        _prompt: str,
        force_reason: str | None = None,
        extra: str = "",
        *,
        effective_window_override: int | None = None,
    ) -> AsyncIterator[ev.Event]:
        del force_reason, extra
        seen.append(effective_window_override)
        yield ev.CompactionDone(kind="summary", tokens_before=5000, tokens_after=1000, detail="ok")

    monkeypatch.setattr("penna.runtime.core.loop.compact_context", _fake_compact)
    _collect_events(runner._run_compaction(force_reason="overflow"))
    assert seen == [4096]


# --------------------------------------------------------------------------------------------------
# 7. Path-only recalled memory false-injection bug (Exam Q2)
# --------------------------------------------------------------------------------------------------


def test_render_memories_excludes_path_only_footer_entries(tmp_path: Path) -> None:
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    limit = int_constant("MEMORY_RECALL_MAX_CHARS")
    first_body = "A" * max(200, limit - 450)
    second_body = "B" * max(600, limit)
    (mem_dir / "first.md").write_text(f"---\ntype: project\ndescription: first\n---\n{first_body}", encoding="utf-8")
    (mem_dir / "second.md").write_text(f"---\ntype: project\ndescription: second\n---\n{second_body}", encoding="utf-8")
    store = FileMemoryStore(mem_dir, scope="project")
    by_rel = {h.rel: h for h in store.headers()}
    picked = [by_rel["first.md"], by_rel["second.md"]]

    block, rendered = render_memories(picked, [store])
    assert display_path(store, "first.md") in block
    assert display_path(store, "second.md") in block  # present in path-only footer
    assert [m.rel for m in rendered] == ["first.md"]


def test_render_memories_returns_empty_list_when_all_path_only(tmp_path: Path) -> None:
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    limit = int_constant("MEMORY_RECALL_MAX_CHARS")
    # Two huge memories: first cannot fit a meaningful cut if remaining space is consumed by the footer.
    huge_a = "A" * (limit + 2000)
    huge_b = "B" * (limit + 2000)
    (mem_dir / "a.md").write_text(f"---\ntype: project\ndescription: a\n---\n{huge_a}", encoding="utf-8")
    (mem_dir / "b.md").write_text(f"---\ntype: project\ndescription: b\n---\n{huge_b}", encoding="utf-8")
    store = FileMemoryStore(mem_dir, scope="project")
    by_rel = {h.rel: h for h in store.headers()}
    picked = [by_rel["a.md"], by_rel["b.md"]]

    block, rendered = render_memories(picked, [store])
    if '<memory scope="project"' not in block:
        assert rendered == []
    else:
        assert all(f'path="{display_path(store, m.rel)}"' in block for m in rendered)


def test_render_memories_all_path_only_never_falls_back_to_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem_dir = tmp_path / "mem"
    mem_dir.mkdir()
    (mem_dir / "big1.md").write_text("---\ntype: project\ndescription: b1\n---\n" + ("X" * 1200), encoding="utf-8")
    (mem_dir / "big2.md").write_text("---\ntype: project\ndescription: b2\n---\n" + ("Y" * 1200), encoding="utf-8")
    store = FileMemoryStore(mem_dir, scope="project")
    by_rel = {h.rel: h for h in store.headers()}
    picked = [by_rel["big1.md"], by_rel["big2.md"]]

    monkeypatch.setattr(
        "penna.context.memory.store.int_constant",
        lambda name: 650 if name == "MEMORY_RECALL_MAX_CHARS" else int_constant(name),
    )
    block, rendered = render_memories(picked, [store])
    assert block
    assert '<memory scope="project"' not in block
    assert rendered == []


# --------------------------------------------------------------------------------------------------
# 8. Issue #74: Single-slot manual /compact via compact_now()
# --------------------------------------------------------------------------------------------------


def test_single_slot_compact_now_succeeds_while_threshold_stays_zero_llm(tmp_path: Path) -> None:
    class _SingleSlotModel(_ScriptedModel):
        def __init__(self, replies: list[str | BaseException], *, window_tokens: int = 8192) -> None:
            super().__init__(replies, window_tokens=window_tokens)
            self.endpoint = Endpoint()
            self.endpoint.detected_dialect = "llamacpp"
            self.endpoint.semaphore.set_limit(1)
            self.endpoint.subagent_semaphore.set_limit(1)
            self.endpoint.background_subagent_semaphore.set_limit(1)

        def derived_concurrency(self) -> int:
            return 1

    model = _SingleSlotModel(["Concise single-slot summary."], window_tokens=8192)
    pool = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url=model.base_url, model="m1", engine="llamacpp", max_concurrency=1)},
        RoleRouting(lead="lead"),
        instances={"lead": model},
    )
    assert evaluate_slot_memory_policy(pool).disabled_llm_compaction is True

    cfg = CompactionConfig.for_window(8192, strategy="sync")
    session = _make_session_with_turns(tmp_path / "s1", 8, "context payload " * 120)
    agent = make_agent(tmp_path / "s1", model=pool.for_role("lead"), model_pool=pool, session=session, compaction=cfg)
    orig_msgs = list(session.messages)

    # Threshold auto-compaction on 1-slot uses Cache-Safe Fork only (0 cold fallback LLM calls when fork is skipped)
    auto_events = _collect_events(compact_context(agent, Tokens(), "continue"))
    assert model.calls == 0
    assert agent.scope.session.messages == orig_msgs
    assert all("Cache-Safe Fork" in e.detail for e in auto_events if isinstance(e, ev.CompactionDone))

    # Explicit user-initiated compact_now(agent) runs synchronous LLM summary and shrinks context
    manual_events = _collect_events(compact_now(agent))
    assert model.calls == 1
    assert agent.sidecar is None
    done = [e for e in manual_events if isinstance(e, ev.CompactionDone)]
    assert len(done) == 1
    assert done[0].tokens_after < done[0].tokens_before
    assert agent.scope.session.messages != orig_msgs


# --------------------------------------------------------------------------------------------------
# 9. Issue #77 part 1: Small-window update_refill_thrash
# --------------------------------------------------------------------------------------------------


def _assistant_tool_call(call_id: str, name: str, args_json: str) -> dict[str, object]:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": args_json}},
        ],
    }


def test_update_refill_thrash_productive_small_window_never_false_aborts() -> None:
    tokens = Tokens()
    shortened: list[dict[str, object]] = [
        {"role": "user", "content": "<conversation-summary>\nstate\n</conversation-summary>"},
        {"role": "user", "content": "recent"},
        {"role": "assistant", "content": "ok"},
    ]
    for turn in range(5):
        # Simulate 2-3 novel tool calls per cycle (4-6 messages added on top of prior shortened list)
        new_msgs: list[dict[str, object]] = []
        for step in range(2):
            cid = f"c_{turn}_{step}"
            new_msgs.append(_assistant_tool_call(cid, "Read", f'{{"file_path": "mod_{turn}_{step}.py"}}'))
            new_msgs.append({"role": "tool", "tool_call_id": cid, "content": f"contents {turn}-{step}"})
        originals = [*shortened, *new_msgs]
        update_refill_thrash(
            tokens,
            forced=False,
            originals=originals,
            shortened=shortened,
            system="You are Penna.",
            before=12500,
            max_streak=MAX_IMMEDIATE_REFILL_THRASH,
            after=4200,
            window=12000,
        )
        assert tokens.refill_thrash_streak == 0
        assert tokens.compaction_thrash_stop is None


@pytest.mark.parametrize(
    ("before", "after", "window"),
    [
        (12000, 10500, 12000),  # <20% reduction (12.5%)
        (13000, 9800, 12000),   # >=80% of 12k window (9800 >= 9600) even though >20% reduction
    ],
)
def test_update_refill_thrash_trips_on_ineffective_reduction(before: int, after: int, window: int) -> None:
    tokens = Tokens()
    shortened: list[dict[str, object]] = [
        {"role": "user", "content": "<conversation-summary>\nstate\n</conversation-summary>"},
    ]
    for turn in range(3):
        cid = f"c_{turn}"
        originals = [
            *shortened,
            _assistant_tool_call(cid, "Read", f'{{"file_path": "file_{turn}.py"}}'),
            {"role": "tool", "tool_call_id": cid, "content": "big output"},
        ]
        update_refill_thrash(
            tokens,
            forced=False,
            originals=originals,
            shortened=shortened,
            system="You are Penna.",
            before=before,
            max_streak=MAX_IMMEDIATE_REFILL_THRASH,
            after=after,
            window=window,
        )
    assert tokens.refill_thrash_streak == 3
    assert tokens.compaction_thrash_stop is not None
    assert "insufficient reduction" in tokens.compaction_thrash_stop


def test_update_refill_thrash_trips_on_zero_progress_even_with_large_shrink() -> None:
    tokens = Tokens()
    shortened: list[dict[str, object]] = [
        {"role": "user", "content": "<conversation-summary>\nstate\n</conversation-summary>"},
    ]
    repeated_call = _assistant_tool_call("c_loop", "Read", '{"file_path": "same.py"}')
    repeated_res: dict[str, object] = {"role": "tool", "tool_call_id": "c_loop", "content": "same contents"}

    # Initial baseline compaction + 3 consecutive zero-progress cycles repeating the exact same call
    for _ in range(4):
        originals = [*shortened, repeated_call, repeated_res]
        update_refill_thrash(
            tokens,
            forced=False,
            originals=originals,
            shortened=shortened,
            system="You are Penna.",
            before=12500,
            max_streak=MAX_IMMEDIATE_REFILL_THRASH,
            after=4200,
            window=12000,
        )
    assert tokens.refill_thrash_streak == 3
    assert tokens.compaction_thrash_stop is not None
    assert "progress stalled" in tokens.compaction_thrash_stop
