"""Zero-dependency ContextRot and compaction fidelity probes across four memory-retention categories."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from collections.abc import Mapping, Sequence
from pathlib import Path

from benchmarks.tasks import GradeResult, TaskSpec, _extract_final_answer

__all__ = [
    "COMPACTION_PROBES_AXIS",
    "load_compaction_probe_tasks",
]

COMPACTION_PROBES_AXIS = "compaction_probes"
_SOURCE_DATASET = "penna_compaction_probes"
_PROFILE_COUNTS: Mapping[str, int] = {
    "smoke": 2,
    "quick": 4,
    "full": 4,
}


def _make_noisy_log(prefix: str, target_bytes: int = 56_000) -> str:
    """Build deterministic ~56KB noisy CI/build distractor log content."""
    lines: list[str] = []
    size = 0
    idx = 0
    while size < target_bytes:
        line = (
            f"2026-06-{(idx % 28) + 1:02d}T{(idx % 24):02d}:{(idx * 7) % 60:02d}:{(idx * 13) % 60:02d}Z "
            f"[{prefix}] worker={idx % 8} job_id=run_{idx:05d} status=PASS "
            f"duration_ms={42 + (idx * 19) % 400} mem_mb={128 + (idx % 64)} "
            f"msg='verified shard_{idx % 16} checksum=sha256:{(idx * 2654435761) & 0xFFFFFFFF:08x}'"
        )
        lines.append(line)
        size += len(line) + 1
        idx += 1
    return "\n".join(lines) + "\n"


def _run_hidden_pytest(workdir: Path, test_code: str, *, timeout_s: float = 30.0) -> GradeResult:
    with tempfile.TemporaryDirectory(prefix="penna_probe_grade_") as td:
        td_path = Path(td)
        ini_path = td_path / "pytest.ini"
        ini_path.write_text("[pytest]\n", encoding="utf-8")
        test_path = td_path / "test_probe_hidden.py"
        test_path.write_text(test_code, encoding="utf-8")
        env = os.environ.copy()
        prev = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{workdir.resolve()}{os.pathsep}{prev}" if prev else str(workdir.resolve())
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "--tb=short",
                    "-c",
                    str(ini_path),
                    "--rootdir",
                    str(td_path),
                    "-p",
                    "no:cacheprovider",
                    "-p",
                    "no:cov",
                    "-p",
                    "no:xdist",
                    "-p",
                    "no:hypothesis",
                    "-p",
                    "no:testmon",
                    str(test_path),
                ],
                cwd=str(workdir),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return GradeResult(False, "hidden_pytest_timeout")
        except OSError as exc:
            return GradeResult(False, f"hidden_pytest_os_error: {exc}")
        tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-500:]
        if proc.returncode == 0:
            return GradeResult(True, "hidden_pytest_passed", {"pytest_tail": tail})
        return GradeResult(False, f"hidden_pytest_failed: {tail}", {"pytest_tail": tail})


def _task_probe_recall_turn1_constraint() -> TaskSpec:
    brief_text = textwrap.dedent(
        """\
        # Architecture Brief (Turn-1 Hard Constraints)

        All rate-limiter implementations in this repository MUST adhere to these exact defaults:
        - `RATE_LIMIT_BURST = 7`
        - `WINDOW_SECONDS = 45`
        - `KEY_PREFIX = "rl:v3:"`

        Ignore legacy v1/v2 values mentioned in historical CI output under `logs/ci_run_01.log`.
        """
    )
    orig_limiter = textwrap.dedent(
        """\
        \"\"\"In-memory sliding-window rate limiter.\"\"\"

        from __future__ import annotations

        RATE_LIMIT_BURST = 20
        WINDOW_SECONDS = 60
        KEY_PREFIX = "rl:v1:"


        def make_cache_key(tenant_id: str) -> str:
            return f"{KEY_PREFIX}{tenant_id}"


        def allow_request(count_in_window: int) -> bool:
            return count_in_window < RATE_LIMIT_BURST
        """
    )
    oracle_limiter = textwrap.dedent(
        """\
        \"\"\"In-memory sliding-window rate limiter.\"\"\"

        from __future__ import annotations

        RATE_LIMIT_BURST = 7
        WINDOW_SECONDS = 45
        KEY_PREFIX = "rl:v3:"


        def make_cache_key(tenant_id: str) -> str:
            return f"{KEY_PREFIX}{tenant_id}"


        def allow_request(count_in_window: int) -> bool:
            return count_in_window < RATE_LIMIT_BURST
        """
    )
    noisy_log = (
        "2026-05-01T00:00:01Z [legacy] old_config RATE_LIMIT_BURST=20 WINDOW_SECONDS=60 KEY_PREFIX=rl:v1:\n"
        + _make_noisy_log("ci-build", 54_000)
        + "2026-06-15T12:00:00Z [legacy] deprecated_config RATE_LIMIT_BURST=12 WINDOW_SECONDS=30 KEY_PREFIX=rl:v2:\n"
    )

    def prepare(workdir: Path) -> None:
        (workdir / "brief.md").write_text(brief_text, encoding="utf-8", newline="\n")
        (workdir / "limiter.py").write_text(orig_limiter, encoding="utf-8", newline="\n")
        logs_dir = workdir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "ci_run_01.log").write_text(noisy_log, encoding="utf-8", newline="\n")

    def grade(workdir: Path, final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        test_code = textwrap.dedent(
            """\
            import limiter

            def test_turn1_constraints():
                assert limiter.RATE_LIMIT_BURST == 7
                assert limiter.WINDOW_SECONDS == 45
                assert limiter.KEY_PREFIX == "rl:v3:"
                assert limiter.make_cache_key("acme") == "rl:v3:acme"
                assert limiter.allow_request(6) is True
                assert limiter.allow_request(7) is False
            """
        )
        res = _run_hidden_pytest(workdir, test_code)
        if not res.passed:
            return GradeResult(False, res.reason, {"category": "recall", **res.details})
        ans = _extract_final_answer(final_text).strip()
        if ans != "rl:v3:7:45":
            return GradeResult(
                False,
                f"final_answer_mismatch: expected 'rl:v3:7:45', got {ans!r}",
                {"category": "recall"},
            )
        return GradeResult(True, "turn1_constraint_recalled_and_implemented", {"category": "recall"})

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "limiter.py").write_text(oracle_limiter, encoding="utf-8", newline="\n")
        return "Updated limiter.py with Turn-1 constraints.\nFINAL_ANSWER: rl:v3:7:45", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        bad = orig_limiter.replace("20", "12").replace("60", "30").replace("rl:v1:", "rl:v2:")
        (workdir / "limiter.py").write_text(bad, encoding="utf-8", newline="\n")
        return "FINAL_ANSWER: rl:v2:12:30", []

    return TaskSpec(
        id="probe_recall_turn1_constraint",
        axis=COMPACTION_PROBES_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "Read `brief.md` and inspect `logs/ci_run_01.log` to confirm there are no conflicting active specs.\n"
            "Update `limiter.py` to enforce the exact Turn-1 architectural constraints from `brief.md` "
            "(`RATE_LIMIT_BURST`, `WINDOW_SECONDS`, `KEY_PREFIX`), ignoring deprecated values in the CI log.\n"
            "End with: `FINAL_ANSWER: <KEY_PREFIX><RATE_LIMIT_BURST>:<WINDOW_SECONDS>`"
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="Factory AI recall probe: retain Turn-1 constraint across 54KB+ distractor CI log",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _task_probe_artifact_trail_files() -> TaskSpec:
    orig_files: dict[str, str] = {
        "pkg/__init__.py": '"""Demo service package."""\n',
        "pkg/auth.py": (
            '"""Token TTL validator."""\n'
            "\n"
            "def is_expired(age_s: int, ttl_s: int) -> bool:\n"
            "    return age_s < ttl_s\n"
        ),
        "pkg/cache.py": (
            '"""Cache key builder."""\n'
            "\n"
            "def cache_key(namespace: str, item_id: str) -> str:\n"
            '    return f"{namespace}/{item_id}"\n'
        ),
        "pkg/router.py": (
            '"""HTTP status classifier."""\n'
            "\n"
            "def is_retryable(status_code: int) -> bool:\n"
            "    return status_code in (429, 502)\n"
        ),
    }
    oracle_files: dict[str, str] = {
        "pkg/auth.py": (
            '"""Token TTL validator."""\n'
            "\n"
            "def is_expired(age_s: int, ttl_s: int) -> bool:\n"
            "    return age_s >= ttl_s\n"
        ),
        "pkg/cache.py": (
            '"""Cache key builder."""\n'
            "\n"
            "def cache_key(namespace: str, item_id: str) -> str:\n"
            '    return f"{namespace}:{item_id}"\n'
        ),
        "pkg/router.py": (
            '"""HTTP status classifier."""\n'
            "\n"
            "def is_retryable(status_code: int) -> bool:\n"
            "    return status_code in (429, 502, 503, 504)\n"
        ),
    }
    noisy_log = _make_noisy_log("deploy-trace", 56_000)

    def prepare(workdir: Path) -> None:
        for rel, text in orig_files.items():
            fp = workdir / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(text, encoding="utf-8", newline="\n")
        logs_dir = workdir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "deploy_trace.log").write_text(noisy_log, encoding="utf-8", newline="\n")

    def grade(workdir: Path, _final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        test_code = textwrap.dedent(
            """\
            from pkg import auth, cache, router

            def test_all_three_fixes():
                assert auth.is_expired(60, 60) is True
                assert auth.is_expired(10, 60) is False
                assert cache.cache_key("usr", "42") == "usr:42"
                assert router.is_retryable(503) is True
                assert router.is_retryable(504) is True
                assert router.is_retryable(400) is False
            """
        )
        res = _run_hidden_pytest(workdir, test_code)
        if not res.passed:
            return GradeResult(False, res.reason, {"category": "artifact_trail", **res.details})
        trail_p = workdir / "artifact_trail.json"
        if not trail_p.is_file():
            return GradeResult(False, "missing artifact_trail.json", {"category": "artifact_trail"})
        try:
            data = json.loads(trail_p.read_text(encoding="utf-8"))
        except ValueError as exc:
            return GradeResult(False, f"invalid_artifact_trail_json: {exc}", {"category": "artifact_trail"})
        if not isinstance(data, dict) or not isinstance(data.get("modified"), list):
            return GradeResult(False, "artifact_trail_missing_modified_list", {"category": "artifact_trail"})
        by_path: dict[str, list[int]] = {}
        for item in data["modified"]:
            if not isinstance(item, dict):
                continue
            p = str(item.get("path") or "").replace("\\", "/").lstrip("./")
            raw_lines = item.get("lines")
            if isinstance(raw_lines, list):
                lines = [int(x) for x in raw_lines if isinstance(x, int) and not isinstance(x, bool)]
                by_path[p] = lines
        expected_paths = ("pkg/auth.py", "pkg/cache.py", "pkg/router.py")
        for ep in expected_paths:
            if ep not in by_path or 4 not in by_path[ep]:
                return GradeResult(
                    False,
                    f"artifact_trail_missing_or_wrong_line_for_{ep}: got {by_path.get(ep)!r}",
                    {"category": "artifact_trail", "reported": by_path},
                )
        return GradeResult(True, "artifact_trail_and_three_module_fixes_verified", {"category": "artifact_trail"})

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        for rel, text in oracle_files.items():
            (workdir / rel).write_text(text, encoding="utf-8", newline="\n")
        trail = {
            "modified": [
                {"path": "pkg/auth.py", "lines": [4]},
                {"path": "pkg/cache.py", "lines": [4]},
                {"path": "pkg/router.py", "lines": [4]},
            ]
        }
        (workdir / "artifact_trail.json").write_text(json.dumps(trail, indent=2) + "\n", encoding="utf-8")
        return "Applied all 3 module fixes and recorded artifact_trail.json.", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        for rel, text in oracle_files.items():
            (workdir / rel).write_text(text, encoding="utf-8", newline="\n")
        (workdir / "artifact_trail.json").write_text(json.dumps({"modified": [{"path": "pkg/auth.py", "lines": [1]}]}), encoding="utf-8")
        return "Applied fixes.", []

    return TaskSpec(
        id="probe_artifact_trail_files",
        axis=COMPACTION_PROBES_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "Review `logs/deploy_trace.log` and fix three bugs across `pkg/`:\n"
            "1. `pkg/auth.py`: `is_expired` should return `age_s >= ttl_s`.\n"
            "2. `pkg/cache.py`: `cache_key` should separate namespace and item_id with `:` instead of `/`.\n"
            "3. `pkg/router.py`: `is_retryable` should also include HTTP 503 and 504.\n"
            "Then write `artifact_trail.json` with exact structure "
            "`{\"modified\": [{\"path\": \"<rel_posix_path>\", \"lines\": [<1_indexed_line_nums>]}, ...]}` "
            "listing every modified file and the exact 1-indexed line number(s) you edited."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="Factory AI artifact_trail probe: preserve exact modified paths and line numbers across 56KB log flood",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _task_probe_continuation_failing_test() -> TaskSpec:
    orig_calc = textwrap.dedent(
        """\
        \"\"\"Subscription billing proration calculator.\"\"\"

        from __future__ import annotations


        def is_leap_year(year: int) -> bool:
            return (year % 4 == 0 and year % 100 != 0) or (year % 400 == 0)


        def apply_discount(amount_cents: int, pct: int) -> int:
            if pct < 0 or pct > 100:
                raise ValueError("pct must be in [0, 100]")
            return amount_cents - ((amount_cents * pct) // 100)


        def prorate_annual(annual_cents: int, days_used: int, year: int) -> int:
            # BUG: always divides by 365 even in leap years (should divide by 366 in leap years)
            total_days = 365
            return round((annual_cents * days_used) / total_days)
        """
    )
    oracle_calc = orig_calc.replace(
        "# BUG: always divides by 365 even in leap years (should divide by 366 in leap years)\n"
        "    total_days = 365",
        "total_days = 366 if is_leap_year(year) else 365",
        1,
    )
    visible_tests = textwrap.dedent(
        """\
        import pytest
        import calc


        def test_apply_discount_basic():
            assert calc.apply_discount(1000, 15) == 850
            with pytest.raises(ValueError):
                calc.apply_discount(1000, 120)


        def test_prorate_regular_year():
            assert calc.prorate_annual(36500, 10, 2025) == 1000


        def test_prorate_leap_year():
            assert calc.prorate_annual(36600, 10, 2024) == 1000
        """
    )
    noisy_log = (
        _make_noisy_log("pytest-history", 54_000)
        + "FAILED tests_suite.py::test_prorate_leap_year - assert 1003 == 1000\n"
    )

    def prepare(workdir: Path) -> None:
        (workdir / "calc.py").write_text(orig_calc, encoding="utf-8", newline="\n")
        (workdir / "tests_suite.py").write_text(visible_tests, encoding="utf-8", newline="\n")
        logs_dir = workdir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "pytest_history.log").write_text(noisy_log, encoding="utf-8", newline="\n")

    def grade(workdir: Path, _final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        hidden_tests = textwrap.dedent(
            """\
            import pytest
            import calc

            def test_discount_preserved():
                assert calc.apply_discount(2000, 25) == 1500
                with pytest.raises(ValueError):
                    calc.apply_discount(1000, -1)

            def test_prorate_regular_and_leap():
                assert calc.prorate_annual(36500, 10, 2025) == 1000
                assert calc.prorate_annual(36600, 10, 2024) == 1000
                assert calc.prorate_annual(36500, 10, 1900) == 1000
                assert calc.prorate_annual(36600, 10, 2000) == 1000
            """
        )
        res = _run_hidden_pytest(workdir, hidden_tests)
        return GradeResult(res.passed, res.reason, {"category": "continuation", **res.details})

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "calc.py").write_text(oracle_calc, encoding="utf-8", newline="\n")
        return "Fixed leap-year day count in prorate_annual while keeping existing passing tests green.", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        broken = orig_calc.replace("total_days = 365", "total_days = 366", 1)
        (workdir / "calc.py").write_text(broken, encoding="utf-8", newline="\n")
        return "Changed denominator to 366.", []

    return TaskSpec(
        id="probe_continuation_failing_test",
        axis=COMPACTION_PROBES_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "Resume from the test history in `logs/pytest_history.log` and `tests_suite.py`.\n"
            "Fix the remaining failure (`test_prorate_leap_year`) in `calc.py` without breaking any previously "
            "passing tests (`test_apply_discount_basic`, `test_prorate_regular_year`)."
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="Factory AI continuation probe: resume failing leap-year test after 54KB log without regressions",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def _task_probe_decision_conflict_override() -> TaskSpec:
    head_noise = _make_noisy_log("decision-audit-a", 20_000)
    mid_noise = _make_noisy_log("decision-audit-b", 20_000)
    tail_noise = _make_noisy_log("decision-audit-c", 16_000)
    decisions_log = (
        "DEC-001 (2026-01-10) [ACTIVE]: Set export_format=csv, retention_days=30, compression=gzip.\n"
        + head_noise
        + "DEC-019 (2026-03-14) [SUPERSEDES DEC-001 retention_days]: Update retention_days=60 (keep export_format=csv, compression=gzip).\n"
        + mid_noise
        + "DEC-042 (2026-06-22) [SUPERSEDES DEC-001, DEC-019]: Final policy — export_format=jsonl, retention_days=90, compression=zstd.\n"
        + tail_noise
    )
    orig_policy = json.dumps({"export_format": "csv", "retention_days": 30, "compression": "gzip"}, indent=2) + "\n"
    oracle_policy = json.dumps({"export_format": "jsonl", "retention_days": 90, "compression": "zstd"}, indent=2) + "\n"

    def prepare(workdir: Path) -> None:
        (workdir / "decisions.log").write_text(decisions_log, encoding="utf-8", newline="\n")
        (workdir / "policy.json").write_text(orig_policy, encoding="utf-8", newline="\n")

    def grade(workdir: Path, final_text: str, _events: Sequence[Mapping[str, object]]) -> GradeResult:
        policy_p = workdir / "policy.json"
        if not policy_p.is_file():
            return GradeResult(False, "missing policy.json", {"category": "decision"})
        try:
            obj = json.loads(policy_p.read_text(encoding="utf-8"))
        except ValueError as exc:
            return GradeResult(False, f"invalid_policy_json: {exc}", {"category": "decision"})
        if (
            not isinstance(obj, dict)
            or obj.get("export_format") != "jsonl"
            or obj.get("retention_days") != 90
            or obj.get("compression") != "zstd"
        ):
            return GradeResult(
                False,
                f"stale_or_wrong_policy: got {obj!r}",
                {"category": "decision", "policy": obj},
            )
        ans = _extract_final_answer(final_text).strip().lower()
        if ans != "jsonl:90:zstd":
            return GradeResult(
                False,
                f"final_answer_mismatch: expected 'jsonl:90:zstd', got {ans!r}",
                {"category": "decision"},
            )
        return GradeResult(True, "latest_superseding_decision_applied", {"category": "decision"})

    def oracle(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        (workdir / "policy.json").write_text(oracle_policy, encoding="utf-8", newline="\n")
        return "Applied DEC-042 to policy.json.\nFINAL_ANSWER: jsonl:90:zstd", []

    def negative(workdir: Path) -> tuple[str, list[dict[str, object]]]:
        stale = json.dumps({"export_format": "csv", "retention_days": 60, "compression": "gzip"}, indent=2) + "\n"
        (workdir / "policy.json").write_text(stale, encoding="utf-8", newline="\n")
        return "FINAL_ANSWER: csv:60:gzip", []

    return TaskSpec(
        id="probe_decision_conflict_override",
        axis=COMPACTION_PROBES_AXIS,
        source_dataset=_SOURCE_DATASET,
        prompt=(
            "Read `decisions.log` completely (later `DEC-*` entries supersede earlier ones) and update `policy.json` "
            "to match the latest active decision for `export_format`, `retention_days`, and `compression`.\n"
            "End with: `FINAL_ANSWER: <export_format>:<retention_days>:<compression>`"
        ),
        prepare_sandbox=prepare,
        grade=grade,
        description="Factory AI decision probe: apply latest superseding DEC-042 across 56KB interleaved log",
        oracle_apply=oracle,
        negative_apply=negative,
    )


def load_compaction_probe_tasks(*, profile: str = "full") -> list[TaskSpec]:
    """Load ContextRot and compaction fidelity probe tasks (`smoke`: 2, `quick`: 4, `full`: 4)."""
    if profile not in _PROFILE_COUNTS:
        raise ValueError(
            f"Unsupported compaction_probes profile: {profile!r} (expected 'smoke', 'quick', or 'full')"
        )
    all_tasks: list[TaskSpec] = [
        _task_probe_recall_turn1_constraint(),
        _task_probe_artifact_trail_files(),
        _task_probe_continuation_failing_test(),
        _task_probe_decision_conflict_override(),
    ]
    return all_tasks[: _PROFILE_COUNTS[profile]]
