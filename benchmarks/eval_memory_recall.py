"""Deterministic memory recall benchmark CLI over tests/fixtures/memory_eval/.

Evaluates Penna's real `select_relevant_memories` against the 48-file / 60-query
bilingual (ZH/EN) gold-labelled recall corpus across 8 categories (45 dev, 15 heldout).

Modes:
  - keyword (default): zero-GPU, deterministic local matcher (< 1s)
  - llm: live OpenAI-compatible model endpoint (e.g., local 24GB RTX 4090 server)

Usage:
  uv run python benchmarks/eval_memory_recall.py
  uv run python benchmarks/eval_memory_recall.py --split heldout
  uv run python benchmarks/eval_memory_recall.py --mode llm --base-url http://127.0.0.1:8080/v1 --model your-model
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.bench_config import load_effective_config  # noqa: E402
from penna.context.memory.store import (  # noqa: E402
    FileMemoryStore,
    select_relevant_memories,
)

DEFAULT_CORPUS_DIR = REPO_ROOT / "tests" / "fixtures" / "memory_eval"


@dataclass(frozen=True)
class QueryEvalRecord:
    """Single evaluated memory recall query outcome."""

    id: str
    split: str
    category: str
    query: str
    recent_tools: tuple[str, ...]
    gold: tuple[str, ...]
    predicted: tuple[str, ...]
    method: str
    tp: int
    fp: int
    fn: int
    exact_match: bool
    latency_ms: float


def _prf(tp: int, fp: int, fn: int) -> tuple[float, float, float]:
    precision = tp / (tp + fp) if (tp + fp) > 0 else (1.0 if fn == 0 else 0.0)
    recall = tp / (tp + fn) if (tp + fn) > 0 else (1.0 if fp == 0 else 0.0)
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return precision, recall, f1


def _load_queries(corpus_dir: Path, *, split: str = "all") -> list[dict[str, Any]]:
    qpath = corpus_dir / "queries.jsonl"
    if not qpath.is_file():
        raise FileNotFoundError(f"Memory eval queries not found: {qpath}")
    rows = [json.loads(ln) for ln in qpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if split != "all":
        rows = [r for r in rows if str(r.get("split") or "") == split]
    return rows


def _summarize_records(records: list[QueryEvalRecord]) -> dict[str, Any]:
    tp = sum(r.tp for r in records)
    fp = sum(r.fp for r in records)
    fn = sum(r.fn for r in records)
    p, rec, micro_f1 = _prf(tp, fp, fn)

    per_query_f1: list[float] = []
    for r in records:
        _, _, qf1 = _prf(r.tp, r.fp, r.fn)
        per_query_f1.append(qf1)
    macro_f1 = (sum(per_query_f1) / len(per_query_f1)) if per_query_f1 else 0.0
    exact = sum(1 for r in records if r.exact_match)
    mean_ms = (sum(r.latency_ms for r in records) / len(records)) if records else 0.0

    by_cat: dict[str, list[QueryEvalRecord]] = defaultdict(list)
    for r in records:
        by_cat[r.category].append(r)

    categories: dict[str, dict[str, Any]] = {}
    for cat in sorted(by_cat):
        items = by_cat[cat]
        ctp = sum(i.tp for i in items)
        cfp = sum(i.fp for i in items)
        cfn = sum(i.fn for i in items)
        cp, crec, cf1 = _prf(ctp, cfp, cfn)
        cexact = sum(1 for i in items if i.exact_match)
        categories[cat] = {
            "queries": len(items),
            "tp": ctp,
            "fp": cfp,
            "fn": cfn,
            "precision": round(cp, 4),
            "recall": round(crec, 4),
            "micro_f1": round(cf1, 4),
            "exact_match_pct": round(100.0 * cexact / len(items), 2) if items else 0.0,
        }

    return {
        "queries": len(records),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": round(p, 4),
        "recall": round(rec, 4),
        "micro_f1": round(micro_f1, 4),
        "macro_f1": round(macro_f1, 4),
        "exact_match": exact,
        "exact_match_pct": round(100.0 * exact / len(records), 2) if records else 0.0,
        "mean_latency_ms": round(mean_ms, 2),
        "by_category": categories,
    }


async def evaluate_corpus(
    *,
    corpus_dir: Path = DEFAULT_CORPUS_DIR,
    split: str = "all",
    mode: str = "keyword",
    model_client: object = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Run Penna's select_relevant_memories across the memory_eval corpus."""
    mem_dir = corpus_dir / "memories"
    if not mem_dir.is_dir():
        raise FileNotFoundError(f"Memory eval memories/ directory not found: {mem_dir}")

    store = FileMemoryStore(root=mem_dir, scope="project")
    headers = store.headers()
    if not headers:
        raise RuntimeError(f"No memory headers scanned from {mem_dir}")

    queries = _load_queries(corpus_dir, split=split)
    if limit is not None and limit >= 0:
        queries = queries[:limit]

    effective_model = model_client if mode == "llm" else None
    records: list[QueryEvalRecord] = []
    started_all = time.perf_counter()

    for q in queries:
        qid = str(q["id"])
        qsplit = str(q.get("split") or "")
        qcat = str(q.get("category") or "")
        prompt = str(q["query"])
        recent_tools = tuple(str(t) for t in (q.get("recent_tools") or []))
        gold = tuple(sorted(str(g) for g in (q.get("gold") or [])))

        t0 = time.perf_counter()
        selection = await select_relevant_memories(
            list(headers),
            prompt,
            effective_model,
            recent_tools=list(recent_tools),
        )
        lat_ms = (time.perf_counter() - t0) * 1000.0
        predicted = tuple(sorted(h.rel for h in selection.headers))

        gold_set = set(gold)
        pred_set = set(predicted)
        tp = len(gold_set & pred_set)
        fp = len(pred_set - gold_set)
        fn = len(gold_set - pred_set)
        records.append(
            QueryEvalRecord(
                id=qid,
                split=qsplit,
                category=qcat,
                query=prompt,
                recent_tools=recent_tools,
                gold=gold,
                predicted=predicted,
                method=selection.method,
                tp=tp,
                fp=fp,
                fn=fn,
                exact_match=(gold_set == pred_set),
                latency_ms=round(lat_ms, 2),
            )
        )

    elapsed_s = round(time.perf_counter() - started_all, 3)
    splits_summary: dict[str, Any] = {"all": _summarize_records(records)}
    for sp in ("dev", "heldout"):
        sp_recs = [r for r in records if r.split == sp]
        if sp_recs:
            splits_summary[sp] = _summarize_records(sp_recs)

    return {
        "corpus_dir": str(corpus_dir),
        "memory_files": len(headers),
        "mode": mode,
        "split": split,
        "elapsed_s": elapsed_s,
        "summary": splits_summary,
        "records": [asdict(r) for r in records],
    }


