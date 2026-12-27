"""Clean-subprocess startup & eager-loading guardrail with -X importtime culprit diagnosis.

Usage:
    python scripts/startup_probe.py --mode deterministic
    python scripts/startup_probe.py --mode timing [--runs 5]
    python scripts/startup_probe.py --init-baseline [--runs 5]
    python scripts/startup_probe.py --tighten [--runs 5]
"""

from __future__ import annotations

import argparse
import compileall
import json
import re
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from guard import DEFAULT_BASELINE_PATH, load_baseline, save_baseline

IMPORTTIME_RE = re.compile(r"^import time:\s+(\d+)\s+\|\s+(\d+)\s+\| (.*)$")


@dataclass(frozen=True)
class ProbeSpec:
    probe_id: str
    label: str
    eval_code: str
    cli_args: tuple[str, ...]
    forbidden_modules: tuple[str, ...]


DEFAULT_PROBES: tuple[ProbeSpec, ...] = (
    ProbeSpec(
        probe_id="import_penna",
        label="import penna",
        eval_code="import penna",
        cli_args=("-c", "import penna"),
        forbidden_modules=(
            "httpx",
            "rich",
            "prompt_toolkit",
            "pypdf",
            "playwright",
            "asyncio",
            "dotenv",
            "penna.cli",
            "penna.runtime",
            "penna.model",
            "penna.tools",
            "penna.context",
            "penna.permission",
            "penna.sandbox",
            "penna.trace",
            "penna.task",
        ),
    ),
    ProbeSpec(
        probe_id="penna_version",
        label="penna --version",
        eval_code=(
            "import io, contextlib, penna.cli\n"
            "with contextlib.redirect_stdout(io.StringIO()):\n"
            "    try:\n"
            "        penna.cli.main(['--version'])\n"
            "    except SystemExit:\n"
            "        pass\n"
        ),
        cli_args=("-m", "penna", "--version"),
        forbidden_modules=(
            "httpx",
            "rich",
            "prompt_toolkit",
            "pypdf",
            "playwright",
            "asyncio",
            "dotenv",
            "penna.runtime",
            "penna.model",
            "penna.tools",
            "penna.context",
            "penna.permission",
            "penna.sandbox",
            "penna.trace",
            "penna.task",
        ),
    ),
    ProbeSpec(
        probe_id="penna_help",
        label="penna --help",
        eval_code=(
            "import io, contextlib, penna.cli\n"
            "with contextlib.redirect_stdout(io.StringIO()):\n"
            "    try:\n"
            "        penna.cli.main(['--help'])\n"
            "    except SystemExit:\n"
            "        pass\n"
        ),
        cli_args=("-m", "penna", "--help"),
        forbidden_modules=(
            "httpx",
            "rich",
            "prompt_toolkit",
            "pypdf",
            "playwright",
            "asyncio",
            "dotenv",
            "penna.runtime",
            "penna.model",
            "penna.tools",
            "penna.context",
            "penna.permission",
            "penna.sandbox",
            "penna.trace",
            "penna.task",
        ),
    ),
    ProbeSpec(
        probe_id="import_cli_launch",
        label="import penna.cli.launch",
        eval_code="import penna.cli.launch",
        cli_args=("-c", "import penna.cli.launch"),
        forbidden_modules=(
            "httpx",
            "rich",
            "prompt_toolkit",
            "pypdf",
            "playwright",
            "asyncio",
            "dotenv",
            "penna.runtime",
            "penna.model",
            "penna.tools",
            "penna.context",
            "penna.permission",
            "penna.sandbox",
            "penna.trace",
            "penna.task",
        ),
    ),
    ProbeSpec(
        probe_id="import_cli_app",
        label="import penna.cli.app",
        eval_code="import penna.cli.app",
        cli_args=("-c", "import penna.cli.app"),
        forbidden_modules=(
            "httpx",
            "rich",
            "prompt_toolkit",
            "pypdf",
            "playwright",
            "asyncio",
            "dotenv",
            "penna.runtime",
            "penna.model",
            "penna.tools",
            "penna.context",
            "penna.permission",
            "penna.sandbox",
            "penna.trace",
            "penna.task",
        ),
    ),
    ProbeSpec(
        probe_id="import_cli_screen",
        label="import penna.cli.screen",
        eval_code="import penna.cli.screen",
        cli_args=("-c", "import penna.cli.screen"),
        forbidden_modules=(
            "httpx",
            "rich",
            "pypdf",
            "playwright",
            "dotenv",
            "penna.runtime",
            "penna.model",
            "penna.tools",
            "penna.permission",
            "penna.sandbox",
            "penna.trace",
            "penna.task",
        ),
    ),
    ProbeSpec(
        probe_id="penna_trace_help",
        label="penna trace --help",
        eval_code=(
            "import io, contextlib, penna.cli\n"
            "with contextlib.redirect_stdout(io.StringIO()):\n"
            "    try:\n"
            "        penna.cli.main(['trace', '--help'])\n"
            "    except SystemExit:\n"
            "        pass\n"
        ),
        cli_args=("-m", "penna", "trace", "--help"),
        forbidden_modules=(
            "prompt_toolkit",
            "pypdf",
            "playwright",
            "penna.permission",
            "penna.sandbox",
            "penna.task",
        ),
    ),
    ProbeSpec(
        probe_id="penna_acp_help",
        label="penna acp --help",
        eval_code=(
            "import io, contextlib, penna.cli\n"
            "with contextlib.redirect_stdout(io.StringIO()):\n"
            "    try:\n"
            "        penna.cli.main(['acp', '--help'])\n"
            "    except SystemExit:\n"
            "        pass\n"
        ),
        cli_args=("-m", "penna", "acp", "--help"),
        forbidden_modules=(
            "prompt_toolkit",
            "pypdf",
            "playwright",
        ),
    ),
)

