"""架構指標：重構前後用同一支腳本量，數字才能比較。

用法：python scripts/arch_metrics.py [--mypy] [--json]

量的東西（全部從原始碼的 AST 算，不靠人工清點）：
  query_lines / query_breaks   runtime/loop.py 的 query() 行數與它自己函式本體裡的 break 數（不含巢狀函式）
  terminal_sites               runtime/loop.py 裡建立 Terminal 變體（或呼叫 make_terminal）的函式與次數
  done_sites                   runtime/loop.py 裡建立 Done 事件的函式與次數
  turn_stage_lines             runtime/loop.py 的 TurnRunner 每個方法的行數
  agent_objects                AgentContext 或拆開後的 RunConfig / RuntimeServices / AgentScope 各有幾個欄位
  object_optional              runtime/、context/、model/ 裡型別註記含 `object` 的欄位或參數數
  hook_events                  hooks.py 的事件名稱數（EVENTS 常數）
  hook_hooks / hook_kinds      hook 執行類型數（EXECUTORS 登錄表）
  hook_calls                   runtime/ 的迴圈與執行器模組裡，函式名稱含 hook 的呼叫數（寬鬆：連 install_hook_runners 也算）
  hook_dispatch                實際觸發 hook 的位置數：呼叫 run_hooks、self._hooks、*.hooks.run（舊 API）或
                               *.hooks.before_tool/after_call/on_stop/on_model_error（新 API）；包裝函式自己裡面的那一次不算。
                               query_hook_dispatch 只算 query() 自己的函式本體。
  gather_fanout                src/penna 裡對動態集合（*args 或產生器）呼叫 asyncio.gather 的位置數，不含 runtime/limits.py
  spawn_count                  asyncio.ensure_future / create_task 的位置數
  unbounded_sites              沒有上限的並行點：動態 gather（limits.py 以外），加上不在 SPAWN_BOUNDS 裡的
                               ensure_future / create_task（以「檔案:所在函式」認）。SPAWN_BOUNDS 每一項寫明上限從哪裡來；
                               tests/test_concurrency_bounds.py 要求它是空的，而且 SPAWN_BOUNDS 沒有過期的項目
  semaphores                   asyncio.Semaphore / ResizableSemaphore 的建立位置數
  module_singletons            runtime/、context/、model/、task/ 模組層級的可變單例（模組層級把類別實例或 count() 指派給名字）
  mypy_strict_errors           （--mypy）mypy --strict 對 runtime/、context/、model/ 的錯誤數
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src" / "penna"
CORE = ("runtime", "context", "model")
LOOP_MODULES = ("runtime/loop.py", "runtime/executor.py", "runtime/turn.py", "runtime/hooks.py")
IMMUTABLE_CALLS = {"frozenset", "tuple", "compile", "TypeVar", "Timeout", "Literal", "field", "namedtuple",
                   "getLogger", "ContextVar", "Path", "dict", "str", "int", "float", "MappingProxyType", "object"}


def _parse(rel: str) -> ast.Module | None:
    path = PKG / rel
    return ast.parse(path.read_text(encoding="utf-8")) if path.is_file() else None


def _function(tree: ast.Module, name: str) -> ast.AST | None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _own_nodes(fn: ast.AST):
    """函式自己的節點：不進入巢狀的函式、lambda 與類別。"""
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        stack.extend(ast.iter_child_nodes(node))


DISPATCH_WRAPPERS = ("run_hooks", "_hooks")
DISPATCH_METHODS = ("before_tool", "after_call", "on_stop", "on_model_error")


def _is_dispatch(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    name = _dotted(node.func)
    last = name.split(".")[-1]
    if last in DISPATCH_WRAPPERS:
        return True
    owner = name.rsplit(".", 1)[0] if "." in name else ""
    return owner.split(".")[-1] == "hooks" and last in ("run", *DISPATCH_METHODS)


def query_metrics() -> dict:
    tree = _parse("runtime/loop.py")
    fn = _function(tree, "query") if tree else None
    if fn is None:
        return {"query_lines": None, "query_breaks": None, "query_hook_calls": None, "query_hook_dispatch": None}
    return {"query_lines": fn.end_lineno - fn.lineno + 1,
            "query_breaks": sum(isinstance(n, ast.Break) for n in _own_nodes(fn)),
            "query_hook_calls": sum(isinstance(n, ast.Call) and "hook" in _dotted(n.func).lower()
                                    for n in _own_nodes(fn)),
            "query_hook_dispatch": sum(_is_dispatch(n) for n in _own_nodes(fn))}


def turn_metrics() -> dict:
    """runtime/loop.py 裡決定請求結束狀態的位置：建立 Terminal 變體（或呼叫 make_terminal）的函式與次數，
    以及 TurnRunner 每個方法的行數。query() 的行數小，不能只是因為把程式碼搬進一個大方法。"""
    tree = _parse("runtime/loop.py")
    if tree is None:
        return {"terminal_sites": None, "done_sites": None, "turn_stage_lines": None}
    sites: dict[str, int] = {}
    done_sites: dict[str, int] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = [_dotted(c.func).split(".")[-1] for c in _own_nodes(fn) if isinstance(c, ast.Call)]
            n = sum(name.startswith("Terminal") or name == "make_terminal" for name in names)
            if n:
                sites[fn.name] = sites.get(fn.name, 0) + n
            if (d := names.count("Done")):
                done_sites[fn.name] = done_sites.get(fn.name, 0) + d
    stages: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "TurnRunner":
            stages = {m.name: m.end_lineno - m.lineno + 1 for m in node.body
                      if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))}
    return {"terminal_sites": sites, "done_sites": done_sites, "turn_stage_lines": stages}


def hook_dispatch() -> dict:
    """每個模組實際觸發 hook 的位置數（不含 runtime/hooks.py 本身與包裝函式自己裡面的那一次）。"""
    sites: dict[str, int] = {}
    for py in sorted(PKG.rglob("*.py")):
        rel = py.relative_to(PKG).as_posix()
        if rel == "runtime/hooks.py":
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"))
        wrappers = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name in DISPATCH_WRAPPERS]
        inside = {id(c) for w in wrappers for c in ast.walk(w)}
        n = sum(_is_dispatch(c) and id(c) not in inside for c in ast.walk(tree))
        if n:
            sites[rel] = n
    return {"hook_dispatch_total": sum(sites.values()), "hook_dispatch": sites}


def _dataclass_fields(cls: ast.ClassDef) -> list[str]:
    out = []
    for node in cls.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            ann = ast.unparse(node.annotation)
            if not ann.startswith("ClassVar"):
                out.append(node.target.id)
    return out


def agent_objects() -> dict:
    found: dict[str, int] = {}
    for py in sorted((PKG / "runtime").glob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name in ("AgentContext", "RunConfig", "RuntimeServices",
                                                                "AgentScope", "Agent"):
                found[node.name] = len(_dataclass_fields(node))
    return found


def object_optional() -> dict:
    hits: list[str] = []
    for sub in CORE:
        for py in sorted((PKG / sub).rglob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                anns = []
                if isinstance(node, ast.AnnAssign):
                    anns.append(node.annotation)
                elif isinstance(node, ast.arg) and node.annotation is not None:
                    anns.append(node.annotation)
                for ann in anns:
                    text = ast.unparse(ann)
                    if re.search(r"\bobject\b", text):
                        hits.append(f"{py.relative_to(PKG).as_posix()}:{node.lineno}: {text}")
    return {"object_annotations": len(hits), "object_annotation_site_list": hits}


def _tuple_len(tree: ast.Module, names: tuple[str, ...]) -> int | None:
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        for t in targets:
            if isinstance(t, ast.Name) and t.id in names and isinstance(node.value, (ast.Tuple, ast.List, ast.Dict)):
                v = node.value
                return len(v.keys) if isinstance(v, ast.Dict) else len(v.elts)
    return None


def _dotted(func: ast.AST) -> str:
    parts = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        parts.append(func.id)
    return ".".join(reversed(parts))


def hook_metrics() -> dict:
    tree = _parse("runtime/hooks.py")
    events = _tuple_len(tree, ("EVENTS", "HOOK_EVENTS")) if tree else None
    kinds = _tuple_len(tree, ("EXECUTORS",)) if tree else None
    sites: dict[str, int] = {}
    for rel in ("runtime/loop.py", "runtime/executor.py", "runtime/turn.py"):
        mod = _parse(rel)
        if mod is None:
            continue
        n = 0
        for node in ast.walk(mod):
            if isinstance(node, ast.Call) and "hook" in _dotted(node.func).lower():
                n += 1
        sites[rel] = n
    return {"hook_events": events, "hook_kinds": kinds, "hook_calls": sites}


# 每一個 ensure_future / create_task 的上限從哪裡來（鍵是「檔案:所在函式」）。新增一個沒列在這裡的就算沒有上限。
SPAWN_BOUNDS: dict[str, str] = {
    "cli/app.py:run_interruptible": "one request or slash command at a time: the task is awaited before the next prompt",
    "cli/idle_wake.py:next_line": "one prompt reader per idle wait; it is finished or cancelled before the next wait starts",
    "cli/launch.py:run_fullscreen": "one full-screen task per process",
    "cli/steering.py:scope": "one input reader per running request",
    "cli/steering.py:_kick": "one pump; a new one starts only after the previous one is done",
    "context/precompute.py:start": "one per Sidecar; the Agent keeps at most one and starts the next only after it is discarded or swapped",
    "context/precompute.py:make": "at most three per summary (shards A, B, C); B and C start only after A streams its first event",
    "model/client.py:_start_reprobe": "at most one per model: the flag is flipped before the task starts",
    "runtime/executor.py:maybe_launch": "early starts are capped at max_parallel_tools per turn",
    "runtime/executor.py:_prepare_early": "one per early start (capped above); the run waits for a tool slot",
    "runtime/executor.py:_call_tool": "one worker-thread future per tool call inside self._slots (max_parallel_tools)",
    "runtime/executor.py:_drain_while": "one runner and one queue reader per batch",
    "runtime/loop.py:_steerable": "one stream pump, one steer-signal waiter and one queue reader per model stream; all settled in finally",
    "runtime/limits.py:bounded_gather": "each task waits on the semaphore before it starts its work",
    "task/runner.py:start": "submit() refuses past limit (max_background_tasks)",
    "tools/bash.py:start": "start() refuses past limit (max_background_jobs)",
    "tools/bash.py:_pump": "one stdout reader (and one stderr reader for a monitor) per background job; start() caps the jobs (max_background_jobs)",
    "tools/mcp.py:start": "one stderr reader per running stdio server; start() returns early while the process exists, close() cancels it",
    "tools/shell.py:collect": "one output reader per running command",
    "tools/worktree.py:run": "one merge per tool call; tool calls wait for a tool slot",
}


def _calls_with_function(tree: ast.AST) -> list[tuple[ast.Call, str]]:
    """每一個呼叫和包住它的最內層函式名稱（模組層級是 "<module>"）。"""
    out: list[tuple[ast.Call, str]] = []

    def visit(node: ast.AST, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            if isinstance(child, ast.Call):
                out.append((child, fn))
            visit(child, inner)

    visit(tree, "<module>")
    return out


def concurrency() -> dict:
    fanout, spawns, sems, unbounded = [], [], [], []
    seen_keys: set[str] = set()
    for py in sorted(PKG.rglob("*.py")):
        rel = py.relative_to(PKG).as_posix()
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node, fn in _calls_with_function(tree):
            name = _dotted(node.func)
            if name.endswith("asyncio.gather") or name == "gather":
                dynamic = any(isinstance(a, (ast.Starred, ast.GeneratorExp)) for a in node.args)
                if dynamic and rel != "runtime/limits.py":
                    fanout.append(f"{rel}:{node.lineno}")
                    unbounded.append(f"{rel}:{node.lineno} gather")
            elif name.split(".")[-1] in ("ensure_future", "create_task"):
                spawns.append(f"{rel}:{node.lineno}")
                key = f"{rel}:{fn}"
                seen_keys.add(key)
                if key not in SPAWN_BOUNDS:
                    unbounded.append(f"{rel}:{node.lineno} spawn in {fn}")
            elif name.split(".")[-1] in ("Semaphore", "BoundedSemaphore", "ResizableSemaphore"):
                sems.append(f"{rel}:{node.lineno}")
    return {"gather_fanout": len(fanout), "gather_fanout_site_list": fanout, "spawn_count": len(spawns),
            "spawn_site_list": spawns, "semaphores": len(sems), "semaphore_site_list": sems,
            "unbounded_sites": len(unbounded), "unbounded_site_list": unbounded,
            "stale_spawn_bounds": sorted(set(SPAWN_BOUNDS) - seen_keys)}


def module_singletons() -> dict:
    hits = []
    for sub in (*CORE, "task"):
        for py in sorted((PKG / sub).rglob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in tree.body:
                if not isinstance(node, (ast.Assign, ast.AnnAssign)) or not isinstance(node.value, ast.Call):
                    continue
                callee = _dotted(node.value.func).split(".")[-1]
                if callee in IMMUTABLE_CALLS or callee.isupper():
                    continue
                if callee[:1].isupper() or callee in ("count", "defaultdict", "deque", "set", "list", "OrderedDict"):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    names = ",".join(ast.unparse(t) for t in targets)
                    hits.append(f"{py.relative_to(PKG).as_posix()}:{node.lineno}: {names} = {callee}(...)")
    return {"module_singletons": len(hits), "module_singleton_site_list": hits}


def mypy_errors() -> int | None:
    cmd = [sys.executable, "-m", "mypy", "--strict", *(f"src/penna/{s}" for s in CORE)]
    try:
        out = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    except OSError:
        return None
    m = re.search(r"Found (\d+) errors?", out)
    if m:
        return int(m.group(1))
    return 0 if "Success" in out else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mypy", action="store_true", help="也跑 mypy --strict（約 30 秒）")
    ap.add_argument("--json", action="store_true", help="輸出完整 JSON（含每個位置）")
    args = ap.parse_args()
    data: dict = {}
    data.update(query_metrics())
    data.update(turn_metrics())
    data["agent_objects"] = agent_objects()
    data.update(object_optional())
    data.update(hook_metrics())
    data.update(hook_dispatch())
    data.update(concurrency())
    data.update(module_singletons())
    if args.mypy:
        data["mypy_strict_errors"] = mypy_errors()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    for k, v in data.items():
        if k.endswith("_list"):
            continue
        print(f"{k:22} {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
