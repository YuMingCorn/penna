# Diagram Suite Guide

- **Interactive Suite Viewer**: [index.html](index.html)

## Diagrams

| Diagram | Type | Interactive Viewer | SVG | PNG |
| --- | --- | --- | --- | --- |
| [Penna — 11 子套件依賴層級與延遲載入邊界](#01-dependency-layers) | `architecture` | [01-dependency-layers.html](01-dependency-layers.html) | [01-dependency-layers.svg](01-dependency-layers.svg) | [01-dependency-layers.png](01-dependency-layers.png) |
| [Penna — AI-Native 極致左移防線與分層驗證閉環](#02-shift-left-loop) | `architecture` | [02-shift-left-loop.html](02-shift-left-loop.html) | [02-shift-left-loop.svg](02-shift-left-loop.svg) | [02-shift-left-loop.png](02-shift-left-loop.png) |

<a id="01-dependency-layers"></a>
## Penna — 11 子套件依賴層級與延遲載入邊界

> 無環分層 DAG（src/penna・189 檔・80,316 行）・正向白名單守門・顯式延遲載入邊界

[Interactive HTML](01-dependency-layers.html) · [SVG](01-dependency-layers.svg) · [PNG](01-dependency-layers.png)

![Penna — 11 子套件依賴層級與延遲載入邊界](01-dependency-layers.svg)

### Dependency Summary

| Element | Fan-in | Fan-out | Cycle |
| --- | ---: | ---: | --- |
| **Agent 與服務容器 (runtime/agent/)** | 1 | 2 | — |
| **多輪引擎與串流工具執行 (runtime/core/)** | 1 | 2 | — |
| **config/ (8 檔・1,119 行)** | 2 | 0 | — |
| **context/ (23 檔)** | 1 | 1 | — |
| **model/ (17 檔)** | 1 | 1 | — |
| **permission/ (5 檔)** | 1 | 1 | — |
| **tools/ (23 檔)** | 1 | 1 | — |
| **trace/ (6 檔)** | 1 | 1 | — |
| **子代理調度與政策 (runtime/subagent/)** | 1 | 1 | — |
| **sandbox/ (3 檔・1,331 行)** | 1 | 0 | — |
| **task/ (4 檔・1,046 行)** | 1 | 0 | — |
| **utils/ (14 檔・1,785 行)** | 1 | 0 | — |
| **CLI 延遲啟動熱路徑** | 0 | 1 | — |
| **TUI・斜線指令・ACP・Trace CLI** | 0 | 1 | — |
| **Python SDK 根入口** | 0 | 1 | — |

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **入口介面與延遲啟動層（cli/ & SDK）** | zone | `src/penna/__init__.py:5`<br>`src/penna/cli/__init__.py:13` | cli/ 為頂層編排層；startup_probe.py 鎖定 8 個入口之禁止提早載入清單。 |
| **核心控制平面（runtime/）** | zone | `src/penna/runtime/agent/agent.py:91`<br>`src/penna/runtime/core/loop.py:509` | runtime/ 全子套件通過 mypy --strict 與 --warn-unreachable。 |
| **領域能力層（禁止上行依賴）** | zone | `scripts/guard.py:39`<br>`CODEBASE_MAP.md:10` | 五個領域子套件全部通過 mypy --strict，且經 Tarjan SCC 驗證零循環。 |
| **基礎設施與葉節點** | zone | `src/penna/config/primitives.py:177`<br>`src/penna/utils/events.py:22` | config/ 零內部依賴；utils/、sandbox/、task/ 僅允許依賴 config 或 utils。 |
| **Python SDK 根入口** | card (自建) | `src/penna/__init__.py:5` | 已修復 PermissionResult 與 query 指向 runtime.core.loop。 |
| **CLI 延遲啟動熱路徑** | card (自建) | `src/penna/cli/__init__.py:13`<br>`src/penna/cli/launch.py:214`<br>`src/penna/cli/app.py:42` | 點擊右上角箭頭可跳轉至 AI-Native 防線閉環圖。 |
| **TUI・斜線指令・ACP・Trace CLI** | card (自建) | `src/penna/cli/screen/fullscreen.py:155`<br>`src/penna/cli/trace_cli.py:11`<br>`src/penna/cli/acp.py:14` | cli/ 既有 440 個 mypy 錯誤逐檔凍結，新檔一律 0 錯誤。 |
| **Agent 與服務容器 (runtime/agent/)** | card (自建) | `src/penna/runtime/agent/agent.py:91`<br>`src/penna/runtime/agent/wiring.py:19` | runtime/agent/ 對所有下層能力做顯式依賴注入。 |
| **多輪引擎與串流工具執行 (runtime/core/)** | card (自建) | `src/penna/runtime/core/loop.py:509`<br>`src/penna/runtime/core/executor.py:314` | 確定性控制平面中樞；核心狀態機無任何動態匯入。 |
| **子代理調度與政策 (runtime/subagent/)** | card (自建) | `src/penna/runtime/subagent/runner.py:560`<br>`src/penna/runtime/subagent/registry.py:86` | 子代理生命週期與主代理共享唯讀服務容器。 |
| **permission/ (5 檔)** | card (自建) | `src/penna/permission/engine.py:1116` | 白名單：{config, context, model, sandbox, tools, utils}。 |
| **tools/ (23 檔)** | card (自建) | `src/penna/tools/__init__.py:1` | 白名單：{config, context, sandbox, task, utils}；嚴禁依賴 model 或 runtime。 |
| **context/ (23 檔)** | card (自建) | `src/penna/context/session.py:457` | 白名單：{config, model, trace, utils}；嚴禁依賴 tools 或 permission。 |
| **model/ (17 檔)** | card (自建) | `src/penna/model/pool.py:640` | 白名單：{config, utils}；唯一封裝 httpx 推論連線。 |
| **trace/ (6 檔)** | card (自建) | `src/penna/trace/recorder.py:229` | 白名單：{config, model, utils}。 |
| **sandbox/ (3 檔・1,331 行)** | card (自建) | `src/penna/sandbox/sandbox.py:407` | 白名單：{config, utils}。 |
| **task/ (4 檔・1,046 行)** | card (自建) | `src/penna/task/store.py:206` | 白名單：{config, utils}。 |
| **utils/ (14 檔・1,785 行)** | card (自建) | `src/penna/utils/events.py:22` | 白名單：{config}。 |
| **config/ (8 檔・1,119 行)** | card (自建) | `src/penna/config/primitives.py:177` | 白名單：空集合（零內部依賴）。 |
| **延遲匯入** | connector | `src/penna/__init__.py:5` | 透過 _LAZY 延遲解析 Agent / query / PermissionResult。 |
| **build() / query()** | connector | `src/penna/cli/app.py:276` | Frame 1 後於背景執行緒裝配 Agent 與啟動 TurnRunner。 |
| **事件與活動流** | connector | `src/penna/cli/panels/activity.py:1` | TUI 面板訂閱子代理時間軸與 Runtime 事件流。 |
| **rt_agent -> pkg_perm** | connector | `src/penna/runtime/agent/agent.py:215` | 裝配 PermissionEngine 與 CheckpointManager。 |
| **rt_agent -> pkg_tools** | connector | `src/penna/runtime/agent/wiring.py:19` | 掛載內建工具與 MCP 工具箱。 |
| **rt_core -> pkg_ctx** | connector | `src/penna/runtime/core/loop.py:547` | 讀寫 Session WAL、壓縮與背景記憶萃取。 |
| **SSE 串流** | connector | `src/penna/runtime/core/loop.py:1076` | 透過 ModelPool 派發主推論與輔助審判模型。 |
| **rt_sub -> pkg_trace** | connector | `src/penna/trace/recorder.py:229` | 無損寫入 Execution Trace 與觀測日誌。 |
| **pkg_perm -> pkg_sandbox** | connector | `src/penna/permission/engine.py:1` | 權限判定串接 OS Sandbox 執行邊界。 |
| **pkg_tools -> pkg_task** | connector | `src/penna/tools/tasks.py:1` | Task 工具讀寫 TaskStore 與 Worktree。 |
| **pkg_ctx -> pkg_utils** | connector | `src/penna/context/session.py:1` | 使用 atomic I/O、file_lock、redact 與 Typed Events。 |
| **pkg_model -> pkg_config** | connector | `src/penna/model/pool.py:13` | 讀取操作常數與設定規格。 |
| **pkg_trace -> pkg_config** | connector | `src/penna/trace/recorder.py:1` | 讀取 Trace 路徑與脫敏常數。 |

<a id="02-shift-left-loop"></a>
## Penna — AI-Native 極致左移防線與分層驗證閉環

> 零新依賴標準庫工具鏈・單次 AST 引擎・逐檔只降不升基準・乾淨子行程啟動探針

[Interactive HTML](02-shift-left-loop.html) · [SVG](02-shift-left-loop.svg) · [PNG](02-shift-left-loop.png)

![Penna — AI-Native 極致左移防線與分層驗證閉環](02-shift-left-loop.svg)

### Dependency Summary

| Element | Fan-in | Fan-out | Cycle |
| --- | ---: | ---: | --- |
| **scripts/guard.py 單次 AST** | 1 | 1 | — |
| **scripts/arch_baseline.json** | 1 | 1 | — |
| **.githooks/pre-commit** | 1 | 1 | — |
| **GitHub Actions CI** | 1 | 0 | — |
| **CLI Mypy 逐檔基準** | 1 | 0 | — |
| **Ruff 零容忍紅線 (0.08s)** | 1 | 0 | — |
| **基準單調收緊 (--tighten)** | 1 | 0 | — |
| **多輪交錯冷啟動計時** | 1 | 0 | — |
| **AGENTS.md 協作底線** | 0 | 1 | — |
| **索引新鮮度驗證 (0.05s)** | 0 | 1 | — |
| **CODEBASE_MAP.md** | 0 | 1 | — |
| **Mypy Strict 10 套件 (0.6s)** | 0 | 1 | — |
| **scripts/startup_probe.py** | 0 | 1 | — |

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **Stage 0：設計與上下文** | zone | `CODEBASE_MAP.md:1`<br>`AGENTS.md:1` | 零手動子模組說明檔；索引由原始碼靜態推導。 |
| **Tier 0：編輯極速閉環** | zone | `scripts/verify.py:143`<br>`pyproject.toml:66` | 每次改檔後高頻觸發；guard 與 codemap 共用單次 AST 解析。 |
| **Tier 1：提交前把關** | zone | `.githooks/pre-commit:20`<br>`scripts/startup_probe.py:1` | 接軌 .githooks/pre-commit；啟動檢核採 100% 決定性指標避免抖動。 |
| **Tier 2：全局整合與收緊** | zone | `.github/workflows/ci.yml:30`<br>`scripts/verify.py:210` | 整合前與 CI 執行完整測試、多輪冷啟動計時與基準收緊。 |
| **CODEBASE_MAP.md** | card (自建) | `scripts/codemap.py:1`<br>`CODEBASE_MAP.md:1` | 點擊右上角箭頭可檢視 11 子套件依賴層級圖。 |
| **AGENTS.md 協作底線** | card (自建) | `AGENTS.md:1` | 精簡 45 行根目錄規範，指向機械化工具而非冗長說教。 |
| **GLOSSARY.md & ADRs** | card (自建) | `GLOSSARY.md:1`<br>`docs/agents/domain.md:1` | 對齊既有領域命名與不可違反之系統不變數。 |
| **Ruff 零容忍紅線 (0.08s)** | card (開源) | `pyproject.toml:66` | 全庫 0 違規，本地、編輯器與 CI 單一真相來源。 |
| **scripts/guard.py 單次 AST** | card (自建) | `scripts/guard.py:1` | 取代多段重複解析，任何新檔基準 ceiling 預設為 0。 |
| **Mypy Strict 10 套件 (0.6s)** | card (開源) | `pyproject.toml:84` | 加上 4 支防線腳本全面通過 mypy --strict。 |
| **索引新鮮度驗證 (0.05s)** | card (自建) | `scripts/verify.py:86` | 零重複解析開銷，杜絕過期文件。 |
| **scripts/arch_baseline.json** | card (自建) | `scripts/arch_baseline.json:1` | A 檔減債無法掩護 B 檔新增違規；新檔一律預設 0。 |
| **CLI Mypy 逐檔基準** | card (自建) | `scripts/guard.py:678` | 透過 guard.py --with-mypy-cli 觸發。 |
| **scripts/startup_probe.py** | card (自建) | `scripts/startup_probe.py:1` | 定位如 trace_cli -> loop_guard -> httpx 之完整鏈路。 |
| **.githooks/pre-commit** | card (自建) | `.githooks/pre-commit:1` | 已透過 git config core.hooksPath .githooks 啟用。 |
| **多輪交錯冷啟動計時** | card (自建) | `scripts/startup_probe.py:424` | 分離計時抖動於 Tier 2，Tier 1 維持零誤報。 |
| **完整測試與誠信閘門** | card (自建) | `tests/test_architecture_layers.py:1`<br>`tests/test_guardrails_tooling.py:1` | Tier 0 亦支援 --testmon 僅重跑受影響單元測試。 |
| **GitHub Actions CI** | card (外部服務) | `.github/workflows/ci.yml:30` | 消除本機與 CI 規則分歧。 |
| **基準單調收緊 (--tighten)** | card (自建) | `scripts/verify.py:224` | 保證技術債與啟動模組數只減不增。 |
| **codemap_md -> ruff_gate** | connector | `AGENTS.md:5` | 先看契約再修改，改完立即進 Tier 0。 |
| **agents_md -> ast_guard** | connector | `AGENTS.md:19` | 六項工程品質紅線直接映射為 AST 靜態規則。 |
| **ast_guard -> baseline_json** | connector | `scripts/guard.py:725` | AST 量測值逐檔比對 arch_baseline.json 上限。 |
| **mypy_core -> mypy_cli** | connector | `scripts/verify.py:165` | 核心 10 套件零容忍，cli/ 走逐檔基準線。 |
| **codemap_check -> precommit_hook** | connector | `.githooks/pre-commit:22` | 提交前確認索引與程式碼完全同步。 |
| **baseline_json -> timing_probe** | connector | `scripts/startup_probe.py:575` | 讀取 startup_budgets 執行多輪冷啟動驗證。 |
| **startup_probe -> ci_workflow** | connector | `.github/workflows/ci.yml:31` | CI 同步跑決定性啟動防線阻擋提早載入回歸。 |
| **precommit_hook -> tighten_loop** | connector | `scripts/verify.py:224` | 還債後以 --tighten 鎖定新低上限。 |
