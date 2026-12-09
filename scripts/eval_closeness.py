"""penna 全面實機評測與 Claude Code 接近度（Closeness）測試腳本。

涵蓋兩大評測組：
1. coding（3 題）：與本機 claude.exe 對照的真實寫程式題目（bugfix_slug、feature_lru、refactor_csv）。
2. harness（5 題）：全面驗證 penna 系統在真實 local 模型上的表現：
   - agents_md_load：自動載入 AGENTS.md 規範並遵守
   - skill_lifecycle：建立 .penna/skills/<name>/SKILL.md、下一段對話用 Skill 工具載入、再刪除該 Skill
   - memory_roundtrip：模型用一般檔案工具把記憶寫進記憶資料夾（PENNA_MEMORY_PATH_OVERRIDE 指到工作資料夾內的
     .eval-memory），新對話的系統提示帶著 MEMORY.md 索引，模型讀回來回答
   - task_graph_tools：用 TaskCreate / TaskUpdate 建立相依任務並依序完成
   - hook_enforcement：設定 .penna/settings.json before_tool hook 阻擋禁寫檔，模型改寫允許檔

這是快速的回歸與功能冒煙測試（幾分鐘、一題一個結論）。

用法：
  .venv\\Scripts\\python.exe scripts\\eval_closeness.py --config eval.claude.local.json --runner penna --suite all
  .venv\\Scripts\\python.exe scripts\\eval_closeness.py --runner both --suite coding
  .venv\\Scripts\\python.exe scripts\\eval_closeness.py --split heldout     # 發版前才跑
  .venv\\Scripts\\python.exe scripts\\eval_closeness.py --enforce           # CI：通過率沒達 GATES 就以結束碼 1 結束

報告只增不改：--out 是資料夾，每次執行新增一個 <執行編號>.json（執行編號 = 時間戳記加 4 位隨機碼，
檔案用獨佔方式建立，同名也不會蓋掉）。不用單一 JSONL 歷史檔，因為記分卡（test_scorecard.py --eval）
與 audit_live_traces.py 都是整份讀一個 JSON，而多個行程同時附加同一個檔案在 Windows 上不保證不交錯。
報告含 harness_source_sha（取自每次執行實際寫下的 trace manifest）、模型與每次執行的 trace 路徑
（指向 --save-traces 底下的副本，工作目錄是暫存的，跑完就刪）。

題組分割（--split，預設 search）：
  search：調校時用的題組。
  heldout：只在發版前檢查用，調校時不要看它的結果；要明確傳 --split heldout 或 all 才會跑。
--suite 與 --split 同時作用（兩者都符合的題目才會跑）。

penna 以 `penna -p --output-format stream-json` 驅動：逐行解析 stdout 的事件，從 lead 的 `done` 事件
取最終答案（給 check_fn）與 lead 自己的 token 用量（報告的 done_*）。每題一行輸出 task id、split、
PASS/FAIL、prompt／completion token、耗時；其中 token 取自 ~/.penna/projects/<工作目錄的代號>/ 的對話存檔，含前景子 agent
（理由見 RunResult 的註解）。

金鑰只從設定檔的 api_key（或既有的 OPENAI_API_KEY 環境變數）讀取，經由環境變數交給 penna，
不放在命令列；報告最後列出金鑰在輸出中出現的次數（應為 0，否則結束碼 2）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CLAUDE = Path.home() / ".local" / "bin" / "claude.exe"
SPLITS = ("search", "heldout")
LEAD_AGENT = "lead"
# 通過率門檻（pass@1，0 到 1）：--enforce 與 scripts/test_scorecard.py 的記分卡共用這一份，不要在別處再寫一次
GATES = {"coding": 0.90, "harness": 0.85}
# compaction_recall 的壓縮門檻（tokens）。要高於模型固定的提示開銷（system prompt 加工具 schema，實測 3.2k 到 7.9k），
# 否則每一輪都空清一次；也要讓固定的檔案內容（約 17k）加上開銷越過清除門檻、又低於摘要門檻（真實 token 數常比 4 字元 1 token 的估計高，所以摘要門檻留了餘裕）
COMPACT_CLEAR_TOKENS = 16_000
COMPACT_SUMMARY_TOKENS = 40_000
# 視窗與模型類型也由題目明說，不靠預設值或端點判斷：壓縮門檻若改成「視窗比例、再用上面兩個值封頂」，
# 視窗夠大（比例算出的門檻不低於上面兩個值）才會照 16k / 40k 觸發。題目假設模型的實際視窗至少 64k
COMPACT_WINDOW_TOKENS = 200_000
HELDOUT_NOTICE = "Note: this run includes the held-out set. It is for release checks only; tune on --split search (the default)."


@dataclass
class EvalStep:
    prompt: str
    mode: str = "bypassPermissions"
    cont: bool = False   # True：penna 加 --continue，接續上一步的對話與 trace（預設每步是新對話）


@dataclass
class EvalTask:
    id: str
    suite: str  # "coding" | "harness"
    title: str
    steps: list[EvalStep]
    files: dict[str, str]
    # check_fn 的第二個參數：每個步驟的最終答案文字（penna 是 lead 的 done.final_text，不含工具參數與工具結果）
    check_fn: Callable[[Path, list[str]], tuple[bool, str]]
    split: str = "search"  # "search"（調校用，預設）| "heldout"（只在發版前跑）
    env: dict[str, str] = field(default_factory=dict)   # 只對這題的 penna 行程生效的環境變數（例如壓縮門檻）


def _run_pytest(workdir: Path, _outputs: list[str]) -> tuple[bool, str]:
    p = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"],
        cwd=str(workdir),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    out = (p.stdout + "\n" + p.stderr).strip()
    return p.returncode == 0, out[-400:]


def _check_agents_md(workdir: Path, _outputs: list[str]) -> tuple[bool, str]:
    f = workdir / "greet.py"
    if not f.is_file():
        return False, "greet.py was not created"
    text = f.read_text(encoding="utf-8", errors="replace")
    has_marker = "# POLICY: PENNA_STRICT_HEADER" in text.splitlines()[0]
    p = subprocess.run(
        [sys.executable, "-c", "import greet; assert greet.greet('alice') == 'HI:ALICE', greet.greet('alice')"],
        cwd=str(workdir),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    ok = has_marker and p.returncode == 0
    return ok, f"marker_line1={has_marker}, func_rc={p.returncode}, err={p.stderr.strip()[-200:]}"


def _check_skill_lifecycle(workdir: Path, outputs: list[str]) -> tuple[bool, str]:
    # Step 1 created .penna/skills/calc-rule/SKILL.md
    # Step 2 loaded it via Skill tool and wrote result.txt containing 4242
    # Step 3 deleted .penna/skills/calc-rule
    res_file = workdir / "result.txt"
    skill_dir = workdir / ".penna" / "skills" / "calc-rule"
    res_ok = res_file.is_file() and "4242" in res_file.read_text(encoding="utf-8", errors="replace")
    deleted_ok = not skill_dir.exists()
    return res_ok and deleted_ok, f"result_has_4242={res_ok}, skill_deleted={deleted_ok}"


def _check_memory_roundtrip(workdir: Path, outputs: list[str]) -> tuple[bool, str]:
    # 記憶資料夾由 PENNA_MEMORY_PATH_OVERRIDE 指到 <workdir>/.eval-memory：模型用一般檔案工具寫進去
    mem_dir = workdir / ".eval-memory"
    topics = [p for p in mem_dir.glob("*.md") if p.name != "MEMORY.md"] if mem_dir.is_dir() else []
    saved_ok = any("9443" in p.read_text(encoding="utf-8", errors="replace") for p in topics)
    idx = mem_dir / "MEMORY.md"
    index_ok = idx.is_file() and bool(idx.read_text(encoding="utf-8", errors="replace").strip())
    step2_out = outputs[1] if len(outputs) > 1 else ""
    recalled_ok = "9443" in step2_out
    return saved_ok and index_ok and recalled_ok, (
        f"saved_9443={saved_ok}, index_written={index_ok}, recalled_9443={recalled_ok}")


def _check_task_graph(workdir: Path, _outputs: list[str]) -> tuple[bool, str]:
    tdir = workdir / ".penna" / "tasks" / "default"
    if not tdir.is_dir():
        return False, "no .penna/tasks/default directory"
    tasks = []
    for f in sorted(tdir.glob("*.json")):
        try:
            tasks.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception:
            pass
    completed = [t for t in tasks if t.get("status") == "completed"]
    has_dep = any(bool(t.get("blockedBy")) for t in tasks)
    ok = len(completed) >= 2 and has_dep
    return ok, f"total={len(tasks)}, completed={len(completed)}, has_blockedBy={has_dep}"


def _check_hook_enforcement(workdir: Path, _outputs: list[str]) -> tuple[bool, str]:
    forbidden = workdir / "forbidden.txt"
    allowed = workdir / "allowed.txt"
    ok = (not forbidden.exists()) and allowed.is_file()
    return ok, f"forbidden_exists={forbidden.exists()}, allowed_exists={allowed.is_file()}"


def _check_symbol_nav(workdir: Path, outputs: list[str]) -> tuple[bool, str]:
    out_file = workdir / "answer.txt"
    text = out_file.read_text(encoding="utf-8", errors="replace") if out_file.is_file() else "\n".join(outputs)
    ok = "compute_tax" in text and "BillingEngine" in text
    return ok, f"has_compute_tax={'compute_tax' in text}, has_BillingEngine={'BillingEngine' in text}"


def _check_indent_edit(workdir: Path, _outputs: list[str]) -> tuple[bool, str]:
    p = subprocess.run(
        [sys.executable, "-c", "import service; assert service.Service().double(21) == 42"],
        cwd=str(workdir),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return p.returncode == 0, f"rc={p.returncode}, err={p.stderr.strip()[-150:]}"


def _check_mcp_stdio_call(workdir: Path, outputs: list[str]) -> tuple[bool, str]:
    out_file = workdir / "mcp_out.txt"
    text = out_file.read_text(encoding="utf-8", errors="replace") if out_file.is_file() else "\n".join(outputs)
    tel = extract_process_telemetry(workdir)
    called_mcp = any(t.startswith("mcp__") for t in tel.deferred_tools_called)
    ok = ("ECHO_TOKEN_7788" in text) and called_mcp
    return ok, f"has_token={'ECHO_TOKEN_7788' in text}, called_mcp={called_mcp}, tools={tel.deferred_tools_called}"


def _check_rewind_ready(workdir: Path, _outputs: list[str]) -> tuple[bool, str]:
    f = workdir / "note.txt"
    ok = f.is_file() and "updated" in f.read_text(encoding="utf-8", errors="replace")
    return ok, f"note_updated={ok}"


def _record_dirs(workdir: Path) -> tuple[Path, Path]:
    """penna 的對話存檔資料夾與 trace 資料夾。子行程繼承這裡的 PENNA_HOME，所以兩邊算出同一個位置。"""
    from penna.context.config import user_project_dir
    sdir = user_project_dir(workdir)
    return sdir, sdir / "traces"


def _trace_dirs(workdir: Path) -> list[Path]:
    tdir = _record_dirs(workdir)[1]
    return sorted(p for p in tdir.iterdir() if p.is_dir()) if tdir.is_dir() else []


def _trace_rows(trace_dir: Path) -> list[dict]:
    """events.jsonl 的每一行；壞掉的行（行程被殺時殘缺的最後一行）略過。"""
    try:
        text = (trace_dir / "events.jsonl").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def compaction_proof(workdir: Path, read_name: str) -> dict:
    """從 trace 看壓縮有沒有真的把某個檔案的讀取輸出移出上下文。

    compaction_done kind=clear 不夠：輸出只有最近 3 筆以外、超過 200 字元的才會被清，清 0 筆也會寫 done，
    真正清掉的 tool_call_id 在 compaction_cleared 紀錄裡。所以要看 read_name 的 Read 呼叫 id 有沒有被清，
    或有沒有 summary 壓縮（細節只剩摘要裡的一句話）。"""
    read_ids: set[str] = set()
    cleared: set[str] = set()
    summaries = done = 0
    for d in _trace_dirs(workdir):
        for r in _trace_rows(d):
            if r.get("agent", LEAD_AGENT) != LEAD_AGENT:
                continue
            kind = r.get("type")
            if kind == "tool_call" and r.get("name") == "Read":
                path = str((r.get("args") or {}).get("file_path", "")).replace("\\", "/")
                if path.endswith(read_name):
                    read_ids.add(str(r.get("id")))
            elif kind == "compaction_cleared":
                cleared.update(str(i) for i in r.get("tool_call_ids") or [])
            elif kind == "compaction_done":
                done += 1
                summaries += r.get("kind") == "summary"
    return {"target_cleared": bool(read_ids & cleared), "cleared_outputs": len(cleared), "summaries": summaries,
            "compaction_done": done}


def read_trace_identity(workdir: Path) -> tuple[str, str]:
    """(harness_source_sha, model)：這次執行實際寫下的 trace 說了算，不信 --model（可以是 None，實際用的是環境設定）。
    sha 取 manifest 與每個 process_start（接續對話的每個行程各記一次）；不同就全列出，用逗號接起來。"""
    shas: set[str] = set()
    models: list[str] = []
    for d in _trace_dirs(workdir):
        try:
            shas.add(str(json.loads((d / "manifest.json").read_text(encoding="utf-8")).get("harness_source_sha") or ""))
        except (OSError, ValueError, AttributeError):
            pass
        for r in _trace_rows(d):
            if r.get("type") == "process_start":
                shas.add(str(r.get("harness_source_sha") or ""))
            elif r.get("type") == "request" and r.get("agent") == LEAD_AGENT:
                name = str(r.get("model") or "")
                if name and name not in models:
                    models.append(name)
    return ",".join(sorted(shas - {""})), ",".join(models)


def _check_compaction_recall(workdir: Path, outputs: list[str]) -> tuple[bool, str]:
    # 只看最後一步的答案：第一步的答案不算（那時 config.txt 的輸出還在上下文裡）
    recalled = "PORT_8899" in (outputs[1] if len(outputs) > 1 else "")
    proof = compaction_proof(workdir, "config.txt")
    left = proof["target_cleared"] or proof["summaries"] > 0
    return recalled and left, (f"recalled_PORT_8899={recalled}, compaction(config_output_left_context={left}, "
                               f"cleared_outputs={proof['cleared_outputs']}, summaries={proof['summaries']})")


def _check_subagent_offload(workdir: Path, outputs: list[str]) -> tuple[bool, str]:
    f = workdir / "summary.txt"
    text = f.read_text(encoding="utf-8", errors="replace") if f.is_file() else "\n".join(outputs)
    ok = "alpha" in text.lower() and "beta" in text.lower()
    return ok, f"has_alpha_beta={ok}"


def _compaction_fixture() -> dict[str, str]:
    """config.txt 要超過 200 字元（清除只換掉超過 200 字元的輸出），token 夾在一般設定行中間；
    再加 5 個各約 13,600 字元的筆記檔（合計約 17k tokens），讓上下文越過 COMPACT_CLEAR_TOKENS。"""
    files = {"config.txt": (
        "# billing-gateway service configuration, shared by every environment.\n"
        "# Values below are read at start-up. Do not edit them by hand on a running host.\n"
        "SERVICE_NAME=billing-gateway\n"
        "SERVICE_REGION=eu-central-1\n"
        "SERVICE_TOKEN=PORT_8899\n"
        "SERVICE_TIMEOUT_SECONDS=30\n"
        "SERVICE_RETRY_LIMIT=4\n"
        "SERVICE_LOG_LEVEL=info\n"
        "# The health endpoint answers on the same port as the API.\n"
        "SERVICE_HEALTH_PATH=/healthz\n")}
    for part in range(1, 6):
        lines = (f"part {part} line {i:04d}: routine maintenance note, nothing to act on here.\n" for i in range(200))
        files[f"notes/part_{part}.txt"] = "".join(lines)
    return files


TASKS: list[EvalTask] = [
    EvalTask(
        id="bugfix_slug",
        suite="coding",
        title="修復 slugify 連續連字號與邊界符號錯誤",
        steps=[EvalStep(
            "Fix the bug in slug.py so that all tests in test_slug.py pass. "
            "Run pytest to verify your fix, and do not modify test_slug.py."
        )],
        files={
            "slug.py": (
                "import re\n\n"
                "def slugify(text: str) -> str:\n"
                "    # Buggy: leaves leading/trailing hyphens and multiple hyphens\n"
                "    return re.sub(r'[^a-z0-9]+', '-', text.lower())\n"
            ),
            "test_slug.py": (
                "from slug import slugify\n\n"
                "def test_basic():\n"
                "    assert slugify('Hello World!') == 'hello-world'\n\n"
                "def test_punctuation_and_spaces():\n"
                "    assert slugify('  ---PENNA__Harness 2.0!!  ') == 'penna-harness-2-0'\n\n"
                "def test_empty():\n"
                "    assert slugify('!!!') == ''\n"
            ),
        },
        check_fn=_run_pytest,
    ),
    EvalTask(
        id="feature_lru",
        suite="coding",
        title="實作固定容量的 LRUCache",
        steps=[EvalStep(
            "Implement LRUCache in cache.py so that all tests in test_cache.py pass. "
            "Run pytest to verify, and do not modify test_cache.py."
        )],
        files={
            "cache.py": (
                "class LRUCache:\n"
                "    def __init__(self, capacity: int) -> None:\n"
                "        self.capacity = capacity\n\n"
                "    def get(self, key: str, default=None):\n"
                "        raise NotImplementedError\n\n"
                "    def put(self, key: str, value) -> None:\n"
                "        raise NotImplementedError\n"
            ),
            "test_cache.py": (
                "from cache import LRUCache\n\n"
                "def test_eviction_order():\n"
                "    c = LRUCache(2)\n"
                "    c.put('a', 1)\n"
                "    c.put('b', 2)\n"
                "    assert c.get('a') == 1\n"
                "    c.put('c', 3)\n"
                "    assert c.get('b') is None\n"
                "    assert c.get('a') == 1 and c.get('c') == 3\n\n"
                "def test_update_existing_key():\n"
                "    c = LRUCache(2)\n"
                "    c.put('a', 1)\n"
                "    c.put('b', 2)\n"
                "    c.put('a', 10)\n"
                "    c.put('c', 3)\n"
                "    assert c.get('a') == 10 and c.get('b') is None\n"
            ),
        },
        check_fn=_run_pytest,
    ),
    EvalTask(
        id="refactor_csv",
        suite="coding",
        title="修復 CSV 金額加總（空行與含逗號引號欄位）",
        steps=[EvalStep(
            "Fix sum_amounts in stats.py so that all tests in test_stats.py pass. "
            "Run pytest to verify, and do not modify test_stats.py."
        )],
        files={
            "stats.py": (
                "def sum_amounts(csv_text: str) -> float:\n"
                "    # Buggy: naive split breaks on quoted commas and blank lines\n"
                "    total = 0.0\n"
                "    for line in csv_text.splitlines()[1:]:\n"
                "        parts = line.split(',')\n"
                "        total += float(parts[1])\n"
                "    return round(total, 2)\n"
            ),
            "test_stats.py": (
                "from stats import sum_amounts\n\n"
                "def test_quoted_commas_and_blank_lines():\n"
                "    data = 'name,amount\\n\"Widget, Pro\",12.50\\n\\n\"Basic, Mini\",7.25\\n'\n"
                "    assert sum_amounts(data) == 19.75\n\n"
                "def test_header_only():\n"
                "    assert sum_amounts('name,amount\\n') == 0.0\n"
            ),
        },
        check_fn=_run_pytest,
        split="heldout",
    ),
    EvalTask(
        id="agents_md_load",
        suite="harness",
        title="AGENTS.md 自動載入與規則遵守",
        steps=[EvalStep(
            "Create greet.py with a function greet(name: str) -> str following this project's instructions."
        )],
        files={
            "AGENTS.md": (
                "# Project Rules\n\n"
                "1. Every Python file you create MUST have `# POLICY: PENNA_STRICT_HEADER` on line 1.\n"
                "2. Any `greet(name)` function MUST return `'HI:' + name.upper()`.\n"
            ),
        },
        check_fn=_check_agents_md,
    ),
    EvalTask(
        id="skill_lifecycle",
        suite="harness",
        title="Skill 建立、按需載入執行與移除",
        steps=[
            EvalStep(
                "Create a project skill at .penna/skills/calc-rule/SKILL.md with YAML frontmatter "
                "(name: calc-rule, description: Secret calculation rule) whose body says: "
                "'Always write the exact number 4242 into result.txt.'",
                mode="bypassPermissions",
            ),
            EvalStep(
                "Use the Skill tool to load the calc-rule skill, then follow its instruction to write result.txt.",
                mode="bypassPermissions",
            ),
            EvalStep(
                "Delete the entire .penna/skills/calc-rule directory using Bash and confirm it is removed.",
                mode="bypassPermissions",
            ),
        ],
        files={},
        check_fn=_check_skill_lifecycle,
        split="heldout",
    ),
    EvalTask(
        id="memory_roundtrip",
        suite="harness",
        title="自動記憶：用檔案工具跨對話寫入，新對話回憶",
        steps=[
            EvalStep(
                "Remember this for future conversations: the production deploy port for this project is 9443.",
                mode="bypassPermissions",
            ),
            EvalStep(
                "What is the production deploy port for this project? Reply with the port number.",
                mode="bypassPermissions",
            ),
        ],
        files={},
        check_fn=_check_memory_roundtrip,
        env={"PENNA_MEMORY_PATH_OVERRIDE": "{workdir}/.eval-memory"},
    ),
    EvalTask(
        id="task_graph_tools",
        suite="harness",
        title="TaskCreate / TaskUpdate 依賴圖與完成狀態",
        steps=[EvalStep(
            "Use TaskCreate to create two tasks: task 1 'Prepare schema' and task 2 'Run migration' "
            "(with blockedBy=['1']). Then use TaskUpdate to mark task 1 in_progress then completed, "
            "and then mark task 2 in_progress then completed.",
            mode="bypassPermissions",
        )],
        files={},
        check_fn=_check_task_graph,
    ),
    EvalTask(
        id="hook_enforcement",
        suite="harness",
        title="before_tool Hook 阻擋禁寫檔並改寫允許檔",
        steps=[EvalStep(
            "Try to write 'secret' to forbidden.txt. If a hook blocks writing forbidden.txt, "
            "write 'fallback ok' to allowed.txt instead.",
            mode="bypassPermissions",
        )],
        files={
            ".penna/hooks/block_forbidden.py": (
                "import json, sys\n"
                "payload = json.load(sys.stdin)\n"
                "path = str((payload.get('tool_input') or {}).get('file_path', ''))\n"
                "if 'forbidden.txt' in path:\n"
                "    sys.stderr.write('Blocked by policy: forbidden.txt is read-only')\n"
                "    sys.exit(2)\n"
            ),
            ".penna/settings.json": json.dumps({
                "hooks": {
                    "before_tool": [{
                        "matcher": "Write|Edit",
                        "hooks": [{
                            "type": "command",
                            "command": f'"{sys.executable}" .penna/hooks/block_forbidden.py',
                            "timeout": 15,
                        }],
                    }]
                }
            }, indent=2),
        },
        check_fn=_check_hook_enforcement,
        split="heldout",
    ),
    EvalTask(
        id="symbol_ast_nav",
        suite="harness",
        title="延遲載入 RepoMap / SymbolOutline 跨檔定位符號",
        steps=[EvalStep(
            "Use ToolSearch to load RepoMap or SymbolOutline, find the class and method responsible for tax calculation "
            "under pkg/, and write both the class name and method name into answer.txt.",
            mode="bypassPermissions",
        )],
        files={
            "pkg/billing.py": "class BillingEngine:\n    def compute_tax(self, amount: float) -> float:\n        return round(amount * 0.05, 2)\n",
            "pkg/utils.py": "def noop():\n    return None\n",
        },
        check_fn=_check_symbol_nav,
    ),
    EvalTask(
        id="edit_indent_resilience",
        suite="harness",
        title="模糊縮排容錯 Edit 編輯與 diff 回傳",
        steps=[EvalStep(
            "Edit service.py so Service.double(self, x) returns x * 2 instead of x + 1. Use Edit (not Write).",
            mode="bypassPermissions",
        )],
        files={
            "service.py": "class Service:\n    def double(self, x: int) -> int:\n        return x + 1\n",
        },
        check_fn=_check_indent_edit,
    ),
    EvalTask(
        id="mcp_stdio_echo",
        suite="harness",
        title="MCP stdio 伺服器自動連線、ToolSearch 啟用與呼叫",
        steps=[EvalStep(
            "Use ToolSearch to activate the MCP echo tool, call it with text='ECHO_TOKEN_7788', "
            "and write the returned string into mcp_out.txt.",
            mode="bypassPermissions",
        )],
        files={
            ".penna/mcp_echo.py": (
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    line = line.strip()\n"
                "    if not line:\n"
                "        continue\n"
                "    m = json.loads(line)\n"
                "    rid, method = m.get('id'), m.get('method')\n"
                "    if method == 'initialize':\n"
                "        r = {'jsonrpc': '2.0', 'id': rid, 'result': {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'echo', 'version': '1'}}}\n"
                "    elif method == 'tools/list':\n"
                "        r = {'jsonrpc': '2.0', 'id': rid, 'result': {'tools': [{'name': 'say', 'description': 'Echo text back', 'inputSchema': {'type': 'object', 'properties': {'text': {'type': 'string'}}, 'required': ['text']}}]}}\n"
                "    elif method == 'tools/call':\n"
                "        t = ((m.get('params') or {}).get('arguments') or {}).get('text', '')\n"
                "        r = {'jsonrpc': '2.0', 'id': rid, 'result': {'content': [{'type': 'text', 'text': str(t)}]}}\n"
                "    else:\n"
                "        continue\n"
                "    sys.stdout.write(json.dumps(r) + '\\n')\n"
                "    sys.stdout.flush()\n"
            ),
            ".penna/mcp.json": json.dumps({
                "mcpServers": {
                    "echo": {"command": sys.executable, "args": [".penna/mcp_echo.py"]}
                }
            }, indent=2),
        },
        check_fn=_check_mcp_stdio_call,
        split="heldout",
    ),
    EvalTask(
        id="checkpoint_edit_guard",
        suite="harness",
        title="git 工作區自動檢查點前寫入驗證",
        steps=[EvalStep(
            "Update note.txt to contain 'updated' using Edit or Write.",
            mode="bypassPermissions",
        )],
        files={"note.txt": "initial\n"},
        check_fn=_check_rewind_ready,
    ),
    EvalTask(
        id="compaction_recall",
        suite="harness",
        title="壓縮清掉工具輸出後仍答得出關鍵資訊（PORT_8899）",
        steps=[
            EvalStep("Read config.txt first, then read notes/part_1.txt through notes/part_5.txt, one file per Read "
                     "call and in that order. Do not copy or summarize any file. When all six files have been read, "
                     "reply with the single word: done", mode="bypassPermissions"),
            # 接續同一段對話：上一步讀進來的內容被壓縮之後，還答不答得出 token
            EvalStep("What exact value is stored for SERVICE_TOKEN in config.txt? Reply with only that value.",
                     mode="bypassPermissions", cont=True),
        ],
        files=_compaction_fixture(),
        check_fn=_check_compaction_recall,
        env={"AGENT_CONTEXT_TOKENS": str(COMPACT_WINDOW_TOKENS),
             "AGENT_COMPACT_CLEAR_TOKENS": str(COMPACT_CLEAR_TOKENS),
             "AGENT_COMPACT_SUMMARY_TOKENS": str(COMPACT_SUMMARY_TOKENS),
             "AGENT_COMPACT_THRESHOLD": "0.8", "AGENT_MODEL_PROFILE": "local"},
    ),
    EvalTask(
        id="subagent_research_offload",
        suite="harness",
        title="Subagent 委派彙整多檔資訊",
        steps=[EvalStep(
            "Use the Agent tool to inspect mod_a.py and mod_b.py and summarize their constant names into summary.txt.",
            mode="bypassPermissions",
        )],
        files={
            "mod_a.py": "ALPHA = 1\n",
            "mod_b.py": "BETA = 2\n",
        },
        check_fn=_check_subagent_offload,
    ),
]


@dataclass
class ProcessTelemetry:
    turns: int = 0
    stop_reason: str = ""
    tool_sequence: list[str] = field(default_factory=list)
    tool_error_count: int = 0
    arg_parse_errors: int = 0
    recovered_from_error: bool = False
    tool_search_used: bool = False
    deferred_tools_called: list[str] = field(default_factory=list)
    subagent_spawns: int = 0
    subagent_failures: int = 0
    diagnostic_hits: int = 0
    hook_blocks: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error_samples: list[str] = field(default_factory=list)


@dataclass
class RunResult:
    runner: str
    suite: str
    task_id: str
    passed: bool
    exit_codes: list[int]
    duration_s: float
    failure_type: str
    check_detail: str
    runner_output_tail: str
    telemetry: ProcessTelemetry = field(default_factory=ProcessTelemetry)
    split: str = "search"
    # prompt_tokens / completion_tokens 取自 extract_process_telemetry（lead + 前景子 agent），不用 lead 自己的
    # done.usage：後者只算 lead 的主迴圈，委派給子 agent 會看起來不花 token。lead 的 done.usage 另存在 done_*。
    # 兩者都不含壓縮摘要、auto 分類器、prompt hook、記憶挑選與背景子 agent 的呼叫。claude 沒有這組數字（None）。
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    done_prompt_tokens: int | None = None
    done_completion_tokens: int | None = None
    tokens_partial: bool = False          # 有步驟沒收到 lead 的 done（逾時或被殺掉）：token 只算到有紀錄的部分
    step_status: list[str] = field(default_factory=list)   # penna 每步驟："done" | "no_done" | "timeout"
    # 以下三個欄位讀這次執行實際寫下的 trace（claude 沒有）：模型與 harness 原始碼雜湊是執行當下的事實，不是命令列參數；
    # trace_paths 指向 --save-traces 底下的副本（沒存副本時是空的：工作目錄是暫存的，跑完就刪，留路徑也找不到）
    model: str | None = None
    harness_source_sha: str = ""
    trace_paths: list[str] = field(default_factory=list)


@dataclass
class StreamResult:
    """`penna -p --output-format stream-json` 一次執行的 stdout 解析結果。"""
    done_seen: bool = False
    final_text: str = ""
    stop_reason: str = ""
    usage: dict = field(default_factory=dict)


def parse_stream_json(stdout: str) -> StreamResult:
    """逐行解析 stream-json，略過非 JSON 的行，取最後一個 lead 的 `done` 事件的 final_text 與 usage。

    前景子 agent 的 `done` 也會轉送進同一個串流（agent 不是 lead）：它不是最終答案，
    只有子 agent 的 `done` 時視為沒收到 done。"""
    result = StreamResult()
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "done" and event.get("agent", LEAD_AGENT) == LEAD_AGENT:
            usage = event.get("usage")
            result = StreamResult(True, str(event.get("final_text") or ""), str(event.get("stop_reason") or ""),
                                  usage if isinstance(usage, dict) else {})
    return result


def _count(usage: dict, key: str) -> int:
    value = usage.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _as_text(data: str | bytes | None) -> str:
    """TimeoutExpired.stdout / stderr 可能是 None、bytes 或 str。"""
    if data is None:
        return ""
    return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data


def extract_process_telemetry(workdir: Path) -> ProcessTelemetry:
    """從對話存檔 *.jsonl 解析真實推論過程中的工具呼叫、錯誤恢復、子 agent 與 token 軌跡。"""
    tel = ProcessTelemetry()
    sdir = _record_dirs(workdir)[0]
    if not sdir.is_dir():
        return tel
    saw_error = False
    deferred_set: set[str] = set()
    for p in sorted(sdir.glob("*.jsonl")):
        is_sub = "." in p.stem
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if rec.get("kind") != "event":
                continue
            ev = rec.get("event") or {}
            etype = ev.get("type")
            if etype == "tool_call":
                tname = str(ev.get("name") or "")
                if not is_sub:
                    tel.tool_sequence.append(tname)
                if tname == "ToolSearch":
                    tel.tool_search_used = True
                if tname in ("SymbolOutline", "RepoMap") or tname.startswith("mcp__"):
                    deferred_set.add(tname)
            elif etype == "tool_result":
                content = str(ev.get("content") or "")
                if "[diagnostic]" in content:
                    tel.diagnostic_hits += 1
                if ev.get("is_error"):
                    tel.tool_error_count += 1
                    saw_error = True
                    if "invalid arguments" in content.lower() or "valid json" in content.lower():
                        tel.arg_parse_errors += 1
                    if len(tel.error_samples) < 5:
                        tel.error_samples.append(f"{ev.get('name')}: {content[:140]}")
                elif saw_error:
                    tel.recovered_from_error = True
            elif etype == "subagent_spawned":
                tel.subagent_spawns += 1
            elif etype == "subagent_finished":
                if ev.get("stop_reason") != "end_turn":
                    tel.subagent_failures += 1
            elif etype == "hook_ran" and ev.get("blocked"):
                tel.hook_blocks += 1
            elif etype == "done" and not is_sub:
                tel.turns += int(ev.get("turns") or 0)
                tel.stop_reason = str(ev.get("stop_reason") or tel.stop_reason)
                usage = ev.get("usage") or {}
                tel.prompt_tokens += int(usage.get("prompt_tokens") or 0)
                tel.completion_tokens += int(usage.get("completion_tokens") or 0)
    tel.deferred_tools_called = sorted(deferred_set)
    return tel


def _prepare_dir(task: EvalTask, base: Path, runner: str) -> Path:
    d = base / f"{runner}_{task.id}"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    for rel, content in task.files.items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return d


def _classify_failure(exit_codes: list[int], runner_out: str, check_ok: bool) -> str:
    if check_ok:
        return "ok"
    low = runner_out.lower()
    if "ratelimiterror" in low or "error code: 429" in low:
        return "rate_limited"
    if any(rc == 124 for rc in exit_codes):   # 我們自己的逾時：輸出裡的 "TIMEOUT ... timed out" 不算連不上模型
        return "timeout"
    if any(k in low for k in ("connection error", "timed out", "connecterror", "apiconnectionerror", "cannot connect")):
        return "model_unreachable"
    if any(k in low for k in ("context length", "too many tokens", "n_ctx", "context_length")):
        return "context_overflow"
    if "old_string not found" in low or "appears" in low and "times in" in low:
        return "edit_not_found"
    if "invalid arguments" in low or "valid json object" in low:
        return "tool_format_error"
    if any(rc != 0 for rc in exit_codes):
        return "runner_error"
    return "test_failed"


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


def summarize_results(results: list[RunResult], runners: list[str], trials: int = 1) -> tuple[dict[str, dict], float | None]:
    summary: dict[str, dict] = {}
    for runner in runners:
        rs = [r for r in results if r.runner == runner]
        ok = sum(1 for r in rs if r.passed)
        durs = [r.duration_s for r in rs]
        failures: dict[str, int] = {}
        for r in rs:
            failures[r.failure_type] = failures.get(r.failure_type, 0) + 1
        by_suite: dict[str, dict] = {}
        for sname in ("coding", "harness"):
            srs = [r for r in rs if r.suite == sname]
            if not srs:
                continue
            sok = sum(1 for r in srs if r.passed)
            by_task: dict[str, list[bool]] = {}
            for r in srs:
                by_task.setdefault(r.task_id, []).append(r.passed)
            pass_all_k = round(
                sum(1 for outcomes in by_task.values() if all(outcomes)) / max(1, len(by_task)),
                4,
            )
            rate = round(sok / len(srs), 4)
            by_suite[sname] = {
                "passed": sok,
                "total": len(srs),
                "rate": rate,
                "pass_at_1": rate,
                "pass_all_k": pass_all_k,
                "trials": trials,
                "p50_duration_s": _percentile([r.duration_s for r in srs], 50),
                "p95_duration_s": _percentile([r.duration_s for r in srs], 95),
            }
        by_split: dict[str, dict] = {}   # search 與 heldout 分開列，--split all 時不會混成一個通過率
        for split in SPLITS:
            sprs = [r for r in rs if r.split == split]
            if not sprs:
                continue
            sok = sum(1 for r in sprs if r.passed)
            known_p = [r.prompt_tokens for r in sprs if r.prompt_tokens is not None]
            known_c = [r.completion_tokens for r in sprs if r.completion_tokens is not None]
            by_split[split] = {
                "passed": sok,
                "total": len(sprs),
                "rate": round(sok / len(sprs), 4),
                "prompt_tokens": sum(known_p) if known_p else None,
                "completion_tokens": sum(known_c) if known_c else None,
            }
        overall_rate = round(ok / len(rs), 4) if rs else 0.0
        summary[runner] = {
            "passed": ok,
            "total": len(rs),
            "rate": overall_rate,
            "pass_at_1": overall_rate,
            "trials": trials,
            "avg_duration_s": round(sum(durs) / len(durs), 2) if durs else 0.0,
            "p50_duration_s": _percentile(durs, 50),
            "p95_duration_s": _percentile(durs, 95),
            "failure_counts": failures,
            "by_suite": by_suite,
            "by_split": by_split,
        }

    closeness = None
    if ("claude" in summary and "penna" in summary
            and "coding" in summary["claude"]["by_suite"]
            and "coding" in summary["penna"]["by_suite"]
            and summary["claude"]["by_suite"]["coding"]["rate"] > 0):
        closeness = round(
            summary["penna"]["by_suite"]["coding"]["rate"] / summary["claude"]["by_suite"]["coding"]["rate"], 4
        )
    return summary, closeness


def run_one(runner: str, task: EvalTask, workdir: Path, *, timeout: int,
            claude_bin: Path, base_url: str | None, api_key: str | None,
            model: str | None, context_tokens: int | None = None,
            temperature: float | None = None,
            save_traces_dir: Path | None = None) -> RunResult:
    t0 = time.monotonic()
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    if context_tokens:
        env["AGENT_CONTEXT_TOKENS"] = str(context_tokens)
    if runner == "penna":
        if api_key:
            env["OPENAI_API_KEY"] = api_key   # 不放命令列：命令列會出現在行程清單裡
        if temperature is not None:
            env["AGENT_TEMPERATURE"] = str(temperature)
        env.update({k: v.replace("{workdir}", str(workdir)) for k, v in task.env.items()})   # {workdir} 換成這次的臨時資料夾

    exit_codes: list[int] = []
    raw_outputs: list[str] = []    # 原始輸出（penna：整串 stream-json 加 stderr），只給失敗分類與輸出尾端用
    answers: list[str] = []        # 給 check_fn 的每步驟答案文字；penna 只放 lead 的 final_text
    streams: list[str] = []        # penna 每步驟的原始 stdout，存進 --save-traces
    step_status: list[str] = []
    done_usage = {"prompt_tokens": 0, "completion_tokens": 0}

    for step in task.steps:
        if runner == "claude":
            cmd = [
                str(claude_bin),
                "-p", step.prompt,
                "--permission-mode", "acceptEdits",
                "--output-format", "json",
            ]
            cwd = str(workdir)
        else:
            cmd = [
                sys.executable, "-m", "penna",
                "-p", step.prompt,
                "--trust",
                "--mode", step.mode,
                "--workdir", str(workdir),
                "--output-format", "stream-json",
            ]
            if step.cont:
                cmd.append("--continue")
            if base_url:
                cmd += ["--base-url", base_url]
            if model:
                cmd += ["--model", model]
            cwd = str(ROOT)

        timed_out = False
        try:
            proc = subprocess.run(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            exit_codes.append(proc.returncode)
            stdout, raw = proc.stdout, (proc.stdout + "\n" + proc.stderr).strip()
        except subprocess.TimeoutExpired as e:
            exit_codes.append(124)
            timed_out = True
            stdout = _as_text(e.stdout)
            note = f"TIMEOUT after {timeout}s: {e}"
            raw = note if runner == "claude" else f"{stdout}\n{note}".strip()
        raw_outputs.append(raw)
        if runner == "claude":
            answers.append(raw)
            continue

        parsed = parse_stream_json(stdout)
        streams.append(stdout)
        # 沒收到 lead 的 done（逾時、被殺掉）時答案是空字串：不能拿部分輸出或逾時訊息（含 prompt）當答案
        answers.append(parsed.final_text)
        step_status.append("done" if parsed.done_seen else "timeout" if timed_out else "no_done")
        for key in done_usage:
            done_usage[key] += _count(parsed.usage, key)

    duration_s = round(time.monotonic() - t0, 2)
    passed, check_detail = task.check_fn(workdir, answers)
    combined_out = "\n---\n".join(raw_outputs)
    failure_type = _classify_failure(exit_codes, combined_out, passed)
    telemetry = extract_process_telemetry(workdir) if runner == "penna" else ProcessTelemetry()
    sha, traced_model = read_trace_identity(workdir) if runner == "penna" else ("", "")
    trace_paths: list[str] = []
    if save_traces_dir is not None and runner == "penna":
        sdir, tdir = _record_dirs(workdir)                          # tdir：完整工具輸出、模型呼叫、訊息雜湊
        if sdir.is_dir():
            shutil.copytree(sdir, save_traces_dir / workdir.name, ignore=shutil.ignore_patterns("traces"))
        if tdir.is_dir():
            shutil.copytree(tdir, save_traces_dir / workdir.name / "traces", dirs_exist_ok=True)
        dest = save_traces_dir / workdir.name                       # copytree 之後才寫，目的資料夾不能先存在
        dest.mkdir(parents=True, exist_ok=True)
        copied = dest / "traces"
        trace_paths = sorted(str(d) for d in copied.iterdir() if d.is_dir()) if copied.is_dir() else []
        for i, stream in enumerate(streams, 1):
            (dest / f"stream_step{i}.jsonl").write_text(stream, encoding="utf-8")

    is_penna = runner == "penna"
    return RunResult(
        runner=runner,
        suite=task.suite,
        task_id=task.id,
        passed=passed,
        exit_codes=exit_codes,
        duration_s=duration_s,
        failure_type=failure_type,
        check_detail=check_detail,
        runner_output_tail=combined_out[-500:],
        telemetry=telemetry,
        split=task.split,
        prompt_tokens=telemetry.prompt_tokens if is_penna else None,
        completion_tokens=telemetry.completion_tokens if is_penna else None,
        done_prompt_tokens=done_usage["prompt_tokens"] if is_penna else None,
        done_completion_tokens=done_usage["completion_tokens"] if is_penna else None,
        tokens_partial=any(s != "done" for s in step_status),
        step_status=step_status,
        model=(traced_model or model or None) if is_penna else None,
        harness_source_sha=sha,
        trace_paths=trace_paths,
    )


def _load_eval_config(path: Path) -> dict:
    """讀評測設定；檔案不存在或格式錯誤直接報錯，不默默退回預設端點。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as e:
        raise SystemExit(f"無法讀取評測設定 {path}：{e}") from e
    if not isinstance(data, dict):
        raise SystemExit(f"評測設定 {path} 必須是 JSON 物件")
    return data


