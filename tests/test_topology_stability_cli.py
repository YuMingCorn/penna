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
        assert entry["worker_leases_acquired"] >= 1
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


def test_load_node_specs_rejects_missing_required_fields(tmp_path: Path) -> None:
    cfg_missing_url = tmp_path / "missing_url.json"
    cfg_missing_url.write_text(json.dumps({"nodes": [{"name": "n1", "model": "m"}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="base_url"):
        topology_stability.load_node_specs(cfg_missing_url)

    cfg_missing_model = tmp_path / "missing_model.json"
    cfg_missing_model.write_text(
        json.dumps({"nodes": [{"name": "n1", "base_url": "http://127.0.0.1:8080/v1"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="model"):
        topology_stability.load_node_specs(cfg_missing_model)


@pytest.mark.parametrize("bad_slots", [0, -2, "4", True])
def test_load_node_specs_rejects_invalid_slots(tmp_path: Path, bad_slots: object) -> None:
    cfg_path = tmp_path / "bad_slots.json"
    cfg_path.write_text(
        json.dumps({
            "nodes": [
                {
                    "name": "n1",
                    "base_url": "http://127.0.0.1:8080/v1",
                    "model": "m",
                    "slots": bad_slots,
                }
            ]
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="slots"):
        topology_stability.load_node_specs(cfg_path)


def test_load_node_specs_rejects_unsupported_base_url_path(tmp_path: Path) -> None:
    cfg_path = tmp_path / "bad_path.json"
    cfg_path.write_text(
        json.dumps({
            "nodes": [
                {
                    "name": "n1",
                    "base_url": "http://127.0.0.1:8080/api/v1",
                    "model": "m",
                }
            ]
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="base_url path"):
        topology_stability.load_node_specs(cfg_path)


def test_resolved_api_key_raises_when_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PENNA_TEST_MISSING_TOPO_KEY", raising=False)
    spec = topology_stability.NodeSpec(
        name="n1",
        base_url="http://127.0.0.1:8080/v1",
        model="m",
        api_key_env="PENNA_TEST_MISSING_TOPO_KEY",
    )
    with pytest.raises(ValueError, match="PENNA_TEST_MISSING_TOPO_KEY"):
        spec.resolved_api_key()


def test_live_mode_topology_mismatch_exits_2(tmp_path: Path) -> None:
    cfg_path = tmp_path / "single.json"
    cfg_path.write_text(
        json.dumps({
            "nodes": [
                {
                    "name": "n1",
                    "base_url": "http://127.0.0.1:8080/v1",
                    "model": "m",
                    "slots": 1,
                }
            ]
        }),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc_info:
        topology_stability.main([
            "--config",
            str(cfg_path),
            "--topology",
            "mnms",
            "--output-dir",
            str(tmp_path / "out"),
        ])
    assert exc_info.value.code == 2


def test_live_mode_all_runs_only_inferred_cell(tmp_path: Path) -> None:
    with topology_stability._LoopbackGateServer(model="live-sim", kv_slots=2) as srv:
        cfg_path = tmp_path / "live_1nms.json"
        cfg_path.write_text(
            json.dumps({
                "nodes": [
                    {
                        "name": "n1",
                        "base_url": srv.base_url,
                        "model": srv.model,
                        "engine": "llamacpp",
                        "slots": 2,
                    }
                ]
            }),
            encoding="utf-8",
        )
        out_dir = tmp_path / "out"
        rc = topology_stability.main([
            "--config",
            str(cfg_path),
            "--topology",
            "all",
            "--turns",
            "1",
            "--output-dir",
            str(out_dir),
        ])
        assert rc == 0
        payload = json.loads((out_dir / "stability_matrix.json").read_text(encoding="utf-8"))
        results = payload["results"]
        assert [r["topology"] for r in results] == ["1nms"]
        assert results[0]["ok"] is True
        assert results[0]["requests"] >= 1
        assert results[0]["worker_leases_acquired"] >= 1
