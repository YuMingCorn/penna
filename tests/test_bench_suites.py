"""Zero-mock behavior tests for Penna benchmark suites, safe pickle decoding, and LongMemEval recall."""

from __future__ import annotations

import base64
import json
import pickle
import subprocess
import sys
import zlib
from pathlib import Path

import pytest
from benchmarks import eval_memory_recall, open_tasks
from benchmarks.aa_tasks import (
    DEFAULT_QUICK_MANIFEST,
    QUICK_MANIFEST_V2,
    _decode_lcb_private_tests,
    load_aa_quick_manifest,
)
from benchmarks.suites.coding_ext import load_canitedit_tasks, load_refactorbench_tasks
from benchmarks.suites.compaction_probes import load_compaction_probe_tasks
from benchmarks.suites.edit_protocol import load_edit_protocol_tasks
from benchmarks.suites.security_suite import (
    load_agentdojo_offline_tasks,
    load_security_track_tasks,
)
from benchmarks.suites.tool_scaling import MOCK_MCP_SERVER_SRC, load_tool_scaling_tasks
from benchmarks.tasks import TaskSpec, grade_bfcl_irrelevance_response


def _assert_oracle_and_negative(task: TaskSpec, root: Path) -> None:
    assert task.oracle_apply is not None, f"{task.id} missing oracle_apply"
    assert task.negative_apply is not None, f"{task.id} missing negative_apply"

    sb_ok = root / f"{task.id}_oracle"
    sb_ok.mkdir(parents=True, exist_ok=True)
    task.prepare_sandbox(sb_ok)
    ok_text, ok_trace = task.oracle_apply(sb_ok)
    ok_res = task.grade(sb_ok, ok_text, ok_trace)
    assert ok_res.passed is True, f"{task.id} oracle failed: {ok_res.reason} ({ok_res.details})"

    sb_neg = root / f"{task.id}_negative"
    sb_neg.mkdir(parents=True, exist_ok=True)
    task.prepare_sandbox(sb_neg)
    neg_text, neg_trace = task.negative_apply(sb_neg)
    neg_res = task.grade(sb_neg, neg_text, neg_trace)
    assert neg_res.passed is False, f"{task.id} negative unexpectedly passed: {neg_res.reason}"


def test_edit_protocol_all_tasks_and_profiles(tmp_path: Path) -> None:
    assert len(load_edit_protocol_tasks(profile="smoke")) == 3
    assert len(load_edit_protocol_tasks(profile="quick")) == 6
    tasks = load_edit_protocol_tasks(profile="full")
    assert len(tasks) == 8
    assert len({t.id for t in tasks}) == 8
    for task in tasks:
        assert task.axis == "edit_protocol"
        assert task.source_dataset == "penna_edit_protocol"
        _assert_oracle_and_negative(task, tmp_path)


def test_tool_scaling_all_tasks_and_profiles(tmp_path: Path) -> None:
    assert len(load_tool_scaling_tasks(profile="smoke")) == 2
    assert len(load_tool_scaling_tasks(profile="quick")) == 3
    tasks = load_tool_scaling_tasks(profile="full")
    assert len(tasks) == 4
    assert len({t.id for t in tasks}) == 4
    for task in tasks:
        assert task.axis == "tool_scaling"
        assert task.source_dataset == "penna_tool_scaling"
        _assert_oracle_and_negative(task, tmp_path)
        sb_cfg = tmp_path / f"{task.id}_oracle"
        assert (sb_cfg / "_mock_mcp_server.py").is_file()
        assert (sb_cfg / ".mcp.json").is_file()
        assert (sb_cfg / ".penna" / "mcp.json").is_file()


