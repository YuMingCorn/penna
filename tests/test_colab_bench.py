"""Unit tests for scripts/colab_bench.py orchestration and auto-stop safety."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from scripts import colab_bench


def test_parse_config_defaults_and_validation(tmp_path: Path) -> None:
    cfg = colab_bench.parse_config(
        [
            "--model",
            "Qwen/Qwen3.5-35B-A3B",
            "--gpu",
            "A100",
            "--phase",
            "quick",
            "--results-root",
            str(tmp_path),
        ]
    )
    assert cfg.workers == 4
    assert cfg.harnesses == ("raw", "minimal", "penna")
    assert cfg.gate_harnesses == ("penna",)
    assert cfg.keep_session is False

    llama_cfg = colab_bench.parse_config(
        [
            "--model",
            "/content/model.gguf",
            "--engine",
            "llamacpp",
            "--results-root",
            str(tmp_path),
        ]
    )
    assert llama_cfg.workers == 1

    with pytest.raises(ValueError, match="shares KV cache"):
        colab_bench.parse_config(
            ["--model", "/content/model.gguf", "--engine", "llamacpp", "--workers", "2"]
        )

    with pytest.raises(ValueError, match="Unsupported track"):
        colab_bench.parse_config(["--model", "Qwen/Test", "--tracks", "bogus"])


def test_build_benchmark_steps_quick_includes_gate_and_all_tracks(tmp_path: Path) -> None:
    cfg = colab_bench.parse_config(
        [
            "--model",
            "Qwen/Qwen3.5-35B-A3B",
            "--phase",
            "quick",
            "--harnesses",
            "raw,minimal,penna",
            "--local-port",
            "18123",
            "--results-root",
            str(tmp_path),
        ]
    )
    steps = colab_bench.build_benchmark_steps(cfg)
    assert [s.label for s in steps] == [
        "phase0_harness_gate",
        "phase1_quick_security",
        "phase1_quick_harness",
        "phase1_quick_workspace",
        "phase1_quick_aa",
        "phase1_quick_open",
    ]
    assert "--gate" in steps[0].args
    assert "http://127.0.0.1:18123/v1" in steps[0].args
    assert "--timeout" in steps[0].args
    assert "--task-timeout" not in steps[0].args
    assert "--resume" in steps[0].args
    assert "--metering-proxy" in steps[0].args
    assert "--enforce-sampling" in steps[0].args
    assert "--record-cassette" in steps[0].args

    sec_step = steps[1]
    assert "minimal,penna" in sec_step.args
    assert "raw,minimal,penna" not in sec_step.args

    harness_step = steps[2]
    assert "minimal,penna" in harness_step.args

    ws_step = steps[3]
    assert "--track" in ws_step.args and "workspace" in ws_step.args
    assert "--tier" in ws_step.args and "2" in ws_step.args
    assert "raw,minimal,penna" in ws_step.args

    open_step = steps[5]
    assert "--axes" in open_step.args
    axes_idx = open_step.args.index("--axes") + 1
    assert "open_livecodebench" not in open_step.args[axes_idx]
    assert "open_bfcl_v4_memory" in open_step.args[axes_idx]


def test_build_benchmark_steps_coverage_combines_full_core_and_deduped_stratified_pools(
    tmp_path: Path,
) -> None:
    cfg = colab_bench.parse_config(
        [
            "--model",
            "Qwen/Qwen4-35B-A3B-FP8",
            "--gpu",
            "H100",
            "--high-mem",
            "--phase",
            "coverage",
            "--results-root",
            str(tmp_path),
        ]
    )
    assert cfg.tool_call_parser == "qwen4"
    assert cfg.reasoning_parser == "qwen4"
    assert cfg.trust_remote_code is True

    steps = colab_bench.build_benchmark_steps(cfg)
    assert [s.label for s in steps] == [
        "phase0_harness_gate",
        "stage1_full_security",
        "stage1_full_harness_core",
        "stage1_quick_harness_memory",
        "stage2_quick_workspace",
        "stage2_quick_aa",
        "stage2_quick_open",
    ]

    sec_args = steps[1].args
    assert "--profile" in sec_args and "full" in sec_args
    assert "minimal,penna" in sec_args

    core_args = steps[2].args
    assert "--profile" in core_args and "full" in core_args
    assert "minimal,penna" in core_args
    core_axes = core_args[core_args.index("--axes") + 1]
    assert "compaction_retention" in core_axes
    assert "open_memory_locomo" not in core_axes

    mem_args = steps[3].args
    assert "--profile" in mem_args and "quick" in mem_args
    assert mem_args[mem_args.index("--axes") + 1] == "open_memory_locomo"

    ws_args = steps[4].args
    assert "--tier" in ws_args and "2" in ws_args
    assert "raw,minimal,penna" in ws_args

    open_args = steps[6].args
    open_axes = open_args[open_args.index("--axes") + 1]
    assert "open_livecodebench" not in open_axes
    assert "open_tau_bench" in open_axes
    assert "open_canitedit" in open_axes


def test_qwen4_auto_preset_and_explicit_overrides(tmp_path: Path) -> None:
    qwen4_cfg = colab_bench.parse_config(
        ["--model", "Qwen/Qwen4-35B-A3B-FP8", "--results-root", str(tmp_path)]
    )
    script = colab_bench.build_remote_server_script(qwen4_cfg)
    compile(script, "<colab_remote_qwen4>", "exec")
    assert '"--trust-remote-code"' in script
    assert '"--tool-call-parser", "qwen4"' in script
    assert '"--reasoning-parser", "qwen4"' in script

    override_cfg = colab_bench.parse_config(
        [
            "--model",
            "Qwen/Qwen4-35B-A3B-FP8",
            "--tool-call-parser",
            "none",
            "--reasoning-parser",
            "none",
            "--include-raw-on-tool-tracks",
            "--keep-duplicate-axes",
            "--phase",
            "quick",
            "--results-root",
            str(tmp_path),
        ]
    )
    assert override_cfg.tool_call_parser == "none"
    assert override_cfg.reasoning_parser == "none"
    steps = colab_bench.build_benchmark_steps(override_cfg)
    assert "raw,minimal,penna" in steps[1].args
    assert "--axes" not in steps[5].args


def test_build_benchmark_steps_full_requires_explicit_tracks(tmp_path: Path) -> None:
    cfg = colab_bench.parse_config(
        ["--model", "Qwen/Test", "--phase", "full", "--results-root", str(tmp_path)]
    )
    with pytest.raises(ValueError, match="requires explicit --tracks"):
        colab_bench.build_benchmark_steps(cfg)

    cfg_ws = colab_bench.parse_config(
        [
            "--model",
            "Qwen/Test",
            "--phase",
            "full",
            "--tracks",
            "workspace,harness",
            "--results-root",
            str(tmp_path),
        ]
    )
    steps = colab_bench.build_benchmark_steps(cfg_ws)
    assert [s.label for s in steps] == ["phase2_full_workspace", "phase2_full_harness"]
    assert "--tier" in steps[0].args and "3" in steps[0].args
    assert "--profile" in steps[1].args and "full" in steps[1].args


def test_build_ssh_tunnel_command_normalizes_windows_proxy_paths() -> None:
    cmd = colab_bench.build_ssh_tunnel_command(
        ssh_bin="ssh",
        colab_bin=r"C:\Users\Corn\.local\bin\colab.exe",
        session="penna-eval",
        local_port=18000,
        remote_port=8000,
        private_key=Path(r"C:\Users\Corn\.ssh\penna_colab_ed25519"),
        public_key=Path(r"C:\Users\Corn\.ssh\penna_colab_ed25519.pub"),
    )
    proxy_opt = [arg for arg in cmd if arg.startswith("ProxyCommand=")][0]
    assert "\\" not in proxy_opt
    assert "C:/Users/Corn/.local/bin/colab.exe ssh --proxy-mode -s penna-eval" in proxy_opt
    assert "127.0.0.1:18000:127.0.0.1:8000" in cmd
    assert "ExitOnForwardFailure=yes" in cmd


def test_build_remote_server_script_compiles_cleanly(tmp_path: Path) -> None:
    cfg = colab_bench.parse_config(
        [
            "--model",
            "meta-models/Muse-Glimmer-1.5-30B",
            "--served-model-name",
            "muse-glimmer-1.5-30b",
            "--tool-call-parser",
            "hermes",
            "--reasoning-parser",
            "qwen3",
            "--vllm-arg=--trust-remote-code",
            "--results-root",
            str(tmp_path),
        ]
    )
    script = colab_bench.build_remote_server_script(cfg)
    compile(script, "<colab_remote>", "exec")
    assert "--enable-prefix-caching" in script
    assert "--tool-call-parser" in script
    assert "--reasoning-parser" in script
    assert "--trust-remote-code" in script


def test_dry_run_exits_zero_without_spawning_subprocesses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _forbid_run(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("subprocess.run must not be called during --dry-run")

    monkeypatch.setattr(subprocess, "run", _forbid_run)
    rc = colab_bench.main(
        [
            "--model",
            "Qwen/Qwen3.5-35B-A3B",
            "--gpu",
            "A100",
            "--phase",
            "quick",
            "--results-root",
            str(tmp_path),
            "--dry-run",
        ]
    )
    assert rc == 0


def test_auto_stop_runs_even_when_remote_server_boot_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[list[str]] = []

    class _FakeCompleted:
        def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd: list[str], **_kwargs: object) -> _FakeCompleted:
        calls.append(list(cmd))
        if len(cmd) >= 2 and cmd[1] == "exec":
            return _FakeCompleted(1, stderr="vllm OOM")
        return _FakeCompleted(0, stdout="ok")

    priv = tmp_path / "id_ed25519"
    pub = tmp_path / "id_ed25519.pub"
    priv.write_text("priv", encoding="utf-8")
    pub.write_text("pub", encoding="utf-8")

    monkeypatch.setattr(colab_bench, "resolve_colab_executable", lambda: "colab")
    monkeypatch.setattr(colab_bench, "resolve_ssh_executable", lambda: "ssh")
    monkeypatch.setattr(colab_bench, "ensure_ssh_keypair", lambda _id, *, dry_run: (priv, pub))
    monkeypatch.setattr(subprocess, "run", _fake_run)

    cfg = colab_bench.parse_config(
        [
            "--model",
            "Qwen/Qwen3.5-35B-A3B",
            "--session",
            "unit-stop-test",
            "--phase",
            "gate",
            "--results-root",
            str(tmp_path / "out"),
        ]
    )
    with pytest.raises(RuntimeError, match="Start remote inference server failed"):
        colab_bench.run_colab_benchmark(cfg)

    assert ["colab", "new", "-s", "unit-stop-test", "--gpu", "A100"] in calls
    assert ["colab", "stop", "-s", "unit-stop-test"] in calls
