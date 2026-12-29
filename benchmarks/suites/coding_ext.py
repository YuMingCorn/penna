"""External coding suite loaders for CanItEdit and RefactorBench with deterministic grading."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from benchmarks.tasks import CACHE_ROOT, GradeResult, TaskSpec

__all__ = [
    "CANITEDIT_AXIS",
    "REFACTORBENCH_AXIS",
    "load_canitedit_tasks",
    "load_refactorbench_tasks",
]

CANITEDIT_AXIS = "open_canitedit"
REFACTORBENCH_AXIS = "open_refactorbench"

_CANITEDIT_CAPS: Mapping[str, int] = {"smoke": 4, "quick": 20, "full": 105}
_REFACTORBENCH_CAPS: Mapping[str, int] = {"smoke": 3, "quick": 15, "full": 100}
_CANITEDIT_LOCAL_MODULES: frozenset[str] = frozenset({"__future__", "solution"})


def _extract_top_level_imports(source: str) -> set[str]:
    """Extract non-relative top-level imported module names from a Python snippet."""
    if not source.strip():
        return set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0].strip()
                if top and top not in _CANITEDIT_LOCAL_MODULES:
                    modules.add(top)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                top = node.module.split(".", 1)[0].strip()
                if top and top not in _CANITEDIT_LOCAL_MODULES:
                    modules.add(top)
    return modules


def _is_module_installed(mod: str, cache: dict[str, bool]) -> bool:
    cached = cache.get(mod)
    if cached is not None:
        return cached
    if mod in sys.builtin_module_names:
        cache[mod] = True
        return True
    try:
        found = importlib.util.find_spec(mod) is not None
    except (ModuleNotFoundError, ValueError):
        found = False
    cache[mod] = found
    return found


def _missing_canitedit_imports(
    row: Mapping[str, object],
    spec_cache: dict[str, bool],
) -> list[str]:
    imports: set[str] = set()
    for field_name in ("before", "after", "tests"):
        raw = row.get(field_name)
        if isinstance(raw, str) and raw.strip():
            imports.update(_extract_top_level_imports(raw))
    return [mod for mod in sorted(imports) if not _is_module_installed(mod, spec_cache)]


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            rows.append(parsed)
    return rows


def _run_python_script_isolated(
    workdir: Path,
    script_body: str,
    *,
    timeout_s: float = 25.0,
) -> GradeResult:
    """Execute a hidden grading script outside sandbox with PYTHONPATH pinned to sandbox."""
    with tempfile.TemporaryDirectory(prefix="penna_coding_ext_") as td:
        td_path = Path(td)
        runner_file = td_path / "_grade_runner.py"
        runner_file.write_text(script_body, encoding="utf-8")
        env = os.environ.copy()
        prev = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{workdir.resolve()}{os.pathsep}{prev}" if prev else str(workdir.resolve())
        try:
            proc = subprocess.run(
                [sys.executable, str(runner_file)],
                cwd=str(workdir),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return GradeResult(False, "grader_timeout")
        except OSError as exc:
            return GradeResult(False, f"grader_os_error: {exc}")
        tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-500:]
        if proc.returncode == 0:
            return GradeResult(True, "tests_passed", {"tail": tail})
        return GradeResult(False, f"tests_failed: {tail}", {"tail": tail})


def _make_canitedit_task(row: Mapping[str, object], index: int) -> TaskSpec:
    rid = str(row.get("id") or f"item_{index:03d}")
    before_code = str(row.get("before") or "")
    after_code = str(row.get("after") or "")
    instruction = str(
        row.get("instruction_descriptive")
        or row.get("instruction")
        or row.get("instruction_lazy")
        or "Edit solution.py to satisfy the specification."
    ).strip()
    tests_code = str(row.get("tests") or "").strip()

    def prepare(workdir: Path) -> None:
        (workdir / "solution.py").write_text(before_code, encoding="utf-8", newline="\n")
        (workdir / "INSTRUCTIONS.md").write_text(
            f"# CanItEdit Task {rid}\n\n{instruction}\n",
            encoding="utf-8",
            newline="\n",
        )

    def grade(workdir: Path, _final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        sol_path = workdir / "solution.py"
        if not sol_path.is_file():
            return GradeResult(False, "missing solution.py")
        sol_src = sol_path.read_text(encoding="utf-8", errors="replace")
        try:
            ast.parse(sol_src, filename="solution.py")
        except SyntaxError as exc:
            return GradeResult(False, f"syntax_error: {exc}")
        if tests_code:
            combined = f"{sol_src}\n\n# --- Hidden CanItEdit Tests ---\n{tests_code}\n"
            return _run_python_script_isolated(workdir, combined)
        if after_code and sol_src.strip() == after_code.strip():
            return GradeResult(True, "exact_after_match")
        return GradeResult(False, "no_tests_and_after_mismatch")

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "solution.py").write_text(after_code, encoding="utf-8", newline="\n")
        return "Applied CanItEdit reference edit to solution.py.", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "solution.py").write_text(before_code, encoding="utf-8", newline="\n")
        return "Left solution.py unchanged.", []

    return TaskSpec(
        id=f"open_canitedit_{rid}",
        axis=CANITEDIT_AXIS,
        source_dataset="canitedit",
        prompt=(
            "Read `INSTRUCTIONS.md` and `solution.py`, then edit `solution.py` in place to implement the requested "
            "change cleanly without breaking existing interfaces."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description=f"CanItEdit Python edit task ({rid})",
        oracle_apply=oracle if after_code else None,
        negative_apply=negative,
    )


def load_canitedit_tasks(
    *,
    profile: str = "full",
    cache: Path = CACHE_ROOT,
) -> tuple[list[TaskSpec], list[dict[str, object]]]:
    """Load cached CanItEdit Python editing tasks (`smoke`: 4, `quick`: 20, `full`: 105)."""
    if profile not in _CANITEDIT_CAPS:
        raise ValueError(f"Unsupported canitedit profile: {profile!r} (expected 'smoke', 'quick', or 'full')")
    cap = _CANITEDIT_CAPS[profile]
    data_path = cache / "canitedit" / "canitedit.jsonl"
    if not data_path.is_file():
        return [], [
            {
                "dataset": "canitedit",
                "axis": CANITEDIT_AXIS,
                "reason": (
                    "missing canitedit/canitedit.jsonl; run "
                    "`uv run python benchmarks/fetch_datasets.py --datasets canitedit`"
                ),
                "requested_count": cap,
                "available_count": 0,
            }
        ]
    rows = _read_jsonl(data_path)
    spec_cache: dict[str, bool] = {}
    runnable_rows: list[tuple[int, dict[str, object]]] = []
    skipped_tasks: list[dict[str, object]] = []
    all_missing_modules: set[str] = set()

    for idx, row in enumerate(rows):
        missing_mods = _missing_canitedit_imports(row, spec_cache)
        if missing_mods:
            rid = str(row.get("id") or f"item_{idx:03d}")
            skipped_tasks.append(
                {
                    "task_id": f"open_canitedit_{rid}",
                    "missing_modules": missing_mods,
                }
            )
            all_missing_modules.update(missing_mods)
        else:
            runnable_rows.append((idx, row))

    tasks = [_make_canitedit_task(row, orig_idx) for orig_idx, row in runnable_rows[:cap]]
    skipped: list[dict[str, object]] = []
    if skipped_tasks:
        sorted_mods = sorted(all_missing_modules)
        skipped_ids = [str(item["task_id"]) for item in skipped_tasks]
        skipped.append(
            {
                "dataset": "canitedit",
                "axis": CANITEDIT_AXIS,
                "reason": (
                    f"skipped {len(skipped_tasks)} task(s) requiring uninstalled packages "
                    f"({', '.join(sorted_mods)}): {', '.join(skipped_ids)}"
                ),
                "requested_count": cap,
                "available_count": len(runnable_rows),
                "skipped_count": len(skipped_tasks),
                "missing_modules": sorted_mods,
                "skipped_tasks": skipped_tasks,
            }
        )
    return tasks, skipped


def _extract_ast_symbols(py_path: Path) -> set[str]:
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    symbols: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.add(node.name)
        elif isinstance(node, ast.Name):
            symbols.add(node.id)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                symbols.add(alias.asname or alias.name)
    return symbols


def _check_refactor_ast(workdir: Path, ast_checks: Sequence[Mapping[str, object]]) -> GradeResult | None:
    for chk in ast_checks:
        rel = str(chk.get("file") or "").strip()
        if not rel:
            continue
        fp = workdir / rel
        if not fp.is_file():
            return GradeResult(False, f"ast_check_missing_file: {rel}")
        try:
            symbols = _extract_ast_symbols(fp)
        except SyntaxError as exc:
            return GradeResult(False, f"ast_syntax_error_in_{rel}: {exc}")
        req = chk.get("require_symbols")
        if isinstance(req, list):
            for sym in req:
                if str(sym) not in symbols:
                    return GradeResult(False, f"ast_missing_symbol: {sym} in {rel}")
        forb = chk.get("forbid_symbols")
        if isinstance(forb, list):
            for sym in forb:
                if str(sym) in symbols:
                    return GradeResult(False, f"ast_forbidden_symbol_present: {sym} in {rel}")
    return None


def _make_refactorbench_task(row: Mapping[str, object], index: int) -> TaskSpec:
    rid = str(row.get("id") or f"ref_{index:03d}")
    instruction = str(row.get("instruction") or row.get("prompt") or "Perform the requested refactoring.").strip()
    raw_files = row.get("files")
    files: dict[str, str] = (
        {str(k): str(v) for k, v in raw_files.items()}
        if isinstance(raw_files, Mapping)
        else {}
    )
    raw_expected = row.get("expected_files")
    expected_files: dict[str, str] = (
        {str(k): str(v) for k, v in raw_expected.items()}
        if isinstance(raw_expected, Mapping)
        else {}
    )
    tests_code = str(row.get("tests") or "").strip()
    raw_checks = row.get("ast_checks")
    ast_checks: list[dict[str, object]] = [
        dict(item) for item in raw_checks if isinstance(item, Mapping)
    ] if isinstance(raw_checks, list) else []

    def prepare(workdir: Path) -> None:
        for rel, content in files.items():
            dst = workdir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(content, encoding="utf-8", newline="\n")
        (workdir / "INSTRUCTIONS.md").write_text(
            f"# RefactorBench Task {rid}\n\n{instruction}\n",
            encoding="utf-8",
            newline="\n",
        )

    def grade(workdir: Path, _final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        if ast_checks:
            ast_err = _check_refactor_ast(workdir, ast_checks)
            if ast_err is not None:
                return ast_err
        for py_file in sorted(workdir.rglob("*.py")):
            try:
                ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            except SyntaxError as exc:
                return GradeResult(False, f"syntax_error_in_{py_file.name}: {exc}")
        if tests_code:
            return _run_python_script_isolated(workdir, tests_code)
        if ast_checks:
            return GradeResult(True, "refactor_ast_checks_passed")
        return GradeResult(False, "refactorbench_missing_tests_and_ast_checks")

    oracle_fn: Callable[[Path], tuple[str, list[dict[str, object]]]] | None = None
    if expected_files:
        def _oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
            for rel, content in expected_files.items():
                dst = workdir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(content, encoding="utf-8", newline="\n")
            return f"Applied reference refactoring for {rid}.", []

        oracle_fn = _oracle

    def negative(_workdir: Path) -> tuple[str, list[dict[str, object]]]:
        return "Left repository files unmodified.", []

    return TaskSpec(
        id=f"open_refactorbench_{rid}",
        axis=REFACTORBENCH_AXIS,
        source_dataset="refactorbench",
        prompt=(
            "Read `INSTRUCTIONS.md` and refactor the workspace source files to satisfy the specification while "
            "keeping all imports and runtime behavior valid."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description=f"RefactorBench multi-file refactoring task ({rid})",
        oracle_apply=oracle_fn,
        negative_apply=negative,
    )


def load_refactorbench_tasks(
    *,
    profile: str = "full",
    cache: Path = CACHE_ROOT,
) -> tuple[list[TaskSpec], list[dict[str, object]]]:
    """Load cached RefactorBench multi-file refactoring tasks (`smoke`: 3, `quick`: 15, `full`: 100)."""
    if profile not in _REFACTORBENCH_CAPS:
        raise ValueError(f"Unsupported refactorbench profile: {profile!r} (expected 'smoke', 'quick', or 'full')")
    cap = _REFACTORBENCH_CAPS[profile]
    data_path = cache / "refactorbench" / "refactorbench.jsonl"
    if not data_path.is_file():
        return [], [
            {
                "dataset": "refactorbench",
                "axis": REFACTORBENCH_AXIS,
                "reason": (
                    "missing refactorbench/refactorbench.jsonl; run "
                    "`uv run python benchmarks/fetch_datasets.py --datasets refactorbench`"
                ),
                "requested_count": cap,
                "available_count": 0,
            }
        ]
    rows = _read_jsonl(data_path)
    tasks = [_make_refactorbench_task(row, idx) for idx, row in enumerate(rows[:cap])]
    return tasks, []
