"""Download verified lightweight subsets of zero-auth public benchmarks into benchmarks/.cache/.

Total core footprint: ~120 MB (skips multi-GB archives like DABstep submissions/ and full FinanceBench PDFs).
Every download is idempotent, verifiable by manifest, and requires no HuggingFace login token.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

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
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower() == expected.strip().lower()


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
    with_scicode_h5: bool = False,
    full_workspace: bool = False,
) -> list[dict[str, Any]]:
    dabench_max_tables = 0 if full_workspace else 20
    fb_max_pdfs = 0 if full_workspace else 5
    workspace_jobs = [
        ("aider_polyglot_python", lambda: fetch_aider_polyglot_python(cache)),
        ("infiagent_dabench", lambda: fetch_infiagent_dabench(cache, max_tables=dabench_max_tables)),
        ("dabstep_dev", lambda: fetch_dabstep_dev(cache)),
        ("repoqa", lambda: fetch_repoqa(cache)),
        ("financebench_selective", lambda: fetch_financebench_selective(cache, max_pdfs=fb_max_pdfs)),
        ("bfcl_subset", lambda: fetch_bfcl_subset(cache)),
    ]
    aa_jobs = [
        ("livecodebench_v6", lambda: fetch_livecodebench_v6(cache)),
        ("scicode", lambda: fetch_scicode(cache, with_h5=with_scicode_h5)),
        ("aime25", lambda: fetch_aime25(cache)),
        ("ifbench", lambda: fetch_ifbench(cache)),
        ("gpqa_diamond", lambda: fetch_gpqa_optin(cache)),
    ]
    if track == "workspace":
        jobs = workspace_jobs
    elif track == "aa":
        jobs = aa_jobs
    elif track == "all":
        jobs = workspace_jobs + aa_jobs
    else:
        raise ValueError(f"Unknown track: {track!r} (expected 'all', 'workspace', or 'aa')")

    results: list[dict[str, Any]] = []
    for name, fn in jobs:
        print(f"[fetch] {name} ...", flush=True)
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
        choices=("all", "workspace", "aa"),
        default="all",
        help="Dataset track to download (default: all).",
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
    res = fetch_all(
        track=args.track,
        with_scicode_h5=args.with_scicode_h5,
        full_workspace=args.full_workspace,
    )
    if not all(r.get("ok") for r in res):
        sys.exit(1)