PROBES_BY_ID: dict[str, ProbeSpec] = {p.probe_id: p for p in DEFAULT_PROBES}


@dataclass(frozen=True)
class DeterministicResult:
    probe_id: str
    total_modules: int
    penna_modules: tuple[str, ...]
    loaded_forbidden: tuple[str, ...]
    peak_kib: float


@dataclass(frozen=True)
class TimingResult:
    probe_id: str
    runs: int
    median_ms: float
    min_ms: float
    max_ms: float
    errors: int


@dataclass(frozen=True)
class ImportRow:
    module: str
    self_us: int
    cum_us: int
    chain: tuple[str, ...]


@dataclass(frozen=True)
class StartupBudget:
    probe_id: str
    label: str
    forbidden_modules: tuple[str, ...]
    max_total_modules: int
    max_penna_modules: int
    max_tracemalloc_kib: float
    max_median_ms: float
    known_penna_modules: tuple[str, ...]
    platform_max_tracemalloc_kib: tuple[tuple[str, float], ...] = ()


@dataclass
class ProbeFailure:
    probe_id: str
    label: str
    reasons: list[str] = field(default_factory=list)
    new_penna_modules: list[str] = field(default_factory=list)
    culprit_chains: list[str] = field(default_factory=list)
    top_hotspots: list[str] = field(default_factory=list)


def _str_tuple(raw: object, context: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise ValueError(f"{context}: expected list of strings")
    items: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"{context}: expected str element")
        items.append(item)
    return tuple(items)


