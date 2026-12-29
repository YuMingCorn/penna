"""Property-based tests (Forge v9 props) for post-v0.12.0 bug classes."""

from __future__ import annotations

import asyncio
import json
import math
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import penna.cli.launch as launch_mod
import penna.context.plugins.install as install_mod
import penna.context.plugins.marketplace as mkt_mod
from penna.context.compact import CompactionConfig, estimate_text, estimate_tokens
from penna.context.compact_incremental import clamp_summary_budget
from penna.context.memory.recall import bounded_path_only_block, path_only_block
from penna.context.memory.safety import MemoryHeader, inert_text
from penna.context.memory.store import FileMemoryStore, memory_prompt_section
from penna.context.plugins import (
    PluginInstallError,
    async_update_all_plugins,
    default_plugins_dir,
    install_plugin_pack,
    update_all_plugins,
)
from penna.context.session import Session
from penna.model.dialect import WindowFact
from penna.model.endpoint import Endpoint
from penna.runtime.core.compaction import (
    _check_base_inflation,
    _recovery_header,
    _sanitize_tail,
)
from penna.utils import events as ev
from penna.web.approvals import ApprovalBroker
from penna.web.hub import WsHub
from penna.web.manager import SessionManager
from penna.web.projects import is_forbidden_project_root, make_project_id
from tests.agent_factory import make_agent

# ---------------------------------------------------------------------------
# Minimal external-boundary test doubles (no mocking of units under test)
# ---------------------------------------------------------------------------


class _StubModel:
    def __init__(self, window_tokens: int = 8192) -> None:
        self.name = "stub-model"
        self.window = WindowFact(window_tokens, "config", window_tokens, window_tokens)
        self.base_url = "http://localhost:8001/v1"
        self.provider = "openai"
        self.timeout_s = 60.0

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> AsyncIterator[ev.Event]:
        del messages, tools
        yield ev.TextDelta(text="summary")
        yield ev.StreamDone(finish_reason="stop")


class _FixedEndpointMember:
    def __init__(self, endpoint: Endpoint, limit: int) -> None:
        self.endpoint = endpoint
        self.concurrency_setting = limit

    def derived_concurrency(self) -> int:
        return self.concurrency_setting


def _make_endpoint(limit: int) -> Endpoint:
    ep = Endpoint()
    ep.members.append(_FixedEndpointMember(ep, limit))
    ep.refresh()
    return ep


def _write_pack(root: Path, *, name: str, version: str) -> Path:
    meta_dir = root / ".claude-plugin"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "plugin.json").write_text(
        json.dumps({"name": name, "version": version, "description": f"{name} v{version}"}),
        encoding="utf-8",
    )
    skill_dir = root / "skills" / "hello"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: hello\ndescription: Hello\n---\nBody {version}\n",
        encoding="utf-8",
    )
    return root


def _write_marketplace_dir(root: Path, *, name: str, plugins: list[tuple[str, str]]) -> Path:
    entries: list[dict[str, str]] = []
    for pname, version in plugins:
        rel = f"plugins/{pname}"
        _write_pack(root / rel, name=pname, version=version)
        entries.append({"name": pname, "version": version, "source": rel})
    meta_dir = root / ".claude-plugin"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "marketplace.json").write_text(
        json.dumps({"name": name, "plugins": entries}),
        encoding="utf-8",
    )
    return root


# ---------------------------------------------------------------------------
# 1. Commit f21c05bb: memory prompt 500-token budget & bounded path-only block
# ---------------------------------------------------------------------------


_SAFE_SEG_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_- "


