"""Zero-mock behavior tests for peer harness runner parity, Harbor infra-noise controls, and anchored incremental compaction."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from benchmarks.adapters.harbor_import import (
    INFRA_NOISE_THRESHOLD,
    import_harbor_job,
)
from benchmarks.adapters.peer_cli import (
    LOCAL_PEER_HARNESSES,
    STRIPPED_SEARCH_ENV_KEYS,
    build_local_peer_command,
)
from benchmarks.harbor import run_harbor
from benchmarks.runners import (
    RUNNER_REGISTRY,
    ExternalPeerCliRunner,
    _pin_host_uv_dirs,
    build_runner,
)
from benchmarks.tasks import GradeResult, TaskSpec

from penna.context.compact import (
    INCREMENTAL_SUMMARY_PROMPT,
    RECOVERY_HEADER_END,
    SUMMARY_PROMPT,
    CompactionConfig,
    incremental_summary_instruction,
    recovery_header,
    split_anchored_summary,
    summary_message,
)
from penna.context.session import Session
from penna.model.dialect import WindowFact
from penna.model.pool import FailoverModel, ModelNodeConfig, ModelPool, RoleModel, RoleRouting
from penna.model.sampling import Sampling
from penna.model.structured import OutputSchema
from penna.runtime.core.compaction import Tokens, _NamedTracedModel, adapt_traced_model, compact_context
from penna.trace.recorder import Trace, TracedAuxModel
from penna.utils import events as ev

from .agent_factory import make_agent


def _make_solution_task(task_id: str = "peer_smoke") -> TaskSpec:
    def _prepare(sandbox: Path) -> None:
        (sandbox / "README.txt").write_text("Write solution.py returning 42.\n", encoding="utf-8")

    def _grade(sandbox: Path, final_text: str, _trace: list[dict[str, object]]) -> GradeResult:
        sol = sandbox / "solution.py"
        if not sol.is_file():
            return GradeResult(False, "missing solution.py", {})
        content = sol.read_text(encoding="utf-8")
        ok = "42" in content and "DONE" in final_text.upper()
        return GradeResult(ok, "matched solution.py and final_text" if ok else "mismatch", {})

    return TaskSpec(
        id=task_id,
        axis="coding",
        source_dataset="local_smoke",
        prompt="Create solution.py returning 42 and say DONE.",
        prepare_sandbox=_prepare,
        grade=_grade,
    )


def _create_peer_stub(bin_dir: Path, name: str, script_body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    py_script = bin_dir / f"{name}_stub.py"
    py_script.write_text(script_body, encoding="utf-8")
    if sys.platform == "win32":
        wrapper = bin_dir / f"{name}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
        return wrapper
    wrapper = bin_dir / name
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return wrapper


def _write_trial(
    job_dir: Path,
    trial_name: str,
    *,
    harness: str = "penna",
    passed: bool = True,
    rc_exc: dict[str, object] | None = None,
    stderr: str = "",
) -> None:
    tdir = job_dir / trial_name
    agent_dir = tdir / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    if stderr:
        (agent_dir / "penna.stderr").write_text(stderr, encoding="utf-8")
    doc: dict[str, object] = {
        "trial_name": trial_name,
        "task_name": trial_name.split("__", 1)[0],
        "agent_info": {"name": harness, "model_info": {"name": "openai/gpt-4o"}},
        "agent_result": {"n_input_tokens": 500, "n_output_tokens": 50, "n_cache_tokens": 100},
        "verifier_result": {"rewards": {"reward": 1.0 if passed else 0.0}},
        "started_at": "2026-06-01T00:00:00Z",
        "finished_at": "2026-06-01T00:00:05Z",
    }
    if rc_exc is not None:
        doc["exception_info"] = rc_exc
    (tdir / "result.json").write_text(json.dumps(doc), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Local Peer Harness Runner Parity
# ---------------------------------------------------------------------------


def test_runner_registry_resolves_all_local_peer_harnesses() -> None:
    expected = ("opencode", "codex", "claude-code", "mini-swe-agent", "aider")
    assert LOCAL_PEER_HARNESSES == expected
    for name in expected:
        assert name in RUNNER_REGISTRY
        runner = build_runner(name, base_url="http://127.0.0.1:8080/v1", model="qwen3", api_key="k")
        assert isinstance(runner, ExternalPeerCliRunner)
        assert runner.name == name


def test_build_local_peer_command_isolates_env_for_every_peer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in STRIPPED_SEARCH_ENV_KEYS:
        monkeypatch.setenv(key, f"secret-{key}")

    workdir = tmp_path / "repo"
    workdir.mkdir()
    iso_home = tmp_path / "iso_home"

    expected_bins = {
        "opencode": "opencode",
        "codex": "codex",
        "claude-code": "claude",
        "mini-swe-agent": "mini",
        "aider": "aider",
    }
    for peer, bin_name in expected_bins.items():
        cmd, env = build_local_peer_command(
            peer,
            prompt="Fix tests",
            workdir=workdir,
            base_url="http://127.0.0.1:9999/v1",
            model="qwen3",
            api_key="test-key",
            sandbox_home=iso_home,
        )
        assert cmd[0] == bin_name
        assert env["HOME"] == str(iso_home.resolve())
        assert env["XDG_CONFIG_HOME"] == str((iso_home / ".config").resolve())
        assert env["OPENAI_BASE_URL"] == "http://127.0.0.1:9999/v1"
        assert env["OPENAI_API_KEY"] == "test-key"
        for key in STRIPPED_SEARCH_ENV_KEYS:
            assert key not in env
            assert os.environ.get(key) == f"secret-{key}"

        if peer == "claude-code":
            assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:9999/v1"
            assert env["ANTHROPIC_API_KEY"] == "test-key"
            assert env["CLAUDE_CONFIG_DIR"] == str((iso_home / ".claude").resolve())
        elif peer == "codex":
            assert env["CODEX_HOME"] == str((iso_home / ".codex").resolve())
        elif peer == "opencode":
            assert env["OPENCODE_CONFIG_DIR"] == str((iso_home / ".config" / "opencode").resolve())
        elif peer == "mini-swe-agent":
            assert env["MSWEA_SILENT_STARTUP"] == "1"
        elif peer == "aider":
            assert env["AIDER_ANALYTICS"] == "false"

    with pytest.raises(ValueError, match="Unsupported local peer harness"):
        build_local_peer_command(
            "unknown-peer",
            prompt="Hi",
            workdir=workdir,
            base_url="http://127.0.0.1:9999/v1",
            model="qwen3",
            api_key="k",
        )


def test_external_peer_runner_fails_explicitly_when_binary_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_path = tmp_path / "empty_bin"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))

    runner = build_runner("opencode", base_url="http://127.0.0.1:8080/v1", model="qwen3")
    metrics = runner.run_task(_make_solution_task("missing_bin"), artifact_dir=tmp_path / "artifacts")
    assert metrics.passed is False
    assert metrics.rc == -1
    assert metrics.timed_out is False
    assert metrics.grade_reason.startswith("peer_binary_missing:")
    assert metrics.stop_reason == "binary_missing"
    assert (tmp_path / "artifacts" / "opencode__missing_bin.stream.jsonl").is_file()


def test_external_peer_runner_executes_real_subprocess_stub_and_grades(tmp_path: Path) -> None:
    stub_body = (
        "import json, pathlib, sys\n"
        "pathlib.Path('solution.py').write_text('def answer():\\n    return 42\\n', encoding='utf-8')\n"
        "print(json.dumps({'type': 'tool_call', 'name': 'write_file'}))\n"
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1200, 'cached_input_tokens': 400, 'output_tokens': 90}, 'cost_usd': 0.0125}))\n"
        "print(json.dumps({'type': 'result', 'result': 'DONE: created solution.py', 'stop_reason': 'end_turn', 'num_turns': 2}))\n"
    )
    exe = _create_peer_stub(tmp_path / "bin", "codex", stub_body)
    runner = ExternalPeerCliRunner(
        peer_name="codex",
        base_url="http://127.0.0.1:8080/v1",
        model="custom-local",
        api_key="k",
        timeout_s=30.0,
        executable_override=str(exe),
    )
    metrics = runner.run_task(_make_solution_task("stub_pass"), artifact_dir=tmp_path / "artifacts")
    assert metrics.passed is True
    assert metrics.rc == 0
    assert metrics.turns == 2
    assert metrics.prompt_tokens == 1200
    assert metrics.cached_tokens == 400
    assert metrics.completion_tokens == 90
    assert metrics.kv_cache_hit_pct == round(100.0 * 400 / 1200, 2)
    assert metrics.tool_calls == 1
    assert metrics.cost_usd == 0.0125
    assert metrics.stop_reason == "end_turn"
    assert "DONE" in metrics.final_text
    assert metrics.deliverable_path.endswith("codex__stub_pass.solution.py")

    # Non-zero exit must always FAIL even if solution.py was written
    fail_body = (
        "import pathlib, sys\n"
        "pathlib.Path('solution.py').write_text('def answer():\\n    return 42\\n', encoding='utf-8')\n"
        "sys.stderr.write('boom')\n"
        "sys.exit(2)\n"
    )
    fail_exe = _create_peer_stub(tmp_path / "bin", "aider_fail", fail_body)
    fail_runner = ExternalPeerCliRunner(
        peer_name="aider",
        base_url="http://127.0.0.1:8080/v1",
        model="custom-local",
        timeout_s=30.0,
        executable_override=str(fail_exe),
    )
    fail_metrics = fail_runner.run_task(_make_solution_task("stub_fail"), artifact_dir=tmp_path / "artifacts")
    assert fail_metrics.passed is False
    assert fail_metrics.rc == 2
    assert "nonzero_exit" in fail_metrics.grade_reason
    assert "boom" in fail_metrics.stderr_tail

    # Plain-text stdout fallback still grades deterministically
    plain_body = (
        "import pathlib\n"
        "pathlib.Path('solution.py').write_text('def answer():\\n    return 42\\n', encoding='utf-8')\n"
        "print('DONE plain text response')\n"
    )
    plain_exe = _create_peer_stub(tmp_path / "bin", "mini_plain", plain_body)
    plain_runner = ExternalPeerCliRunner(
        peer_name="mini-swe-agent",
        base_url="http://127.0.0.1:8080/v1",
        model="custom-local",
        timeout_s=30.0,
        executable_override=str(plain_exe),
    )
    plain_metrics = plain_runner.run_task(_make_solution_task("stub_plain"), artifact_dir=tmp_path / "artifacts")
    assert plain_metrics.passed is True
    assert plain_metrics.turns == 1
    assert "DONE plain text response" in plain_metrics.final_text


def test_external_peer_runner_uvx_fallback_for_aider_and_override_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in STRIPPED_SEARCH_ENV_KEYS:
        monkeypatch.setenv(key, f"leaked-{key}")
    monkeypatch.delenv("UV_PYTHON", raising=False)

    bin_dir = tmp_path / "uvx_only_bin"
    capture_file = tmp_path / "uvx_capture.json"
    uvx_stub_body = (
        "import json, os, pathlib, sys\n"
        f"capture = pathlib.Path({str(capture_file)!r})\n"
        "capture.write_text(json.dumps({\n"
        "    'argv': sys.argv[1:],\n"
        "    'uv_python': os.environ.get('UV_PYTHON'),\n"
        "    'aider_analytics': os.environ.get('AIDER_ANALYTICS'),\n"
        "    'home': os.environ.get('HOME'),\n"
        "    'leaked_keys': [k for k in os.environ if k in "
        f"{sorted(STRIPPED_SEARCH_ENV_KEYS)!r}],\n"
        "}), encoding='utf-8')\n"
        "pathlib.Path('solution.py').write_text('def answer():\\n    return 42\\n', encoding='utf-8')\n"
        "print('DONE via uvx aider fallback')\n"
    )
    _create_peer_stub(bin_dir, "uvx", uvx_stub_body)
    monkeypatch.setenv("PATH", str(bin_dir))

    runner = ExternalPeerCliRunner(
        peer_name="aider",
        base_url="http://127.0.0.1:8080/v1",
        model="qwen3-4b",
        api_key="test-key",
        timeout_s=30.0,
        executable_override="   ",
    )
    assert runner.executable_override is None
    metrics = runner.run_task(_make_solution_task("aider_uvx"), artifact_dir=tmp_path / "artifacts")
    assert metrics.passed is True
    assert metrics.rc == 0
    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    argv = captured["argv"]
    assert argv[:3] == ["--from", "aider-chat", "aider"]
    assert "--edit-format" in argv and argv[argv.index("--edit-format") + 1] == "diff"
    assert "--no-check-update" in argv
    assert "--no-show-model-warnings" in argv
    assert "--no-show-release-notes" in argv
    assert captured["uv_python"] == "3.12"
    assert captured["aider_analytics"] == "false"
    assert captured["leaked_keys"] == []
    assert captured["home"] and "peer_bench_aider_" in captured["home"]

    # Explicit operator UV_PYTHON must be preserved rather than overwritten by the 3.12 default
    monkeypatch.setenv("UV_PYTHON", "3.11")
    custom_py_metrics = runner.run_task(
        _make_solution_task("aider_uvx_custom_py"), artifact_dir=tmp_path / "artifacts"
    )
    assert custom_py_metrics.passed is True
    assert json.loads(capture_file.read_text(encoding="utf-8"))["uv_python"] == "3.11"

    # POSIX host uv cache/python pinning keeps uvx off disposable iso_home while respecting overrides
    fake_home = tmp_path / "host_home"
    linux_env: dict[str, str] = {"XDG_CACHE_HOME": "/tmp/iso/cache", "XDG_DATA_HOME": "/tmp/iso/data"}
    _pin_host_uv_dirs(linux_env, platform="linux", host_env={}, host_home=fake_home)
    assert linux_env["UV_CACHE_DIR"] == str(fake_home / ".cache" / "uv")
    assert linux_env["UV_PYTHON_INSTALL_DIR"] == str(fake_home / ".local" / "share" / "uv" / "python")

    mac_env: dict[str, str] = {}
    _pin_host_uv_dirs(mac_env, platform="darwin", host_env={}, host_home=fake_home)
    assert mac_env["UV_CACHE_DIR"] == str(fake_home / "Library" / "Caches" / "uv")
    assert mac_env["UV_PYTHON_INSTALL_DIR"] == str(fake_home / ".local" / "share" / "uv" / "python")

    preset_env: dict[str, str] = {
        "UV_CACHE_DIR": "/opt/uv-cache",
        "UV_PYTHON_INSTALL_DIR": "/opt/uv-pythons",
    }
    _pin_host_uv_dirs(preset_env, platform="linux", host_env={}, host_home=fake_home)
    assert preset_env["UV_CACHE_DIR"] == "/opt/uv-cache"
    assert preset_env["UV_PYTHON_INSTALL_DIR"] == "/opt/uv-pythons"

    # Explicit executable_override pointing to missing path must NOT fall back to uvx
    override_runner = ExternalPeerCliRunner(
        peer_name="aider",
        base_url="http://127.0.0.1:8080/v1",
        model="qwen3-4b",
        api_key="test-key",
        timeout_s=30.0,
        executable_override=str(tmp_path / "does_not_exist_aider"),
    )
    override_metrics = override_runner.run_task(
        _make_solution_task("aider_override_missing"), artifact_dir=tmp_path / "artifacts"
    )
    assert override_metrics.passed is False
    assert override_metrics.stop_reason == "binary_missing"
    assert override_metrics.grade_reason.startswith("peer_binary_missing:")

    # Empty PATH (neither aider nor uvx present) still fails loudly with peer_binary_missing
    empty_path = tmp_path / "empty_bin"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))
    missing_metrics = runner.run_task(
        _make_solution_task("aider_all_missing"), artifact_dir=tmp_path / "artifacts"
    )
    assert missing_metrics.passed is False
    assert missing_metrics.stop_reason == "binary_missing"
    assert missing_metrics.grade_reason.startswith("peer_binary_missing:")


# ---------------------------------------------------------------------------
# 2. Harbor Anti-Infrastructure-Noise Controls
# ---------------------------------------------------------------------------


def test_harbor_resource_headroom_and_peer_arena_extended_yaml() -> None:
    args_default = run_harbor._parse_args(
        [
            "--preset",
            "terminal-bench-2",
            "--base-url",
            "http://127.0.0.1:8080/v1",
            "--model",
            "gpt-4o",
        ]
    )
    cfg_default = run_harbor.build_run_config(args_default)
    assert cfg_default.resource_headroom == 3.0
    yaml_default = run_harbor.render_harbor_yaml(cfg_default)
    assert "  override_cpus: 6" in yaml_default
    assert "  override_memory_mb: 12288" in yaml_default
    assert not any(ln.lstrip().startswith("resource_headroom:") for ln in yaml_default.splitlines())

    args_unit = run_harbor._parse_args(
        [
            "--preset",
            "terminal-bench-2",
            "--resource-headroom",
            "1.0",
            "--base-url",
            "http://127.0.0.1:8080/v1",
            "--model",
            "gpt-4o",
        ]
    )
    cfg_unit = run_harbor.build_run_config(args_unit)
    yaml_unit = run_harbor.render_harbor_yaml(cfg_unit)
    assert "override_cpus:" not in yaml_unit
    assert "override_memory_mb:" not in yaml_unit

    args_ext = run_harbor._parse_args(
        [
            "--preset",
            "terminal-bench-4.1",
            "--peer-arena-extended",
            "--resource-headroom",
            "4.0",
            "--base-url",
            "http://127.0.0.1:8080/v1",
            "--model",
            "gpt-4o",
        ]
    )
    cfg_ext = run_harbor.build_run_config(args_ext)
    assert cfg_ext.agents == ("penna", "opencode", "mini-swe-agent", "terminus-2")
    assert cfg_ext.resource_headroom == 4.0
    yaml_ext = run_harbor.render_harbor_yaml(cfg_ext)
    assert 'name: "opencode"' in yaml_ext
    assert "  override_cpus: 8" in yaml_ext
    assert "  override_memory_mb: 16384" in yaml_ext
    assert not any(ln.lstrip().startswith("resource_headroom:") for ln in yaml_ext.splitlines())

    harbor_bin = shutil.which("harbor")
    if harbor_bin:
        with tempfile.TemporaryDirectory(prefix="penna-harbor-test-") as tmpdir:
            cfg_path = Path(tmpdir) / "headroom.yaml"
            cfg_path.write_text(yaml_default, encoding="utf-8")
            proc = subprocess.run(
                [harbor_bin, "run", "--config", str(cfg_path), "--print-config"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                timeout=30,
            )
            assert proc.returncode == 0, proc.stderr or proc.stdout
            parsed = json.loads(proc.stdout)
            env_cfg = parsed["environment"]
            assert env_cfg["override_cpus"] == 6
            assert env_cfg["override_memory_mb"] == 12288

    for bad in ("0.5", "0", "-1", "nan", "inf"):
        bad_args = run_harbor._parse_args(
            [
                "--resource-headroom",
                bad,
                "--base-url",
                "http://127.0.0.1:8080/v1",
                "--model",
                "gpt-4o",
            ]
        )
        with pytest.raises(ValueError, match="resource.headroom"):
            run_harbor.build_run_config(bad_args)


def test_harbor_import_detects_infra_noise_above_one_percent(tmp_path: Path) -> None:
    clean_job = tmp_path / "clean_job"
    clean_job.mkdir()
    _write_trial(clean_job, "t1__penna_0", passed=True)
    _write_trial(clean_job, "t2__penna_0", passed=False)  # ordinary wrong answer, NOT infra
    clean_res = import_harbor_job(clean_job)
    assert clean_res.infra_failure_count == 0
    assert clean_res.infra_failure_rate == 0.0
    assert clean_res.infra_noise_warning == ""
    assert clean_res.run_meta["infra_noise_warning"] == ""

    noisy_job = tmp_path / "noisy_job"
    noisy_job.mkdir()
    _write_trial(noisy_job, "t1__penna_0", passed=True)
    _write_trial(noisy_job, "t2__penna_0", passed=False)
    _write_trial(
        noisy_job,
        "t3__penna_0",
        passed=False,
        rc_exc={"exception_type": "DockerException", "exception_message": "container killed: OOMKilled"},
    )
    _write_trial(
        noisy_job,
        "t4__penna_0",
        passed=False,
        stderr="environment setup failed: no space left on device",
    )
    noisy_res = import_harbor_job(noisy_job)
    assert INFRA_NOISE_THRESHOLD == 0.01
    assert noisy_res.infra_failure_count == 2
    assert noisy_res.infra_failure_rate == 0.5
    assert "50.00%" in noisy_res.infra_noise_warning
    assert noisy_res.infra_noise_warning in noisy_res.warnings
    assert noisy_res.run_meta["infra_failure_count"] == 2
    assert noisy_res.run_meta["infra_failure_rate"] == 0.5


# ---------------------------------------------------------------------------
# 3. Anchored Incremental Compaction
# ---------------------------------------------------------------------------


def test_split_anchored_summary_and_incremental_instruction() -> None:
    assert split_anchored_summary([]) == (None, [])

    round1_msgs: list[dict[str, object]] = [
        {"role": "user", "content": "Inspect src/app.py"},
        {"role": "assistant", "content": "I read it."},
    ]
    prior, delta = split_anchored_summary(round1_msgs)
    assert prior is None
    assert delta == round1_msgs

    # Sync header merged with trailing user text
    sync_hdr = summary_message("Verified path: src/app.py:42", "Initial task")
    merged_sync: list[dict[str, object]] = [
        {"role": "user", "content": f"{sync_hdr['content']}\n\nNow fix the bug."},
        {"role": "assistant", "content": "Working on fix."},
    ]
    prior_s, delta_s = split_anchored_summary(merged_sync)
    assert prior_s == "Verified path: src/app.py:42"
    assert delta_s[0] == {"role": "user", "content": "Now fix the bug."}
    assert delta_s[1] == {"role": "assistant", "content": "Working on fix."}

    # Precompute header with RECOVERY_HEADER_END and merged user text
    pre_hdr = recovery_header("Verified path: src/core.py:10", "")
    merged_pre: list[dict[str, object]] = [
        {"role": "user", "content": f"{pre_hdr['content']}\n\nRun pytest next."},
        {"role": "assistant", "content": "Running pytest."},
    ]
    prior_p, delta_p = split_anchored_summary(merged_pre)
    assert prior_p is not None and "src/core.py:10" in prior_p
    assert RECOVERY_HEADER_END not in prior_p
    assert delta_p[0] == {"role": "user", "content": "Run pytest next."}
    assert delta_p[1] == {"role": "assistant", "content": "Running pytest."}

    # Minimal standalone summary message
    minimal_msgs: list[dict[str, object]] = [
        {"role": "user", "content": "<conversation-summary>\nKept fact A\n</conversation-summary>"},
        {"role": "assistant", "content": "Delta step 1"},
    ]
    prior_m, delta_m = split_anchored_summary(minimal_msgs)
    assert prior_m == "Kept fact A"
    assert delta_m == [{"role": "assistant", "content": "Delta step 1"}]

    inst = incremental_summary_instruction(
        "<conversation-summary>Fact X at src/x.py:1</conversation-summary>",
        extra_instructions="keep error codes",
        kept_note="Newest 2 messages stay verbatim.",
    )
    assert "Fact X at src/x.py:1" in inst
    assert "<prior-summary>" in inst
    assert "</prior-summary>" in inst
    assert "keep error codes" in inst
    assert "Newest 2 messages stay verbatim." in inst
    assert "<conversation-summary>" not in inst


class _RecordingSummaryModel:
    name = "fake-incremental-compact"

    def __init__(
        self,
        replies: list[str],
        *,
        window_tokens: int = 32_000,
        finish_reasons: list[str] | None = None,
    ) -> None:
        self._replies = list(replies)
        self._finish_reasons = list(finish_reasons or [])
        self.requests: list[tuple[list[dict[str, object]], list[dict[str, object]]]] = []
        self.window = WindowFact(
            tokens=window_tokens,
            source="setting",
            engine_tokens=None,
            setting_tokens=window_tokens,
        )

    async def stream(self, messages: list[dict[str, object]], tools: list[dict[str, object]]):
        self.requests.append((messages, tools))
        text = self._replies.pop(0) if self._replies else "Merged summary."
        reason = self._finish_reasons.pop(0) if self._finish_reasons else "stop"
        yield ev.TextDelta(text=text)
        yield ev.StreamDone(finish_reason=reason)


def _separate_compact_pool(
    lead_model: _RecordingSummaryModel,
    compact_model: _RecordingSummaryModel,
) -> ModelPool:
    return ModelPool(
        nodes={
            "lead": ModelNodeConfig(name="lead", base_url="http://127.0.0.1:19101/v1", model="lead-m", max_concurrency=1),
            "compact": ModelNodeConfig(name="compact", base_url="http://127.0.0.1:19102/v1", model="compact-m", max_concurrency=1),
        },
        routing=RoleRouting(lead="lead", compact="compact"),
        instances={"lead": lead_model, "compact": compact_model},
    )


def test_multi_round_compaction_uses_delta_only_and_respects_ablation(tmp_path: Path) -> None:
    assert INCREMENTAL_SUMMARY_PROMPT.startswith("## Context Compaction (Incremental)")

    # 1. Separate compact worker (shares_for_prefix=False): Round 1 uses SUMMARY_PROMPT;
    # Round 2 with incremental_merge=True sends only delta + <prior-summary> with tools=[].
    async def _run_cold_incremental() -> tuple[list[tuple[list[dict[str, object]], list[dict[str, object]]]], list[dict[str, object]]]:
        lead_model = _RecordingSummaryModel(["unused"])
        compact_model = _RecordingSummaryModel([
            "Verified: src/alpha.py:12 enforces constraint ALPHA_ONLY.",
            "Merged: src/alpha.py:12 enforces ALPHA_ONLY; src/beta.py:7 fixes BETA_BUG.",
        ])
        pool = _separate_compact_pool(lead_model, compact_model)
        cfg = CompactionConfig(
            clear_at=2000,
            summarize_at=4000,
            keep_tool_results=0,
            keep_recent_turns=1,
            incremental_merge=True,
        )
        session = Session(path=tmp_path / "inc.jsonl", persist=False)
        agent = make_agent(
            workdir=tmp_path,
            session=session,
            model=lead_model,
            model_pool=pool,
            compaction=cfg,
        )
        # Seed long round-1 conversation
        session.append({"role": "user", "content": "Initial goal: keep ALPHA_ONLY intact."})
        for i in range(6):
            session.append({"role": "assistant", "content": f"Round1 work {i}: " + ("a" * 350)})
            session.append({"role": "user", "content": f"Round1 follow-up {i}: " + ("b" * 200)})
        tokens = Tokens()
        async for _ in compact_context(agent, tokens, "Initial goal", force_reason="manual"):
            pass
        assert len(compact_model.requests) >= 1
        r1_msgs, _ = compact_model.requests[-1]
        r1_text = "\n".join(str(m.get("content") or "") for m in r1_msgs)
        assert SUMMARY_PROMPT.splitlines()[0] in r1_text
        assert "## Context Compaction (Incremental)" not in r1_text

        # Now add long round-2 delta messages and compact again
        r1_req_count = len(compact_model.requests)
        for j in range(6):
            session.append({"role": "assistant", "content": f"DELTA_MARKER_{j}: " + ("c" * 350)})
            session.append({"role": "user", "content": f"DELTA_USER_{j}: " + ("d" * 200)})
        async for _ in compact_context(agent, tokens, "Finish beta", force_reason="manual"):
            pass
        assert len(compact_model.requests) == r1_req_count + 1
        r2_msgs, r2_tools = compact_model.requests[-1]
        assert r2_tools == []
        conv_contents = [str(m.get("content") or "") for m in r2_msgs if m.get("role") != "system"]
        assert any("DELTA_MARKER_0" in c for c in conv_contents)
        assert not any("<conversation-summary>" in c for c in conv_contents)
        assert not any("Round1 work 0" in c for c in conv_contents)
        r2_all_text = "\n".join(conv_contents)
        assert "## Context Compaction (Incremental)" in r2_all_text
        assert "<prior-summary>" in r2_all_text
        assert "src/alpha.py:12" in r2_all_text
        assert "ALPHA_ONLY" in r2_all_text
        return compact_model.requests, list(session.messages)

    _reqs, final_msgs = asyncio.run(_run_cold_incremental())
    final_head = str(final_msgs[0].get("content") or "")
    assert "ALPHA_ONLY" in final_head
    assert "src/alpha.py:12" in final_head
    assert "src/beta.py:7" in final_head

    # 2. Warm main-prefix path (shares_for_prefix=True, no overflow):
    # preserves KV-cache prefix reuse on Round 2 and falls back to cold delta-only incremental
    # summary when the main-prefix request is truncated (finish_reason="length").
    async def _run_warm_and_fallback() -> None:
        warm_model = _RecordingSummaryModel([
            "Verified: src/alpha.py:12 enforces constraint ALPHA_ONLY.",
            "Warm merged: ALPHA_ONLY and src/beta.py:7.",
        ])
        cfg = CompactionConfig(
            clear_at=2000,
            summarize_at=4000,
            keep_tool_results=0,
            keep_recent_turns=1,
            incremental_merge=True,
        )
        session = Session(path=tmp_path / "warm_inc.jsonl", persist=False)
        agent = make_agent(workdir=tmp_path, session=session, model=warm_model, compaction=cfg)
        session.append({"role": "user", "content": "Initial goal: keep ALPHA_ONLY intact."})
        for i in range(6):
            session.append({"role": "assistant", "content": f"WarmR1 work {i}: " + ("a" * 350)})
            session.append({"role": "user", "content": f"WarmR1 follow-up {i}: " + ("b" * 200)})
        tokens = Tokens()
        async for _ in compact_context(agent, tokens, "Initial goal", force_reason="manual"):
            pass
        for j in range(6):
            session.append({"role": "assistant", "content": f"WARM_DELTA_{j}: " + ("c" * 350)})
            session.append({"role": "user", "content": f"WARM_USER_{j}: " + ("d" * 200)})
        r1_count = len(warm_model.requests)
        async for _ in compact_context(agent, tokens, "Finish warm beta", force_reason="manual"):
            pass
        assert len(warm_model.requests) == r1_count + 1
        warm_r2_msgs, _warm_r2_tools = warm_model.requests[-1]
        warm_r2_last = str(warm_r2_msgs[-1].get("content") or "")
        assert "## Context Compaction" in warm_r2_last
        assert "Preserve all verified facts" in warm_r2_last
        assert any("ALPHA_ONLY" in str(m.get("content") or "") for m in warm_r2_msgs[:-1])

        # Now verify main-prefix length truncation falls back to cold delta-only incremental retry
        fb_model = _RecordingSummaryModel(
            ["Truncated warm summary.", "Recovered cold incremental summary."],
            finish_reasons=["length", "stop"],
        )
        fb_session = Session(path=tmp_path / "fb_inc.jsonl", persist=False)
        fb_agent = make_agent(workdir=tmp_path, session=fb_session, model=fb_model, compaction=cfg)
        prior_hdr = summary_message("Verified: src/anchor.py:9 keeps ANCHOR_FACT.", "Anchor task")
        fb_session.replace([
            prior_hdr,
            {"role": "assistant", "content": "FB_DELTA_0: " + ("x" * 1200)},
            {"role": "user", "content": "FB_USER_0: " + ("y" * 800)},
            {"role": "assistant", "content": "FB_DELTA_1: " + ("x" * 1200)},
            {"role": "user", "content": "Latest fb"},
        ])
        async for _ in compact_context(fb_agent, Tokens(), "Latest fb", force_reason="manual"):
            pass
        assert len(fb_model.requests) == 2
        fb_warm_msgs, _ = fb_model.requests[0]
        assert "## Context Compaction" in str(fb_warm_msgs[-1].get("content") or "")
        fb_cold_msgs, fb_cold_tools = fb_model.requests[1]
        assert fb_cold_tools == []
        fb_cold_conv = [str(m.get("content") or "") for m in fb_cold_msgs if m.get("role") != "system"]
        assert any("FB_DELTA_0" in c for c in fb_cold_conv)
        assert not any("<conversation-summary>" in c for c in fb_cold_conv)
        fb_cold_all = "\n".join(fb_cold_conv)
        assert "## Context Compaction (Incremental)" in fb_cold_all
        assert "<prior-summary>" in fb_cold_all
        assert "ANCHOR_FACT" in fb_cold_all

    asyncio.run(_run_warm_and_fallback())

    # 3. Ablation: incremental_merge=False falls back to standard full-history summarization
    async def _run_ablated() -> list[dict[str, object]]:
        lead_model = _RecordingSummaryModel(["unused"])
        compact_model = _RecordingSummaryModel(["Full re-summary."])
        pool = _separate_compact_pool(lead_model, compact_model)
        cfg = CompactionConfig(
            clear_at=400,
            summarize_at=600,
            keep_tool_results=0,
            keep_recent_turns=1,
            incremental_merge=False,
        )
        session = Session(path=tmp_path / "ablated.jsonl", persist=False)
        agent = make_agent(
            workdir=tmp_path,
            session=session,
            model=lead_model,
            model_pool=pool,
            compaction=cfg,
        )
        prior_hdr = summary_message("Anchored fact: KEEP_ABLATED_FACT", "Task")
        session.replace([
            prior_hdr,
            {"role": "assistant", "content": "DELTA_ABLATED: " + ("z" * 600)},
            {"role": "user", "content": "Next step " + ("w" * 400)},
            {"role": "assistant", "content": "More work " + ("y" * 600)},
            {"role": "user", "content": "Latest"},
        ])
        tokens = Tokens()
        async for _ in compact_context(agent, tokens, "Latest", force_reason="manual"):
            pass
        assert compact_model.requests
        last_msgs, _ = compact_model.requests[-1]
        return list(last_msgs)

    ablated_msgs = asyncio.run(_run_ablated())
    ablated_text = "\n".join(str(m.get("content") or "") for m in ablated_msgs)
    assert "<prior-summary>" not in ablated_text
    assert "<conversation-summary>" in ablated_text
    assert SUMMARY_PROMPT.splitlines()[0] in ablated_text


def test_incremental_compact_preserves_uncleared_tool_output_and_anti_hallucination_rule(tmp_path: Path) -> None:
    assert "NEVER invent or guess test names, counts, file paths, or command outputs" in INCREMENTAL_SUMMARY_PROMPT

    pytest_marker = "FAILED tests/test_billing.py::test_refund_rounding - AssertionError: 10 != 9"

    async def _run() -> list[dict[str, object]]:
        lead_model = _RecordingSummaryModel(["unused"])
        compact_model = _RecordingSummaryModel(["Updated summary with real pytest failure."])
        pool = _separate_compact_pool(lead_model, compact_model)
        cfg = CompactionConfig(
            clear_at=400,
            summarize_at=20_000,
            keep_tool_results=0,
            keep_recent_turns=1,
            incremental_merge=True,
        )
        session = Session(path=tmp_path / "inc_tool.jsonl", persist=False)
        agent = make_agent(
            workdir=tmp_path,
            session=session,
            model=lead_model,
            model_pool=pool,
            compaction=cfg,
        )
        prior_hdr = summary_message("Verified: src/billing.py:18 computes subtotal.", "Fix refund rounding")
        session.replace([
            prior_hdr,
            {
                "role": "assistant",
                "content": "Running pytest.",
                "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "Bash", "arguments": '{"command":"pytest"}'}}],
            },
            {
                "role": "tool",
                "tool_call_id": "tc1",
                "content": f"{pytest_marker}\n" + ("stdout line\n" * 60),
            },
            {"role": "assistant", "content": "Inspecting failure."},
            {"role": "user", "content": "Fix it now"},
        ])
        tokens = Tokens()
        async for _ in compact_context(agent, tokens, "Fix it now", force_reason="manual"):
            pass
        assert compact_model.requests
        return list(compact_model.requests[-1][0])

    req_msgs = asyncio.run(_run())
    conv_text = "\n".join(str(m.get("content") or "") for m in req_msgs if m.get("role") != "system")
    assert pytest_marker in conv_text
    assert "[cleared]" not in conv_text


class _SamplingRecordingModel:
    """Model client that records the exact sampling kwarg passed to stream()."""

    name = "sampling-recorder"
    base_url = "http://127.0.0.1:8080/v1"

    def __init__(self, reply: str = "Compact summary.", *, sampling: Sampling | None = None, window_tokens: int = 32_000) -> None:
        self._reply = reply
        self.sampling = sampling if sampling is not None else Sampling()
        self.calls: list[Sampling | None] = []
        self.window = WindowFact(
            tokens=window_tokens,
            source="setting",
            engine_tokens=None,
            setting_tokens=window_tokens,
        )

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        *,
        output_schema: OutputSchema | None = None,
        sampling: Sampling | None = None,
    ):
        _ = (messages, tools, output_schema)
        self.calls.append(sampling)
        yield ev.TextDelta(text=self._reply)
        yield ev.StreamDone(finish_reason="stop")


def test_compaction_and_sidecar_disable_thinking_unless_explicit_effort_set(tmp_path: Path) -> None:
    async def _run_fork(explicit_effort: str | None) -> list[Sampling | None]:
        model = _SamplingRecordingModel(sampling=Sampling(effort=explicit_effort))
        cfg = CompactionConfig(clear_at=400, summarize_at=800, keep_tool_results=0, keep_recent_turns=1)
        session = Session(path=tmp_path / f"fork_{explicit_effort}.jsonl", persist=False)
        agent = make_agent(workdir=tmp_path, session=session, model=model, compaction=cfg)
        session.replace([
            {"role": "user", "content": "Start " + ("x" * 1200)},
            {"role": "assistant", "content": "Done " + ("y" * 1200)},
            {"role": "user", "content": "Next"},
        ])
        async for _ in compact_context(agent, Tokens(), "Next", force_reason="manual"):
            pass
        return list(model.calls)

    # Cache-Safe Fork (#68) keeps sampling byte-identical with Lead (None override) to protect KV prefix.
    fork_default_calls = asyncio.run(_run_fork(None))
    assert fork_default_calls and all(c is None for c in fork_default_calls)

    fork_explicit_calls = asyncio.run(_run_fork("high"))
    assert fork_explicit_calls and all(c is None for c in fork_explicit_calls)

    async def _run_cold_sync(explicit_effort: str | None) -> list[Sampling | None]:
        lead = _SamplingRecordingModel(sampling=Sampling(effort=explicit_effort))
        compact_model = _SamplingRecordingModel(sampling=Sampling(effort=explicit_effort))
        compact_model.base_url = "http://127.0.0.1:8081/v1"
        pool = ModelPool(
            {
                "lead": ModelNodeConfig(name="lead", base_url="http://127.0.0.1:8080/v1", model="lead-m"),
                "compact": ModelNodeConfig(name="compact", base_url="http://127.0.0.1:8081/v1", model="compact-m"),
            },
            RoleRouting(lead="lead", compact="compact"),
            instances={"lead": lead, "compact": compact_model},  # type: ignore[dict-item]
        )
        cfg = CompactionConfig(clear_at=400, summarize_at=800, keep_tool_results=0, keep_recent_turns=1)
        session = Session(path=tmp_path / f"cold_{explicit_effort}.jsonl", persist=False)
        agent = make_agent(workdir=tmp_path, session=session, model=lead, model_pool=pool, compaction=cfg)
        session.replace([
            {"role": "user", "content": "Start " + ("x" * 1200)},
            {"role": "assistant", "content": "Done " + ("y" * 1200)},
            {"role": "user", "content": "Next"},
        ])
        async for _ in compact_context(agent, Tokens(), "Next", force_reason="manual"):
            pass
        return list(compact_model.calls)

    sync_default_calls = asyncio.run(_run_cold_sync(None))
    assert sync_default_calls and all(c == Sampling(effort="none") for c in sync_default_calls)

    sync_explicit_calls = asyncio.run(_run_cold_sync("high"))
    assert sync_explicit_calls and all(c is None for c in sync_explicit_calls)

    async def _run_sidecar(explicit_effort: str | None) -> list[Sampling | None]:
        model = _SamplingRecordingModel(sampling=Sampling(effort=explicit_effort))
        cfg = CompactionConfig(
            strategy="precompute",
            clear_at=10_000,
            precompute_at=200,
            summarize_at=50_000,
            keep_recent_turns=1,
        )
        session = Session(path=tmp_path / f"sidecar_{explicit_effort}.jsonl", persist=False)
        agent = make_agent(workdir=tmp_path, session=session, model=model, compaction=cfg)
        agent.services.model_pool = None
        session.replace([
            {"role": "user", "content": "Seed " + ("a" * 800)},
            {"role": "assistant", "content": "Reply " + ("b" * 800)},
            {"role": "user", "content": "Follow-up"},
        ])
        async for _ in compact_context(agent, Tokens(), "Follow-up"):
            pass
        assert agent.sidecar is not None and agent.sidecar.task is not None
        await agent.sidecar.task
        return list(model.calls)

    sidecar_default_calls = asyncio.run(_run_sidecar(None))
    assert sidecar_default_calls and all(c == Sampling(effort="none") for c in sidecar_default_calls)

    sidecar_explicit_calls = asyncio.run(_run_sidecar("medium"))
    assert sidecar_explicit_calls and all(c is None for c in sidecar_explicit_calls)


def test_sampling_forwards_through_pool_and_trace_wrappers(tmp_path: Path) -> None:
    async def _run() -> list[Sampling | None]:
        base = _SamplingRecordingModel(sampling=Sampling(temperature=0.2))
        pool = ModelPool.single(base)
        failover_model = pool.failover(pool.for_role("compact"), role="compact")
        trace = Trace(tmp_path / "trace")
        wrapped = adapt_traced_model(TracedAuxModel(failover_model, trace, "compact", "lead"), failover_model)
        assert getattr(wrapped, "sampling", None) == Sampling(temperature=0.2)
        stream = wrapped.stream([{"role": "user", "content": "hi"}], [], sampling=Sampling(effort="none"))
        async for _ in stream:
            pass
        trace.close()
        return list(base.calls)

    calls = asyncio.run(_run())
    assert len(calls) == 1
    assert calls[0] is not None
    assert calls[0].effort == "none"


def test_shrink_for_summary_tightens_messages_before_dropping_early_turns() -> None:
    from penna.context.compact import estimate_tokens, shrink_for_summary

    early_user_fact = "EARLY_USER_FACT: port=9443"
    early_tool_fact = "EARLY_TOOL_BUG: gateway/rate_limit.py:88 client_port"
    late_user_fact = "LATE_USER_FACT: patch auth/tokens.py"
    padding = "line = 'payload_value_0123456789'\n" * 80  # ~2560 chars (< default 3100 char threshold)

    messages: list[dict[str, object]] = [
        {"role": "user", "content": early_user_fact},
        {
            "role": "assistant",
            "content": "Checking rate limit module.",
            "tool_calls": [
                {"id": "tc_0", "type": "function", "function": {"name": "Read", "arguments": '{"file_path":"gateway/rate_limit.py"}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "tc_0", "content": f"{early_tool_fact}\n{padding}"},
    ]
    for idx in range(1, 6):
        cid = f"tc_{idx}"
        messages.extend([
            {"role": "user", "content": f"Turn {idx} check module_{idx}.py"},
            {
                "role": "assistant",
                "content": f"Reading module_{idx}.py",
                "tool_calls": [
                    {"id": cid, "type": "function", "function": {"name": "Read", "arguments": f'{{"file_path":"module_{idx}.py"}}'}},
                ],
            },
            {"role": "tool", "tool_call_id": cid, "content": f"# module_{idx}.py\n{padding}"},
        ])
    messages.append({"role": "user", "content": late_user_fact})

    raw_tokens = estimate_tokens(messages)
    budget = 2000
    assert raw_tokens > budget

    shrunk = shrink_for_summary(messages, max_tokens=budget)
    assert len(shrunk) == len(messages)
    assert estimate_tokens(shrunk) <= budget
    joined = "\n".join(str(m.get("content") or "") for m in shrunk)
    assert early_user_fact in joined
    assert early_tool_fact in joined
    assert late_user_fact in joined

    # When even the tightest shortening pass exceeds a tiny budget, earliest turns still drop cleanly.
    tight = shrink_for_summary(messages, max_tokens=200)
    assert len(tight) < len(messages)
    assert tight[0]["role"] == "user"
    assert "省略" in str(tight[0].get("content") or "")
    for prev, cur in zip(tight, tight[1:]):
        assert not (prev.get("role") == "user" and cur.get("role") == "user")


def test_aux_model_wrappers_forward_sampling_kwarg(tmp_path: Path) -> None:
    target = Sampling(effort="none")
    msgs: list[dict[str, object]] = [{"role": "user", "content": "ping"}]

    async def _drain(stream: AsyncIterator[ev.Event]) -> None:
        async for _ in stream:
            pass

    async def _run() -> dict[str, list[Sampling | None]]:
        results: dict[str, list[Sampling | None]] = {}

        # 1. RoleModel.stream
        role_base = _SamplingRecordingModel(sampling=Sampling(temperature=0.2))
        role_model = RoleModel(role_base, Sampling())
        await _drain(role_model.stream(msgs, [], sampling=target))
        results["RoleModel"] = list(role_base.calls)

        # 2. FailoverModel.stream
        fo_base = _SamplingRecordingModel(sampling=Sampling(temperature=0.2))
        fo_pool = ModelPool.single(fo_base)
        fo_model = FailoverModel(fo_pool, fo_base, role="compact")
        await _drain(fo_model.stream(msgs, [], sampling=target))
        results["FailoverModel"] = list(fo_base.calls)

        # 3. ModelPool.stream_with_fallback
        pool_base = _SamplingRecordingModel(sampling=Sampling(temperature=0.2))
        pool = ModelPool.single(pool_base)
        await _drain(pool.stream_with_fallback(pool_base, msgs, [], role="compact", sampling=target))
        results["ModelPool.stream_with_fallback"] = list(pool_base.calls)

        # 4. TracedAuxModel.stream
        trace = Trace(tmp_path / "trace_wrappers")
        try:
            tr_base = _SamplingRecordingModel(sampling=Sampling(temperature=0.2))
            tr_model = TracedAuxModel(tr_base, trace, "compact", "lead")
            await _drain(tr_model.stream(msgs, [], sampling=target))
            results["TracedAuxModel"] = list(tr_base.calls)

            # 5. _NamedTracedModel.stream
            nt_base = _SamplingRecordingModel(sampling=Sampling(temperature=0.2))
            nt_inner = TracedAuxModel(nt_base, trace, "compact", "lead")
            nt_model = _NamedTracedModel(nt_inner, nt_base)
            await _drain(nt_model.stream(msgs, [], sampling=target))
            results["_NamedTracedModel"] = list(nt_base.calls)
        finally:
            trace.close()

        return results

    observed = asyncio.run(_run())
    assert set(observed) == {
        "RoleModel",
        "FailoverModel",
        "ModelPool.stream_with_fallback",
        "TracedAuxModel",
        "_NamedTracedModel",
    }
    for wrapper_name, calls in observed.items():
        assert calls == [target], f"{wrapper_name} did not forward {target!r}: got {calls!r}"


def test_harbor_yaml_matches_environment_schema_without_raw_headroom_key() -> None:
    args = run_harbor._parse_args(
        [
            "--preset",
            "terminal-bench-2",
            "--resource-headroom",
            "3.0",
            "--base-url",
            "http://127.0.0.1:8080/v1",
            "--model",
            "gpt-4o",
        ]
    )
    cfg = run_harbor.build_run_config(args)
    yaml_text = run_harbor.render_harbor_yaml(cfg)

    in_env = False
    env_keys: list[str] = []
    for raw in yaml_text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_env = stripped == "environment:"
            continue
        if in_env and ":" in stripped:
            env_keys.append(stripped.split(":", 1)[0].strip())

    assert "resource_headroom" not in env_keys
    assert "override_cpus" in env_keys
    assert "override_memory_mb" in env_keys

    if importlib.util.find_spec("harbor") is not None:
        import yaml
        from harbor.models.job.config import JobConfig
        from harbor.models.trial.config import EnvironmentConfig

        parsed = yaml.safe_load(yaml_text)
        assert isinstance(parsed, dict)
        env_raw = parsed.get("environment")
        assert isinstance(env_raw, dict)
        assert "resource_headroom" not in env_raw
        env_cfg = EnvironmentConfig.model_validate(env_raw)
        assert env_cfg.override_cpus == 6
        assert env_cfg.override_memory_mb == 12288
        assert not getattr(env_cfg, "model_extra", None)
        job_cfg = JobConfig.model_validate(parsed)
        assert not getattr(job_cfg, "model_extra", None)


def test_lsp_manager_registers_atexit_cleanup() -> None:
    probe = (
        "import atexit, json; "
        "registered = []; "
        "orig = atexit.register; "
        "atexit.register = lambda fn, *a, **kw: (registered.append(getattr(fn, '__name__', '')), orig(fn, *a, **kw))[1]; "
        "import penna.tools.lsp as lsp; "
        "print(json.dumps({'registered': registered, 'target': lsp.close_all_active_managers_sync.__name__}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=30,
    )
    payload = json.loads(proc.stdout.strip())
    assert payload["target"] in payload["registered"]

