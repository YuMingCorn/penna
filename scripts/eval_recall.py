"""記憶回憶量測：在固定的標準答案資料上跑挑選方法，印出 F1。

用法：python eval_recall.py --src D:/Projects/agent_harness-memory/src --method keyword|model [--split dev] [--repeat 1]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

CORPUS = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "memory_eval"


def score(pred: set[str], gold: set[str]) -> tuple[int, int, int]:
    return len(pred & gold), len(pred - gold), len(gold - pred)


def f1(tp: int, fp: int, fn: int) -> float:
    if tp == 0 and fp == 0 and fn == 0:
        return 1.0
    return 2 * tp / (2 * tp + fp + fn) if tp else 0.0


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--method", default="keyword")
    ap.add_argument("--split", default="dev")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--base-url", default="http://127.0.0.1:8080/v1")
    ap.add_argument("--model", default="inkling-2-mini-sq-10")
    ap.add_argument("--temperature", type=float, default=0.6)
    ap.add_argument("--out", default="")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    sys.path.insert(0, a.src)
    from penna.context import memory as mem  # noqa: E402

    root = CORPUS / "memories"
    layout = mem.MemoryLayout(enabled=True, dir=root, team_dir=root / "team", daily_log=False, source="env")
    headers = mem.scan_headers(layout)
    queries = [json.loads(line) for line in (CORPUS / "queries.jsonl").read_text(encoding="utf-8").splitlines()
               if line.strip()]
    queries = [q for q in queries if a.split == "all" or q["split"] == a.split]
    if a.limit:
        queries = queries[:a.limit]
    model = None
    if a.method == "model":
        from penna.model.client import OpenAIModel
        model = OpenAIModel(base_url=a.base_url, api_key="local", model=a.model, temperature=a.temperature)

    totals = [0, 0, 0]
    per_cat: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    exact = 0
    cat_exact: dict[str, list[int]] = defaultdict(lambda: [0, 0])   # (完全命中數, 題數)
    fallbacks = 0
    errors = 0
    lat: list[float] = []
    rows = []
    for rep in range(a.repeat):
        for q in queries:
            t = time.perf_counter()
            try:
                if a.method == "keyword":
                    picked = mem.keyword_select(headers, q["query"], 5)
                    method = "keyword"
                else:
                    sel = await mem.select_relevant_memories(headers, q["query"], model, 5, recent_tools=q.get("recent_tools") or [])
                    picked, method = sel.headers, sel.method
            except Exception as e:  # noqa: BLE001
                errors += 1
                print(f"ERROR {q['id']}: {e!r}", file=sys.stderr)
                continue
            dt = time.perf_counter() - t
            lat.append(dt)
            if a.method == "model" and method != "model":
                fallbacks += 1
            pred = {h.rel for h in picked}
            gold = set(q["gold"])
            s = score(pred, gold)
            for i in range(3):
                totals[i] += s[i]
                per_cat[q["category"]][i] += s[i]
            exact += pred == gold
            cat_exact[q["category"]][0] += pred == gold
            cat_exact[q["category"]][1] += 1
            rows.append({"rep": rep, "id": q["id"], "category": q["category"], "pred": sorted(pred),
                         "gold": sorted(gold), "method": method, "seconds": round(dt, 2)})
    n = len(rows)
    valid = errors == 0 and n == len(queries) * a.repeat
    print(f"VALID={int(valid)} method={a.method} split={a.split} queries={len(queries)} repeat={a.repeat} done={n} errors={errors} "
          f"fallbacks={fallbacks}")
    print(f"micro_F1={f1(*totals):.3f} exact_match={exact / max(n, 1):.3f} tp/fp/fn={totals} "
          f"latency_median={statistics.median(lat) if lat else 0:.2f}s")
    for cat in sorted(per_cat):
        hit, total = cat_exact[cat]
        print(f"  {cat:20s} F1={f1(*per_cat[cat]):.3f} exact={hit}/{total} tp/fp/fn={per_cat[cat]}")
    if a.out:
        Path(a.out).write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
