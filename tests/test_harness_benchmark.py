"""Zero-mock behavior tests for the Harness Engineering Ablation Track & Memory Recall Gate.

Tests:
  - `--track harness --dry-run` (all compaction_retention & memory_cross_session tasks:
    negative=FAIL, oracle=PASS, real git repos, hidden pytest graders)
  - `benchmarks/eval_memory_recall.py` deterministic zero-GPU keyword benchmark over
    tests/fixtures/memory_eval/ (48 files / 60 queries)
  - Open-source LoCoMo loader + deterministic Token-F1 / Exact-Match grader on a real
    LoCoMo-format JSON fixture
  - `PennaRunner` ablation knobs (`penna_no_memory`, `penna_no_compact`,
    `penna_compact_stress`, `penna_no_guard`) and `parse_penna_telemetry` counting
    `compaction_done` & `memory_selected`
  - Multi-session `setup_prompts` execution against a real local loopback OpenAI server
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from benchmarks import eval_memory_recall, harness_tasks, open_tasks, run_bench
from benchmarks.runners import (
    RUNNER_REGISTRY,
    PennaRunner,
    build_runner,
    parse_penna_telemetry,
)
from benchmarks.tasks import CACHE_ROOT, GradeResult, TaskSpec

_HAS_OPEN_CACHE = any(
    p.is_file()
    for root in (CACHE_ROOT / "bfcl_v4", CACHE_ROOT / "tau_bench", CACHE_ROOT / "aa" / "livecodebench")
    if root.is_dir()
    for p in root.rglob("*")
)
_SKIP_NO_OPEN_CACHE = pytest.mark.skipif(
    not _HAS_OPEN_CACHE,
    reason=f"Open-track benchmark datasets not cached under {CACHE_ROOT}",
)


def test_harness_track_dry_run_verifies_all_tasks() -> None:
    rc = run_bench.main(["--track", "harness", "--dry-run"])
    assert rc == 0


def test_ablation_runners_registered_and_isolated() -> None:
    for name in (
        "penna",
        "penna_no_memory",
        "penna_no_compact",
        "penna_compact_stress",
        "penna_no_guard",
        "penna_no_subagent",
    ):
        assert name in RUNNER_REGISTRY

    with tempfile.TemporaryDirectory(prefix="penna_ablation_cfg_") as td:
        base = Path(td)

        # penna_no_memory disables auto_memory and memory_extraction
        r_nomem = build_runner("penna_no_memory", base_url="http://127.0.0.1:0/v1", model="m")
        assert isinstance(r_nomem, PennaRunner)
        env1: dict[str, str] = {}
        h1 = base / "nomem"
        r_nomem._prepare_isolation(h1, env1)
        cfg1 = json.loads((h1 / "settings.json").read_text(encoding="utf-8"))["config"]
        assert cfg1["auto_memory"] is False
        assert cfg1["memory_extraction"] is False
        assert cfg1["memory_recall"] == "index_only"

        # penna_no_compact pushes compaction thresholds to 1.0 + sync
        r_nocmp = build_runner("penna_no_compact", base_url="http://127.0.0.1:0/v1", model="m")
        assert isinstance(r_nocmp, PennaRunner)
        env2: dict[str, str] = {}
        h2 = base / "nocmp"
        r_nocmp._prepare_isolation(h2, env2)
        cfg2 = json.loads((h2 / "settings.json").read_text(encoding="utf-8"))["config"]
        assert cfg2["compaction_strategy"] == "sync"
        assert cfg2["compact_threshold"] == 1.0
        assert cfg2["compact_clear_ratio"] == 1.0

        # penna_compact_stress defaults to tight 12000 context window & proactive ratios
        r_stress = build_runner("penna_compact_stress", base_url="http://127.0.0.1:0/v1", model="m")
        assert isinstance(r_stress, PennaRunner)
        env3: dict[str, str] = {}
        h3 = base / "stress"
        r_stress._prepare_isolation(h3, env3)
        cfg3 = json.loads((h3 / "settings.json").read_text(encoding="utf-8"))["config"]
        assert cfg3["context_tokens"] == 12000
        assert env3["AGENT_CONTEXT_TOKENS"] == "12000"
        assert cfg3["compact_threshold"] == 0.60
        assert cfg3["compact_clear_ratio"] == 0.45

        # penna_no_guard disables all 3 loop guard layers
        r_noguard = build_runner("penna_no_guard", base_url="http://127.0.0.1:0/v1", model="m")
        assert isinstance(r_noguard, PennaRunner)
        env4: dict[str, str] = {}
        h4 = base / "noguard"
        r_noguard._prepare_isolation(h4, env4)
        cfg4 = json.loads((h4 / "settings.json").read_text(encoding="utf-8"))["config"]
        assert cfg4["loop_guard_rules"] is False
        assert cfg4["loop_guard_state"] is False
        assert cfg4["loop_guard_llm"] is False

        # penna_no_subagent denies Agent tool in settings.json
        r_nosub = build_runner("penna_no_subagent", base_url="http://127.0.0.1:0/v1", model="m")
        assert isinstance(r_nosub, PennaRunner)
        env5: dict[str, str] = {}
        h5 = base / "nosub"
        r_nosub._prepare_isolation(h5, env5)
        denied5 = json.loads((h5 / "settings.json").read_text(encoding="utf-8"))["permissions"]["deny"]
        assert "Agent" in denied5


def test_parse_penna_telemetry_counts_compaction_and_memory() -> None:
    stdout_events = [
        {"type": "memory_selected", "memories": [{"slug": "a.md"}, {"slug": "b.md"}], "candidates": 10, "method": "keyword"},
        {"type": "compaction_done", "kind": "clear", "tokens_before": 9000, "tokens_after": 5000},
        {"type": "compaction_done", "kind": "summary", "tokens_before": 11000, "tokens_after": 3200},
        {"type": "subagent_spawned", "name": "sub1", "description": "fix alpha"},
        {"type": "worktree_created", "task_id": "sub1-a1", "path": "/tmp/wt", "branch": "agent/task-sub1-a1"},
        {"type": "done", "final_text": "FINAL_ANSWER: ok", "stop_reason": "end_turn", "turns": 4},
    ]
    tel = parse_penna_telemetry(stdout_events, [])
    assert tel["compaction_count"] == 2
    assert tel["memories_selected"] == 2
    assert tel["subagent_spawns"] == 1
    assert tel["worktrees_created"] == 1
    assert tel["final_text"] == "FINAL_ANSWER: ok"


def test_harness_smoke_profile_dry_run() -> None:
    assert run_bench.main(["--track", "harness", "--profile", "smoke", "--dry-run"]) == 0


@_SKIP_NO_OPEN_CACHE
def test_open_track_smoke_profile_dry_run() -> None:
    assert run_bench.main(["--track", "open", "--profile", "smoke", "--dry-run"]) == 0


def test_open_track_loader_and_dry_run_with_synthetic_cache(tmp_path: Path) -> None:
    bfcl_dir = tmp_path / "bfcl_v4"
    (bfcl_dir / "possible_answer").mkdir(parents=True)
    (bfcl_dir / "memory_prereq_conversation").mkdir(parents=True)
    (bfcl_dir / "BFCL_v4_memory.json").write_text(
        json.dumps([
            {
                "id": "mem_demo_1",
                "scenario": "customer",
                "question": [[{"role": "user", "content": "What color did Alex pick for the mug?"}]],
            }
        ]),
        encoding="utf-8",
    )
    (bfcl_dir / "possible_answer" / "BFCL_v4_memory.json").write_text(
        json.dumps([{"id": "mem_demo_1", "ground_truth": ["cobalt blue"]}]),
        encoding="utf-8",
    )
    (bfcl_dir / "memory_prereq_conversation" / "memory_customer.json").write_text(
        json.dumps([
            {
                "topic": "Order",
                "question": [[{"role": "user", "content": "Alex ordered a cobalt blue mug."}]],
            }
        ]),
        encoding="utf-8",
    )
    tasks, skipped = open_tasks.load_open_tasks(profile="smoke", cache=tmp_path)
    assert len(tasks) == 1
    assert tasks[0].axis == "open_bfcl_v4_memory"
    assert any(s["dataset"] == "livecodebench_v6" for s in skipped)
    assert run_bench.run_dry_run(tasks, tier=1, harnesses=["penna"], track="open", profile="smoke") == 0


def test_harbor_presets_and_profiles_yaml() -> None:
    from benchmarks.harbor import run_harbor

    for preset, profile, expected_ds, expected_n in (
        ("terminal-bench-2", "smoke", "terminal-bench", 3),
        ("swebench-lite", "smoke", "swebench-lite", 3),
        ("swebench-verified", "quick", "swebench-verified", 15),
        ("swebench-verified", "full", "swebench-verified", None),
    ):
        args = run_harbor._parse_args(["--preset", preset, "--profile", profile, "--base-url", "http://127.0.0.1:8080/v1", "--model", "qwen3"])
        cfg = run_harbor.build_run_config(args)
        assert cfg.dataset_name == expected_ds
        assert cfg.n_tasks == expected_n
        yaml_text = run_harbor.render_harbor_yaml(cfg)
        assert expected_ds in yaml_text


def test_eval_memory_recall_offline_keyword_corpus() -> None:
    res = asyncio.run(eval_memory_recall.evaluate_corpus(mode="keyword", split="all"))
    assert res["memory_files"] == 48
    overall = res["summary"]["all"]
    assert overall["queries"] == 60
    assert "dev" in res["summary"]
    assert "heldout" in res["summary"]
    assert res["summary"]["dev"]["queries"] == 45
    assert res["summary"]["heldout"]["queries"] == 15
    assert 0.0 < overall["micro_f1"] <= 1.0
    md = eval_memory_recall.render_markdown_report(res)
    assert "# Penna Memory Recall Benchmark" in md
    assert "`heldout`" in md


def test_locomo_loader_and_deterministic_f1_grader(tmp_path: Path) -> None:
    sample_locomo = [
        {
            "sample_id": "conv_demo",
            "conversation": {
                "session_1_date_time": "1:56 pm on 8 May, 2023",
                "session_1": [
                    {"speaker": "Alice", "dia_id": "D1:1", "text": "I moved to Kyoto in April 2023."},
                    {"speaker": "Bob", "dia_id": "D1:2", "text": "Awesome! Do you still adopt rescue cats?"},
                ],
                "session_2_date_time": "4:10 pm on 15 June, 2023",
                "session_2": [
                    {"speaker": "Alice", "dia_id": "D2:1", "text": "Yes, I adopted a tabby named Mochi."},
                ],
            },
            "qa": [
                {"question": "When did Alice move to Kyoto?", "answer": "April 2023", "category": 2},
                {"question": "What is the name of Alice's tabby cat?", "answer": "Mochi", "category": 1},
                {"question": "Unanswerable adversarial?", "answer": "N/A", "category": 5},
            ],
        }
    ]
    locomo_file = tmp_path / "locomo10.json"
    locomo_file.write_text(json.dumps(sample_locomo), encoding="utf-8")

    tasks, skipped = harness_tasks.load_locomo_tasks(locomo_path=locomo_file, profile="quick")
    assert skipped == []
    assert len(tasks) == 2  # category 5 skipped
    for task in tasks:
        sb = tmp_path / f"sb_{task.id}"
        sb.mkdir()
        task.prepare_sandbox(sb)
        assert (sb / "sessions" / "session_01.md").is_file()
        assert (sb / "sessions" / "session_02.md").is_file()
        assert task.oracle_apply is not None
        assert task.negative_apply is not None
        ok_txt, ok_tr = task.oracle_apply(sb)
        assert task.grade(sb, ok_txt, ok_tr).passed is True
        neg_txt, neg_tr = task.negative_apply(sb)
        assert task.grade(sb, neg_txt, neg_tr).passed is False


def test_penna_runner_multi_session_setup_prompts_loopback(tmp_path: Path) -> None:
    """Verify PennaRunner executes setup_prompts then eval prompt in separate sessions sharing PENNA_HOME."""
    seen_prompts: list[str] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/v1/models":
                body = json.dumps({"data": [{"id": "loopback-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            user_msgs = [m.get("content", "") for m in (req.get("messages") or []) if m.get("role") == "user"]
            with lock:
                seen_prompts.append(str(user_msgs[-1] if user_msgs else ""))
                call_num = len(seen_prompts)
            reply = "SETUP_ACK" if call_num == 1 else "FINAL_ANSWER: SESSION2_OK"
            if req.get("stream"):
                chunks = [
                    {"id": f"c{call_num}", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"role": "assistant", "content": reply}, "finish_reason": None}]},
                    {"id": f"c{call_num}", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 50, "completion_tokens": 10}},
                ]
                sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
                raw = sse.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                body = json.dumps({
                    "id": f"c{call_num}",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        def prep(sb: Path) -> None:
            (sb / "readme.txt").write_text("demo\n", encoding="utf-8")

        def grade(_sb: Path, text: str, _tr: list[dict[str, Any]]) -> GradeResult:
            ok = "SESSION2_OK" in text
            return GradeResult(ok, "matched SESSION2_OK" if ok else f"got {text!r}")

        task = TaskSpec(
            id="demo_two_session",
            axis="memory_cross_session",
            source_dataset="test",
            setup_prompts=("Session 1 setup prompt",),
            prompt="Session 2 eval prompt",
            prepare_sandbox=prep,
            grade=grade,
        )
        runner = PennaRunner(
            base_url=f"http://127.0.0.1:{port}/v1",
            model="loopback-model",
            timeout_s=60.0,
        )
        metrics = runner.run_task(task, artifact_dir=tmp_path / "raw")
        assert metrics.passed is True
        assert len(seen_prompts) == 2
        assert "Session 1 setup prompt" in seen_prompts[0]
        assert "Session 2 eval prompt" in seen_prompts[1]
        assert metrics.turns >= 2
    finally:
        server.shutdown()
        server.server_close()
