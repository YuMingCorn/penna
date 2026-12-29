"""Tests for MeteringProxy cassette recording and offline CassetteReplayServer."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

from benchmarks import run_bench
from benchmarks.core.cassette_replay import (
    CassetteReplayConfig,
    CassetteReplayServer,
    load_cassette_entries,
)
from benchmarks.core.metering_proxy import (
    MeteringProxy,
    ProxyConfig,
    _normalize_cassette_text,
    extract_cassette_fingerprint,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _post_json(
    url: str, payload: dict[str, object]
) -> tuple[int, str, bytes]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, str(resp.headers.get("Content-Type") or ""), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, str(err.headers.get("Content-Type") or ""), err.read()


def _get_json(url: str) -> tuple[int, dict[str, object]]:
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _extract_last_sse_usage(raw_sse: bytes) -> dict[str, object]:
    usage: dict[str, object] = {}
    for line in raw_sse.decode("utf-8").splitlines():
        s = line.strip()
        if not s.startswith("data:"):
            continue
        body = s[5:].strip()
        if not body or body == "[DONE]":
            continue
        obj = json.loads(body)
        if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
            usage = obj["usage"]
    return usage


def test_record_and_replay_sse_kv_profiles_and_drift_detection(tmp_path: Path) -> None:
    """Record a 2-turn SSE tool session via MeteringProxy, then replay offline with KV simulation."""
    cassette_dir = tmp_path / "cassettes"

    with run_bench._LoopbackGateServer(model="recorded-model-v1") as upstream:
        up_host, up_port_s = upstream.base_url.removeprefix("http://").split("/")[0].split(":")
        proxy = MeteringProxy(
            ProxyConfig(
                listen_host="127.0.0.1",
                listen_port=0,
                upstream_host=up_host,
                upstream_port=int(up_port_s),
                log_jsonl_path=tmp_path / "ledger.jsonl",
                cassette_record_path=cassette_dir,
                tag="penna",
            )
        )
        with proxy:
            tools = [
                {
                    "type": "function",
                    "function": {
                        "name": "Glob",
                        "description": "Find files",
                        "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}}},
                    },
                }
            ]
            turn1_req: dict[str, object] = {
                "model": "recorded-model-v1",
                "stream": True,
                "tools": tools,
                "messages": [
                    {"role": "system", "content": "You are Penna in C:\\Temp\\penna_bench_abc123."},
                    {"role": "user", "content": "Inspect workspace C:\\Temp\\penna_bench_abc123 and reply."},
                ],
            }
            st1, ct1, body1 = _post_json(f"{proxy.base_url}/chat/completions", turn1_req)
            assert st1 == 200
            assert "text/event-stream" in ct1.lower()
            assert b"Glob" in body1

            turn2_req: dict[str, object] = {
                "model": "recorded-model-v1",
                "stream": True,
                "tools": tools,
                "messages": [
                    {"role": "system", "content": "You are Penna in C:\\Temp\\penna_bench_abc123."},
                    {"role": "user", "content": "Inspect workspace C:\\Temp\\penna_bench_abc123 and reply."},
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "call_lb_1_0",
                                "type": "function",
                                "function": {"name": "Glob", "arguments": '{"pattern": "*"}'},
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_lb_1_0", "name": "Glob", "content": "a.py\nb.py"},
                ],
            }
            st2, _, body2 = _post_json(f"{proxy.base_url}/chat/completions", turn2_req)
            assert st2 == 200
            assert b"LOOPBACK_DONE" in body2

    entries = load_cassette_entries(cassette_dir)
    assert len(entries) == 2
    assert [e.turn_index for e in entries] == [1, 2]
    assert entries[0].task_key == entries[1].task_key
    assert entries[0].tag == "penna"

    # Replay under 'strata' profile using a DIFFERENT temp sandbox path:
    # 1) Turn 1 + Turn 2 match via normalized sandbox path and achieve ~100% prefix retention
    # 2) An unexpected auxiliary LLM call gets HTTP 409 in strict mode AND evicts the shared KV slot
    with CassetteReplayServer(
        CassetteReplayConfig(
            cassette_path=cassette_dir,
            kv_profile="strata",
            mode="strict",
            tag="penna",
        )
    ) as replay:
        m_status, models_payload = _get_json(f"{replay.base_url}/models")
        assert m_status == 200
        assert models_payload["data"][0]["owned_by"] == "strata"
        assert models_payload["data"][0]["id"] == "recorded-model-v1"

        p_status, props_payload = _get_json(f"{replay.base_url.removesuffix('/v1')}/props")
        assert p_status == 200
        assert props_payload["total_slots"] == 4

        replay_turn1 = {
            "model": "recorded-model-v1",
            "stream": True,
            "tools": tools,
            "messages": [
                {"role": "system", "content": "You are Penna in /tmp/penna_bench_xyz999."},
                {"role": "user", "content": "Inspect workspace /tmp/penna_bench_xyz999 and reply."},
            ],
        }
        rs1, _, rb1 = _post_json(f"{replay.base_url}/chat/completions", replay_turn1)
        assert rs1 == 200
        u1 = _extract_last_sse_usage(rb1)
        t1_prompt = int(u1["prompt_tokens"])
        t1_comp = int(u1["completion_tokens"])
        assert int(u1["prompt_tokens_details"]["cached_tokens"]) == 0

        replay_turn2 = {
            "model": "recorded-model-v1",
            "stream": True,
            "tools": tools,
            "messages": [
                {"role": "system", "content": "You are Penna in /tmp/penna_bench_xyz999."},
                {"role": "user", "content": "Inspect workspace /tmp/penna_bench_xyz999 and reply."},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call_lb_1_0",
                            "type": "function",
                            "function": {"name": "Glob", "arguments": '{"pattern": "*"}'},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_lb_1_0", "name": "Glob", "content": "a.py\nb.py"},
            ],
        }
        rs2, _, rb2 = _post_json(f"{replay.base_url}/chat/completions", replay_turn2)
        assert rs2 == 200
        u2 = _extract_last_sse_usage(rb2)
        t2_cached = int(u2["prompt_tokens_details"]["cached_tokens"])
        # Assistant tool call + entire Turn 1 prompt must stay cached on Turn 2
        assert t2_cached == t1_prompt + t1_comp

        # Simulate a rogue auxiliary memory/compaction LLM call -> must fail fast with 409!
        rogue_aux = {
            "model": "recorded-model-v1",
            "stream": False,
            "messages": [
                {"role": "system", "content": "Summarize conversation history."},
                {"role": "user", "content": "ROGUE_AUX_SUMMARY_CALL"},
            ],
        }
        rs3, _, _ = _post_json(f"{replay.base_url}/chat/completions", rogue_aux)
        assert rs3 == 409

        stats = replay.stats()
        assert stats.matched == 2
        assert stats.mismatches == 1
        assert stats.evictions == 1


def test_replay_detects_tools_mutation_kv_bust_offline(tmp_path: Path) -> None:
    """Mutating tools[] between Turn 1 and Turn 2 drops simulated cached_tokens to header-only."""
    cassette_file = tmp_path / "tools_bust.jsonl"
    tools_v1 = [{"type": "function", "function": {"name": "Read", "parameters": {}}}]
    tools_v2 = [
        {"type": "function", "function": {"name": "Read", "parameters": {}}},
        {"type": "function", "function": {"name": "WebSearch", "parameters": {}}},
    ]
    with run_bench._LoopbackGateServer(model="kv-bust-model") as upstream:
        up_host, up_port_s = upstream.base_url.removeprefix("http://").split("/")[0].split(":")
        with MeteringProxy(
            ProxyConfig(
                upstream_host=up_host,
                upstream_port=int(up_port_s),
                cassette_record_path=cassette_file,
                tag="penna",
            )
        ) as proxy:
            for turn_msgs, turn_tools in (
                ([{"role": "system", "content": "sys"}, {"role": "user", "content": "task A"}], tools_v1),
                (
                    [
                        {"role": "system", "content": "sys"},
                        {"role": "user", "content": "task A"},
                        {"role": "assistant", "content": "step 1"},
                        {"role": "tool", "tool_call_id": "1", "name": "Read", "content": "ok"},
                    ],
                    tools_v2,
                ),
            ):
                st, _, _ = _post_json(
                    f"{proxy.base_url}/chat/completions",
                    {"model": "kv-bust-model", "stream": True, "tools": turn_tools, "messages": turn_msgs},
                )
                assert st == 200

    with CassetteReplayServer(
        CassetteReplayConfig(cassette_path=cassette_file, kv_profile="vllm", mode="strict")
    ) as replay:
        # vllm profile returns 404 on /props and owned_by="vllm"
        p_status, _ = _get_json(f"{replay.base_url.removesuffix('/v1')}/props")
        assert p_status == 404
        _, m_payload = _get_json(f"{replay.base_url}/models")
        assert m_payload["data"][0]["owned_by"] == "vllm"

        r1, _, b1 = _post_json(
            f"{replay.base_url}/chat/completions",
            {
                "model": "kv-bust-model",
                "stream": True,
                "tools": tools_v1,
                "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "task A"}],
            },
        )
        assert r1 == 200
        u1 = _extract_last_sse_usage(b1)

        r2, _, b2 = _post_json(
            f"{replay.base_url}/chat/completions",
            {
                "model": "kv-bust-model",
                "stream": True,
                "tools": tools_v2,
                "messages": [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "task A"},
                    {"role": "assistant", "content": "step 1"},
                    {"role": "tool", "tool_call_id": "1", "name": "Read", "content": "ok"},
                ],
            },
        )
        assert r2 == 200
        u2 = _extract_last_sse_usage(b2)
        # Mutating tools[] at token 0 busts the prefix: cached_tokens << turn1 prompt_tokens
        assert int(u2["prompt_tokens_details"]["cached_tokens"]) < int(u1["prompt_tokens"]) // 2


def test_run_bench_record_and_offline_replay_end_to_end(tmp_path: Path) -> None:
    """Record a real Penna subprocess run via --record-cassette and replay it offline via --replay-cassette."""
    cassette_dir = tmp_path / "recorded_cassettes"
    rec_out = tmp_path / "rec_run"
    rep_out = tmp_path / "rep_run"

    # 1) Record a real Penna subprocess benchmark run through MeteringProxy against LoopbackGateServer
    with run_bench._LoopbackGateServer(model="penna-e2e-cassette") as upstream:
        rc_rec = run_bench.main([
            "--track",
            "harness",
            "--profile",
            "smoke",
            "--axes",
            "edit_protocol",
            "--harnesses",
            "penna",
            "--limit",
            "1",
            "--base-url",
            upstream.base_url,
            "--model",
            "penna-e2e-cassette",
            "--api-key",
            "local",
            "--record-cassette",
            str(cassette_dir),
            "--results-dir",
            str(rec_out),
        ])
    assert rc_rec == 0
    assert (cassette_dir / "penna.cassette.jsonl").is_file()
    entries = load_cassette_entries(cassette_dir)
    assert len(entries) >= 2

    # 2) Replay the recorded cassette completely offline (no upstream server) under single_slot profile
    rc_rep = run_bench.main([
        "--track",
        "harness",
        "--profile",
        "smoke",
        "--axes",
        "edit_protocol",
        "--harnesses",
        "penna",
        "--limit",
        "1",
        "--replay-cassette",
        str(cassette_dir),
        "--replay-kv-profile",
        "single_slot",
        "--replay-mode",
        "strict",
        "--results-dir",
        str(rep_out),
    ])
    assert rc_rep == 0

    meta = json.loads((rep_out / "run_meta.json").read_text(encoding="utf-8"))
    assert meta["replay_kv_profile"] == "single_slot"
    assert meta["replay_mode"] == "strict"
    assert meta["cassette_replay_summary"]["mismatches"] == 0
    assert meta["cassette_replay_summary"]["matched"] >= 2

    summary = json.loads((rep_out / "summary.json").read_text(encoding="utf-8"))
    penna_stats = summary["harnesses"]["penna"]
    assert penna_stats["steady_state_kv_hit_pct"] is not None
    assert penna_stats["steady_state_kv_hit_pct"] >= 90.0
    assert penna_stats["steady_state_prefix_retention_pct"] is not None
    assert penna_stats["steady_state_prefix_retention_pct"] >= 95.0
    assert penna_stats["unexpected_cache_busts"] == 0


def test_cross_day_cross_os_and_memory_context_task_key_stability(tmp_path: Path) -> None:
    """Cross-day reminders, Windows/Linux temp paths, runner prefixes, and memory blocks keep task_key identical."""
    day1_win_user = (
        "<system-reminder>\r\n"
        "Current date: 2026-12-29\r\n"
        "Permission mode: bypass\r\n"
        "Working directory: C:\\Users\\Corn\\AppData\\Local\\Temp\\penna_bench_edit_01_aaa\\sandbox\r\n"
        "Is git repo: False\r\n"
        "</system-reminder>\r\n\r\n"
        "Fix bug in src\\pkg\\worker.py using C:\\Users\\Corn\\AppData\\Local\\Temp\\data\\in.csv "
        "and C:\\Temp\\penna_bench_edit_01_aaa\\sandbox\\out.json.\r\n\r\n"
        "<memory-context>\r\n"
        '<memory scope="project" name="hint_v1">Run pytest -q first.</memory>\r\n'
        "</memory-context>"
    )
    day2_linux_user = (
        "<SYSTEM-REMINDER>\n"
        "Current date: 2026-12-30\n"
        "Permission mode: bypass\n"
        "Working directory: /tmp/minimal_bench_edit_01_zzz/sandbox\n"
        "Is git repo: True\n"
        "</SYSTEM-REMINDER>\n\n"
        "Fix bug in src/pkg/worker.py using /tmp/data/in.csv "
        "and /tmp/raw_bench_999/sandbox/out.json.\n\n"
        "<MEMORY-CONTEXT>\n"
        '<memory scope="project" name="hint_v2">Completely different memory note.</memory>\n'
        '<memory scope="project" name="hint_v3">Extra recalled topic.</memory>\n'
        "</MEMORY-CONTEXT>"
    )
    day3_macos_no_mem_user = (
        "<system-reminder>\n"
        "Current date: 2027-01-15\n"
        "Permission mode: auto\n"
        "Working directory: /private/var/folders/ab/cd1234/T/mcode_bench_edit_01_777/sandbox\n"
        "</system-reminder>\n\n"
        "Fix bug in src/pkg/worker.py using /private/var/folders/ab/cd1234/T/data/in.csv "
        "and D:\\Temp\\mcode_bench_777\\sandbox\\out.json."
    )

    fp_win = extract_cassette_fingerprint({
        "model": "qwen4-test",
        "messages": [
            {"role": "system", "content": "Frozen system prefix v1"},
            {"role": "user", "content": day1_win_user},
        ],
    })
    fp_linux = extract_cassette_fingerprint({
        "model": "qwen4-test",
        "messages": [
            {"role": "system", "content": "Frozen system prefix v1"},
            {"role": "user", "content": day2_linux_user},
        ],
    })
    fp_macos = extract_cassette_fingerprint({
        "model": "qwen4-test",
        "messages": [
            {"role": "system", "content": "Frozen system prefix v1"},
            {"role": "user", "content": day3_macos_no_mem_user},
        ],
    })

    assert fp_win["task_key"] == fp_linux["task_key"] == fp_macos["task_key"]
    assert fp_win["prompt_sha"] == fp_linux["prompt_sha"] == fp_macos["prompt_sha"]

    # System-prompt drift must remain observable even when task_key is unchanged
    fp_sys_drifted = extract_cassette_fingerprint({
        "model": "qwen4-test",
        "messages": [
            {"role": "system", "content": "Frozen system prefix v2 (modified instruction)"},
            {"role": "user", "content": day2_linux_user},
        ],
    })
    assert fp_sys_drifted["task_key"] == fp_win["task_key"]
    assert fp_sys_drifted["prompt_sha"] != fp_win["prompt_sha"]

    # Edge case: prompts consisting solely of volatile blocks must fall back gracefully without colliding
    tag_only_a = extract_cassette_fingerprint({
        "messages": [{"role": "user", "content": "<system-reminder>only A</system-reminder>"}],
    })["task_key"]
    tag_only_b = extract_cassette_fingerprint({
        "messages": [{"role": "user", "content": "<system-reminder>only B</system-reminder>"}],
    })["task_key"]
    mem_only = extract_cassette_fingerprint({
        "messages": [{"role": "user", "content": "<memory-context>only mem</memory-context>"}],
    })["task_key"]
    normal_key = str(fp_win["task_key"])
    assert len({str(tag_only_a), str(tag_only_b), str(mem_only), normal_key}) == 4
    assert _normalize_cassette_text("<memory-context>only mem</memory-context>") != ""

    # End-to-end HTTP replay: record on Day 1 (Windows) and replay on Day 2 (Linux + drifted memory-context)
    cassette_file = tmp_path / "cross_day.cassette.jsonl"
    record_row = {
        "schema": 1,
        "seq": 1,
        "tag": "penna",
        "method": "POST",
        "path": "/v1/chat/completions",
        "status": 200,
        "content_type": "application/json; charset=utf-8",
        "is_stream": False,
        "task_key": fp_win["task_key"],
        "turn_index": 1,
        "prompt_sha": fp_win["prompt_sha"],
        "tools_sha": fp_win["tools_sha"],
        "message_count": 2,
        "model": "qwen4-test",
        "usage": {"prompt_tokens": 20, "cached_tokens": 0, "completion_tokens": 5},
        "response_chunks": [
            json.dumps({
                "id": "chatcmpl-day1-1",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "CROSS_DAY_OK"}}],
            })
        ],
    }
    row_turn2 = {
        **record_row,
        "seq": 2,
        "turn_index": 2,
        "message_count": 4,
        "response_chunks": [
            json.dumps({
                "id": "chatcmpl-day1-2",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "CROSS_DAY_TURN2_OK"}}],
            })
        ],
    }
    cassette_file.write_text(
        json.dumps(record_row) + "\n" + json.dumps(row_turn2) + "\n",
        encoding="utf-8",
    )

    with CassetteReplayServer(
        CassetteReplayConfig(cassette_path=cassette_file, kv_profile="strata", mode="strict", tag="penna")
    ) as replay:
        st1, _, b1 = _post_json(
            f"{replay.base_url}/chat/completions",
            {
                "model": "qwen4-test",
                "stream": False,
                "messages": [
                    {"role": "system", "content": "Frozen system prefix v1"},
                    {"role": "user", "content": day2_linux_user},
                ],
            },
        )
        assert st1 == 200
        assert json.loads(b1.decode("utf-8"))["choices"][0]["message"]["content"] == "CROSS_DAY_OK"

        st2, _, b2 = _post_json(
            f"{replay.base_url}/chat/completions",
            {
                "model": "qwen4-test",
                "stream": False,
                "messages": [
                    {"role": "system", "content": "Frozen system prefix v2 (drifted)"},
                    {"role": "user", "content": day3_macos_no_mem_user},
                    {"role": "assistant", "content": "CROSS_DAY_OK"},
                    {"role": "user", "content": "continue"},
                ],
            },
        )
        assert st2 == 200
        assert json.loads(b2.decode("utf-8"))["choices"][0]["message"]["content"] == "CROSS_DAY_TURN2_OK"

        stats = replay.stats()
        assert stats.matched == 2
        assert stats.mismatches == 0
        assert stats.prompt_drifts == 1


def test_resumed_cassette_replays_latest_attempt_and_rejects_ghost_turns(tmp_path: Path) -> None:
    """Appended --resume Run 2 (turns 1..2) replaces interrupted Run 1 (turns 1..4) and rejects ghost turn 3."""
    user_prompt = "Solve task_resume_01 deterministically."
    fp = extract_cassette_fingerprint({
        "model": "qwen4-resume",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": user_prompt},
        ],
    })
    task_key = str(fp["task_key"])

    def _make_row(seq: int, turn_index: int, reply_text: str) -> str:
        return json.dumps({
            "schema": 1,
            "seq": seq,
            "tag": "penna",
            "method": "POST",
            "path": "/v1/chat/completions",
            "status": 200,
            "content_type": "application/json; charset=utf-8",
            "is_stream": False,
            "task_key": task_key,
            "turn_index": turn_index,
            "prompt_sha": fp["prompt_sha"],
            "tools_sha": fp["tools_sha"],
            "message_count": 2 * turn_index,
            "model": "qwen4-resume",
            "usage": {"prompt_tokens": 10, "cached_tokens": 0, "completion_tokens": 4},
            "response_chunks": [
                json.dumps({
                    "id": f"chatcmpl-{seq}",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": reply_text}}],
                })
            ],
        })

    # Simulate Run 1 (turns 1..4 failed/interrupted) followed by --resume Run 2 (turns 1..2, with an
    # in-attempt turn 2 retry overwrite so newer (tag, task_key, turn_index) also wins).
    cassette_file = tmp_path / "resumed.cassette.jsonl"
    rows = [
        _make_row(1, 1, "STALE_RUN1_TURN1"),
        _make_row(2, 2, "STALE_RUN1_TURN2"),
        _make_row(3, 3, "GHOST_RUN1_TURN3"),
        _make_row(4, 4, "GHOST_RUN1_TURN4"),
        _make_row(5, 1, "RESUMED_RUN2_TURN1"),
        _make_row(6, 2, "RESUMED_RUN2_TURN2_RETRY_OLD"),
        _make_row(7, 2, "RESUMED_RUN2_TURN2_FINAL"),
    ]
    cassette_file.write_text("\n".join(rows) + "\n", encoding="utf-8")

    req_payload: dict[str, object] = {
        "model": "qwen4-resume",
        "stream": False,
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": user_prompt},
        ],
    }

    # Verify both tagged lookup (tag="penna") and untagged lookup (tag="")
    for replay_tag in ("penna", ""):
        with CassetteReplayServer(
            CassetteReplayConfig(
                cassette_path=cassette_file,
                kv_profile="single_slot",
                mode="strict",
                tag=replay_tag,
            )
        ) as replay:
            st1, _, b1 = _post_json(f"{replay.base_url}/chat/completions", req_payload)
            assert st1 == 200
            assert json.loads(b1.decode("utf-8"))["choices"][0]["message"]["content"] == "RESUMED_RUN2_TURN1"

            st2, _, b2 = _post_json(f"{replay.base_url}/chat/completions", req_payload)
            assert st2 == 200
            assert (
                json.loads(b2.decode("utf-8"))["choices"][0]["message"]["content"]
                == "RESUMED_RUN2_TURN2_FINAL"
            )

            # Turn 3 must NOT serve Run 1's stale ghost turn 3 — must fail with HTTP 409!
            st3, _, b3 = _post_json(f"{replay.base_url}/chat/completions", req_payload)
            assert st3 == 409
            err_body = json.loads(b3.decode("utf-8"))
            assert err_body["error"]["type"] == "cassette_mismatch"

            stats = replay.stats()
            assert stats.matched == 2
            assert stats.mismatches == 1

    # Also verify sequential fallback mode skips superseded Run 1 entries and rejects turn 3
    drifted_req: dict[str, object] = {
        "model": "qwen4-resume",
        "stream": False,
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "Edited prompt text triggering sequential fallback."},
        ],
    }
    with CassetteReplayServer(
        CassetteReplayConfig(
            cassette_path=cassette_file,
            kv_profile="strata",
            mode="sequential",
            tag="penna",
        )
    ) as seq_replay:
        s1, _, sb1 = _post_json(f"{seq_replay.base_url}/chat/completions", drifted_req)
        assert s1 == 200
        assert json.loads(sb1.decode("utf-8"))["choices"][0]["message"]["content"] == "RESUMED_RUN2_TURN1"

        s2, _, sb2 = _post_json(f"{seq_replay.base_url}/chat/completions", drifted_req)
        assert s2 == 200
        assert (
            json.loads(sb2.decode("utf-8"))["choices"][0]["message"]["content"]
            == "RESUMED_RUN2_TURN2_FINAL"
        )

        s3, _, _ = _post_json(f"{seq_replay.base_url}/chat/completions", drifted_req)
        assert s3 == 409

