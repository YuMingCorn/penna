"""Unit, property, and scale tests for Round 4 Slice 4 (cli-panels-debt).

Verifies:
- ActivityPanel O(1) detail cache fingerprinting, H4 cache identity reuse,
  invalidation on content/width/item mutations, and _bounded_tail_lines parity.
- MemoryPanel & PluginsPanel O(N) scroll-clamping parity with the reference sum
  oracle across variable block heights and 1,500-row scale inputs.
- SettingsPanel stale-width cache eviction on resize while preserving cache hits
  at unchanged widths.
- Narrowed concrete exception handling across all four panels and preserved hooks.
"""

from __future__ import annotations

import asyncio
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from prompt_toolkit.key_binding import KeyBindings

from penna.cli.panels import panel as panel_mod
from penna.cli.panels.activity import (
    ActivityItem,
    ActivityPanel,
    _bounded_tail_lines,
)
from penna.cli.panels.memory import (
    MemoryEntry,
    MemoryPanel,
    MemorySnapshot,
    MemoryStatusSummary,
)
from penna.cli.panels.panel import (
    TABS,
    ConfigRow,
    ModelNodeRow,
    ModelsCallbacks,
    ModelsSnapshot,
    SettingsPanel,
    add_panel_bindings,
    config_fingerprint,
)
from penna.cli.panels.plugins import (
    PluginsPanel,
    _clamp_block_top,
)
from penna.context.plugins import PluginDiscoveryResult, PluginNotice, PluginPack
from penna.model.pool import ModelNodeConfig


def _flat_text(frags: list[tuple[str, str]]) -> str:
    return "".join(text for _, text in frags)


def _ref_bounded_tail_lines(raw_lines: list[str], max_chars: int) -> tuple[list[str], bool]:
    total = sum(len(ln) for ln in raw_lines)
    if total <= max_chars:
        return list(raw_lines), False
    kept: list[str] = []
    used = 0
    for ln in reversed(raw_lines):
        if used + len(ln) <= max_chars:
            kept.append(ln)
            used += len(ln)
        else:
            rem = max(0, max_chars - used)
            if rem > 0 or not kept:
                kept.append(ln[-(rem or max_chars) :])
            break
    kept.reverse()
    return kept, True


def _ref_clamp_top(heights: list[int], cursor: int, current_top: int, rows_h: int) -> int:
    top = max(0, min(current_top, cursor, len(heights) - 1))
    while top < cursor and sum(heights[top : cursor + 1]) > rows_h:
        top += 1
    return top


def _make_pack(idx: int, *, desc: str = "") -> PluginPack:
    return PluginPack(
        prefix=f"pack-{idx:04d}",
        root=Path(f"/tmp/pack-{idx:04d}"),
        source="penna_plugins",
        name=f"Pack {idx:04d}",
        description=desc,
        enabled=True,
        removable=True,
    )


@dataclass(frozen=True)
class _FakeMarketplaceEntry:
    name: str
    marketplace: str
    version: str = "1.0.0"
    description: str = ""


@dataclass(frozen=True)
class _FakeMarketplace:
    name: str
    root: Path
    source: str
    entries: tuple[_FakeMarketplaceEntry, ...]
    error: str = ""


# ---------------------------------------------------------------------------
# 1. ActivityPanel O(1) detail cache key, invalidation, and tail slicing
# ---------------------------------------------------------------------------


def test_activity_detail_cache_reuses_object_on_unchanged_large_log() -> None:
    lines = [f"line-{i:04d}: payload content for log cache reuse" for i in range(5000)]
    item = ActivityItem(id="sh-1", kind="shell", title="build", status="running")
    panel = ActivityPanel(
        fetch_items=lambda: [item],
        fetch_log=lambda _id: lines,
        initial_id="sh-1",
        single_item=True,
    )

    first = _flat_text(panel.render(90, 24))
    assert "line-4999" in first
    cached_before = panel._detail_wrap_cache
    assert cached_before is not None
    assert len(cached_before) == 5
    assert isinstance(cached_before[4], list)

    for _ in range(5):
        again = _flat_text(panel.render(90, 24))
        assert "line-4999" in again
        assert panel._detail_wrap_cache is cached_before
        assert panel._detail_wrap_cache[4] is cached_before[4]