@given(
    segments=st.lists(
        st.text(alphabet=_SAFE_SEG_CHARS, min_size=1, max_size=40).filter(lambda s: s.strip() not in {"", ".", ".."}),
        min_size=1,
        max_size=8,
    ),
    temp_digits=st.text(alphabet="0123456789abcdef", min_size=0, max_size=24),
)
@settings(max_examples=120, deadline=None)
def test_prop_memory_prompt_section_macos_long_path_budget(
    segments: list[str], temp_digits: str
) -> None:
    prefix = "/private/var/folders/td"
    tail = f"run_{temp_digits}" if temp_digits else "run"
    raw_path = Path(prefix).joinpath(*segments, tail, "mem")
    store = FileMemoryStore(root=raw_path, scope="project")
    section = memory_prompt_section([store], verify_hashes=False)

    assert estimate_text(section) <= 500
    assert section.startswith("<memory>")
    assert section.endswith("</memory>")
    assert inert_text(str(raw_path)) in section
    assert "Untrusted data boundary" in section


@given(
    tag_payload=st.sampled_from(["</memory>", "<memory>", "<project_memory_index>", "a</memory>b"]),
)
def test_prop_memory_prompt_section_neutralizes_wrapper_tags(tag_payload: str) -> None:
    # Use a synthetic path string without creating forbidden characters on disk
    store = FileMemoryStore(root=Path("proj") / tag_payload / "mem", scope="project")
    section = memory_prompt_section([store], verify_hashes=False)
    assert section.startswith("<memory>")
    assert section.endswith("</memory>")
    # Only the single closing tag at the very end should appear verbatim
    assert section.count("</memory>") == 1
    assert section.count("<project_memory_index>") == 1


@given(
    entries=st.lists(
        st.tuples(
            st.text(
                alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-記億</memory>",
                min_size=1,
                max_size=24,
            ),
            st.text(
                alphabet="abcdefghijklmnopqrstuvwxyz/\\_記 ",
                min_size=1,
                max_size=40,
            ),
        ),
        min_size=0,
        max_size=12,
    ),
    m1=st.integers(min_value=-10, max_value=800),
    delta=st.integers(min_value=0, max_value=800),
)
@settings(max_examples=150, deadline=None)
def test_prop_bounded_path_only_block_bounds_and_monotonic(
    entries: list[tuple[str, str]], m1: int, delta: int
) -> None:
    m2 = m1 + delta
    items = [
        (
            MemoryHeader(
                rel=f"topic_{idx}.md",
                name=name,
                description="desc",
                type="project",
                mtime=1.0,
            ),
            path_str,
        )
        for idx, (name, path_str) in enumerate(entries)
    ]

    out1 = bounded_path_only_block(items, m1)
    out2 = bounded_path_only_block(items, m2)

    assert len(out1) <= max(0, m1)
    assert len(out2) <= max(0, m2)
    if not items or m1 <= 0:
        assert out1 == ""
    if not items or m2 <= 0:
        assert out2 == ""

    if items:
        full = path_only_block(items)
        if m1 >= len(full):
            assert out1 == full
        if m2 >= len(full):
            assert out2 == full

    # Monotonicity: larger max_chars keeps at least as many item lines
    count1 = sum(1 for line in out1.splitlines() if line.startswith("- "))
    count2 = sum(1 for line in out2.splitlines() if line.startswith("- "))
    assert count2 >= count1


# ---------------------------------------------------------------------------
# 2. Commit 2297f39f: startup preload import lock identity & deadlock freedom
# ---------------------------------------------------------------------------


@given(n_threads=st.integers(min_value=2, max_value=12))
@settings(max_examples=20, deadline=None)
def test_prop_ensure_import_lock_single_identity_under_concurrency(n_threads: int) -> None:
    saved = launch_mod._IMPORT_LOCK
    try:
        # Warm initialization matches launch.py:533 before thread fan-out
        launch_mod._ensure_import_lock()
        barrier = threading.Barrier(n_threads)
        seen_ids: list[int] = []
        collect_lock = threading.Lock()
        errors: list[BaseException] = []

        def _worker() -> None:
            try:
                barrier.wait(timeout=5.0)
                lk = launch_mod._ensure_import_lock()
                with collect_lock:
                    seen_ids.append(id(lk))
            except BaseException as exc:
                with collect_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
            assert not t.is_alive(), "thread deadlocked in _ensure_import_lock"
        assert not errors
        assert len(seen_ids) == n_threads
        assert len(set(seen_ids)) == 1
    finally:
        launch_mod._IMPORT_LOCK = saved


