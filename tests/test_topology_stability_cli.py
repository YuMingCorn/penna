"""Offline smoke tests for the benchmarks/topology_stability.py CLI runner."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks import topology_stability


def test_topology_stability_loopback_all(tmp_path: Path) -> None:
    rc = topology_stability.main([
        "--loopback",
        "--topology",
        "all",
        "--turns",
        "1",
        "--output-dir",
        str(tmp_path),
    ])
    assert rc == 0

    json_path = tmp_path / "stability_matrix.json"
    md_path = tmp_path / "stability_matrix.md"
    assert json_path.is_file()
    assert md_path.is_file()

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["schema"] == 1
    assert payload["loopback"] is True
    results = payload["results"]
    assert isinstance(results, list)
    assert [r["topology"] for r in results] == ["1n1s", "1nms", "mn1s", "mnms"]

    for entry in results:
        assert entry["ok"] is True
        assert entry["clean_pool"] is True
        assert entry["errors"] == 0
        assert entry["requests"] >= 1
        assert isinstance(entry["kv_cache_hit_pct"], (int, float))
        assert isinstance(entry["total_elapsed_ms"], (int, float))
        assert entry["total_elapsed_ms"] >= 0.0

    md_text = md_path.read_text(encoding="utf-8")
    for topo in ("1n1s", "1nms", "mn1s", "mnms"):
        assert f"`{topo}`" in md_text


def test_load_node_specs_resolves_api_key_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PENNA_TEST_TOPO_KEY", "secret-from-env")
    cfg_path = tmp_path / "nodes.json"
    cfg_path.write_text(
        json.dumps({
            "nodes": [
                {
                    "name": "primary",
                    "base_url": "http://127.0.0.1:8080/v1",
                    "model": "qwen-test",
                    "engine": "vllm",
                    "slots": 4,
                    "tier": "tier1",
                    "role": "lead",
                    "api_key_env": "PENNA_TEST_TOPO_KEY",
                },
                {
                    "name": "fallback",
                    "base_url": "http://127.0.0.1:8081/v1",
                    "model": "qwen-small",
                    "engine": "llamacpp",
                    "slots": 2,
                    "tier": "tier2",
                    "role": "subagent",
                    "api_key": "inline-key",
                },
            ]
        }),
        encoding="utf-8",
    )

    specs = topology_stability.load_node_specs(cfg_path)
    assert len(specs) == 2
    assert specs[0].name == "primary"
    assert specs[0].engine == "vllm"
    assert specs[0].slots == 4
    assert specs[0].resolved_api_key() == "secret-from-env"
    assert specs[1].name == "fallback"
    assert specs[1].resolved_api_key() == "inline-key"
