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
import math
import re
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Mapping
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


_LME_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "been", "by", "did", "do", "does",
        "for", "from", "had", "has", "have", "how", "i", "in", "is", "it", "me", "my",
        "of", "on", "or", "our", "she", "he", "that", "the", "their", "them", "there",
        "these", "they", "this", "to", "was", "we", "were", "what", "when", "where",
        "which", "who", "why", "will", "with", "would", "you", "your",
    }
)
_LME_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]+")


def _lme_tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _LME_TOKEN_RE.findall(text.lower()):
        if raw.isascii():
            if len(raw) >= 2 and raw not in _LME_STOPWORDS:
                tokens.append(raw)
        else:
            if len(raw) == 1:
                tokens.append(raw)
            else:
                for i in range(len(raw) - 1):
                    tokens.append(raw[i : i + 2])
    return tokens


def _lme_session_to_text(session: object) -> str:
    if isinstance(session, str):
        return session
    if isinstance(session, Mapping):
        msgs = session.get("messages") or session.get("turns") or session.get("content")
        if msgs is not None:
            return _lme_session_to_text(msgs)
        return json.dumps(dict(session), ensure_ascii=False)
    if isinstance(session, list):
        parts: list[str] = []
        for turn in session:
            if isinstance(turn, Mapping):
                role = str(turn.get("role") or "")
                content = str(turn.get("content") or "")
                parts.append(f"{role}: {content}" if role else content)
            else:
                parts.append(str(turn))
        return "\n".join(parts)
    return str(session)


def _lme_parse_dataset(dataset_path: Path) -> list[dict[str, object]]:
    if not dataset_path.is_file():
        raise FileNotFoundError(f"LongMemEval dataset not found: {dataset_path}")
    raw_text = dataset_path.read_text(encoding="utf-8").strip()
    if not raw_text:
        return []
    if raw_text.startswith("["):
        loaded = json.loads(raw_text)
        if not isinstance(loaded, list):
            raise ValueError(f"Expected JSON list in {dataset_path}")
        return [item for item in loaded if isinstance(item, dict)]
    rows: list[dict[str, object]] = []
    for line in raw_text.splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _lme_rank_sessions(
    query: str,
    sessions: list[tuple[str, str, str]],
) -> list[tuple[str, float, float, str]]:
    """Deterministically rank (session_id, date_key, text) by IDF-weighted BM25 + recency tiebreak."""
    q_tokens = _lme_tokenize(query)
    if not q_tokens or not sessions:
        return []
    q_unique = list(dict.fromkeys(q_tokens))
    num_docs = len(sessions)

    doc_counters: list[Counter[str]] = []
    doc_lens: list[int] = []
    df: Counter[str] = Counter()
    for _sid, _date_key, text in sessions:
        toks = _lme_tokenize(text)
        cnt = Counter(toks)
        doc_counters.append(cnt)
        doc_lens.append(max(1, len(toks)))
        for tok in cnt:
            df[tok] += 1

    avg_dl = sum(doc_lens) / max(1, num_docs)
    k1 = 1.2
    b = 0.75

    order_indices = list(range(num_docs))
    if all(bool(d.strip()) for _, d, _ in sessions):
        order_indices.sort(key=lambda idx: (sessions[idx][1], idx))
    recency_rank: dict[int, float] = {}
    denom = max(1, num_docs - 1)
    for pos, doc_idx in enumerate(order_indices):
        recency_rank[doc_idx] = pos / denom

    min_hits = 1 if len(q_unique) <= 1 else max(2, math.ceil(len(q_unique) * 0.4))
    scored: list[tuple[str, float, float, str]] = []
    for idx, (sid, _date_key, text) in enumerate(sessions):
        cnt = doc_counters[idx]
        hits = sum(1 for tok in q_unique if cnt[tok] > 0)
        if hits < min_hits:
            continue
        bm25 = 0.0
        dl = doc_lens[idx]
        for tok in q_unique:
            tf = cnt[tok]
            if tf <= 0:
                continue
            idf = math.log(1.0 + (num_docs - df[tok] + 0.5) / (df[tok] + 0.5))
            bm25 += idf * ((tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * dl / avg_dl)))
        coverage = hits / len(q_unique)
        recency_boost = 1.0 + (0.65 * recency_rank[idx] if coverage >= 0.4 else 0.1 * recency_rank[idx])
        final_score = bm25 * recency_boost
        scored.append((sid, final_score, coverage, text))

    scored.sort(key=lambda item: (item[1], item[2]), reverse=True)
    return scored


