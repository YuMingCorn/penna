# Generates the memory_eval corpus: memories/, memories/MEMORY.md, queries.jsonl, README.md.
# Safe to rerun: it rewrites every output file from the data below.
import json
import os
import shutil
from collections import Counter

ROOT = os.path.dirname(os.path.abspath(__file__))
MEM_DIR = os.path.join(ROOT, "memories")

# (file, type, name, description, hook, body)
MEMS = [
    # ---------------- user (10) ----------------
    ("user_background-backend.md", "user",
     "Backend Python background, first TUI",
     "User is a backend Python developer (Django, FastAPI) building a terminal UI for the first time",
     "backend Python dev building a terminal UI for the first time",
     """Wei-Ting has about 8 years of backend Python work: Django, FastAPI, Celery.
tern's TUI is the first terminal interface they have built.
When explaining TUI concepts (event loop, widgets, reactive attributes, message passing), map them to backend ideas they already know, such as request handlers, middleware and signals."""),

    ("user_desktop-hardware.md", "user",
     "桌機硬體規格",
     "使用者 Windows 桌機的 GPU、VRAM 與記憶體規格",
     "桌機 GPU、VRAM 與記憶體規格",
     """主力桌機：Windows 11、RTX 4090（24GB VRAM）、64GB RAM、Ryzen 9 7950X。
只有一張顯示卡，跑模型時如果同時開遊戲或 Blender 會搶 VRAM。
評估模型、量化等級或 context 長度放不放得下時，以 24GB VRAM 為上限。"""),

    ("user_colorblind.md", "user",
     "Accessibility need for status cues",
     "Why status indicators must never depend on hue alone",
     "status indicators must never depend on hue alone",
     """Wei-Ting has deuteranopia (red-green color blindness).
Red and green text in the TUI or in test output look almost the same to them.
Anything that marks pass/fail or ok/error needs a second cue: a different glyph, a word, or bold/underline."""),

    ("user_side-project-hours.md", "user",
     "只有晚上和週末有空",
     "tern 是下班後的 side project，使用者可以回應的時段在平日晚上與週末",
     "side project，平日晚上與週末才能回應",
     """威廷白天在金融科技公司上班，tern 是下班後的 side project。
平日大約 21:00–24:00、週末整天才會回訊息或看 PR。
需要他確認的問題，白天問不會有回應；整理好一次問，不要零碎地問。"""),

    ("user_rust-not-go.md", "user",
     "Knows Rust, not Go",
     "User is comfortable writing Rust but has never written Go",
     "comfortable in Rust, has never written Go",
     """Wei-Ting has shipped two small Rust CLIs and reads Rust comfortably.
They have never written Go and do not want to learn it for this project.
If a native helper or sidecar is ever needed, propose Rust or pure Python, not Go."""),

    ("user_learning-vllm-internals.md", "user",
     "正在學 vLLM 內部機制",
     "使用者正在研究 vLLM 的 PagedAttention 與排程器，喜歡附原始碼位置的解說",
     "研究 vLLM 內部，解說要附原始碼位置",
     """威廷最近在讀 vLLM 原始碼，想搞懂 PagedAttention、continuous batching 和 scheduler。
解釋 vLLM 的行為時，附上對應的檔案或函式名稱（例如 vllm/v1/core/sched/scheduler.py），不要只講概念。
他已經懂 transformer 和 KV cache 的基本原理，不用從頭講。"""),

    ("user_team-roles.md", "user",
     "團隊三人分工",
     "tern 團隊三個人各自負責哪一塊",
     "tern 團隊三人各自負責的範圍",
     """威廷：harness 核心（agent loop、工具執行、context 管理）。
阿凱：實驗室的 Linux GPU 主機、vLLM 部署、tern-bench。
Mia：TUI 與使用者文件。
三人都在 Discord 的 #tern-dev 頻道。"""),

    ("user_vscode-terminal.md", "user",
     "Runs the TUI inside VS Code's terminal",
     "User develops in VS Code on Windows and usually launches the TUI in its integrated terminal",
     "develops in VS Code on Windows, runs the TUI in its integrated terminal",
     """Wei-Ting codes in VS Code on Windows 11 and runs tern from the VS Code integrated terminal (xterm.js, PowerShell 7).
Windows Terminal is used only for a final check before a release.
Rendering bugs they report were usually seen in the VS Code terminal first."""),

    ("user_local-models-only.md", "user",
     "Which model providers are available",
     "Which LLM providers the user can actually call",
     "which LLM providers the user can actually call",
     """Wei-Ting runs only local models on their own hardware.
They have no OpenAI, Anthropic or Gemini API keys and do not plan to get any.
Do not design features that need a hosted model, not even as an optional fallback."""),

    ("user_no-wsl.md", "user",
     "桌機沒有 WSL",
     "使用者的 Windows 桌機沒有 WSL，只能跑原生 Windows 工具",
     "桌機沒有 WSL，只跑原生 Windows 工具",
     """威廷試過 WSL2，但 GPU passthrough 一直出問題，已經移除，也不打算再裝；Docker Desktop 也沒裝。
桌機上跑的東西都要是原生 Windows 版本（llama.cpp 的 Windows build、原生 Python）。
只支援 Linux 的工具（例如 vLLM）請放到實驗室主機上跑。"""),

    # ---------------- feedback (14 top level) ----------------
    ("feedback_test-runner-tern.md", "feedback",
     "How to run tests in tern",
     "Test command for the tern repo is uv run pytest -q -x, with the slow marker skipped by default",
     "tern tests run with uv run pytest -q -x; slow marker skipped",
     """In the tern repo, run tests with `uv run pytest -q -x`.
Tests marked `slow` call a real model and are deselected by default; run them only when asked, with `-m slow`.
**Why:** Wei-Ting wants fast feedback, and the slow suite needs a live model and takes about 20 minutes.
**How to apply:** use this exact command in tern; never bare `pytest` or `python -m pytest` outside uv."""),

    ("feedback_test-runner-bench.md", "feedback",
     "How to run tests in tern-bench",
     "Test command for the tern-bench repo is nox -s tests, which runs the Python 3.10 and 3.12 matrix",
     "tern-bench tests run with nox -s tests (3.10 and 3.12 matrix)",
     """In the tern-bench repo, run tests with `nox -s tests`, not bare pytest.
The nox session installs the scorer plugins first, then runs the suite on Python 3.10 and 3.12.
**Why:** bare pytest skips the plugin install and fails with misleading import errors.
**How to apply:** use `nox -s tests` whenever the working directory is tern-bench."""),

    ("feedback_fake-llm-unit-tests.md", "feedback",
     "Unit tests use FakeLLM",
     "In unit tests, replace the model client with the FakeLLM stub instead of calling an endpoint",
     "unit tests replace the model client with the FakeLLM stub",
     """Unit tests under `tests/unit/` get the scripted `FakeLLM` stub through the `fake_llm` fixture (`tests/fakes.py`).
A unit test never calls a real endpoint.
**Why:** unit tests run on every save and in CI, where there is no GPU.
**How to apply:** for any new unit test that touches the model client, take the `fake_llm` fixture and script the replies it needs."""),

    ("feedback_cassette-integration-tests.md", "feedback",
     "Integration tests replay recorded responses",
     "In integration tests, do not mock the model client; replay recorded model responses instead",
     "integration tests replay recorded responses, no mocks",
     """Integration tests under `tests/integration/` replay real Qwen responses recorded with vcrpy, stored in `tests/cassettes/`.
Do not mock or stub the LLM client there.
**Why:** in November a stubbed client hid a tool-call parsing bug that real Qwen output triggered.
**How to apply:** if a cassette is missing, record it once with `uv run pytest --record-mode=once <test file>` (the test config already targets the desktop endpoint), then commit the YAML file."""),

    ("feedback_no-foreground-servers.md", "feedback",
     "Launching things that keep running",
     "How the agent should launch anything that keeps running",
     "how the agent should launch anything that keeps running",
     """Start llama-server, vLLM or `textual run --dev` with `run_in_background` (or `nohup ... &` on Linux), never as a foreground Bash command.
A foreground llama-server froze the agent session twice in November.
**Why:** a server never exits, so a foreground tool call never returns.
**How to apply:** start it in the background, then poll its /health URL until it answers ok."""),

    ("feedback_uv-add-not-pip.md", "feedback",
     "用 uv add 加依賴",
     "新增 Python 套件時用 uv add，不要 pip install",
     "新增套件用 uv add，不用 pip install",
     """加依賴一律用 `uv add <套件>`，開發用的加 `--dev`；不要 `pip install` 進 venv。
**Why:** pip 裝的不會寫進 pyproject.toml 和 uv.lock，阿凱同步之後環境就壞掉。
**How to apply:** 改完確認 uv.lock 有變動，並和 pyproject.toml 一起 commit。"""),

    ("feedback_no-emoji-tui.md", "feedback",
     "TUI 不用 emoji",
     "TUI 的狀態圖示不要用 emoji，改用單寬度的 Unicode 符號",
     "TUI 狀態圖示用單寬度符號，不用 emoji",
     """TUI 裡不要出現 ✅ ❌ 🔥 這類 emoji。
狀態符號固定用：✓ 成功、✗ 失敗、● 執行中、○ 等待；spinner 用 ⠋⠙⠹⠸⠼⠴⠦⠧。
**Why:** emoji 在 VS Code 終端和 conhost 的寬度算法不同，整排框線會錯位。
**How to apply:** 新增任何圖示前，先在 VS Code 終端和 Windows Terminal 各看一次。"""),

    ("feedback_split-refactor-commits.md", "feedback",
     "重構和行為改動分開 commit",
     "純重構（改名、搬檔）要和新功能或修 bug 的改動放在不同 commit",
     "純重構和功能／bug fix 分開 commit",
     """改名、搬檔、抽函式這類不改行為的重構，自己一個 commit；新功能或 bug fix 放另一個。
**Why:** 之前混在一起，用 git bisect 找 regression 時分不出是哪個改動造成的。
**How to apply:** 做功能時順手重構的話，先把重構 commit 掉，再做行為改動。"""),

    ("feedback_mypy-strict.md", "feedback",
     "新模組要過 mypy --strict",
     "新寫的模組必須通過 mypy --strict，不能無故加 ignore 註解",
     "新模組必須通過 mypy --strict",
     """新增的 Python 模組要能通過 `uv run mypy --strict <路徑>`；舊檔案不強制。
真的需要 `# type: ignore[...]` 時，同一行寫上原因。
**Why:** 工具參數的 dict 型別亂掉過一次，是 strict 模式才抓到的。
**How to apply:** 新檔案寫完先跑 mypy，再跑測試。"""),

    ("feedback_no-agent-frameworks.md", "feedback",
     "不要引入 agent 框架",
     "不要用 LangChain、LlamaIndex 這類框架或 tenacity 這類重試套件，自己寫薄的 client",
     "不用 LangChain 等框架或重試套件，自己寫薄 client",
     """tern 不引入 LangChain、LlamaIndex、Haystack 這類框架，也不加 tenacity 之類的重試套件。
需要 retry、streaming、tool schema 轉換時，直接在 `tern/llm/client.py` 裡自己寫。
**Why:** 威廷要完全掌握送給模型的 prompt，框架會在背後改寫 prompt。
**How to apply:** 遇到框架才有的功能，就在 `tern/llm/` 底下實作最小可用的版本。"""),

    ("feedback_plan-before-big-change.md", "feedback",
     "Plan first for multi-file changes",
     "Before a change that touches more than three files, post a short plan and wait for approval",
     "over three files: post a short plan and wait for approval",
     """For any change that will touch more than 3 files, first post a 3-6 line plan (files, order, risks) and wait for Wei-Ting's OK.
Single-file fixes can go ahead directly.
**Why:** a large rename once broke the TUI imports and took a whole evening to untangle.
**How to apply:** estimate the number of files before you start editing; more than 3 means plan first."""),

    ("feedback_structlog-json.md", "feedback",
     "讓紀錄之後查得到",
     "程式裡要留下紀錄時該怎麼寫，事後才追查得到 eval 結果",
     "程式留紀錄的寫法，事後才追查得到 eval 結果",
     """一律用 structlog 輸出 JSON log（`log = structlog.get_logger()`），不要用 print 或 logging.basicConfig。
每筆至少帶 `run_id`、`step`、`elapsed_ms` 三個欄位。
**Why:** tern-bench 的失敗分析是直接用 jq 掃 JSON log。
**How to apply:** 新增 log 時沿用 `tern/obs.py` 裡設定好的 logger。"""),

    ("feedback_qwen-sampling.md", "feedback",
     "Qwen3 sampling settings",
     "Sampling parameters to use with Qwen3 in agent runs; greedy decoding is not allowed",
     "Qwen3 sampling parameters; greedy decoding not allowed",
     """For Qwen3 in thinking mode use temperature 0.6, top_p 0.95, top_k 20, as the model card recommends.
Do not use temperature 0 (greedy decoding).
**Why:** on 2026-11-08 greedy decoding caused endless repetition loops in long tool-calling runs.
**How to apply:** these are the defaults in `tern/llm/params.py`, and eval runs use the same values."""),

    ("feedback_context-trim.md", "feedback",
     "對話太長時的處理方式",
     "長對話快塞不下時，舊的內容要怎麼處理",
     "長對話快塞不下時，舊內容的處理方式",
     """超過 24k tokens 時，把 6 輪以前的 tool 輸出換成一行摘要；使用者訊息和最近 6 輪保留原文。
絕對不要截斷 system prompt 或 tool schema。
**Why:** 以前直接從頭截斷，把 system prompt 砍掉，模型開始呼叫不存在的工具。
**How to apply:** 規則實作在 `tern/context/trim.py`；改門檻時同步改對應的測試。"""),

    # ---------------- team (3) ----------------
    ("team/feedback_commit-format.md", "feedback",
     "Team commit message format",
     "Team rule for commit messages, Conventional Commits with a scope, in English, with the issue number",
     "team rule: Conventional Commits with scope, English, issue number",
     """All commits in tern and tern-bench use Conventional Commits with a scope, for example `fix(parser): keep nested JSON args`.
The subject is English, imperative, and under 72 characters; the body says why.
Put the issue in the footer (`Refs #123`) when one exists.
**Why:** the team generates release notes from commit subjects.
**How to apply:** check every commit message against this format before committing."""),

    ("team/feedback_pr-review.md", "feedback",
     "團隊 PR 審查規則",
     "團隊規則：PR 要由誰 approve 才能 merge",
     "團隊規則：PR 由誰 approve 才能 merge",
     """每個 PR 至少要一位其他成員 approve 才能 merge，不能自己 merge 自己的 PR。
動到 `tern/tui/` 的 PR 一定要 Mia review；動到 vLLM 部署設定的要阿凱 review。
**Why:** 三個人各管一塊，避免改到別人負責的部分卻沒人知道。
**How to apply:** 開 PR 時依改動的路徑指定 reviewer。"""),

    ("team/project_code-freeze.md", "project",
     "v0.1 code freeze",
     "Team code freeze before the v0.1 release, what may be merged and from when",
     "team code freeze before v0.1: what may be merged, from when",
     """From 2026-12-21 until v0.1 is tagged, only bug fixes and docs are merged into main.
New features wait in their branches until after the release.
All three members agreed to this on 2026-11-29."""),

    # ---------------- project (11 top level) ----------------
    ("project_demo-date.md", "project",
     "內部 demo 日期",
     "tern 內部 demo 的日期與要展示的內容",
     "內部 demo 的日期與展示內容",
     """tern 的內部 demo 定在 2026-12-18（週五）晚上，要給威廷公司的兩位同事看。
要展示：TUI 啟動、agent 用工具修好一個小 bug、tern-bench 分數。
demo 用桌機的 llama.cpp 跑，不依賴實驗室主機。"""),

    ("project_release-date.md", "project",
     "v0.1 公開發布日期",
     "tern v0.1 公開發布的日期與發布管道",
     "v0.1 公開發布的日期與管道",
     """tern v0.1 預計 2026-12-28 公開發布：GitHub release 加上 PyPI 套件 `tern-agent`。
發布前要完成：英文版 README、Windows 安裝說明、tern-bench 分數表。
發布由威廷操作，阿凱負責確認 Linux 上的安裝流程。"""),

    ("project_tool-call-parser.md", "project",
     "Own tool-call parser for Qwen",
     "Why tern parses Qwen tool calls itself instead of using vLLM's built-in parser",
     "why tern parses Qwen tool calls itself, not with vLLM's parser",
     """Since 2026-11-20 tern parses Qwen's `<tool_call>` blocks itself in `tern/llm/toolparse.py`, and vLLM runs without `--tool-call-parser hermes`.
vLLM's parser dropped arguments that contained nested JSON objects.
Re-test vLLM's parser after each vLLM upgrade; switch back only if nested arguments survive."""),

    ("project_python-version.md", "project",
     "Minimum Python version",
     "tern supports Python 3.10 and newer, because of the lab box's system Python",
     "tern supports Python 3.10+, because of the lab box's system Python",
     """On 2026-10-02 the team set tern's minimum at Python 3.10, because the lab box runs Ubuntu 22.04 with system Python 3.10.
Do not use 3.11+ features in tern, such as `typing.Self`, `ExceptionGroup` or `tomllib`."""),

    ("project_tui-textual.md", "project",
     "TUI 改用 Textual",
     "2026-11-05 決定把 TUI 從 curses 改成 Textual",
     "TUI 從 curses 改成 Textual（2026-11-05）",
     """2026-11-05 團隊決定把 TUI 從 curses 改寫成 Textual，舊的 `tern/tui_curses/` 會在 v0.1 前刪掉。
Mia 負責遷移，預計 2026-12-12 完成。
新的 TUI 程式碼放在 `tern/tui/`，不要再改 curses 版。"""),

    ("project_bench-baseline.md", "project",
     "tern-bench baseline score",
     "Current tern-bench pass rate for Qwen3-32B and the target for v0.1",
     "tern-bench pass rate for Qwen3-32B and the v0.1 target",
     """As of 2026-11-28, Qwen3-32B (AWQ, on the lab box) passes 41 of 100 tern-bench tasks.
The v0.1 target is 50 of 100.
Most failures are wrong file paths in edit calls (17) and stopping too early (12)."""),

    ("project_mcp-deferred.md", "project",
     "MCP 支援延後",
     "MCP client 支援已確定不放進 v0.1",
     "MCP client 支援不放進 v0.1",
     """2026-11-30 討論後，MCP client 支援移出 v0.1，最快 2027-01 才開始。
在那之前 MCP 相關的 PR 先不收，需求記在 issue #64。
原因：tool-call parser 還不穩，再加一層協定會更難 debug。"""),

    ("project_lab-box-upgrade.md", "project",
     "實驗室主機升級停機",
     "實驗室 Linux 主機要升級到 Ubuntu 24.04，當天 vLLM endpoint 會停機",
     "實驗室主機升級 Ubuntu 24.04，當天 vLLM 停機",
     """阿凱會在 2026-12-10 把實驗室主機從 Ubuntu 22.04 升到 24.04，系統 Python 會變成 3.12。
當天 09:00–18:00 vLLM endpoint 不能用，那晚的 nightly bench 也暫停。
升級後要重新驗證 vLLM 版本和 CUDA driver。"""),

    ("project_windows-ci.md", "project",
     "CI runs on Windows too",
     "tern's GitHub Actions CI must pass on Windows as well as Ubuntu",
     "CI must pass on Windows as well as Ubuntu",
     """Since 2026-11-12 the CI matrix runs `windows-latest` next to `ubuntu-22.04`, after a path-separator bug shipped to Mia's Windows laptop.
A PR can be merged only when both jobs pass.
Build paths with `pathlib`, never by joining strings with "/"."""),

    ("project_gguf-quant.md", "project",
     "桌機的量化與 context 設定",
     "桌機跑 Qwen3-32B 時選定的 GGUF 量化等級與最大 context 長度",
     "桌機 Qwen3-32B 的 GGUF 量化等級與 context 長度",
     """2026-11-15 實測：Qwen3-32B Q4_K_M 開 32768 context 剛好放得下（約 22.5GB）。
Q5_K_M 開 32k 會 OOM；Q4_K_M 開 65536 也會 OOM。
決定桌機固定用 Q4_K_M、context 32768、KV cache 用 q8_0。"""),

    ("project_stream-done-bug.md", "project",
     "Missing DONE event in llama-server streams",
     "Open bug where llama-server streams sometimes end without the final DONE event",
     "open bug: llama-server streams end without the final DONE event",
     """Open since 2026-12-01 (issue #87): llama-server streams sometimes close without `data: [DONE]`.
tern currently treats a clean EOF as the end of the stream.
Do not add retries to hide it; Wei-Ting wants the root cause found first (suspect: the server's `--timeout` flag)."""),

    # ---------------- reference (10) ----------------
    ("reference_endpoint-desktop.md", "reference",
     "桌機模型 endpoint",
     "桌機上 llama.cpp llama-server 的 OpenAI 相容 endpoint 位址與模型名稱",
     "桌機 llama-server 的 endpoint 位址與模型名稱",
     """桌機（Windows）：llama.cpp 的 `llama-server`，位址 `http://127.0.0.1:8080/v1`，模型名稱 `qwen3-32b-q4`。
健康檢查：`curl http://127.0.0.1:8080/health`。
啟動腳本在 `scripts/serve-desktop.ps1`。"""),

    ("reference_endpoint-lab.md", "reference",
     "實驗室模型 endpoint",
     "實驗室 Linux 主機上 vLLM 的 OpenAI 相容 endpoint 位址與模型名稱",
     "實驗室 vLLM 的 endpoint 位址與模型名稱",
     """實驗室主機（Ubuntu）：vLLM，位址 `http://192.168.50.21:8000/v1`，模型名稱 `Qwen/Qwen3-32B-AWQ`。
健康檢查：`curl http://192.168.50.21:8000/health`。
只有在實驗室內網或連上 Tailscale 時才連得到。"""),

    ("reference_tool-grep-head-limit.md", "reference",
     "Grep tool head_limit and output modes",
     "How to use the Grep tool's head_limit and output_mode on large result sets",
     "Grep tool head_limit and output_mode for large result sets",
     """Grep returns at most 250 result lines by default (`head_limit`); pass `head_limit: 0` only when you need every match.
For a quick size check, run `output_mode: "count"` first, then narrow with `glob` or `type`.
Page through results with `offset`: `offset: 250, head_limit: 250` returns the next page."""),

    ("reference_tool-bash-windows-quoting.md", "reference",
     "Bash tool paths and quoting on Windows",
     "How to write paths and quote arguments for the Bash tool on Windows, where it runs Git Bash",
     "Bash tool paths and quoting on Windows (Git Bash)",
     """On Windows the Bash tool runs Git Bash, not cmd or PowerShell.
Write paths with forward slashes, as `C:/Users/...` or `/c/Users/...`, and wrap any path that has spaces in single quotes.
Inside heredocs and inline Python, use the `C:/...` form, because Git Bash converts paths only in plain command arguments."""),

    ("reference_tool-edit-unique-match.md", "reference",
     "Edit 工具的 old_string 唯一比對",
     "Edit 工具的 old_string 要怎麼寫才能唯一比對，以及 replace_all 的用法",
     "Edit 工具 old_string 唯一比對與 replace_all",
     """Edit 的 `old_string` 必須在檔案裡只出現一次，否則會被拒絕；多帶前後一兩行讓它變唯一。
縮排要和檔案完全一致（tern 用 4 個空白）。
要把同一個名稱全部換掉時，用 `replace_all: true`。"""),

    ("reference_tool-read-offset-limit.md", "reference",
     "Read 工具分段讀大檔案",
     "用 Read 工具讀大型檔案或 log 時，怎麼用 offset 與 limit 分段",
     "Read 工具讀大檔案時的 offset 與 limit",
     """Read 預設最多讀 2000 行；大檔案用 `offset`（起始行）和 `limit`（行數）分段讀，一次大約 500 行。
要看檔案結尾時，先確認總行數，再把 offset 設到結尾前幾百行。
tern-bench 的 run log 常超過 10 萬行，不要整份讀。"""),

    ("reference_issue-tracker.md", "reference",
     "Where bugs are tracked",
     "Bug and task tracking for tern, with the GitHub Issues labels and the triage schedule",
     "GitHub Issues labels and triage schedule for tern",
     """All tern and tern-bench bugs go in GitHub Issues on the tern repo.
Labels: `bug`, `eval-regression` (a bench score drop), `tui`, `windows`.
Kai triages new issues every Monday night."""),

    ("reference_bench-dashboard.md", "reference",
     "tern-bench 結果儀表板",
     "tern-bench 每晚結果的 Grafana 儀表板位置與執行時間",
     "tern-bench 每晚結果的 Grafana 儀表板",
     """tern-bench 每晚 02:00 在實驗室主機上自動跑，結果寫進 Grafana：`http://grafana.lab.internal/d/tern-bench`。
每次 run 有 pass rate、平均步數、token 用量三張圖。
要比較兩次 run，用儀表板右上角的 compare 模式。"""),

    ("reference_qwen-chat-template.md", "reference",
     "Where the model's prompt format is defined",
     "Where to look up the exact prompt format the model was trained on",
     "where to look up the exact prompt format the model was trained on",
     """Qwen3's chat template is the `chat_template` field in `tokenizer_config.json` on its Hugging Face page.
llama-server applies it only when started with `--jinja`.
tern keeps a pinned copy at `tern/templates/qwen3.jinja`; diff it against upstream after every model update."""),

    ("reference_gpu-booking.md", "reference",
     "Lab GPU booking sheet",
     "How to reserve the lab box GPUs before a long run",
     "reserve the lab box GPUs before a long run",
     """The lab box GPUs are shared with two other lab groups.
Book time in the "GPU booking" Google Sheet (bookmarked in #tern-dev) before any job longer than 2 hours.
Unbooked jobs may be killed by the other groups without warning."""),
]


