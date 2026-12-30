"""Regression tests for issue #62: KV cache protection on shared local endpoints and eviction attribution."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from penna.context.compact import CompactionConfig, estimate_tokens
from penna.context.memory.extract import MemoryExtractor, consolidate_project_store
from penna.context.memory.store import FileMemoryStore
from penna.model.dialect import DIALECTS
from penna.model.dispatch import (
    SHARED_KV_MEMORY_WARNING,
    evaluate_slot_memory_policy,
)
from penna.model.endpoint import Endpoint
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.runtime.core.compaction import Env, Pass, Tokens, ToolOutputClearer
from penna.runtime.core.compaction_sidecar import can_run_concurrent_sidecar
from penna.runtime.core.loop import query
from penna.trace.diagnostics import CacheAttributionReport, analyze_cache
from penna.trace.recorder import Trace
from penna.utils import events as ev
from tests.agent_factory import make_agent
from tests.fake import FakeModel, text


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:12]


class _DialectFakeModel(FakeModel):
    def __init__(
        self,
        *,
        engine: str,
        limit: int,
        base_url: str,
        turns: list[list[ev.Event]] | None = None,
        name: str = "fake-local",
    ) -> None:
        super().__init__(*(turns if turns is not None else [text("done")]))
        self.name = name
        self.base_url = base_url
        self.dialect = DIALECTS[engine]
        self.endpoint = Endpoint()
        self.endpoint.detected_dialect = engine
        self.endpoint.semaphore.set_limit(limit)
        self.endpoint.subagent_semaphore.set_limit(limit)
        self.endpoint.background_subagent_semaphore.set_limit(max(1, limit - 1))

    def derived_concurrency(self) -> int:
        return self.endpoint.semaphore.limit

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        *,
        sampling: object = None,
        output_schema: object = None,
    ) -> AsyncIterator[ev.Event]:
        async for event in super().stream(messages, tools):
            yield event


class _FixedDispatch:
    def __init__(self, *, shared_with_lead_ep: bool, endpoint: Endpoint | None) -> None:
        self.shared_with_lead_ep = shared_with_lead_ep
        self.reservation = endpoint.reserve() if endpoint is not None else None


@pytest.mark.parametrize("engine", ["llamacpp", "ollama", "lmstudio"])
def test_dialect_kv_isolated_slots_false_for_shared_local_engines(engine: str) -> None:
    assert DIALECTS[engine].kv_isolated_slots is False


@pytest.mark.parametrize("engine", ["vllm", "sglang", "generic"])
def test_dialect_kv_isolated_slots_true_for_continuous_batching_and_generic(engine: str) -> None:
    assert DIALECTS[engine].kv_isolated_slots is True


@pytest.mark.parametrize("engine", ["llamacpp", "ollama", "lmstudio"])
def test_slot_memory_policy_protects_shared_kv_on_multi_slot_local_endpoint(engine: str) -> None:
    lead = _DialectFakeModel(engine=engine, limit=2, base_url="http://127.0.0.1:18100/v1")
    pool = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url=lead.base_url, model="m1", engine=engine, max_concurrency=2)},
        RoleRouting(lead="lead"),
        instances={"lead": lead},  # type: ignore[dict-item]
    )

    auto_policy = evaluate_slot_memory_policy(pool, memory_recall="auto", memory_extraction=True)
    assert auto_policy.total_slots == 2
    assert auto_policy.single_slot_limited is False
    assert auto_policy.shared_kv_protected is True
    assert auto_policy.resolved_recall == "keyword"
    assert auto_policy.disabled_turn_batch_extraction is True
    assert auto_policy.disabled_memory_extraction is False
    assert auto_policy.warning == SHARED_KV_MEMORY_WARNING

    explicit_llm = evaluate_slot_memory_policy(pool, memory_recall="llm", memory_extraction=False)
    assert explicit_llm.shared_kv_protected is True
    assert explicit_llm.resolved_recall == "llm"
    assert explicit_llm.disabled_llm_recall is False
    assert explicit_llm.warning == ""


def test_slot_memory_policy_restores_llm_recall_with_separate_aux_node_or_vllm() -> None:
    lead = _DialectFakeModel(engine="llamacpp", limit=2, base_url="http://127.0.0.1:18101/v1")
    tier2 = _DialectFakeModel(engine="llamacpp", limit=1, base_url="http://127.0.0.1:18102/v1", name="aux")
    pool_split = ModelPool(
        {
            "lead": ModelNodeConfig(
                name="lead", base_url=lead.base_url, model="m1", engine="llamacpp",
                max_concurrency=2, tier="tier2",
            ),
            "aux": ModelNodeConfig(
                name="aux", base_url=tier2.base_url, model="m2", engine="llamacpp",
                max_concurrency=1, tier="tier1",
            ),
        },
        RoleRouting(lead="lead", memory="aux"),
        instances={"lead": lead, "aux": tier2},  # type: ignore[dict-item]
    )
    split_policy = evaluate_slot_memory_policy(pool_split, memory_recall="auto", memory_extraction=True)
    assert split_policy.shared_kv_protected is False
    assert split_policy.resolved_recall == "llm"
    assert split_policy.disabled_turn_batch_extraction is False
    assert split_policy.warning == ""

    # Pinning the first-class memory role to an isolated endpoint restores both LLM recall and turn_batch extraction.
    pool_memory_only = ModelPool(
        {
            "lead": ModelNodeConfig(name="lead", base_url=lead.base_url, model="m1", engine="llamacpp", max_concurrency=2),
            "aux": ModelNodeConfig(name="aux", base_url=tier2.base_url, model="m2", engine="llamacpp", max_concurrency=1),
        },
        RoleRouting(lead="lead", memory="aux"),
        instances={"lead": lead, "aux": tier2},  # type: ignore[dict-item]
    )
    mem_only_policy = evaluate_slot_memory_policy(pool_memory_only, memory_recall="auto", memory_extraction=True)
    assert mem_only_policy.resolved_recall == "llm"
    assert mem_only_policy.disabled_turn_batch_extraction is False
    assert mem_only_policy.shared_kv_protected is False
    assert mem_only_policy.warning == ""

    vllm = _DialectFakeModel(engine="vllm", limit=2, base_url="http://127.0.0.1:18103/v1")
    pool_vllm = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url=vllm.base_url, model="m1", engine="vllm", max_concurrency=2)},
        RoleRouting(lead="lead"),
        instances={"lead": vllm},  # type: ignore[dict-item]
    )
    vllm_policy = evaluate_slot_memory_policy(pool_vllm, memory_recall="auto", memory_extraction=True)
    assert vllm_policy.shared_kv_protected is False
    assert vllm_policy.resolved_recall == "llm"
    assert vllm_policy.disabled_turn_batch_extraction is False
    assert vllm_policy.warning == ""


def test_can_run_concurrent_sidecar_blocks_shared_local_kv_and_allows_split_or_vllm(tmp_path: Path) -> None:
    lead_local = _DialectFakeModel(engine="llamacpp", limit=2, base_url="http://127.0.0.1:18110/v1")
    compact_node = _DialectFakeModel(engine="llamacpp", limit=2, base_url="http://127.0.0.1:18111/v1", name="compact")
    pool_local = ModelPool(
        {
            "lead": ModelNodeConfig(name="lead", base_url=lead_local.base_url, model="m1", engine="llamacpp", max_concurrency=2),
            "compact": ModelNodeConfig(name="compact", base_url=compact_node.base_url, model="m2", engine="llamacpp", max_concurrency=2),
        },
        RoleRouting(lead="lead", compact="compact"),
        instances={"lead": lead_local, "compact": compact_node},  # type: ignore[dict-item]
    )
    agent_local = make_agent(tmp_path, pool_local.for_role("lead"), model_pool=pool_local)

    shared_dispatch = _FixedDispatch(shared_with_lead_ep=True, endpoint=lead_local.endpoint)
    try:
        assert can_run_concurrent_sidecar(agent_local, shared_dispatch) is False
    finally:
        assert shared_dispatch.reservation is not None
        shared_dispatch.reservation.release()

    split_dispatch = _FixedDispatch(shared_with_lead_ep=False, endpoint=compact_node.endpoint)
    try:
        assert can_run_concurrent_sidecar(agent_local, split_dispatch) is True
    finally:
        assert split_dispatch.reservation is not None
        split_dispatch.reservation.release()

    vllm = _DialectFakeModel(engine="vllm", limit=2, base_url="http://127.0.0.1:18112/v1")
    pool_vllm = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url=vllm.base_url, model="m1", engine="vllm", max_concurrency=2)},
        RoleRouting(lead="lead"),
        instances={"lead": vllm},  # type: ignore[dict-item]
    )
    agent_vllm = make_agent(tmp_path, pool_vllm.for_role("lead"), model_pool=pool_vllm)
    vllm_dispatch = _FixedDispatch(shared_with_lead_ep=True, endpoint=vllm.endpoint)
    try:
        assert can_run_concurrent_sidecar(agent_vllm, vllm_dispatch) is True
    finally:
        assert vllm_dispatch.reservation is not None
        vllm_dispatch.reservation.release()


@pytest.mark.asyncio
async def test_stage1_tool_output_clearer_preserves_frozen_system_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = FakeModel(text("ok"))
    agent = make_agent(tmp_path, model)
    prompt_before = agent.system_prompt()
    refresh_calls = 0

    orig_refresh = agent.refresh_system_prompt

    def _counting_refresh() -> None:
        nonlocal refresh_calls
        refresh_calls += 1
        orig_refresh()

    monkeypatch.setattr(agent, "refresh_system_prompt", _counting_refresh)

    session = agent.scope.session
    big = "x" * 20_000
    for i in range(8):
        cid = f"call-{i}"
        session.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": cid, "type": "function", "function": {"name": "Bash", "arguments": f'{{"command":"echo {i}"}}'}}],
        })
        session.append({"role": "tool", "tool_call_id": cid, "content": big})

    # Simulate MEMORY.md mutating on disk before Stage-1 clearing runs.
    mem_dir = tmp_path / ".penna" / "memories"
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "MEMORY.md").write_text("# Updated Memory\n- new item\n", encoding="utf-8")

    cfg = CompactionConfig(clear_at=1000, summarize_at=120_000, keep_tool_results=1, strategy="sync")
    tokens = Tokens()
    before = estimate_tokens(session.model_messages())
    p = Pass(
        before=before,
        cfg=cfg,
        system=prompt_before,
        reason="threshold",
        forced=False,
        cooldown=0,
        shown_before=before,
        effective_window=128_000,
    )
    env = Env(agent=agent, tokens=tokens, prompt="continue")

    events = [e async for e in ToolOutputClearer().run(p, env)]
    assert any(isinstance(e, ev.CompactionDone) and e.kind == "clear" for e in events)
    assert refresh_calls == 0
    assert agent.system_prompt() == prompt_before


@pytest.mark.asyncio
async def test_memory_extractor_and_consolidator_record_traced_events(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memories"
    mem_dir.mkdir()
    store = FileMemoryStore(scope="project", root=mem_dir)
    (mem_dir / "existing.md").write_text(
        "---\nname: existing\ndescription: old note\ntype: project\n---\n\nInitial detail.\n",
        encoding="utf-8",
    )
    (mem_dir / "dup.md").write_text(
        "---\nname: dup\ndescription: duplicate note\ntype: project\n---\n\nDuplicate detail.\n",
        encoding="utf-8",
    )

    extract_reply = json.dumps({
        "memories": [
            {
                "scope": "project",
                "filename": "new-fact.md",
                "name": "new-fact",
                "description": "architecture rule",
                "type": "project",
                "body": "Always protect the lead KV cache.",
            }
        ]
    })
    consolidate_reply = json.dumps({"updates": [], "deletes": []})

    model_extract = _DialectFakeModel(
        engine="vllm",
        limit=2,
        base_url="http://127.0.0.1:18120/v1",
        turns=[text(extract_reply)],
        name="mem-model",
    )
    model_consolidate = _DialectFakeModel(
        engine="vllm",
        limit=2,
        base_url="http://127.0.0.1:18120/v1",
        turns=[text(consolidate_reply)],
        name="mem-model",
    )
    agent = make_agent(tmp_path, model_extract)
    trace_root = tmp_path / "traces"
    trace = Trace(trace_root)
    trace.root.mkdir(parents=True, exist_ok=True)
    agent.scope.session._trace = trace
    try:
        extractor = MemoryExtractor(enabled=True, turn_batch_turns=1)
        messages: list[dict[str, object]] = [
            {"role": "user", "content": "Remember that we always protect the lead KV cache."},
            {"role": "assistant", "content": "Noted."},
        ]
        res = await extractor.extract(
            messages=messages,
            stores=[store],
            pool=None,
            boundary="pre_compact",
            model_override=model_extract,
            session=agent.scope.session,
        )
        assert "new-fact.md" in res.written_project

        cres = await consolidate_project_store(
            store,
            model=model_consolidate,
            session=agent.scope.session,
        )
        assert cres.skipped_reason == ""
    finally:
        trace.close()

    rows = [json.loads(line) for line in (trace.root / "events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    roles = [row.get("role") for row in rows if row.get("type") == "model_call"]
    assert "memory_extract" in roles
    assert "memory_consolidate" in roles


@pytest.mark.asyncio
async def test_loop_query_skips_turn_batch_extraction_on_shared_kv_local_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduled: list[str] = []

    async def _run_turn(engine: str) -> None:
        fake = _DialectFakeModel(engine=engine, limit=2, base_url="http://127.0.0.1:18130/v1", turns=[text("done")])
        pool = ModelPool(
            {"lead": ModelNodeConfig(name="lead", base_url=fake.base_url, model="m1", engine=engine, max_concurrency=2)},
            RoleRouting(lead="lead"),
            instances={"lead": fake},  # type: ignore[dict-item]
        )
        agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool)
        agent.reconfigure(memory_recall="index_only", memory_select=False, memory_extraction=True)
        monkeypatch.setattr(agent, "schedule_memory_extraction", lambda boundary: scheduled.append(boundary))
        async for _ in query("hello", agent):
            pass

    await _run_turn("llamacpp")
    assert scheduled == []

    await _run_turn("vllm")
    assert scheduled == ["turn_batch"]


def _build_cache_trace(run_dir: Path, events: list[dict[str, object]]) -> Path:
    for sub in ("prompts", "messages", "tools", "outputs"):
        (run_dir / sub).mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps({"schema": 2, "run_id": run_dir.name}), encoding="utf-8")
    body = "\n".join(json.dumps(row) for row in events) + "\n"
    (run_dir / "events.jsonl").write_text(body, encoding="utf-8")
    return run_dir


def test_analyze_cache_attributes_aux_slot_eviction_and_steady_state_metrics(tmp_path: Path) -> None:
    p1 = _sha("sys-v1")
    t1 = _sha("tools-v1")
    m1 = _sha("msg-1")
    m2 = _sha("msg-2")
    shared_url = "http://10.0.0.5:8080/v1"
    other_url = "http://10.0.0.6:8080/v1"

    events: list[dict[str, object]] = [
        # Turn 1: initial (excluded from steady_state_hit_rate and unexpected_busts)
        {
            "seq": 1, "ts": 100.0, "type": "model_call", "agent": "lead", "role": "turn",
            "model": "m", "base_url": shared_url, "prompt_sha": p1, "tools_sha": t1,
            "message_shas": [m1], "duration_s": 2.0,
            "usage": {"prompt_tokens": 1000, "cached_tokens": 0},
        },
        # Turn 2: clean hit (900/1000)
        {
            "seq": 2, "ts": 110.0, "type": "model_call", "agent": "lead", "role": "turn",
            "model": "m", "base_url": shared_url, "prompt_sha": p1, "tools_sha": t1,
            "message_shas": [m1, m2], "duration_s": 2.0,
            "usage": {"prompt_tokens": 1000, "cached_tokens": 900},
        },
        # Interleaved memory_select on shared_url causes Turn 3 drop
        {
            "seq": 3, "ts": 112.0, "type": "model_call", "agent": "lead", "role": "memory_select",
            "model": "m", "base_url": shared_url, "duration_s": 1.0,
            "usage": {"prompt_tokens": 200, "cached_tokens": 0},
        },
        {
            "seq": 4, "ts": 120.0, "type": "model_call", "agent": "lead", "role": "turn",
            "model": "m", "base_url": shared_url, "prompt_sha": p1, "tools_sha": t1,
            "message_shas": [m1, m2], "duration_s": 2.0,
            "usage": {"prompt_tokens": 1000, "cached_tokens": 0},
        },
        # Overlapping compact call starting at exact Turn 4 start (ts 128.0) with seq > Turn 4 seq
        {
            "seq": 5, "ts": 130.0, "type": "model_call", "agent": "lead", "role": "turn",
            "model": "m", "base_url": shared_url, "prompt_sha": p1, "tools_sha": t1,
            "message_shas": [m1, m2], "duration_s": 2.0,
            "usage": {"prompt_tokens": 1000, "cached_tokens": 0},
        },
        {
            "seq": 6, "ts": 140.0, "type": "model_call", "agent": "lead", "role": "compact",
            "model": "m", "base_url": shared_url, "duration_s": 12.0,
            "usage": {"prompt_tokens": 800, "cached_tokens": 0},
        },
        # Turn 5: aux call on DIFFERENT endpoint must stay unexpected_cache_drop
        {
            "seq": 7, "ts": 145.0, "type": "model_call", "agent": "lead", "role": "turn",
            "model": "m", "base_url": shared_url, "prompt_sha": p1, "tools_sha": t1,
            "message_shas": [m1, m2], "duration_s": 1.0,
            "usage": {"prompt_tokens": 1000, "cached_tokens": 800},
        },
        {
            "seq": 8, "ts": 147.0, "type": "model_call", "agent": "lead", "role": "memory_select",
            "model": "m2", "base_url": other_url, "duration_s": 0.5,
            "usage": {"prompt_tokens": 200, "cached_tokens": 0},
        },
        {
            "seq": 9, "ts": 150.0, "type": "model_call", "agent": "lead", "role": "turn",
            "model": "m", "base_url": shared_url, "prompt_sha": p1, "tools_sha": t1,
            "message_shas": [m1, m2], "duration_s": 1.0,
            "usage": {"prompt_tokens": 1000, "cached_tokens": 100},
        },
    ]

    report = analyze_cache(_build_cache_trace(tmp_path / "cache_aux", events))
    assert isinstance(report, CacheAttributionReport)
    assert report.entries[0].causes[0].kind == "initial"
    assert report.entries[1].causes[0].kind == "none"
    assert report.entries[2].causes[0].kind == "aux_slot_eviction"
    assert report.entries[2].causes[0].event_seq == 3
    assert report.entries[2].causes[0].event_type == "memory_select"
    # Turn 4 had prev.cached_tokens == 0 and overlapping compact (seq 6, start=128.0 == curr_start)
    assert report.entries[3].causes[0].kind == "aux_slot_eviction"
    assert report.entries[3].causes[0].event_seq == 6
    assert report.entries[3].causes[0].event_type == "compact"
    # Turn 6 had aux call only on different endpoint -> unexpected_cache_drop
    assert report.entries[5].causes[0].kind == "unexpected_cache_drop"
    # steady_state_hit_rate uses turn_index > 1: (900 + 0 + 0 + 800 + 100) / 5000 = 0.36
    assert report.steady_state_hit_rate == pytest.approx(0.36, abs=1e-4)
    # Unexpected busts on turn_index > 1: Turn 3 (aux), Turn 4 (aux), Turn 6 (unexpected_cache_drop) = 3
    assert report.unexpected_busts == 3


def test_strata_owned_by_detects_as_llamacpp_with_shared_kv_protection() -> None:
    from penna.model.dialect import detect

    detected = detect([{"id": "qwen4-35b-a3b-compact", "owned_by": "strata", "max_model_len": 65536}], {})
    assert detected == "llamacpp"
    assert DIALECTS[detected].kv_isolated_slots is False


@pytest.mark.asyncio
async def test_single_slot_forbids_llm_compaction_summary_and_sidecar_across_modes(tmp_path: Path) -> None:
    from penna.context.memory.store import PENDING_EXTRACT_WAL_NAME
    from penna.runtime.core.compaction import compact_context

    manual_summary = "\n\n".join([
        "## 1. Primary Request and Intent\nAnalyze alpha.",
        "## 6. All user messages\n<all-user-messages>\n<user-message>\nAnalyze alpha.\n</user-message>\n</all-user-messages>",
        "## 8. Work Completed\nReviewed findings on beta.",
    ])
    fake = _DialectFakeModel(
        engine="llamacpp",
        limit=1,
        base_url="http://127.0.0.1:18140/v1",
        turns=[text(manual_summary), text(manual_summary)],
    )
    pool = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url=fake.base_url, model="m1", engine="llamacpp", max_concurrency=1)},
        RoleRouting(lead="lead"),
        instances={"lead": fake},  # type: ignore[dict-item]
    )
    assert evaluate_slot_memory_policy(pool).disabled_llm_compaction is True

    cfg = CompactionConfig(clear_at=100, precompute_at=200, summarize_at=300, keep_recent_turns=1, strategy="precompute")
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, compaction=cfg)
    agent.scope.session.messages = [
        {"role": "user", "content": "Analyze " + ("alpha " * 300)},
        {"role": "assistant", "content": "Findings " + ("beta " * 300)},
        {"role": "user", "content": "Continue"},
    ]
    orig_msgs = list(agent.scope.session.messages)

    # 1. Threshold compaction (precompute strategy) -> no sidecar; without a valid window, fork-only skips cold fallback (0 LLM calls)
    ev_thresh = [e async for e in compact_context(agent, Tokens(), "Continue")]
    assert fake.requests == []
    assert agent.sidecar is None
    assert agent.scope.session.messages == orig_msgs
    assert not any(isinstance(e, ev.SidecarStarted) for e in ev_thresh)
    done_thresh = [e for e in ev_thresh if isinstance(e, ev.CompactionDone)]
    assert len(done_thresh) == 1
    assert "Cache-Safe Fork" in done_thresh[0].detail

    # 2. Manual /compact -> DOES invoke synchronous LLM summarization (1 LLM call, no sidecar)
    ev_manual = [e async for e in compact_context(agent, Tokens(), "Continue", force_reason="manual")]
    assert len(fake.requests) == 1
    assert agent.sidecar is None
    assert not any(isinstance(e, ev.SidecarStarted) for e in ev_manual)
    done_manual = [e for e in ev_manual if isinstance(e, ev.CompactionDone)]
    assert len(done_manual) == 1
    assert done_manual[0].tokens_after < done_manual[0].tokens_before
    assert agent.scope.session.messages != orig_msgs

    # 3. Hard overflow -> 0 LLM calls, deterministic local truncation with Context Pointers
    agent.scope.session.messages = list(orig_msgs)
    ev_overflow = [e async for e in compact_context(agent, Tokens(), "Continue", force_reason="overflow")]
    assert len(fake.requests) == 1  # still only the 1 call from manual /compact
    done_ov = [e for e in ev_overflow if isinstance(e, ev.CompactionDone)]
    assert done_ov and done_ov[-1].tokens_after < done_ov[-1].tokens_before
    assert "單槽模式" in done_ov[-1].detail

    # 4. 1-slot pre_compact memory extraction uses 0 LLM calls and defers to .pending_extract.jsonl WAL
    mem_dir = tmp_path / ".penna" / "memories"
    mem_dir.mkdir(parents=True, exist_ok=True)
    agent.services.permissions.memory_stores = (FileMemoryStore(scope="project", root=mem_dir),)
    agent.config = agent.config.__class__(**{**agent.config.__dict__, "memory_extraction": True, "memory_read_only": False})
    agent.services.memory_extractor.reset(0)
    agent.scope.session.messages = list(orig_msgs)
    [e async for e in compact_context(agent, Tokens(), "Continue", force_reason="overflow")]
    assert len(fake.requests) == 1  # still 0 extra LLM calls
    assert (mem_dir / PENDING_EXTRACT_WAL_NAME).is_file()
