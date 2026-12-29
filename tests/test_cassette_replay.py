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
from benchmarks.core.metering_proxy import MeteringProxy, ProxyConfig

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