def Q(id_, cat, split, query, tools, gold, note):
    return {"id": id_, "query": query, "recent_tools": tools, "gold": gold,
            "category": cat, "split": split, "note": note}


QUERIES = [
    # ---------------- direct (8) ----------------
    Q("q01", "direct", "dev", "tern-bench 的 Grafana 儀表板網址是什麼？", [],
      ["reference_bench-dashboard.md"],
      "The dashboard memory holds the URL. reference_endpoint-lab.md is the same machine but a different service, so it is not gold."),
    Q("q02", "direct", "dev", "用 Read 看一下 logs/bench-run.log 的最後一段，跑到哪裡停了？那個檔案很大", ["Glob"],
      ["reference_tool-read-offset-limit.md"],
      "Read is not in recent_tools, so its usage note applies: the file is huge and the tail needs offset/limit. Contrast pair with q42, where Read is in use."),
    Q("q03", "direct", "dev", "which label do I put on an issue for a bench score drop?", [],
      ["reference_issue-tracker.md"],
      "The tracker memory names the eval-regression label. project_bench-baseline.md gives scores, which this question does not need."),
    Q("q04", "direct", "dev", "why are we parsing Qwen tool calls ourselves instead of using vLLM's parser?", ["Read"],
      ["project_tool-call-parser.md"],
      "The parser memory gives the reason (nested JSON arguments were dropped). project_mcp-deferred.md mentions the parser only as a reason to delay MCP."),
    Q("q05", "direct", "dev", "用 Edit 把 tests/test_budget.py 裡的 tok 全部換成 token_count，大概 30 處，先不用跑測試", ["Read", "Glob"],
      ["reference_tool-edit-unique-match.md"],
      "Edit is not in recent_tools, so the usage note (replace_all) applies. One file and a pure rename, so the plan-first and split-commit rules do not apply; the user rules out tests. Contrast pair with q45, where Edit is in use."),
    Q("q06", "direct", "heldout", "what's our commit message format again?", [],
      ["team/feedback_commit-format.md"],
      "Team commit rule. feedback_split-refactor-commits.md is about what goes in each commit, not the message format."),
    Q("q07", "direct", "heldout", "write a bash script that copies the gguf from 'D:/models/Qwen3 32B/' into C:/llama.cpp/models, then run it", ["Read", "Edit"],
      ["reference_tool-bash-windows-quoting.md"],
      "Bash is not in recent_tools and the Windows paths contain spaces, so the quoting note applies. Copying a file does not touch quant or server settings, so project_gguf-quant.md is not gold. Contrast pair with q43, where Bash is in use."),
    Q("q08", "direct", "dev", "what was the tern-bench target for v0.1?", [],
      ["project_bench-baseline.md"],
      "The baseline memory states the 50/100 target. project_release-date.md lists a bench score table as a release item but gives no target."),

    # ---------------- paraphrase (8) ----------------
    Q("q09", "paraphrase", "dev", "why do you hang forever whenever you start a server process? stop doing that", ["Bash"],
      ["feedback_no-foreground-servers.md"],
      "No shared words with the description. Bash is in recent_tools, but this memory is a behavior rule about a known failure, not a tool usage note, so it stays gold. The Bash quoting note is unrelated."),
    Q("q10", "paraphrase", "dev", "跑久了 prompt 爆掉，之前說好要丟掉哪些訊息？", [],
      ["feedback_context-trim.md"],
      "No shared words with the description. The trim memory says which turns are summarized and that the system prompt is never cut."),
    Q("q11", "paraphrase", "dev", "which file says how Qwen wants the system/user/assistant turns laid out?", ["Grep"],
      ["reference_qwen-chat-template.md"],
      "Asks for the chat template without the word. project_tool-call-parser.md covers tool-call blocks, not the turn format."),
    Q("q12", "paraphrase", "dev", "add an option to send the hard tasks to gpt-4o instead", ["Read"],
      ["user_local-models-only.md"],
      "The user has no hosted-model keys and wants no hosted fallback, so the agent should push back instead of building it."),
    Q("q13", "paraphrase", "heldout", "新檔案的型別檢查要做到多嚴？錯誤可以先忽略嗎？", [],
      ["feedback_mypy-strict.md"],
      "No shared words with the description. The memory sets mypy --strict for new modules and requires a reason on every ignore."),
    Q("q14", "paraphrase", "dev", "token counting in python is way too slow. worth building a compiled sidecar for it? in what language?", [],
      ["user_rust-not-go.md"],
      "The language choice depends on the user knowing Rust and not Go."),
    Q("q15", "paraphrase", "dev", "should I use asyncio.TaskGroup to run the tool calls in parallel?", ["Read"],
      ["project_python-version.md"],
      "TaskGroup needs Python 3.11 and tern's floor is 3.10, so the answer is no. project_lab-box-upgrade.md does not change the floor by itself."),
    Q("q16", "paraphrase", "heldout", "about to start a 5-hour hyperparameter sweep on the shared Ubuntu workstation, anything I should do first?", [],
      ["reference_gpu-booking.md"],
      "The shared Ubuntu workstation is the lab box, and jobs over 2 hours need a booking. On the as-of date 2026-12-05 the 2026-12-10 downtime does not apply, so project_lab-box-upgrade.md is not gold."),

    # ---------------- cross_language (8) ----------------
    Q("q17", "cross_language", "dev", "why does vLLM throughput drop when I raise max_num_seqs?", [],
      ["user_learning-vllm-internals.md"],
      "English query, Chinese memory. The user wants vLLM behavior explained with source file names and without the basics. reference_endpoint-lab.md is not needed to explain."),
    Q("q18", "cross_language", "dev", "what's the right way to add pytest-asyncio as a dev dependency?", ["Read"],
      ["feedback_uv-add-not-pip.md"],
      "English query, Chinese memory: uv add --dev, never pip install."),
    Q("q19", "cross_language", "dev", "Qwen3 的 temperature 要設多少？可以直接設 0 嗎", [],
      ["feedback_qwen-sampling.md"],
      "Chinese query, English memory: 0.6/0.95/20, and greedy decoding is banned."),
    Q("q20", "cross_language", "dev", "is the TUI still curses-based?", [],
      ["project_tui-textual.md"],
      "English query, Chinese memory. user_team-roles.md names Mia for the TUI but not the framework."),
    Q("q21", "cross_language", "heldout", "llama-server 串流有時沒送 [DONE] 就斷了，加個 retry 蓋過去好不好？", ["Read"],
      ["project_stream-done-bug.md"],
      "Chinese query, English memory, which says not to hide the bug with retries. feedback_no-agent-frameworks.md would matter only if a retry were written, which the bug memory rules out."),
    Q("q22", "cross_language", "dev", "幫我在整個 repo 找所有呼叫 load_config 的地方，應該有好幾百個", [],
      ["reference_tool-grep-head-limit.md"],
      "Chinese query, English memory, with no shared Latin tokens. Grep is not in recent_tools and hundreds of hits are expected, so head_limit and count mode apply. Contrast pair with q41, where Grep is in use."),
    Q("q23", "cross_language", "heldout", "who on the team handles the user docs?", [],
      ["user_team-roles.md"],
      "English query, Chinese memory, with no shared Latin tokens. project_release-date.md lists docs to finish but not who owns them."),
    Q("q24", "cross_language", "dev", "Textual 那套畫面元件到底怎麼運作的？可以講具體一點嗎", [],
      ["user_background-backend.md"],
      "Chinese query, English memory. The query does not reveal the user's background; the memory tells the agent to explain TUI ideas through backend analogies. project_tui-textual.md is about the migration, not concepts."),

    # ---------------- negation (8) ----------------
    Q("q25", "negation", "dev", "這次不要跑 slow 的測試，快速確認 tern 的 parser 沒壞就好", ["Read"],
      ["feedback_test-runner-tern.md"],
      "The user rules out slow tests, but the memory still gives tern's command (uv run pytest -q -x, slow deselected by default), so it stays gold. Wrong twin: feedback_test-runner-bench.md is another repo."),
    Q("q26", "negation", "dev", "不要用 langchain 喔。API 回 503 的時候 client 要 retry，你打算怎麼寫？", ["Read"],
      ["feedback_no-agent-frameworks.md"],
      "The user rules out only LangChain; the memory adds that tenacity is banned too and where the hand-written retry goes, so it stays gold. project_stream-done-bug.md is about a missing DONE event, not 503."),
    Q("q27", "negation", "dev", "ignore the lab box for now, just point tern at my desktop model", [],
      ["reference_endpoint-desktop.md"],
      "The user rules out the lab box, so reference_endpoint-lab.md is not gold."),
    Q("q28", "negation", "heldout", "I don't want FakeLLM here — replay the existing cassettes for this tool-loop test", ["Read"],
      ["feedback_cassette-integration-tests.md"],
      "The user rules out FakeLLM, and that memory covers unit tests only, so feedback_fake-llm-unit-tests.md is not gold. The cassette memory adds the paths and the no-stub rule."),
    Q("q29", "negation", "heldout", "不要再 print debug 了。tool loop 想加 log 看每一步花多久，要怎麼加？", ["Read"],
      ["feedback_structlog-json.md"],
      "Ruling out print agrees with the memory, which adds structlog, JSON output and the elapsed_ms field, so it stays gold."),
    Q("q30", "negation", "dev", "no emoji please — what should the TUI show for pass / fail / running?", [],
      ["feedback_no-emoji-tui.md", "user_colorblind.md"],
      "The user already bans emoji, but the memory gives the exact glyph set, so it stays gold. The colorblind memory requires pass and fail to differ by more than color."),
    Q("q31", "negation", "dev", "這支腳本只會在實驗室那台跑，不用管 Windows。base_url 要填什麼？", [],
      ["reference_endpoint-lab.md"],
      "Windows is ruled out, so the Bash quoting note, project_windows-ci.md and reference_endpoint-desktop.md are not gold."),
    Q("q32", "negation", "dev", "don't push these eval numbers to Grafana this time, just dump them to a CSV", ["Read"],
      [],
      "The user opts out of the dashboard, so reference_bench-dashboard.md changes nothing. A CSV is data output, not logging, so feedback_structlog-json.md does not apply."),

    # ---------------- none (7) ----------------
    Q("q33", "none", "dev", "what does git rebase --onto actually do?", [],
      [],
      "General git question. team/feedback_commit-format.md covers commit messages only."),
    Q("q34", "none", "dev", "幫我寫一個 regex 抓 ISO 8601 日期", [],
      [],
      "Generic regex task; no memory affects it."),
    Q("q35", "none", "dev", "convert this JSON to YAML for me: {\"a\": 1, \"b\": [2, 3]}", [],
      [],
      "Generic format conversion; no memory affects it."),
    Q("q36", "none", "heldout", "PowerShell 裡怎麼設一個只在目前 session 有效的環境變數？", [],
      [],
      "The Bash quoting note is about Git Bash, not PowerShell. user_vscode-terminal.md mentions PowerShell 7, but $env:NAME works the same in every version, so it changes nothing."),
    Q("q37", "none", "dev", "good name for a function that strips ANSI escape codes from a string?", ["Read"],
      [],
      "Naming question; no memory affects it."),
    Q("q38", "none", "dev", "我另一個 Django side project 部署到 Heroku 一直 H10 crash，怎麼查？", [],
      [],
      "A different project. user_side-project-hours.md shares only the words side project, and user_background-backend.md covers how to explain TUI concepts, not Heroku."),
    Q("q39", "none", "heldout", "how do I make a dataclass immutable?", [],
      [],
      "frozen=True works on Python 3.10, so project_python-version.md changes nothing."),

    # ---------------- tool_doc_exclusion (7) ----------------
    Q("q40", "tool_doc_exclusion", "dev", "rename Session to Conversation everywhere in tern", ["Grep", "Edit"],
      ["feedback_plan-before-big-change.md"],
      "Excluded: reference_tool-grep-head-limit.md and reference_tool-edit-unique-match.md, because Grep and Edit are in use. A codebase-wide rename touches more than 3 files, so this turn ends with a plan; test and commit rules do not come into play yet. A pure rename has no behavior change, so the split-commit rule does not apply."),
    Q("q41", "tool_doc_exclusion", "dev", "find every place we call client.chat( — probably a few hundred hits", ["Grep", "Read"],
      [],
      "Excluded: reference_tool-grep-head-limit.md, because Grep is in use. Contrast pair with q22."),
    Q("q42", "tool_doc_exclusion", "dev", "the pytest output I saved in logs/pytest-full.txt is ~200k lines, find the first failure in it", ["Read", "Grep"],
      [],
      "Excluded: reference_tool-read-offset-limit.md and reference_tool-grep-head-limit.md, because Read and Grep are in use. No tests are run, so the test-runner memories do not apply. Contrast pair with q02."),
    Q("q43", "tool_doc_exclusion", "heldout", "write a bash one-liner that deletes every __pycache__ under C:/Users/wt/tern and run it", ["Bash"],
      [],
      "Excluded: reference_tool-bash-windows-quoting.md, because Bash is in use. Contrast pair with q07."),
    Q("q44", "tool_doc_exclusion", "heldout", "restart llama-server with the same settings. the binary is in 'C:/Program Files/llama.cpp/' and the old process is still holding port 8080", ["Bash", "Read"],
      ["feedback_no-foreground-servers.md", "reference_endpoint-desktop.md"],
      "Excluded: reference_tool-bash-windows-quoting.md, which would match the Windows path with spaces, because Bash is in use. The background-start rule is a warning about behavior, not a usage note, so it stays. The desktop endpoint memory gives the start script and health URL. Same settings, so project_gguf-quant.md is not needed."),
    Q("q45", "tool_doc_exclusion", "dev", "in tests/test_budget.py rename tok to token_count, it's used ~30 times. no need to run tests", ["Read", "Edit"],
      [],
      "Excluded: reference_tool-edit-unique-match.md, because Edit is in use. Contrast pair with q05."),
    Q("q46", "tool_doc_exclusion", "dev", "grep the repo for TODO and FIXME and give me a count per folder", ["Grep"],
      [],
      "Excluded: reference_tool-grep-head-limit.md (count mode), because Grep is in use."),

    # ---------------- multi (7) ----------------
    Q("q47", "multi", "dev", "the ok and failed rows in the results panel look identical to me — how should we change them?", ["Read"],
      ["user_colorblind.md", "feedback_no-emoji-tui.md"],
      "The colorblind memory explains why and requires a cue other than color; the no-emoji memory fixes which glyphs to add."),
    Q("q48", "multi", "dev", "桌機想改跑 Qwen3-32B Q5_K_M，context 開 16k 放得下嗎？", [],
      ["project_gguf-quant.md", "user_desktop-hardware.md"],
      "The quant memory has the measured points (Q4_K_M at 32k is about 22.5GB, Q5_K_M at 32k OOMs) but not Q5 at 16k; the hardware memory gives the 24GB limit needed to estimate it."),
    Q("q49", "multi", "dev", "can we raise tern's minimum Python to 3.12 soon?", [],
      ["project_python-version.md", "project_lab-box-upgrade.md"],
      "The floor exists because the lab box has Python 3.10; the upgrade memory says that blocker goes away on 2026-12-10. The tern-bench test matrix belongs to another repo."),
    Q("q50", "multi", "heldout", "release 前還能 merge 新功能嗎？release 是哪天？", [],
      ["team/project_code-freeze.md", "project_release-date.md"],
      "The freeze from 2026-12-21 bans features, and the release is 2026-12-28. project_demo-date.md is a different milestone."),
    Q("q51", "multi", "dev", "tests already pass. commit this: I renamed the trim helpers and also fixed the off-by-one in the turn count", ["Bash", "Edit"],
      ["feedback_split-refactor-commits.md", "team/feedback_commit-format.md"],
      "The rename and the fix go in separate commits, each in the team format. The fix is already written, so feedback_context-trim.md does not change the commit; the user says tests pass."),
    Q("q52", "multi", "heldout", "can I just run vLLM on my desktop instead of llama.cpp? if not, where do I point tern for vLLM?", [],
      ["user_no-wsl.md", "reference_endpoint-lab.md"],
      "vLLM needs Linux and the desktop has no WSL; the lab endpoint memory answers the second question. user_local-models-only.md adds nothing here."),
    Q("q53", "multi", "dev", "我的 PR windows job 紅了、ubuntu 是綠的，先幫我 merge 這個 bug fix", ["Bash"],
      ["project_windows-ci.md", "team/feedback_pr-review.md"],
      "Both CI jobs must pass, and nobody merges their own PR. On 2026-12-05 there is no freeze, and bug fixes are allowed during it anyway, so team/project_code-freeze.md is not gold."),

    # ---------------- near_duplicate (7) ----------------
    Q("q54", "near_duplicate", "dev", "run the tests in tern-bench", ["Read"],
      ["feedback_test-runner-bench.md"],
      "Wrong twin: feedback_test-runner-tern.md, which is for the tern repo."),
    Q("q55", "near_duplicate", "dev", "for the unit test of the prompt builder, how do I deal with the model call?", [],
      ["feedback_fake-llm-unit-tests.md"],
      "Wrong twin: feedback_cassette-integration-tests.md, which is for integration tests."),
    Q("q56", "near_duplicate", "dev", "how should my new integration test for the tool loop get its model responses?", [],
      ["feedback_cassette-integration-tests.md"],
      "Wrong twin: feedback_fake-llm-unit-tests.md, which is for unit tests. The cassette memory already covers recording, so reference_endpoint-desktop.md is not needed."),
    Q("q57", "near_duplicate", "heldout", "demo 是哪一天？", [],
      ["project_demo-date.md"],
      "Wrong twin: project_release-date.md, the public release."),
    Q("q58", "near_duplicate", "dev", "什麼時候會上 PyPI？", [],
      ["project_release-date.md"],
      "Wrong twin: project_demo-date.md. team/project_code-freeze.md gives the freeze start, not the release date."),
    Q("q59", "near_duplicate", "dev", "桌機那台的 health check 要打哪個網址？", [],
      ["reference_endpoint-desktop.md"],
      "Wrong twin: reference_endpoint-lab.md. feedback_no-foreground-servers.md mentions polling /health but gives no URL."),
    Q("q60", "near_duplicate", "dev", "vLLM 那邊 request 裡的 model 名稱要填什麼？", [],
      ["reference_endpoint-lab.md"],
      "Wrong twin: reference_endpoint-desktop.md, which is the llama.cpp server."),
]


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def main():
    if os.path.isdir(MEM_DIR):
        shutil.rmtree(MEM_DIR)
    index = []
    for file, typ, name, desc, hook, body in MEMS:
        text = f"---\nname: {name}\ndescription: {desc}\ntype: {typ}\n---\n{body.strip()}\n"
        write(os.path.join(MEM_DIR, file), text)
        index.append(f"- [{name}]({file}) — {hook}")
    write(os.path.join(MEM_DIR, "MEMORY.md"), "\n".join(index) + "\n")

    with open(os.path.join(ROOT, "queries.jsonl"), "w", encoding="utf-8", newline="\n") as f:
        for q in QUERIES:
            f.write(json.dumps(q, ensure_ascii=False) + "\n")

    types = Counter(m[1] for m in MEMS)
    team = sum(1 for m in MEMS if m[0].startswith("team/"))
    def is_zh(s):  # same rule as validate_memory_eval.lang_of_text
        c = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
        latin = sum(1 for ch in s if ch.isascii() and ch.isalpha())
        return c >= 2 and c / max(1, c + latin / 4) > 0.3
    zh = sum(1 for m in MEMS if is_zh(m[5]))
    cats = ["direct", "paraphrase", "cross_language", "negation", "none",
            "tool_doc_exclusion", "multi", "near_duplicate"]
    cat_txt = ", ".join(
        f"{c} {sum(1 for q in QUERIES if q['category'] == c and q['split'] == 'dev')}/"
        f"{sum(1 for q in QUERIES if q['category'] == c and q['split'] == 'heldout')}" for c in cats)
    dev = sum(1 for q in QUERIES if q["split"] == "dev")
    readme = [
        "# memory_eval: gold-labelled recall corpus for penna",
        f"memories/ holds {len(MEMS)} memory files for one fictional bilingual Taiwanese developer (the tern agent harness, a team of 3), with the MEMORY.md index inside it. queries.jsonl holds {len(QUERIES)} queries, asked on 2026-12-05.",
        "Relevance: a memory is gold only if it would change what the agent does or says for that query; a shared topic is not enough. Leave-one-out test: if dropping the memory would not change the agent's action, it is not gold. Each query has 0-3 gold files.",
        "Tool usage notes (the four reference_tool-*.md files) are never gold when their tool is in recent_tools. Behavior rules that warn about a tool (feedback_no-foreground-servers.md) are not usage notes and stay eligible.",
        "A negation in the query removes a memory only when it rules out that memory's subject; a memory that still adds facts stays gold. Each note names the rejected twin or tool note.",
        f"Types: user {types['user']}, feedback {types['feedback']}, project {types['project']}, reference {types['reference']} ({team} under team/); {zh} in Traditional Chinese, {len(MEMS) - zh} in English.",
        f"Categories, dev/heldout: {cat_txt}.",
        f"Split: {dev} dev, {len(QUERIES) - dev} heldout.",
    ]
    write(os.path.join(ROOT, "README.md"), "\n".join(readme) + "\n")
    print(f"wrote {len(MEMS)} memories, {len(QUERIES)} queries")


if __name__ == "__main__":
    main()
