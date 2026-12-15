"""Download verified lightweight subsets of zero-auth public benchmarks into benchmarks/.cache/.

Total core footprint: ~120 MB (skips multi-GB archives like DABstep submissions/ and full FinanceBench PDFs).
Every download is idempotent, verifiable by manifest, and requires no HuggingFace login token.
"""

from __future__ import annotations

import gzip
import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

CACHE_ROOT = Path(__file__).resolve().parent / ".cache"
USER_AGENT = "penna-benchmark-fetcher/1.0"


def _http_get_bytes(url: str, *, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _download_file(url: str, dest: Path, *, timeout: int = 90) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 0:
        return dest.stat().st_size
    data = _http_get_bytes(url, timeout=timeout)
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return len(data)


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
                raise RuntimeError("Could not locate RepoQA .json.gz release asset")
            _download_file(asset_url, gz_path, timeout=120)
    with gzip.open(gz_path, "rt", encoding="utf-8") as fh:
        payload = json.load(fh)
    langs = list(payload.get("data", payload).keys()) if isinstance(payload, dict) else []
    return {"dataset": "repoqa", "bytes": gz_path.stat().st_size, "langs": langs, "root": str(root)}


def fetch_financebench_selective(cache: Path = CACHE_ROOT, *, max_pdfs: int = 5) -> dict[str, Any]:
    """Fetch FinanceBench JSONL (0.89 MB) + only the first N numeric SEC 10-K PDFs (~15-25 MB total)."""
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
        if "metrics" in qtype or "numeric" in qtype or any(ch.isdigit() for ch in str(r.get("answer", ""))):
            pdf_file = pdfs_dir / f"{doc}.pdf"
            try:
                _download_file(f"{raw_base}/pdfs/{urllib.parse.quote(doc)}.pdf", pdf_file, timeout=120)
                seen.add(doc)
                picked_docs.append(doc)
            except urllib.error.HTTPError:
                continue
        if len(picked_docs) >= max_pdfs:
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


def fetch_all(cache: Path = CACHE_ROOT) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for name, fn in [
        ("aider_polyglot_python", lambda: fetch_aider_polyglot_python(cache)),
        ("infiagent_dabench", lambda: fetch_infiagent_dabench(cache)),
        ("dabstep_dev", lambda: fetch_dabstep_dev(cache)),
        ("repoqa", lambda: fetch_repoqa(cache)),
        ("financebench_selective", lambda: fetch_financebench_selective(cache)),
        ("bfcl_subset", lambda: fetch_bfcl_subset(cache)),
    ]:
        print(f"[fetch] {name} ...", flush=True)
        try:
            info = fn()
            info["ok"] = True
        except Exception as exc:
            info = {"dataset": name, "ok": False, "error": repr(exc)}
        results.append(info)
        mb = info.get("bytes", 0) / (1024 * 1024)
        print(f"  -> ok={info['ok']} ({mb:.2f} MB) {info}", flush=True)
    manifest = cache / "manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    return results


if __name__ == "__main__":
    res = fetch_all()
    if not all(r.get("ok") for r in res):
        sys.exit(1)
