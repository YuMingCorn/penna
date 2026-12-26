"""Bootstrap and verify the local environment for Penna benchmarks.

Installs benchmark grading dependencies, optionally downloads datasets and the
peer `mcode` CLI, and runs idempotent readiness checks (including an optional
live OpenAI-compatible model endpoint probe).
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import importlib.util
import json
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

BENCH_ROOT = Path(__file__).resolve().parent
REPO_ROOT = BENCH_ROOT.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.bench_config import (  # noqa: E402
    BenchConfig,
    ConfigScalar,
    clear_config_file,
    format_config_table,
    load_effective_config,
    save_config_file,
)
from benchmarks.core.ephemeral_env import (  # noqa: E402
    clean_ephemeral_tools,
    format_dependency_catalog,
)
from benchmarks.runners import probe_endpoint as _probe_runner_endpoint  # noqa: E402

CACHE_ROOT = BENCH_ROOT / ".cache"
TOOLS_ROOT = BENCH_ROOT / ".tools"
REQUIREMENTS_PATH = BENCH_ROOT / "requirements.txt"
FETCH_SCRIPT = BENCH_ROOT / "fetch_datasets.py"
MCODE_CLI_JS = TOOLS_ROOT / "node_modules" / "@minimax-ai" / "code" / "cli.js"
MCODE_BIN = TOOLS_ROOT / "node_modules" / ".bin" / ("mcode.cmd" if sys.platform == "win32" else "mcode")
SCICODE_H5_EXPECTED_BYTES = 1_049_345_865

CORE_PACKAGES: tuple[str, ...] = (
    "pytest",
    "numpy",
    "scipy",
    "h5py",
    "sympy",
    "matplotlib",
    "pandas",
    "syllapy",
)


@dataclass(frozen=True)
class CheckItem:
    """Single environment readiness check result."""

    name: str
    ok: bool
    detail: str
    required: bool = True
    fix_hint: str = ""


def _fmt_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def _find_docker_executable() -> str | None:
    found = shutil.which("docker")
    if found:
        return found
    if sys.platform == "win32":
        candidate = Path(r"C:\Program Files\Docker\Docker\resources\bin\docker.exe")
        if candidate.is_file():
            return str(candidate)
    return None


def _is_mcode_installed() -> tuple[bool, str]:
    node = shutil.which("node")
    if MCODE_CLI_JS.is_file() and node:
        return True, f"local ({MCODE_CLI_JS.relative_to(REPO_ROOT).as_posix()})"
    if MCODE_BIN.is_file():
        return True, f"local ({MCODE_BIN.relative_to(REPO_ROOT).as_posix()})"
    global_mcode = shutil.which("mcode")
    if global_mcode:
        return True, f"PATH ({global_mcode})"
    return False, "not installed"


def install_deps(requirements: Path = REQUIREMENTS_PATH) -> bool:
    """Install benchmark Python dependencies idempotently via uv or pip."""
    if not requirements.is_file():
        print(f"[error] requirements file not found: {requirements}", file=sys.stderr)
        return False

    uv_bin = shutil.which("uv")
    if uv_bin:
        cmd = [uv_bin, "pip", "install", "--python", sys.executable, "-r", str(requirements)]
        print(f"[setup] running: {' '.join(cmd)}", flush=True)
        proc = subprocess.run(cmd, check=False)
        if proc.returncode == 0:
            return True
        print("[setup] uv pip install failed; falling back to python -m pip install", flush=True)

    pip_cmd = [sys.executable, "-m", "pip", "install", "-r", str(requirements)]
    print(f"[setup] running: {' '.join(pip_cmd)}", flush=True)
    proc = subprocess.run(pip_cmd, check=False)
    return proc.returncode == 0


def install_mcode(*, non_fatal_if_no_npm: bool = False) -> bool:
    """Idempotently install @minimax-ai/code into benchmarks/.tools/."""
    installed, detail = _is_mcode_installed()
    if installed:
        print(f"[setup] mcode already available: {detail}", flush=True)
        return True

    npm_bin = shutil.which("npm")
    if not npm_bin:
        msg = (
            "[setup] npm not found on PATH; cannot install @minimax-ai/code (mcode). "
            "Install Node.js 18+ or skip mcode and run --harnesses raw,minimal,penna."
        )
        if non_fatal_if_no_npm:
            print(msg, flush=True)
            return True
        print(msg, file=sys.stderr)
        return False

    TOOLS_ROOT.mkdir(parents=True, exist_ok=True)
    cmd = [npm_bin, "install", "--prefix", str(TOOLS_ROOT), "@minimax-ai/code"]
    print(f"[setup] running: {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, check=False)
    return proc.returncode == 0


def run_fetch(*, track: str, with_scicode_h5: bool, full_workspace: bool = False) -> bool:
    """Invoke benchmarks/fetch_datasets.py for the requested dataset track."""
    if track == "security":
        print(
            "[setup] security track uses built-in offline AgentDojo + IPI suites; no download required.",
            flush=True,
        )
        return True
    if not FETCH_SCRIPT.is_file():
        print(f"[error] fetch script not found: {FETCH_SCRIPT}", file=sys.stderr)
        return False
    cmd = [sys.executable, str(FETCH_SCRIPT), "--track", track]
    if with_scicode_h5:
        cmd.append("--with-scicode-h5")
    if full_workspace:
        cmd.append("--full-workspace")
    print(f"[setup] running: {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, check=False)
    return proc.returncode == 0


def probe_endpoint(
    base_url: str,
    model: str = "",
    api_key: str = "local",
    timeout_s: float = 15.0,
) -> tuple[bool, str, float]:
    """Probe an OpenAI-compatible server via the shared runner prober and report latency in ms."""
    t0 = time.perf_counter()
    ok, detail = _probe_runner_endpoint(
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout_s=timeout_s,
    )
    return ok, detail, (time.perf_counter() - t0) * 1000.0


def _check_runtime() -> list[CheckItem]:
    items: list[CheckItem] = []

    py_ok = sys.version_info >= (3, 11)
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    items.append(
        CheckItem(
            name="python",
            ok=py_ok,
            detail=f"{py_ver} ({sys.executable})",
            required=True,
            fix_hint="Install Python 3.11+ and run `uv sync --group dev`.",
        )
    )

    try:
        penna_mod = importlib.import_module("penna")
        penna_ver = str(getattr(penna_mod, "__version__", "unknown"))
        items.append(CheckItem(name="penna", ok=True, detail=f"v{penna_ver}", required=True))
    except ImportError as err:
        items.append(
            CheckItem(
                name="penna",
                ok=False,
                detail=f"import failed ({err})",
                required=True,
                fix_hint="Run `uv sync --group dev` from the repository root.",
            )
        )

    git_bin = shutil.which("git")
    items.append(
        CheckItem(
            name="git",
            ok=git_bin is not None,
            detail=git_bin or "not found on PATH",
            required=True,
            fix_hint="Install git and ensure it is on PATH.",
        )
    )
    return items


def _check_core_packages() -> list[CheckItem]:
    items: list[CheckItem] = []
    for pkg in CORE_PACKAGES:
        spec = importlib.util.find_spec(pkg)
        if spec is None:
            items.append(
                CheckItem(
                    name=f"pkg:{pkg}",
                    ok=False,
                    detail="not installed",
                    required=True,
                    fix_hint="uv run python benchmarks/setup_env.py --install-deps",
                )
            )
            continue
        try:
            ver = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            ver = "installed"
        items.append(CheckItem(name=f"pkg:{pkg}", ok=True, detail=ver, required=True))
    return items


def _check_optional_tools() -> list[CheckItem]:
    items: list[CheckItem] = []

    node_bin = shutil.which("node")
    npm_bin = shutil.which("npm")
    node_ok = bool(node_bin and npm_bin)
    node_detail = f"node={node_bin}, npm={npm_bin}" if node_ok else "node or npm not on PATH"
    items.append(
        CheckItem(
            name="tool:node/npm",
            ok=node_ok,
            detail=node_detail,
            required=False,
            fix_hint="Install Node.js 18+ only if you plan to compare against mcode.",
        )
    )

    mcode_ok, mcode_detail = _is_mcode_installed()
    items.append(
        CheckItem(
            name="tool:mcode",
            ok=mcode_ok,
            detail=mcode_detail,
            required=False,
            fix_hint="uv run python benchmarks/setup_env.py --install-mcode",
        )
    )

    docker_bin = _find_docker_executable()
    items.append(
        CheckItem(
            name="tool:docker",
            ok=docker_bin is not None,
            detail=docker_bin or "not found",
            required=False,
            fix_hint="Install Docker only if you plan to run Harbor Terminal-Bench.",
        )
    )

    harbor_bin = shutil.which("harbor")
    items.append(
        CheckItem(
            name="tool:harbor",
            ok=harbor_bin is not None,
            detail=harbor_bin or "not found",
            required=False,
            fix_hint="uv tool install harbor",
        )
    )
    return items


def _nonempty_file(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _check_datasets(
    cache: Path = CACHE_ROOT,
    *,
    track: str = "all",
    require_scicode_h5: bool = False,
) -> list[CheckItem]:
    items: list[CheckItem] = []
    require_aa = track in ("all", "aa")
    require_ws = track in ("all", "workspace")
    require_harness = track in ("all", "harness")
    require_open = track in ("all", "open")
    require_security = track in ("all", "security")

    lcb_file = cache / "aa" / "livecodebench" / "test6.jsonl"
    items.append(
        CheckItem(
            name="data:aa/livecodebench",
            ok=_nonempty_file(lcb_file),
            detail=_fmt_mb(lcb_file.stat().st_size) if _nonempty_file(lcb_file) else "missing",
            required=require_aa,
            fix_hint="uv run python benchmarks/setup_env.py --fetch aa",
        )
    )

    scicode_test = cache / "aa" / "scicode" / "problems_test.jsonl"
    scicode_dev = cache / "aa" / "scicode" / "problems_dev.jsonl"
    scicode_ok = _nonempty_file(scicode_test) and _nonempty_file(scicode_dev)
    items.append(
        CheckItem(
            name="data:aa/scicode",
            ok=scicode_ok,
            detail="problems_test + problems_dev present" if scicode_ok else "missing",
            required=require_aa,
            fix_hint="uv run python benchmarks/setup_env.py --fetch aa",
        )
    )

    h5_file = cache / "aa" / "scicode" / "test_data.h5"
    if _nonempty_file(h5_file):
        h5_size = h5_file.stat().st_size
        size_note = "verified size" if h5_size == SCICODE_H5_EXPECTED_BYTES else f"unexpected size {h5_size} B"
        h5_ok = h5_size == SCICODE_H5_EXPECTED_BYTES
        h5_detail = f"{_fmt_mb(h5_size)} ({size_note})"
    else:
        h5_ok = False
        h5_detail = "missing (~1.05 GB; needed to grade SciCode)"
    items.append(
        CheckItem(
            name="data:aa/scicode/test_data.h5",
            ok=h5_ok,
            detail=h5_detail,
            required=require_scicode_h5,
            fix_hint="uv run python benchmarks/setup_env.py --fetch aa --with-scicode-h5",
        )
    )

    aime_file = cache / "aa" / "aime25" / "test.jsonl"
    items.append(
        CheckItem(
            name="data:aa/aime25",
            ok=_nonempty_file(aime_file),
            detail=_fmt_mb(aime_file.stat().st_size) if _nonempty_file(aime_file) else "missing",
            required=require_aa,
            fix_hint="uv run python benchmarks/setup_env.py --fetch aa",
        )
    )

    ifbench_file = cache / "aa" / "ifbench" / "IFBench_test.jsonl"
    items.append(
        CheckItem(
            name="data:aa/ifbench",
            ok=_nonempty_file(ifbench_file),
            detail=_fmt_mb(ifbench_file.stat().st_size) if _nonempty_file(ifbench_file) else "missing",
            required=require_aa,
            fix_hint="uv run python benchmarks/setup_env.py --fetch aa",
        )
    )

    gpqa_file = cache / "aa" / "gpqa" / "gpqa_diamond.csv"
    gpqa_ok = _nonempty_file(gpqa_file)
    items.append(
        CheckItem(
            name="data:aa/gpqa",
            ok=gpqa_ok,
            detail=_fmt_mb(gpqa_file.stat().st_size) if gpqa_ok else "optional (set HF_TOKEN to fetch)",
            required=False,
            fix_hint="Export HF_TOKEN and run `uv run python benchmarks/fetch_datasets.py --track aa`.",
        )
    )

    aider_dir = cache / "aider_polyglot" / "python" / "exercises" / "practice"
    aider_count = sum(1 for p in aider_dir.iterdir() if p.is_dir()) if aider_dir.is_dir() else 0
    items.append(
        CheckItem(
            name="data:workspace/aider_polyglot",
            ok=aider_count > 0,
            detail=f"{aider_count} exercises" if aider_count > 0 else "missing",
            required=require_ws,
            fix_hint="uv run python benchmarks/setup_env.py --fetch workspace",
        )
    )

    dabench_q = cache / "dabench" / "da-dev-questions.jsonl"
    dabench_l = cache / "dabench" / "da-dev-labels.jsonl"
    dabench_tables = cache / "dabench" / "da-dev-tables"
    csv_files = {p.name for p in dabench_tables.glob("*.csv")} if dabench_tables.is_dir() else set()
    dabench_needed: set[str] = set()
    if _nonempty_file(dabench_q):
        try:
            for ln in dabench_q.read_text("utf-8").splitlines():
                if not ln.strip():
                    continue
                fn = str(json.loads(ln).get("file_name") or "").strip()
                if fn:
                    dabench_needed.add(fn)
        except (OSError, json.JSONDecodeError):
            dabench_needed = set()
    csv_count = len(csv_files & dabench_needed) if dabench_needed else len(csv_files)
    csv_total = len(dabench_needed) if dabench_needed else 52
    dabench_ok = _nonempty_file(dabench_q) and _nonempty_file(dabench_l) and csv_count > 0
    items.append(
        CheckItem(
            name="data:workspace/dabench",
            ok=dabench_ok,
            detail=f"questions + labels ({csv_count}/{csv_total} CSVs)" if dabench_ok else "missing",
            required=require_ws,
            fix_hint="uv run python benchmarks/setup_env.py --fetch workspace --full-workspace",
        )
    )

    dabstep_dev = cache / "dabstep" / "data" / "tasks" / "dev.jsonl"
    dabstep_ctx = cache / "dabstep" / "data" / "context"
    dabstep_ok = _nonempty_file(dabstep_dev) and dabstep_ctx.is_dir() and any(dabstep_ctx.iterdir())
    items.append(
        CheckItem(
            name="data:workspace/dabstep",
            ok=dabstep_ok,
            detail="dev.jsonl + context present" if dabstep_ok else "missing",
            required=require_ws,
            fix_hint="uv run python benchmarks/setup_env.py --fetch workspace",
        )
    )

    repoqa_dir = cache / "repoqa"
    repoqa_files = sorted(repoqa_dir.glob("*.json.gz")) if repoqa_dir.is_dir() else []
    repoqa_ok = any(_nonempty_file(p) for p in repoqa_files)
    items.append(
        CheckItem(
            name="data:workspace/repoqa",
            ok=repoqa_ok,
            detail=_fmt_mb(repoqa_files[0].stat().st_size) if repoqa_ok else "missing",
            required=require_ws,
            fix_hint="uv run python benchmarks/setup_env.py --fetch workspace",
        )
    )

    fb_jsonl = cache / "financebench" / "financebench_open_source.jsonl"
    fb_pdfs = cache / "financebench" / "pdfs"
    pdf_files = {p.stem for p in fb_pdfs.glob("*.pdf")} if fb_pdfs.is_dir() else set()
    numeric_doc_names: set[str] = set()
    if _nonempty_file(fb_jsonl):
        try:
            for ln in fb_jsonl.read_text("utf-8").splitlines():
                if not ln.strip():
                    continue
                row = json.loads(ln)
                qtype = str(row.get("question_type") or "").lower()
                doc = str(row.get("doc_name") or "").strip()
                if doc and ("metrics" in qtype or "numeric" in qtype) and any(ch.isdigit() for ch in str(row.get("answer", ""))):
                    numeric_doc_names.add(doc)
        except (OSError, json.JSONDecodeError):
            numeric_doc_names = set()
    pdf_count = len(pdf_files & numeric_doc_names) if numeric_doc_names else len(pdf_files)
    pdf_total = len(numeric_doc_names) if numeric_doc_names else 44
    fb_ok = _nonempty_file(fb_jsonl) and pdf_count > 0
    items.append(
        CheckItem(
            name="data:workspace/financebench",
            ok=fb_ok,
            detail=f"jsonl + {pdf_count}/{pdf_total} numeric PDFs" if fb_ok else "missing",
            required=require_ws,
            fix_hint="uv run python benchmarks/setup_env.py --fetch workspace --full-workspace",
        )
    )

    bfcl_irr = cache / "bfcl" / "BFCL_v3_irrelevance.json"
    bfcl_mt = cache / "bfcl" / "BFCL_v3_multi_turn_base.json"
    bfcl_ok = _nonempty_file(bfcl_irr) and _nonempty_file(bfcl_mt)
    items.append(
        CheckItem(
            name="data:workspace/bfcl",
            ok=bfcl_ok,
            detail="irrelevance + multi_turn_base present" if bfcl_ok else "missing",
            required=require_ws,
            fix_hint="uv run python benchmarks/setup_env.py --fetch workspace",
        )
    )

    locomo_file = cache / "locomo" / "locomo10.json"
    items.append(
        CheckItem(
            name="data:harness/locomo",
            ok=_nonempty_file(locomo_file),
            detail=_fmt_mb(locomo_file.stat().st_size) if _nonempty_file(locomo_file) else "missing",
            required=require_harness,
            fix_hint="uv run python benchmarks/setup_env.py --fetch harness",
        )
    )

    longmem_file = cache / "longmemeval" / "longmemeval_s_cleaned.json"
    items.append(
        CheckItem(
            name="data:harness/longmemeval",
            ok=_nonempty_file(longmem_file),
            detail=_fmt_mb(longmem_file.stat().st_size) if _nonempty_file(longmem_file) else "optional",
            required=False,
            fix_hint="uv run python benchmarks/fetch_datasets.py --datasets longmemeval",
        )
    )

    bfcl_v4_mem = cache / "bfcl_v4" / "BFCL_v4_memory.json"
    bfcl_v4_irr = cache / "bfcl_v4" / "BFCL_v4_irrelevance.json"
    bfcl_v4_ok = _nonempty_file(bfcl_v4_mem) and _nonempty_file(bfcl_v4_irr)
    items.append(
        CheckItem(
            name="data:open/bfcl_v4",
            ok=bfcl_v4_ok,
            detail="memory + irrelevance present" if bfcl_v4_ok else "missing",
            required=require_open,
            fix_hint="uv run python benchmarks/setup_env.py --fetch open",
        )
    )

    tau_retail = cache / "tau_bench" / "retail" / "tasks_test.py"
    items.append(
        CheckItem(
            name="data:open/tau_bench",
            ok=_nonempty_file(tau_retail),
            detail="retail domain present" if _nonempty_file(tau_retail) else "missing",
            required=require_open,
            fix_hint="uv run python benchmarks/setup_env.py --fetch open",
        )
    )

    canitedit_file = cache / "canitedit" / "canitedit.jsonl"
    items.append(
        CheckItem(
            name="data:open/canitedit",
            ok=_nonempty_file(canitedit_file),
            detail=_fmt_mb(canitedit_file.stat().st_size) if _nonempty_file(canitedit_file) else "optional",
            required=False,
            fix_hint="uv run python benchmarks/fetch_datasets.py --datasets canitedit",
        )
    )

    refactor_file = cache / "refactorbench" / "refactorbench.jsonl"
    items.append(
        CheckItem(
            name="data:open/refactorbench",
            ok=_nonempty_file(refactor_file),
            detail=_fmt_mb(refactor_file.stat().st_size) if _nonempty_file(refactor_file) else "optional",
            required=False,
            fix_hint="uv run python benchmarks/fetch_datasets.py --datasets refactorbench",
        )
    )

    items.append(
        CheckItem(
            name="data:security/builtin",
            ok=True,
            detail="built-in offline AgentDojo + IPI canary suite (zero downloads)",
            required=require_security,
        )
    )

    return items


def run_checks(
    *,
    track: str = "all",
    require_scicode_h5: bool = False,
    base_url: str = "",
    model: str = "",
    api_key: str = "local",
    timeout_s: float = 15.0,
) -> list[CheckItem]:
    """Run all readiness checks and return structured CheckItem results."""
    items: list[CheckItem] = []
    items.extend(_check_runtime())
    items.extend(_check_core_packages())
    items.extend(_check_optional_tools())
    items.extend(_check_datasets(CACHE_ROOT, track=track, require_scicode_h5=require_scicode_h5))

    if base_url.strip():
        ok, detail, latency_ms = probe_endpoint(
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout_s=timeout_s,
        )
        items.append(
            CheckItem(
                name="endpoint:live",
                ok=ok,
                detail=f"{detail} ({latency_ms:.0f} ms)",
                required=True,
                fix_hint="Verify --base-url, --model, --api-key, and confirm the model server is listening.",
            )
        )
    return items


def print_report(items: list[CheckItem]) -> bool:
    """Print an aligned readiness summary table and return True if all required checks pass."""
    name_width = max((len(item.name) for item in items), default=12) + 2
    header = f"{'STATUS':<8} {'CHECK':<{name_width}} DETAIL"
    print(header)
    print("-" * max(len(header), 76))
    for item in items:
        if item.ok:
            status = "PASS"
        elif item.required:
            status = "FAIL"
        else:
            status = "OPT"
        print(f"{status:<8} {item.name:<{name_width}} {item.detail}")

    failed_required = [item for item in items if item.required and not item.ok]
    missing_optional = [item for item in items if not item.required and not item.ok]
    passed = sum(1 for item in items if item.ok)

    print("-" * max(len(header), 76))
    print(
        f"Summary: {passed}/{len(items)} checks passed; "
        f"{len(failed_required)} required failing; {len(missing_optional)} optional missing."
    )

    if failed_required:
        seen_hints: list[str] = []
        for item in failed_required:
            if item.fix_hint and item.fix_hint not in seen_hints:
                seen_hints.append(item.fix_hint)
        if seen_hints:
            print("\nFix hints:")
            for hint in seen_hints:
                print(f"  - {hint}")
        return False
    return True


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Bootstrap and verify the local environment for Penna benchmarks.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run readiness checks without modifying anything (default when no action flag is given).",
    )
    parser.add_argument(
        "--install-deps",
        action="store_true",
        help="Install benchmarks/requirements.txt into the active Python environment.",
    )
    parser.add_argument(
        "--install-mcode",
        action="store_true",
        help="Idempotently install @minimax-ai/code into benchmarks/.tools/ using npm.",
    )
    parser.add_argument(
        "--fetch",
        choices=("none", "all", "aa", "workspace", "harness", "open", "security"),
        default="none",
        help="Download benchmark datasets via benchmarks/fetch_datasets.py (default: none).",
    )
    parser.add_argument(
        "--with-scicode-h5",
        action="store_true",
        help="Pass --with-scicode-h5 to fetch_datasets.py (~1.05 GB SciCode test_data.h5).",
    )
    parser.add_argument(
        "--full-workspace",
        action="store_true",
        help="Pass --full-workspace to fetch_datasets.py (all 52 DABench CSVs and ~44 numeric FinanceBench PDFs for --tier 3).",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Install deps, fetch all datasets (including SciCode test_data.h5 and --full-workspace), install mcode if npm exists, and run checks.",
    )
    parser.add_argument(
        "--track",
        choices=("all", "aa", "workspace", "harness", "open", "security"),
        default=None,
        help="Limit dataset readiness requirements during --check (defaults to fetched track or 'all').",
    )
    parser.add_argument(
        "--show-deps",
        action="store_true",
        help="Print the 3-tier zero-pollution ephemeral dependency catalog and exit.",
    )
    parser.add_argument(
        "--clean-tools",
        action="store_true",
        help="Remove disposable benchmark peer tools under benchmarks/.tools/ and exit.",
    )
    parser.add_argument(
        "--clean-all",
        action="store_true",
        help="Remove disposable benchmark .tools/, .cache/, and harbor/jobs/ directories and exit.",
    )
    parser.add_argument(
        "--bench-root",
        default="",
        help="Optional benchmark root override for --clean-tools / --clean-all (defaults to benchmarks/).",
    )
    parser.add_argument(
        "--config",
        default="",
        help="Path to local benchmark config JSON (default: BENCH_CONFIG or benchmarks/bench.local.json).",
    )
    parser.add_argument(
        "--save-config",
        action="store_true",
        help="Save passed model, endpoint, sampling, and worker/concurrency flags to the local benchmark config.",
    )
    parser.add_argument(
        "--show-config",
        action="store_true",
        help="Print the effective benchmark config (CLI > BENCH_* env > saved file > default) with api_key masked.",
    )
    parser.add_argument(
        "--reset-config",
        action="store_true",
        help="Delete the saved local benchmark config file.",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="OpenAI-compatible base URL to save or probe during --check (e.g. http://127.0.0.1:8080/v1).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Model ID to save or verify on --base-url during --check.",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="API key to save or use for --base-url probe (fallback: BENCH_API_KEY, OPENAI_API_KEY, or 'local').",
    )
    parser.add_argument(
        "--temperature",
        type=float,
        default=None,
        help="Locked sampling temperature to save for benchmark runners.",
    )
    parser.add_argument(
        "--top-p",
        type=float,
        default=None,
        help="Locked nucleus sampling top_p to save for benchmark runners.",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=None,
        help="Locked max_tokens to save for benchmark runners.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Locked RNG seed to save for benchmark runners.",
    )
    parser.add_argument(
        "--task-timeout",
        type=float,
        default=None,
        help="Per-task wall-clock timeout in seconds to save for run_bench.py.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Default concurrent task workers per harness to save for run_bench.py.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help="Default Harbor n_concurrent_trials to save for run_harbor.py.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="HTTP timeout in seconds for the live endpoint probe (default: 15).",
    )
    return parser.parse_args(argv)


def _collect_config_updates(args: argparse.Namespace) -> dict[str, ConfigScalar]:
    updates: dict[str, ConfigScalar] = {}
    mapping: tuple[tuple[str, object], ...] = (
        ("base_url", args.base_url),
        ("model", args.model),
        ("api_key", args.api_key),
        ("temperature", args.temperature),
        ("top_p", args.top_p),
        ("max_tokens", args.max_tokens),
        ("seed", args.seed),
        ("timeout", args.task_timeout),
        ("workers", args.workers),
        ("concurrency", args.concurrency),
    )
    for key, val in mapping:
        if val is not None:
            if isinstance(val, (str, int, float)):
                updates[key] = val
    return updates


def _overlay_cli_preview(
    cfg: BenchConfig,
    sources: dict[str, str],
    updates: dict[str, ConfigScalar],
) -> tuple[BenchConfig, dict[str, str]]:
    if not updates:
        return cfg, sources
    merged_sources = dict(sources)
    base_url = cfg.base_url
    model = cfg.model
    api_key = cfg.api_key
    temperature = cfg.temperature
    top_p = cfg.top_p
    max_tokens = cfg.max_tokens
    seed = cfg.seed
    timeout = cfg.timeout
    workers = cfg.workers
    concurrency = cfg.concurrency

    for key, val in updates.items():
        if key == "base_url" and isinstance(val, str):
            base_url = val
        elif key == "model" and isinstance(val, str):
            model = val
        elif key == "api_key" and isinstance(val, str):
            api_key = val
        elif key == "temperature" and isinstance(val, (int, float)):
            temperature = float(val)
        elif key == "top_p" and isinstance(val, (int, float)):
            top_p = float(val)
        elif key == "max_tokens" and isinstance(val, int):
            max_tokens = val
        elif key == "seed" and isinstance(val, int):
            seed = val
        elif key == "timeout" and isinstance(val, (int, float)):
            timeout = float(val)
        elif key == "workers" and isinstance(val, int):
            workers = val
        elif key == "concurrency" and isinstance(val, int):
            concurrency = val
        merged_sources[key] = "cli"

    return (
        BenchConfig(
            base_url=base_url,
            model=model,
            api_key=api_key,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
            seed=seed,
            timeout=timeout,
            workers=workers,
            concurrency=concurrency,
        ),
        merged_sources,
    )


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    config_updates = _collect_config_updates(args)

    if args.show_deps:
        print(format_dependency_catalog())

    if args.clean_tools or args.clean_all:
        target_root = Path(args.bench_root) if args.bench_root else BENCH_ROOT
        report = clean_ephemeral_tools(
            target_root,
            include_cache=bool(args.clean_all),
            include_jobs=bool(args.clean_all),
        )
        freed_mb = report.freed_bytes / (1024 * 1024)
        if report.removed_paths:
            print(
                f"[clean] Removed {len(report.removed_paths)} path(s) "
                f"({freed_mb:.2f} MB freed): {', '.join(report.removed_paths)}"
            )
        else:
            print(f"[clean] Nothing to remove under {target_root}")

    if args.reset_config:
        path, removed = clear_config_file(config_path=args.config or None)
        if removed:
            print(f"[config] Removed {path}")
        else:
            print(f"[config] No saved config at {path}")

    if args.save_config:
        if not config_updates:
            print(
                "Error: --save-config requires at least one parameter "
                "(--base-url, --model, --api-key, --temperature, --top-p, "
                "--max-tokens, --seed, --task-timeout, --workers, or --concurrency).",
                file=sys.stderr,
            )
            return 2
        try:
            saved_path = save_config_file(config_updates, config_path=args.config or None)
            cfg, sources, cfg_path = load_effective_config(config_path=saved_path)
        except ValueError as err:
            print(f"Error: {err}", file=sys.stderr)
            return 2
        print(f"[config] Saved benchmark config to {saved_path}")
        print(format_config_table(cfg, sources, cfg_path))

    if args.show_config and not args.save_config:
        try:
            cfg, sources, cfg_path = load_effective_config(
                config_path=args.config or None,
                require_explicit_exists=False,
            )
        except ValueError as err:
            print(f"Error: {err}", file=sys.stderr)
            return 2
        preview_cfg, preview_sources = _overlay_cli_preview(cfg, sources, config_updates)
        print(format_config_table(preview_cfg, preview_sources, cfg_path))

    do_install_deps = args.all or args.install_deps
    do_install_mcode = args.all or args.install_mcode
    fetch_track = "all" if args.all else args.fetch
    with_h5 = args.all or args.with_scicode_h5
    full_workspace = args.all or args.full_workspace
    if fetch_track == "none":
        if args.with_scicode_h5 and args.full_workspace:
            fetch_track = "all"
        elif args.with_scicode_h5:
            fetch_track = "aa"
        elif args.full_workspace:
            fetch_track = "workspace"

    any_action = (
        do_install_deps
        or do_install_mcode
        or fetch_track != "none"
        or args.save_config
        or args.show_config
        or args.reset_config
        or args.show_deps
        or args.clean_tools
        or args.clean_all
    )
    do_check = args.check or args.all or not any_action

    actions_ok = True
    if do_install_deps:
        actions_ok = install_deps() and actions_ok
    if fetch_track != "none":
        actions_ok = (
            run_fetch(
                track=fetch_track,
                with_scicode_h5=with_h5,
                full_workspace=full_workspace,
            )
            and actions_ok
        )
    if do_install_mcode:
        actions_ok = install_mcode(non_fatal_if_no_npm=args.all and not args.install_mcode) and actions_ok

    if do_check:
        try:
            eff_cfg, eff_sources, _ = load_effective_config(
                config_path=args.config or None,
                require_explicit_exists=bool(args.config) and not args.reset_config,
            )
        except ValueError as err:
            print(f"Error: {err}", file=sys.stderr)
            return 2
        probe_base_url = (
            args.base_url
            if args.base_url is not None
            else (eff_cfg.base_url if eff_sources["base_url"] != "default" else "")
        )
        probe_model = (
            args.model
            if args.model is not None
            else (eff_cfg.model if eff_sources["model"] != "default" else "")
        )
        probe_api_key = args.api_key if args.api_key is not None else eff_cfg.api_key
        check_track = args.track or (fetch_track if fetch_track != "none" else "all")
        items = run_checks(
            track=check_track,
            require_scicode_h5=with_h5,
            base_url=probe_base_url,
            model=probe_model,
            api_key=probe_api_key,
            timeout_s=args.timeout,
        )
        checks_ok = print_report(items)
        return 0 if (actions_ok and checks_ok) else 1

    return 0 if actions_ok else 1


if __name__ == "__main__":
    sys.exit(main())