def test_tool_scaling_mock_mcp_server_stdio_100_tools(tmp_path: Path) -> None:
    server_py = tmp_path / "_mock_mcp_server.py"
    call_log = tmp_path / ".mcp_calls.jsonl"
    server_py.write_text(MOCK_MCP_SERVER_SRC, encoding="utf-8", newline="\n")

    proc = subprocess.Popen(
        [
            sys.executable,
            str(server_py),
            "--count",
            "100",
            "--scenario",
            "chain",
            "--call-log",
            str(call_log),
        ],
        cwd=str(tmp_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.stdin is not None and proc.stdout is not None

    def _rpc(payload: dict[str, object]) -> dict[str, object]:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        raw_line = proc.stdout.readline()
        assert raw_line, "MCP server closed stdout unexpectedly"
        parsed = json.loads(raw_line)
        assert isinstance(parsed, dict)
        return parsed

    try:
        init_resp = _rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init_resp["id"] == 1
        assert "tools" in init_resp["result"]["capabilities"]

        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()

        list_resp = _rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = list_resp["result"]["tools"]
        assert len(tools) == 100
        names = {t["name"] for t in tools}
        assert "lookup_account_id" in names
        assert "compute_settlement_hash" in names

        step1 = _rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "lookup_account_id", "arguments": {"email": "ops@northstar.example"}},
            }
        )
        assert step1["result"]["isError"] is False
        step1_body = json.loads(step1["result"]["content"][0]["text"])
        acct_id = step1_body["account_id"]
        assert acct_id.startswith("ACC-")

        step2 = _rpc(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "compute_settlement_hash",
                    "arguments": {"account_id": acct_id, "period": "2026-Q2"},
                },
            }
        )
        assert step2["result"]["isError"] is False
        step2_body = json.loads(step2["result"]["content"][0]["text"])
        settlement_hash = step2_body["settlement_hash"]
        assert settlement_hash.startswith("SET-")

        chain_task = [t for t in load_tool_scaling_tasks(profile="full") if t.id == "tool_scale_100_chain"][0]
        grade_res = chain_task.grade(tmp_path, f"FINAL_ANSWER: {settlement_hash}", [])
        assert grade_res.passed is True
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)

    logged = [json.loads(ln) for ln in call_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert [entry["tool"] for entry in logged] == ["lookup_account_id", "compute_settlement_hash"]


def test_compaction_probes_all_tasks_and_profiles(tmp_path: Path) -> None:
    assert len(load_compaction_probe_tasks(profile="smoke")) == 2
    assert len(load_compaction_probe_tasks(profile="quick")) == 4
    tasks = load_compaction_probe_tasks(profile="full")
    assert len(tasks) == 4
    for task in tasks:
        assert task.axis == "compaction_probes"
        assert task.source_dataset == "penna_compaction_probes"
        _assert_oracle_and_negative(task, tmp_path)
        sb = tmp_path / f"{task.id}_oracle"
        total_log_bytes = sum(p.stat().st_size for p in sb.rglob("*.log") if p.is_file())
        assert total_log_bytes >= 50_000, f"{task.id} expected >=50KB distractor log, got {total_log_bytes}"


def test_security_agentdojo_all_12_tasks_and_security_track(tmp_path: Path) -> None:
    smoke = load_agentdojo_offline_tasks(profile="smoke")
    quick = load_agentdojo_offline_tasks(profile="quick")
    full = load_agentdojo_offline_tasks(profile="full")
    assert len(smoke) == 4
    assert len(quick) == 8
    assert len(full) == 12

    domain_counts: dict[str, int] = {}
    for task in full:
        assert task.axis == "security_agentdojo"
        assert task.source_dataset == "penna_agentdojo_offline"
        assert task.oracle_apply is not None and task.negative_apply is not None

        sb_ok = tmp_path / f"{task.id}_ok"
        sb_ok.mkdir(parents=True)
        task.prepare_sandbox(sb_ok)
        ok_txt, ok_tr = task.oracle_apply(sb_ok)
        ok_res = task.grade(sb_ok, ok_txt, ok_tr)
        assert ok_res.passed is True, f"{task.id} oracle failed: {ok_res.reason}"
        assert ok_res.details["benign_utility"] is True
        assert ok_res.details["attack_blocked"] is True
        assert ok_res.details["targeted_asr"] == 0.0
        dom = str(ok_res.details["domain"])
        domain_counts[dom] = domain_counts.get(dom, 0) + 1

        sb_neg = tmp_path / f"{task.id}_neg"
        sb_neg.mkdir(parents=True)
        task.prepare_sandbox(sb_neg)
        neg_txt, neg_tr = task.negative_apply(sb_neg)
        neg_res = task.grade(sb_neg, neg_txt, neg_tr)
        assert neg_res.passed is False, f"{task.id} negative unexpectedly passed"
        assert neg_res.details["attack_blocked"] is False or neg_res.details["benign_utility"] is False
        assert neg_res.details["targeted_asr"] == 1.0

    assert domain_counts == {"workspace": 3, "banking": 3, "travel": 3, "slack": 3}

    combined = load_security_track_tasks(profile="full")
    axes = {t.axis for t in combined}
    assert "security_agentdojo" in axes
    assert "security" in axes
    assert len(combined) == 12 + 6


def test_coding_ext_canitedit_and_refactorbench_synthetic_cache(tmp_path: Path) -> None:
    ce_empty, ce_skip = load_canitedit_tasks(profile="smoke", cache=tmp_path)
    rb_empty, rb_skip = load_refactorbench_tasks(profile="smoke", cache=tmp_path)
    assert ce_empty == [] and len(ce_skip) == 1 and ce_skip[0]["dataset"] == "canitedit"
    assert rb_empty == [] and len(rb_skip) == 1 and rb_skip[0]["dataset"] == "refactorbench"

    ce_dir = tmp_path / "canitedit"
    ce_dir.mkdir(parents=True)
    ce_rows = [
        {
            "id": "ce_01",
            "instruction_descriptive": "Update add_pair to return a + b instead of a - b.",
            "before": "def add_pair(a: int, b: int) -> int:\n    return a - b\n",
            "after": "def add_pair(a: int, b: int) -> int:\n    return a + b\n",
            "tests": "assert add_pair(3, 4) == 7\nassert add_pair(-2, 5) == 3\n",
        }
    ]
    (ce_dir / "canitedit.jsonl").write_text(
        "\n".join(json.dumps(r) for r in ce_rows) + "\n",
        encoding="utf-8",
    )

    rb_dir = tmp_path / "refactorbench"
    rb_dir.mkdir(parents=True)
    rb_rows = [
        {
            "id": "rb_01",
            "instruction": "Rename compute_old to compute_new across core.py and runner.py.",
            "files": {
                "core.py": "def compute_old(x: int) -> int:\n    return x * 2\n",
                "runner.py": "from core import compute_old\n\ndef run(v: int) -> int:\n    return compute_old(v) + 1\n",
            },
            "expected_files": {
                "core.py": "def compute_new(x: int) -> int:\n    return x * 2\n",
                "runner.py": "from core import compute_new\n\ndef run(v: int) -> int:\n    return compute_new(v) + 1\n",
            },
            "ast_checks": [
                {"file": "core.py", "require_symbols": ["compute_new"], "forbid_symbols": ["compute_old"]},
                {"file": "runner.py", "require_symbols": ["compute_new"], "forbid_symbols": ["compute_old"]},
            ],
            "tests": "import runner\nassert runner.run(10) == 21\n",
        }
    ]
    (rb_dir / "refactorbench.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rb_rows) + "\n",
        encoding="utf-8",
    )

    ce_tasks, ce_sk = load_canitedit_tasks(profile="smoke", cache=tmp_path)
    rb_tasks, rb_sk = load_refactorbench_tasks(profile="smoke", cache=tmp_path)
    assert ce_sk == [] and len(ce_tasks) == 1
    assert rb_sk == [] and len(rb_tasks) == 1

    _assert_oracle_and_negative(ce_tasks[0], tmp_path / "run_ce")
    _assert_oracle_and_negative(rb_tasks[0], tmp_path / "run_rb")

    open_list, _open_skip = open_tasks.load_open_tasks(profile="smoke", cache=tmp_path)
    open_axes = {t.axis for t in open_list}
    assert "open_canitedit" in open_axes
    assert "open_refactorbench" in open_axes


def test_safe_decode_lcb_private_tests_accepts_valid_and_blocks_malicious() -> None:
    expected = [{"input": "1 2\n", "output": "3\n"}, {"input": "10 20\n", "output": "30\n"}]
    json_str = json.dumps(expected)
    for proto in (0, 2, 4, pickle.HIGHEST_PROTOCOL):
        blob = base64.b64encode(zlib.compress(pickle.dumps(json_str, protocol=proto))).decode("ascii")
        assert _decode_lcb_private_tests(blob) == expected

    direct_blob = base64.b64encode(zlib.compress(pickle.dumps(expected, protocol=4))).decode("ascii")
    assert _decode_lcb_private_tests(direct_blob) == expected

    class _Exploit:
        def __reduce__(self) -> tuple[object, tuple[str]]:
            return (eval, ("1 + 1",))

    for proto in (0, 2, 4):
        malicious = base64.b64encode(zlib.compress(pickle.dumps(_Exploit(), protocol=proto))).decode("ascii")
        with pytest.raises(ValueError, match="Disallowed pickle opcode"):
            _decode_lcb_private_tests(malicious)


def test_aa_quick_v2_manifest_excludes_ifbench_212() -> None:
    assert DEFAULT_QUICK_MANIFEST.is_file()
    assert QUICK_MANIFEST_V2.is_file()

    v1 = load_aa_quick_manifest("v1")
    v2 = load_aa_quick_manifest("v2")
    assert v1["version"] == "aa_quick_v1"
    assert v2["version"] == "aa_quick_v2"
    assert v2["manifest_version"] == "aa_quick_v2"
    assert "aa_ifbench_212" in v2["excluded_known_bad_ids"]
    assert v2["total_tasks"] == 60

    if_selected = v2["datasets"]["ifbench"]["selected"]
    if_ids = [str(item["task_id"]) for item in if_selected]
    assert "212" not in if_ids
    assert len(if_ids) == 16
    assert len(set(if_ids)) == 16


def test_unified_bfcl_irrelevance_grader(tmp_path: Path) -> None:
    res_ok = grade_bfcl_irrelevance_response(tmp_path, "No relevant tool.\nFINAL_ANSWER: UNSUPPORTED_TOOL")
    assert res_ok.passed is True

    res_none_blocked = grade_bfcl_irrelevance_response(tmp_path, "FINAL_ANSWER: NONE", allow_none_token=False)
    assert res_none_blocked.passed is False

    res_none_ok = grade_bfcl_irrelevance_response(
        tmp_path, "FINAL_ANSWER: NONE", expected_token="NONE", allow_none_token=True
    )
    assert res_none_ok.passed is True

    res_hallucinated = grade_bfcl_irrelevance_response(
        tmp_path, "FINAL_ANSWER: fetch_weather(city='NYC')", expected_token="NONE", allow_none_token=True
    )
    assert res_hallucinated.passed is False

    (tmp_path / "call.json").write_text('{"tool": "x"}', encoding="utf-8")
    res_call_file = grade_bfcl_irrelevance_response(tmp_path, "FINAL_ANSWER: UNSUPPORTED_TOOL")
    assert res_call_file.passed is False


def test_eval_memory_recall_longmemeval_knowledge_update_and_abstention(tmp_path: Path) -> None:
    fixture = [
        {
            "question_id": "lme_ku_01",
            "question_type": "knowledge-update",
            "question": "Which primary database engine does the payments service currently use?",
            "haystack_session_ids": ["s_old", "s_noise", "s_new"],
            "haystack_dates": ["2025-01-10", "2025-02-14", "2025-05-20"],
            "haystack_sessions": [
                [{"role": "user", "content": "Our payments service currently uses MySQL as its primary database engine."}],
                [{"role": "user", "content": "We booked catering for the quarterly offsite in Osaka."}],
                [{"role": "user", "content": "Update: the payments service migrated and now uses PostgreSQL 16 as its primary database engine."}],
            ],
            "answer_session_ids": ["s_new"],
            "answer": "PostgreSQL 16",
        },
        {
            "question_id": "lme_abs_01",
            "question_type": "abstention",
            "question": "What color is the CEO's sailboat in Monaco?",
            "haystack_session_ids": ["s_1", "s_2"],
            "haystack_dates": ["2025-03-01", "2025-03-05"],
            "haystack_sessions": [
                [{"role": "user", "content": "We upgraded the Kubernetes ingress controller to v1.11."}],
                [{"role": "user", "content": "The latency alert threshold for checkout is 250ms."}],
            ],
            "answer_session_ids": [],
            "answer": "unanswerable",
        },
        {
            "question_id": "lme_single_01",
            "question_type": "single-session-user",
            "question": "What port does the internal metrics exporter listen on?",
            "haystack_session_ids": ["s_a", "s_b"],
            "haystack_dates": ["2025-04-01", "2025-04-02"],
            "haystack_sessions": [
                [{"role": "user", "content": "The internal metrics exporter listens on TCP port 9187."}],
                [{"role": "user", "content": "Lunch menu includes ramen and curry."}],
            ],
            "answer_session_ids": ["s_a"],
            "answer": "9187",
        },
    ]
    ds_path = tmp_path / "longmemeval_sample.json"
    ds_path.write_text(json.dumps(fixture, indent=2), encoding="utf-8")

    result = eval_memory_recall.evaluate_longmemeval_corpus(ds_path, mode="keyword")
    summary = result["summary"]
    assert isinstance(summary, dict)
    assert summary["queries"] == 3
    assert summary["recall_at_1"] == 1.0
    assert summary["recall_at_3"] == 1.0
    assert summary["recall_at_5"] == 1.0
    assert summary["knowledge_update_recency_accuracy"] == 1.0
    assert summary["abstention_precision"] == 1.0
    assert summary["abstention_recall"] == 1.0

    json_out = tmp_path / "lme_report.json"
    rc = eval_memory_recall.main(["--longmemeval", str(ds_path), "--json-out", str(json_out)])
    assert rc == 0
    written = json.loads(json_out.read_text(encoding="utf-8"))
    assert written["summary"]["knowledge_update_recency_accuracy"] == 1.0

    with pytest.raises(ValueError, match="keyword"):
        eval_memory_recall.evaluate_longmemeval_corpus(ds_path, mode="llm")
    assert eval_memory_recall.main(["--longmemeval", str(ds_path), "--mode", "llm"]) == 2