def test_activity_detail_cache_invalidates_on_mutations_width_and_item_switch() -> None:
    logs: dict[str, list[str]] = {
        "sh-1": ["alpha-first", "middle-original", "omega-last"],
        "sh-2": ["second-item-output"],
    }
    items = [
        ActivityItem(id="sh-1", kind="shell", title="one", status="running"),
        ActivityItem(id="sh-2", kind="shell", title="two", status="running"),
    ]
    panel = ActivityPanel(
        fetch_items=lambda: items,
        fetch_log=lambda item_id: logs[item_id],
        initial_id="sh-1",
    )
    panel.handle("enter")
    assert panel.subview == "detail"
    panel._detail_top = 0

    rendered = _flat_text(panel.render(80, 20))
    assert "alpha-first" in rendered
    assert "middle-original" in rendered
    assert "omega-last" in rendered
    cache_initial = panel._detail_wrap_cache

    # Append line -> invalidates
    logs["sh-1"].append("appended-tail")
    rendered = _flat_text(panel.render(80, 20))
    assert "appended-tail" in rendered
    assert panel._detail_wrap_cache is not cache_initial
    cache_after_append = panel._detail_wrap_cache

    # Mutate last line in place (same line count) -> invalidates
    logs["sh-1"][-1] = "mutated-tail"
    rendered = _flat_text(panel.render(80, 20))
    assert "mutated-tail" in rendered
    assert panel._detail_wrap_cache is not cache_after_append
    cache_after_last = panel._detail_wrap_cache

    # Mutate first line in place (same line count) -> invalidates
    logs["sh-1"][0] = "alpha-mutated"
    rendered = _flat_text(panel.render(80, 20))
    assert "alpha-mutated" in rendered
    assert panel._detail_wrap_cache is not cache_after_last
    cache_after_first = panel._detail_wrap_cache

    # Mutate middle line in place (same line count) -> invalidates
    logs["sh-1"][len(logs["sh-1"]) // 2] = "middle-changed"
    rendered = _flat_text(panel.render(80, 20))
    assert "middle-changed" in rendered
    assert panel._detail_wrap_cache is not cache_after_first
    cache_after_mid = panel._detail_wrap_cache

    # Width change -> invalidates
    panel.render(60, 20)
    assert panel._detail_wrap_cache is not cache_after_mid
    cache_after_width = panel._detail_wrap_cache

    # Single long line mutated in the middle (same total length) -> invalidates
    logs["sh-1"] = ["A" * 200 + "ORIGINAL" + "Z" * 200]
    panel.render(80, 20)
    cache_single = panel._detail_wrap_cache
    logs["sh-1"] = ["A" * 200 + "MODIFIED" + "Z" * 200]
    rendered_single = _flat_text(panel.render(80, 20))
    assert "MODIFIED" in rendered_single
    assert panel._detail_wrap_cache is not cache_single
    assert cache_single is not cache_after_width

    # Switch active item via detail cycle -> invalidates
    panel._cycle_item(1)
    rendered_other = _flat_text(panel.render(80, 20))
    assert "second-item-output" in rendered_other


@pytest.mark.parametrize(
    ("raw_lines", "max_chars"),
    [
        ([], 100),
        (["abc", "def"], 10),
        (["abc", "def"], 6),
        (["", "x" * 10], 10),
        (["a" * 10, "b" * 10], 10),
        (["a" * 25, "b" * 5], 12),
        (["single-very-long-line-0123456789"], 10),
    ],
)
def test_bounded_tail_lines_matches_reference(raw_lines: list[str], max_chars: int) -> None:
    assert _bounded_tail_lines(raw_lines, max_chars=max_chars) == _ref_bounded_tail_lines(raw_lines, max_chars)


# ---------------------------------------------------------------------------
# 2. MemoryPanel & PluginsPanel O(N) scroll clamping parity & scale
# ---------------------------------------------------------------------------


@settings(max_examples=80, deadline=None)
@given(
    heights=st.lists(st.integers(min_value=1, max_value=4), min_size=1, max_size=60),
    rows_h=st.integers(min_value=1, max_value=20),
    data=st.data(),
)
def test_clamp_block_top_matches_reference_oracle(
    heights: list[int],
    rows_h: int,
    data: st.DataObject,
) -> None:
    n = len(heights)
    cursor = data.draw(st.integers(min_value=0, max_value=n - 1))
    current_top = data.draw(st.integers(min_value=0, max_value=n - 1))
    blocks = [[""] * h for h in heights]

    got = _clamp_block_top(blocks, current_top, cursor, rows_h)
    expected = _ref_clamp_top(heights, cursor, current_top, rows_h)
    assert got == expected


def test_memory_panel_scroll_clamping_parity_and_scale() -> None:
    entries = tuple(
        MemoryEntry(
            scope="project",
            rel=f"note-{i:04d}.md",
            name=f"Memory {i:04d}",
            type="fact",
            description=f"desc {i}" if i % 2 == 0 else "",
        )
        for i in range(1500)
    )
    snap = MemorySnapshot(status=MemoryStatusSummary(), entries=entries)
    panel = MemoryPanel(fetch_snapshot=lambda: snap)

    # Jump to the final entry and verify O(N) scroll clamping brings it into view
    panel.cursor = len(entries) - 1
    panel._list_top = 0
    rendered = _flat_text(panel.render(84, 22))
    assert "Memory 1499" in rendered
    assert panel._list_top > 1400

    # Jump upward above current _list_top -> snaps _list_top back down to cursor
    panel.cursor = 5
    rendered_up = _flat_text(panel.render(84, 22))
    assert "Memory 0005" in rendered_up
    assert panel._list_top == 5


def test_plugins_panel_scroll_clamping_list_and_discover_scale() -> None:
    packs = [_make_pack(i, desc=f"Pack description {i}" if i % 3 == 0 else "") for i in range(1500)]
    discover_entries = tuple(
        _FakeMarketplaceEntry(
            name=f"remote-{i:04d}",
            marketplace="central",
            description=f"Remote plugin {i}" if i % 2 == 0 else "",
        )
        for i in range(400)
    )
    marketplaces = (_FakeMarketplace(name="central", root=Path("/tmp/mkt"), source="git", entries=discover_entries),)

    panel = PluginsPanel(
        fetch_discovery=lambda: PluginDiscoveryResult(
            packs=tuple(packs),
            notices=(PluginNotice(code="W001", severity="warning", message="notice-0"),),
        ),
        fetch_marketplaces=lambda: marketplaces,
    )

    # Installed list jump to tail
    panel.cursor = len(packs) - 1
    panel._list_top = 0
    rendered_list = _flat_text(panel.render(92, 22))
    assert "pack-1499" in rendered_list
    assert panel._list_top > 1400

    # Secondary tab (Discover) uses _window_blocks with O(N) clamping
    panel.active_tab = "discover"
    panel.tab_cursor = len(discover_entries) - 1
    panel._tab_top = 0
    rendered_discover = _flat_text(panel.render(92, 22))
    assert "remote-0399" in rendered_discover
    assert panel._tab_top > 350


# ---------------------------------------------------------------------------
# 3. SettingsPanel stale-width cache eviction & unchanged-width hits
# ---------------------------------------------------------------------------


def test_settings_panel_evicts_stale_widths_and_preserves_same_width_hits() -> None:
    calls: dict[str, int] = {"Usage": 0, "Stats": 0}

    def build_usage(width: int) -> list[list[tuple[str, str]]]:
        calls["Usage"] += 1
        return [[("", f"usage-w={width}")]]

    def build_stats(width: int) -> list[list[tuple[str, str]]]:
        calls["Stats"] += 1
        return [[("", f"stats-w={width}")]]

    panel = SettingsPanel(
        tab="Usage",
        rows=lambda: [ConfigRow("max_turns", "20", "20", "int", current=20, scope="user")],
        on_set=lambda _k, _v, _s: (True, "ok"),
        views={"Usage": build_usage, "Stats": build_stats},
    )

    # Unchanged width: rendering the same tab twice and bouncing between tabs reuses cache
    panel.tab = "Usage"
    assert "usage-w=79" in _flat_text(panel.render(80, 20))
    assert "usage-w=79" in _flat_text(panel.render(80, 20))
    assert calls["Usage"] == 1

    panel.tab = "Stats"
    assert "stats-w=79" in _flat_text(panel.render(80, 20))
    assert calls["Stats"] == 1
    assert set(panel._cache.keys()) == {("Usage", 79), ("Stats", 79)}

    # Bounce back to Usage at same width -> cache hit
    panel.tab = "Usage"
    panel.render(80, 20)
    assert calls["Usage"] == 1

    # Resize across 40 distinct widths -> stale widths are evicted every time
    for width in range(60, 100):
        out = _flat_text(panel.render(width, 20))
        assert f"usage-w={width - 1}" in out
        assert len(panel._cache) == 1
        assert list(panel._cache.keys()) == [("Usage", width - 1)]

    # Direct view_lines call at a new width evicts previous width entries
    lines = panel.view_lines("Stats", 110)
    assert lines == [[("", "stats-w=110")]]
    assert list(panel._cache.keys()) == [("Stats", 110)]


# ---------------------------------------------------------------------------
# 4. Narrowed concrete error handling paths across all four panels
# ---------------------------------------------------------------------------


def test_activity_panel_concrete_error_paths() -> None:
    def boom_items() -> list[ActivityItem]:
        raise OSError("disk unavailable")

    def boom_agents() -> list[object]:
        raise RuntimeError("agent catalog corrupt")

    def boom_summary(_: object) -> str:
        raise ValueError("bad slot summary")

    p_err = ActivityPanel(
        fetch_items=boom_items,
        fetch_named_agents=boom_agents,
        slot_summary_fn=boom_summary,
    )
    assert p_err.message is not None
    assert "disk unavailable" in p_err.message[1]
    assert p_err.named_agents == []
    assert _flat_text(p_err.render(80, 20))

    item = ActivityItem(id="ag-1", kind="agent", title="worker", status="running", stoppable=True)

    def boom_stop(_id: str) -> bool:
        raise LookupError("task vanished")

    def boom_log(_id: str) -> list[str]:
        raise OSError("log unreadable")

    def boom_timeline(_id: str) -> None:
        raise RuntimeError("timeline corrupt")

    p_detail = ActivityPanel(
        fetch_items=lambda: [item],
        stop_item=boom_stop,
        fetch_log=boom_log,
        fetch_timeline=boom_timeline,
        initial_id="ag-1",
        single_item=True,
    )
    rendered_tl = _flat_text(p_detail.render(80, 20))
    assert "timeline corrupt" in rendered_tl

    p_log_err = ActivityPanel(
        fetch_items=lambda: [ActivityItem(id="sh-1", kind="shell", title="sh", status="running")],
        fetch_log=boom_log,
        initial_id="sh-1",
        single_item=True,
    )
    rendered_log = _flat_text(p_log_err.render(80, 20))
    assert "log unreadable" in rendered_log

    p_detail._execute_stop("ag-1")
    assert p_detail.message is not None
    assert "task vanished" in p_detail.message[1]


def test_memory_panel_concrete_error_paths() -> None:
    def boom_snap() -> MemorySnapshot:
        raise OSError("memory dir unreadable")

    p_fail = MemoryPanel(fetch_snapshot=boom_snap)
    assert p_fail.message is not None
    assert "memory dir unreadable" in p_fail.message[1]

    entry = MemoryEntry(scope="project", rel="a.md", name="A")
    snap = MemorySnapshot(status=MemoryStatusSummary(), entries=(entry,))

    def boom_read(_e: MemoryEntry) -> str:
        raise ValueError("invalid frontmatter")

    def boom_delete(_e: MemoryEntry) -> bool:
        raise OSError("permission denied")

    def boom_verify() -> MemorySnapshot:
        raise RuntimeError("hash check failed")

    def boom_rehash() -> bool:
        raise ValueError("rehash failed")

    def boom_consolidate() -> bool:
        raise RuntimeError("consolidate failed")

    panel = MemoryPanel(
        fetch_snapshot=lambda: snap,
        on_read=boom_read,
        on_delete=boom_delete,
        on_verify=boom_verify,
        on_rehash=boom_rehash,
        on_consolidate=boom_consolidate,
    )

    panel.handle("enter")
    assert panel.preview_open is True
    assert "invalid frontmatter" in _flat_text(panel.render(80, 20))
    panel.handle("escape")
    assert panel.preview_open is False

    panel._execute_delete(entry)
    assert panel.message is not None and "permission denied" in panel.message[1]

    panel._run_verify()
    assert panel.message is not None and "hash check failed" in panel.message[1]

    panel._run_rehash()
    assert panel.message is not None and "rehash failed" in panel.message[1]

    panel._run_consolidate()
    assert panel.consolidating is False
    assert panel.message is not None and "consolidate failed" in panel.message[1]


def test_plugins_panel_concrete_error_paths() -> None:
    def boom_discovery() -> list[PluginPack]:
        raise OSError("plugins registry missing")

    p_err = PluginsPanel(fetch_discovery=boom_discovery)
    assert p_err.message is not None
    assert "plugins registry missing" in p_err.message[1]

    pack = _make_pack(1)

    def boom_marketplaces() -> list[_FakeMarketplace]:
        raise RuntimeError("marketplace network offline")

    def boom_toggle(_p: PluginPack, _enable: bool) -> bool:
        raise subprocess.SubprocessError("git hook exited 1")

    panel = PluginsPanel(
        fetch_discovery=lambda: [pack],
        fetch_marketplaces=boom_marketplaces,
        on_toggle=boom_toggle,
    )
    assert panel.marketplaces == []
    assert panel.discover_entries == []

    panel._execute_toggle(pack)
    assert panel.message is not None
    assert "git hook exited 1" in panel.message[1]


@pytest.mark.asyncio
async def test_settings_panel_concrete_error_paths_and_bindings() -> None:
    def boom_view(_w: int) -> list[list[tuple[str, str]]]:
        raise ValueError("broken tab payload")

    cfg_ok = ModelNodeConfig(name="ok-node", base_url="http://127.0.0.1:8080/v1", model="m1")
    cfg_err = ModelNodeConfig(name="err-node", base_url="http://127.0.0.1:8081/v1", model="m2")
    cfg_cancel = ModelNodeConfig(name="cancel-node", base_url="http://127.0.0.1:8082/v1", model="m3")

    async def probe_node(name: str, _cfg: ModelNodeConfig) -> object:
        if name == "err-node":
            raise TimeoutError("probe timed out")
        if name == "cancel-node":
            raise asyncio.CancelledError()
        return {"ok": True}

    snap = ModelsSnapshot(
        nodes=(
            ModelNodeRow(
                name="ok-node",
                provider="local",
                tier="tier1",
                model="m1",
                url="http://127.0.0.1:8080/v1",
                roles=("lead",),
                config=cfg_ok,
            ),
            ModelNodeRow(
                name="err-node",
                provider="local",
                tier="tier1",
                model="m2",
                url="http://127.0.0.1:8081/v1",
                roles=(),
                config=cfg_err,
            ),
        ),
        routes=(("lead", "ok-node"),),
    )
    cbs = ModelsCallbacks(
        snapshot=lambda: snap,
        on_save_node=lambda _c, _s, _o: (True, "ok"),
        on_delete_node=lambda _n: (True, "ok"),
        on_set_route=lambda _r, _n, _s: (True, "ok"),
        probe_node=probe_node,
    )

    panel = SettingsPanel(
        tab="Usage",
        rows=lambda: [ConfigRow("max_turns", "20", "20", "int", current=20, scope="user")],
        on_set=lambda _k, _v, _s: (True, "ok"),
        views={"Usage": boom_view},
        models=cbs,
    )

    # view_lines catches concrete ValueError into error fragment
    err_lines = panel.view_lines("Usage", 79)
    assert "broken tab payload" in "".join(text for line in err_lines for _, text in line)

    # _run_probes_concurrent isolates concrete TimeoutError while completing healthy peers
    panel._probe_gen["ok-node"] = 1
    panel._probe_gen["err-node"] = 1
    panel._probe_gen["cancel-node"] = 1
    await panel._run_probes_concurrent(
        [
            ("ok-node", cfg_ok, 1, config_fingerprint(cfg_ok)),
            ("err-node", cfg_err, 1, config_fingerprint(cfg_err)),
        ]
    )
    assert panel.probes["ok-node"] == {"ok": True}
    assert isinstance(panel.probes["err-node"], TimeoutError)

    # CancelledError must NOT be swallowed by _run_probes_concurrent
    with pytest.raises(asyncio.CancelledError):
        await panel._run_probes_concurrent([("cancel-node", cfg_cancel, 1, config_fingerprint(cfg_cancel))])

    # Verify _cancel_probes cancels active tasks and clears tracking set
    real_task = asyncio.create_task(asyncio.sleep(10))
    panel._probe_tasks.add(real_task)
    panel._cancel_probes()
    assert not panel._probe_tasks
    with pytest.raises(asyncio.CancelledError):
        await real_task

    # add_panel_bindings registers "<any>" swallow binding and dispatches 6-key D-pad
    kb = KeyBindings()
    closed_events: list[object] = []

    class _StubPanel:
        editing = False
        closed = False

        def __init__(self) -> None:
            self.keys: list[str] = []

        def handle(self, key: str) -> None:
            self.keys.append(key)
            if key == "escape":
                self.closed = True

        def insert(self, text: str, *, pasted: bool = False) -> None:
            return

    stub = _StubPanel()
    add_panel_bindings(kb, lambda: stub, lambda ev: closed_events.append(ev))
    # Verify "<any>" binding was registered (equivalent to Keys.Any)
    any_bindings = [b for b in kb.bindings if tuple(str(k) for k in b.keys) == ("Keys.Any",)]
    assert len(any_bindings) == 1
    assert any_bindings[0].handler is not None


# ---------------------------------------------------------------------------
# 5. Preserved public & test hooks smoke check
# ---------------------------------------------------------------------------


def test_preserved_panel_hooks_and_exports() -> None:
    assert hasattr(ActivityPanel, "_row_buttons")
    assert hasattr(ActivityPanel, "_execute_detach")
    assert hasattr(MemoryPanel, "_entry_buttons")
    assert hasattr(MemoryPanel, "_strip_is_narrow")
    assert hasattr(MemoryPanel, "_toolbar_buttons")
    assert hasattr(PluginsPanel, "_pack_buttons")
    assert hasattr(PluginsPanel, "_strip_is_narrow")
    assert hasattr(PluginsPanel, "_toolbar_buttons")
    mem = MemoryPanel(fetch_snapshot=lambda: MemorySnapshot(status=MemoryStatusSummary(), entries=()))
    assert hasattr(mem, "_preview_top")
    assert panel_mod.TABS is TABS
    assert panel_mod.ConfigRow is ConfigRow
    assert panel_mod.ModelNodeRow is ModelNodeRow
    assert panel_mod.ModelsCallbacks is ModelsCallbacks
    assert panel_mod.ModelsSnapshot is ModelsSnapshot
    assert panel_mod.SettingsPanel is SettingsPanel
