from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from penna.cli.bootstrap import BootstrapState
from penna.runtime.trace import Trace
from penna.utils.observability import (
    CATEGORIES, ObservabilityLog, ResourceMonitor, ResourceSnapshot, query_observability, sample_resources,
    verify_five_pillars,
)

FAKE_KEY = "sk-abcdefghijklmnop1234567890"
FAKE_BEARER = "Bearer eyJhbGciOiJIUzI1NiJ9abc123"


def _snap(rss: int | None, handles: int | None = 10, children: int = 0) -> ResourceSnapshot:
    return ResourceSnapshot(rss, handles, 1000, (0, 0, 0), children, 0)


def _trace(tmp_path: Path) -> Trace:
    session = SimpleNamespace(persist=True, id="run1", traces_root=tmp_path, workdir=tmp_path,
                              path=tmp_path / "run1.jsonl")
    t = Trace.for_session(session)
    assert t is not None
    return t


def test_full_run_writes_all_five_categories_scrubbed(tmp_path: Path) -> None:
    boot = BootstrapState.start()
    for m in ("args_parsed", "trust_checked", "env_loaded", "agent_built", "ready"):
        boot.mark(m)
    trace = _trace(tmp_path)
    assert boot.flush_to(trace) == 6
    assert boot.flush_to(trace) == 0
    trace.lifecycle("startup")
    trace.lifecycle("ready")
    trace.lifecycle("running")
    with trace.obs.span("turn", "loop", turn=1) as obs:
        obs.path_checkpoint("turn", "tool_batch", "executor", tools=2)
    with pytest.raises(KeyError), trace.obs.span("compaction", "compactor"):
        raise KeyError("boom")
    trace.obs.dataflow("session", "compactor", "tokens", size_before=9000, size_after=2000, truncated=True)
    trace.tool_output("c1", "Bash", "hello world")
    trace.record("model_call", agent="lead", role="turn", usage={"prompt_tokens": 10, "completion_tokens": 3})
    trace.sample_resources(active_tasks=1)
    trace.resources = ResourceMonitor(rss_growth_threshold_bytes=1000)
    for rss in (10_000, 11_000, 12_000, 13_000):
        last = trace.resources.record(trace.obs, _snap(rss))
    assert last["anomaly"] is True and "sustained_rss_growth" in last["anomalies"]
    try:
        try:
            raise ValueError(f"inner {FAKE_KEY}")
        except ValueError as inner:
            raise RuntimeError(f"auth failed {FAKE_BEARER}") from inner
    except RuntimeError as e:
        trace.record_error(e, component="model", operation="stream",
                           state={"turn": 3, "tool_call_id": "c1", "api_key": FAKE_KEY})
    trace.lifecycle("shutdown_start")
    trace.lifecycle("shutdown_complete", exit_code=0)

    events = tmp_path / "run1" / "events.jsonl"
    raw = events.read_text(encoding="utf-8")
    for line in raw.split("\n"):
        if line:
            json.loads(line)
    assert "abcdefghijklmnop" not in raw and "eyJhbGciOiJIUzI1NiJ9abc123" not in raw
    groups = query_observability(events)
    assert all(verify_five_pillars(events)[c] > 0 for c in CATEGORIES)
    stages = [r["stage"] for r in groups["lifecycle"]]
    assert {"cli_imported", "ready", "startup", "running", "shutdown_complete"} <= set(stages)
    assert all({"stage", "phase", "status", "elapsed_ms", "pid", "detail"} <= set(r) for r in groups["lifecycle"])
    assert groups["lifecycle"][-1]["exit_code"] == 0
    events_kinds = [(r["path"], r["event"]) for r in groups["path"]]
    assert ("turn", "checkpoint") in events_kinds
    assert [r for r in groups["path"] if r["path"] == "compaction" and r.get("status") == "error"]
    kinds = {r["kind"] for r in groups["dataflow"]}
    assert {"tokens", "tool_output", "model_response"} <= kinds
    assert {"rss_bytes", "rss_delta_bytes", "handles", "allocated_blocks", "active_children", "active_tasks",
            "anomaly", "anomalies"} <= set(groups["resource"][0])
    err = groups["error"][0]
    assert err["exc_type"] == "RuntimeError" and err["exc_module"] == "builtins"
    assert "Traceback" in err["traceback"] and err["chain"][0]["relation"] == "cause"
    assert err["state"]["turn"] == 3 and err["component"] == "model" and err["fatal"] is False


def test_early_exit_log_without_session(tmp_path: Path) -> None:
    boot = BootstrapState.start()
    boot.mark("args_parsed")
    path = tmp_path / "early.jsonl"
    boot.write_exit_log(ObservabilityLog(path=path), 2, OSError(f"cannot read {FAKE_KEY}"))
    groups = query_observability(path)
    assert groups["lifecycle"][-1]["exit_code"] == 2
    assert groups["error"][0]["fatal"] is True
    assert "abcdefghijklmnop" not in path.read_text(encoding="utf-8")


def test_real_os_resource_probe() -> None:
    snap = sample_resources()
    assert snap.allocated_blocks > 0
    if sys.platform == "win32" or Path("/proc/self/statm").exists():
        assert snap.rss_bytes and snap.rss_bytes > 0
        assert snap.handles and snap.handles > 0


@settings(max_examples=60, deadline=None)
@given(msg=st.text(), state=st.dictionaries(st.text(), st.one_of(st.text(), st.integers(), st.none())))
def test_error_records_always_round_trip(tmp_path_factory: pytest.TempPathFactory, msg: str,
                                         state: dict[str, object]) -> None:
    path = tmp_path_factory.mktemp("obs") / "e.jsonl"
    ObservabilityLog(path=path).error(ValueError(msg + "\ud800"), component="c", operation="o", state=state)
    rows = query_observability(path)["error"]
    assert len(rows) == 1 and rows[0]["exc_type"] == "ValueError"


@settings(max_examples=200)
@given(st.lists(st.integers(min_value=0, max_value=10**9), min_size=1, max_size=12))
def test_monitor_never_flags_non_growing_series(values: list[int]) -> None:
    mon = ResourceMonitor(rss_growth_threshold_bytes=1)
    for v in sorted(values, reverse=True):
        anomalies, _ = mon.observe(_snap(v))
        assert "sustained_rss_growth" not in anomalies


@settings(max_examples=200)
@given(start=st.integers(0, 10**9), steps=st.lists(st.integers(1, 10**6), min_size=3, max_size=3),
       threshold=st.integers(1, 4 * 10**6))
def test_monitor_flags_exactly_sustained_growth(start: int, steps: list[int], threshold: int) -> None:
    mon = ResourceMonitor(rss_growth_threshold_bytes=threshold)
    rss = start
    anomalies, _ = mon.observe(_snap(rss))
    for s in steps:
        rss += s
        anomalies, _ = mon.observe(_snap(rss))
    assert ("sustained_rss_growth" in anomalies) == (sum(steps) >= threshold)
