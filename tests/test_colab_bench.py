"""Unit tests for scripts/colab_bench.py orchestration and auto-stop safety."""

from __future__ import annotations

import dataclasses
import importlib.metadata
import importlib.util
import json
import shutil
import subprocess
import urllib.error
import urllib.request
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
    assert cfg.startup_timeout == 1200
    startup_field = next(
        f for f in dataclasses.fields(colab_bench.ColabBenchConfig) if f.name == "startup_timeout"
    )
    assert startup_field.default == 1200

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
    assert "--export-atif" in steps[0].args
    assert steps[0].args.index("--export-atif") + 1 == steps[0].args.index("--resume")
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
        "stage1_full_harness_compaction_stress",
        "stage1_quick_harness_memory",
        "stage2_quick_workspace",
        "stage2_quick_aa",
        "stage2_quick_open",
    ]
    for step in steps:
        assert "--export-atif" in step.args
        assert step.args.index("--export-atif") + 1 == step.args.index("--resume")

    sec_args = steps[1].args
    assert "--profile" in sec_args and "full" in sec_args
    assert "minimal,penna" in sec_args

    core_args = steps[2].args
    assert "--profile" in core_args and "full" in core_args
    assert "minimal,penna" in core_args
    core_axes = core_args[core_args.index("--axes") + 1]
    assert "compaction_retention" in core_axes
    assert "open_memory_locomo" not in core_axes

    stress_args = steps[3].args
    assert "--profile" in stress_args and "full" in stress_args
    assert stress_args[stress_args.index("--harnesses") + 1] == "penna_compact_stress"
    assert (
        stress_args[stress_args.index("--axes") + 1]
        == "compaction_retention,compaction_probes"
    )
    assert "--export-atif" in stress_args

    mem_args = steps[4].args
    assert "--profile" in mem_args and "quick" in mem_args
    assert mem_args[mem_args.index("--axes") + 1] == "open_memory_locomo"

    ws_args = steps[5].args
    assert "--tier" in ws_args and "2" in ws_args
    assert "raw,minimal,penna" in ws_args

    open_args = steps[7].args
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
    assert script.count('"--enable-prompt-tokens-details"') == 1
    assert "--tool-call-parser" in script
    assert "--reasoning-parser" in script
    assert "--trust-remote-code" in script

    dedup_cfg = colab_bench.parse_config(
        [
            "--model",
            "meta-models/Muse-Glimmer-1.5-30B",
            "--vllm-arg=--enable-prompt-tokens-details",
            "--results-root",
            str(tmp_path),
        ]
    )
    dedup_script = colab_bench.build_remote_server_script(dedup_cfg)
    assert dedup_script.count('"--enable-prompt-tokens-details"') == 1

    optout_cfg = colab_bench.parse_config(
        [
            "--model",
            "meta-models/Muse-Glimmer-1.5-30B",
            "--vllm-arg=--no-enable-prompt-tokens-details",
            "--results-root",
            str(tmp_path),
        ]
    )
    optout_script = colab_bench.build_remote_server_script(optout_cfg)
    assert '"--enable-prompt-tokens-details"' not in optout_script
    assert '"--no-enable-prompt-tokens-details"' in optout_script