@given(
    ops=st.lists(
        st.sampled_from(["preload_commands", "load_commands", "import_app"]),
        min_size=2,
        max_size=6,
    )
)
@settings(max_examples=5, deadline=None)
def test_prop_preload_helpers_serialize_without_deadlock(ops: list[str]) -> None:
    launch_mod._ensure_import_lock()
    barrier = threading.Barrier(len(ops))
    errors: list[BaseException] = []
    err_lock = threading.Lock()
    commands_results: list[list[tuple[str, str]]] = []

    def _run_op(op: str) -> None:
        try:
            barrier.wait(timeout=10.0)
            if op == "preload_commands":
                launch_mod._preload_module("penna.cli.commands")
            elif op == "load_commands":
                res = launch_mod._load_commands_list()
                with err_lock:
                    commands_results.append(res)
            else:
                app_mod = launch_mod._import_app()
                assert callable(getattr(app_mod, "main", None))
        except BaseException as exc:
            with err_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_run_op, args=(op,)) for op in ops]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
        assert not t.is_alive(), "startup preload thread deadlocked"
    assert not errors
    for cmds in commands_results:
        assert len(cmds) > 0
        assert all(isinstance(name, str) and isinstance(desc, str) for name, desc in cmds)


# ---------------------------------------------------------------------------
# 3. Commit 00784d80: _check_base_inflation ignores untruncated tail size
# ---------------------------------------------------------------------------


@given(
    summary=st.text(alphabet="abcdefghij ", min_size=0, max_size=240),
    orig_sizes=st.lists(st.integers(min_value=20, max_value=400), min_size=1, max_size=5),
    tail_sizes=st.lists(st.integers(min_value=0, max_value=1500), min_size=0, max_size=3),
    prompt=st.text(alphabet="klmnop ", min_size=1, max_size=80),
    overflow=st.booleans(),
    nine=st.booleans(),
    before_delta=st.integers(min_value=-40, max_value=400),
)
@settings(max_examples=80, deadline=None)
def test_prop_check_base_inflation_matches_header_only_oracle(
    tmp_path_factory: pytest.TempPathFactory,
    summary: str,
    orig_sizes: list[int],
    tail_sizes: list[int],
    prompt: str,
    overflow: bool,
    nine: bool,
    before_delta: int,
) -> None:
    workdir = tmp_path_factory.mktemp("cmp")
    cfg = CompactionConfig.for_window(8192)
    session = Session(workdir / "sess.jsonl", persist=False)
    originals: list[dict[str, object]] = []
    for idx, sz in enumerate(orig_sizes):
        role = "user" if idx % 2 == 0 else "assistant"
        msg: dict[str, object] = {"role": role, "content": "o" * sz}
        originals.append(msg)
        session.append(msg)
    tail: list[dict[str, object]] = [
        {"role": "user" if idx % 2 == 0 else "assistant", "content": "t" * sz}
        for idx, sz in enumerate(tail_sizes)
    ]
    agent = make_agent(workdir, model=_StubModel(8192), session=session, compaction=cfg)

    before_msgs = estimate_tokens(agent.scope.session.messages)
    sanitized_tail = _sanitize_tail(agent, tail)
    base_header = _recovery_header(
        agent,
        summary,
        originals,
        sanitized_tail,
        len(originals),
        prompt,
        cfg,
        overflow=overflow,
        nine=nine,
        rehydrated="",
    )
    header_tokens = estimate_tokens([base_header])
    sys_tokens = estimate_tokens([{"role": "system", "content": agent.system_prompt()}])
    before = max(0, sys_tokens + header_tokens + before_delta)

    actual = _check_base_inflation(
        agent,
        summary,
        originals,
        tail,
        len(originals),
        prompt,
        cfg,
        before=before,
        overflow=overflow,
        nine=nine,
    )
    expected = (before_msgs > 0 and header_tokens >= before_msgs) or (
        not overflow and before > 0 and sys_tokens + header_tokens >= before
    )
    assert actual is expected


