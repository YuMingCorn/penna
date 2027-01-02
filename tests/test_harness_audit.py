"""Behavioral and negative-mutation tests for scripts/harness_audit.py (H1-H11)."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import guard
import harness_audit


def test_harness_audit_passes_all_checks_on_repo() -> None:
    results = harness_audit.run_audit(REPO_ROOT, fast=False)
    assert [r.check_id for r in results] == ["H1", "H2", "H3", "H4", "H5", "H6", "H7", "H8", "H9", "H10", "H11"]
    failed = [(r.check_id, r.detail, r.findings) for r in results if not r.ok]
    assert not failed, f"Harness audit failed on repo: {failed}"


def test_h5_catches_ci_job_cap_overflow_and_unbalanced_e2e_shards(tmp_path: Path) -> None:
    wf = tmp_path / ".github" / "workflows" / "ci.yml"
    wf.parent.mkdir(parents=True)
    wf.write_text(
        "jobs:\n"
        "  gates:\n"
        "    runs-on: ubuntu-latest\n"
        "  e2e:\n"
        "    strategy:\n"
        "      matrix:\n"
        "        os: [ubuntu-latest, windows-latest]\n"
        "        python-version: ['3.11', '3.12', '3.13']\n"
        "        shard: [1, 2, 3, 4]\n",
        encoding="utf-8",
    )
    e2e = tmp_path / "tests" / "e2e"
    e2e.mkdir(parents=True)
    (e2e / "test_huge.py").write_text("x" * 10_000, encoding="utf-8")
    (e2e / "test_tiny1.py").write_text("x" * 100, encoding="utf-8")
    (e2e / "test_tiny2.py").write_text("x" * 100, encoding="utf-8")
    (e2e / "test_tiny3.py").write_text("x" * 100, encoding="utf-8")

    res = harness_audit.check_h5_ci_budget_and_sharding(tmp_path)
    assert not res.ok
    msgs = " ".join(f.message for f in res.findings)
    assert "25 concurrent jobs" in msgs
    assert "imbalance" in msgs


def test_h5_catches_benchmark_subprocess_pytest_missing_plugin_disables(tmp_path: Path) -> None:
    wf = tmp_path / ".github" / "workflows" / "ci.yml"
    wf.parent.mkdir(parents=True)
    wf.write_text("jobs:\n  gates:\n    runs-on: ubuntu-latest\n", encoding="utf-8")
    bench = tmp_path / "benchmarks" / "bad_bench.py"
    bench.parent.mkdir(parents=True)
    bench.write_text(
        "import subprocess, sys\n"
        "def grade():\n"
        "    return subprocess.run([sys.executable, '-m', 'pytest', '-q', 't.py'])\n",
        encoding="utf-8",
    )
    res = harness_audit.check_h5_ci_budget_and_sharding(tmp_path)
    assert not res.ok
    assert any("no:cov" in f.message and "no:xdist" in f.message for f in res.findings)


def test_h6_catches_tight_unguarded_wall_clock_and_scalar_mtime_sort(tmp_path: Path) -> None:
    bad_test = tmp_path / "tests" / "test_flaky_sample.py"
    bad_test.parent.mkdir(parents=True)
    bad_test.write_text(
        "def test_tight_timer():\n"
        "    elapsed_ms = 12.0\n"
        "    assert elapsed_ms < 50.0\n\n"
        "def test_tight_cpu_timer():\n"
        "    cpu_ms = 12.0\n"
        "    assert cpu_ms < 100.0\n\n"
        "def test_mtime_order(items):\n"
        "    ordered = sorted(items, key=lambda h: h.mtime)\n"
        "    assert ordered\n",
        encoding="utf-8",
    )
    res = harness_audit.check_h6_test_determinism(tmp_path)
    assert not res.ok
    msgs = [f.message for f in res.findings]
    assert any("elapsed_ms < 50.0" in m for m in msgs)
    assert any("cpu_ms < 100.0" in m for m in msgs)
    assert any("h.mtime" in m or "x.mtime" in m for m in msgs)


def test_h6_catches_sub_250ms_ci_wall_clock_budget_even_with_ci_env(tmp_path: Path) -> None:
    bad_test = tmp_path / "tests" / "test_ci_wall_clock_flake.py"
    bad_test.parent.mkdir(parents=True)
    bad_test.write_text(
        "import os\n"
        "def test_150ms_ci_wall_clock():\n"
        "    elapsed_ms = 12.0\n"
        "    budget_ms = 150.0 if os.environ.get('CI') else 50.0\n"
        "    assert elapsed_ms < budget_ms\n",
        encoding="utf-8",
    )
    res = harness_audit.check_h6_test_determinism(tmp_path)
    assert not res.ok
    assert any("150ms" in f.message and "PYTEST_XDIST_WORKER" in f.message for f in res.findings)


def test_h6_allows_ci_guarded_timer_and_tuple_mtime_tiebreaker(tmp_path: Path) -> None:
    good_test = tmp_path / "tests" / "test_clean_sample.py"
    good_test.parent.mkdir(parents=True)
    good_test.write_text(
        "import os\n"
        "def test_guarded_cpu_and_xdist_wall_timer():\n"
        "    elapsed_ms = 12.0\n"
        "    cpu_ms = 5.0\n"
        "    cpu_budget_ms = 250.0 if os.environ.get('CI') else 50.0\n"
        "    assert cpu_ms < cpu_budget_ms\n"
        "    if not os.environ.get('PYTEST_XDIST_WORKER'):\n"
        "        assert elapsed_ms < 50.0\n\n"
        "def test_250ms_ci_wall_clock():\n"
        "    elapsed_ms = 12.0\n"
        "    budget_ms = 250.0 if os.environ.get('CI') else 50.0\n"
        "    assert elapsed_ms < budget_ms\n\n"
        "def test_deterministic_sort(items):\n"
        "    ordered = sorted(items, key=lambda h: (h.mtime, h.rel))\n"
        "    assert ordered\n",
        encoding="utf-8",
    )
    res = harness_audit.check_h6_test_determinism(tmp_path)
    assert res.ok, res.findings


def test_h7_catches_workflow_yaml_tag_bash_pytest_missing_ctrl_c_and_get_filehash(tmp_path: Path) -> None:
    wf = tmp_path / ".github" / "workflows" / "ci.yml"
    wf.parent.mkdir(parents=True)
    wf.write_text(
        "jobs:\n"
        "  unit-and-package:\n"
        "    strategy:\n"
        "      matrix:\n"
        "        os: [ubuntu-latest, windows-latest]\n"
        "    steps:\n"
        "      - name: Run tests\n"
        "        if: !(matrix.os == 'ubuntu-latest')\n"
        "        shell: bash\n"
        "        run: uv run pytest tests -q\n",
        encoding="utf-8",
    )
    term_py = tmp_path / "src" / "penna" / "cli" / "term.py"
    term_py.parent.mkdir(parents=True)
    term_py.write_text(
        "def setup_windows_console() -> None:\n"
        "    pass\n",
        encoding="utf-8",
    )
    ps1 = tmp_path / "install.ps1"
    ps1.write_text(
        "$ActualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $ZipPath).Hash\n",
        encoding="utf-8",
    )

    res = harness_audit.check_h7_cross_os_ci_hygiene(tmp_path)
    assert not res.ok
    msgs = " | ".join(f.message for f in res.findings)
    assert "YAML tag" in msgs
    assert "shell: bash" in msgs
    assert "SetConsoleCtrlHandler(None, False)" in msgs
    assert "Get-FileHash" in msgs


def test_h7_passes_clean_cross_os_ci_and_installer(tmp_path: Path) -> None:
    wf = tmp_path / ".github" / "workflows" / "ci.yml"
    wf.parent.mkdir(parents=True)
    wf.write_text(
        "jobs:\n"
        "  unit-and-package:\n"
        "    strategy:\n"
        "      matrix:\n"
        "        os: [ubuntu-latest, windows-latest]\n"
        "    steps:\n"
        "      - name: Run tests\n"
        "        if: matrix.os != 'ubuntu-latest'\n"
        "        run: uv run pytest tests -q\n",
        encoding="utf-8",
    )
    term_py = tmp_path / "src" / "penna" / "cli" / "term.py"
    term_py.parent.mkdir(parents=True)
    term_py.write_text(
        "def setup_windows_console() -> None:\n"
        "    k32.SetConsoleCtrlHandler(None, False)\n",
        encoding="utf-8",
    )
    ps1 = tmp_path / "install.ps1"
    ps1.write_text(
        "$Hasher = [System.Security.Cryptography.SHA256]::Create()\n",
        encoding="utf-8",
    )

    res = harness_audit.check_h7_cross_os_ci_hygiene(tmp_path)
    assert res.ok, res.findings


def test_h7_catches_subprocess_text_missing_encoding_and_allows_utf8(tmp_path: Path) -> None:
    bad_src = tmp_path / "src" / "penna" / "sample_proc.py"
    bad_src.parent.mkdir(parents=True)
    bad_src.write_text(
        "import subprocess\n"
        "def run_cmd():\n"
        "    return subprocess.run(['echo', 'hi'], capture_output=True, text=True)\n",
        encoding="utf-8",
    )
    bad_script = tmp_path / "scripts" / "sample_tool.py"
    bad_script.parent.mkdir(parents=True)
    bad_script.write_text(
        "import subprocess\n"
        "def check():\n"
        "    return subprocess.check_output(['git', 'status'], universal_newlines=True)\n",
        encoding="utf-8",
    )
    bad_test = tmp_path / "tests" / "test_sample_proc.py"
    bad_test.parent.mkdir(parents=True)
    bad_test.write_text(
        "from subprocess import Popen\n"
        "def test_popen():\n"
        "    return Popen(['echo'], text=True)\n",
        encoding="utf-8",
    )

    res_bad = harness_audit.check_h7_cross_os_ci_hygiene(tmp_path)
    assert not res_bad.ok
    locs = {f.location.split(":")[0] for f in res_bad.findings}
    assert "src/penna/sample_proc.py" in locs
    assert "scripts/sample_tool.py" in locs
    assert "tests/test_sample_proc.py" in locs
    assert all("encoding='utf-8'" in f.message for f in res_bad.findings)

    bad_src.write_text(
        "import subprocess\n"
        "def run_cmd():\n"
        "    return subprocess.run(['echo', 'hi'], capture_output=True, text=True, encoding='utf-8', errors='replace')\n",
        encoding="utf-8",
    )
    bad_script.write_text(
        "import subprocess\n"
        "def check():\n"
        "    return subprocess.check_output(['git', 'status'], universal_newlines=True, encoding='utf-8')\n",
        encoding="utf-8",
    )
    bad_test.write_text(
        "from subprocess import Popen\n"
        "def test_popen():\n"
        "    return Popen(['echo'], text=True, encoding='utf-8')\n",
        encoding="utf-8",
    )

    res_ok = harness_audit.check_h7_cross_os_ci_hygiene(tmp_path)
    assert res_ok.ok, res_ok.findings


def test_h6_catches_high_example_subprocess_hypothesis_and_allows_bounded(tmp_path: Path) -> None:
    bad_test = tmp_path / "tests" / "test_props_slow.py"
    bad_test.parent.mkdir(parents=True)
    bad_test.write_text(
        "from hypothesis import given, settings, strategies as st\n"
        "PROPS = settings(max_examples=40)\n"
        "@PROPS\n"
        "@given(x=st.integers())\n"
        "def test_prop_git_slow(x):\n"
        "    CheckpointManager(x)\n",
        encoding="utf-8",
    )
    res_bad = harness_audit.check_h6_test_determinism(tmp_path)
    assert not res_bad.ok
    assert any("max_examples=40" in f.message for f in res_bad.findings)

    bad_test.write_text(
        "from hypothesis import given, settings, strategies as st\n"
        "PROPS = settings(max_examples=40)\n"
        "SUBPROCESS_PROPS = settings(PROPS, max_examples=8)\n"
        "@SUBPROCESS_PROPS\n"
        "@given(x=st.integers())\n"
        "def test_prop_git_fast(x):\n"
        "    CheckpointManager(x)\n",
        encoding="utf-8",
    )
    res_ok = harness_audit.check_h6_test_determinism(tmp_path)
    assert res_ok.ok, res_ok.findings


def test_h6_catches_unisolated_test_mypy_cache_and_allows_cache_dir(tmp_path: Path) -> None:
    bad_test = tmp_path / "tests" / "test_mypy_helper.py"
    bad_test.parent.mkdir(parents=True)
    bad_test.write_text(
        "import subprocess, sys\n"
        "def _run_mypy():\n"
        "    return subprocess.run([sys.executable, '-m', 'mypy', '--strict', 'src/penna/cli'])\n",
        encoding="utf-8",
    )
    res_bad = harness_audit.check_h6_test_determinism(tmp_path)
    assert not res_bad.ok
    assert any("--cache-dir" in f.message for f in res_bad.findings)

    bad_test.write_text(
        "import subprocess, sys\n"
        "def _run_mypy(cache_dir):\n"
        "    return subprocess.run([sys.executable, '-m', 'mypy', '--cache-dir', str(cache_dir), 'src/penna/cli'])\n",
        encoding="utf-8",
    )
    res_ok = harness_audit.check_h6_test_determinism(tmp_path)
    assert res_ok.ok, res_ok.findings


def test_h6_catches_float_subtraction_ttl_and_allows_deadline_addition(tmp_path: Path) -> None:
    src_file = tmp_path / "src" / "penna" / "runtime" / "ttl_demo.py"
    src_file.parent.mkdir(parents=True)
    src_file.write_text(
        "DONE_VISIBLE_S = 5.0\n"
        "def expired(now: float, fin: float) -> bool:\n"
        "    return now - fin >= DONE_VISIBLE_S\n",
        encoding="utf-8",
    )
    res_bad = harness_audit.check_h6_test_determinism(tmp_path)
    assert not res_bad.ok
    assert any("DONE_VISIBLE_S" in f.message for f in res_bad.findings)

    src_file.write_text(
        "DONE_VISIBLE_S = 5.0\n"
        "def expired(now: float, fin: float) -> bool:\n"
        "    return now >= fin + DONE_VISIBLE_S\n",
        encoding="utf-8",
    )
    res_ok = harness_audit.check_h6_test_determinism(tmp_path)
    assert res_ok.ok, res_ok.findings


def test_h7_catches_checkpoint_git_missing_longpaths(tmp_path: Path) -> None:
    cp_py = tmp_path / "src" / "penna" / "permission" / "checkpoint.py"
    cp_py.parent.mkdir(parents=True)
    cp_py.write_text(
        "import subprocess\n"
        "class CheckpointManager:\n"
        "    def _git(self, *args):\n"
        "        return subprocess.run([self.git_cmd, *args])\n",
        encoding="utf-8",
    )
    res_bad = harness_audit.check_h7_cross_os_ci_hygiene(tmp_path)
    assert not res_bad.ok
    assert any("core.longpaths=true" in f.message for f in res_bad.findings)

    cp_py.write_text(
        "import subprocess\n"
        "class CheckpointManager:\n"
        "    def _git(self, *args):\n"
        "        return subprocess.run([self.git_cmd, '-c', 'core.longpaths=true', *args])\n",
        encoding="utf-8",
    )
    res_ok = harness_audit.check_h7_cross_os_ci_hygiene(tmp_path)
    assert res_ok.ok, res_ok.findings


def test_h8_catches_eager_tools_barrel_import_and_allows_lazy(tmp_path: Path) -> None:
    tools_init = tmp_path / "src" / "penna" / "tools" / "__init__.py"
    tools_init.parent.mkdir(parents=True)
    tools_init.write_text(
        "from penna.tools.base import ToolRegistry\n"
        "from penna.tools.notebook import notebook_tools\n",
        encoding="utf-8",
    )
    res_bad = harness_audit.check_h8_lazy_barrel_isolation(tmp_path)
    assert not res_bad.ok
    assert any("penna.tools.notebook" in f.message for f in res_bad.findings)

    tools_init.write_text(
        "from typing import TYPE_CHECKING\n"
        "from penna.tools.base import ToolRegistry\n"
        "if TYPE_CHECKING:\n"
        "    from penna.tools.web_search import SearchConfig\n"
        "def default_tools():\n"
        "    from penna.tools import notebook\n"
        "    return notebook\n",
        encoding="utf-8",
    )
    res_ok = harness_audit.check_h8_lazy_barrel_isolation(tmp_path)
    assert res_ok.ok, res_ok.findings


def test_h7_catches_posix_kill_zero_loop_without_reap_mutation(tmp_path: Path) -> None:
    lsp_src = (REPO_ROOT / "src" / "penna" / "tools" / "lsp.py").read_text(encoding="utf-8")
    mutated = lsp_src.replace(
        "if proc.returncode is not None or _reap_pid_nonblocking(proc.pid):",
        "if proc.returncode is not None:",
    ).replace(
        "if _reap_pid_nonblocking(proc.pid):",
        "if False:",
    )
    assert mutated != lsp_src
    target = tmp_path / "src" / "penna" / "tools" / "lsp.py"
    target.parent.mkdir(parents=True)
    target.write_text(mutated, encoding="utf-8")

    findings = harness_audit._check_posix_child_reap_on_kill_zero(tmp_path)
    assert findings
    assert any(f.check_id == "H7" and f.severity == "error" and "terminate_sync" in f.message for f in findings)
    assert any("src/penna/tools/lsp.py:" in f.location for f in findings)

    # Unmutated copy passes cleanly.
    target.write_text(lsp_src, encoding="utf-8")
    assert harness_audit._check_posix_child_reap_on_kill_zero(tmp_path) == []


def test_h7_catches_posix_pty_missing_ctty_wrapper_mutation(tmp_path: Path) -> None:
    driver_src = (REPO_ROOT / "tests" / "terminal" / "driver.py").read_text(encoding="utf-8")
    assert "_posix_ctty_argv(argv)" in driver_src
    mutated = driver_src.replace("_posix_ctty_argv(argv)", "list(argv)", 1)
    assert mutated != driver_src
    target = tmp_path / "tests" / "terminal" / "driver.py"
    target.parent.mkdir(parents=True)
    target.write_text(mutated, encoding="utf-8")

    findings = harness_audit._check_posix_pty_ctty(tmp_path)
    assert findings
    assert any(f.check_id == "H7" and f.severity == "error" and "TIOCSCTTY" in f.message for f in findings)
    assert any("tests/terminal/driver.py:" in f.location for f in findings)

    # Unmutated copy passes cleanly.
    target.write_text(driver_src, encoding="utf-8")
    assert harness_audit._check_posix_pty_ctty(tmp_path) == []


def test_expected_ci_check_names_and_orphaned_detection() -> None:
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    names = harness_audit.expected_ci_check_names(ci_text)
    assert len(names) == 20
    for required in (
        "gates",
        "web",
        "unit-py312",
        "macos-smoke",
        "e2e (ubuntu-latest, 3.11, 1)",
        "e2e (ubuntu-latest, 3.11, 2)",
        "e2e (ubuntu-latest, 3.11, 3)",
        "unit-and-package (windows-latest, 3.13)",
    ):
        assert required in names

    orphaned = harness_audit.find_orphaned_required_checks(
        ci_text,
        ["gates", "e2e (ubuntu-latest, 3.11, 4)"],
    )
    assert orphaned == ["e2e (ubuntu-latest, 3.11, 4)"]

    # Matrix include/exclude entries must not corrupt Cartesian product names.
    with_include = (
        "jobs:\n"
        "  test:\n"
        "    strategy:\n"
        "      matrix:\n"
        "        os: [ubuntu-latest]\n"
        "        py: ['3.11', '3.13']\n"
        "        include:\n"
        "          - os: macos-latest\n"
        "            py: '3.13'\n"
    )
    assert harness_audit.expected_ci_check_names(with_include) == {
        "test (ubuntu-latest, 3.11)",
        "test (ubuntu-latest, 3.13)",
    }


def test_guard_packed_lines_flags_code_and_ignores_strings_and_comments() -> None:
    def _scan_source(src: str) -> list[guard.Violation]:
        mod = guard.ParsedModule(
            path=Path("src/penna/synthetic.py"),
            rel_posix="synthetic.py",
            mod_name="penna.synthetic",
            subpkg="<root>",
            pkg_parts=("penna",),
            source=src,
            tree=ast.parse(src),
        )
        metrics = guard.ScanMetrics()
        guard._scan_packed_lines(mod, metrics)
        return metrics.hard_violations

    wide_code = "__all__ = [" + ", ".join(f"'sym_{i:02d}'" for i in range(30)) + "]\n"
    assert len(wide_code.rstrip("\n")) > 200
    bad = _scan_source(wide_code)
    assert len(bad) == 1
    assert bad[0].rule_id == "quality.packed_lines"
    assert bad[0].location == "src/penna/synthetic.py:1"

    wide_str = 'MSG = "' + ("x" * 240) + '"\n'
    wide_comment = "# " + ("c" * 240) + "\n"
    wide_multiline_str = 'DOC = """\n' + ("d" * 240) + '\n"""\n'
    assert _scan_source(wide_str) == []
    assert _scan_source(wide_comment) == []
    assert _scan_source(wide_multiline_str) == []


def test_h11_enforces_fork_only_guard_in_llm_summarizer(tmp_path: Path) -> None:
    gate = tmp_path / "benchmarks" / "manifests" / "harness_gate_v1.json"
    gate.parent.mkdir(parents=True)
    gate.write_text(
        '{"thresholds": {"min_steady_state_kv_hit_pct": 90.0, '
        '"min_steady_state_prefix_retention_pct": 95.0, "max_unexpected_cache_busts": 0}}',
        encoding="utf-8",
    )
    compact_src = (REPO_ROOT / "src" / "penna" / "runtime" / "core" / "compaction.py").read_text(encoding="utf-8")
    target = tmp_path / "src" / "penna" / "runtime" / "core" / "compaction.py"
    target.parent.mkdir(parents=True)
    target.write_text(compact_src, encoding="utf-8")
    pool_src = (REPO_ROOT / "src" / "penna" / "model" / "pool.py").read_text(encoding="utf-8")
    pool_target = tmp_path / "src" / "penna" / "model" / "pool.py"
    pool_target.parent.mkdir(parents=True)
    pool_target.write_text(pool_src, encoding="utf-8")

    res_ok = harness_audit.check_h11_kv_and_single_slot_invariants(tmp_path)
    assert res_ok.ok, res_ok.findings

    mutated = compact_src.replace("fork_only", "unbounded_cold_ok")
    assert mutated != compact_src
    target.write_text(mutated, encoding="utf-8")
    res_bad = harness_audit.check_h11_kv_and_single_slot_invariants(tmp_path)
    assert not res_bad.ok
    assert any("fork_only=True" in f.message for f in res_bad.findings)


def _setup_h11_fixture(tmp_path: Path) -> tuple[Path, str]:
    gate = tmp_path / "benchmarks" / "manifests" / "harness_gate_v1.json"
    gate.parent.mkdir(parents=True)
    gate.write_text(
        '{"thresholds": {"min_steady_state_kv_hit_pct": 90.0, '
        '"min_steady_state_prefix_retention_pct": 95.0, "max_unexpected_cache_busts": 0}}',
        encoding="utf-8",
    )
    compact_src = (REPO_ROOT / "src" / "penna" / "runtime" / "core" / "compaction.py").read_text(encoding="utf-8")
    compact_target = tmp_path / "src" / "penna" / "runtime" / "core" / "compaction.py"
    compact_target.parent.mkdir(parents=True)
    compact_target.write_text(compact_src, encoding="utf-8")
    pool_src = (REPO_ROOT / "src" / "penna" / "model" / "pool.py").read_text(encoding="utf-8")
    pool_target = tmp_path / "src" / "penna" / "model" / "pool.py"
    pool_target.parent.mkdir(parents=True)
    pool_target.write_text(pool_src, encoding="utf-8")
    return pool_target, pool_src


def test_h11_enforces_sleep_releasing_lease_clear_p0_hot_false(tmp_path: Path) -> None:
    pool_target, pool_src = _setup_h11_fixture(tmp_path)
    assert harness_audit.check_h11_kv_and_single_slot_invariants(tmp_path).ok

    mutated = pool_src.replace("clear_p0_hot=False", "clear_p0_hot=True", 1)
    assert mutated != pool_src
    pool_target.write_text(mutated, encoding="utf-8")
    res_bad = harness_audit.check_h11_kv_and_single_slot_invariants(tmp_path)
    assert not res_bad.ok
    assert any("clear_p0_hot=False" in f.message for f in res_bad.findings)

    mutated_omitted = pool_src.replace(", clear_p0_hot=False", "", 1)
    assert mutated_omitted != pool_src
    pool_target.write_text(mutated_omitted, encoding="utf-8")
    res_omitted = harness_audit.check_h11_kv_and_single_slot_invariants(tmp_path)
    assert not res_omitted.ok
    assert any("clear_p0_hot=False" in f.message for f in res_omitted.findings)


def test_h11_enforces_stream_aiter_in_try_and_aclosing_in_stream_chain(tmp_path: Path) -> None:
    pool_target, pool_src = _setup_h11_fixture(tmp_path)
    assert harness_audit.check_h11_kv_and_single_slot_invariants(tmp_path).ok

    mutated_aiter = pool_src.replace(
        "    zero_budget, completed = suppress_connect_budget, False\n"
        "    try:\n"
        "        ait = stream.__aiter__()\n",
        "    ait, zero_budget, completed = stream.__aiter__(), suppress_connect_budget, False\n"
        "    try:\n",
        1,
    )
    assert mutated_aiter != pool_src
    pool_target.write_text(mutated_aiter, encoding="utf-8")
    res_aiter = harness_audit.check_h11_kv_and_single_slot_invariants(tmp_path)
    assert not res_aiter.ok
    assert any("__aiter__()" in f.message and "try block" in f.message for f in res_aiter.findings)

    mutated_aclosing = pool_src.replace(
        "                async with aclosing(attempt):\n"
        "                    async for event in attempt:\n"
        "                        emitted = True\n"
        "                        yield event\n",
        "                async for event in attempt:\n"
        "                    emitted = True\n"
        "                    yield event\n",
        1,
    )
    assert mutated_aclosing != pool_src
    pool_target.write_text(mutated_aclosing, encoding="utf-8")
    res_aclosing = harness_audit.check_h11_kv_and_single_slot_invariants(tmp_path)
    assert not res_aclosing.ok
    assert any("aclosing" in f.message for f in res_aclosing.findings)


def test_h1_catches_deferred_wal_first_write(monkeypatch: pytest.MonkeyPatch) -> None:
    from penna.context.session import Session

    def _defer_append(self: Session, record: dict[str, object]) -> None:
        del self, record

    monkeypatch.setattr(Session, "append", _defer_append)
    res = harness_audit.check_h1_wal_first_write()
    assert res.ok is False
    assert any(f.check_id == "H1" for f in res.findings)


def test_h2_catches_skipped_trace_seq_reconciliation(monkeypatch: pytest.MonkeyPatch) -> None:
    from penna.trace.recorder import Trace

    def _skip_drain(self: Trace, batch: list[object]) -> None:
        del self, batch

    monkeypatch.setattr(Trace, "_drain_batch", _skip_drain)
    res = harness_audit.check_h2_trace_seq_reconciliation()
    assert res.ok is False
    assert any(f.check_id == "H2" for f in res.findings)


def test_h3_catches_spurious_redraw_on_non_live_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    from penna.cli.screen.fullscreen import FullScreen

    def _noisy_refresh(self: FullScreen, *, force: bool = False) -> None:
        del force
        self._request_frame()

    monkeypatch.setattr(FullScreen, "_refresh_status", _noisy_refresh)
    res = harness_audit.check_h3_tui_redraw_quiescence(fast=True)
    assert res.ok is False
    assert any(f.check_id == "H3" for f in res.findings)


def test_h4_catches_unpopulated_activity_detail_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    from penna.cli.panels.activity import ActivityPanel

    def _no_cache_render(self: ActivityPanel, width: int, height: int) -> list[tuple[str, str]]:
        del width, height
        self._detail_wrap_cache = None
        return []

    monkeypatch.setattr(ActivityPanel, "render", _no_cache_render)
    res = harness_audit.check_h4_render_cache_decoupling()
    assert res.ok is False
    assert any(f.check_id == "H4" for f in res.findings)


def test_h6_catches_tight_asyncio_timeout_and_wait_for_direct_and_nested(tmp_path: Path) -> None:
    bad_test = tmp_path / "tests" / "test_tight_timeouts.py"
    bad_test.parent.mkdir(parents=True)
    bad_test.write_text(
        "import asyncio\n"
        "async def test_direct_timeout():\n"
        "    async with asyncio.timeout(0.04):\n"
        "        await asyncio.sleep(0)\n"
        "    await asyncio.wait_for(asyncio.sleep(0), timeout=0.05)\n\n"
        "def test_nested_timeout():\n"
        "    async def _run():\n"
        "        async with asyncio.timeout(0.04):\n"
        "            await asyncio.sleep(0)\n"
        "        await asyncio.wait_for(asyncio.sleep(0), timeout=0.05)\n"
        "    asyncio.run(_run())\n",
        encoding="utf-8",
    )
    res = harness_audit.check_h6_test_determinism(tmp_path)
    assert res.ok is False
    h6_locs = {f.location for f in res.findings if f.check_id == "H6"}
    assert "tests/test_tight_timeouts.py:3" in h6_locs
    assert "tests/test_tight_timeouts.py:5" in h6_locs
    assert "tests/test_tight_timeouts.py:9" in h6_locs
    assert "tests/test_tight_timeouts.py:11" in h6_locs


def test_h6_allows_expected_or_xdist_guarded_asyncio_timeouts(tmp_path: Path) -> None:
    good_test = tmp_path / "tests" / "test_guarded_timeouts.py"
    good_test.parent.mkdir(parents=True)
    good_test.write_text(
        "import asyncio\n"
        "import os\n"
        "import pytest\n"
        "async def test_expected_and_guarded(obj):\n"
        "    with pytest.raises(asyncio.TimeoutError):\n"
        "        await asyncio.wait_for(asyncio.sleep(0), timeout=0.05)\n"
        "    with pytest.raises((TimeoutError, ValueError)):\n"
        "        async with asyncio.timeout(0.04):\n"
        "            await asyncio.sleep(0)\n"
        "    try:\n"
        "        await asyncio.wait_for(asyncio.sleep(0), timeout=0.05)\n"
        "    except TimeoutError:\n"
        "        pass\n"
        "    if not os.environ.get('PYTEST_XDIST_WORKER'):\n"
        "        async with asyncio.timeout(0.04):\n"
        "            await asyncio.sleep(0)\n"
        "    obj.timeout(0.01)\n",
        encoding="utf-8",
    )
    res = harness_audit.check_h6_test_determinism(tmp_path)
    assert res.ok is True, res.findings