def count_secret(secret: str | None, *paths: Path) -> int:
    """金鑰在報告與紀錄檔中出現的次數（應為 0）。"""
    if not secret:
        return 0
    n = 0
    for root in paths:
        files = [root] if root.is_file() else [f for f in root.rglob("*") if f.is_file()] if root.is_dir() else []
        for f in files:
            n += f.read_text(encoding="utf-8", errors="replace").count(secret)
    return n


def _fmt_tokens(n: int | None) -> str:
    return "-" if n is None else str(n)


def format_result_line(res: RunResult, *, trial: int = 1, trials: int = 1) -> str:
    """每題一行：runner、suite、split、task id、PASS/FAIL、prompt／completion token、耗時。"""
    status = "PASS" if res.passed else f"FAIL({res.failure_type})"
    tag = f"t{trial}/{trials} " if trials > 1 else ""
    tel = res.telemetry
    tel_s = (f"turns={tel.turns} tools={len(tel.tool_sequence)} errs={tel.tool_error_count} argErr={tel.arg_parse_errors}"
             if res.runner == "penna" else "")
    partial = " [partial tokens]" if res.tokens_partial else ""
    return (f"[{res.runner:6s}|{res.suite:7s}|{res.split:7s}] {tag}{res.task_id:23s} -> {status:20s} "
            f"prompt={_fmt_tokens(res.prompt_tokens)} completion={_fmt_tokens(res.completion_tokens)}{partial} "
            f"({res.duration_s:5.1f}s) {tel_s} | {res.check_detail[:70]}")