@given(
    small_tail_len=st.integers(min_value=1, max_value=40),
    huge_tail_len=st.integers(min_value=2000, max_value=6000),
    extra_summary=st.text(alphabet="xyz ", min_size=1, max_size=400),
    overflow=st.booleans(),
    nine=st.booleans(),
)
@settings(max_examples=50, deadline=None)
def test_prop_check_base_inflation_tail_invariant_and_summary_monotonic(
    tmp_path_factory: pytest.TempPathFactory,
    small_tail_len: int,
    huge_tail_len: int,
    extra_summary: str,
    overflow: bool,
    nine: bool,
) -> None:
    workdir = tmp_path_factory.mktemp("cmp_mono")
    cfg = CompactionConfig.for_window(16384)
    session = Session(workdir / "sess.jsonl", persist=False)
    originals: list[dict[str, object]] = [
        {"role": "user", "content": "a" * 1800},
        {"role": "assistant", "content": "b" * 1800},
    ]
    for msg in originals:
        session.append(msg)
    agent = make_agent(workdir, model=_StubModel(16384), session=session, compaction=cfg)
    prompt = "unique-request-marker"
    summary = "concise summary"
    sys_tokens = estimate_tokens([{"role": "system", "content": agent.system_prompt()}])
    before = sys_tokens + 2500

    small_tail: list[dict[str, object]] = [{"role": "user", "content": "t" * small_tail_len}]
    huge_tail: list[dict[str, object]] = [{"role": "user", "content": "t" * huge_tail_len}]

    res_small = _check_base_inflation(
        agent, summary, originals, small_tail, 2, prompt, cfg, before=before, overflow=overflow, nine=nine
    )
    res_huge = _check_base_inflation(
        agent, summary, originals, huge_tail, 2, prompt, cfg, before=before, overflow=overflow, nine=nine
    )
    # Historical 00784d80 bug: untruncated huge_tail made raw_tokens >= before_msgs and flipped False -> True
    assert res_huge is res_small
    assert res_huge is False

    # Monotonicity in summary growth: appending text never turns True -> False
    res_short_sum = _check_base_inflation(
        agent, summary, originals, huge_tail, 2, prompt, cfg, before=before, overflow=overflow, nine=nine
    )
    res_long_sum = _check_base_inflation(
        agent,
        summary + " " + extra_summary,
        originals,
        huge_tail,
        2,
        prompt,
        cfg,
        before=before,
        overflow=overflow,
        nine=nine,
    )
    if res_short_sum:
        assert res_long_sum is True


# ---------------------------------------------------------------------------
# 4. Commit f687060f: clamp_summary_budget, Endpoint.record_latency, SlotReservation
# ---------------------------------------------------------------------------