def evaluate_longmemeval_corpus(
    dataset_path: Path,
    *,
    mode: str = "keyword",
    limit: int | None = None,
) -> dict[str, object]:
    """Deterministically evaluate a LongMemEval-format JSON corpus for Recall@K, recency, and abstention."""
    if mode != "keyword":
        raise ValueError(
            f"LongMemEval deterministic evaluator supports only mode='keyword', got {mode!r}"
        )
    started = time.perf_counter()
    items = _lme_parse_dataset(dataset_path)
    if limit is not None and limit >= 0:
        items = items[:limit]

    records: list[dict[str, object]] = []
    recall_total = 0
    r1_hits = 0
    r3_hits = 0
    r5_hits = 0

    ku_total = 0
    ku_hits = 0

    abs_total = 0
    abs_tp = 0
    abs_fp = 0
    abs_fn = 0

    by_type_stats: dict[str, dict[str, int]] = defaultdict(
        lambda: {"queries": 0, "recall_total": 0, "r1": 0, "r3": 0, "r5": 0, "abstained": 0}
    )

    for idx, row in enumerate(items):
        qid = str(row.get("question_id") or f"lme_{idx:04d}")
        qtype = str(row.get("question_type") or "unknown")
        question = str(row.get("question") or "")
        raw_sessions = row.get("haystack_sessions")
        sessions_list = raw_sessions if isinstance(raw_sessions, list) else []
        raw_sids = row.get("haystack_session_ids")
        sids_list = raw_sids if isinstance(raw_sids, list) else []
        raw_dates = row.get("haystack_dates")
        dates_list = raw_dates if isinstance(raw_dates, list) else []

        sessions: list[tuple[str, str, str]] = []
        for s_idx, sess in enumerate(sessions_list):
            if s_idx < len(sids_list) and str(sids_list[s_idx]).strip():
                sid = str(sids_list[s_idx])
            elif isinstance(sess, Mapping) and sess.get("session_id"):
                sid = str(sess["session_id"])
            else:
                sid = f"session_{s_idx}"
            if s_idx < len(dates_list) and str(dates_list[s_idx]).strip():
                d_str = str(dates_list[s_idx])
            elif isinstance(sess, Mapping) and sess.get("date"):
                d_str = str(sess["date"])
            else:
                d_str = ""
            sessions.append((sid, d_str, _lme_session_to_text(sess)))

        raw_ans_sids = row.get("answer_session_ids")
        answer_sids = (
            [str(s) for s in raw_ans_sids if str(s).strip()]
            if isinstance(raw_ans_sids, list)
            else []
        )
        ans_set = set(answer_sids)
        is_abstention = (
            "abstention" in qtype.lower()
            or qid.lower().endswith("_abs")
            or len(answer_sids) == 0
        )
        is_ku = qtype.lower() == "knowledge-update"

        ranked = _lme_rank_sessions(question, sessions)
        pred_sids = [sid for sid, _sc, _cov, _txt in ranked[:5]]
        abstained = len(pred_sids) == 0

        hit_at_1 = bool(pred_sids[:1] and pred_sids[0] in ans_set)
        hit_at_3 = any(sid in ans_set for sid in pred_sids[:3])
        hit_at_5 = any(sid in ans_set for sid in pred_sids[:5])

        if is_abstention:
            abs_total += 1
            if abstained:
                abs_tp += 1
            else:
                abs_fn += 1
        else:
            recall_total += 1
            if hit_at_1:
                r1_hits += 1
            if hit_at_3:
                r3_hits += 1
            if hit_at_5:
                r5_hits += 1
            if abstained:
                abs_fp += 1

        ku_correct: bool | None = None
        if is_ku and not is_abstention:
            ku_total += 1
            raw_ans = row.get("answer")
            ans_str = str(raw_ans).strip().lower() if raw_ans is not None else ""
            top_text = ranked[0][3].lower() if ranked else ""
            latest_target = answer_sids[-1] if answer_sids else ""
            ans_match = (not ans_str) or (ans_str in top_text)
            ku_correct = bool(pred_sids and pred_sids[0] == latest_target and ans_match)
            if ku_correct:
                ku_hits += 1

        t_stat = by_type_stats[qtype]
        t_stat["queries"] += 1
        if abstained:
            t_stat["abstained"] += 1
        if not is_abstention:
            t_stat["recall_total"] += 1
            if hit_at_1:
                t_stat["r1"] += 1
            if hit_at_3:
                t_stat["r3"] += 1
            if hit_at_5:
                t_stat["r5"] += 1

        records.append(
            {
                "question_id": qid,
                "question_type": qtype,
                "is_abstention": is_abstention,
                "answer_session_ids": answer_sids,
                "predicted_session_ids": pred_sids,
                "abstained": abstained,
                "hit_at_1": hit_at_1,
                "hit_at_3": hit_at_3,
                "hit_at_5": hit_at_5,
                "knowledge_update_correct": ku_correct,
                "top_score": round(ranked[0][1], 4) if ranked else 0.0,
            }
        )

    abs_p, abs_r, abs_f1 = _prf(abs_tp, abs_fp, abs_fn)
    ku_acc = round(ku_hits / ku_total, 4) if ku_total else 0.0
    r1 = round(r1_hits / recall_total, 4) if recall_total else 0.0
    r3 = round(r3_hits / recall_total, 4) if recall_total else 0.0
    r5 = round(r5_hits / recall_total, 4) if recall_total else 0.0

    by_type_summary: dict[str, dict[str, object]] = {}
    for qtype in sorted(by_type_stats):
        st = by_type_stats[qtype]
        rt = st["recall_total"]
        by_type_summary[qtype] = {
            "queries": st["queries"],
            "abstained": st["abstained"],
            "recall_at_1": round(st["r1"] / rt, 4) if rt else 0.0,
            "recall_at_3": round(st["r3"] / rt, 4) if rt else 0.0,
            "recall_at_5": round(st["r5"] / rt, 4) if rt else 0.0,
        }

    elapsed_s = round(time.perf_counter() - started, 3)
    return {
        "dataset_path": str(dataset_path),
        "mode": mode,
        "elapsed_s": elapsed_s,
        "summary": {
            "queries": len(records),
            "recall_queries": recall_total,
            "recall_at_1": r1,
            "recall_at_3": r3,
            "recall_at_5": r5,
            "knowledge_update_recency_accuracy": ku_acc,
            "knowledge_update": {
                "total": ku_total,
                "correct": ku_hits,
                "recency_accuracy": ku_acc,
            },
            "abstention_precision": round(abs_p, 4),
            "abstention_recall": round(abs_r, 4),
            "abstention_f1": round(abs_f1, 4),
            "abstention": {
                "total": abs_total,
                "tp": abs_tp,
                "fp": abs_fp,
                "fn": abs_fn,
                "precision": round(abs_p, 4),
                "recall": round(abs_r, 4),
                "f1": round(abs_f1, 4),
            },
            "by_question_type": by_type_summary,
        },
        "records": records,
    }


