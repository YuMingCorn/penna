"""Real-object and real-loopback-HTTP verification suite for ADR 0017 Tiered Loop Guard."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from penna.config.defaults import (
    CONSTANTS,
    DEFAULTS_REGISTRY,
    set_constant_overrides,
    without_overrides,
)
from penna.config.sources import SourceInputs
from penna.config.specs import CONFIG_SPECS
from penna.context.config import (
    PROFILE_REGISTRY,
    SETTING_DEFS,
    USER_SCOPE_KEYS,
    Config,
    profile_guards,
    resolve_config_settings,
)
from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool
from penna.runtime.core.loop import query
from penna.runtime.core.loop_guard import (
    LoopGuard,
    LoopGuardConfig,
    LoopJudgeVerdict,
    StepDigest,
    build_llm_judge_prompt,
    parse_llm_judge_verdict,
    should_run_llm_judge,
)
from penna.tools.base import ToolContext
from penna.tools.bash import JobManager
from penna.tools.files.read import READ_DEDUP_PREFIX
from penna.tools.files.read import read_file as _read
from penna.utils import events as ev
from tests.agent_factory import make_agent


def _assert_message_pairing(messages: list[dict[str, Any]]) -> None:
    for i, m in enumerate(messages):
        if m.get("role") == "assistant" and m.get("tool_calls"):
            ids = [str(tc["id"]) for tc in m["tool_calls"]]
            following = messages[i + 1 : i + 1 + len(ids)]
            assert [x.get("role") for x in following] == ["tool"] * len(ids)
            assert [str(x.get("tool_call_id")) for x in following] == ids


class LoopbackOpenAIServer:
    """Real loopback HTTP server speaking OpenAI SSE chat completions for Tier 3 integration tests."""

    def __init__(
        self,
        handler: Callable[[int, dict[str, Any]], tuple[int, str, list[dict[str, Any]], float]],
        *,
        model: str = "test-model",
    ) -> None:
        self._handler = handler
        self.model = model
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def start(self) -> LoopbackOpenAIServer:
        owner = self

        class _ReqHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path.rstrip("/") == "/v1/models":
                    self._send_json(200, {"object": "list", "data": [{"id": owner.model, "object": "model"}]})
                else:
                    self._send_json(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8")) if raw else {}
                with owner._lock:
                    owner.requests.append(body)
                    idx = len(owner.requests)
                status, reply_text, tool_calls, delay_s = owner._handler(idx, body)
                if delay_s > 0:
                    time.sleep(delay_s)
                if status != 200:
                    self._send_json(status, {"error": {"message": reply_text or "server error"}})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                base = {
                    "id": f"chatcmpl-{idx}",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": owner.model,
                }
                chunks: list[dict[str, Any]] = [
                    {**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}
                ]
                if reply_text:
                    chunks.append(
                        {**base, "choices": [{"index": 0, "delta": {"content": reply_text}, "finish_reason": None}]}
                    )
                for tc_idx, tc in enumerate(tool_calls):
                    raw_args = (
                        tc["arguments"]
                        if isinstance(tc["arguments"], str)
                        else json.dumps(tc["arguments"], ensure_ascii=False)
                    )
                    chunks.append(
                        {
                            **base,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": tc_idx,
                                                "id": tc.get("id") or f"call_{idx}_{tc_idx}",
                                                "type": "function",
                                                "function": {"name": tc["name"], "arguments": raw_args},
                                            }
                                        ]
                                    },
                                    "finish_reason": None,
                                }
                            ],
                        }
                    )
                finish = "tool_calls" if tool_calls else "stop"
                chunks.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
                chunks.append(
                    {
                        **base,
                        "choices": [],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 18, "total_tokens": 138},
                    }
                )
                try:
                    for ch in chunks:
                        self.wfile.write(f"data: {json.dumps(ch, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionError):
                    pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _ReqHandler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> LoopbackOpenAIServer:
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


def _is_loop_judge_request(body: dict[str, Any]) -> bool:
    msgs = body.get("messages") or []
    return bool(msgs) and msgs[0].get("role") == "system" and "loop detector" in str(msgs[0].get("content") or "")


# ==================================================================================================
# 1. PEELABLE TOGGLE ISOLATION & CONFIG WIRING (ADR 0017 + ADR 0005 BOUNDARY)
# ==================================================================================================


def test_defaults_and_config_specs_register_tiered_loop_guard_settings():
    expected_constants = {
        "LOOP_GUARD_MAX_CYCLE_PERIOD": 6,
        "LOOP_GUARD_READ_OVERLAP_RATIO": 0.80,
        "LOOP_GUARD_STATE_WINDOW": 12,
        "LOOP_GUARD_STATE_REPEAT_THRESHOLD": 3,
        "LOOP_GUARD_STATE_DENSITY_WINDOW": 8,
        "LOOP_GUARD_STATE_DENSITY_RATIO": 0.50,
        "LOOP_GUARD_LLM_MULTI_SLOT_INTERVAL": 8,
        "LOOP_GUARD_LLM_SINGLE_SLOT_INTERVAL": 12,
        "LOOP_GUARD_LLM_MIN_CONFIDENCE": 0.75,
        "LOOP_GUARD_LLM_TIMEOUT_S": 8.0,
    }
    for name, val in expected_constants.items():
        assert name in CONSTANTS
        assert DEFAULTS_REGISTRY[name] == val
        assert CONSTANTS[name].group == "loop_guard"

    for key, env in (
        ("loop_guard_rules", "AGENT_LOOP_GUARD_RULES"),
        ("loop_guard_state", "AGENT_LOOP_GUARD_STATE"),
        ("loop_guard_llm", "AGENT_LOOP_GUARD_LLM"),
    ):
        assert key in CONFIG_SPECS
        assert CONFIG_SPECS[key].kind == "bool"
        assert key in PROFILE_REGISTRY
        assert PROFILE_REGISTRY[key].local is True
        assert PROFILE_REGISTRY[key].frontier is True
        assert PROFILE_REGISTRY[key].env == env
        assert SETTING_DEFS[key].env == env

    # ADR 0005 boundary untouched
    assert "llm_judges_enabled" in USER_SCOPE_KEYS
    for key in ("loop_guard_rules", "loop_guard_state", "loop_guard_llm"):
        assert key not in USER_SCOPE_KEYS


def test_peelable_env_overrides_and_llm_judges_decoupling():
    for profile in ("local", "frontier"):
        resolved = resolve_config_settings(SourceInputs(real_env={"AGENT_MODEL_PROFILE": profile}))
        cfg = Config.from_resolved(resolved)
        assert cfg.loop_guard_rules is True
        assert cfg.loop_guard_state is True
        assert cfg.loop_guard_llm is True
        assert cfg.llm_judges_enabled is False
        guards = profile_guards(cfg)
        assert guards["loop_guard_rules"] is True
        assert guards["loop_guard_state"] is True
        assert guards["loop_guard_llm"] is True

    # Independently disable each layer via env vars; llm_judges_enabled remains False
    for disable_env, expected in (
        ({"AGENT_LOOP_GUARD_RULES": "false"}, (False, True, True)),
        ({"AGENT_LOOP_GUARD_STATE": "0"}, (True, False, True)),
        ({"AGENT_LOOP_GUARD_LLM": "off"}, (True, True, False)),
        (
            {
                "AGENT_LOOP_GUARD_RULES": "false",
                "AGENT_LOOP_GUARD_STATE": "false",
                "AGENT_LOOP_GUARD_LLM": "true",
            },
            (False, False, True),
        ),
    ):
        cfg = Config.from_resolved(resolve_config_settings(SourceInputs(real_env=disable_env)))
        assert (cfg.loop_guard_rules, cfg.loop_guard_state, cfg.loop_guard_llm) == expected
        assert cfg.llm_judges_enabled is False


def test_peelable_layer_runtime_isolation():
    # Rules OFF, State ON: Tier 1 exact repeat is ignored, Tier 2 saturation still fires
    g_no_rules = LoopGuard(LoopGuardConfig(rules=False, state=True, llm=True))
    g_no_rules.record_outcome("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, "     1\tx = 1\n     2\ty = 2")
    for _ in range(3):
        g_no_rules.record_outcome("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, "     1\tx = 1\n     2\ty = 2")
    assert g_no_rules.check_before_call("Read", {"file_path": "a.py", "offset": 1, "limit": 50}) is None
    sat = g_no_rules.check_state_saturation()
    assert sat is not None and sat.tier == "state"

    # Rules ON, State OFF: Tier 1 exact repeat fires, Tier 2 saturation is ignored
    g_no_state = LoopGuard(LoopGuardConfig(rules=True, state=False, llm=True))
    g_no_state.record_outcome("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, "     1\tx = 1")
    for _ in range(3):
        g_no_state.record_outcome("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, "     1\tx = 1")
    assert g_no_state.check_before_call("Read", {"file_path": "a.py", "offset": 1, "limit": 50}) is not None
    assert g_no_state.check_state_saturation() is None

    # All 3 OFF: nothing fires
    g_all_off = LoopGuard(LoopGuardConfig(rules=False, state=False, llm=False))
    for _ in range(15):
        g_all_off.record_outcome("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, "     1\tx = 1")
        g_all_off.on_turn_completed()
    assert g_all_off.check_before_call("Read", {"file_path": "a.py", "offset": 1, "limit": 50}) is None
    assert g_all_off.check_state_saturation() is None
    assert g_all_off.should_run_llm_judge(single_slot=True) is False
    assert g_all_off.should_run_llm_judge(single_slot=False) is False


# ==================================================================================================
# 2. TIER 1 (RULE): DEDUP STUB HASH STABILITY, k=2..6 CYCLES, REPEATS & ERRORS
# ==================================================================================================


def test_tier1_read_dedup_stub_reuses_initial_hash_and_never_counts_as_progress(tmp_path: Path):
    big = tmp_path / "module.py"
    big.write_text("\n".join(f"def fn_{i}(): return {i}  # padding line text" for i in range(1, 40)), encoding="utf-8")
    session = Session.create(tmp_path, persist=False)
    guard = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False), max_identical_calls=3)

    args = {"file_path": str(big), "offset": 1, "limit": 200}

    # Call 1: real Read returns full body (len >= 500)
    jobs = JobManager()
    ctx1 = ToolContext(workdir=tmp_path, agent_name="lead", jobs=jobs, session=session, tool_call_id="c1")
    out1 = _read(args, ctx1)
    assert isinstance(out1, str) and len(out1) >= 500 and not out1.startswith(READ_DEDUP_PREFIX)
    session.append({"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Read", "arguments": "{}"}}]})
    session.append({"role": "tool", "tool_call_id": "c1", "content": out1})
    guard.record_outcome("Read", args, out1)
    assert guard.on_turn_completed() == 0  # novel read -> progress

    # Call 2 & Call 3: real Read returns canonical dedup stub "[already in context: ...]"
    for cid in ("c2", "c3"):
        ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=jobs, session=session, tool_call_id=cid)
        stub = _read(args, ctx)
        assert isinstance(stub, str) and stub.startswith(READ_DEDUP_PREFIX)
        guard.record_outcome("Read", args, stub)
        # Dedup stub must NEVER register as novel progress
        assert guard.on_turn_completed() > 0

    # Call 4: Tier 1 blocks immediately on the 4th attempt using the cached initial body hash & summary!
    intercept = guard.check_before_call("Read", args)
    assert intercept is not None
    assert intercept.kind == "identical_repeat"
    assert intercept.repeat_count == 3
    assert "def fn_1" in intercept.cached_summary
    assert READ_DEDUP_PREFIX not in intercept.cached_summary


@pytest.mark.parametrize("period", [2, 3, 4, 5, 6])
def test_tier1_generalized_suffix_cycles_k2_through_k6(period: int):
    guard = LoopGuard(LoopGuardConfig(rules=True, state=False, llm=False), max_identical_calls=5)
    cycle = [("Grep", {"pattern": f"TOK_{i}", "path": "src"}, f"hit_{i}") for i in range(period)]

    # Run 2 complete cycles
    for _ in range(2):
        for tool, args, out in cycle:
            assert guard.check_before_call(tool, args) is None
            guard.record_outcome(tool, args, out)

    # A different call that does NOT match cycle[0] is allowed
    assert guard.check_before_call("Grep", {"pattern": "BRAND_NEW", "path": "src"}) is None
    assert guard.check_before_call(cycle[1][0], cycle[1][1]) is None

    # Incoming cycle[0] (entering 3rd cycle) is intercepted!
    hit = guard.check_before_call(cycle[0][0], cycle[0][1])
    assert hit is not None
    assert hit.tier == "rule"
    assert len(hit.steps) == 2 * period
    if period == 2:
        assert hit.kind == "ping_pong"
        assert "Blocked ping-pong loop" in hit.message
    else:
        assert hit.kind == f"cycle_{period}"
        assert f"Blocked period-{period} cycle" in hit.message


def test_tier1_repeated_identical_error_streak_and_mutation_reset():
    guard = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False), max_identical_calls=3)
    args = {"command": "pytest tests/test_broken.py"}
    for _ in range(3):
        assert guard.check_before_call("Bash", args) is None
        guard.record_error("Bash", args, "Error: FAILED tests/test_broken.py::test_a")

    hit = guard.check_before_call("Bash", args)
    assert hit is not None
    assert hit.kind == "repeated_error"
    assert hit.repeat_count == 3

    # After a workspace mutation, error streak resets
    guard.record_outcome("Edit", {"file_path": "tests/test_broken.py"}, "Edited 1 occurrence", mutates=True)
    assert guard.check_before_call("Bash", args) is None


# ==================================================================================================
# 3. TIER 2 (STATE): PAGINATION, INTERLEAVED SATURATION, MUTATION/COMPACTION RESET, DECAYED ESCALATION
# ==================================================================================================


def test_tier2_disjoint_pagination_never_false_triggers_across_12_pages():
    guard = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=True))
    for page in range(12):
        offset = page * 50 + 1
        # Simulate numbered Read output
        body = "\n".join(f"{ln:>6}\tline content {ln}" for ln in range(offset, offset + 50))
        args = {"file_path": "big_data.py", "offset": offset, "limit": 50}
        assert guard.check_before_call("Read", args) is None
        guard.record_outcome("Read", args, body)
        assert guard.check_state_saturation() is None
        assert guard.on_turn_completed() == 0

    assert guard.read_intervals["big_data.py"] == [(1, 600)]
    assert guard.should_run_llm_judge(single_slot=False) is False


def test_tier2_read_overlap_threshold_80_percent_and_interleaved_saturation():
    guard = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False))
    # Initial read: lines 1-100
    body_1_100 = "\n".join(f"{ln:>6}\trow {ln}" for ln in range(1, 101))
    guard.record_outcome("Read", {"file_path": "app.py", "offset": 1, "limit": 100}, body_1_100)
    assert guard.on_turn_completed() == 0

    # Partial read 50-149 (51/100 = 51% overlap < 80%) -> novel progress
    body_50_149 = "\n".join(f"{ln:>6}\trow {ln}" for ln in range(50, 150))
    guard.record_outcome("Read", {"file_path": "app.py", "offset": 50, "limit": 100}, body_50_149)
    assert guard.on_turn_completed() == 0
    assert guard.read_intervals["app.py"] == [(1, 149)]

    # Interleaved overlapping reads (>= 80% overlap) spaced 2 calls apart:
    # Redundant #1 (lines 10-109 -> 100% covered by 1-149)
    guard.record_outcome("Grep", {"pattern": "alpha", "path": "src"}, "src/a.py:1")
    guard.record_outcome("Read", {"file_path": "app.py", "offset": 10, "limit": 100}, "\n".join(f"{ln:>6}\trow {ln}" for ln in range(10, 110)))
    assert guard.check_state_saturation() is None

    # Redundant #2 (lines 20-119 -> 100% covered)
    guard.record_outcome("Grep", {"pattern": "beta", "path": "src"}, "src/b.py:2")
    guard.record_outcome("Read", {"file_path": "app.py", "offset": 20, "limit": 100}, "\n".join(f"{ln:>6}\trow {ln}" for ln in range(20, 120)))
    assert guard.check_state_saturation() is None

    # Redundant #3 (lines 60-165 -> 90/106 = 84.9% >= 80% covered!)
    guard.record_outcome("Glob", {"pattern": "*.py"}, "app.py")
    guard.record_outcome("Read", {"file_path": "app.py", "offset": 60, "limit": 106}, "\n".join(f"{ln:>6}\trow {ln}" for ln in range(60, 166)))
    sat = guard.check_state_saturation()
    assert sat is not None
    assert sat.kind == "state_read_saturation"
    assert sat.tier == "state"
    assert sat.repeat_count == 3


def test_tier2_interleaved_search_saturation_and_readonly_density():
    # Case 1: Repeated Grep on same (tool, target_path, normalized_pattern) spaced 2 calls apart
    g1 = LoopGuard(LoopGuardConfig(rules=False, state=True, llm=False))
    for i in range(3):
        g1.record_outcome("Grep", {"pattern": "  foo   bar ", "path": "./src/", "context": i}, f"match {i}")
        if i < 2:
            g1.record_outcome("Read", {"file_path": f"file_{i}.py", "offset": 1, "limit": 20}, "\n".join(f"{ln:>6}\tx" for ln in range(1, 21)))
    sat = g1.check_state_saturation()
    assert sat is not None
    assert sat.kind == "state_search_saturation"
    assert sat.tool_name == "Grep"

    # Case 2: 8 read-only calls across 4 files where 4/8 (50%) are redundant (none reaches 3 per file)
    g2 = LoopGuard(LoopGuardConfig(rules=False, state=True, llm=False))
    for fname in ("a.py", "b.py", "c.py", "d.py"):
        g2.record_outcome("Read", {"file_path": fname, "offset": 1, "limit": 20}, "\n".join(f"{ln:>6}\tx" for ln in range(1, 21)))
    for fname in ("a.py", "b.py", "c.py", "d.py"):
        g2.record_outcome("Read", {"file_path": fname, "offset": 1, "limit": 20}, "\n".join(f"{ln:>6}\tx" for ln in range(1, 21)))
    sat2 = g2.check_state_saturation()
    assert sat2 is not None
    assert sat2.kind == "state_readonly_density"
    assert sat2.repeat_count == 4


def test_tier2_mutation_and_compaction_clear_intervals_and_search_window():
    guard = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False))
    body = "\n".join(f"{ln:>6}\tx = {ln}" for ln in range(1, 51))
    guard.record_outcome("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, body)
    guard.record_outcome("Read", {"file_path": "b.py", "offset": 1, "limit": 50}, body)
    assert "a.py" in guard.read_intervals and "b.py" in guard.read_intervals

    # Mutating a.py clears a.py's intervals & search window, keeping b.py intact
    guard.record_outcome("Edit", {"file_path": "a.py"}, "Edited a.py", mutates=True)
    assert "a.py" not in guard.read_intervals
    assert "b.py" in guard.read_intervals

    # Re-reading a.py after Edit is novel progress
    guard.record_outcome("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, body)
    assert guard.on_turn_completed() == 0

    # Compaction ("clear" and "summary") clears all read intervals & saturation state
    for kind in ("clear", "summary"):
        guard.record_outcome("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, body)
        guard.record_outcome("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, body)
        guard.invalidate_on_compaction(kind)
        assert guard.read_intervals == {}
        assert guard.check_state_saturation() is None
        guard.record_outcome("Read", {"file_path": "a.py", "offset": 1, "limit": 50}, body)
        assert guard.on_turn_completed() == 0


def test_tier2_decayed_intercept_escalation_survives_single_distracting_call():
    guard = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False), max_identical_calls=2, max_loop_intercepts=2)
    args = {"pattern": "LOOP_TOK"}
    guard.record_outcome("Grep", args, "same")
    guard.record_outcome("Grep", args, "same")

    # Intercept #1
    hit1 = guard.check_before_call("Grep", args)
    assert hit1 is not None
    brk1 = guard.record_intercept(hit1)
    assert brk1.consecutive_intercepts == 1 and brk1.should_stop is False

    # 1 single distracting novel read MUST NOT reset _consecutive_intercepts
    guard.record_outcome("Read", {"file_path": "distraction_1.py", "offset": 1, "limit": 10}, "     1\tdistract")
    hit2 = guard.check_before_call("Grep", args)
    assert hit2 is not None
    brk2 = guard.record_intercept(hit2)
    assert brk2.consecutive_intercepts == 2 and brk2.should_stop is False

    # Another 1 single distracting novel read STILL does not reset -> 3rd intercept halts!
    guard.record_outcome("Read", {"file_path": "distraction_2.py", "offset": 1, "limit": 10}, "     1\tdistract2")
    hit3 = guard.check_before_call("Grep", args)
    assert hit3 is not None
    brk3 = guard.record_intercept(hit3)
    assert brk3.consecutive_intercepts == 3 and brk3.should_stop is True

    # Two consecutive genuinely novel calls DO decay consecutive intercepts by 1
    guard2 = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False), max_identical_calls=2, max_loop_intercepts=2)
    guard2.record_outcome("Grep", args, "same")
    guard2.record_outcome("Grep", args, "same")
    b1 = guard2.record_intercept(guard2.check_before_call("Grep", args))  # type: ignore[arg-type]
    assert b1.consecutive_intercepts == 1
    guard2.record_outcome("Read", {"file_path": "p1.py", "offset": 1, "limit": 10}, "     1\tp1")
    guard2.record_outcome("Read", {"file_path": "p2.py", "offset": 1, "limit": 10}, "     1\tp2")
    b2 = guard2.record_intercept(guard2.check_before_call("Grep", args))  # type: ignore[arg-type]
    assert b2.consecutive_intercepts == 1  # decayed 1 -> 0 before incrementing back to 1

    # Workspace mutation resets consecutive intercepts to 0 immediately
    guard2.record_outcome("Edit", {"file_path": "p1.py"}, "Edited p1.py", mutates=True)
    guard2.record_outcome("Grep", args, "same")
    guard2.record_outcome("Grep", args, "same")
    b3 = guard2.record_intercept(guard2.check_before_call("Grep", args))  # type: ignore[arg-type]
    assert b3.consecutive_intercepts == 1


# ==================================================================================================
# 4. TIER 3 (LLM): PURE HELPERS + REAL LOOPBACK HTTP SERVER INTEGRATION
# ==================================================================================================


def test_tier3_prompt_parser_and_cadence_helpers():
    steps = [
        StepDigest(
            step=i,
            tool_name="Read",
            args_brief=f"file_path=app.py, offset=1, limit={10 + i}",
            status="ok",
            digest="def main(): pass",
            novel=(i == 1),
            redundant=(i > 1),
            mutates=False,
            target_path="app.py",
            search_key=None,
            result_hash=f"h{i}",
        )
        for i in range(1, 13)
    ]
    msgs = build_llm_judge_prompt("Fix bug in parser.py", steps)
    assert len(msgs) == 2
    assert msgs[0]["role"] == "system"
    assert msgs[1]["role"] == "user"
    assert "Fix bug in parser.py" in msgs[1]["content"]
    # Compact: only last 10 steps included
    assert "3 | Read(" in msgs[1]["content"]
    assert "12 | Read(" in msgs[1]["content"]
    assert "\n1 | Read(" not in msgs[1]["content"]
    assert len(msgs[0]["content"]) + len(msgs[1]["content"]) < 2600

    # Strict JSON parser
    v = parse_llm_judge_verdict('{"stuck": true, "confidence": 0.88, "reason": "spinning", "suggested_pivot": "edit app.py"}')
    assert v == LoopJudgeVerdict(stuck=True, confidence=0.88, reason="spinning", suggested_pivot="edit app.py")
    vf = parse_llm_judge_verdict('```json\n{"stuck": false, "confidence": 0.2, "reason": "ok", "suggested_pivot": ""}\n```')
    assert vf == LoopJudgeVerdict(stuck=False, confidence=0.2, reason="ok", suggested_pivot="")

    for bad in (
        "",
        "not json at all",
        "[]",
        '{"stuck": "yes", "confidence": 0.9}',
        '{"stuck": true, "confidence": true}',
        '{"stuck": true, "confidence": 1.5}',
        '{"stuck": true, "confidence": -0.1}',
        '{"stuck": true, "confidence": "0.9"}',
        '{"stuck": true, "confidence": 0.9, "reason": 123}',
    ):
        assert parse_llm_judge_verdict(bad) is None

    # Cadence & cooldown
    assert should_run_llm_judge(0, single_slot=True, lower_layers_enabled=True) is False
    assert should_run_llm_judge(11, single_slot=True, lower_layers_enabled=True) is False
    assert should_run_llm_judge(12, single_slot=True, lower_layers_enabled=True) is True
    assert should_run_llm_judge(7, single_slot=False, lower_layers_enabled=True) is False
    assert should_run_llm_judge(8, single_slot=False, lower_layers_enabled=True) is True
    assert should_run_llm_judge(9, single_slot=True, lower_layers_enabled=False) is False
    assert should_run_llm_judge(10, single_slot=True, lower_layers_enabled=False) is True
    # Cooldown prevents firing immediately on next turn
    assert should_run_llm_judge(13, single_slot=True, lower_layers_enabled=True, turns_since_last_judge=1) is False
    assert should_run_llm_judge(24, single_slot=True, lower_layers_enabled=True, turns_since_last_judge=12) is True


@pytest.mark.asyncio
async def test_tier3_real_loopback_http_fires_on_stagnation_and_injects_pivot(tmp_path: Path):
    target = tmp_path / "notes.txt"
    target.write_text("line1\nline2\nline3\n", encoding="utf-8")

    judge_calls: list[dict[str, Any]] = []
    main_turns = 0
    saw_pivot_in_main = False

    def handler(idx: int, body: dict[str, Any]) -> tuple[int, str, list[dict[str, Any]], float]:
        nonlocal main_turns, saw_pivot_in_main
        if _is_loop_judge_request(body):
            judge_calls.append(body)
            verdict = {
                "stuck": True,
                "confidence": 0.92,
                "reason": "Agent repeatedly reads the same short notes.txt without progressing.",
                "suggested_pivot": "Stop re-reading notes.txt and summarize the answer directly.",
            }
            return 200, json.dumps(verdict), [], 0.0

        main_turns += 1
        all_text = "\n".join(str(m.get("content") or "") for m in body.get("messages") or [])
        if "Stop re-reading notes.txt and summarize the answer directly." in all_text:
            saw_pivot_in_main = True
            return 200, "PIVOT_APPLIED_DONE", [], 0.0

        # Repeat identical Read while Rule & State are peeled off so stagnation reaches 10 turns
        return 200, "", [{"id": f"r_{main_turns}", "name": "Read", "arguments": {"file_path": "notes.txt"}}], 0.0

    with LoopbackOpenAIServer(handler) as server:
        pool = ModelPool()
        model = pool.add_node(
            ModelNodeConfig(name="lead", base_url=server.base_url, model="test-model", tier="tier1", max_concurrency=1)
        )
        pool.routing.lead = "lead"
        agent = make_agent(
            tmp_path,
            model,
            model_pool=pool,
            mode="default",
            max_turns=20,
            guards={"loop_guard_rules": False, "loop_guard_state": False, "loop_guard_llm": True},
        )
        events = [e async for e in query("Summarize notes.txt", agent)]

    done = events[-1]
    assert isinstance(done, ev.Done) and done.stop_reason == "end_turn"
    assert "PIVOT_APPLIED_DONE" in done.final_text
    assert saw_pivot_in_main is True
    # Single-slot with lower layers off: Turn 1 novel + Turns 2..11 (10 stagnant) -> Tier 3 fires at turn 11 -> Turn 12 pivots!
    assert len(judge_calls) == 1
    assert main_turns == 12
    assert any(
        isinstance(e, ev.Notice) and "語意迴圈裁判" in e.text
        for e in events
    )
    _assert_message_pairing(agent.scope.session.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["http_500", "timeout", "garbage_json"])
async def test_tier3_real_loopback_http_fails_open_on_error_timeout_and_garbage(
    tmp_path: Path, failure_mode: str
):
    target = tmp_path / "notes.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")

    judge_calls = 0
    main_turns = 0

    def handler(idx: int, body: dict[str, Any]) -> tuple[int, str, list[dict[str, Any]], float]:
        nonlocal judge_calls, main_turns
        if _is_loop_judge_request(body):
            judge_calls += 1
            if failure_mode == "http_500":
                return 500, "upstream judge crash", [], 0.0
            if failure_mode == "timeout":
                return 200, '{"stuck": true, "confidence": 0.99, "reason": "late", "suggested_pivot": "x"}', [], 2.0
            return 200, "THIS IS NOT JSON {{{", [], 0.0

        main_turns += 1
        if main_turns <= 11:
            return 200, "", [{"id": f"r_{main_turns}", "name": "Read", "arguments": {"file_path": "notes.txt"}}], 0.0
        return 200, f"FAIL_OPEN_OK_{failure_mode}", [], 0.0

    with without_overrides():
        set_constant_overrides({"LOOP_GUARD_LLM_TIMEOUT_S": 1.0, "MODEL_TRANSIENT_RETRIES": 0})
        with LoopbackOpenAIServer(handler) as server:
            model = OpenAIModel(base_url=server.base_url, api_key="local", model="test-model")
            agent = make_agent(
                tmp_path,
                model,
                mode="default",
                max_turns=20,
                guards={"loop_guard_rules": False, "loop_guard_state": False, "loop_guard_llm": True},
            )
            events = [e async for e in query("Read notes", agent)]

    done = events[-1]
    assert isinstance(done, ev.Done) and done.stop_reason == "end_turn"
    assert f"FAIL_OPEN_OK_{failure_mode}" in done.final_text
    assert judge_calls == 1
    _assert_message_pairing(agent.scope.session.messages)


@pytest.mark.asyncio
async def test_tier3_never_fires_on_healthy_novel_pagination_workflow(tmp_path: Path):
    big = tmp_path / "huge.py"
    big.write_text("\n".join(f"LINE_{i:04d} = {i}" for i in range(1, 700)), encoding="utf-8")

    judge_calls = 0
    page = 0

    def handler(idx: int, body: dict[str, Any]) -> tuple[int, str, list[dict[str, Any]], float]:
        nonlocal judge_calls, page
        if _is_loop_judge_request(body):
            judge_calls += 1
            return 200, '{"stuck": false, "confidence": 0.0, "reason": "", "suggested_pivot": ""}', [], 0.0
        if page < 12:
            offset = page * 50 + 1
            page += 1
            return (
                200,
                "",
                [{"id": f"p_{page}", "name": "Read", "arguments": {"file_path": "huge.py", "offset": offset, "limit": 50}}],
                0.0,
            )
        return 200, "PAGINATION_HEALTHY_DONE", [], 0.0

    with LoopbackOpenAIServer(handler) as server:
        model = OpenAIModel(base_url=server.base_url, api_key="local", model="test-model")
        agent = make_agent(tmp_path, model, mode="default", max_turns=20)
        events = [e async for e in query("Read huge.py page by page", agent)]

    done = events[-1]
    assert isinstance(done, ev.Done) and done.stop_reason == "end_turn"
    assert "PAGINATION_HEALTHY_DONE" in done.final_text
    assert judge_calls == 0


@pytest.mark.asyncio
async def test_tier3_routes_to_tier2_auxiliary_node_and_protects_single_slot_kv(tmp_path: Path):
    target = tmp_path / "notes.txt"
    target.write_text("x\ny\n", encoding="utf-8")

    tier1_judge_calls = 0
    tier2_judge_calls = 0
    main_turns = 0

    def tier1_handler(idx: int, body: dict[str, Any]) -> tuple[int, str, list[dict[str, Any]], float]:
        nonlocal tier1_judge_calls, main_turns
        if _is_loop_judge_request(body):
            tier1_judge_calls += 1
            return 200, '{"stuck": false, "confidence": 0.1, "reason": "", "suggested_pivot": ""}', [], 0.0
        main_turns += 1
        all_text = "\n".join(str(m.get("content") or "") for m in body.get("messages") or [])
        if "TIER2_PIVOT_TOKEN" in all_text:
            return 200, "ROUTED_TO_TIER2_OK", [], 0.0
        return 200, "", [{"id": f"t_{main_turns}", "name": "Read", "arguments": {"file_path": "notes.txt"}}], 0.0

    def tier2_handler(idx: int, body: dict[str, Any]) -> tuple[int, str, list[dict[str, Any]], float]:
        nonlocal tier2_judge_calls
        if _is_loop_judge_request(body):
            tier2_judge_calls += 1
            return (
                200,
                json.dumps(
                    {
                        "stuck": True,
                        "confidence": 0.91,
                        "reason": "Stuck repeating notes.txt",
                        "suggested_pivot": "TIER2_PIVOT_TOKEN",
                    }
                ),
                [],
                0.0,
            )
        return 200, "unexpected", [], 0.0

    with LoopbackOpenAIServer(tier1_handler) as s1, LoopbackOpenAIServer(tier2_handler) as s2:
        pool = ModelPool()
        lead_model = pool.add_node(ModelNodeConfig(name="lead", base_url=s1.base_url, model="m1", tier="tier1", max_concurrency=1))
        pool.add_node(ModelNodeConfig(name="fast", base_url=s2.base_url, model="m2", tier="tier2", max_concurrency=1))
        pool.routing.lead = "lead"

        agent = make_agent(
            tmp_path,
            lead_model,
            model_pool=pool,
            mode="default",
            max_turns=20,
            guards={"loop_guard_rules": False, "loop_guard_state": False, "loop_guard_llm": True},
        )
        events = [e async for e in query("Inspect notes", agent)]

    done = events[-1]
    assert isinstance(done, ev.Done) and done.stop_reason == "end_turn"
    assert "ROUTED_TO_TIER2_OK" in done.final_text
    # Fired at 8 stagnant turns (turn 9 = 1 novel + 8 stagnant) on tier2, ZERO calls on tier1!
    assert tier1_judge_calls == 0
    assert tier2_judge_calls == 1
    assert main_turns == 10


@pytest.mark.asyncio
async def test_tier3_subagent_never_acquires_subagent_semaphore_and_skips_shared_endpoint(tmp_path: Path):
    target = tmp_path / "notes.txt"
    target.write_text("subagent data\n", encoding="utf-8")

    # 1. Subagent on single shared endpoint with subagent_semaphore HELD: must skip cleanly, ZERO deadlock!
    shared_judge_calls = 0
    sub_turns = 0

    def shared_handler(idx: int, body: dict[str, Any]) -> tuple[int, str, list[dict[str, Any]], float]:
        nonlocal shared_judge_calls, sub_turns
        if _is_loop_judge_request(body):
            shared_judge_calls += 1
            return 200, '{"stuck": true, "confidence": 0.9, "reason": "x", "suggested_pivot": "y"}', [], 0.0
        sub_turns += 1
        if sub_turns <= 12:
            return 200, "", [{"id": f"s_{sub_turns}", "name": "Read", "arguments": {"file_path": "notes.txt"}}], 0.0
        return 200, "SUBAGENT_SHARED_NO_DEADLOCK", [], 0.0

    with LoopbackOpenAIServer(shared_handler) as server:
        pool = ModelPool()
        model = pool.add_node(ModelNodeConfig(name="lead", base_url=server.base_url, model="m1", tier="tier1", max_concurrency=1))
        pool.routing.lead = "lead"
        sub = make_agent(
            tmp_path,
            model,
            model_pool=pool,
            mode="default",
            depth=1,
            max_turns=16,
            guards={"loop_guard_rules": False, "loop_guard_state": False, "loop_guard_llm": True},
        )
        # Hold subagent_semaphore as real subagent runner does for the whole query!
        async with model.endpoint.subagent_semaphore:
            async with asyncio.timeout(10.0):
                events = [e async for e in query("Subagent shared test", sub)]

    done = events[-1]
    assert isinstance(done, ev.Done) and done.stop_reason == "end_turn"
    assert "SUBAGENT_SHARED_NO_DEADLOCK" in done.final_text
    assert shared_judge_calls == 0

    # 2. Subagent with a separate tier2 auxiliary endpoint: runs Tier 3 cleanly even while BOTH endpoints'
    #    subagent_semaphores are held (proving Tier 3 never acquires subagent_semaphore!).
    t2_judge_calls = 0
    sub2_turns = 0

    def sub2_main_handler(idx: int, body: dict[str, Any]) -> tuple[int, str, list[dict[str, Any]], float]:
        nonlocal sub2_turns
        sub2_turns += 1
        all_text = "\n".join(str(m.get("content") or "") for m in body.get("messages") or [])
        if "SUB_T2_PIVOT" in all_text:
            return 200, "SUBAGENT_TIER2_NO_DEADLOCK", [], 0.0
        return 200, "", [{"id": f"u_{sub2_turns}", "name": "Read", "arguments": {"file_path": "notes.txt"}}], 0.0

    def sub2_aux_handler(idx: int, body: dict[str, Any]) -> tuple[int, str, list[dict[str, Any]], float]:
        nonlocal t2_judge_calls
        t2_judge_calls += 1
        return (
            200,
            json.dumps({"stuck": True, "confidence": 0.9, "reason": "looping", "suggested_pivot": "SUB_T2_PIVOT"}),
            [],
            0.0,
        )

    with LoopbackOpenAIServer(sub2_main_handler) as s_main, LoopbackOpenAIServer(sub2_aux_handler) as s_aux:
        pool2 = ModelPool()
        m_main = pool2.add_node(ModelNodeConfig(name="lead", base_url=s_main.base_url, model="m1", tier="tier1", max_concurrency=1))
        m_aux = pool2.add_node(ModelNodeConfig(name="aux", base_url=s_aux.base_url, model="m2", tier="tier2", max_concurrency=2))
        pool2.routing.lead = "lead"
        sub2 = make_agent(
            tmp_path,
            m_main,
            model_pool=pool2,
            mode="default",
            depth=1,
            max_turns=16,
            guards={"loop_guard_rules": False, "loop_guard_state": False, "loop_guard_llm": True},
        )
        # Hold m_main.endpoint.subagent_semaphore (as subagent runner does); aux has free slots
        async with m_main.endpoint.subagent_semaphore:
            async with asyncio.timeout(10.0):
                events2 = [e async for e in query("Subagent tier2 test", sub2)]

    done2 = events2[-1]
    assert isinstance(done2, ev.Done) and done2.stop_reason == "end_turn"
    assert "SUBAGENT_TIER2_NO_DEADLOCK" in done2.final_text
    assert t2_judge_calls == 1