def _num_float(raw: object, context: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{context}: expected number")
    return float(raw)


def _num_int(raw: object, context: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{context}: expected int")
    return raw


def _platform_float_pairs(raw: object, context: str) -> tuple[tuple[str, float], ...]:
    if not isinstance(raw, dict):
        raise ValueError(f"{context}: expected dict of platform -> float")
    items: list[tuple[str, float]] = []
    for key, val in sorted(raw.items()):
        if not isinstance(key, str) or not key:
            raise ValueError(f"{context}: expected non-empty str platform key")
        items.append((key, _num_float(val, f"{context}.{key}")))
    return tuple(items)


def effective_max_tracemalloc_kib(budget: StartupBudget, platform_key: str | None = None) -> float:
    """Return the tracemalloc ceiling for platform_key (defaults to sys.platform)."""
    key = sys.platform if platform_key is None else platform_key
    for plat, limit in budget.platform_max_tracemalloc_kib:
        if plat == key:
            return limit
    return budget.max_tracemalloc_kib


def parse_budgets(raw_map: dict[str, object]) -> dict[str, StartupBudget]:
    budgets: dict[str, StartupBudget] = {}
    for probe_id, entry in raw_map.items():
        if not isinstance(entry, dict):
            raise ValueError(f"startup_budgets.{probe_id}: expected dict")
        label = entry.get("label", probe_id)
        if not isinstance(label, str):
            raise ValueError(f"startup_budgets.{probe_id}.label: expected str")
        raw_plat = entry.get("platform_max_tracemalloc_kib")
        platform_kib = (
            _platform_float_pairs(raw_plat, f"startup_budgets.{probe_id}.platform_max_tracemalloc_kib")
            if raw_plat is not None
            else ()
        )
        budgets[probe_id] = StartupBudget(
            probe_id=probe_id,
            label=label,
            forbidden_modules=_str_tuple(
                entry.get("forbidden_modules", []), f"startup_budgets.{probe_id}.forbidden_modules"
            ),
            max_total_modules=_num_int(
                entry.get("max_total_modules", 0), f"startup_budgets.{probe_id}.max_total_modules"
            ),
            max_penna_modules=_num_int(
                entry.get("max_penna_modules", 0), f"startup_budgets.{probe_id}.max_penna_modules"
            ),
            max_tracemalloc_kib=_num_float(
                entry.get("max_tracemalloc_kib", 0.0),
                f"startup_budgets.{probe_id}.max_tracemalloc_kib",
            ),
            max_median_ms=_num_float(
                entry.get("max_median_ms", 0.0), f"startup_budgets.{probe_id}.max_median_ms"
            ),
            known_penna_modules=_str_tuple(
                entry.get("known_penna_modules", []),
                f"startup_budgets.{probe_id}.known_penna_modules",
            ),
            platform_max_tracemalloc_kib=platform_kib,
        )
    return budgets


def budget_to_json(b: StartupBudget) -> dict[str, object]:
    out: dict[str, object] = {
        "label": b.label,
        "forbidden_modules": list(b.forbidden_modules),
        "max_total_modules": b.max_total_modules,
        "max_penna_modules": b.max_penna_modules,
        "max_tracemalloc_kib": round(b.max_tracemalloc_kib, 1),
        "max_median_ms": round(b.max_median_ms, 1),
        "known_penna_modules": list(b.known_penna_modules),
    }
    if b.platform_max_tracemalloc_kib:
        out["platform_max_tracemalloc_kib"] = {
            key: round(val, 1) for key, val in sorted(b.platform_max_tracemalloc_kib)
        }
    return out


def warm_bytecode(root: Path = REPO_ROOT, specs: tuple[ProbeSpec, ...] = ()) -> None:
    """Pre-compile src/penna and probe dependency bytecode so tracemalloc excludes cold AST compilation."""
    pkg_dir = root / "src" / "penna"
    if pkg_dir.is_dir():
        compileall.compile_dir(pkg_dir, quiet=1)
    if not specs:
        return
    warmup_code = "\n".join(spec.eval_code for spec in specs)
    proc = subprocess.run(
        [sys.executable, "-c", warmup_code],
        cwd=str(root),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"startup probe bytecode warmup failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )


def measure_deterministic(
    spec: ProbeSpec,
    *,
    root: Path = REPO_ROOT,
    forbidden_override: tuple[str, ...] | None = None,
) -> DeterministicResult:
    forbidden = forbidden_override if forbidden_override is not None else spec.forbidden_modules
    wrapper = (
        "import json, sys, tracemalloc\n"
        "tracemalloc.start()\n"
        f"{spec.eval_code}\n"
        "_cur, peak = tracemalloc.get_traced_memory()\n"
        "mods = sorted(sys.modules.keys())\n"
        "penna_mods = [m for m in mods if m == 'penna' or m.startswith('penna.')]\n"
        f"forbidden = [f for f in {list(forbidden)!r} if f in sys.modules]\n"
        "print(json.dumps({'total': len(mods), 'penna': penna_mods, 'forbidden': forbidden, 'peak_kib': round(peak / 1024.0, 1)}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", wrapper],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"startup probe {spec.probe_id!r} failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError(f"startup probe {spec.probe_id!r} produced empty stdout")
    raw: object = json.loads(lines[-1])
    if not isinstance(raw, dict):
        raise RuntimeError(f"startup probe {spec.probe_id!r} returned non-object JSON")
    return DeterministicResult(
        probe_id=spec.probe_id,
        total_modules=_num_int(raw.get("total"), f"{spec.probe_id}.total"),
        penna_modules=_str_tuple(raw.get("penna"), f"{spec.probe_id}.penna"),
        loaded_forbidden=_str_tuple(raw.get("forbidden"), f"{spec.probe_id}.forbidden"),
        peak_kib=_num_float(raw.get("peak_kib"), f"{spec.probe_id}.peak_kib"),
    )


def measure_timings(
    specs: tuple[ProbeSpec, ...],
    *,
    root: Path = REPO_ROOT,
    runs: int = 5,
) -> dict[str, TimingResult]:
    samples: dict[str, list[float]] = {s.probe_id: [] for s in specs}
    errors: dict[str, int] = {s.probe_id: 0 for s in specs}
    for _ in range(runs):
        for spec in specs:
            t0 = time.perf_counter()
            proc = subprocess.run(
                [sys.executable, *spec.cli_args],
                cwd=str(root),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if proc.returncode != 0:
                errors[spec.probe_id] += 1
            samples[spec.probe_id].append(elapsed_ms)
    results: dict[str, TimingResult] = {}
    for spec in specs:
        vals = samples[spec.probe_id]
        results[spec.probe_id] = TimingResult(
            probe_id=spec.probe_id,
            runs=runs,
            median_ms=round(statistics.median(vals), 1),
            min_ms=round(min(vals), 1),
            max_ms=round(max(vals), 1),
            errors=errors[spec.probe_id],
        )
    return results


def parse_importtime(stderr_text: str) -> list[ImportRow]:
    raw_rows: list[tuple[int, int, int, str]] = []
    for line in stderr_text.splitlines():
        m = IMPORTTIME_RE.match(line)
        if not m:
            continue
        raw_mod = m.group(3)
        indent = len(raw_mod) - len(raw_mod.lstrip(" "))
        raw_rows.append((indent, int(m.group(1)), int(m.group(2)), raw_mod.strip()))

    n = len(raw_rows)
    parents: list[int | None] = [None] * n
    for i in range(n):
        ind_i = raw_rows[i][0]
        if ind_i == 0:
            continue
        for j in range(i + 1, n):
            if raw_rows[j][0] == ind_i - 2:
                parents[i] = j
                break

    out: list[ImportRow] = []
    for i, (_ind, self_us, cum_us, mod) in enumerate(raw_rows):
        chain = [mod]
        cur = parents[i]
        while cur is not None:
            chain.append(raw_rows[cur][3])
            cur = parents[cur]
        chain.reverse()
        out.append(ImportRow(module=mod, self_us=self_us, cum_us=cum_us, chain=tuple(chain)))
    return out


def diagnose_import_chains(
    spec: ProbeSpec,
    targets: list[str],
    *,
    root: Path = REPO_ROOT,
) -> tuple[list[str], list[str]]:
    proc = subprocess.run(
        [sys.executable, "-X", "importtime", *spec.cli_args],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    rows = parse_importtime(proc.stderr)
    by_mod: dict[str, ImportRow] = {}
    for row in rows:
        if row.module not in by_mod:
            by_mod[row.module] = row

    culprits: list[str] = []
    for target in targets:
        found = by_mod.get(target)
        if found is not None:
            culprits.append(f"{target} ({found.cum_us / 1000.0:.1f} ms): {' -> '.join(found.chain)}")
        else:
            culprits.append(f"{target}: loaded dynamically (not in top-level -X importtime tree)")

    top5 = sorted(rows, key=lambda r: r.cum_us, reverse=True)[:5]
    hotspots = [
        f"{r.cum_us / 1000.0:6.1f} ms (self {r.self_us / 1000.0:4.1f} ms): {' -> '.join(r.chain)}"
        for r in top5
    ]
    return culprits, hotspots


def _compute_budget(spec: ProbeSpec, det: DeterministicResult, timing: TimingResult) -> StartupBudget:
    return StartupBudget(
        probe_id=spec.probe_id,
        label=spec.label,
        forbidden_modules=spec.forbidden_modules,
        max_total_modules=det.total_modules + 10,
        max_penna_modules=len(det.penna_modules),
        max_tracemalloc_kib=round(max(det.peak_kib * 1.25, det.peak_kib + 250.0), 1),
        max_median_ms=round(max(timing.median_ms * 1.65, timing.median_ms + 80.0), 1),
        known_penna_modules=det.penna_modules,
    )


def tighten_budget(
    old: StartupBudget,
    fresh: StartupBudget,
    *,
    platform_key: str | None = None,
) -> tuple[StartupBudget, str | None]:
    """Tighten a budget downward, isolating per-platform tracemalloc overrides."""
    key = sys.platform if platform_key is None else platform_key
    new_penna_max = min(old.max_penna_modules, fresh.max_penna_modules)
    new_total_max = min(old.max_total_modules, fresh.max_total_modules)
    new_ms = min(old.max_median_ms, fresh.max_median_ms)
    new_known = (
        fresh.known_penna_modules
        if len(fresh.known_penna_modules) < len(old.known_penna_modules)
        else old.known_penna_modules
    )

    plat_map = dict(old.platform_max_tracemalloc_kib)
    old_kib = effective_max_tracemalloc_kib(old, key)
    if key in plat_map:
        new_kib = min(plat_map[key], fresh.max_tracemalloc_kib)
        plat_map[key] = new_kib
        new_base_kib = old.max_tracemalloc_kib
    else:
        new_kib = min(old.max_tracemalloc_kib, fresh.max_tracemalloc_kib)
        new_base_kib = new_kib
    new_plat_pairs = tuple(sorted(plat_map.items()))

    if (new_penna_max, new_total_max, new_kib, new_ms, len(new_known)) == (
        old.max_penna_modules,
        old.max_total_modules,
        old_kib,
        old.max_median_ms,
        len(old.known_penna_modules),
    ):
        return old, None

    change = (
        f"{old.probe_id}: penna {old.max_penna_modules}->{new_penna_max}, "
        f"mods {old.max_total_modules}->{new_total_max}, "
        f"peak({key}) {old_kib}->{new_kib} KiB, ms {old.max_median_ms}->{new_ms}"
    )
    updated = StartupBudget(
        probe_id=old.probe_id,
        label=old.label,
        forbidden_modules=old.forbidden_modules,
        max_total_modules=new_total_max,
        max_penna_modules=new_penna_max,
        max_tracemalloc_kib=new_base_kib,
        max_median_ms=new_ms,
        known_penna_modules=new_known,
        platform_max_tracemalloc_kib=new_plat_pairs,
    )
    return updated, change


def run_startup_checks(
    root: Path,
    budgets: dict[str, StartupBudget],
    *,
    mode: str = "deterministic",
    runs: int = 5,
    probe_ids: list[str] | None = None,
    platform_key: str | None = None,
) -> tuple[list[DeterministicResult], dict[str, TimingResult], list[ProbeFailure]]:
    selected_ids = probe_ids if probe_ids else list(budgets.keys())
    specs: list[ProbeSpec] = []
    for pid in selected_ids:
        spec = PROBES_BY_ID.get(pid)
        if spec is None:
            raise ValueError(f"unknown probe id: {pid!r}")
        specs.append(spec)

    warm_bytecode(root, tuple(specs))

    with ThreadPoolExecutor(max_workers=min(4, max(1, len(specs)))) as pool:
        futs = [
            pool.submit(
                measure_deterministic,
                spec,
                root=root,
                forbidden_override=budgets[spec.probe_id].forbidden_modules,
            )
            for spec in specs
        ]
        det_results = [f.result() for f in futs]

    timings: dict[str, TimingResult] = {}
    if mode == "timing":
        timings = measure_timings(tuple(specs), root=root, runs=runs)

    failures: list[ProbeFailure] = []
    for spec, det in zip(specs, det_results, strict=True):
        budget = budgets[spec.probe_id]
        reasons: list[str] = []
        diag_targets: list[str] = []

        if det.loaded_forbidden:
            reasons.append(f"forbidden heavy modules eagerly loaded: {', '.join(det.loaded_forbidden)}")
            diag_targets.extend(det.loaded_forbidden)

        if det.total_modules > budget.max_total_modules:
            reasons.append(
                f"total loaded modules {det.total_modules} > budget {budget.max_total_modules}"
            )

        known_set = set(budget.known_penna_modules)
        new_penna = sorted(set(det.penna_modules) - known_set)
        if len(det.penna_modules) > budget.max_penna_modules:
            reasons.append(
                f"penna modules {len(det.penna_modules)} > budget {budget.max_penna_modules}"
            )
            diag_targets.extend(new_penna[:6])

        max_kib = effective_max_tracemalloc_kib(budget, platform_key)
        if det.peak_kib > max_kib:
            reasons.append(
                f"peak tracemalloc {det.peak_kib:.1f} KiB > budget {max_kib:.1f} KiB"
            )

        t_res = timings.get(spec.probe_id)
        if t_res is not None:
            if t_res.errors > 0:
                reasons.append(f"subprocess returned non-zero in {t_res.errors}/{t_res.runs} runs")
            if t_res.median_ms > budget.max_median_ms:
                reasons.append(
                    f"cold wall-clock median {t_res.median_ms:.1f} ms "
                    f"(range {t_res.min_ms:.1f}..{t_res.max_ms:.1f} ms, {t_res.runs} runs) "
                    f"> budget {budget.max_median_ms:.1f} ms"
                )

        if reasons:
            culprits, hotspots = diagnose_import_chains(spec, diag_targets, root=root)
            failures.append(
                ProbeFailure(
                    probe_id=spec.probe_id,
                    label=spec.label,
                    reasons=reasons,
                    new_penna_modules=new_penna,
                    culprit_chains=culprits,
                    top_hotspots=hotspots,
                )
            )

    return det_results, timings, failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clean-subprocess startup & eager-loading guardrail.")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root path")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE_PATH, help="Baseline JSON path")
    parser.add_argument(
        "--mode",
        choices=("deterministic", "timing"),
        default="deterministic",
        help="deterministic (fast, zero jitter) or timing (adds interleaved cold runs)",
    )
    parser.add_argument("--runs", type=int, default=5, help="Interleaved runs for timing/init mode")
    parser.add_argument("--probe", action="append", dest="probes", help="Limit to specific probe_id")
    parser.add_argument("--init-baseline", action="store_true", help="Measure and save startup_budgets")
    parser.add_argument("--tighten", action="store_true", help="Tighten startup budgets when improved")
    args = parser.parse_args(argv)

    root: Path = args.root.resolve()
    baseline_path: Path = args.baseline.resolve()
    baseline = load_baseline(baseline_path)

    if args.init_baseline:
        warm_bytecode(root, DEFAULT_PROBES)
        with ThreadPoolExecutor(max_workers=4) as pool:
            dets = list(pool.map(lambda s: measure_deterministic(s, root=root), DEFAULT_PROBES))
        timings = measure_timings(DEFAULT_PROBES, root=root, runs=args.runs)
        out_map: dict[str, object] = {}
        for spec, det in zip(DEFAULT_PROBES, dets, strict=True):
            budget = _compute_budget(spec, det, timings[spec.probe_id])
            out_map[spec.probe_id] = budget_to_json(budget)
            t = timings[spec.probe_id]
            print(
                f"  init {spec.probe_id:20s}: mods={det.total_modules:3d} (penna={len(det.penna_modules):3d}), "
                f"peak={det.peak_kib:7.1f} KiB, median={t.median_ms:5.1f} ms ({t.min_ms:.1f}..{t.max_ms:.1f})"
            )
        baseline.startup_budgets = out_map
        save_baseline(baseline_path, baseline)
        print(f"startup_probe: saved {len(out_map)} startup budgets to {baseline_path}")
        return 0

    budgets = parse_budgets(baseline.startup_budgets)
    if not budgets:
        print("startup_probe: FAILED — startup_budgets missing from baseline. Run --init-baseline.")
        return 1

    if args.tighten:
        warm_bytecode(root, DEFAULT_PROBES)
        with ThreadPoolExecutor(max_workers=4) as pool:
            dets = list(pool.map(lambda s: measure_deterministic(s, root=root), DEFAULT_PROBES))
        timings = measure_timings(DEFAULT_PROBES, root=root, runs=args.runs)
        changes: list[str] = []
        updated_map = dict(baseline.startup_budgets)
        for spec, det in zip(DEFAULT_PROBES, dets, strict=True):
            old = budgets.get(spec.probe_id)
            if old is None:
                continue
            fresh = _compute_budget(spec, det, timings[spec.probe_id])
            updated, change = tighten_budget(old, fresh)
            if change is not None:
                changes.append(change)
                updated_map[spec.probe_id] = budget_to_json(updated)
        if changes:
            baseline.startup_budgets = updated_map
            save_baseline(baseline_path, baseline)
            print("startup_probe: tightened budgets:")
            for c in changes:
                print(f"  - {c}")
        else:
            print("startup_probe: budgets are already tight.")
        return 0

    det_results, timings, failures = run_startup_checks(
        root, budgets, mode=args.mode, runs=args.runs, probe_ids=args.probes
    )
    if not failures:
        summary_parts: list[str] = []
        for det in det_results:
            t_res = timings.get(det.probe_id)
            t_str = f", {t_res.median_ms:.1f}ms" if t_res is not None else ""
            summary_parts.append(f"{det.probe_id}={len(det.penna_modules)}/{det.total_modules}mods{t_str}")
        print(f"startup_probe ({args.mode}): OK — {len(det_results)} probes passed")
        for item in summary_parts:
            print(f"  - {item}")
        return 0

    print(f"startup_probe ({args.mode}): FAILED ({len(failures)} probe(s) breached startup budget)")
    for fail in failures:
        print(f"\n  [{fail.probe_id}] {fail.label}")
        for reason in fail.reasons:
            print(f"    breach: {reason}")
        if fail.new_penna_modules:
            print(f"    new penna modules (+{len(fail.new_penna_modules)}): {', '.join(fail.new_penna_modules[:12])}")
        if fail.culprit_chains:
            print("    culprit import chains (-X importtime):")
            for c in fail.culprit_chains:
                print(f"      {c}")
        if fail.top_hotspots:
            print("    top 5 cumulative import hotspots:")
            for h in fail.top_hotspots:
                print(f"      {h}")
        print("    fix: defer the heavy import inside the function that uses it or move constants to penna.config.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
