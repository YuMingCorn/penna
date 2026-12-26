"""Behavioral and negative-mutation tests for scripts/harness_audit.py (H1-H7)."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import harness_audit


def test_harness_audit_passes_all_checks_on_repo() -> None:
    results = harness_audit.run_audit(REPO_ROOT, fast=False)
    assert [r.check_id for r in results] == ["H1", "H2", "H3", "H4", "H5", "H6", "H7"]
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


def test_h6_allows_ci_guarded_timer_and_tuple_mtime_tiebreaker(tmp_path: Path) -> None:
    good_test = tmp_path / "tests" / "test_clean_sample.py"
    good_test.parent.mkdir(parents=True)
    good_test.write_text(
        "import os\n"
        "def test_guarded_timer():\n"
        "    elapsed_ms = 12.0\n"
        "    budget = 150.0 if os.environ.get('CI') else 50.0\n"
        "    assert elapsed_ms < budget\n\n"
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