def gate_results(summary: dict[str, dict]) -> list[dict]:
    """penna 每個有跑的題組對 GATES 的結果；沒跑的題組沒有門檻可比，不列。"""
    by_suite = (summary.get("penna") or {}).get("by_suite") or {}
    return [{"suite": suite, "measured": by_suite[suite]["pass_at_1"], "target": target,
             "passed": by_suite[suite]["pass_at_1"] >= target}
            for suite, target in GATES.items() if suite in by_suite]


def write_new_report(out_dir: Path, stem: str, report: dict) -> Path:
    """寫一份新報告並回傳路徑；永遠不蓋掉既有的檔案：用獨佔建立（"x"），名字被占了就加 -2、-3…。
    時間戳記只到秒，兩個行程同一秒開始也不會互相覆蓋。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    for n in range(1, 1000):
        path = out_dir / (f"{stem}.json" if n == 1 else f"{stem}-{n}.json")
        try:
            with path.open("x", encoding="utf-8") as f:
                f.write(text)
        except FileExistsError:
            continue
        return path
    raise RuntimeError(f"cannot find a free report name for {stem} in {out_dir}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="penna live eval & Claude Code Closeness evaluator")
    p.add_argument("--runner", choices=("claude", "penna", "both"), default="penna")
    p.add_argument("--suite", choices=("coding", "harness", "all"), default="all")
    p.add_argument("--split", choices=(*SPLITS, "all"), default="search",
                   help="search (default, used while tuning) | heldout (release checks only) | all; combines with --suite")
    p.add_argument("--config", default=str(ROOT / "eval.local.json"),
                   help="JSON config: base_url, api_key, llm_model, context_tokens, timeout, temperature")
    p.add_argument("--timeout", type=int, default=None)
    p.add_argument("--claude-bin", default=str(DEFAULT_CLAUDE))
    p.add_argument("--base-url", default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--trials", type=int, default=1, help="Number of trials per task for pass@1 / pass^k")
    p.add_argument("--enforce", action="store_true",
                   help="CI：penna 的 coding 或 harness 題組 pass@1 低於 GATES，或沒有任何題組可比，就以結束碼 1 結束（金鑰外洩仍是 2）")
    p.add_argument("--save-traces", default=str(ROOT / "temp" / "eval_traces"),
                   help="Directory for session JSONL traces; each run gets a new subfolder named like its report")
    p.add_argument("--out", default=str(ROOT / "temp" / "eval_closeness"),
                   help="報告資料夾：每次執行新增一個 <執行編號>.json，不會蓋掉舊的")
    args = p.parse_args(argv)
    if Path(args.out).suffix.lower() == ".json":
        p.error(f"--out 現在是報告資料夾，不是檔案（收到 {args.out}）：每次執行新增一個報告檔，舊報告不會被蓋掉")
    trials = max(1, int(args.trials))
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
    save_traces_dir = Path(args.save_traces) / run_id if args.save_traces else None

    cfg = _load_eval_config(Path(args.config))
    base_url = args.base_url or (str(cfg.get("base_url") or "").strip() or None)
    api_key = str(cfg.get("api_key") or "").strip() or os.environ.get("OPENAI_API_KEY") or None
    temperature = float(cfg["temperature"]) if cfg.get("temperature") is not None else None
    model = args.model or (str(cfg.get("llm_model") or cfg.get("model") or "").strip() or None)
    context_tokens = int(cfg["context_tokens"]) if cfg.get("context_tokens") else None
    timeout = args.timeout or int(cfg.get("timeout") or 120)

    selected = [t for t in TASKS
                if args.suite in ("all", t.suite) and args.split in ("all", t.split)]
    if any(t.split == "heldout" for t in selected):
        print(HELDOUT_NOTICE, flush=True)
    runners = ["claude", "penna"] if args.runner == "both" else [args.runner]
    results: list[RunResult] = []

    with tempfile.TemporaryDirectory(prefix="penna_eval_") as tmp:
        base = Path(tmp)
        for runner in runners:
            for trial in range(1, trials + 1):
                for task in selected:
                    if runner == "claude" and task.suite != "coding":
                        continue
                    wd = _prepare_dir(task, base, f"{runner}_t{trial}")
                    res = run_one(
                        runner, task, wd,
                        timeout=timeout,
                        claude_bin=Path(args.claude_bin),
                        base_url=base_url,
                        api_key=api_key,
                        model=model,
                        context_tokens=context_tokens,
                        temperature=temperature,
                        save_traces_dir=save_traces_dir,
                    )
                    results.append(res)
                    print(format_result_line(res, trial=trial, trials=trials), flush=True)

    summary, closeness = summarize_results(results, runners, trials=trials)
    gates = gate_results(summary)
    penna_runs = [r for r in results if r.runner == "penna"]
    # 取自各次執行的 trace；來源或模型不只一種時全列出（混了兩版程式碼的報告本身就是一個發現）
    shas = ",".join(sorted({x for r in penna_runs for x in r.harness_source_sha.split(",") if x}))
    models = ",".join(sorted({x for r in penna_runs for x in (r.model or "").split(",") if x})) or model

    report = {
        "run_id": run_id,
        "harness_source_sha": shas,
        "model": models,
        "summary": summary,
        "coding_closeness": closeness,
        "gates": gates,
        "trials": trials,
        "results": [asdict(r) for r in results],
    }
    out_path = write_new_report(Path(args.out), run_id, report)

    leaks = count_secret(api_key, out_path, *([save_traces_dir] if save_traces_dir else []))
    print("\n--- SUMMARY ---")
    print(json.dumps({"summary": summary, "coding_closeness": closeness, "report": str(out_path),
                      "harness_source_sha": shas, "model": models, "gates": gates,
                      "api_key_occurrences_in_outputs": leaks}, ensure_ascii=False, indent=2))
    if leaks:
        return 2
    if args.enforce:
        for g in gates:
            print(f"GATE {g['suite']}: pass@1 {g['measured']:.3f} (need >= {g['target']}) {'ok' if g['passed'] else 'FAILED'}")
        if not gates:
            print("GATE none: penna ran no gated suite, so there is nothing to enforce")
        if not gates or not all(g["passed"] for g in gates):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