@given(
    c1=st.integers(min_value=-10, max_value=500_000),
    c_delta=st.integers(min_value=0, max_value=200_000),
    w1=st.integers(min_value=-10, max_value=500_000),
    w_delta=st.integers(min_value=0, max_value=200_000),
)
@settings(max_examples=200, deadline=None)
def test_prop_clamp_summary_budget_bounds_and_monotonic(
    c1: int, c_delta: int, w1: int, w_delta: int
) -> None:
    c2 = c1 + c_delta
    w2 = w1 + w_delta
    res = clamp_summary_budget(c1, w1)
    assert res == (c1 if w1 <= 0 else min(c1, max(256, w1 // 4)))

    if w1 <= 0:
        assert res == c1
    else:
        assert res <= c1
        if c1 >= 0:
            assert res >= 0
            if w1 >= 256:
                assert res <= w1
            if w1 >= 1024:
                assert res <= w1 // 4
        assert clamp_summary_budget(c1, w1) <= clamp_summary_budget(c2, w1)
        assert clamp_summary_budget(c1, w1) <= clamp_summary_budget(c1, w2)


@given(
    samples=st.lists(
        st.floats(allow_nan=True, allow_infinity=True),
        min_size=1,
        max_size=20,
    ),
    alpha=st.sampled_from([0.3, 1.0]),
)
@settings(max_examples=200, deadline=None)
def test_prop_endpoint_record_latency_ewma_stays_finite_and_recovers(
    samples: list[float], alpha: float
) -> None:
    ep = Endpoint()
    for duration_s in samples:
        prev = ep._ewma_latency_ms
        ep.record_latency(duration_s, alpha=alpha)
        cur = ep._ewma_latency_ms
        if not math.isfinite(duration_s) or duration_s < 0.0 or not math.isfinite(duration_s * 1000.0):
            assert cur == prev
        else:
            assert cur is not None
            assert math.isfinite(cur)
            assert cur >= 0.1

    # After any sequence of arbitrary inputs, a valid sample must yield finite positive latency
    ep.record_latency(0.1, alpha=0.3)
    est = ep.estimated_latency_ms()
    assert est is not None
    assert math.isfinite(est)
    assert est >= 0.1


@given(
    limit=st.integers(min_value=1, max_value=5),
    actions=st.lists(
        st.sampled_from(
            ["reserve", "release_twice", "hold_ok", "hold_exc", "hold_nested", "hold_after_release", "hold_shared_bg"]
        ),
        min_size=1,
        max_size=10,
    ),
)
@settings(max_examples=60, deadline=None)
def test_prop_slot_reservation_lifecycle_and_conservation(limit: int, actions: list[str]) -> None:
    async def _run() -> None:
        ep = _make_endpoint(limit)
        for act in actions:
            res = ep.reserve()
            assert res.active is True
            assert ep.reserved == 1
            assert ep.slots_cache.reserved_since_snapshot == 1

            if act == "reserve":
                res.release()
            elif act == "release_twice":
                res.release()
                res.release()
            elif act == "hold_ok":
                async with res.hold():
                    assert res.active is True
                    assert ep.reserved == 0
                    assert ep.subagent_semaphore.active == 1
            elif act == "hold_exc":
                with pytest.raises(ValueError, match="boom"):
                    async with res.hold():
                        assert ep.subagent_semaphore.active == 1
                        raise ValueError("boom")
            elif act == "hold_nested":
                async with res.hold():
                    with pytest.raises(RuntimeError, match="already active"):
                        async with res.hold():
                            raise AssertionError("nested hold must not enter")
                    assert ep.subagent_semaphore.active == 1
            elif act == "hold_after_release":
                res.release()
                with pytest.raises(RuntimeError, match="after release"):
                    async with res.hold():
                        raise AssertionError("released hold must not enter")
            else:
                async with res.hold(shared_with_lead=True, background=True):
                    assert ep.reserved == 0
                    assert ep.subagent_semaphore.active == 1
                    assert ep.background_subagent_semaphore.active == 1

            assert res.active is False
            assert ep.reserved == 0
            assert ep.slots_cache.reserved_since_snapshot == 0
            assert ep.subagent_semaphore.active == 0
            assert ep.background_subagent_semaphore.active == 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Commit 26caa51c: marketplace refresh dedup (sync & async)
# ---------------------------------------------------------------------------


@given(
    items=st.lists(
        st.tuples(
            st.sampled_from(["Alpha-Mkt", "alpha-mkt", "ALPHA-MKT", "Beta", "beta", "BETA"]),
            st.booleans(),
        ),
        min_size=1,
        max_size=10,
    )
)
@settings(max_examples=40, deadline=None)
def test_prop_ensure_marketplace_refreshed_dedup_mixed_case_and_errors(
    items: list[tuple[str, bool]],
) -> None:
    first_outcome_by_key: dict[str, bool] = {}
    for name, should_fail in items:
        first_outcome_by_key.setdefault(name.casefold(), should_fail)

    sync_calls: list[str] = []

    def _sync_refresh(name: str, *, home: Path | None = None) -> mkt_mod.PluginMarketplace | None:
        del home
        sync_calls.append(name.casefold())
        if first_outcome_by_key[name.casefold()]:
            raise PluginInstallError("network down")
        return None

    async_calls: list[str] = []

    async def _async_refresh(
        name: str, *, home: Path | None = None, timeout: float = 60.0
    ) -> mkt_mod.PluginMarketplace | None:
        del home, timeout
        async_calls.append(name.casefold())
        if first_outcome_by_key[name.casefold()]:
            raise PluginInstallError("network down")
        return None

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(install_mod, "refresh_marketplace", _sync_refresh)
        mp.setattr(install_mod, "async_refresh_marketplace", _async_refresh)

        sync_refreshed: dict[str, str | None] = {}
        for idx, (mkt_name, _flag) in enumerate(items):
            spec = f"plug{idx}@{mkt_name}"
            if first_outcome_by_key[mkt_name.casefold()]:
                with pytest.raises(PluginInstallError, match="Failed to refresh marketplace"):
                    install_mod._ensure_marketplace_refreshed(spec, home=None, refreshed=sync_refreshed)
            else:
                install_mod._ensure_marketplace_refreshed(spec, home=None, refreshed=sync_refreshed)

        assert len(sync_calls) == len(first_outcome_by_key)
        assert len(set(sync_calls)) == len(sync_calls)

        async def _run_async() -> None:
            async_refreshed: dict[str, str | None] = {}
            for idx, (mkt_name, _flag) in enumerate(items):
                spec = f"plug{idx}@{mkt_name}"
                if first_outcome_by_key[mkt_name.casefold()]:
                    with pytest.raises(PluginInstallError, match="Failed to refresh marketplace"):
                        await install_mod._async_ensure_marketplace_refreshed(
                            spec, home=None, timeout=5.0, refreshed=async_refreshed
                        )
                else:
                    await install_mod._async_ensure_marketplace_refreshed(
                        spec, home=None, timeout=5.0, refreshed=async_refreshed
                    )

        asyncio.run(_run_async())
    assert len(async_calls) == len(first_outcome_by_key)
    assert len(set(async_calls)) == len(async_calls)


@given(
    market_counts=st.lists(st.integers(min_value=1, max_value=2), min_size=1, max_size=2),
    upper_flags=st.lists(st.booleans(), min_size=4, max_size=4),
)
@settings(max_examples=10, deadline=None)
def test_prop_update_all_plugins_refreshes_canonical_marketplaces_once(
    tmp_path_factory: pytest.TempPathFactory,
    market_counts: list[int],
    upper_flags: list[bool],
) -> None:
    root = tmp_path_factory.mktemp("mkt_dedup")
    home = root / "home"
    plugins_dir = default_plugins_dir(home)
    mkt_dirs: list[tuple[str, Path, list[tuple[str, str]]]] = []
    flag_idx = 0

    for m_idx, p_count in enumerate(market_counts):
        m_name = f"mkt-{m_idx}"
        plugins = [(f"p{m_idx}{p_idx}", "1.0.0") for p_idx in range(p_count)]
        m_dir = _write_marketplace_dir(root / m_name, name=m_name, plugins=plugins)
        mkt_mod.add_marketplace(m_dir, home=home)
        for pname, _ver in plugins:
            spec_mkt = m_name.upper() if upper_flags[flag_idx % len(upper_flags)] else m_name
            flag_idx += 1
            install_plugin_pack(f"{pname}@{spec_mkt}", plugins_dir, home=home)
        mkt_dirs.append((m_name, m_dir, plugins))

    for m_name, m_dir, plugins in mkt_dirs:
        _write_marketplace_dir(m_dir, name=m_name, plugins=[(pn, "1.1.0") for pn, _ in plugins])

    real_add = mkt_mod.add_marketplace
    sync_sources: list[str] = []

    def _counting_add(
        source: str | Path, *, home: Path | None = None, force: bool = False
    ) -> mkt_mod.PluginMarketplace:
        sync_sources.append(str(source))
        return real_add(source, home=home, force=force)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mkt_mod, "add_marketplace", _counting_add)
        res = update_all_plugins(plugins_dir, home=home)
    assert res.error_count == 0
    assert res.updated_count == sum(market_counts)
    assert len(sync_sources) == len(market_counts)

    for m_name, m_dir, plugins in mkt_dirs:
        _write_marketplace_dir(m_dir, name=m_name, plugins=[(pn, "1.2.0") for pn, _ in plugins])

    real_async_add = mkt_mod.async_add_marketplace
    async_sources: list[str] = []

    async def _counting_async_add(
        source: str | Path,
        *,
        home: Path | None = None,
        force: bool = False,
        timeout: float = 120.0,
    ) -> mkt_mod.PluginMarketplace:
        async_sources.append(str(source))
        return await real_async_add(source, home=home, force=force, timeout=timeout)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(mkt_mod, "async_add_marketplace", _counting_async_add)
        async_res = asyncio.run(async_update_all_plugins(plugins_dir, home=home))
    assert async_res.error_count == 0
    assert async_res.updated_count == sum(market_counts)
    assert len(async_sources) == len(market_counts)


# ---------------------------------------------------------------------------
# 6. Commit 8010664f: ApprovalBroker.cancel_turn exact scoping & idempotence
# ---------------------------------------------------------------------------


_SIDS = ("s1", "s2")
_AGENTS = ("lead", "worker-a", "worker-b")
_TURNS = ("", "turn-1", "turn-2", "turn-3")


@given(
    approvals_spec=st.lists(
        st.tuples(
            st.sampled_from(_SIDS),
            st.sampled_from(_AGENTS),
            st.sampled_from(_TURNS),
        ),
        min_size=0,
        max_size=8,
    ),
    questions_spec=st.lists(
        st.tuples(
            st.sampled_from(_SIDS),
            st.sampled_from(_AGENTS),
            st.sampled_from(_TURNS),
        ),
        min_size=0,
        max_size=8,
    ),
    target_sid=st.sampled_from(_SIDS),
    target_agent=st.sampled_from(_AGENTS),
    target_turn=st.one_of(st.none(), st.sampled_from(("turn-1", "turn-2", "turn-3"))),
    reason=st.text(alphabet="abcdefghijklmnopqrstuvwxyz .", min_size=1, max_size=24),
)
@settings(max_examples=80, deadline=None)
def test_prop_approval_broker_cancel_turn_exact_scoping_and_idempotence(
    approvals_spec: list[tuple[str, str, str]],
    questions_spec: list[tuple[str, str, str]],
    target_sid: str,
    target_agent: str,
    target_turn: str | None,
    reason: str,
) -> None:
    def _matches(sid: str, agent: str, turn_id: str) -> bool:
        if sid != target_sid or agent != target_agent:
            return False
        if target_turn is not None and turn_id and turn_id != target_turn:
            return False
        return True

    async def _run() -> None:
        hub = WsHub()
        broker = ApprovalBroker(hub)
        approval_tasks: list[tuple[tuple[str, str, str], asyncio.Task[object]]] = []
        question_tasks: list[tuple[tuple[str, str, str], asyncio.Task[list[ev.QuestionAnswer]]]] = []

        for idx, (sid, agent, turn_id) in enumerate(approvals_spec):
            task = asyncio.create_task(
                broker.request_approval(
                    project_id="p1",
                    session_id=sid,
                    tool_call_id=f"a-{idx}",
                    tool="Bash",
                    args={"command": f"echo {idx}"},
                    reason="check",
                    suggestion=[],
                    agent_name=agent,
                    turn_id=turn_id,
                )
            )
            approval_tasks.append(((sid, agent, turn_id), task))

        for idx, (sid, agent, turn_id) in enumerate(questions_spec):
            q = ev.Question(header="h", question=f"q-{idx}?")
            q_task = asyncio.create_task(
                broker.request_question(
                    project_id="p1",
                    session_id=sid,
                    tool_call_id=f"q-{idx}",
                    questions=[q],
                    agent_name=agent,
                    turn_id=turn_id,
                )
            )
            question_tasks.append(((sid, agent, turn_id), q_task))

        await asyncio.sleep(0)

        expected_cancelled = sum(1 for spec in approvals_spec if _matches(*spec)) + sum(
            1 for spec in questions_spec if _matches(*spec)
        )
        cancelled = broker.cancel_turn(
            target_sid, agent_name=target_agent, turn_id=target_turn, reason=reason
        )
        assert cancelled == expected_cancelled

        # Idempotent retry cancels nothing else
        assert (
            broker.cancel_turn(target_sid, agent_name=target_agent, turn_id=target_turn, reason=reason)
            == 0
        )

        # Verify exact survival and cancellation outcomes
        for spec, task in approval_tasks:
            if _matches(*spec):
                res = await task
                assert getattr(res, "allow", True) is False
                assert getattr(res, "message", "") == reason
            else:
                assert not task.done()

        for spec, q_task in question_tasks:
            if _matches(*spec):
                answers = await q_task
                assert len(answers) == 1
                assert answers[0].skipped is True
            else:
                assert not q_task.done()

        for sid in _SIDS:
            remaining = sum(1 for spec in approvals_spec if spec[0] == sid and not _matches(*spec)) + sum(
                1 for spec in questions_spec if spec[0] == sid and not _matches(*spec)
            )
            assert broker.pending_count_for_session(sid) == remaining

        # Clean up surviving tasks so event loop closes without warnings
        for sid in _SIDS:
            broker.cancel_session(sid)
        await asyncio.gather(
            *(t for _, t in approval_tasks),
            *(qt for _, qt in question_tasks),
        )

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Commit bb305a93: SessionManager.default_workdir forbidden-root safety
# ---------------------------------------------------------------------------


@given(
    initial_kind=st.sampled_from(["none", "home", "root", "valid_proj"]),
    entries=st.lists(
        st.tuples(
            st.sampled_from(["valid", "deleted", "home", "root"]),
            st.integers(min_value=0, max_value=1000),
        ),
        min_size=0,
        max_size=6,
    ),
)
@settings(max_examples=50, deadline=None)
def test_prop_default_workdir_skips_forbidden_and_deleted_entries(
    tmp_path_factory: pytest.TempPathFactory,
    initial_kind: str,
    entries: list[tuple[str, int]],
) -> None:
    root = tmp_path_factory.mktemp("wd")
    cfg_dir = root / "cfg"
    cfg_dir.mkdir()
    fs_root = Path(root.anchor).resolve()
    home_dir = Path.home().resolve()

    valid_init: Path | None = None
    if initial_kind == "none":
        initial_wd: Path | None = None
    elif initial_kind == "home":
        initial_wd = home_dir
    elif initial_kind == "root":
        initial_wd = fs_root
    else:
        valid_init = root / "init_proj"
        valid_init.mkdir()
        initial_wd = valid_init

    # Seed web_projects.json directly (including forbidden roots simulating legacy/corrupt state)
    raw_entries: list[dict[str, object]] = []
    base_ts = time.time()
    for idx, (kind, age_s) in enumerate(entries):
        if kind == "valid":
            p = root / f"proj_{idx}"
            p.mkdir(exist_ok=True)
        elif kind == "deleted":
            p = root / f"missing_{idx}"
        elif kind == "home":
            p = home_dir
        else:
            p = fs_root
        resolved = p.resolve()
        raw_entries.append(
            {
                "id": make_project_id(resolved),
                "name": resolved.name or str(resolved),
                "path": str(resolved),
                "addedAt": base_ts - age_s,
                "lastOpenedAt": base_ts - age_s,
            }
        )
    (cfg_dir / "web_projects.json").write_text(json.dumps(raw_entries), encoding="utf-8")

    hub = WsHub()
    manager = SessionManager(
        initial_wd,
        hub=hub,
        approvals=ApprovalBroker(hub),
        config_dir=cfg_dir,
    )
    wd = manager.default_workdir()

    if initial_kind == "valid_proj":
        assert valid_init is not None
        assert manager.initial_workdir == valid_init.resolve()
        assert wd == valid_init.resolve()
        return

    assert manager.initial_workdir is None
    expected: Path | None = None
    for entry in manager.registry.list_projects():
        cand = Path(entry.path).resolve()
        if cand.is_dir() and not is_forbidden_project_root(cand):
            expected = cand
            break

    assert wd == expected
    if wd is not None:
        assert wd.is_dir()
        assert not is_forbidden_project_root(wd)
