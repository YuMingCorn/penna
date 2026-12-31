"""Behavioral tests for the AI-Native guardrails, CODEMAP generator, startup probe, and verify runner.

Tests construct real temporary repositories and run the real engines without mocking the code under test.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import codemap
import guard
import startup_probe
import verify


def _scaffold_min_repo(tmp_path: Path) -> Path:
    """Create a minimal valid 11-subpackage penna layout under tmp_path."""
    pkg = tmp_path / "src" / "penna"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        '__version__ = "0.0.1"\n'
        '__all__ = ["ok_fn", "__version__"]\n'
        '_LAZY = {"ok_fn": "config.defaults"}\n',
        encoding="utf-8",
    )
    (pkg / "__main__.py").write_text("from penna.cli import main\n", encoding="utf-8")
    for sp in guard.ALL_SUBPKGS:
        sp_dir = pkg / sp
        sp_dir.mkdir(parents=True, exist_ok=True)
        (sp_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "config" / "defaults.py").write_text(
        '"""Defaults module."""\n\n'
        "def ok_fn(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    (pkg / "cli" / "__init__.py").write_text(
        "def main() -> int:\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "e2e").mkdir(parents=True)
    (tmp_path / "tests" / "terminal").mkdir(parents=True)
    return tmp_path


def test_guard_passes_on_clean_minimal_repo(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    assert report.ok, report.violations
    assert report.files_scanned >= 13


def test_guard_catches_illegal_cross_layer_dependency(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    # config has empty allowlist; importing utils violates boundary.subpackage_allowlist
    (repo / "src" / "penna" / "config" / "bad.py").write_text(
        "from penna.utils import helper\n",
        encoding="utf-8",
    )
    (repo / "src" / "penna" / "utils" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    rule_ids = {v.rule_id for v in report.violations}
    assert "boundary.subpackage_allowlist" in rule_ids


def test_guard_catches_deferred_module_runtime_cycle_and_allows_type_checking(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    mod_a = repo / "src" / "penna" / "utils" / "cycle_a.py"
    mod_b = repo / "src" / "penna" / "utils" / "cycle_b.py"
    mod_a.write_text('"""Cycle A."""\n\nfrom penna.utils import cycle_b\n\nVAL = 1\n', encoding="utf-8")
    mod_b.write_text(
        '"""Cycle B."""\n\ndef deferred() -> int:\n    from penna.utils import cycle_a\n    return cycle_a.VAL\n',
        encoding="utf-8",
    )
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    cycles = [v for v in report.violations if v.rule_id == "boundary.module_cycle"]
    assert cycles
    assert "penna.utils.cycle_a" in cycles[0].message
    assert "penna.utils.cycle_b" in cycles[0].message

    # Deferred import inside match/case is also caught by S8
    mod_b.write_text(
        '"""Cycle B."""\n\n'
        "def via_match(x: int) -> int:\n"
        "    match x:\n"
        "        case 1:\n"
        "            from penna.utils import cycle_a\n"
        "            return cycle_a.VAL\n"
        "        case _:\n"
        "            return 0\n",
        encoding="utf-8",
    )
    report_match = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    assert any(v.rule_id == "boundary.module_cycle" for v in report_match.violations)

    # Deferred import inside except* (TryStar) is also caught by S8
    mod_b.write_text(
        '"""Cycle B."""\n\n'
        "def via_trystar() -> int:\n"
        "    try:\n"
        "        return 0\n"
        "    except* ValueError:\n"
        "        from penna.utils import cycle_a\n"
        "        return cycle_a.VAL\n",
        encoding="utf-8",
    )
    report_star = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    assert any(v.rule_id == "boundary.module_cycle" for v in report_star.violations)

    # TYPE_CHECKING-only back-edge clears S8 cycle violation
    mod_b.write_text(
        '"""Cycle B."""\n\n'
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from penna.utils import cycle_a\n\n"
        "def clean() -> int:\n"
        "    return 1\n",
        encoding="utf-8",
    )
    report_clean = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    assert not any(v.rule_id == "boundary.module_cycle" for v in report_clean.violations)


def test_guard_catches_broken_lazy_target_statically(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    (repo / "src" / "penna" / "__init__.py").write_text(
        '__version__ = "0.0.1"\n'
        '_LAZY = {"ghost": "runtime.deleted_mod"}\n',
        encoding="utf-8",
    )
    report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    broken = [v for v in report.violations if v.rule_id == "magic.lazy_target_broken"]
    assert broken
    assert "penna.runtime.deleted_mod" in broken[0].message


def test_guard_validates_lazy_barrel_exports_and_rejects_broken_targets(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    model_dir = repo / "src" / "penna" / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "real.py").write_text('"""Real model helper."""\n\nX = 1\n', encoding="utf-8")
    init_py = model_dir / "__init__.py"
    init_py.write_text(
        '"""Lazy barrel."""\n'
        "import importlib\n"
        '_LAZY_IMPORTS = {"X": ("penna.model.real", "X")}\n'
        '__all__ = ["X"]\n'
        "def __getattr__(name: str) -> object:\n"
        "    mod_name, attr = _LAZY_IMPORTS[name]\n"
        "    return getattr(importlib.import_module(mod_name), attr)\n",
        encoding="utf-8",
    )
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    assert guard.evaluate_guard(repo, baseline, with_mypy_cli=False).ok

    init_py.write_text(
        '"""Lazy barrel."""\n'
        "import importlib\n"
        '_LAZY_IMPORTS = {"X": ("penna.model.missing", "X")}\n'
        '__all__ = ["X", "Y"]\n'
        "def __getattr__(name: str) -> object:\n"
        "    mod_name, attr = _LAZY_IMPORTS[name]\n"
        "    return getattr(importlib.import_module(mod_name), attr)\n",
        encoding="utf-8",
    )
    report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    broken = [v.message for v in report.violations if v.rule_id == "magic.lazy_target_broken"]
    assert any("penna.model.missing" in m for m in broken)
    assert any("'Y'" in m and "_LAZY_IMPORTS" in m for m in broken)


def test_guard_catches_quality_and_security_redlines_on_new_file(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    (repo / "src" / "penna" / "utils" / "bad_code.py").write_text(
        "from typing import Any, cast\n"
        "def f(items: list[int] = []) -> Any:\n"
        "    assert items is not None\n"
        "    try:\n"
        "        eval('1+1')\n"
        "    except Exception:\n"
        "        pass\n"
        "    return cast(int, items)\n",
        encoding="utf-8",
    )
    report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    rule_ids = {v.rule_id for v in report.violations}
    assert "quality.bare_any" in rule_ids
    assert "quality.mutable_default" in rule_ids
    assert "security.dangerous_calls" in rule_ids
    assert "ratchet.any_usage" in rule_ids
    assert "ratchet.cast_usage" in rule_ids
    assert "ratchet.silent_except_pass" in rule_ids
    assert "ratchet.assert_in_src" in rule_ids


def test_guard_blocks_bare_any_annotations_and_allows_container_generics(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    (repo / "src" / "penna" / "utils" / "generics_ok.py").write_text(
        '"""Allowed container generics and star-arg forwarding."""\n'
        "from typing import Any\n"
        "def forward(*args: Any, **kwargs: Any) -> dict[str, Any]:\n"
        "    items: list[Any] = list(args)\n"
        "    return {'items': items, **kwargs}\n",
        encoding="utf-8",
    )
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    assert guard.evaluate_guard(repo, baseline, with_mypy_cli=False).ok

    (repo / "src" / "penna" / "utils" / "bare_any_bad.py").write_text(
        '"""Bare Any cases that must fail hard."""\n'
        "from typing import Any, Optional\n"
        "class Holder:\n"
        "    field_val: Any = None\n"
        "    opt_val: Any | None = None\n"
        "def _helper(x: Any) -> int:\n"
        "    return 0\n"
        "def ret_any(flag: bool) -> Any:\n"
        "    return flag\n"
        "def union_any(x: Any | None) -> Optional[Any]:\n"
        "    return x\n"
        "def forward_ref(x: 'Any') -> None:\n"
        "    return None\n",
        encoding="utf-8",
    )
    report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    bare_msgs = [v.message for v in report.violations if v.rule_id == "quality.bare_any"]
    assert any("field_val" in m for m in bare_msgs)
    assert any("opt_val" in m for m in bare_msgs)
    assert any("parameter 'x' of '_helper'" in m for m in bare_msgs)
    assert any("return type of 'ret_any'" in m for m in bare_msgs)
    assert any("parameter 'x' of 'union_any'" in m for m in bare_msgs)
    assert any("return type of 'union_any'" in m for m in bare_msgs)
    assert any("parameter 'x' of 'forward_ref'" in m for m in bare_msgs)


def test_guard_ratchet_allows_frozen_debt_blocks_growth_and_tightens(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    target = repo / "src" / "penna" / "utils" / "legacy.py"
    target.write_text(
        "from typing import Any\n"
        "def a(x: dict[str, Any]) -> dict[str, Any]:\n"
        "    return x\n",
        encoding="utf-8",
    )
    baseline_path = repo / "scripts" / "arch_baseline.json"
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    guard.save_baseline(baseline_path, baseline)

    # Frozen legacy debt passes initially
    assert guard.evaluate_guard(repo, guard.load_baseline(baseline_path)).ok

    # Adding one more Any fails hard
    target.write_text(
        "from typing import Any\n"
        "def a(x: dict[str, Any], y: list[Any]) -> dict[str, Any]:\n"
        "    return x\n",
        encoding="utf-8",
    )
    regressed = guard.evaluate_guard(repo, guard.load_baseline(baseline_path))
    assert any(v.rule_id == "ratchet.any_usage" for v in regressed.violations)

    # Removing debt allows --tighten to shrink ceiling to 0 (key removed)
    target.write_text("def a(x: int) -> int:\n    return x\n", encoding="utf-8")
    changes = guard.tighten_baseline(repo, baseline_path, with_mypy_cli=False)
    assert any("any_usage[utils/legacy.py]" in c for c in changes)
    tightened = guard.load_baseline(baseline_path)
    assert "utils/legacy.py" not in tightened.buckets["any_usage"]


def test_guard_catches_tautological_assert_and_terminal_mock(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    (repo / "tests" / "terminal" / "test_bad.py").write_text(
        "from unittest.mock import MagicMock\n"
        "def test_fake() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    rule_ids = {v.rule_id for v in report.violations}
    assert "tests.terminal_no_mocks" in rule_ids
    assert "tests.tautological_assert" in rule_ids


def _codemap_spec(
    *,
    paths: tuple[str, ...] = ("config/defaults.py",),
    terms: tuple[str, ...] = ("Widget",),
    entry_symbol: str = "main",
) -> codemap.CodemapSpec:
    return codemap.CodemapSpec(
        capabilities=(codemap.Capability("Config", "Defaults", paths, terms),),
        entrypoints=(codemap.Entrypoint("cli/__init__.py", entry_symbol, "`main()`", "CLI entry"),),
        lazy_tables=(),
    )


def _codemap_repo(tmp_path: Path) -> Path:
    repo = _scaffold_min_repo(tmp_path)
    (repo / "GLOSSARY.md").write_text("# Test\n\n**Widget**:\nA thing.\n", encoding="utf-8")
    return repo


def test_codemap_writes_two_tiers_and_detects_staleness(tmp_path: Path) -> None:
    repo = _codemap_repo(tmp_path)
    result = codemap.build_codemap(repo, spec=_codemap_spec())
    assert result.problems == ()
    main_text = result.files[codemap.MAP_REL]
    detail_rel = codemap.DETAIL_DIR_REL / "config.md"
    assert "`config/defaults.py` (4L): Defaults module." in main_text
    assert "| Widget |" in main_text
    assert "| `cli/__init__.py:1` | `main()` | CLI entry |" in main_text
    assert "ok_fn(x: int) -> int" not in main_text
    assert "ok_fn(x: int) -> int" in result.files[detail_rel]

    codemap.write_outputs(repo, result)
    assert codemap.stale_outputs(repo, codemap.build_codemap(repo, spec=_codemap_spec())) == []

    (repo / "src" / "penna" / "config" / "defaults.py").write_text(
        '"""Defaults module."""\n\ndef ok_fn(x: int) -> int:\n    return x + 1\n\ndef extra_api() -> str:\n    return "ok"\n',
        encoding="utf-8",
    )
    issues = codemap.stale_outputs(repo, codemap.build_codemap(repo, spec=_codemap_spec()))
    assert f"STALE {detail_rel.as_posix()}" in issues


def test_codemap_entrypoint_line_follows_ast_and_missing_symbol_fails(tmp_path: Path) -> None:
    repo = _codemap_repo(tmp_path)
    (repo / "src" / "penna" / "cli" / "__init__.py").write_text(
        '"""CLI."""\n\n\ndef main() -> int:\n    return 0\n', encoding="utf-8"
    )
    moved = codemap.build_codemap(repo, spec=_codemap_spec())
    assert "| `cli/__init__.py:4` | `main()` | CLI entry |" in moved.files[codemap.MAP_REL]

    broken = codemap.build_codemap(repo, spec=_codemap_spec(entry_symbol="gone"))
    assert broken.problems == ("entrypoint symbol not found: src/penna/cli/__init__.py::gone",)


def test_codemap_rejects_missing_capability_path_and_unknown_glossary_term(tmp_path: Path) -> None:
    repo = _codemap_repo(tmp_path)
    result = codemap.build_codemap(
        repo, spec=_codemap_spec(paths=("config/defaults.py", "config/ghost.py"), terms=("Widget", "Gadget"))
    )
    assert result.problems == (
        "capability 'Config' lists missing path: src/penna/config/ghost.py",
        "capability 'Config' cites unknown glossary term 'Gadget'",
    )


def test_codemap_warns_on_unassigned_module_without_failing(tmp_path: Path) -> None:
    repo = _codemap_repo(tmp_path)
    (repo / "src" / "penna" / "utils" / "loose.py").write_text('"""Loose helper."""\n', encoding="utf-8")
    result = codemap.build_codemap(repo, spec=_codemap_spec())
    assert result.problems == ()
    assert any("utils/loose.py" in w for w in result.warnings)


def test_codemap_orphan_detail_file_fails_check_and_is_removed_on_write(tmp_path: Path) -> None:
    repo = _codemap_repo(tmp_path)
    result = codemap.build_codemap(repo, spec=_codemap_spec())
    codemap.write_outputs(repo, result)
    orphan = repo / codemap.DETAIL_DIR_REL / "removed_subpkg.md"
    orphan.write_text("old\n", encoding="utf-8")
    assert codemap.stale_outputs(repo, result) == ["ORPHAN docs/codemap/removed_subpkg.md"]
    codemap.write_outputs(repo, result)
    assert not orphan.exists()


def test_codemap_marks_capped_methods_and_maps_importers_and_tests(tmp_path: Path) -> None:
    repo = _codemap_repo(tmp_path)
    methods = "".join(f"    def m{i}(self) -> None:\n        return None\n" for i in range(8))
    (repo / "src" / "penna" / "utils" / "wide.py").write_text(
        '"""Wide class."""\n\nfrom penna.config.defaults import ok_fn\n\n\nclass Wide:\n' + methods,
        encoding="utf-8",
    )
    (repo / "tests" / "test_defaults_user.py").write_text(
        "from penna.config.defaults import ok_fn\n", encoding="utf-8"
    )
    result = codemap.build_codemap(repo, spec=_codemap_spec())
    utils_detail = result.files[codemap.DETAIL_DIR_REL / "utils.md"]
    config_detail = result.files[codemap.DETAIL_DIR_REL / "config.md"]
    assert "`m5` (+2 more)" in utils_detail
    assert "`m6`" not in utils_detail
    assert "- Imported by: `utils/wide.py`" in config_detail
    assert "- Tested by: `tests/test_defaults_user.py`" in config_detail


def test_guard_ratchets_missing_module_docstrings(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    baseline_path = repo / "scripts" / "arch_baseline.json"
    guard.save_baseline(baseline_path, guard.build_baseline_from_repo(repo, with_mypy_cli=False))
    assert "cli/__init__.py" in guard.load_baseline(baseline_path).buckets["missing_module_docstrings"]

    (repo / "src" / "penna" / "utils" / "new_mod.py").write_text("X = 1\n", encoding="utf-8")
    report = guard.evaluate_guard(repo, guard.load_baseline(baseline_path))
    assert any(
        v.rule_id == "ratchet.missing_module_docstrings" and "utils/new_mod.py" in v.message
        for v in report.violations
    )

    (repo / "src" / "penna" / "utils" / "new_mod.py").write_text('"""New module."""\nX = 1\n', encoding="utf-8")
    (repo / "src" / "penna" / "cli" / "__init__.py").write_text(
        '"""CLI."""\n\ndef main() -> int:\n    return 0\n', encoding="utf-8"
    )
    assert guard.evaluate_guard(repo, guard.load_baseline(baseline_path)).ok
    changes = guard.tighten_baseline(repo, baseline_path, with_mypy_cli=False)
    assert "missing_module_docstrings[cli/__init__.py]: 1 -> 0 (removed)" in changes
    assert "cli/__init__.py" not in guard.load_baseline(baseline_path).buckets["missing_module_docstrings"]


def test_startup_probe_parses_importtime_and_diagnoses_forbidden_import() -> None:
    sample_stderr = (
        "import time: self [us] | cumulative | imported package\n"
        "import time:       500 |        500 |     httpx\n"
        "import time:       200 |        700 |   penna.model.client\n"
        "import time:       100 |        800 | penna.cli.trace_cli\n"
    )
    rows = startup_probe.parse_importtime(sample_stderr)
    by_mod = {r.module: r for r in rows}
    assert by_mod["httpx"].chain == ("penna.cli.trace_cli", "penna.model.client", "httpx")
    assert by_mod["httpx"].cum_us == 500

    # Run real deterministic probe against penna --version with artificially tight forbidden module 'penna.cli'
    tight_budget = startup_probe.StartupBudget(
        probe_id="penna_version",
        label="penna --version",
        forbidden_modules=("penna.cli",),
        max_total_modules=500,
        max_penna_modules=10,
        max_tracemalloc_kib=50_000.0,
        max_median_ms=10_000.0,
        known_penna_modules=("penna", "penna.cli"),
    )
    _, _, failures = startup_probe.run_startup_checks(
        REPO_ROOT,
        {"penna_version": tight_budget},
        mode="deterministic",
        probe_ids=["penna_version"],
    )
    assert len(failures) == 1
    assert any("penna.cli" in r for r in failures[0].reasons)
    assert failures[0].culprit_chains


def test_startup_budget_platform_round_trip_and_validation() -> None:
    raw_without = {
        "import_penna": {
            "label": "import penna",
            "forbidden_modules": ["httpx"],
            "max_total_modules": 100,
            "max_penna_modules": 1,
            "max_tracemalloc_kib": 381.2,
            "max_median_ms": 112.9,
            "known_penna_modules": ["penna"],
        }
    }
    parsed_without = startup_probe.parse_budgets(raw_without)
    assert parsed_without["import_penna"].platform_max_tracemalloc_kib == ()
    serialized_without = startup_probe.budget_to_json(parsed_without["import_penna"])
    assert "platform_max_tracemalloc_kib" not in serialized_without

    raw_with = {
        "import_cli_app": {
            "label": "import penna.cli.app",
            "forbidden_modules": ["httpx"],
            "max_total_modules": 143,
            "max_penna_modules": 10,
            "max_tracemalloc_kib": 4633.4,
            "max_median_ms": 154.4,
            "known_penna_modules": ["penna", "penna.cli.app"],
            "platform_max_tracemalloc_kib": {"linux": 6201.375, "darwin": 5500},
        }
    }
    parsed_with = startup_probe.parse_budgets(raw_with)
    budget = parsed_with["import_cli_app"]
    assert budget.platform_max_tracemalloc_kib == (("darwin", 5500.0), ("linux", 6201.375))
    serialized_with = startup_probe.budget_to_json(budget)
    assert serialized_with["platform_max_tracemalloc_kib"] == {"darwin": 5500.0, "linux": 6201.4}

    for bad_override in (["linux"], {"linux": True}, {"": 123.0}, {"linux": "6201.4"}):
        bad_raw: dict[str, object] = {
            "import_cli_app": {
                **raw_with["import_cli_app"],
                "platform_max_tracemalloc_kib": bad_override,
            }
        }
        with pytest.raises(ValueError):
            startup_probe.parse_budgets(bad_raw)


def test_effective_max_tracemalloc_kib_prefers_platform_override() -> None:
    budget = startup_probe.StartupBudget(
        probe_id="import_cli_app",
        label="import penna.cli.app",
        forbidden_modules=(),
        max_total_modules=143,
        max_penna_modules=10,
        max_tracemalloc_kib=4633.4,
        max_median_ms=154.4,
        known_penna_modules=("penna",),
        platform_max_tracemalloc_kib=(("linux", 6201.4),),
    )
    assert startup_probe.effective_max_tracemalloc_kib(budget, "linux") == 6201.4
    assert startup_probe.effective_max_tracemalloc_kib(budget, "win32") == 4633.4
    assert startup_probe.effective_max_tracemalloc_kib(budget, "freebsd14") == 4633.4


def test_run_startup_checks_enforces_platform_specific_tracemalloc_budget() -> None:
    spec = startup_probe.PROBES_BY_ID["import_penna"]
    measured = startup_probe.measure_deterministic(spec, root=REPO_ROOT)
    base_limit = round(measured.peak_kib - 10.0, 1)
    linux_passing = round(measured.peak_kib + 500.0, 1)
    linux_failing = round(measured.peak_kib - 5.0, 1)

    budget_pass_linux = startup_probe.StartupBudget(
        probe_id="import_penna",
        label=spec.label,
        forbidden_modules=(),
        max_total_modules=500,
        max_penna_modules=10,
        max_tracemalloc_kib=base_limit,
        max_median_ms=10_000.0,
        known_penna_modules=measured.penna_modules,
        platform_max_tracemalloc_kib=(("linux", linux_passing),),
    )
    _, _, linux_failures = startup_probe.run_startup_checks(
        REPO_ROOT,
        {"import_penna": budget_pass_linux},
        mode="deterministic",
        probe_ids=["import_penna"],
        platform_key="linux",
    )
    assert linux_failures == []

    _, _, win_failures = startup_probe.run_startup_checks(
        REPO_ROOT,
        {"import_penna": budget_pass_linux},
        mode="deterministic",
        probe_ids=["import_penna"],
        platform_key="win32",
    )
    assert len(win_failures) == 1
    assert any(f"budget {base_limit:.1f} KiB" in r for r in win_failures[0].reasons)

    budget_fail_linux = startup_probe.StartupBudget(
        probe_id="import_penna",
        label=spec.label,
        forbidden_modules=(),
        max_total_modules=500,
        max_penna_modules=10,
        max_tracemalloc_kib=base_limit,
        max_median_ms=10_000.0,
        known_penna_modules=measured.penna_modules,
        platform_max_tracemalloc_kib=(("linux", linux_failing),),
    )
    _, _, linux_regressed = startup_probe.run_startup_checks(
        REPO_ROOT,
        {"import_penna": budget_fail_linux},
        mode="deterministic",
        probe_ids=["import_penna"],
        platform_key="linux",
    )
    assert len(linux_regressed) == 1
    assert any(f"budget {linux_failing:.1f} KiB" in r for r in linux_regressed[0].reasons)


def test_tighten_budget_isolates_platform_overrides() -> None:
    base = startup_probe.StartupBudget(
        probe_id="import_cli_app",
        label="import penna.cli.app",
        forbidden_modules=("httpx",),
        max_total_modules=143,
        max_penna_modules=10,
        max_tracemalloc_kib=4633.4,
        max_median_ms=154.4,
        known_penna_modules=("penna", "penna.cli"),
        platform_max_tracemalloc_kib=(("darwin", 5500.0), ("linux", 6201.4)),
    )
    fresh_win = startup_probe.StartupBudget(
        probe_id="import_cli_app",
        label="import penna.cli.app",
        forbidden_modules=("httpx",),
        max_total_modules=143,
        max_penna_modules=10,
        max_tracemalloc_kib=4200.0,
        max_median_ms=154.4,
        known_penna_modules=("penna", "penna.cli"),
    )
    tight_win, win_change = startup_probe.tighten_budget(base, fresh_win, platform_key="win32")
    assert win_change is not None
    assert "peak(win32) 4633.4->4200.0 KiB" in win_change
    assert tight_win.max_tracemalloc_kib == 4200.0
    assert tight_win.platform_max_tracemalloc_kib == (("darwin", 5500.0), ("linux", 6201.4))

    fresh_linux_better = startup_probe.StartupBudget(
        probe_id="import_cli_app",
        label="import penna.cli.app",
        forbidden_modules=("httpx",),
        max_total_modules=143,
        max_penna_modules=10,
        max_tracemalloc_kib=5800.0,
        max_median_ms=154.4,
        known_penna_modules=("penna", "penna.cli"),
    )
    tight_linux, linux_change = startup_probe.tighten_budget(
        base, fresh_linux_better, platform_key="linux"
    )
    assert linux_change is not None
    assert "peak(linux) 6201.4->5800.0 KiB" in linux_change
    assert tight_linux.max_tracemalloc_kib == 4633.4
    assert tight_linux.platform_max_tracemalloc_kib == (("darwin", 5500.0), ("linux", 5800.0))

    fresh_linux_worse = startup_probe.StartupBudget(
        probe_id="import_cli_app",
        label="import penna.cli.app",
        forbidden_modules=("httpx",),
        max_total_modules=143,
        max_penna_modules=10,
        max_tracemalloc_kib=6400.0,
        max_median_ms=154.4,
        known_penna_modules=("penna", "penna.cli"),
    )
    unchanged_linux, no_change = startup_probe.tighten_budget(
        base, fresh_linux_worse, platform_key="linux"
    )
    assert no_change is None
    assert unchanged_linux == base


def test_live_repo_baseline_json_schema_is_valid() -> None:
    baseline_path = REPO_ROOT / "scripts" / "arch_baseline.json"
    baseline = guard.load_baseline(baseline_path)
    assert baseline.schema_version == 1
    budgets = startup_probe.parse_budgets(baseline.startup_budgets)
    assert len(budgets) == len(startup_probe.DEFAULT_PROBES)
    raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert "startup_budgets" in raw
    raw_budgets = raw["startup_budgets"]
    for probe_id in ("import_cli_app", "import_cli_screen"):
        expected_base = raw_budgets[probe_id]["max_tracemalloc_kib"]
        expected_linux = raw_budgets[probe_id]["platform_max_tracemalloc_kib"]["linux"]
        assert budgets[probe_id].max_tracemalloc_kib == expected_base
        assert budgets[probe_id].max_tracemalloc_kib > 0
        assert startup_probe.effective_max_tracemalloc_kib(budgets[probe_id], "linux") == expected_linux
        assert expected_linux > 0


def test_run_startup_checks_warms_bytecode_before_measuring(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "src" / "penna"
    pkg_dir.mkdir(parents=True)
    sample = pkg_dir / "cold_mod.py"
    sample.write_text('"""Cold module for bytecode warmup test."""\nVALUE = 1\n', encoding="utf-8")
    pyc_path = Path(importlib.util.cache_from_source(str(sample)))
    assert not pyc_path.exists()

    spec = startup_probe.PROBES_BY_ID["import_penna"]
    budget = startup_probe.StartupBudget(
        probe_id="import_penna",
        label=spec.label,
        forbidden_modules=(),
        max_total_modules=10_000,
        max_penna_modules=10_000,
        max_tracemalloc_kib=1_000_000.0,
        max_median_ms=10_000.0,
        known_penna_modules=("penna",),
    )
    _, _, failures = startup_probe.run_startup_checks(
        tmp_path,
        {"import_penna": budget},
        mode="deterministic",
        probe_ids=["import_penna"],
    )
    assert failures == []
    assert pyc_path.is_file()


def test_warm_bytecode_compiles_external_probe_dependencies(tmp_path: Path) -> None:
    ext_dir = tmp_path / "ext_site_packages"
    ext_dir.mkdir(parents=True)
    dep = ext_dir / "cold_ext_dep.py"
    dep.write_text('"""Cold third-party dependency."""\nVALUE = 42\n', encoding="utf-8")
    pyc_path = Path(importlib.util.cache_from_source(str(dep)))
    assert not pyc_path.exists()

    spec = startup_probe.ProbeSpec(
        probe_id="ext_dep_probe",
        label="import cold_ext_dep",
        eval_code=f"import sys\nsys.path.insert(0, {str(ext_dir)!r})\nimport cold_ext_dep\n",
        cli_args=(),
        forbidden_modules=(),
    )
    startup_probe.warm_bytecode(tmp_path, (spec,))
    assert pyc_path.is_file()


def test_warm_bytecode_runs_default_probes_cleanly() -> None:
    startup_probe.warm_bytecode(REPO_ROOT, startup_probe.DEFAULT_PROBES)
    for rel in ("src/penna/__init__.py", "src/penna/cli/__init__.py", "src/penna/cli/launch.py"):
        pyc_path = Path(importlib.util.cache_from_source(str(REPO_ROOT / rel)))
        assert pyc_path.is_file()


def test_guard_catches_parent_package_cycle_via_from_import(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    cli_dir = repo / "src" / "penna" / "cli"
    (cli_dir / "__init__.py").write_text(
        '"""CLI entry package."""\n\n'
        "def main() -> int:\n"
        "    from penna.cli.entry import run\n"
        "    return run()\n",
        encoding="utf-8",
    )
    (cli_dir / "helper.py").write_text('"""Leaf helper."""\n\nVAL = 1\n', encoding="utf-8")
    entry_py = cli_dir / "entry.py"
    entry_py.write_text(
        '"""CLI entry module."""\n\n'
        "from penna.cli import helper as helper_mod\n\n"
        "def run() -> int:\n"
        "    return helper_mod.VAL\n",
        encoding="utf-8",
    )
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    cycles = [v for v in report.violations if v.rule_id == "boundary.module_cycle"]
    assert cycles
    assert "penna.cli" in cycles[0].message
    assert "penna.cli.entry" in cycles[0].message

    entry_py.write_text(
        '"""CLI entry module."""\n\n'
        "import penna.cli.helper as helper_mod\n\n"
        "def run() -> int:\n"
        "    return helper_mod.VAL\n",
        encoding="utf-8",
    )
    report_clean = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    assert not any(v.rule_id == "boundary.module_cycle" for v in report_clean.violations)


def test_guard_catches_worker_source_syntax_security_and_undefined_names(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    remote_dir = repo / "src" / "penna" / "tools" / "remote"
    remote_dir.mkdir(parents=True, exist_ok=True)
    worker_py = remote_dir / "worker_src.py"

    worker_py.write_text(
        '"""Embedded worker."""\n\n'
        "WORKER_SOURCE: str = r'''\n"
        "import json\n"
        "def run(x):\n"
        "    return json.dumps({'x': x})\n"
        "'''\n",
        encoding="utf-8",
    )
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    assert guard.evaluate_guard(repo, baseline, with_mypy_cli=False).ok

    worker_py.write_text(
        '"""Embedded worker."""\n\n'
        "WORKER_SOURCE: str = r'''\n"
        "def broken(:\n"
        "    pass\n"
        "'''\n",
        encoding="utf-8",
    )
    syntax_report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    assert any(v.rule_id == "security.worker_source_syntax" for v in syntax_report.violations)

    worker_py.write_text(
        '"""Embedded worker."""\n\n'
        "WORKER_SOURCE: str = r'''\n"
        "import subprocess\n"
        "def bad():\n"
        "    try:\n"
        "        eval('1+1')\n"
        "        subprocess.run(['echo', 'hi'], shell=True)\n"
        "        return MISSING_CONST\n"
        "    except:\n"
        "        return None\n"
        "'''\n",
        encoding="utf-8",
    )
    report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    rule_ids = {v.rule_id for v in report.violations}
    assert "security.dangerous_calls" in rule_ids
    assert "security.shell_true" in rule_ids
    assert "quality.bare_except" in rule_ids
    assert "security.worker_source_undefined_name" in rule_ids
    assert any("MISSING_CONST" in v.message for v in report.violations)


def test_guard_blocks_private_import_alias_and_allows_public_short_aliases(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    (repo / "src" / "penna" / "utils" / "good_alias.py").write_text(
        '"""Allows non-private module aliases and stdlib disambiguations."""\n\n'
        "from collections.abc import Set as AbstractSet\n"
        "from penna.config import defaults as cfg_defaults\n\n"
        "def f(x: int, seen: AbstractSet[int]) -> int:\n"
        "    return cfg_defaults.ok_fn(x) if x not in seen else x\n",
        encoding="utf-8",
    )
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    assert guard.evaluate_guard(repo, baseline, with_mypy_cli=False).ok

    (repo / "src" / "penna" / "utils" / "bad_alias.py").write_text(
        '"""Disallowed private aliasing of internal exports."""\n\n'
        "import penna.config.defaults as _cfg\n"
        "from penna.config.defaults import ok_fn as _ok_fn\n\n"
        "def f(x: int) -> int:\n"
        "    return _ok_fn(x) + _cfg.ok_fn(x)\n",
        encoding="utf-8",
    )
    report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    alias_viols = [v for v in report.violations if v.rule_id == "boundary.private_import_alias"]
    assert len(alias_viols) == 2
    assert any("_ok_fn" in v.message for v in alias_viols)
    assert any("_cfg" in v.message for v in alias_viols)


def test_guard_ratchets_oversized_and_high_fanout_modules(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    baseline_path = repo / "scripts" / "arch_baseline.json"
    big = repo / "src" / "penna" / "utils" / "big.py"
    big.write_text('"""Oversized module."""\n' + ("X = 1\n" * (guard.OVERSIZED_MODULE_LINE_CAP + 5)), encoding="utf-8")

    # Create 22 leaf modules in config/ and import all of them from a high-fanout module in utils/
    for idx in range(guard.HIGH_FANOUT_MODULE_CAP + 2):
        (repo / "src" / "penna" / "config" / f"leaf_{idx:02d}.py").write_text(
            f'"""Leaf {idx}."""\nV = {idx}\n', encoding="utf-8"
        )
    hub = repo / "src" / "penna" / "utils" / "hub.py"
    imports = "\n".join(
        f"from penna.config import leaf_{idx:02d}" for idx in range(guard.HIGH_FANOUT_MODULE_CAP + 2)
    )
    hub.write_text(f'"""High-fanout module."""\n\n{imports}\n', encoding="utf-8")

    guard.save_baseline(baseline_path, guard.build_baseline_from_repo(repo, with_mypy_cli=False))
    loaded = guard.load_baseline(baseline_path)
    assert loaded.buckets["oversized_modules"]["utils/big.py"] == guard.OVERSIZED_MODULE_LINE_CAP + 6
    assert loaded.buckets["high_fanout_modules"]["utils/hub.py"] == guard.HIGH_FANOUT_MODULE_CAP + 2
    assert guard.evaluate_guard(repo, loaded, with_mypy_cli=False).ok

    # Growing oversized module by 1 line fails hard
    big.write_text('"""Oversized module."""\n' + ("X = 1\n" * (guard.OVERSIZED_MODULE_LINE_CAP + 6)), encoding="utf-8")
    regressed_size = guard.evaluate_guard(repo, loaded, with_mypy_cli=False)
    assert any(v.rule_id == "ratchet.oversized_modules" for v in regressed_size.violations)

    # New high-fanout module fails hard
    hub2 = repo / "src" / "penna" / "utils" / "hub2.py"
    hub2.write_text(f'"""New high-fanout."""\n\n{imports}\n', encoding="utf-8")
    regressed_fan = guard.evaluate_guard(repo, loaded, with_mypy_cli=False)
    assert any(
        v.rule_id == "ratchet.high_fanout_modules" and "utils/hub2.py" in v.message
        for v in regressed_fan.violations
    )
    hub2.unlink()

    # Shrinking both below caps lets --tighten remove them completely
    big.write_text('"""Slim module."""\nX = 1\n', encoding="utf-8")
    hub.write_text('"""Slim hub."""\nfrom penna.config import leaf_00\n', encoding="utf-8")
    changes = guard.tighten_baseline(repo, baseline_path, with_mypy_cli=False)
    assert any("oversized_modules[utils/big.py]:" in c and "removed" in c for c in changes)
    assert any("high_fanout_modules[utils/hub.py]:" in c and "removed" in c for c in changes)
    tightened = guard.load_baseline(baseline_path)
    assert "utils/big.py" not in tightened.buckets["oversized_modules"]
    assert "utils/hub.py" not in tightened.buckets["high_fanout_modules"]


def test_codemap_indexes_web_frontend_and_detects_staleness(tmp_path: Path) -> None:
    repo = _codemap_repo(tmp_path)
    web_src = repo / "web" / "src"
    (web_src / "components").mkdir(parents=True)
    (web_src / "__tests__").mkdir(parents=True)
    (web_src / "components" / "Pane.tsx").write_text(
        "export interface PaneProps { title: string }\n"
        "export function Pane(props: PaneProps) { return props.title; }\n",
        encoding="utf-8",
    )
    (web_src / "__tests__" / "pane.test.ts").write_text("export const ignored = 1;\n", encoding="utf-8")

    result = codemap.build_codemap(repo, spec=_codemap_spec())
    assert result.problems == ()
    main_text = result.files[codemap.MAP_REL]
    assert "## 5. Web Surface Frontend (`web/src/`)" in main_text
    assert "`web/src/components/Pane.tsx` (2L) — exports `Pane`; types `PaneProps`" in main_text
    assert "pane.test.ts" not in main_text

    codemap.write_outputs(repo, result)
    assert codemap.stale_outputs(repo, codemap.build_codemap(repo, spec=_codemap_spec())) == []

    (web_src / "components" / "Pane.tsx").write_text(
        "export interface PaneProps { title: string }\n"
        "export function Pane(props: PaneProps) { return props.title; }\n"
        "export const EXTRA = true;\n",
        encoding="utf-8",
    )
    assert "STALE CODEMAP.md" in codemap.stale_outputs(repo, codemap.build_codemap(repo, spec=_codemap_spec()))


def test_codemap_orders_layers_topologically_and_counts_root_main(tmp_path: Path) -> None:
    repo = _codemap_repo(tmp_path)
    result = codemap.build_codemap(repo, spec=_codemap_spec())
    assert result.problems == ()
    main_text = result.files[codemap.MAP_REL]

    header_match = re.search(r"\((\d+) Python files,", main_text)
    assert header_match is not None
    header_count = int(header_match.group(1))

    sec1 = main_text.split("## 1. Architecture Layers", 1)[1].split("## 2.", 1)[0]
    table_subpkgs = re.findall(r"^\| (?:\[`([^`/]+)/`\]\([^)]+\)|`([^`/]+)/`) \|", sec1, flags=re.MULTILINE)
    ordered = [a or b for a, b in table_subpkgs]
    assert set(ordered) == set(guard.SUBPACKAGE_ALLOWLIST)
    seen: set[str] = set()
    for sp in ordered:
        missing_deps = guard.SUBPACKAGE_ALLOWLIST[sp] - seen
        assert not missing_deps, f"{sp} rendered before allowed deps {sorted(missing_deps)}"
        seen.add(sp)

    sec4 = main_text.split("## 4. Module Index", 1)[1].split("## 5.", 1)[0]
    sec4_subpkgs = re.findall(r"^### `([^`/]+)/`", sec4, flags=re.MULTILINE)
    assert sec4_subpkgs == [sp for sp in ordered if sp in sec4_subpkgs]

    bullets = [line for line in sec4.splitlines() if line.startswith("- `")]
    assert len(bullets) == header_count

    pkg_root_section = sec4.split("### Package Root", 1)[1].split("### ", 1)[0]
    assert "- `__init__.py` (" in pkg_root_section
    assert "- `__main__.py` (" in pkg_root_section
    root_detail = result.files[codemap.DETAIL_DIR_REL / f"{codemap.ROOT_DETAIL_NAME}.md"]
    assert "## `src/penna/__main__.py` (" in root_detail


def test_verify_web_static_freshness_detects_missing_stale_and_crlf(tmp_path: Path) -> None:
    web_root = tmp_path / "web"
    (web_root / "src" / "components").mkdir(parents=True)
    (web_root / "index.html").write_text("<!doctype html><html></html>\n", encoding="utf-8")
    (web_root / "package.json").write_text('{"name":"test"}\n', encoding="utf-8")
    (web_root / "vite.config.ts").write_text("export default {};\n", encoding="utf-8")
    src_file = web_root / "src" / "components" / "App.tsx"
    src_file.write_bytes(b"export const x = 1;\n")

    static_dir = tmp_path / "src" / "penna" / "web" / "static"
    (static_dir / "assets").mkdir(parents=True)
    (static_dir / "index.html").write_text(
        '<!doctype html><script type="module" src="/assets/app.js"></script>\n',
        encoding="utf-8",
    )
    (static_dir / "assets" / "app.js").write_text("console.log(1);\n", encoding="utf-8")

    ok_missing_stamp, msg_missing_stamp = verify.check_web_static_freshness(tmp_path)
    assert not ok_missing_stamp and "build-hash.txt" in msg_missing_stamp

    h_lf = verify.compute_web_source_hash(tmp_path)
    (static_dir / "build-hash.txt").write_text(h_lf + "\n", encoding="utf-8")
    ok_fresh, detail_fresh = verify.check_web_static_freshness(tmp_path)
    assert ok_fresh and h_lf[:12] in detail_fresh

    # CRLF line endings must produce the exact same hash
    src_file.write_bytes(b"export const x = 1;\r\n")
    assert verify.compute_web_source_hash(tmp_path) == h_lf

    # Modifying source invalidates the stamp
    src_file.write_bytes(b"export const x = 2;\n")
    ok_stale, msg_stale = verify.check_web_static_freshness(tmp_path)
    assert not ok_stale and "STALE" in msg_stale

    # Missing referenced asset fails even if stamp matches
    (static_dir / "build-hash.txt").write_text(verify.compute_web_source_hash(tmp_path) + "\n", encoding="utf-8")
    (static_dir / "assets" / "app.js").unlink()
    ok_missing_asset, msg_missing_asset = verify.check_web_static_freshness(tmp_path)
    assert not ok_missing_asset and "MISSING asset" in msg_missing_asset


def test_guard_ratchets_web_oversized_files_and_tightens(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    baseline_path = repo / "scripts" / "arch_baseline.json"
    web_src = repo / "web" / "src"
    web_src.mkdir(parents=True)
    big_tsx = web_src / "Huge.tsx"
    big_tsx.write_text("export const a = 1;\n" * (guard.WEB_OVERSIZED_FILE_LINE_CAP + 3), encoding="utf-8")

    guard.save_baseline(baseline_path, guard.build_baseline_from_repo(repo, with_mypy_cli=False))
    loaded = guard.load_baseline(baseline_path)
    assert loaded.buckets["web_oversized_files"]["Huge.tsx"] == guard.WEB_OVERSIZED_FILE_LINE_CAP + 3
    assert guard.evaluate_guard(repo, loaded, with_mypy_cli=False).ok

    big_tsx.write_text("export const a = 1;\n" * (guard.WEB_OVERSIZED_FILE_LINE_CAP + 4), encoding="utf-8")
    regressed = guard.evaluate_guard(repo, loaded, with_mypy_cli=False)
    assert any(v.rule_id == "ratchet.web_oversized_files" for v in regressed.violations)

    big_tsx.write_text("export const a = 1;\n", encoding="utf-8")
    changes = guard.tighten_baseline(repo, baseline_path, with_mypy_cli=False)
    assert any("web_oversized_files[Huge.tsx]:" in c and "removed" in c for c in changes)
    assert "Huge.tsx" not in guard.load_baseline(baseline_path).buckets["web_oversized_files"]


def test_verify_fast_step_runs_cleanly_on_repo() -> None:
    results = verify.run_tier(REPO_ROOT, "fast")
    failed = [r for r in results if not r.ok]
    assert not failed, [(r.name, r.detail) for r in failed]


def test_guard_keep_trees_false_matches_true_and_releases_asts(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    pkg = repo / "src" / "penna"
    (pkg / "model" / "real.py").write_text('"""Real model."""\nVALUE = 1\n', encoding="utf-8")
    (pkg / "model" / "__init__.py").write_text(
        '"""Lazy barrel."""\n'
        "import importlib\n"
        '_LAZY_IMPORTS = {"VALUE": ("penna.model.real", "VALUE")}\n'
        '__all__ = ["VALUE"]\n'
        "def __getattr__(name: str) -> object:\n"
        "    mod_name, attr = _LAZY_IMPORTS[name]\n"
        "    return getattr(importlib.import_module(mod_name), attr)\n",
        encoding="utf-8",
    )
    (pkg / "utils" / "shell.py").write_text(
        '"""Shell helper allowing only os.environ.setdefault."""\n'
        "import os\n"
        "def init_env() -> None:\n"
        '    os.environ.setdefault("PENNA_TEST", "1")\n'
        '    _ = os.environ["PENNA_TEST"]\n',
        encoding="utf-8",
    )
    wide_code = "__all__ = [" + ", ".join(f"'sym_{i:02d}'" for i in range(30)) + "]\n"
    (pkg / "utils" / "complex_mod.py").write_text(
        '"""Complex module covering fused AST and token checks."""\n'
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from penna.config import defaults as _tc_bad\n"
        + wide_code
        + "def compute(items: list[int]) -> int:  # noqa: C901\n"
        "    def inner(x: int) -> int:\n"
        "        return x if (x > 0 and x < 10) else 0\n"
        "    total = sum(inner(v) for v in items if v != 0)\n"
        "    match total:\n"
        "        case 0:\n"
        "            from penna.config import defaults\n"
        "            return defaults.ok_fn(total)\n"
        "        case _:\n"
        "            try:\n"
        "                return total\n"
        "            except Exception:\n"
        "                pass\n"
        "    return 0\n",
        encoding="utf-8",
    )
    remote_dir = pkg / "tools" / "remote"
    remote_dir.mkdir(parents=True, exist_ok=True)
    (remote_dir / "worker_src.py").write_text(
        '"""Embedded worker."""\n'
        "WORKER_SOURCE: str = r'''\n"
        "import json\n"
        "def run(x):\n"
        "    return json.dumps({'x': x})\n"
        "'''\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_ok.py").write_text(
        "def test_flag() -> None:\n"
        "    flag = True\n"
        "    assert flag is True\n",
        encoding="utf-8",
    )

    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    mods_keep, metrics_keep = guard.scan_repo(repo, keep_trees=True)
    mods_drop, metrics_drop = guard.scan_repo(repo, keep_trees=False)

    assert len(mods_drop) == len(mods_keep)
    assert any(m.tree.body for m in mods_keep)
    assert all(not m.tree.body for m in mods_drop)
    assert all(m.source == "" for m in mods_drop)

    assert metrics_drop.subpkg_graph == metrics_keep.subpkg_graph
    assert metrics_drop.subpkg_details == metrics_keep.subpkg_details
    assert metrics_drop.mod_graph == metrics_keep.mod_graph
    assert metrics_drop.complexity_cc == metrics_keep.complexity_cc
    assert metrics_drop.buckets == metrics_keep.buckets
    assert metrics_drop.bucket_locations == metrics_keep.bucket_locations
    assert metrics_drop.hard_violations == metrics_keep.hard_violations

    rep_keep = guard.evaluate_guard(repo, baseline, preparsed=(mods_keep, metrics_keep))
    rep_drop = guard.evaluate_guard(repo, baseline, preparsed=(mods_drop, metrics_drop))
    assert rep_drop == rep_keep

    hard_rules = {v.rule_id for v in metrics_drop.hard_violations}
    assert "quality.packed_lines" in hard_rules
    assert "boundary.os_environ" in hard_rules
    assert "boundary.private_import_alias" in hard_rules
    assert metrics_drop.buckets["noqa_unjustified"]["utils/complex_mod.py"] == 1
    assert metrics_drop.buckets["silent_except_pass"]["utils/complex_mod.py"] == 1
    assert metrics_drop.buckets["deferred_imports"]["utils/complex_mod.py"] == 1
    env_viols = [v for v in metrics_drop.hard_violations if v.rule_id == "boundary.os_environ"]
    assert len(env_viols) == 1
    assert env_viols[0].location == "src/penna/utils/shell.py:5"
    assert metrics_drop.complexity_cc["utils/complex_mod.py::compute"] == 6
    assert metrics_drop.complexity_cc["utils/complex_mod.py::compute.inner"] == 3


def test_guard_tautological_assert_prefilter_handles_forms_and_ignores_flag(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    tests_dir = repo / "tests"
    (tests_dir / "test_paren.py").write_text("def test_a() -> None:\n    assert (True)\n", encoding="utf-8")
    (tests_dir / "test_comment.py").write_text(
        "def test_b() -> None:\n    assert (\n        # keep comment\n        True\n    )\n",
        encoding="utf-8",
    )
    (tests_dir / "test_backslash.py").write_text(
        "def test_c() -> None:\n    assert \\\n        True\n", encoding="utf-8"
    )
    (tests_dir / "test_ok.py").write_text(
        "def test_d() -> None:\n    ok = True\n    assert ok is True\n", encoding="utf-8"
    )
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    report = guard.evaluate_guard(repo, baseline, with_mypy_cli=False)
    taut_locs = sorted(v.location for v in report.violations if v.rule_id == "tests.tautological_assert")
    assert taut_locs == [
        "tests/test_backslash.py:2",
        "tests/test_comment.py:2",
        "tests/test_paren.py:2",
    ]


def test_guard_reports_stale_ceiling_for_strict_stale_and_default_complexity(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    target = repo / "src" / "penna" / "utils" / "debt.py"
    target.write_text(
        '"""Debt fixture."""\n'
        "from typing import Any\n"
        "def f(x: dict[str, Any]) -> dict[str, Any]:\n"
        "    return x\n",
        encoding="utf-8",
    )
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    # Inflate a normal bucket ceiling (flagged only when strict_stale=True)
    baseline.buckets["any_usage"]["utils/debt.py"] = 5
    # Inflate complexity_cc ceiling (in STRICT_STALE_BUCKETS, flagged even with default strict_stale=False)
    assert "complexity_cc" in guard.STRICT_STALE_BUCKETS
    baseline.complexity_cc["utils/debt.py::f"] = 99

    rep_default = guard.evaluate_guard(repo, baseline, with_mypy_cli=False, strict_stale=False)
    assert not rep_default.ok
    default_stale = [v for v in rep_default.violations if v.rule_id == "ratchet.stale_ceiling"]
    assert any("complexity_cc" in v.location for v in default_stale)
    assert not any("any_usage" in v.location for v in default_stale)

    rep_strict = guard.evaluate_guard(repo, baseline, with_mypy_cli=False, strict_stale=True)
    assert not rep_strict.ok
    strict_stale = [v for v in rep_strict.violations if v.rule_id == "ratchet.stale_ceiling"]
    assert any("complexity_cc" in v.location for v in strict_stale)
    assert any("any_usage" in v.location for v in strict_stale)


def _git_run(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test User",
            "-c",
            "user.email=test@example.com",
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout


def test_guard_git_line_ceiling_new_existing_shrink_expand_and_parity(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    legacy_mod = repo / "src" / "penna" / "utils" / "legacy_big.py"
    no_nl_mod = repo / "src" / "penna" / "utils" / "no_trailing_nl.py"
    legacy_mod.write_text('"""Legacy big module."""\n' + ("x = 1\n" * 949), encoding="utf-8")
    no_nl_mod.write_text(("x = 1\n" * 900) + "x = 2", encoding="utf-8")

    _git_run(repo, "init", "-b", "master")
    _git_run(repo, "add", ".")
    _git_run(repo, "commit", "-m", "base")

    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False, git_base_ref="master")
    assert baseline.buckets["oversized_modules"] == {}

    # 1. Unchanged >900L legacy module and 901L no-trailing-newline module both pass
    counts, err = guard._git_base_line_counts(repo, "master")
    assert err is None
    assert counts is not None
    assert counts["utils/legacy_big.py"] == 950
    assert counts["utils/no_trailing_nl.py"] == 901
    report_base = guard.evaluate_guard(
        repo, baseline, with_mypy_cli=False, strict_stale=True, git_base_ref="master"
    )
    assert report_base.ok, report_base.violations

    # 2. Shrinking legacy module (950 -> 920) passes with strict_stale=True and oversized_modules={}
    legacy_mod.write_text('"""Legacy big module."""\n' + ("x = 1\n" * 919), encoding="utf-8")
    report_shrunk = guard.evaluate_guard(
        repo, baseline, with_mypy_cli=False, strict_stale=True, git_base_ref="master"
    )
    assert report_shrunk.ok, report_shrunk.violations
    assert report_shrunk.stale_ceilings == []

    # 3. Expanding legacy module by +1 line over base (950 -> 951) fails
    legacy_mod.write_text('"""Legacy big module."""\n' + ("x = 1\n" * 950), encoding="utf-8")
    report_expanded = guard.evaluate_guard(
        repo, baseline, with_mypy_cli=False, strict_stale=True, git_base_ref="master"
    )
    exp_viols = [v for v in report_expanded.violations if v.rule_id == "ratchet.git_line_ceiling"]
    assert len(exp_viols) == 1
    assert "utils/legacy_big.py" in exp_viols[0].location
    assert "951 > ceiling 950" in exp_viols[0].message

    # Restore legacy_mod, verify adding a new >900L file fails
    legacy_mod.write_text('"""Legacy big module."""\n' + ("x = 1\n" * 949), encoding="utf-8")
    new_big = repo / "src" / "penna" / "utils" / "new_big.py"
    new_big.write_text('"""Brand new big file."""\n' + ("y = 2\n" * 900), encoding="utf-8")
    report_new = guard.evaluate_guard(
        repo, baseline, with_mypy_cli=False, strict_stale=True, git_base_ref="master"
    )
    new_viols = [v for v in report_new.violations if v.rule_id == "ratchet.git_line_ceiling"]
    assert len(new_viols) == 1
    assert "utils/new_big.py" in new_viols[0].location
    assert "901 > ceiling 900" in new_viols[0].message
    new_big.unlink()

    # 4. No-trailing-newline parity: adding 1 line (901 -> 902) fails
    no_nl_mod.write_text(("x = 1\n" * 901) + "x = 2", encoding="utf-8")
    report_parity = guard.evaluate_guard(
        repo, baseline, with_mypy_cli=False, strict_stale=True, git_base_ref="master"
    )
    parity_viols = [v for v in report_parity.violations if v.rule_id == "ratchet.git_line_ceiling"]
    assert len(parity_viols) == 1
    assert "utils/no_trailing_nl.py" in parity_viols[0].location
    assert "902 > ceiling 901" in parity_viols[0].message


def test_guard_git_line_ceiling_fails_loudly_on_missing_base_ref(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    _git_run(repo, "init", "-b", "master")
    _git_run(repo, "add", ".")
    _git_run(repo, "commit", "-m", "base")

    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False, git_base_ref="master")
    report = guard.evaluate_guard(
        repo, baseline, with_mypy_cli=False, git_base_ref="origin/does-not-exist"
    )
    assert not report.ok
    viols = [v for v in report.violations if v.rule_id == "ratchet.git_line_ceiling"]
    assert len(viols) == 1
    assert "origin/does-not-exist" in viols[0].message
    assert "fetch-depth: 0" in viols[0].message


def test_guard_non_git_fallback_uses_900_line_oversized_bucket(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    assert not (repo / ".git").exists()
    assert guard.OVERSIZED_MODULE_LINE_CAP == 900
    assert guard.HIGH_FANOUT_MODULE_CAP == 15
    assert guard.DEFAULT_COMPLEXITY_CAP == 25

    big = repo / "src" / "penna" / "utils" / "big_901.py"
    big.write_text('"""Oversized."""\n' + ("x = 1\n" * 900), encoding="utf-8")
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    assert baseline.buckets["oversized_modules"] == {"utils/big_901.py": 901}
    assert guard.evaluate_guard(repo, baseline, with_mypy_cli=False).ok


def test_verify_ast_step_enforces_strict_stale_on_any_usage(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    target = repo / "src" / "penna" / "utils" / "stale_any.py"
    target.write_text(
        '"""Clean module with zero Any."""\n'
        "def f(x: int) -> int:\n"
        "    return x\n",
        encoding="utf-8",
    )
    baseline = guard.build_baseline_from_repo(repo, with_mypy_cli=False)
    baseline.buckets["any_usage"]["utils/stale_any.py"] = 2
    guard.save_baseline(repo / "scripts" / "arch_baseline.json", baseline)

    results = verify._run_ast_and_codemap_step(repo, with_mypy_cli=False)
    ast_res = next(r for r in results if r.name == "ast-guard")
    assert not ast_res.ok
    assert "ratchet.stale_ceiling" in ast_res.detail
    assert "any_usage[utils/stale_any.py]: actual=0 < ceiling=2" in ast_res.detail


def test_verify_git_base_ref_propagates_to_ast_step_and_disable_mode(tmp_path: Path) -> None:
    repo = _scaffold_min_repo(tmp_path)
    legacy_mod = repo / "src" / "penna" / "utils" / "legacy_verify.py"
    legacy_mod.write_text('"""Legacy big module."""\n' + ("x = 1\n" * 920), encoding="utf-8")
    _git_run(repo, "init", "-b", "master")
    _git_run(repo, "add", ".")
    _git_run(repo, "commit", "-m", "base")

    baseline_git = guard.build_baseline_from_repo(repo, with_mypy_cli=False, git_base_ref="master")
    guard.save_baseline(repo / "scripts" / "arch_baseline.json", baseline_git)

    # Default origin/master fails loudly when origin remote does not exist
    res_missing = verify._run_ast_and_codemap_step(repo, with_mypy_cli=False)
    ast_missing = next(r for r in res_missing if r.name == "ast-guard")
    assert not ast_missing.ok
    assert "ratchet.git_line_ceiling" in ast_missing.detail

    # Explicit git_base_ref="master" passes cleanly
    res_master = verify._run_ast_and_codemap_step(repo, with_mypy_cli=False, git_base_ref="master")
    ast_master = next(r for r in res_master if r.name == "ast-guard")
    assert ast_master.ok, ast_master.detail

    # Disabling git ceiling mode (git_base_ref="") falls back to static oversized_modules bucket
    baseline_static = guard.build_baseline_from_repo(repo, with_mypy_cli=False, git_base_ref="")
    guard.save_baseline(repo / "scripts" / "arch_baseline.json", baseline_static)
    res_disabled = verify._run_ast_and_codemap_step(repo, with_mypy_cli=False, git_base_ref="")
    ast_disabled = next(r for r in res_disabled if r.name == "ast-guard")
    assert ast_disabled.ok, ast_disabled.detail


def test_ci_workflow_fetches_full_history_for_all_guard_and_unit_jobs() -> None:
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    jobs: dict[str, list[str]] = {}
    current_job: str | None = None
    in_jobs = False
    for line in ci_text.splitlines():
        if line == "jobs:":
            in_jobs = True
            continue
        if not in_jobs:
            continue
        if line and not line.startswith(" "):
            break
        if line.startswith("  ") and not line.startswith("    ") and line.rstrip().endswith(":"):
            current_job = line.strip()[:-1]
            jobs[current_job] = []
        elif current_job is not None:
            jobs[current_job].append(line)

    checked_jobs: list[str] = []
    for job_name, body_lines in jobs.items():
        body = "\n".join(body_lines)
        if "scripts/verify.py" in body or "pytest tests" in body:
            checked_jobs.append(job_name)
            assert "fetch-depth: 0" in body, (
                f"CI job {job_name!r} runs verify.py or pytest tests (including test_verify_fast_step_runs_cleanly_on_repo) "
                "and must checkout with 'fetch-depth: 0' so origin/master is available."
            )
    assert set(checked_jobs) == {"gates", "unit-and-package", "unit-py312", "macos-smoke"}