def test_redact_cmd_for_log_masks_env_secrets_in_run_checked(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "hf_live_super_secret_token_value"
    cmd = [
        "colab",
        "exec",
        "-s",
        "penna-eval",
        "--env",
        f"HF_TOKEN={secret}",
        f"--env=OTHER_KEY={secret}",
        "--",
        "python3",
        "-c",
        "print(1)",
    ]
    formatted = colab_bench._redact_cmd_for_log(cmd)
    assert secret not in formatted
    assert "--env HF_TOKEN=***" in formatted
    assert "--env=OTHER_KEY=***" in formatted
    assert "python3 -c print(1)" in formatted

    class _FakeCompleted:
        returncode = 0

    seen_cmds: list[list[str]] = []

    def _fake_run(argv: list[str], **_kw: object) -> _FakeCompleted:
        seen_cmds.append(list(argv))
        return _FakeCompleted()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    colab_bench._run_checked(cmd, label="Start remote inference server")
    logged = capsys.readouterr().out
    assert secret not in logged
    assert "--env HF_TOKEN=***" in logged
    assert "--env=OTHER_KEY=***" in logged
    assert seen_cmds == [cmd]
    assert f"HF_TOKEN={secret}" in seen_cmds[0]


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
    exec_calls = [c for c in calls if len(c) >= 2 and c[1] == "exec"]
    assert len(exec_calls) == 1
    assert exec_calls[0][exec_calls[0].index("--timeout") + 1] == "1320"
    assert ["colab", "stop", "-s", "unit-stop-test"] in calls


def _execute_generated_remote_script(tmp_path: Path, script: str) -> None:
    script_path = tmp_path / "generated_remote_start.py"
    script_path.write_text(script, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("_colab_remote_test", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Failed to create module spec for generated remote script")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)


def test_build_remote_start_script_enforces_vllm_036_and_reuses_live_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    reuse_cfg = colab_bench.parse_config(
        [
            "--model",
            "Qwen/Qwen4-35B-A3B-FP8",
            "--reuse-session",
            "--results-root",
            str(tmp_path),
        ]
    )
    script = colab_bench.build_remote_start_script(reuse_cfg)
    compile(script, "<colab_remote_reuse>", "exec")
    assert '"min_vllm_version": "0.36.0"' in script
    assert '"reuse_running": true' in script
    assert '"served_model_name": "Qwen/Qwen4-35B-A3B-FP8"' in script
    assert "vllm>=" in script
    assert "REUSING already-running server for" in script

    # Case 1: vLLM >= 0.36.0 already installed and live server serves target model -> immediate exit(0)
    run_cmds: list[list[str]] = []

    class _FakeCompleted:
        def __init__(self, returncode: int = 0, stdout: str = "NVIDIA H100") -> None:
            self.returncode = returncode
            self.stdout = stdout

    class _FakeHttpResponse:
        def __init__(self, status: int, body: dict[str, object]) -> None:
            self.status = status
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> _FakeHttpResponse:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    def _fake_run(cmd: list[str], **_kwargs: object) -> _FakeCompleted:
        run_cmds.append(list(cmd))
        return _FakeCompleted()

    def _forbid_popen(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("Popen must not be called when reusing a live matching server")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(subprocess, "Popen", _forbid_popen)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(importlib.metadata, "version", lambda _pkg: "0.36.1")
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda url, timeout=3: _FakeHttpResponse(
            200,
            {"data": [{"id": "Qwen/Qwen4-35B-A3B-FP8"}]},
        ),
    )

    with pytest.raises(SystemExit) as exc_info:
        _execute_generated_remote_script(tmp_path, script)
    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert "[colab-remote] REUSING already-running server for Qwen/Qwen4-35B-A3B-FP8" in out
    assert not any("vllm>=0.36.0" in part for cmd in run_cmds for part in cmd)

    # Case 2: vLLM binary exists but installed version < 0.36.0 -> upgrades to vllm>=0.36.0
    fresh_cfg = colab_bench.parse_config(
        [
            "--model",
            "Qwen/Qwen4-35B-A3B-FP8",
            "--results-root",
            str(tmp_path),
        ]
    )
    fresh_script = colab_bench.build_remote_start_script(fresh_cfg)
    run_cmds.clear()

    class _AbortAfterUpgradeError(RuntimeError):
        pass

    def _stop_at_popen(*_args: object, **_kwargs: object) -> object:
        raise _AbortAfterUpgradeError("reached server launch after upgrade")

    monkeypatch.setattr(importlib.metadata, "version", lambda _pkg: "0.35.2")
    monkeypatch.setattr(subprocess, "Popen", _stop_at_popen)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda _url, timeout=3: (_ for _ in ()).throw(urllib.error.URLError("not running")),
    )
    # Redirect /content paths in generated script to tmp_path so LOG_PATH.open succeeds on Windows
    sandboxed_script = fresh_script.replace("/content/", (tmp_path.as_posix() + "/"))
    with pytest.raises(_AbortAfterUpgradeError):
        _execute_generated_remote_script(tmp_path, sandboxed_script)

    install_cmds = [cmd for cmd in run_cmds if any(part == "vllm>=0.36.0" for part in cmd)]
    assert len(install_cmds) == 1


@pytest.mark.parametrize("gpu", ["H100", "G4", "L4"])
def test_single_shape_gpus_omit_high_mem_flag(
    gpu: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert colab_bench.effective_high_mem(gpu, True) is False
    assert colab_bench.build_provision_command("colab", "sess", gpu, True) == [
        "colab",
        "new",
        "-s",
        "sess",
        "--gpu",
        gpu,
    ]

    def _forbid_run(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("subprocess.run must not be called during --dry-run")

    monkeypatch.setattr(subprocess, "run", _forbid_run)
    rc = colab_bench.main(
        [
            "--model",
            "Qwen/Qwen4-35B-A3B-FP8",
            "--gpu",
            gpu,
            "--high-mem",
            "--phase",
            "coverage",
            "--skip-gate",
            "--results-root",
            str(tmp_path / "dry"),
            "--dry-run",
        ]
    )
    assert rc == 0
    dry_out = capsys.readouterr().out
    assert f"gpu={gpu}, high_mem=False" in dry_out
    assert f"omitting --high-mem for single-shape GPU {gpu}" in dry_out
    assert "shape=hm" in dry_out
    prov_section = dry_out.split("1. Provision command:\n", 1)[1].split("\n", 1)[0]
    assert "--high-mem" not in prov_section

    calls: list[list[str]] = []

    class _FakeCompleted:
        def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd: list[str], **_kwargs: object) -> _FakeCompleted:
        calls.append(list(cmd))
        if len(cmd) >= 2 and cmd[1] == "exec":
            return _FakeCompleted(1, stderr="abort after provision check")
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
            "Qwen/Qwen4-35B-A3B-FP8",
            "--gpu",
            gpu,
            "--high-mem",
            "--session",
            f"unit-{gpu.lower()}",
            "--phase",
            "gate",
            "--results-root",
            str(tmp_path / "live"),
        ]
    )
    with pytest.raises(RuntimeError, match="Start remote inference server failed"):
        colab_bench.run_colab_benchmark(cfg)

    live_out = capsys.readouterr().out
    assert f"omitting --high-mem for single-shape GPU {gpu}" in live_out
    assert "shape=hm" in live_out
    assert ["colab", "new", "-s", f"unit-{gpu.lower()}", "--gpu", gpu] in calls
    new_calls = [c for c in calls if len(c) >= 2 and c[1] == "new"]
    assert len(new_calls) == 1
    assert "--high-mem" not in new_calls[0]


@pytest.mark.parametrize("gpu", ["A100", "T4"])
def test_multi_shape_gpus_retain_high_mem_flag(
    gpu: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert colab_bench.effective_high_mem(gpu, True) is True
    assert colab_bench.build_provision_command("colab", "sess", gpu, True) == [
        "colab",
        "new",
        "-s",
        "sess",
        "--gpu",
        gpu,
        "--high-mem",
    ]

    def _forbid_run(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("subprocess.run must not be called during --dry-run")

    monkeypatch.setattr(subprocess, "run", _forbid_run)
    rc = colab_bench.main(
        [
            "--model",
            "Qwen/Qwen3.5-35B-A3B",
            "--gpu",
            gpu,
            "--high-mem",
            "--phase",
            "gate",
            "--results-root",
            str(tmp_path / "dry"),
            "--dry-run",
        ]
    )
    assert rc == 0
    dry_out = capsys.readouterr().out
    assert f"gpu={gpu}, high_mem=True" in dry_out
    assert "omitting --high-mem" not in dry_out
    prov_section = dry_out.split("1. Provision command:\n", 1)[1].split("\n", 1)[0]
    assert "--high-mem" in prov_section

    calls: list[list[str]] = []

    class _FakeCompleted:
        def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd: list[str], **_kwargs: object) -> _FakeCompleted:
        calls.append(list(cmd))
        if len(cmd) >= 2 and cmd[1] == "exec":
            return _FakeCompleted(1, stderr="abort after provision check")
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
            "--gpu",
            gpu,
            "--high-mem",
            "--session",
            f"unit-{gpu.lower()}",
            "--phase",
            "gate",
            "--results-root",
            str(tmp_path / "live"),
        ]
    )
    with pytest.raises(RuntimeError, match="Start remote inference server failed"):
        colab_bench.run_colab_benchmark(cfg)

    live_out = capsys.readouterr().out
    assert "omitting --high-mem" not in live_out
    assert ["colab", "new", "-s", f"unit-{gpu.lower()}", "--gpu", gpu, "--high-mem"] in calls

