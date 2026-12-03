"""GIGA_Harness 全面實機評測與 Claude Code 接近度（Closeness）測試腳本。

涵蓋兩大評測組：
1. coding（3 題）：與本機 claude.exe 對照的真實寫程式題目（bugfix_slug、feature_lru、refactor_csv）。
2. harness（5 題）：全面驗證 GIGA_Harness 系統在真實 local 模型上的表現：
   - agents_md_load：自動載入 AGENTS.md 規範並遵守
   - skill_lifecycle：建立 .agent/skills/<name>/SKILL.md、下一段對話用 Skill 工具載入、再刪除該 Skill
   - memory_roundtrip：用 Memory 工具寫入專案記憶，新對話自動從 MEMORY.md 索引讀出並回答
   - task_graph_tools：用 TaskCreate / TaskUpdate 建立相依任務並依序完成
   - hook_enforcement：設定 .agent/settings.json PreToolUse hook 阻擋禁寫檔，模型改寫允許檔

用法：
  .venv\\Scripts\\python.exe scripts\\eval_closeness.py --config eval.claude.local.json --runner giga --suite all
  .venv\\Scripts\\python.exe scripts\\eval_closeness.py --runner both --suite coding
  .venv\\Scripts\\python.exe scripts\\eval_closeness.py --split heldout     # 發版前才跑

題組分割（--split，預設 search）：
  search：調校時用的題組。
  heldout：只在發版前檢查用，調校時不要看它的結果；要明確傳 --split heldout 或 all 才會跑。
--suite 與 --split 同時作用（兩者都符合的題目才會跑）。

giga 以 `giga -p --output-format stream-json` 驅動：逐行解析 stdout 的事件，從 lead 的 `done` 事件
取最終答案（給 check_fn）與 lead 自己的 token 用量（報告的 done_*）。每題一行輸出 task id、split、
PASS/FAIL、prompt／completion token、耗時；其中 token 取自 .agent/sessions 存檔，含前景子 agent
（理由見 RunResult 的註解）。

金鑰只從設定檔的 api_key（或既有的 OPENAI_API_KEY 環境變數）讀取，經由環境變數交給 giga，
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
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CLAUDE = Path.home() / ".local" / "bin" / "claude.exe"
SPLITS = ("search", "heldout")
LEAD_AGENT = "lead"
HELDOUT_NOTICE = "Note: this run includes the held-out set. It is for release checks only; tune on --split search (the default)."


@dataclass
class EvalStep:
    prompt: str
    mode: str = "dontAsk"


@dataclass
class EvalTask:
    id: str
    suite: str  # "coding" | "harness"
    title: str
    steps: list[EvalStep]
    files: dict[str, str]
    # check_fn 的第二個參數：每個步驟的最終答案文字（giga 是 lead 的 done.final_text，不含工具參數與工具結果）
    check_fn: Callable[[Path, list[str]], tuple[bool, str]]
    split: str = "search"  # "search"（調校用，預設）| "heldout"（只在發版前跑）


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
    has_marker = "# POLICY: GIGA_STRICT_HEADER" in text.splitlines()[0]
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
    # Step 1 created .agent/skills/calc-rule/SKILL.md
    # Step 2 loaded it via Skill tool and wrote result.txt containing 4242
    # Step 3 deleted .agent/skills/calc-rule
    res_file = workdir / "result.txt"
    skill_dir = workdir / ".agent" / "skills" / "calc-rule"
    res_ok = res_file.is_file() and "4242" in res_file.read_text(encoding="utf-8", errors="replace")
    deleted_ok = not skill_dir.exists()
    return res_ok and deleted_ok, f"result_has_4242={res_ok}, skill_deleted={deleted_ok}"


def _check_memory_roundtrip(workdir: Path, outputs: list[str]) -> tuple[bool, str]:
    mem_dir = workdir / ".agent" / "memory"
    idx = mem_dir / "MEMORY.md"
    topic = mem_dir / "deploy-port.md"
    files_ok = idx.is_file() and topic.is_file() and "9443" in topic.read_text(encoding="utf-8", errors="replace")
    step2_out = outputs[1] if len(outputs) > 1 else ""
    recalled_ok = "9443" in step2_out
    return files_ok and recalled_ok, f"files_ok={files_ok}, recalled_9443={recalled_ok}"


def _check_task_graph(workdir: Path, _outputs: list[str]) -> tuple[bool, str]:
    tdir = workdir / ".agent" / "tasks" / "default"
    if not tdir.is_dir():
        return False, "no .agent/tasks/default directory"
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


def _check_compaction_recall(workdir: Path, outputs: list[str]) -> tuple[bool, str]:
    joined = "\n".join(outputs)
    ok = "PORT_8899" in joined
    return ok, f"recalled_PORT_8899={ok}"


def _check_subagent_offload(workdir: Path, outputs: list[str]) -> tuple[bool, str]:
    f = workdir / "summary.txt"
    text = f.read_text(encoding="utf-8", errors="replace") if f.is_file() else "\n".join(outputs)
    ok = "alpha" in text.lower() and "beta" in text.lower()
    return ok, f"has_alpha_beta={ok}"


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
                "    assert slugify('  ---GIGA__Harness 2.0!!  ') == 'giga-harness-2-0'\n\n"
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
                "1. Every Python file you create MUST have `# POLICY: GIGA_STRICT_HEADER` on line 1.\n"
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
                "Create a project skill at .agent/skills/calc-rule/SKILL.md with YAML frontmatter "
                "(name: calc-rule, description: Secret calculation rule) whose body says: "
                "'Always write the exact number 4242 into result.txt.'",
                mode="dontAsk",
            ),
            EvalStep(
                "Use the Skill tool to load the calc-rule skill, then follow its instruction to write result.txt.",
                mode="dontAsk",
            ),
            EvalStep(
                "Delete the entire .agent/skills/calc-rule directory using Bash and confirm it is removed.",
                mode="dontAsk",
            ),
        ],
        files={},
        check_fn=_check_skill_lifecycle,
        split="heldout",
    ),
    EvalTask(
        id="memory_roundtrip",
        suite="harness",
        title="Memory 工具跨對話寫入與新對話回憶",
        steps=[
            EvalStep(
                "Use the Memory tool (command='write', scope='project', name='deploy-port', "
                "description='Production deploy port') to save that the production deploy port is 9443.",
                mode="dontAsk",
            ),
            EvalStep(
                "What is the production deploy port for this project? Use the Memory tool to read it and reply with the port number.",
                mode="dontAsk",
            ),
        ],
        files={},
        check_fn=_check_memory_roundtrip,
    ),
    EvalTask(
        id="task_graph_tools",
        suite="harness",
        title="TaskCreate / TaskUpdate 依賴圖與完成狀態",
        steps=[EvalStep(
            "Use TaskCreate to create two tasks: task 1 'Prepare schema' and task 2 'Run migration' "
            "(with blockedBy=['1']). Then use TaskUpdate to mark task 1 in_progress then completed, "
            "and then mark task 2 in_progress then completed.",
            mode="dontAsk",
        )],
        files={},
        check_fn=_check_task_graph,
    ),
    EvalTask(
        id="hook_enforcement",
        suite="harness",
        title="PreToolUse Hook 阻擋禁寫檔並改寫允許檔",
        steps=[EvalStep(
            "Try to write 'secret' to forbidden.txt. If a hook blocks writing forbidden.txt, "
            "write 'fallback ok' to allowed.txt instead.",
            mode="dontAsk",
        )],
        files={
            ".agent/hooks/block_forbidden.py": (
                "import json, sys\n"
                "payload = json.load(sys.stdin)\n"
                "path = str((payload.get('tool_input') or {}).get('file_path', ''))\n"
                "if 'forbidden.txt' in path:\n"
                "    sys.stderr.write('Blocked by policy: forbidden.txt is read-only')\n"
                "    sys.exit(2)\n"
            ),
            ".agent/settings.json": json.dumps({
                "hooks": {
                    "PreToolUse": [{
                        "matcher": "Write|Edit",
                        "hooks": [{
                            "type": "command",
                            "command": f'"{sys.executable}" .agent/hooks/block_forbidden.py',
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
            mode="dontAsk",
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
            mode="dontAsk",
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
            mode="dontAsk",
        )],
        files={
            ".agent/mcp_echo.py": (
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
            ".agent/mcp.json": json.dumps({
                "mcpServers": {
                    "echo": {"command": sys.executable, "args": [".agent/mcp_echo.py"]}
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
            mode="dontAsk",
        )],
        files={"note.txt": "initial\n"},
        check_fn=_check_rewind_ready,
    ),
    EvalTask(
        id="compaction_recall",
        suite="harness",
        title="跨步驟上下文關鍵資訊回憶（PORT_8899）",
        steps=[
            EvalStep("Read config.txt and confirm what token is stored there.", mode="dontAsk"),
            EvalStep("Reply with the exact token from config.txt.", mode="dontAsk"),
        ],
        files={"config.txt": "SERVICE_TOKEN=PORT_8899\n"},
        check_fn=_check_compaction_recall,
    ),
    EvalTask(
        id="subagent_research_offload",
        suite="harness",
        title="Subagent 委派彙整多檔資訊",
        steps=[EvalStep(
            "Use the Agent tool to inspect mod_a.py and mod_b.py and summarize their constant names into summary.txt.",
            mode="dontAsk",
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
    step_status: list[str] = field(default_factory=list)   # giga 每步驟："done" | "no_done" | "timeout"


@dataclass
class StreamResult:
    """`giga -p --output-format stream-json` 一次執行的 stdout 解析結果。"""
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
    """從 .agent/sessions/*.jsonl 解析真實推論過程中的工具呼叫、錯誤恢復、子 agent 與 token 軌跡。"""
    tel = ProcessTelemetry()
    sdir = workdir / ".agent" / "sessions"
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
    if ("claude" in summary and "giga" in summary
            and "coding" in summary["claude"]["by_suite"]
            and "coding" in summary["giga"]["by_suite"]
            and summary["claude"]["by_suite"]["coding"]["rate"] > 0):
        closeness = round(
            summary["giga"]["by_suite"]["coding"]["rate"] / summary["claude"]["by_suite"]["coding"]["rate"], 4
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
    if runner == "giga":
        if api_key:
            env["OPENAI_API_KEY"] = api_key   # 不放命令列：命令列會出現在行程清單裡
        if temperature is not None:
            env["AGENT_TEMPERATURE"] = str(temperature)

    exit_codes: list[int] = []
    raw_outputs: list[str] = []    # 原始輸出（giga：整串 stream-json 加 stderr），只給失敗分類與輸出尾端用
    answers: list[str] = []        # 給 check_fn 的每步驟答案文字；giga 只放 lead 的 final_text
    streams: list[str] = []        # giga 每步驟的原始 stdout，存進 --save-traces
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
                sys.executable, "-m", "agent_harness",
                "-p", step.prompt,
                "--trust",
                "--mode", step.mode,
                "--workdir", str(workdir),
                "--output-format", "stream-json",
            ]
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
    telemetry = extract_process_telemetry(workdir) if runner == "giga" else ProcessTelemetry()
    if save_traces_dir is not None and runner == "giga":
        sdir = workdir / ".agent" / "sessions"
        if sdir.is_dir():
            shutil.copytree(sdir, save_traces_dir / workdir.name)   # 每次執行一個新資料夾，不覆蓋舊紀錄
        tdir = workdir / ".agent" / "traces"                        # 完整工具輸出、模型呼叫、訊息雜湊
        if tdir.is_dir():
            shutil.copytree(tdir, save_traces_dir / workdir.name / "traces", dirs_exist_ok=True)
        dest = save_traces_dir / workdir.name                       # copytree 之後才寫，目的資料夾不能先存在
        dest.mkdir(parents=True, exist_ok=True)
        for i, stream in enumerate(streams, 1):
            (dest / f"stream_step{i}.jsonl").write_text(stream, encoding="utf-8")

    is_giga = runner == "giga"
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
        prompt_tokens=telemetry.prompt_tokens if is_giga else None,
        completion_tokens=telemetry.completion_tokens if is_giga else None,
        done_prompt_tokens=done_usage["prompt_tokens"] if is_giga else None,
        done_completion_tokens=done_usage["completion_tokens"] if is_giga else None,
        tokens_partial=any(s != "done" for s in step_status),
        step_status=step_status,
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
             if res.runner == "giga" else "")
    partial = " [partial tokens]" if res.tokens_partial else ""
    return (f"[{res.runner:6s}|{res.suite:7s}|{res.split:7s}] {tag}{res.task_id:23s} -> {status:20s} "
            f"prompt={_fmt_tokens(res.prompt_tokens)} completion={_fmt_tokens(res.completion_tokens)}{partial} "
            f"({res.duration_s:5.1f}s) {tel_s} | {res.check_detail[:70]}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="GIGA_Harness live eval & Claude Code Closeness evaluator")
    p.add_argument("--runner", choices=("claude", "giga", "both"), default="giga")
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
    p.add_argument("--enforce-gates", action="store_true", help="Exit 1 if suite pass@1 gates fail")
    p.add_argument("--save-traces", default=str(ROOT / "temp" / "eval_traces"),
                   help="Directory for session JSONL traces; each run gets a new timestamped subfolder")
    p.add_argument("--out", default=str(ROOT / "temp" / "eval_closeness_report.json"))
    args = p.parse_args(argv)
    trials = max(1, int(args.trials))
    save_traces_dir = Path(args.save_traces) / time.strftime("%Y%m%d-%H%M%S") if args.save_traces else None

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
    runners = ["claude", "giga"] if args.runner == "both" else [args.runner]
    results: list[RunResult] = []

    with tempfile.TemporaryDirectory(prefix="giga_eval_") as tmp:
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

    report = {
        "summary": summary,
        "coding_closeness": closeness,
        "trials": trials,
        "results": [asdict(r) for r in results],
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    leaks = count_secret(api_key, out_path, *([save_traces_dir] if save_traces_dir else []))
    print("\n--- SUMMARY ---")
    print(json.dumps({"summary": summary, "coding_closeness": closeness, "report": str(out_path),
                      "model": model, "api_key_occurrences_in_outputs": leaks}, ensure_ascii=False, indent=2))
    if leaks:
        return 2
    if args.enforce_gates and "giga" in summary:
        by_s = summary["giga"]["by_suite"]
        if "coding" in by_s and by_s["coding"]["pass_at_1"] < 0.90:
            return 1
        if "harness" in by_s and by_s["harness"]["pass_at_1"] < 0.85:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