def render_longmemeval_markdown_report(result: Mapping[str, object]) -> str:
    """Format a compact Markdown scorecard for LongMemEval deterministic recall evaluation."""
    raw_summary = result.get("summary")
    summary = raw_summary if isinstance(raw_summary, Mapping) else {}
    lines = [
        "# Penna LongMemEval Recall Benchmark",
        "",
        f"- **Dataset**: `{result.get('dataset_path')}` | **Mode**: `{result.get('mode')}` | "
        f"**Queries**: `{summary.get('queries', 0)}` | **Elapsed**: `{result.get('elapsed_s', 0.0)}s`",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Recall@1 | {summary.get('recall_at_1', 0.0):.4f} |",
        f"| Recall@3 | {summary.get('recall_at_3', 0.0):.4f} |",
        f"| Recall@5 | {summary.get('recall_at_5', 0.0):.4f} |",
        f"| Knowledge-Update Recency Accuracy | {summary.get('knowledge_update_recency_accuracy', 0.0):.4f} |",
        f"| Abstention Precision | {summary.get('abstention_precision', 0.0):.4f} |",
        f"| Abstention Recall | {summary.get('abstention_recall', 0.0):.4f} |",
        f"| Abstention F1 | {summary.get('abstention_f1', 0.0):.4f} |",
    ]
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
    p.add_argument("--longmemeval", default="", help="Optional LongMemEval-format JSON path to evaluate instead of memory_eval")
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
    if args.longmemeval:
        if args.mode != "keyword":
            print(
                f"ERROR: --longmemeval only supports --mode keyword (got --mode {args.mode}).",
                file=sys.stderr,
            )
            return 2
        lme_result = evaluate_longmemeval_corpus(
            Path(args.longmemeval),
            mode=args.mode,
            limit=args.limit,
        )
        md = render_longmemeval_markdown_report(lme_result)
        print(md, end="")
        if args.json_out:
            out_p = Path(args.json_out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(lme_result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if args.md_out:
            md_p = Path(args.md_out)
            md_p.parent.mkdir(parents=True, exist_ok=True)
            md_p.write_text(md, encoding="utf-8")
        return 0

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
