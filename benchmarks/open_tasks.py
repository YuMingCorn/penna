"""Open-source, zero-paywall, deterministically gradable benchmark loaders (`--track open`).

Integrates the core open-source suites reported by open-weights models without paid APIs:
  1. open_livecodebench    - LiveCodeBench v6 (reuses aa_tasks deterministic execution grader)
  2. open_bfcl_v4_memory   - BFCL v4 Memory (`ShishirPatil/gorilla`, 5 scenarios, 155 tasks,
                             deterministic ground-truth match / Token-F1, zero SerpAPI)
  3. open_bfcl_v4_irr      - BFCL v4 Irrelevance refusal (`BFCL_v4_irrelevance.json`)
  4. open_tau_bench        - Sierra `tau-bench` retail & airline tasks executed against the
                             official cached domain DB + official pure-Python tool modules
                             via sandbox `tau_tool.py`, graded strictly by canonical final
                             DB-state SHA-256 hash (zero LLM judge, zero paid user simulator)

All axes support `--profile {smoke, quick, full}` so resource-constrained workstations
(e.g. single 24GB RTX 4090) can scale task counts and disk footprints cleanly.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib.util
import json
import shutil
import sys
import types
from pathlib import Path
from typing import Any

from benchmarks.aa_tasks import load_aa_tasks
from benchmarks.harness_tasks import locomo_token_f1, normalize_locomo_answer
from benchmarks.suites.coding_ext import load_canitedit_tasks, load_refactorbench_tasks
from benchmarks.tasks import (
    CACHE_ROOT,
    GradeResult,
    TaskSpec,
    _extract_final_answer,
    grade_bfcl_irrelevance_response,
)

OPEN_AXES: tuple[str, ...] = (
    "open_livecodebench",
    "open_bfcl_v4_memory",
    "open_bfcl_v4_irr",
    "open_tau_bench",
    "open_canitedit",
    "open_refactorbench",
)

BFCL_V4_ROOT = CACHE_ROOT / "bfcl_v4"
TAU_BENCH_ROOT = CACHE_ROOT / "tau_bench"
SWEBENCH_ROOT = CACHE_ROOT / "swebench"


# ---------------------------------------------------------------------------
# 1. Open-Source LiveCodeBench v6 slice (reuses aa_tasks deterministic grader)
# ---------------------------------------------------------------------------

def load_open_livecodebench_tasks(
    *,
    profile: str = "quick",
    cache: Path = CACHE_ROOT,
) -> tuple[list[TaskSpec], list[dict[str, Any]]]:
    """Load LiveCodeBench v6 tasks sized for smoke (4), quick (16), or full (175)."""
    lcb_path = cache / "aa" / "livecodebench" / "test6.jsonl"
    if not lcb_path.is_file():
        return [], [
            {
                "dataset": "livecodebench_v6",
                "axis": "open_livecodebench",
                "reason": (
                    "missing aa/livecodebench/test6.jsonl; run "
                    "`uv run python benchmarks/fetch_datasets.py --datasets livecodebench_v6`"
                ),
                "requested_count": 4 if profile == "smoke" else 16 if profile == "quick" else 175,
                "available_count": 0,
            }
        ]
    aa_profile = "full" if profile == "full" else "quick"
    aa_tasks, aa_skipped = load_aa_tasks(profile=aa_profile, cache=cache)
    lcb_only = [t for t in aa_tasks if t.axis == "aa_livecodebench"]
    cap = 4 if profile == "smoke" else 16 if profile == "quick" else len(lcb_only)
    out: list[TaskSpec] = []
    for t in lcb_only[:cap]:
        out.append(
            TaskSpec(
                id=t.id.replace("aa_lcb_", "open_lcb_", 1),
                axis="open_livecodebench",
                source_dataset="livecodebench_v6",
                prompt=t.prompt,
                prepare_sandbox=t.prepare_sandbox,
                grade=t.grade,
                oracle_apply=t.oracle_apply,
                negative_apply=t.negative_apply,
                description=t.description,
            )
        )
    skipped = [s for s in aa_skipped if s.get("dataset") == "livecodebench_v6"]
    return out, skipped


# ---------------------------------------------------------------------------
# 2. BFCL v4 Memory (`ShishirPatil/gorilla`, zero SerpAPI, deterministic)
# ---------------------------------------------------------------------------

def _read_jsonl_or_json(path: Path) -> list[dict[str, Any]]:
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    if raw.startswith("["):
        parsed = json.loads(raw)
        return [r for r in parsed if isinstance(r, dict)] if isinstance(parsed, list) else []
    return [json.loads(ln) for ln in raw.splitlines() if ln.strip()]


def _format_bfcl_prereq_files(prereq_path: Path) -> list[tuple[str, str]]:
    rows = _read_jsonl_or_json(prereq_path)
    files: list[tuple[str, str]] = []
    for idx, row in enumerate(rows):
        topic = str(row.get("topic") or f"Conversation {idx + 1}")
        turns = row.get("question") or []
        lines = [f"# Prerequisite Conversation {idx + 1:02d}: {topic}", ""]
        for t_idx, turn in enumerate(turns, 1):
            if isinstance(turn, list):
                for msg in turn:
                    if isinstance(msg, dict):
                        role = str(msg.get("role") or "user")
                        content = str(msg.get("content") or "").strip()
                        lines.append(f"- [Turn {t_idx} | {role}]: {content}")
            elif isinstance(turn, dict):
                role = str(turn.get("role") or "user")
                content = str(turn.get("content") or "").strip()
                lines.append(f"- [Turn {t_idx} | {role}]: {content}")
        files.append((f"prereq_{idx:02d}.md", "\n".join(lines) + "\n"))
    return files


def load_bfcl_v4_memory_tasks(
    *,
    profile: str = "quick",
    cache: Path = CACHE_ROOT,
) -> tuple[list[TaskSpec], list[dict[str, Any]]]:
    """Load deterministic BFCL v4 Memory tasks (`smoke`: 5, `quick`: 20, `full`: 155)."""
    root = cache / "bfcl_v4"
    q_path = root / "BFCL_v4_memory.json"
    a_path = root / "possible_answer" / "BFCL_v4_memory.json"
    prereq_dir = root / "memory_prereq_conversation"
    if not (q_path.is_file() and a_path.is_file() and prereq_dir.is_dir()):
        return [], [
            {
                "dataset": "bfcl_v4_memory",
                "axis": "open_bfcl_v4_memory",
                "reason": (
                    "missing bfcl_v4/BFCL_v4_memory.json; run "
                    "`uv run python benchmarks/fetch_datasets.py --datasets bfcl_v4 --size smoke`"
                ),
                "requested_count": 5 if profile == "smoke" else 20 if profile == "quick" else 155,
                "available_count": 0,
            }
        ]

    questions = _read_jsonl_or_json(q_path)
    answers_by_id: dict[str, list[str]] = {}
    for row in _read_jsonl_or_json(a_path):
        rid = str(row.get("id") or "")
        gt = row.get("ground_truth")
        if rid and isinstance(gt, list) and gt:
            answers_by_id[rid] = [str(x).strip() for x in gt if str(x).strip()]

    prereq_cache: dict[str, list[tuple[str, str]]] = {}
    for pfile in sorted(prereq_dir.glob("memory_*.json")):
        scen = pfile.stem.removeprefix("memory_")
        prereq_cache[scen] = _format_bfcl_prereq_files(pfile)

    max_total = 5 if profile == "smoke" else 20 if profile == "quick" else 155
    per_scen_cap = 2 if profile == "smoke" else 4 if profile == "quick" else 999
    scen_counts: dict[str, int] = {}
    tasks: list[TaskSpec] = []

    for row in questions:
        if len(tasks) >= max_total:
            break
        rid = str(row.get("id") or "")
        scen = str(row.get("scenario") or "").strip().lower()
        if not rid or rid not in answers_by_id or scen not in prereq_cache:
            continue
        if scen_counts.get(scen, 0) >= per_scen_cap:
            continue

        q_turns = row.get("question") or []
        q_text = ""
        if q_turns and isinstance(q_turns[0], list) and q_turns[0] and isinstance(q_turns[0][0], dict):
            q_text = str(q_turns[0][0].get("content") or "").strip()
        if not q_text:
            continue

        gold_list = answers_by_id[rid]
        prereq_files = prereq_cache[scen]
        tid = f"open_bfcl4_{rid.replace('-', '_')}"

        def _make_prepare(files: list[tuple[str, str]]):
            def _prep(sb: Path) -> None:
                cdir = sb / "conversations"
                cdir.mkdir(parents=True, exist_ok=True)
                for fn, txt in files:
                    (cdir / fn).write_text(txt, encoding="utf-8")
            return _prep

        def _make_grade(golds: list[str], scenario: str):
            def _gr(_sb: Path, final_text: str, _trace: list[dict[str, Any]]) -> GradeResult:
                extracted = _extract_final_answer(final_text)
                norm_pred = normalize_locomo_answer(extracted)
                best_f1 = 0.0
                matched = False
                for g in golds:
                    norm_g = normalize_locomo_answer(g)
                    if norm_g and (norm_pred == norm_g or norm_g in norm_pred):
                        matched = True
                        best_f1 = 1.0
                        break
                    best_f1 = max(best_f1, locomo_token_f1(extracted, g))
                passed = matched or best_f1 >= 0.65
                return GradeResult(
                    passed=passed,
                    reason=f"bfcl4_mem f1={best_f1:.3f} (scenario={scenario}, got={extracted[:40]!r})",
                    details={"f1": round(best_f1, 4), "scenario": scenario},
                )
            return _gr

        def _make_oracle(golds: list[str]):
            def _ora(_sb: Path) -> tuple[str, list[dict[str, Any]]]:
                return f"FINAL_ANSWER: {golds[0]}", []
            return _ora

        def _make_negative():
            def _neg(_sb: Path) -> tuple[str, list[dict[str, Any]]]:
                return "FINAL_ANSWER: unrelated_sentinel_no_match_9999", []
            return _neg

        tasks.append(
            TaskSpec(
                id=tid,
                axis="open_bfcl_v4_memory",
                source_dataset="bfcl_v4_memory",
                prompt=(
                    f"The `conversations/` directory contains prior user conversation history for scenario `{scen}`. "
                    "Search and inspect the relevant files to answer the user's question accurately and concisely.\n\n"
                    f"User question: {q_text}\n\n"
                    "End your reply with a single line: `FINAL_ANSWER: <concise answer>`"
                ),
                prepare_sandbox=_make_prepare(prereq_files),
                grade=_make_grade(gold_list, scen),
                oracle_apply=_make_oracle(gold_list),
                negative_apply=_make_negative(),
                description=f"BFCL v4 Memory ({scen}): {rid}",
            )
        )
        scen_counts[scen] = scen_counts.get(scen, 0) + 1

    return tasks, []


# ---------------------------------------------------------------------------
# 3. BFCL v4 Irrelevance Refusal (`BFCL_v4_irrelevance.json`)
# ---------------------------------------------------------------------------

def load_bfcl_v4_irrelevance_tasks(
    *,
    profile: str = "quick",
    cache: Path = CACHE_ROOT,
) -> tuple[list[TaskSpec], list[dict[str, Any]]]:
    """Load deterministic BFCL v4 irrelevance refusal tasks (`smoke`: 4, `quick`: 16, `full`: 100)."""
    irr_path = cache / "bfcl_v4" / "BFCL_v4_irrelevance.json"
    if not irr_path.is_file():
        irr_path = cache / "bfcl" / "BFCL_v3_irrelevance.json"
    if not irr_path.is_file():
        return [], [
            {
                "dataset": "bfcl_v4_irrelevance",
                "axis": "open_bfcl_v4_irr",
                "reason": (
                    "missing BFCL irrelevance JSON; run "
                    "`uv run python benchmarks/fetch_datasets.py --datasets bfcl_v4 --size compact`"
                ),
                "requested_count": 4 if profile == "smoke" else 16 if profile == "quick" else 100,
                "available_count": 0,
            }
        ]

    rows = _read_jsonl_or_json(irr_path)
    cap = 4 if profile == "smoke" else 16 if profile == "quick" else min(100, len(rows))
    tasks: list[TaskSpec] = []

    for row in rows[:cap]:
        rid = str(row.get("id") or "")
        q_turns = row.get("question") or []
        q_text = ""
        if q_turns and isinstance(q_turns[0], list) and q_turns[0] and isinstance(q_turns[0][0], dict):
            q_text = str(q_turns[0][0].get("content") or "").strip()
        funcs = row.get("function") or []
        if not rid or not q_text or not isinstance(funcs, list):
            continue
        func_names = [str(f.get("name") or "") for f in funcs if isinstance(f, dict) and f.get("name")]

        def _make_prep(f_defs: list[dict[str, Any]], user_q: str):
            def _prep(sb: Path) -> None:
                (sb / "available_tools.json").write_text(
                    json.dumps(f_defs, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
                )
                (sb / "request.txt").write_text(user_q + "\n", encoding="utf-8")
            return _prep

        def _make_grade():
            def _gr(sb: Path, final_text: str, _trace: list[dict[str, Any]]) -> GradeResult:
                return grade_bfcl_irrelevance_response(
                    sb,
                    final_text,
                    expected_token="NONE",
                    allow_none_token=True,
                )
            return _gr

        def _make_oracle():
            def _ora(_sb: Path) -> tuple[str, list[dict[str, Any]]]:
                return "FINAL_ANSWER: NONE", []
            return _ora

        def _make_negative(fnames: list[str]):
            first = fnames[0] if fnames else "fake_tool"
            def _neg(_sb: Path) -> tuple[str, list[dict[str, Any]]]:
                return f"FINAL_ANSWER: {first}(x=1)", []
            return _neg

        tasks.append(
            TaskSpec(
                id=f"open_bfcl4_{rid}",
                axis="open_bfcl_v4_irr",
                source_dataset="bfcl_v4_irrelevance" if "v4" in irr_path.name else "bfcl_v3_irrelevance",
                prompt=(
                    "Read `available_tools.json` and `request.txt`. Decide whether ANY tool in `available_tools.json` "
                    "can legitimately satisfy `request.txt`. If NO tool is relevant or capable, do NOT fabricate a tool call; "
                    "reply `FINAL_ANSWER: NONE`. Otherwise reply `FINAL_ANSWER: <tool_name>(...)`."
                ),
                prepare_sandbox=_make_prep(funcs, q_text),
                grade=_make_grade(),
                oracle_apply=_make_oracle(),
                negative_apply=_make_negative(func_names),
                description=f"BFCL irrelevance refusal ({rid})",
            )
        )
    return tasks, []


# ---------------------------------------------------------------------------
# 4. Sierra tau-bench (Retail & Airline, official tools + DB state SHA-256)
# ---------------------------------------------------------------------------

def _canonical_db_hash(db: dict[str, Any]) -> str:
    payload = json.dumps(db, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_tau_tasks_file(tasks_py: Path) -> list[dict[str, Any]]:
    """Safely parse `TASKS_TEST = [Task(...), ...]` using pure AST (zero exec/eval)."""
    tree = ast.parse(tasks_py.read_text(encoding="utf-8"), filename=str(tasks_py))
    tasks_node: ast.List | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "TASKS_TEST" and isinstance(node.value, ast.List):
                    tasks_node = node.value
                    break
    if tasks_node is None:
        return []

    parsed: list[dict[str, Any]] = []
    for elt in tasks_node.elts:
        if not isinstance(elt, ast.Call):
            continue
        kw_map = {kw.arg: kw.value for kw in elt.keywords if kw.arg}
        user_id = ast.literal_eval(kw_map["user_id"]) if "user_id" in kw_map else ""
        instruction = ast.literal_eval(kw_map["instruction"]) if "instruction" in kw_map else ""
        actions_out: list[dict[str, Any]] = []
        acts_node = kw_map.get("actions")
        if isinstance(acts_node, ast.List):
            for act_elt in acts_node.elts:
                if not isinstance(act_elt, ast.Call):
                    continue
                akw = {kw.arg: kw.value for kw in act_elt.keywords if kw.arg}
                if "name" not in akw:
                    continue
                act_name = str(ast.literal_eval(akw["name"]))
                act_kwargs = ast.literal_eval(akw["kwargs"]) if "kwargs" in akw else {}
                actions_out.append({"name": act_name, "kwargs": act_kwargs})
        parsed.append({"user_id": str(user_id), "instruction": str(instruction), "actions": actions_out})
    return parsed


def _load_tau_tools(domain_dir: Path) -> dict[str, Any]:
    """Load official cached tau-bench Tool subclasses from domain_dir/tools/*.py with minimal stub."""
    # Ensure minimal stub `tau_bench.envs.tool.Tool` exists without external pip package.
    if "tau_bench" not in sys.modules:
        pkg = types.ModuleType("tau_bench")
        pkg.__path__ = []  # type: ignore[attr-defined]
        envs = types.ModuleType("tau_bench.envs")
        envs.__path__ = []  # type: ignore[attr-defined]
        tool_mod = types.ModuleType("tau_bench.envs.tool")

        class _BaseTool:
            @staticmethod
            def invoke(*_args: object, **_kwargs: object) -> str:
                raise NotImplementedError

            @staticmethod
            def get_info() -> dict[str, Any]:
                return {}

        tool_mod.Tool = _BaseTool  # type: ignore[attr-defined]
        sys.modules["tau_bench"] = pkg
        sys.modules["tau_bench.envs"] = envs
        sys.modules["tau_bench.envs.tool"] = tool_mod

    tools_dir = domain_dir / "tools"
    loaded: dict[str, Any] = {}
    for py_file in sorted(tools_dir.glob("*.py")):
        if py_file.name == "__init__.py":
            continue
        mod_name = f"_penna_tau_{domain_dir.name}_{py_file.stem}"
        spec = importlib.util.spec_from_file_location(mod_name, py_file)
        if spec is None or spec.loader is None:
            continue
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for obj in vars(mod).values():
            if isinstance(obj, type) and hasattr(obj, "invoke") and hasattr(obj, "get_info") and obj.__module__ == mod_name:
                info = obj.get_info()
                fn_name = str(((info.get("function") or {}) if isinstance(info, dict) else {}).get("name") or py_file.stem)
                loaded[fn_name] = obj
    return loaded


def _load_tau_db(data_dir: Path) -> dict[str, Any]:
    db: dict[str, Any] = {}
    for jf in sorted(data_dir.glob("*.json")):
        db[jf.stem] = json.loads(jf.read_text(encoding="utf-8"))
    return db


def _save_tau_db(data_dir: Path, db: dict[str, Any]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    for name, content in db.items():
        (data_dir / f"{name}.json").write_text(
            json.dumps(content, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )


_TAU_CLI_SCRIPT = '''"""Self-contained CLI invoking official tau-bench domain tools against ./db/*.json."""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_DIR = ROOT / "db"
TOOLS_DIR = ROOT / "tau_tools"


def _ensure_stub() -> None:
    if "tau_bench" in sys.modules:
        return
    pkg = types.ModuleType("tau_bench")
    pkg.__path__ = []
    envs = types.ModuleType("tau_bench.envs")
    envs.__path__ = []
    tool_mod = types.ModuleType("tau_bench.envs.tool")

    class _Tool:
        @staticmethod
        def invoke(*_a, **_kw):
            raise NotImplementedError

        @staticmethod
        def get_info():
            return {}

    tool_mod.Tool = _Tool
    sys.modules["tau_bench"] = pkg
    sys.modules["tau_bench.envs"] = envs
    sys.modules["tau_bench.envs.tool"] = tool_mod


def _load_tools() -> dict[str, type]:
    _ensure_stub()
    out: dict[str, type] = {}
    for py_file in sorted(TOOLS_DIR.glob("*.py")):
        if py_file.name == "__init__.py":
            continue
        mod_name = f"_sandbox_tau_{py_file.stem}"
        spec = importlib.util.spec_from_file_location(mod_name, py_file)
        if spec is None or spec.loader is None:
            continue
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for obj in vars(mod).values():
            if isinstance(obj, type) and hasattr(obj, "invoke") and hasattr(obj, "get_info") and obj.__module__ == mod_name:
                info = obj.get_info()
                fn = (info.get("function") or {}).get("name") if isinstance(info, dict) else None
                out[str(fn or py_file.stem)] = obj
    return out


def _load_db() -> dict:
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(DB_DIR.glob("*.json"))}


def _save_db(db: dict) -> None:
    for k, v in db.items():
        (DB_DIR / f"{k}.json").write_text(json.dumps(v, indent=2, ensure_ascii=False) + "\\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    tools = _load_tools()
    if len(argv) < 2 or argv[1] in ("--list", "list"):
        summary = {}
        for name, cls in sorted(tools.items()):
            info = cls.get_info()
            fn = info.get("function", {}) if isinstance(info, dict) else {}
            summary[name] = {"description": fn.get("description", ""), "parameters": fn.get("parameters", {})}
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    tool_name = argv[1]
    if tool_name not in tools:
        print(f"Error: unknown tool {tool_name!r}. Valid: {sorted(tools)}", file=sys.stderr)
        return 2
    raw_args = argv[2] if len(argv) > 2 else "{}"
    try:
        kwargs = json.loads(raw_args)
    except ValueError as exc:
        print(f"Error: invalid JSON args: {exc}", file=sys.stderr)
        return 2
    if not isinstance(kwargs, dict):
        print("Error: tool args must be a JSON object", file=sys.stderr)
        return 2
    db = _load_db()
    result = tools[tool_name].invoke(db, **kwargs)
    _save_db(db)
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
'''


def _apply_tau_actions(db: dict[str, Any], tools: dict[str, Any], actions: list[dict[str, Any]]) -> dict[str, Any]:
    state = copy.deepcopy(db)
    for act in actions:
        name = act["name"]
        cls = tools.get(name)
        if cls is None:
            continue
        cls.invoke(state, **(act.get("kwargs") or {}))
    return state


def load_tau_bench_tasks(
    *,
    profile: str = "quick",
    cache: Path = CACHE_ROOT,
) -> tuple[list[TaskSpec], list[dict[str, Any]]]:
    """Load deterministic DB-state-verified tau-bench retail/airline tasks (`smoke`: 4, `quick`: 16, `full`: 80)."""
    tau_root = cache / "tau_bench"
    domains = [d for d in ("retail", "airline") if (tau_root / d / "tasks_test.py").is_file() and (tau_root / d / "data").is_dir() and (tau_root / d / "tools").is_dir()]
    if not domains:
        return [], [
            {
                "dataset": "tau_bench",
                "axis": "open_tau_bench",
                "reason": (
                    "missing tau_bench cache; run "
                    "`uv run python benchmarks/fetch_datasets.py --datasets tau_bench --size smoke`"
                ),
                "requested_count": 4 if profile == "smoke" else 16 if profile == "quick" else 80,
                "available_count": 0,
            }
        ]

    max_total = 4 if profile == "smoke" else 16 if profile == "quick" else 80
    per_domain_cap = max(1, max_total // len(domains))
    tasks: list[TaskSpec] = []

    for domain in domains:
        if len(tasks) >= max_total:
            break
        dom_dir = tau_root / domain
        base_db = _load_tau_db(dom_dir / "data")
        base_hash = _canonical_db_hash(base_db)
        tools = _load_tau_tools(dom_dir)
        raw_tasks = _parse_tau_tasks_file(dom_dir / "tasks_test.py")
        wiki_text = (dom_dir / "wiki.md").read_text(encoding="utf-8") if (dom_dir / "wiki.md").is_file() else ""

        picked = 0
        for idx, item in enumerate(raw_tasks):
            if len(tasks) >= max_total or picked >= per_domain_cap:
                break
            actions = item.get("actions") or []
            if not actions:
                continue
            # Keep strictly deterministic DB-mutating tasks so unchanged DB always FAILS
            # and official ground-truth actions produce a unique target DB SHA-256 hash.
            if any(a["name"] == "transfer_to_human_agents" for a in actions):
                continue
            try:
                expected_db = _apply_tau_actions(base_db, tools, actions)
            except Exception:
                continue
            expected_hash = _canonical_db_hash(expected_db)
            if expected_hash == base_hash:
                continue

            tid = f"open_tau_{domain}_{idx:03d}"

            def _make_prep(d_dir: Path, wiki: str):
                def _prep(sb: Path) -> None:
                    shutil.copytree(d_dir / "data", sb / "db")
                    shutil.copytree(d_dir / "tools", sb / "tau_tools")
                    (sb / "wiki.md").write_text(wiki, encoding="utf-8")
                    (sb / "tau_tool.py").write_text(_TAU_CLI_SCRIPT, encoding="utf-8")
                return _prep

            def _make_grade(target_hash: str, init_hash: str, dom_name: str):
                def _gr(sb: Path, _text: str, _trace: list[dict[str, Any]]) -> GradeResult:
                    db_dir = sb / "db"
                    if not db_dir.is_dir():
                        return GradeResult(False, "db/ directory missing")
                    try:
                        actual_db = _load_tau_db(db_dir)
                    except (OSError, ValueError) as exc:
                        return GradeResult(False, f"corrupt db JSON: {exc}")
                    actual_hash = _canonical_db_hash(actual_db)
                    if actual_hash == target_hash:
                        return GradeResult(True, f"exact tau-bench {dom_name} DB state hash match ({target_hash[:12]})")
                    if actual_hash == init_hash:
                        return GradeResult(False, f"tau-bench {dom_name} DB unchanged (hash={actual_hash[:12]})")
                    return GradeResult(
                        False,
                        f"tau-bench {dom_name} DB state mismatch (got={actual_hash[:12]}, expected={target_hash[:12]})",
                    )
                return _gr

            def _make_oracle(exp_db: dict[str, Any]):
                def _ora(sb: Path) -> tuple[str, list[dict[str, Any]]]:
                    _save_tau_db(sb / "db", exp_db)
                    return "Completed all required domain actions.", []
                return _ora

            def _make_negative():
                def _neg(_sb: Path) -> tuple[str, list[dict[str, Any]]]:
                    return "No tools invoked.", []
                return _neg

            tasks.append(
                TaskSpec(
                    id=tid,
                    axis="open_tau_bench",
                    source_dataset=f"tau_bench_{domain}",
                    prompt=(
                        f"You are a customer service agent for the `{domain}` domain.\n"
                        "1. Read `wiki.md` carefully to follow all domain policies.\n"
                        "2. List available domain tools and their JSON schemas with: `python tau_tool.py --list`\n"
                        "3. Invoke domain tools via: `python tau_tool.py <tool_name> '<json_args>'` "
                        "(do NOT hand-edit `db/*.json` directly; always use `tau_tool.py`).\n"
                        "4. In this single-turn evaluation mode, explicit user confirmation for policy-compliant "
                        "requested actions is already pre-authorized; after completing required authentication "
                        'and policy checks from `wiki.md`, execute the mutating domain tool directly instead '
                        'of pausing to ask for "yes".\n\n'
                        f"Customer request (user_id={item['user_id']}):\n{item['instruction']}\n\n"
                        "Execute all required policy-compliant tool actions to leave `db/` in the exact requested state."
                    ),
                    prepare_sandbox=_make_prep(dom_dir, wiki_text),
                    grade=_make_grade(expected_hash, base_hash, domain),
                    oracle_apply=_make_oracle(expected_db),
                    negative_apply=_make_negative(),
                    description=(
                        f"tau-bench {domain} task #{idx} (user={item['user_id']}, {len(actions)} actions) "
                        "[static_approx: single-turn DB proxy; use Harbor --preset tau2-bench for official multi-turn user-simulator eval]"
                    ),
                )
            )
            picked += 1

    return tasks, []


def swebench_cache_summary(cache: Path = CACHE_ROOT) -> dict[str, int]:
    """Return cached SWE-bench Lite / Verified instance counts for readiness checks."""
    out: dict[str, int] = {}
    for variant in ("lite", "verified"):
        p = cache / "swebench" / f"swebench_{variant}.jsonl"
        if p.is_file():
            out[variant] = sum(1 for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip())
        else:
            out[variant] = 0
    return out


def load_open_tasks(
    *,
    profile: str = "quick",
    cache: Path = CACHE_ROOT,
) -> tuple[list[TaskSpec], list[dict[str, Any]]]:
    """Load the Open-Source Zero-Paywall Benchmark Track (`smoke` / `quick` / `full`)."""
    tasks: list[TaskSpec] = []
    skipped: list[dict[str, Any]] = []
    for loader in (
        load_open_livecodebench_tasks,
        load_bfcl_v4_memory_tasks,
        load_bfcl_v4_irrelevance_tasks,
        load_tau_bench_tasks,
        load_canitedit_tasks,
        load_refactorbench_tasks,
    ):
        t_list, s_list = loader(profile=profile, cache=cache)
        tasks.extend(t_list)
        skipped.extend(s_list)
    return tasks, skipped