def render_markdown_report(result: dict[str, Any]) -> str:
    """Format a compact Markdown scorecard for memory recall evaluation."""
    overall = result["summary"]["all"]
    lines = [
        "# Penna Memory Recall Benchmark",
        "",
        f"- **Mode**: `{result['mode']}` | **Split**: `{result['split']}` | "
        f"**Memory Files**: `{result['memory_files']}` | **Queries**: `{overall['queries']}` | "
        f"**Elapsed**: `{result['elapsed_s']}s`",
        "",
        "## Split Summary",
        "",
        "| Split | Queries | Precision | Recall | Micro F1 | Macro F1 | Exact Match | TP / FP / FN | Mean Lat (ms) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for sp_name, sp in result["summary"].items():
        lines.append(
            f"| `{sp_name}` | {sp['queries']} | {sp['precision']:.4f} | {sp['recall']:.4f} | "
            f"**{sp['micro_f1']:.4f}** | {sp['macro_f1']:.4f} | "
            f"{sp['exact_match']}/{sp['queries']} ({sp['exact_match_pct']:.1f}%) | "
            f"{sp['tp']} / {sp['fp']} / {sp['fn']} | {sp['mean_latency_ms']:.2f} |"
        )

    lines.extend([
        "",
        "## Per-Category Breakdown (All Evaluated Queries)",
        "",
        "| Category | Queries | Precision | Recall | Micro F1 | Exact Match | TP / FP / FN |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for cat, stats in overall["by_category"].items():
        lines.append(
            f"| `{cat}` | {stats['queries']} | {stats['precision']:.4f} | {stats['recall']:.4f} | "
            f"{stats['micro_f1']:.4f} | {stats['exact_match_pct']:.1f}% | "
            f"{stats['tp']} / {stats['fp']} / {stats['fn']} |"
        )

    misses = [r for r in result["records"] if not r["exact_match"]]
    if misses:
        lines.extend(["", f"## Imperfect Queries ({len(misses)})", ""])
        for m in misses[:25]:
            lines.append(
                f"- `{m['id']}` (`{m['split']}`/`{m['category']}`, `{m['method']}`): "
                f"gold=`{m['gold']}` vs pred=`{m['predicted']}`"
            )
    return "\n".join(lines).rstrip() + "\n"


def _build_llm_client(args: argparse.Namespace) -> object:
    from penna.model.client import OpenAIModel

    return OpenAIModel(
        base_url=args.base_url,
        model=args.model,
        api_key=args.api_key,
        timeout_s=float(args.timeout),
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Evaluate Penna Memory Recall on tests/fixtures/memory_eval/.")
    p.add_argument("--corpus-dir", default=str(DEFAULT_CORPUS_DIR), help="Path to memory_eval corpus directory")
    p.add_argument("--split", choices=("all", "dev", "heldout"), default="all", help="Query split to evaluate")
    p.add_argument("--mode", choices=("keyword", "llm"), default="keyword", help="Recall mode: keyword (zero-GPU) or llm")
    p.add_argument("--config", default="", help="Optional benchmark config JSON path")
    p.add_argument("--base-url", default=None, help="OpenAI-compatible endpoint base URL (llm mode)")
    p.add_argument("--model", default=None, help="Model ID (llm mode)")
    p.add_argument("--api-key", default=None, help="API key (llm mode)")
    p.add_argument("--timeout", type=float, default=60.0, help="Per-query timeout in seconds (llm mode)")
    p.add_argument("--limit", type=int, default=None, help="Evaluate only the first N queries")
    p.add_argument("--json-out", default="", help="Optional output path for full JSON report")
    p.add_argument("--md-out", default="", help="Optional output path for Markdown report")
    p.add_argument("--min-f1", type=float, default=None, help="Optional CI gate: exit 1 if overall micro_f1 < threshold")
    args = p.parse_args(argv)
    cfg, _, _ = load_effective_config(
        config_path=args.config or None,
        require_explicit_exists=bool(args.config),
    )
    if args.base_url is None:
        args.base_url = cfg.base_url
    if args.model is None:
        args.model = cfg.model
    if args.api_key is None:
        args.api_key = cfg.api_key
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    client = _build_llm_client(args) if args.mode == "llm" else None
    try:
        result = asyncio.run(
            evaluate_corpus(
                corpus_dir=Path(args.corpus_dir),
                split=args.split,
                mode=args.mode,
                model_client=client,
                limit=args.limit,
            )
        )
    finally:
        if client is not None and hasattr(client, "aclose"):
            try:
                asyncio.run(client.aclose())
            except Exception:
                pass

    md = render_markdown_report(result)
    print(md, end="")

    if args.json_out:
        out_p = Path(args.json_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.md_out:
        md_p = Path(args.md_out)
        md_p.parent.mkdir(parents=True, exist_ok=True)
        md_p.write_text(md, encoding="utf-8")

    overall_f1 = float(result["summary"]["all"]["micro_f1"])
    if args.min_f1 is not None and overall_f1 < args.min_f1:
        print(f"FAIL: micro_f1 {overall_f1:.4f} < --min-f1 {args.min_f1:.4f}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
