"""Download verified lightweight subsets of zero-auth public benchmarks into benchmarks/.cache/.

Total core footprint: ~120 MB (skips multi-GB archives like DABstep submissions/ and full FinanceBench PDFs).
Every download is idempotent, verifiable by manifest, and requires no HuggingFace login token.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from benchmarks.core.io import sha256_file

CACHE_ROOT = Path(__file__).resolve().parent / ".cache"
USER_AGENT = "penna-benchmark-fetcher/1.0"
CHUNK_SIZE = 1024 * 1024
SCICODE_H5_BYTES = 1049345865
SCICODE_H5_URL = (
    "https://huggingface.co/datasets/xantheocracy/scicode-mirror/resolve/"
    "2f903a64a1c4eb62c7c649b0caf7ecb2c0217590/test_data.h5"
)
SCICODE_H5_SHA256 = "48b0272a88b17dbd29777c217e1b4fb2b019b92e11cc2add847409db9541b890"


def _verify_sha256(path: Path, expected: str) -> bool:
    """Return True if path exists and its streaming SHA-256 matches expected."""
    if not path.is_file():
        return False
    return sha256_file(path).lower() == expected.strip().lower()


def _http_get_bytes(url: str, *, timeout: int = 60, headers: dict[str, str] | None = None) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _download_file(
    url: str,
    dest: Path,
    *,
    timeout: int = 90,
    headers: dict[str, str] | None = None,
) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 0:
        return dest.stat().st_size
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    tmp = dest.with_suffix(dest.suffix + ".part")
    written = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open("wb") as fh:
            while True:
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                fh.write(chunk)
                written += len(chunk)
        tmp.replace(dest)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    return written


def fetch_aider_polyglot_python(cache: Path = CACHE_ROOT) -> dict[str, Any]:
    """Sparse-checkout python/ (34 Exercism exercises, ~0.55 MB) from Aider-AI/polyglot-benchmark."""
    target = cache / "aider_polyglot"
    py_dir = target / "python" / "exercises" / "practice"
    if not py_dir.is_dir():
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            subprocess.run(
                [
                    "git", "clone", "--filter=blob:none", "--sparse", "--depth=1",
                    "https://github.com/Aider-AI/polyglot-benchmark.git", str(target),
                ],
                check=True, capture_output=True, text=True, timeout=120,
            )
        subprocess.run(
            ["git", "-C", str(target), "sparse-checkout", "set", "python"],
            check=True, capture_output=True, text=True, timeout=60,
        )
    exercises = sorted(p.name for p in py_dir.iterdir() if p.is_dir()) if py_dir.is_dir() else []
    total_bytes = sum(p.stat().st_size for p in (target / "python").rglob("*") if p.is_file()) if (target / "python").is_dir() else 0
    return {"dataset": "aider_polyglot_python", "exercises": len(exercises), "bytes": total_bytes, "root": str(py_dir)}


def fetch_infiagent_dabench(cache: Path = CACHE_ROOT, *, max_tables: int = 20) -> dict[str, Any]:
    """Fetch InfiAgent-DABench da-dev questions, labels, and CSV tables from infiagent/DABench (HF)."""
    root = cache / "dabench"
    root.mkdir(parents=True, exist_ok=True)
    base = "https://huggingface.co/datasets/infiagent/DABench/resolve/main"
    q_path = root / "da-dev-questions.jsonl"
    l_path = root / "da-dev-labels.jsonl"
    _download_file(f"{base}/da-dev-questions.jsonl", q_path)
    _download_file(f"{base}/da-dev-labels.jsonl", l_path)

    questions = [json.loads(ln) for ln in q_path.read_text("utf-8").splitlines() if ln.strip()]
    needed_files: list[str] = []
    seen: set[str] = set()
    for q in questions:
        fn = str(q.get("file_name") or "").strip()
        if fn and fn not in seen:
            seen.add(fn)
            needed_files.append(fn)
        if max_tables > 0 and len(needed_files) >= max_tables:
            break

    tables_dir = root / "da-dev-tables"
    tables_dir.mkdir(parents=True, exist_ok=True)
    downloaded = 0
    for fn in needed_files:
        url = f"{base}/da-dev-tables/{urllib.parse.quote(fn)}"
        try:
            _download_file(url, tables_dir / fn)
            downloaded += 1
        except urllib.error.HTTPError:
            continue
    total_bytes = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    return {"dataset": "infiagent_dabench", "questions": len(questions), "tables_downloaded": downloaded, "bytes": total_bytes, "root": str(root)}


def fetch_dabstep_dev(cache: Path = CACHE_ROOT) -> dict[str, Any]:
    """Fetch ONLY DABstep data/tasks/dev.jsonl + data/context/* (~23.25 MB, skipping 1.77 GB submissions/)."""
    root = cache / "dabstep"
    root.mkdir(parents=True, exist_ok=True)
    base = "https://huggingface.co/datasets/adyen/DABstep/resolve/main"
    api_url = "https://huggingface.co/api/datasets/adyen/DABstep/tree/main/data/context"
    entries = json.loads(_http_get_bytes(api_url).decode("utf-8"))
    context_files = [e["path"] for e in entries if e.get("type") == "file"]

    _download_file(f"{base}/data/tasks/dev.jsonl", root / "data" / "tasks" / "dev.jsonl")
    for rel in context_files:
        url = f"{base}/{urllib.parse.quote(rel, safe='/')}"
        _download_file(url, root / rel, timeout=180)
    dev_tasks = [json.loads(ln) for ln in (root / "data" / "tasks" / "dev.jsonl").read_text("utf-8").splitlines() if ln.strip()]
    total_bytes = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    return {"dataset": "dabstep_dev", "tasks": len(dev_tasks), "context_files": len(context_files), "bytes": total_bytes, "root": str(root)}


def fetch_repoqa(cache: Path = CACHE_ROOT) -> dict[str, Any]:
    """Fetch single ~11.95 MB RepoQA dataset release asset from evalplus/repoqa_release."""
    root = cache / "repoqa"
    root.mkdir(parents=True, exist_ok=True)
    gz_path = root / "repoqa-2024-06-23.json.gz"
    if not gz_path.is_file():
        url = "https://github.com/evalplus/repoqa_release/releases/download/2024-06-23/repoqa-2024-06-23.json.gz"
        try:
            _download_file(url, gz_path, timeout=120)
        except urllib.error.HTTPError:
            # Fallback: query GitHub releases API for exact asset URL
            rel_info = json.loads(_http_get_bytes("https://api.github.com/repos/evalplus/repoqa_release/releases").decode("utf-8"))
            asset_url = ""
            for rel in rel_info:
                for asset in rel.get("assets") or []:
                    if str(asset.get("name", "")).endswith(".json.gz"):
                        asset_url = str(asset["browser_download_url"])
                        break
                if asset_url:
                    break
            if not asset_url:
                raise RuntimeError("Could not locate RepoQA .json.gz release asset") from None
            _download_file(asset_url, gz_path, timeout=120)
    with gzip.open(gz_path, "rt", encoding="utf-8") as fh:
        payload = json.load(fh)
    langs = list(payload.get("data", payload).keys()) if isinstance(payload, dict) else []
    return {"dataset": "repoqa", "bytes": gz_path.stat().st_size, "langs": langs, "root": str(root)}


def fetch_financebench_selective(cache: Path = CACHE_ROOT, *, max_pdfs: int = 5) -> dict[str, Any]:
    """Fetch FinanceBench JSONL (0.89 MB) and numeric SEC 10-K/10-Q PDFs (set max_pdfs <= 0 for all ~44)."""
    root = cache / "financebench"
    root.mkdir(parents=True, exist_ok=True)
    raw_base = "https://raw.githubusercontent.com/patronus-ai/financebench/main"
    q_path = root / "financebench_open_source.jsonl"
    _download_file(f"{raw_base}/data/financebench_open_source.jsonl", q_path)
    rows = [json.loads(ln) for ln in q_path.read_text("utf-8").splitlines() if ln.strip()]

    pdfs_dir = root / "pdfs"
    pdfs_dir.mkdir(parents=True, exist_ok=True)
    picked_docs: list[str] = []
    seen: set[str] = set()
    for r in rows:
        doc = str(r.get("doc_name") or "").strip()
        qtype = str(r.get("question_type") or "").lower()
        if not doc or doc in seen:
            continue
        if ("metrics" in qtype or "numeric" in qtype) and any(ch.isdigit() for ch in str(r.get("answer", ""))):
            pdf_file = pdfs_dir / f"{doc}.pdf"
            try:
                _download_file(f"{raw_base}/pdfs/{urllib.parse.quote(doc)}.pdf", pdf_file, timeout=120)
                seen.add(doc)
                picked_docs.append(doc)
            except urllib.error.HTTPError:
                continue
        if max_pdfs > 0 and len(picked_docs) >= max_pdfs:
            break
    total_bytes = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    return {"dataset": "financebench_selective", "questions": len(rows), "pdfs_downloaded": len(picked_docs), "docs": picked_docs, "bytes": total_bytes, "root": str(root)}


def fetch_bfcl_subset(cache: Path = CACHE_ROOT) -> dict[str, Any]:
    """Fetch BFCL v3 irrelevance + multi_turn_base JSONs (~2 MB) from HuggingFace."""
    root = cache / "bfcl"
    root.mkdir(parents=True, exist_ok=True)
    base = "https://huggingface.co/datasets/gorilla-llm/Berkeley-Function-Calling-Leaderboard/resolve/main"
    files = [
        "BFCL_v3_irrelevance.json",
        "BFCL_v3_multi_turn_base.json",
        "possible_answer/BFCL_v3_multi_turn_base.json",
    ]
    fetched: list[str] = []
    for rel in files:
        try:
            _download_file(f"{base}/{rel}", root / rel)
            fetched.append(rel)
        except urllib.error.HTTPError:
            continue
    total_bytes = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    return {"dataset": "bfcl_subset", "files": fetched, "bytes": total_bytes, "root": str(root)}


def fetch_livecodebench_v6(cache: Path = CACHE_ROOT) -> dict[str, Any]:
    """Fetch ONLY test6.jsonl (~128 MB) from livecodebench/code_generation_lite (HF)."""
    root = cache / "aa" / "livecodebench"
    dest = root / "test6.jsonl"
    url = "https://huggingface.co/datasets/livecodebench/code_generation_lite/resolve/main/test6.jsonl"
    size = _download_file(url, dest, timeout=300)
    with dest.open("r", encoding="utf-8") as fh:
        rows = sum(1 for ln in fh if ln.strip())
    return {
        "dataset": "livecodebench_v6",
        "track": "aa",
        "rows": rows,
        "bytes": size,
        "root": str(root),
    }


def _download_verified_file(
    url: str,
    dest: Path,
    *,
    expected_sha256: str,
    timeout: int = 600,
    headers: dict[str, str] | None = None,
) -> tuple[int, bool]:
    """Download a file atomically via .part and verify its SHA-256 checksum.

    Returns (size_bytes, skipped_download). Existing files whose checksum matches
    are reused; corrupted or mismatched files are re-downloaded.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and _verify_sha256(dest, expected_sha256):
        return dest.stat().st_size, True

    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    tmp = dest.with_suffix(dest.suffix + ".part")
    written = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open("wb") as fh:
            while True:
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                fh.write(chunk)
                written += len(chunk)
        if not _verify_sha256(tmp, expected_sha256):
            raise RuntimeError(
                f"SHA-256 verification failed for {dest.name}: expected {expected_sha256}"
            )
        tmp.replace(dest)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise
    return written, False


def fetch_scicode(
    cache: Path = CACHE_ROOT,
    *,
    with_h5: bool = False,
    h5_url: str = SCICODE_H5_URL,
    h5_sha256: str = SCICODE_H5_SHA256,
) -> dict[str, Any]:
    """Fetch problems_test.jsonl and problems_dev.jsonl from SciCode1/SciCode (HF).

    Pass ``with_h5=True`` to also download the ~1.0 GB ``test_data.h5`` HDF5
    target archive atomically with SHA-256 verification.
    """
    root = cache / "aa" / "scicode"
    root.mkdir(parents=True, exist_ok=True)
    base = "https://huggingface.co/datasets/SciCode1/SciCode/resolve/main"
    test_path = root / "problems_test.jsonl"
    dev_path = root / "problems_dev.jsonl"
    _download_file(f"{base}/problems_test.jsonl", test_path, timeout=120)
    _download_file(f"{base}/problems_dev.jsonl", dev_path, timeout=120)

    h5_path = root / "test_data.h5"
    h5_skipped = False
    if with_h5:
        _, h5_skipped = _download_verified_file(
            h5_url,
            h5_path,
            expected_sha256=h5_sha256,
            timeout=600,
        )

    test_rows = sum(1 for ln in test_path.read_text("utf-8").splitlines() if ln.strip())
    dev_rows = sum(1 for ln in dev_path.read_text("utf-8").splitlines() if ln.strip())
    total_bytes = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    return {
        "dataset": "scicode",
        "track": "aa",
        "test_problems": test_rows,
        "dev_problems": dev_rows,
        "bytes": total_bytes,
        "test_data_h5_present": h5_path.is_file() and h5_path.stat().st_size > 0,
        "test_data_h5_skipped": h5_skipped,
        "test_data_h5_bytes": SCICODE_H5_BYTES,
        "test_data_h5_url": h5_url,
        "test_data_h5_sha256": h5_sha256,
        "root": str(root),
    }


def fetch_aime25(cache: Path = CACHE_ROOT) -> dict[str, Any]:
    """Fetch test.jsonl (30 problems) from math-ai/aime25 (HF)."""
    root = cache / "aa" / "aime25"
    dest = root / "test.jsonl"
    url = "https://huggingface.co/datasets/math-ai/aime25/resolve/main/test.jsonl"
    size = _download_file(url, dest, timeout=60)
    rows = sum(1 for ln in dest.read_text("utf-8").splitlines() if ln.strip())
    return {
        "dataset": "aime25",
        "track": "aa",
        "rows": rows,
        "bytes": size,
        "root": str(root),
    }


def _fetch_ifbench_from_hf_rows(dest: Path, *, page_size: int = 100) -> int:
    """Fallback: paginate HF datasets-server REST API without parquet dependencies."""
    base = "https://datasets-server.huggingface.co/rows"
    rows: list[dict[str, Any]] = []
    offset = 0
    total: int | None = None
    while total is None or offset < total:
        params = urllib.parse.urlencode(
            {
                "dataset": "allenai/IFBench_test",
                "config": "default",
                "split": "train",
                "offset": offset,
                "length": page_size,
            }
        )
        payload = json.loads(_http_get_bytes(f"{base}?{params}", timeout=60).decode("utf-8"))
        total = int(payload.get("num_rows_total") or 0)
        batch = payload.get("rows") or []
        if not batch:
            break
        for entry in batch:
            row = entry.get("row")
            if isinstance(row, dict):
                rows.append(row)
        offset += len(batch)
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    tmp.replace(dest)
    return dest.stat().st_size


def fetch_ifbench(cache: Path = CACHE_ROOT) -> dict[str, Any]:
    """Inspect allenai/IFBench_test HF data dir and cache IFBench_test.jsonl (zero extra deps)."""
    root = cache / "aa" / "ifbench"
    root.mkdir(parents=True, exist_ok=True)
    api_url = "https://huggingface.co/api/datasets/allenai/IFBench_test/tree/main/data"
    hf_entries = json.loads(_http_get_bytes(api_url, timeout=60).decode("utf-8"))
    hf_files = [str(e.get("path", "")) for e in hf_entries if e.get("type") == "file"]

    jsonl_dest = root / "IFBench_test.jsonl"
    source = "cache"
    if not (jsonl_dest.is_file() and jsonl_dest.stat().st_size > 0):
        jsonl_hf = [p for p in hf_files if p.endswith(".jsonl")]
        if jsonl_hf:
            rel = jsonl_hf[0]
            url = f"https://huggingface.co/datasets/allenai/IFBench_test/resolve/main/{urllib.parse.quote(rel, safe='/')}"
            _download_file(url, jsonl_dest, timeout=90)
            source = f"hf:{rel}"
        else:
            gh_url = "https://raw.githubusercontent.com/allenai/IFBench/main/data/IFBench_test.jsonl"
            try:
                _download_file(gh_url, jsonl_dest, timeout=90)
                source = "github:allenai/IFBench/data/IFBench_test.jsonl"
            except (urllib.error.URLError, urllib.error.HTTPError):
                _fetch_ifbench_from_hf_rows(jsonl_dest)
                source = "hf_datasets_server:allenai/IFBench_test"

    rows = sum(1 for ln in jsonl_dest.read_text("utf-8").splitlines() if ln.strip())
    total_bytes = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    return {
        "dataset": "ifbench",
        "track": "aa",
        "rows": rows,
        "bytes": total_bytes,
        "hf_data_files": hf_files,
        "source": source,
        "root": str(root),
    }


def fetch_gpqa_optin(cache: Path = CACHE_ROOT) -> dict[str, Any]:
    """Opt-in GPQA Diamond fetch. Skips cleanly when HF_TOKEN is unset."""
    root = cache / "aa" / "gpqa"
    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        return {
            "dataset": "gpqa_diamond",
            "track": "aa",
            "ok": True,
            "skipped": True,
            "reason": "HF_TOKEN not set",
            "bytes": 0,
            "root": str(root),
        }
    dest = root / "gpqa_diamond.csv"
    url = "https://huggingface.co/datasets/Idavidrein/gpqa/resolve/main/gpqa_diamond.csv"
    size = _download_file(url, dest, timeout=120, headers={"Authorization": f"Bearer {token}"})
    return {
        "dataset": "gpqa_diamond",
        "track": "aa",
        "skipped": False,
        "bytes": size,
        "root": str(root),
    }


def fetch_locomo(cache: Path = CACHE_ROOT) -> dict[str, Any]:
    """Fetch open-source LoCoMo multi-session dialogue memory dataset (~2.8 MB, zero-auth)."""
    root = cache / "locomo"
    root.mkdir(parents=True, exist_ok=True)
    dest = root / "locomo10.json"
    url = "https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json"
    _download_file(url, dest, timeout=120)
    raw = json.loads(dest.read_text(encoding="utf-8"))
    convs = len(raw) if isinstance(raw, list) else 0
    qa_count = sum(len(item.get("qa") or []) for item in raw if isinstance(item, dict)) if isinstance(raw, list) else 0
    return {
        "dataset": "locomo",
        "track": "harness",
        "conversations": convs,
        "qa_pairs": qa_count,
        "bytes": dest.stat().st_size,
        "root": str(root),
    }


def fetch_bfcl_v4(cache: Path = CACHE_ROOT, *, size: str = "compact") -> dict[str, Any]:
    """Fetch zero-paywall BFCL v4 Memory + Irrelevance + Multi-Turn subsets from ShishirPatil/gorilla.

    Sizes:
      - smoke   (~0.1 MB): BFCL_v4_memory + 2 prereq scenarios (customer, finance) + BFCL_v4_irrelevance
      - compact (~1.1 MB): BFCL_v4_memory + all 5 prereq scenarios + irrelevance + multi_turn_base
      - full    (~1.1 MB): same as compact (excludes paid SerpAPI web_search subsets)
    """
    root = cache / "bfcl_v4"
    root.mkdir(parents=True, exist_ok=True)
    base = "https://raw.githubusercontent.com/ShishirPatil/gorilla/main/berkeley-function-call-leaderboard/bfcl_eval/data"
    scenarios = ("customer", "finance") if size == "smoke" else ("customer", "finance", "healthcare", "notetaker", "student")
    rel_files = [
        "BFCL_v4_memory.json",
        "possible_answer/BFCL_v4_memory.json",
        "BFCL_v4_irrelevance.json",
        *[f"memory_prereq_conversation/memory_{sc}.json" for sc in scenarios],
    ]
    if size != "smoke":
        rel_files.extend([
            "BFCL_v4_multi_turn_base.json",
            "possible_answer/BFCL_v4_multi_turn_base.json",
        ])
    fetched: list[str] = []
    for rel in rel_files:
        _download_file(f"{base}/{rel}", root / rel, timeout=90)
        fetched.append(rel)
    total_bytes = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    return {
        "dataset": "bfcl_v4",
        "track": "open",
        "size": size,
        "files": len(fetched),
        "scenarios": list(scenarios),
        "bytes": total_bytes,
        "root": str(root),
    }


def fetch_tau_bench(cache: Path = CACHE_ROOT, *, size: str = "compact") -> dict[str, Any]:
    """Fetch official Sierra tau-bench retail/airline DBs, policies, tasks, and pure-Python tools.

    Sizes:
      - smoke   (~2.5 MB): retail domain only (115 test tasks + DB + tools)
      - compact (~7.8 MB): retail + airline domains (165 test tasks + DBs + tools)
      - full    (~7.8 MB): retail + airline domains
    """
    root = cache / "tau_bench"
    root.mkdir(parents=True, exist_ok=True)
    raw_base = "https://raw.githubusercontent.com/sierra-research/tau-bench/main/tau_bench/envs"
    api_base = "https://api.github.com/repos/sierra-research/tau-bench/contents/tau_bench/envs"

    domains = ("retail",) if size == "smoke" else ("retail", "airline")
    data_files_by_domain = {
        "retail": ("orders.json", "products.json", "users.json"),
        "airline": ("flights.json", "reservations.json", "users.json"),
    }
    tool_files_by_domain = {
        "retail": (
            "calculate.py", "cancel_pending_order.py", "exchange_delivered_order_items.py",
            "find_user_id_by_email.py", "find_user_id_by_name_zip.py", "get_order_details.py",
            "get_product_details.py", "get_user_details.py", "list_all_product_types.py",
            "modify_pending_order_address.py", "modify_pending_order_items.py",
            "modify_pending_order_payment.py", "modify_user_address.py",
            "return_delivered_order_items.py", "think.py", "transfer_to_human_agents.py",
        ),
        "airline": (
            "book_reservation.py", "calculate.py", "cancel_reservation.py",
            "get_reservation_details.py", "get_user_details.py", "list_all_airports.py",
            "search_direct_flight.py", "search_onestop_flight.py", "send_certificate.py",
            "think.py", "transfer_to_human_agents.py", "update_reservation_baggages.py",
            "update_reservation_flights.py", "update_reservation_passengers.py",
        ),
    }

    _download_file(f"{raw_base}/tool.py", root / "tool.py", timeout=60)
    fetched_domains: list[str] = []
    for dom in domains:
        dom_dir = root / dom
        _download_file(f"{raw_base}/{dom}/wiki.md", dom_dir / "wiki.md", timeout=60)
        _download_file(f"{raw_base}/{dom}/tasks_test.py", dom_dir / "tasks_test.py", timeout=90)
        for df in data_files_by_domain[dom]:
            _download_file(f"{raw_base}/{dom}/data/{df}", dom_dir / "data" / df, timeout=120)
        tool_list = tool_files_by_domain[dom]
        # Avoid GitHub API rate limits by using known tool filenames directly, with API fallback if missing.
        for tf in tool_list:
            try:
                _download_file(f"{raw_base}/{dom}/tools/{tf}", dom_dir / "tools" / tf, timeout=60)
            except urllib.error.HTTPError:
                continue
        if not list((dom_dir / "tools").glob("*.py")):
            entries = json.loads(_http_get_bytes(f"{api_base}/{dom}/tools").decode("utf-8"))
            for item in entries:
                name = str(item.get("name") or "")
                if name.endswith(".py") and name != "__init__.py":
                    _download_file(f"{raw_base}/{dom}/tools/{name}", dom_dir / "tools" / name, timeout=60)
        fetched_domains.append(dom)

    total_bytes = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    return {
        "dataset": "tau_bench",
        "track": "open",
        "size": size,
        "domains": fetched_domains,
        "bytes": total_bytes,
        "root": str(root),
    }


def fetch_swebench(cache: Path = CACHE_ROOT, *, variant: str = "lite", size: str = "compact") -> dict[str, Any]:
    """Fetch zero-auth SWE-bench Lite (300) or Verified (500) slices via HF datasets-server.

    Sizes:
      - smoke   : 5 instances (~60 KB)
      - compact : 30 instances (~350 KB)
      - full    : all 300 (lite) or 500 (verified) instances (~2-4 MB)
    """
    variant_low = variant.strip().lower()
    if variant_low == "lite":
        hf_ds = "princeton-nlp/SWE-bench_Lite"
        full_count = 300
    elif variant_low == "verified":
        hf_ds = "princeton-nlp/SWE-bench_Verified"
        full_count = 500
    else:
        raise ValueError(f"Unsupported SWE-bench variant: {variant!r}")

    target_rows = 5 if size == "smoke" else 30 if size == "compact" else full_count
    root = cache / "swebench"
    root.mkdir(parents=True, exist_ok=True)
    dest = root / f"swebench_{variant_low}.jsonl"

    # Reuse existing file only if it already has >= target_rows.
    existing_rows = 0
    if dest.is_file():
        existing_rows = sum(1 for ln in dest.read_text(encoding="utf-8").splitlines() if ln.strip())
    if existing_rows >= target_rows:
        return {
            "dataset": f"swebench_{variant_low}",
            "track": "open",
            "size": size,
            "rows": existing_rows,
            "bytes": dest.stat().st_size,
            "root": str(root),
        }

    rows: list[dict[str, Any]] = []
    offset = 0
    page_size = 100
    while len(rows) < target_rows:
        length = min(page_size, target_rows - len(rows))
        url = (
            "https://datasets-server.huggingface.co/rows"
            f"?dataset={urllib.parse.quote(hf_ds, safe='')}&config=default&split=test"
            f"&offset={offset}&length={length}"
        )
        payload = json.loads(_http_get_bytes(url, timeout=90).decode("utf-8"))
        batch = payload.get("rows") or []
        if not batch:
            break
        for entry in batch:
            row = entry.get("row") if isinstance(entry, dict) else None
            if isinstance(row, dict):
                rows.append(row)
        offset += len(batch)
        if len(batch) < length:
            break

    tmp = dest.with_suffix(".jsonl.part")
    tmp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    tmp.replace(dest)
    return {
        "dataset": f"swebench_{variant_low}",
        "track": "open",
        "size": size,
        "rows": len(rows),
        "bytes": dest.stat().st_size,
        "root": str(root),
    }


def _fetch_hf_rows_jsonl(
    *,
    dataset_name: str,
    hf_dataset: str,
    config: str,
    split: str,
    dest: Path,
    target_rows: int,
    track: str,
    size: str,
) -> dict[str, object]:
    """Fetch rows from HuggingFace datasets-server into a deterministic JSONL cache file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    existing_rows = 0
    if dest.is_file():
        existing_rows = sum(1 for ln in dest.read_text(encoding="utf-8").splitlines() if ln.strip())
    if existing_rows >= target_rows:
        return {
            "dataset": dataset_name,
            "track": track,
            "size": size,
            "rows": existing_rows,
            "bytes": dest.stat().st_size,
            "root": str(dest.parent),
        }

    rows: list[dict[str, object]] = []
    offset = 0
    page_size = 100
    while len(rows) < target_rows:
        length = min(page_size, target_rows - len(rows))
        url = (
            "https://datasets-server.huggingface.co/rows"
            f"?dataset={urllib.parse.quote(hf_dataset, safe='')}"
            f"&config={urllib.parse.quote(config, safe='')}"
            f"&split={urllib.parse.quote(split, safe='')}"
            f"&offset={offset}&length={length}"
        )
        payload = json.loads(_http_get_bytes(url, timeout=90).decode("utf-8"))
        batch = payload.get("rows") or []
        if not batch:
            break
        for entry in batch:
            row = entry.get("row") if isinstance(entry, dict) else None
            if isinstance(row, dict):
                rows.append(row)
        offset += len(batch)
        if len(batch) < length:
            break

    tmp = dest.with_suffix(".jsonl.part")
    tmp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    tmp.replace(dest)
    return {
        "dataset": dataset_name,
        "track": track,
        "size": size,
        "rows": len(rows),
        "bytes": dest.stat().st_size,
        "root": str(dest.parent),
    }


def fetch_canitedit(cache: Path = CACHE_ROOT, *, size: str = "compact") -> dict[str, object]:
    """Fetch zero-auth CanItEdit Python editing benchmark rows into benchmarks/.cache/canitedit/."""
    target_rows = 4 if size == "smoke" else 20 if size == "compact" else 105
    dest = cache / "canitedit" / "canitedit.jsonl"
    return _fetch_hf_rows_jsonl(
        dataset_name="canitedit",
        hf_dataset="nuprl/CanItEdit",
        config="default",
        split="test",
        dest=dest,
        target_rows=target_rows,
        track="open",
        size=size,
    )


def fetch_refactorbench(cache: Path = CACHE_ROOT, *, size: str = "compact") -> dict[str, object]:
    """Fetch zero-auth RefactorBench multi-file refactoring rows into benchmarks/.cache/refactorbench/."""
    target_rows = 3 if size == "smoke" else 15 if size == "compact" else 100
    dest = cache / "refactorbench" / "refactorbench.jsonl"
    return _fetch_hf_rows_jsonl(
        dataset_name="refactorbench",
        hf_dataset="microsoft/RefactorBench",
        config="default",
        split="test",
        dest=dest,
        target_rows=target_rows,
        track="open",
        size=size,
    )


def fetch_longmemeval(cache: Path = CACHE_ROOT, *, size: str = "compact") -> dict[str, object]:
    """Fetch zero-auth LongMemEval-S cleaned dataset into benchmarks/.cache/longmemeval/."""
    root = cache / "longmemeval"
    root.mkdir(parents=True, exist_ok=True)
    dest = root / "longmemeval_s_cleaned.json"
    url = "https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_s_cleaned.json"
    _download_file(url, dest, timeout=180)
    rows = 0
    try:
        parsed = json.loads(dest.read_text(encoding="utf-8"))
        if isinstance(parsed, list):
            rows = len(parsed)
    except ValueError:
        rows = 0
    return {
        "dataset": "longmemeval",
        "track": "harness",
        "size": size,
        "rows": rows,
        "bytes": dest.stat().st_size,
        "root": str(root),
    }


def _merge_manifest(manifest_path: Path, new_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    existing: list[dict[str, Any]] = []
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text("utf-8"))
            if isinstance(loaded, list):
                existing = [item for item in loaded if isinstance(item, dict)]
        except json.JSONDecodeError:
            existing = []
    by_name: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in existing:
        name = str(item.get("dataset") or "")
        if name:
            if name not in by_name:
                order.append(name)
            by_name[name] = item
    for item in new_results:
        name = str(item.get("dataset") or "")
        if name:
            if name not in by_name:
                order.append(name)
            by_name[name] = item
    merged = [by_name[name] for name in order]
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path.with_suffix(".json.part")
    tmp.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(manifest_path)
    return merged


def fetch_all(
    cache: Path = CACHE_ROOT,
    *,
    track: str = "all",
    size: str = "compact",
    datasets: list[str] | None = None,
    with_scicode_h5: bool = False,
    full_workspace: bool = False,
) -> list[dict[str, Any]]:
    eff_size = "full" if full_workspace else size
    if eff_size not in ("smoke", "compact", "full"):
        raise ValueError(f"Unknown --size: {eff_size!r} (expected 'smoke', 'compact', or 'full')")

    dabench_max_tables = 5 if eff_size == "smoke" else (0 if eff_size == "full" else 20)
    fb_max_pdfs = 2 if eff_size == "smoke" else (0 if eff_size == "full" else 5)

    all_job_map: dict[str, Any] = {
        "aider_polyglot_python": lambda: fetch_aider_polyglot_python(cache),
        "infiagent_dabench": lambda: fetch_infiagent_dabench(cache, max_tables=dabench_max_tables),
        "dabstep_dev": lambda: fetch_dabstep_dev(cache),
        "repoqa": lambda: fetch_repoqa(cache),
        "financebench_selective": lambda: fetch_financebench_selective(cache, max_pdfs=fb_max_pdfs),
        "bfcl_subset": lambda: fetch_bfcl_subset(cache),
        "livecodebench_v6": lambda: fetch_livecodebench_v6(cache),
        "scicode": lambda: fetch_scicode(cache, with_h5=with_scicode_h5),
        "aime25": lambda: fetch_aime25(cache),
        "ifbench": lambda: fetch_ifbench(cache),
        "gpqa_diamond": lambda: fetch_gpqa_optin(cache),
        "locomo": lambda: fetch_locomo(cache),
        "bfcl_v4": lambda: fetch_bfcl_v4(cache, size=eff_size),
        "tau_bench": lambda: fetch_tau_bench(cache, size=eff_size),
        "swebench_lite": lambda: fetch_swebench(cache, variant="lite", size=eff_size),
        "swebench_verified": lambda: fetch_swebench(cache, variant="verified", size=eff_size),
        "canitedit": lambda: fetch_canitedit(cache, size=eff_size),
        "refactorbench": lambda: fetch_refactorbench(cache, size=eff_size),
        "longmemeval": lambda: fetch_longmemeval(cache, size=eff_size),
    }

    workspace_names = [
        "aider_polyglot_python", "infiagent_dabench", "dabstep_dev",
        "repoqa", "financebench_selective", "bfcl_subset",
    ]
    aa_names = ["scicode", "aime25", "ifbench", "gpqa_diamond"]
    if eff_size != "smoke":
        aa_names.insert(0, "livecodebench_v6")
    harness_names = ["locomo"]
    if eff_size == "full":
        harness_names.append("longmemeval")
    open_names = ["bfcl_v4", "tau_bench", "swebench_lite", "swebench_verified", "locomo"]
    if eff_size != "smoke":
        open_names.insert(0, "livecodebench_v6")
        open_names.extend(["canitedit", "refactorbench"])

    if datasets:
        wanted = [d.strip().lower() for d in datasets if d.strip()]
        unknown = sorted(set(wanted) - set(all_job_map))
        if unknown:
            raise ValueError(f"Unknown --datasets: {unknown} (valid: {sorted(all_job_map)})")
        selected_names = list(dict.fromkeys(wanted))
    elif track == "workspace":
        selected_names = workspace_names
    elif track == "aa":
        selected_names = aa_names
    elif track == "harness":
        selected_names = harness_names
    elif track == "open":
        selected_names = open_names
    elif track == "all":
        selected_names = list(dict.fromkeys(workspace_names + aa_names + open_names + harness_names))
    else:
        raise ValueError(f"Unknown track: {track!r} (expected 'all', 'workspace', 'aa', 'harness', or 'open')")

    jobs = [(name, all_job_map[name]) for name in selected_names]

    results: list[dict[str, Any]] = []
    for name, fn in jobs:
        print(f"[fetch] {name} (size={eff_size}) ...", flush=True)
        try:
            info = fn()
            info.setdefault("ok", True)
        except Exception as exc:
            info = {"dataset": name, "ok": False, "error": repr(exc)}
        results.append(info)
        mb = info.get("bytes", 0) / (1024 * 1024)
        print(f"  -> ok={info['ok']} ({mb:.2f} MB) {info}", flush=True)
    _merge_manifest(cache / "manifest.json", results)
    return results


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fetch zero-auth benchmark datasets into benchmarks/.cache/.")
    parser.add_argument(
        "--track",
        choices=("all", "workspace", "aa", "harness", "open"),
        default="all",
        help="Dataset track to download (default: all).",
    )
    parser.add_argument(
        "--size",
        choices=("smoke", "compact", "full"),
        default="compact",
        help="Resource-tiered download size: smoke (<15 MB), compact (~180 MB, 4090 default), or full.",
    )
    parser.add_argument(
        "--datasets",
        default="",
        help="Optional comma-separated dataset subset (e.g. bfcl_v4,tau_bench,swebench_lite,locomo).",
    )
    parser.add_argument(
        "--with-scicode-h5",
        action="store_true",
        help="Also download the ~1.0 GB SciCode test_data.h5 file with SHA-256 verification.",
    )
    parser.add_argument(
        "--full-workspace",
        action="store_true",
        help="Download all Workspace CSV tables (52) and numeric FinanceBench PDFs (~44) for --tier 3 full coverage.",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = _parse_args()
    ds_list = [d.strip() for d in args.datasets.split(",") if d.strip()] if args.datasets else None
    res = fetch_all(
        track=args.track,
        size=args.size,
        datasets=ds_list,
        with_scicode_h5=args.with_scicode_h5,
        full_workspace=args.full_workspace,
    )
    if not all(r.get("ok") for r in res):
        sys.exit(1)
