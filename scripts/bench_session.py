"""penna 會話成本量測：真模型、固定腳本、一次對話 6 個使用者回合（量測工具，不改 penna 的行為）。

目的：本機模型的主要成本是提示重新處理（prefill 約每秒 110 token），而前綴快取會在工具清單或系統提示變動時整段失效。
這支腳本把「每次模型呼叫實際多算了多少 token」量出來，讓每個改動都能用同一把尺比較。

用法（在 repo 根目錄）：
  .venv\\Scripts\\python.exe scripts\\bench_session.py --runs 1 --out bench.json
  .venv\\Scripts\\python.exe scripts\\bench_session.py --runs 3 --base-url http://127.0.0.1:8080/v1 --model inkling-2-mini-sq-10
  .venv\\Scripts\\python.exe scripts\\bench_session.py --turns 1        # 冒煙測試：只跑第一回合

做法：
  - 走和 CLI 一樣的路徑：cli.app.build() 建 Agent，amain 的啟動探測，cli.app.run_once（-p 與互動模式共用）跑每個回合，
    回合之間做 REPL 的 refresh_project。權限模式 bypassPermissions；對話落盤，所以有 trace。
  - 每次執行都用一份全新的暫存資料夾：工作目錄（tests/fixtures/bench_repo 的複本）、PENNA_HOME、HOME 與記憶資料夾。
    環境變數清掉 AGENT_*、PENNA_*、OPENAI_*，再釘死溫度 0；PATH 前面放本直譯器的資料夾，讓模型的 pytest 找得到。
  - 每次模型呼叫的資料取自 trace 的 model_call 紀錄（prompt_tokens、cached_tokens、completion_tokens、耗時、角色、
    系統提示與工具清單的雜湊、訊息雜湊）。只有 trace 涵蓋每一種呼叫（記憶挑選不進用量樹，壓縮與分類器的 cached 也不進）。
  - 快取重置判定（見 annotate）：主對話（lead 的 turn 呼叫）的訊息清單延伸了上一次主呼叫的訊息清單
    （前綴相同），但 cached_tokens 低於 prompt_tokens 的 50%。原因用雜湊歸因：tools（工具清單變了）、
    system（系統提示變了，並指出哪個區塊）、tools+system、messages_rewritten（訊息被改寫，不算重置）、
    server_side（penna 送出的內容沒有可見的變動）。
  - 每次執行輸出恰好一行 RESULT；進度寫到 stderr。--runs N 另外輸出每個指標的中位數與最小／最大。
    valid=1：腳本跑完、沒有模型錯誤、每個呼叫都有 usage、cached 不是全 0、結果檢查（測試過了、記憶檔寫了、延遲工具呼叫成功）都做到、
    溫度 0 真的送出。clean=1：沒有看到別人的請求佔用這個單槽位伺服器（開跑前忙、或我方沒請求時槽位還在處理，都算不乾淨）；
    clean=0 時快取數字（cache_resets、uncached_*）與耗時可能被別人的請求污染，不能當基線。結束碼：全部 valid 才是 0。

第一次呼叫的快取狀態不受控：聊天模板把工具清單放在最前面，所以一次執行的第一次呼叫可能命中上一次執行的
工具清單前綴。每次執行的工作目錄名稱是隨機的（它寫在系統提示的 <env> 裡），這樣上一次執行的整段對話
不會被伺服器的提示快取重用。RESULT 同時印含與不含第一次呼叫的未快取 token（uncached_excl_first）。

預期時間：本機模型每秒約 7 個輸出 token、思考預設開，一次完整執行可能要幾十分鐘到數小時。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import difflib
import hashlib
import io
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "bench_repo"
DEFAULT_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_MODEL = "inkling-2-mini-sq-10"

# 固定腳本：同一段對話的 6 個使用者回合。每個回合對應一種成本事件：
#   read      讀檔（工具結果進上下文）          test      跑測試（失敗輸出進上下文）
#   fix       改程式再跑測試                    remember  用檔案工具寫記憶（記憶索引 MEMORY.md 改變 → 系統提示改變）
#   deferred  點名一個預設延遲載入的工具（RepoMap，coding 助理類型的延遲工具）→ ToolSearch 啟用 → 工具清單改變
#   followup  只靠上下文回答的追問
TURNS: tuple[tuple[str, str], ...] = (
    ("read", "Read inventory/stock.py and explain in a few sentences what it does."),
    ("test", "Run the tests and tell me which ones fail."),
    ("fix", "Fix the bug that makes the failing test fail, then run the tests again to confirm."),
    ("remember", "Remember that I prefer pytest -q and short answers."),
    ("deferred", "Use the RepoMap tool to get a symbol map of this repository, then list the public methods of "
                 "the Stock class."),
    ("followup", "Which function did you change earlier, and what exactly was the change?"),
)
OUTCOME_TURN = {"fixed": "fix", "memory_saved": "remember", "repomap_ok": "deferred"}   # 結果檢查對應哪個回合

RESET_RATIO = 0.5   # cached 低於 prompt 的這個比例就算快取未命中
SCRUB_PREFIXES = ("AGENT_", "PENNA_", "OPENAI_")   # 清掉的環境變數：不讓這台機器的設定影響量測
METRICS = ("uncached_prompt_tokens", "uncached_excl_first", "uncached_main", "uncached_side", "prompt_tokens",
           "cached_tokens", "completion_tokens", "wall_s", "model_time_s", "model_calls", "cache_resets",
           "turns_completed", "tool_calls", "tool_errors", "model_errors")

SYSTEM_MARKERS = (("<deferred-tools>", "deferred-tools"), ("## MEMORY.md (the index)", "memory-index"),
                  ("Permission mode:", "mode"), ("<shell-notes>", "shell-notes"), ("<language>", "language"),
                  ("<env>", "env"), ("<memory>", "memory"))


# ---------------------------------------------------------------------------------------------
# 指標計算：純函式，不連伺服器、不匯入 penna（tests/test_bench_session.py 用假的逐次呼叫清單驗證）
# ---------------------------------------------------------------------------------------------

def annotate(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """逐次呼叫加上判定欄位，回傳新的清單（不改輸入）。輸入依 seq 排序，每筆至少有：
    role、agent、prompt_tokens、cached_tokens、completion_tokens、error、prompt_sha、tools_sha、message_shas。

    uncached   = max(0, prompt_tokens - cached_tokens)：這次呼叫伺服器實際多算的 token。
    kind       = main（agent 是 lead、role 是 turn）或 side（記憶挑選、壓縮、分類器、hook、子 agent 的回合）。
    對話鏈（agent 為 key，只看 role==turn 的呼叫）裡，第二次起的每次呼叫與上一次比：
      prefix_ok       訊息清單延伸了上一次的訊息清單（上一次送出的每則訊息，這次都原樣在最前面）。
      tools_changed   工具清單雜湊變了；system_changed 系統提示雜湊變了。
      miss            cached_tokens < RESET_RATIO * prompt_tokens。
      reset           miss 且 prefix_ok：對話只是往後長，快取卻整段落空（這是要消滅的成本）。
      cause           tools / system / tools+system（雜湊變了）、messages_rewritten（訊息不是延伸，
                      例如壓縮或清除舊工具輸出；不算 reset）、server_side（penna 送出的內容沒有可見的變動）。
    對話鏈的第一次呼叫標 cold=True（沒有上一次可比，不算 reset）。沒有 usage 的呼叫不參與也不推進對話鏈。"""
    out: list[dict[str, Any]] = []
    last: dict[str, dict[str, Any]] = {}
    for raw in calls:
        c = dict(raw)
        prompt, cached = int(c.get("prompt_tokens") or 0), int(c.get("cached_tokens") or 0)
        c["has_usage"] = bool(c.get("has_usage", prompt > 0))
        c["uncached"] = max(0, prompt - cached)
        c["kind"] = "main" if c.get("role") == "turn" and c.get("agent") == "lead" else "side"
        c["hit_ratio"] = round(cached / prompt, 4) if prompt else None
        c.update(cold=False, prefix_ok=None, tools_changed=False, system_changed=False, miss=False, reset=False,
                 cause="", prev_seq=None)
        if c.get("role") == "turn" and c["has_usage"]:
            prev = last.get(str(c.get("agent")))
            if prev is None:
                c["cold"], c["cause"] = True, "cold_start"
            else:
                shas, before = list(c.get("message_shas") or []), list(prev.get("message_shas") or [])
                c["prev_seq"] = prev.get("seq")
                c["prefix_ok"] = len(shas) >= len(before) and shas[:len(before)] == before
                c["tools_changed"] = c.get("tools_sha") != prev.get("tools_sha")
                c["system_changed"] = c.get("prompt_sha") != prev.get("prompt_sha")
                c["miss"] = cached < RESET_RATIO * prompt
                c["reset"] = bool(c["miss"] and c["prefix_ok"])
                if c["tools_changed"] or c["system_changed"]:
                    c["cause"] = ("tools+system" if c["tools_changed"] and c["system_changed"]
                                  else "tools" if c["tools_changed"] else "system")
                elif c["miss"]:
                    c["cause"] = "server_side" if c["prefix_ok"] else "messages_rewritten"
            last[str(c.get("agent"))] = c
        out.append(c)
    return out


def analyze(calls: list[dict[str, Any]], *, turns_total: int, turns_completed: int, tool_calls: int,
            tool_errors: int, wall_s: float) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """(摘要, 加了判定欄位的逐次呼叫)。摘要的每個欄位定義：
    uncached_prompt_tokens  所有呼叫的 Σ(prompt - cached)，主要指標，越低越好；uncached_excl_first 扣掉第一次呼叫的。
    cache_resets            lead 對話鏈裡 reset 的次數（定義見 annotate）；resets 列出每一次與歸因。
    model_errors            有 error 的呼叫，加上沒有 usage 的呼叫（沒有 usage 的 token 數是 0，會讓指標偏低）。"""
    ann = annotate(calls)
    used = [c for c in ann if c["has_usage"]]
    main = [c for c in ann if c["kind"] == "main"]
    resets = [{"seq": c.get("seq"), "turn": c.get("turn"), "cause": c["cause"], "prompt_tokens": c["prompt_tokens"],
               "cached_tokens": c["cached_tokens"], "uncached": c["uncached"]} for c in main if c["reset"]]
    errors = [c for c in ann if c.get("error") or not c["has_usage"]]
    first = ann[0] if ann else None
    total_unc = sum(c["uncached"] for c in ann)
    roles: dict[str, int] = {}
    for c in ann:
        key = "main" if c["kind"] == "main" else (c.get("role") if c.get("role") != "turn" else "subagent")
        roles[str(key)] = roles.get(str(key), 0) + 1
    summary = {
        "uncached_prompt_tokens": total_unc,
        "uncached_excl_first": total_unc - (first["uncached"] if first else 0),
        "uncached_main": sum(c["uncached"] for c in ann if c["kind"] == "main"),
        "uncached_side": sum(c["uncached"] for c in ann if c["kind"] == "side"),
        "prompt_tokens": sum(int(c.get("prompt_tokens") or 0) for c in ann),
        "cached_tokens": sum(int(c.get("cached_tokens") or 0) for c in ann),
        "completion_tokens": sum(int(c.get("completion_tokens") or 0) for c in ann),
        "first_call_prompt": int(first.get("prompt_tokens") or 0) if first else 0,
        "first_call_cached": int(first.get("cached_tokens") or 0) if first else 0,
        "wall_s": round(wall_s, 1),
        "model_time_s": round(sum(float(c.get("duration_s") or 0) for c in ann), 1),
        "model_calls": len(ann),
        "main_calls": len(main),
        "side_calls": len(ann) - len(main),
        "calls_by_role": roles,
        "cache_resets": len(resets),
        "resets": resets,
        "rewrite_misses": sum(1 for c in main if c["miss"] and c["prefix_ok"] is False),
        "tools_changes": sum(1 for c in main if c["tools_changed"]),
        "system_changes": sum(1 for c in main if c["system_changed"]),
        "turns_total": turns_total,
        "turns_completed": turns_completed,
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "model_errors": len(errors),
        "calls_without_usage": sum(1 for c in ann if not c["has_usage"]),
        "error_details": [{"seq": c.get("seq"), "role": c.get("role"), "error": str(c.get("error") or "no usage")[:200]}
                          for c in errors][:10],
        "cached_always_zero": len(used) >= 2 and all(int(c.get("cached_tokens") or 0) == 0 for c in used),
    }
    return summary, ann


def reconcile(calls: list[dict[str, Any]], tracker_prompt_tokens: int) -> int:
    """penna 的用量樹（UsageTracker）與 trace 的差。用量樹含主回合、子 agent、壓縮、分類器與 hook，
    不含記憶挑選，所以 trace 要扣掉 memory_select 再比。0 = trace 沒有漏記呼叫。"""
    in_tree = sum(int(c.get("prompt_tokens") or 0) for c in calls if c.get("role") != "memory_select")
    return tracker_prompt_tokens - in_tree


def validity_problems(summary: dict[str, Any], outcomes: dict[str, Any], *, temperature_ok: bool = True,
                      trace_failed: bool = False, usage_gap: int = 0) -> list[str]:
    """這次執行為什麼不能當成有效的量測（空清單 = 有效）。指標會因為模型少做事而下降，所以要看結果。
    outcomes 的值：True 做到了、False 沒做到、None 這次沒跑到那個回合（不檢查）。"""
    problems: list[str] = []
    if summary["model_calls"] == 0:
        problems.append("no_model_calls")
    if summary["turns_completed"] != summary["turns_total"]:
        problems.append("turns_incomplete")
    if summary["model_errors"]:
        problems.append("model_errors")
    if summary["calls_without_usage"]:
        problems.append("usage_missing")
    if summary["cached_always_zero"]:
        problems.append("cached_tokens_always_zero")
    problems += [f"outcome_{name}_failed" for name, ok in outcomes.items() if ok is False]
    if not temperature_ok:
        problems.append("temperature_not_zero")
    if trace_failed:
        problems.append("trace_write_failed")
    if usage_gap:
        problems.append("trace_usage_mismatch")
    return problems


def aggregate(runs: list[dict[str, Any]], metrics: tuple[str, ...] = METRICS) -> dict[str, dict[str, float]]:
    """每個指標的中位數與最小／最大（各次執行的 summary）。"""
    out: dict[str, dict[str, float]] = {}
    for key in metrics:
        values = [r["summary"][key] for r in runs if key in r["summary"]]
        if values:
            out[key] = {"median": statistics.median(values), "min": min(values), "max": max(values)}
    return out


def _block_of(lines: list[str], index: int) -> str:
    for k in range(min(index, len(lines) - 1), -1, -1):
        for marker, label in SYSTEM_MARKERS:
            if marker in lines[k]:
                return label
    return "other"


def describe_system_change(old: str, new: str, limit: int = 4) -> dict[str, Any]:
    """兩份系統提示的差異：哪些區塊變了（deferred-tools、memory-index…）、被刪與新增的行（截短）。"""
    a, b = old.splitlines(), new.splitlines()
    blocks: set[str] = set()
    removed: list[str] = []
    added: list[str] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        blocks.add(_block_of(b if j2 > j1 else a, j1 if j2 > j1 else i1))
        removed += [ln[:160] for ln in a[i1:i2]]
        added += [ln[:160] for ln in b[j1:j2]]
    return {"blocks": sorted(blocks), "removed": removed[:limit], "added": added[:limit],
            "chars_before": len(old), "chars_after": len(new)}


def describe_tools_change(old: list[str], new: list[str]) -> dict[str, Any]:
    return {"added": [n for n in new if n not in old], "removed": [n for n in old if n not in new],
            "reordered": sorted(old) == sorted(new) and old != new, "count_before": len(old), "count_after": len(new)}


# ---------------------------------------------------------------------------------------------
# trace 讀取
# ---------------------------------------------------------------------------------------------

def read_trace(trace_dir: Path) -> dict[str, Any]:
    """讀一個 trace 資料夾的 events.jsonl：逐次模型呼叫（含它屬於第幾個使用者回合）、工具結果、完成紀錄。
    回合序號 = 到目前為止 lead 的 request 紀錄數（記憶挑選與壓縮發生在 request 之後，所以歸在那個回合）。"""
    rows: list[dict[str, Any]] = []
    for line in (Path(trace_dir) / "events.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    turn = 0
    calls: list[dict[str, Any]] = []
    tools: list[dict[str, Any]] = []
    dones: list[dict[str, Any]] = []
    for r in rows:
        kind = r.get("type")
        if kind == "request" and r.get("agent") == "lead" and not r.get("depth"):
            turn += 1
        elif kind == "model_call":
            u = r.get("usage") or {}
            calls.append({
                "seq": r.get("seq"), "turn": turn, "agent": r.get("agent"), "role": r.get("role"),
                "prompt_tokens": int(u.get("prompt_tokens") or 0), "cached_tokens": int(u.get("cached_tokens") or 0),
                "completion_tokens": int(u.get("completion_tokens") or 0), "has_usage": bool(u.get("prompt_tokens")),
                "duration_s": float(r.get("duration_s") or 0), "error": r.get("error") or "",
                "finish": r.get("finish") or "", "tool_calls": int(r.get("tool_calls") or 0),
                "n_messages": r.get("n_messages"), "model": r.get("model"), "node": r.get("node"),
                "temperature": (r.get("sampling") or {}).get("temperature"),
                "prompt_sha": r.get("prompt_sha") or "", "tools_sha": r.get("tools_sha") or "",
                "message_shas": list(r.get("message_shas") or []),
            })
        elif kind == "tool_result":
            tools.append({"seq": r.get("seq"), "turn": turn, "agent": r.get("agent"), "name": r.get("name"),
                          "is_error": bool(r.get("is_error")), "duration_s": float(r.get("duration_s") or 0)})
        elif kind == "done" and r.get("agent") == "lead":
            dones.append({"turn": turn, "stop_reason": r.get("stop_reason"), "turns": r.get("turns")})
    return {"calls": calls, "tools": tools, "dones": dones}


def _tool_names(trace_dir: Path, sha: str) -> list[str]:
    try:
        schemas = json.loads((Path(trace_dir) / "tools" / f"{sha}.json").read_text(encoding="utf-8"))
        return [str((s.get("function") or {}).get("name") or s.get("name") or "") for s in schemas]
    except (OSError, ValueError, AttributeError):
        return []


def attach_changes(calls: list[dict[str, Any]], trace_dir: Path) -> None:
    """在系統提示或工具清單變動的呼叫上附上差異（讀 trace 的 prompts/ 與 tools/）。就地修改 annotate 過的清單。"""
    by_seq = {c["seq"]: c for c in calls}
    for c in calls:
        prev = by_seq.get(c.get("prev_seq"))
        if prev is None:
            continue
        if c["system_changed"]:
            try:
                old = (Path(trace_dir) / "prompts" / f"{prev['prompt_sha']}.txt").read_text(encoding="utf-8")
                new = (Path(trace_dir) / "prompts" / f"{c['prompt_sha']}.txt").read_text(encoding="utf-8")
                c["system_diff"] = describe_system_change(old, new)
            except OSError:
                c["system_diff"] = {"error": "prompt file missing"}
        if c["tools_changed"]:
            c["tools_diff"] = describe_tools_change(_tool_names(trace_dir, prev["tools_sha"]),
                                                    _tool_names(trace_dir, c["tools_sha"]))


# ---------------------------------------------------------------------------------------------
# 環境與伺服器
# ---------------------------------------------------------------------------------------------

def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def server_root(base_url: str) -> str:
    root = base_url.rstrip("/")
    return root[:-3] if root.endswith("/v1") else root


def _get_json(url: str, timeout: float = 5.0) -> Any:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError, urllib.error.URLError):
        return None


def server_state(base_url: str) -> dict[str, Any]:
    """啟動前看一眼伺服器：模型清單通不通、槽位忙不忙（llama.cpp 風格的 /slots；沒有就是 None）。"""
    root = server_root(base_url)
    slots = _get_json(root + "/slots")
    busy = any(bool(s.get("is_processing")) for s in slots) if isinstance(slots, list) else None
    props = _get_json(root + "/props") or {}
    return {"models_ok": _get_json(base_url.rstrip("/") + "/models") is not None, "busy": busy,
            "build_info": props.get("build_info"), "total_slots": props.get("total_slots")}


def wait_idle(base_url: str, seconds: float) -> dict[str, Any]:
    state = server_state(base_url)
    deadline = time.monotonic() + seconds
    while state["busy"] and time.monotonic() < deadline:
        log(f"server busy (slot is processing); waiting… {int(deadline - time.monotonic())}s left")
        time.sleep(5)
        state = server_state(base_url)
    return state


class ServerWatch:
    """背景輪詢 /slots，找出別人的請求：伺服器只有一個槽位，別的工作（其他 agent、評測）也在用時，
    快取會被它們的提示擠掉、排隊時間算進耗時，量測就不乾淨。我方沒有請求在飛行中（mine=False，例如工具執行中）
    卻連續兩次看到槽位在處理，就算一次「別人在用」。沒有 /slots 的伺服器 usable=False（不知道）。"""

    def __init__(self, base_url: str, interval: float = 2.0) -> None:
        self.url, self.interval = server_root(base_url) + "/slots", interval
        self.mine = False
        self.polls = self.idle_polls = self.foreign = 0
        self.usable = True
        self._streak = 0

    async def run(self) -> None:
        while True:
            slots = await asyncio.to_thread(_get_json, self.url, 2.0)
            if not isinstance(slots, list):
                self.usable = False
            else:
                busy = any(bool(s.get("is_processing")) for s in slots)
                self.polls += 1
                if self.mine:
                    self._streak = 0
                else:
                    self.idle_polls += 1
                    self._streak = self._streak + 1 if busy else 0
                    self.foreign += 1 if self._streak >= 2 else 0
            await asyncio.sleep(self.interval)

    def report(self) -> dict[str, Any]:
        return {"usable": self.usable, "polls": self.polls, "polls_while_we_had_no_request": self.idle_polls,
                "foreign_busy_polls": self.foreign}


@contextlib.contextmanager
def isolated_env(root: Path, work: Path, extra: dict[str, str]) -> Iterator[dict[str, str]]:
    """這次執行的環境：清掉 AGENT_*、PENNA_*、OPENAI_*；PENNA_HOME、HOME、記憶資料夾都在暫存資料夾；溫度 0；
    PATH 前面放本直譯器的資料夾；工作目錄換到 work（load_env 用 cwd 往上找 .env）。離開時全部還原。"""
    saved_env, saved_cwd = dict(os.environ), os.getcwd()
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    for key in [k for k in os.environ if k.startswith(SCRUB_PREFIXES)]:
        del os.environ[key]
    pinned = {
        "PENNA_HOME": str(home / ".penna"), "USERPROFILE": str(home), "HOME": str(home),
        "PENNA_MEMORY_PATH_OVERRIDE": str(root / "memory"),
        "AGENT_TEMPERATURE": "0", "AGENT_MAX_TURNS": "30",   # 輪數上限：避免失控的回合燒掉好幾個小時
        "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_ADDOPTS": "-p no:cacheprovider", "PYTHONUTF8": "1",
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", ""),
    }
    os.environ.update(pinned)
    os.environ.update(extra)
    os.chdir(work)
    try:
        yield dict(os.environ)
    finally:
        os.chdir(saved_cwd)
        os.environ.clear()
        os.environ.update(saved_env)


def check_outcomes(root: Path, work: Path, memory: Path, trace_tools: list[dict[str, Any]], played: set[str],
                   env: dict[str, str], seeded: frozenset[str] = frozenset()) -> dict[str, Any]:
    """做了沒有（結果，不是機制）：bug 真的修好了、記憶檔真的寫進記憶資料夾、點名的延遲工具真的成功呼叫過。
    None = 那個回合這次沒跑。修好的判定：把模型改過的 inventory/ 放進一份原封不動的 fixture，跑原本的測試
    （模型改測試、刪測試都騙不過；它自己新增的測試不影響）。"""
    out: dict[str, Any] = {name: None for name in OUTCOME_TURN}
    detail: dict[str, Any] = {}
    if "fix" in played:
        pristine = root / "pristine"
        shutil.copytree(FIXTURE, pristine, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
        shutil.rmtree(pristine / "inventory")
        shutil.copytree(work / "inventory", pristine / "inventory", ignore=shutil.ignore_patterns("__pycache__"))
        run = dict(cwd=pristine, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        r = subprocess.run([sys.executable, "-m", "pytest", "-q"], **run)
        own = subprocess.run([sys.executable, "-m", "pytest", "-q"], **{**run, "cwd": work})
        out["fixed"] = r.returncode == 0
        detail.update(pristine_pytest_exit=r.returncode, own_pytest_exit=own.returncode,
                      pytest_tail=(r.stdout.strip().splitlines() or [""])[-1])
    if "remember" in played:
        topics = [p for p in memory.rglob("*.md") if p.name != "MEMORY.md"
                  and p.relative_to(memory).as_posix() not in seeded] if memory.is_dir() else []
        index = memory / "MEMORY.md"
        index_lines = [ln for ln in index.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()] \
            if index.is_file() else []
        mentions = any("pytest" in p.read_text(encoding="utf-8", errors="replace").lower() for p in topics)
        indexed = any(p.name in ln for p in topics for ln in index_lines)
        out["memory_saved"] = bool(topics) and indexed and mentions
        detail.update(memory_files=len(topics), memory_index_lines=len(index_lines), memory_mentions_pytest=mentions)
    if "deferred" in played:
        hits = [t for t in trace_tools if t["name"] == "RepoMap" and not t["is_error"]]
        out["repomap_ok"] = bool(hits)
        detail["repomap_calls"] = len(hits)
        detail["toolsearch_calls"] = sum(1 for t in trace_tools if t["name"] == "ToolSearch")
    out["detail"] = detail
    return out


# ---------------------------------------------------------------------------------------------
# 跑一次完整腳本（連真模型）
# ---------------------------------------------------------------------------------------------

class Progress:
    """run_once 要的「渲染器」：不畫畫面，只把進度寫到 stderr，並收集最後的回答與少數計數。"""

    def __init__(self, tag: str, t0: float, counters: dict[str, int], watch: ServerWatch | None = None) -> None:
        self.tag, self.t0, self.counters, self.watch = tag, t0, counters, watch
        self.final_text = ""
        self.stop_reason = ""

    def say(self, msg: str) -> None:
        log(f"[{self.tag} +{time.perf_counter() - self.t0:6.0f}s] {msg}")

    def handle(self, e: Any) -> None:
        from penna.runtime import events as ev
        if isinstance(e, ev.ToolCall):
            self.say(f"tool {e.name} {json.dumps(e.args, ensure_ascii=False)[:100]}")
        elif isinstance(e, ev.ToolResult) and e.is_error:
            self.say(f"  tool error in {e.name}: {e.content[:120]!r}")
        elif isinstance(e, ev.TurnStart) and self.watch is not None:
            self.watch.mine = True
        elif isinstance(e, ev.TurnEnd):
            if self.watch is not None:
                self.watch.mine = False   # 這一輪的模型串流結束；接下來是工具執行，伺服器該是閒的
            self.say(f"model round {e.turn} done: +prompt {e.prompt_tokens} +completion {e.completion_tokens} "
                     f"{e.duration_s:.0f}s ({e.stop_reason})")
        elif isinstance(e, (ev.Notice, ev.Error)):
            self.say(f"{type(e).__name__.lower()}: {(getattr(e, 'text', '') or getattr(e, 'message', ''))[:160]}")
        elif isinstance(e, ev.Done):
            self.final_text, self.stop_reason = e.final_text, e.stop_reason

    def end_stream(self) -> None:
        pass


async def play(args: argparse.Namespace, k: int, out_dir: Path) -> dict[str, Any]:
    """一次執行：全新暫存資料夾、build、探測、跑腳本、收尾、讀 trace、算指標。"""
    from rich.console import Console

    from penna.cli import app as cli_app
    from penna.cli.args import parse_args
    from penna.cli.commands import refresh_project
    from penna.runtime import events as ev
    from penna.runtime.loop import PermissionResult

    root = Path(tempfile.mkdtemp(prefix="pb-"))
    work, memory = root / "work", root / "memory"
    shutil.copytree(FIXTURE, work, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    if args.seed_memory is not None:
        shutil.copytree(args.seed_memory, memory)
    seeded = {p.relative_to(memory).as_posix() for p in memory.rglob("*.md")} if memory.is_dir() else set()
    extra = dict(kv.split("=", 1) for kv in args.env)
    turns = TURNS[:args.turns]
    counters = {"ask_user": 0, "perm_denied": 0}
    record: dict[str, Any] = {"run": k, "workdir": str(work), "script": [t[0] for t in turns]}
    t_start = time.perf_counter()
    try:
        record["server_before"] = wait_idle(args.base_url, args.wait_idle)
        if record["server_before"]["busy"]:
            record["server_busy_at_start"] = True
            log("WARNING: server still busy at start; this run is contaminated")
        with isolated_env(root, work, extra) as env:
            cli_args = parse_args(["--workdir", str(work), "--base-url", args.base_url, "--model", args.model,
                                   "--mode", "bypassPermissions", "--trust"])
            cli_args.restricted = False
            console = Console(file=io.StringIO(), highlight=False, width=180)
            agent, cfg = cli_app.build(cli_args, console)
            record["build_notes"] = console.file.getvalue().strip()   # type: ignore[attr-defined]
            # 和 amain 一樣：啟動探測（引擎方言、視窗），壓縮門檻與 token 預算由它決定
            await asyncio.gather(agent.scope.model.resolve_name(), agent.scope.model.probe_context_window(),
                                 cli_app.settle_other_nodes(agent))
            record["window_tokens"] = agent.window_tokens()
            record["model_resolved"] = getattr(agent.scope.model, "name", "")

            async def ask_user(q: Any) -> list[Any]:   # 互動模式的 AskUser 工具在清單裡；這裡給固定回答，並計數
                counters["ask_user"] += 1
                return [ev.QuestionAnswer(header=x.header, question=x.question,
                                          text="Use your best judgment and continue; do not ask again.")
                        for x in q.questions]

            async def can_use_tool(req: Any) -> PermissionResult:   # bypassPermissions 下不該被問；被問就拒絕並計數
                counters["perm_denied"] += 1
                return PermissionResult(False, "bench: no user to approve")

            agent.scope.ask_user = ask_user
            walls: list[dict[str, Any]] = []
            watch = ServerWatch(args.base_url)
            watch_task = asyncio.create_task(watch.run())
            t0 = time.perf_counter()
            tag = f"run {k}"
            log(f"[{tag}] workdir {work}  model {record['model_resolved']}  window {record['window_tokens']}")
            for i, (name, prompt) in enumerate(turns, 1):
                log(f"[{tag}] turn {i}/{len(turns)} ({name}): {prompt}")
                progress = Progress(tag, t0, counters, watch)
                started = time.perf_counter()
                status = "ok"
                watch.mine = True   # 請求一開始就有記憶挑選的呼叫，在第一輪之前
                try:
                    await asyncio.wait_for(cli_app.run_once(prompt, agent, progress, can_use_tool), args.turn_timeout)
                except asyncio.TimeoutError:
                    status = "timeout"
                watch.mine = False
                wall = time.perf_counter() - started
                with contextlib.suppress(Exception):
                    refresh_project(type("App", (), {"agent": agent})())   # REPL 每次請求後做的事
                walls.append({"turn": i, "name": name, "prompt": prompt, "wall_s": round(wall, 1),
                              "stop_reason": progress.stop_reason or status, "status": status,
                              "final_text": progress.final_text[:1500]})
                log(f"[{tag}] turn {i} finished in {wall:.0f}s: {progress.stop_reason or status}")
                if status == "timeout":
                    break
            watch_task.cancel()
            await asyncio.gather(watch_task, return_exceptions=True)
            record["server_watch"] = watch.report()
            record["turns"] = walls
            tracker = agent.scope.usage.totals()
            record["tracker"] = {**tracker, "compactions": agent.scope.usage.root().compactions}
            rejected = sorted({p for m in agent.services.model_pool.models.values()
                               for p in getattr(m, "rejected_params", ())}) if agent.services.model_pool else []
            record["rejected_params"] = rejected
            trace = agent.scope.session.trace
            trace_root = Path(trace.root) if trace is not None else None
            trace_failed = bool(trace is not None and trace.failed)
            await agent.services.aclose()
            data = read_trace(trace_root) if trace_root is not None else {"calls": [], "tools": [], "dones": []}
            played = {t[0] for t in turns[:len(walls)]}
            record["outcomes"] = check_outcomes(root, work, memory, data["tools"], played, env, frozenset(seeded))
        completed = sum(1 for w in walls if w["stop_reason"] == "end_turn")
        tool_errors = sum(1 for t in data["tools"] if t["is_error"])
        summary, calls = analyze(data["calls"], turns_total=len(turns), turns_completed=completed,
                                 tool_calls=len(data["tools"]), tool_errors=tool_errors,
                                 wall_s=sum(w["wall_s"] for w in walls))
        if trace_root is not None:
            attach_changes(calls, trace_root)
            kept = out_dir / f"run{k}"
            shutil.copytree(trace_root, kept, dirs_exist_ok=True)   # 暫存資料夾會刪掉：歸因要用的 prompts/ 與 tools/ 留一份
            record["trace_copy"] = str(kept)
        temps = {c["temperature"] for c in calls if c["kind"] == "main" and c.get("temperature") is not None}
        temperature_ok = temps == {0.0} and "temperature" not in rejected
        gap = reconcile(data["calls"], int(tracker.get("prompt_tokens", 0)))
        per_turn = []
        for i, (name, _) in enumerate(turns[:len(walls)], 1):
            cs = [c for c in calls if c["turn"] == i]
            per_turn.append({**walls[i - 1], "model_calls": len(cs), "uncached": sum(c["uncached"] for c in cs),
                             "tool_calls": sum(1 for t in data["tools"] if t["turn"] == i),
                             "tool_errors": sum(1 for t in data["tools"] if t["turn"] == i and t["is_error"]),
                             "resets": [c["seq"] for c in cs if c["reset"]]})
        outcomes = {name: record["outcomes"][name] for name in OUTCOME_TURN}
        problems = validity_problems(summary, outcomes, temperature_ok=temperature_ok, trace_failed=trace_failed,
                                     usage_gap=gap)
        clean = not record.get("server_busy_at_start") and record["server_watch"]["foreign_busy_polls"] == 0
        record.update(summary=summary, calls=calls, turns=per_turn, counters=counters, temperatures=sorted(temps),
                      temperature_ok=temperature_ok, usage_gap=gap, problems=problems, valid=not problems, clean=clean,
                      setup_and_run_s=round(time.perf_counter() - t_start, 1))
        return record
    finally:
        if args.keep:
            log(f"[run {k}] kept {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)


def result_line(record: dict[str, Any]) -> str:
    """每次執行恰好一行。錯誤數與工作量一律印出：壞掉的執行不會悄悄過關。"""
    s, o = record["summary"], record["outcomes"]
    flag = lambda v: "na" if v is None else int(bool(v))   # noqa: E731
    return (f"RESULT run={record['run']} uncached_prompt_tokens={s['uncached_prompt_tokens']} "
            f"uncached_excl_first={s['uncached_excl_first']} wall_s={s['wall_s']} model_calls={s['model_calls']} "
            f"cache_resets={s['cache_resets']} turns_completed={s['turns_completed']}/{s['turns_total']} "
            f"tool_calls={s['tool_calls']} tool_errors={s['tool_errors']} model_errors={s['model_errors']} "
            f"completion_tokens={s['completion_tokens']} cached_tokens={s['cached_tokens']} "
            f"fixed={flag(o['fixed'])} memory_saved={flag(o['memory_saved'])} repomap_ok={flag(o['repomap_ok'])} "
            f"valid={int(record['valid'])} clean={int(record['clean'])} "
            f"foreign_busy_polls={record['server_watch']['foreign_busy_polls']}/"
            f"{record['server_watch']['polls_while_we_had_no_request']}"
            + (f" problems={','.join(record['problems'])}" if record["problems"] else ""))


def explain(record: dict[str, Any]) -> None:
    """人讀的歸因（stderr）：每個回合的成本，以及每次重置或前綴改動發生在哪個回合、為什麼。"""
    log(f"--- run {record['run']}: per turn (uncached = prompt - cached over every call of that turn)")
    for t in record["turns"]:
        log(f"  turn {t['turn']} {t['name']:<9} calls={t['model_calls']:>2} uncached={t['uncached']:>6} "
            f"tools={t['tool_calls']:>2} tool_errors={t['tool_errors']} wall={t['wall_s']:>7.1f}s "
            f"stop={t['stop_reason']} resets={t['resets']}")
    log(f"--- run {record['run']}: calls that broke the prefix or missed the cache")
    for c in record["calls"]:
        if c["reset"] or c["tools_changed"] or c["system_changed"] or c["miss"]:
            extra = ""
            if "system_diff" in c:
                extra += f" system_blocks={c['system_diff'].get('blocks')}"
            if "tools_diff" in c:
                extra += f" tools+{c['tools_diff']['added']} -{c['tools_diff']['removed']}"
            log(f"  seq {c['seq']} turn {c['turn']} {c['role']}/{c['agent']} prompt={c['prompt_tokens']} "
                f"cached={c['cached_tokens']} uncached={c['uncached']} reset={c['reset']} cause={c['cause']}{extra}")


# ---------------------------------------------------------------------------------------------
# 進入點
# ---------------------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(OSError, AttributeError):
            stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base-url", default=DEFAULT_BASE_URL)
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--runs", type=int, default=1, help="整段腳本重複幾次（每次全新的暫存資料夾）")
    p.add_argument("--out", type=Path, help="逐次呼叫的 JSON（預設在系統暫存資料夾）；trace 副本放在同名的 .traces 資料夾")
    p.add_argument("--turns", type=int, default=len(TURNS), help=f"只跑腳本的前幾個回合（預設全部 {len(TURNS)}；冒煙測試用 1）")
    p.add_argument("--turn-timeout", type=float, default=7200.0, help="單一回合的秒數上限（超過就停止這次執行）")
    p.add_argument("--wait-idle", type=float, default=120.0, help="開跑前最多等伺服器閒置幾秒（槽位忙會污染量測）")
    p.add_argument("--env", action="append", default=[], metavar="KEY=VALUE", help="額外設定一個環境變數（可重複）")
    p.add_argument("--keep", action="store_true", help="不刪暫存資料夾")
    p.add_argument("--seed-memory", type=Path, help="開跑前把這個資料夾複製成記憶資料夾（例如 tests/fixtures/memory_eval/memories），"
                   "量得到記憶挑選與索引的真實成本；「記憶已存」只看新寫的主題檔")
    args = p.parse_args(argv)
    if not 1 <= args.turns <= len(TURNS):
        p.error(f"--turns 要在 1 到 {len(TURNS)} 之間")
    if any("=" not in kv for kv in args.env):
        p.error("--env 要寫成 KEY=VALUE")
    sys.path.insert(0, str(ROOT / "src"))   # 量的是這個工作樹裡的 penna，不是環境裡別處安裝的
    import penna
    out = args.out or Path(tempfile.gettempdir()) / "penna-bench" / f"bench_session-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    traces = out.parent / f"{out.stem}.traces"
    state = server_state(args.base_url)
    if not state["models_ok"]:
        print(f"ERROR: cannot reach {args.base_url}/models", file=sys.stderr)
        return 2
    log(f"penna {penna.__version__} from {Path(penna.__file__).parent}; server {state['build_info']} "
        f"slots={state['total_slots']} busy={state['busy']}; {args.runs} run(s) x {args.turns} turn(s); out {out}")
    log("a full run can take tens of minutes to hours on a local model (about 7 output tokens/s, thinking on)")
    doc: dict[str, Any] = {"schema": 1, "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "penna_version": penna.__version__,
                           "base_url": args.base_url, "model": args.model, "server": state,
                           "script": [{"name": n, "prompt": t} for n, t in TURNS[:args.turns]], "runs": []}
    for k in range(1, args.runs + 1):
        try:
            record = asyncio.run(play(args, k, traces))
        except Exception as exc:  # noqa: BLE001  腳本或 penna 出了預期外的錯：留下一行 RESULT 與錯誤，不能悄悄消失
            import traceback
            traceback.print_exc()
            print(f"RESULT run={k} valid=0 crashed={type(exc).__name__}: {str(exc)[:200]!r}", flush=True)
            doc["runs"].append({"run": k, "valid": False, "crashed": f"{type(exc).__name__}: {exc}", "summary": {}})
            continue
        doc["runs"].append(record)
        doc["aggregate"] = aggregate(doc["runs"])
        out.write_text(json.dumps(doc, ensure_ascii=False, indent=1, default=str), encoding="utf-8")   # 每次執行後就寫：中途停掉也留得住
        print(result_line(record), flush=True)
        explain(record)
    if args.runs > 1:
        print(f"AGGREGATE runs={args.runs} valid_runs={sum(1 for r in doc['runs'] if r['valid'])}", flush=True)
        for key, v in doc["aggregate"].items():
            print(f"AGG {key} median={v['median']:g} min={v['min']:g} max={v['max']:g}", flush=True)
    print(f"OUT {out}", flush=True)
    return 0 if all(r["valid"] for r in doc["runs"]) else 1


if __name__ == "__main__":
    sys.exit(main())
