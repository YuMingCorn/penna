# Diagram Suite Guide

- **Interactive Suite Viewer**: [index.html](index.html)

## Diagrams

| Diagram | Type | Interactive Viewer | SVG | PNG |
| --- | --- | --- | --- | --- |
| [Penna Agent Harness — 系統總覽架構圖 (C4 L1/L2)](#01-architecture) | `architecture` | [01-architecture.html](01-architecture.html) | [01-architecture.svg](01-architecture.svg) | [01-architecture.png](01-architecture.png) |
| [Penna 核心控制與決策流程圖 (Turn Lifecycle)](#02-flowchart) | `flowchart` | [02-flowchart.html](02-flowchart.html) | [02-flowchart.svg](02-flowchart.svg) | [02-flowchart.png](02-flowchart.png) |
| [Penna 跨模組執行時序圖 (Streaming Multi-Tool Turn)](#03-sequence) | `sequence` | [03-sequence.html](03-sequence.html) | [03-sequence.svg](03-sequence.svg) | [03-sequence.png](03-sequence.png) |

<a id="01-architecture"></a>
## Penna Agent Harness — 系統總覽架構圖 (C4 L1/L2)

> v0.8.0・本地終端編碼與資料分析代理框架・分層＋核心焦點拓撲

[Interactive HTML](01-architecture.html) · [SVG](01-architecture.svg) · [PNG](01-architecture.png)

![Penna Agent Harness — 系統總覽架構圖 (C4 L1/L2)](01-architecture.svg)

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **入口層與互動介面** | zone | `src/penna/cli/__init__.py:14`<br>`src/penna/__init__.py:3` | CLI 支援快速子命令分流（version/config/skills/plugin/setup）與全螢幕 TUI，Python API 透過 __getattr__ 延遲匯出（? / runtime-bound）。 |
| **上下文、設定與擴充層** | zone | `src/penna/config/sources.py:1`<br>`src/penna/context/session.py:1` | 負責 9 層設定優先權解析、WAL Session、專案指令/Skills/Plugins 與 scoped Memory。 |
| **核心執行引擎 (Runtime Hub)** | zone | `src/penna/runtime/loop.py:475`<br>`src/penna/runtime/executor.py:308` | 事件驅動狀態機核心：協調多輪推論、唯讀 Early-Launch、Hook 生命週期、迴圈保護、壓縮與子代理。 |
| **模型路由與推論供應商** | zone | `src/penna/model/pool.py:31`<br>`src/penna/model/client.py:1` | 管理 Tier1/Tier2 輔助模型派發、熔斷切換（CircuitBreaker）、重試與多供應商 SSE 協定。 |
| **權限治理、工具執行與背景任務** | zone | `src/penna/permission/engine.py:67`<br>`src/penna/tools/base.py:78`<br>`src/penna/task/store.py:18` | 決定性 6 模式權限引擎、延遲啟動工具註冊表、MCP/Playwright 橋接與 Git Worktree 隔離任務。 |
| **持久化儲存、快照與觀測** | zone | `src/penna/context/session.py:42`<br>`src/penna/runtime/trace.py:5`<br>`src/penna/permission/checkpoint.py:23` | 跨程序檔案鎖保護之 JSONL WAL、未壓縮 Trace 目錄與不改動 commit 歷史的 Git Tree 快照。 |
| **CLI 與全螢幕 TUI (app.py / screen.py)** | card (自建) | `src/penna/cli/app.py:726`<br>`src/penna/cli/screen.py:1`<br>`src/penna/cli/launch.py:1` | 透過 run_interruptible 驅動 query() 並提供即時 steering 中斷注入。 |
| **Slash 命令與工作區信任閘道** | card (自建) | `src/penna/cli/commands/registry.py:422`<br>`src/penna/permission/trust.py:72` | 未信任工作區會封鎖專案 .env、專案 Skills、Plugin Packs 與 Named Agents（? / runtime-bound）。 |
| **Python Library API (penna)** | card (自建) | `src/penna/__init__.py:3`<br>`src/penna/runtime/loop.py:1225` | 透過 penna.__getattr__ 動態匯入（? / runtime-bound），供程式化整合呼叫。 |
| **Config 設定** | card (自建) | `src/penna/config/sources.py:1`<br>`src/penna/context/settings.py:29` | 解析順序：default < packaged_env < user_env < user < project < project_env < local < env < flag。 |
| **Session WAL** | card (自建) | `src/penna/context/session.py:807`<br>`src/penna/context/compact.py:1` | session.repair() 自動補齊未回應工具呼叫，支援 clear_outputs 與 replace 壓縮。 |
| **外掛與 Skills** | card (自建) | `src/penna/context/project.py:325`<br>`src/penna/context/plugins.py:1389` | 外掛的 hooks 與 mcpServers 須經顯式核准才啟用（? / runtime-bound）。 |
| **Scoped Memory** | card (自建) | `src/penna/context/memory.py:1`<br>`src/penna/context/precompute.py:1` | 提供關鍵字或輔助 LLM 記憶召回，以及背景側車摘要預先計算。 |
| **Agent & TurnRunner** | card (自建) | `src/penna/runtime/agent.py:124`<br>`src/penna/runtime/loop.py:475` | 主導 prepare_turn → stream_model_turn → execute_tool_batch → evaluate_termination 迴圈。 |
| **StreamingToolExecutor** | card (自建) | `src/penna/runtime/executor.py:354`<br>`src/penna/runtime/executor.py:632` | 串流期間針對唯讀前綴工具提前派工，寫入工具自動切成單筆批次序列化。 |
| **HookDispatcher & Guards** | card (自建) | `src/penna/runtime/hooks.py:78`<br>`src/penna/runtime/loop.py:633` | Hook 支援 python/command/prompt/http 四種執行器（? / runtime-bound）。 |
| **Subagent & Compaction** | card (自建) | `src/penna/runtime/subagent.py:55`<br>`src/penna/runtime/compaction.py:1066` | 子代理強制採 sync 壓縮與外層權限收斂；達 max_turns 時執行無工具 wrap-up 輪次。 |
| **ModelPool & CircuitBreaker (pool.py)** | card (自建) | `src/penna/model/pool.py:31`<br>`src/penna/model/pool.py:1518` | 主串流與 classifier/summary 輔助呼叫分離，串流中斷時發送 StreamRestart。 |
| **SSE Client & Providers (client.py)** | card (自建) | `src/penna/model/client.py:786`<br>`src/penna/model/providers/__init__.py:16` | 依 provider 動態派發對應模型類別（? / runtime-bound）並即時偵測重複迴圈。 |
| **外部 LLM 推論端點 (HTTP/SSE)** | card (外部服務) | `src/penna/model/providers/anthropic.py:1`<br>`src/penna/model/providers/gemini.py:1` | 經由 httpx 非同步串流連線，實際端點由執行期環境變數與設定決定。 |
| **PermissionEngine** | card (自建) | `src/penna/permission/engine.py:67`<br>`src/penna/model/classifier.py:21` | auto 模式遇風險操作時呼叫 fail-closed PermissionClassifier 評估。 |
| **ToolRegistry** | card (自建) | `src/penna/tools/base.py:233`<br>`src/penna/tools/__init__.py:4` | 延遲工具透過 ToolSearch 動態激活 schema，降低系統提示詞負擔（? / runtime-bound）。 |
| **MCP & Browser** | card (外部服務) | `src/penna/tools/mcp.py:387`<br>`src/penna/tools/browser.py:13` | 動態探索遠端 mcp__<server>__ 工具；Playwright 為可選依賴（? / runtime-bound）。 |
| **Task & Worktree** | card (自建) | `src/penna/task/store.py:18`<br>`src/penna/task/worktree.py:35` | 透過外部 git CLI 建立隔離 worktree 分支供背景或子代理任務獨立修改。 |
| **JSONL WAL & Traces** | card (自建) | `src/penna/context/session.py:109`<br>`src/penna/runtime/trace.py:5`<br>`src/penna/utils/file_lock.py:12` | 關鍵紀錄（compact/checkpoint）觸發背景 fsync 確保持久化與崩潰可恢復。 |
| **Git Checkpoint** | card (外部服務) | `src/penna/permission/checkpoint.py:90`<br>`src/penna/permission/checkpoint.py:144` | 每輪請求首次檔案異動前自動建立 git tree SHA 快照（排除 .penna/traces/**）。 |
| **query() / Typed Events** | connector | `src/penna/cli/app.py:736` | CLI/SDK 呼叫 query() 並即時消費事件串流與權限互動回呼。 |
| **conn-1** | connector | `src/penna/runtime/agent.py:1145` | 讀取 messages、專案規則、記憶與寫回 Session 訊息。 |
| **conn-2** | connector | `src/penna/runtime/loop.py:1032` | 主推論串流、輔助分類/摘要派發與 StreamRestart 通知。 |
| **權限裁決 & 工具派工** | connector | `src/penna/runtime/executor.py:512` | Executor 查詢 PermissionEngine 並依讀並行／寫序列分批執行 ToolRegistry 工具。 |
| **WAL / Trace / 快照** | connector | `src/penna/context/session.py:702`<br>`src/penna/runtime/executor.py:784` | 事件與訊息寫入 JSONL WAL，檔案寫入前觸發 Git CheckpointManager 快照。 |
| **Plugin / MCP / 規則** | connector | `src/penna/cli/app.py:291`<br>`src/penna/tools/mcp.py:397` | 設定規則與核准外掛注入權限政策與 MCP 工具。 |

<a id="02-flowchart"></a>
## Penna 核心控制與決策流程圖 (Turn Lifecycle)

> query() / TurnRunner・上下文壓縮・串流容錯・讀寫分批與迴圈守衛

[Interactive HTML](02-flowchart.html) · [SVG](02-flowchart.svg) · [PNG](02-flowchart.png)

![Penna 核心控制與決策流程圖 (Turn Lifecycle)](02-flowchart.svg)

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **請求入口與前置壓縮** | lane | `src/penna/runtime/loop.py:511`<br>`src/penna/runtime/compaction.py:1066` | 負責修復未回應工具紀錄、執行 user_prompt_submit Hook、注入 Steering 與依門檻壓縮上下文。 |
| **模型串流與容錯切換** | lane | `src/penna/model/pool.py:1518`<br>`src/penna/model/client.py:786` | 處理 429/5xx 重試、節點熔斷切換、StreamRestart 重啟與 RepetitionDetector 重複迴圈攔截。 |
| **工具權限、快照與分批執行** | lane | `src/penna/runtime/executor.py:512`<br>`src/penna/permission/engine.py:1525` | 驗證參數、執行 before_tool Hook 與權限裁決、首次寫入前建立 Git 快照，並採讀並行／寫序列分批。 |
| **終止評估與持久化** | lane | `src/penna/runtime/loop.py:547`<br>`src/penna/context/session.py:702` | 執行多層 LoopGuard、檢查 Steering / on_stop Hook 與回合／Token 上限，最後寫入 Done。 |
| **接收請求入口** | node | `src/penna/runtime/loop.py:1225` | — |
| **修復 WAL 與前導 Hook** | node | `src/penna/runtime/loop.py:517`<br>`src/penna/runtime/loop.py:531` | Lead 代理於非空輸入執行 user_prompt_submit Hook（? / runtime-bound）並依設定召回記憶。 |
| **Prompt Hook<br>阻擋？** | node | `src/penna/runtime/loop.py:534` | — |
| **立即終止請求** | node | `src/penna/runtime/loop.py:501` | — |
| **前置注入與 3 階段壓縮** | node | `src/penna/runtime/loop.py:797`<br>`src/penna/runtime/compaction.py:724` | 含連續摘要失敗熔斷（3 次）與 Refill Thrash 防抖守衛（? / runtime-bound 策略選擇）。 |
| **壓縮觸發 Thrash 停止時<br>直接跳至 TerminalError** | node | `src/penna/runtime/loop.py:1241` | — |
| **模型串流與 Early-Launch** | node | `src/penna/runtime/loop.py:909`<br>`src/penna/runtime/executor.py:354` | 收到新 ToolCallStart 時，對先前未受阻的唯讀工具立即非同步啟動。 |
| **串流失敗／重啟<br>或重複迴圈？** | node | `src/penna/runtime/loop.py:935`<br>`src/penna/runtime/loop.py:1108` | — |
| **取消搶跑並切換／搶救** | node | `src/penna/runtime/loop.py:1086`<br>`src/penna/runtime/loop.py:547` | StreamRestart 重建 Executor；Overflow 允許重試壓縮 1 次；重複輸出最多搶救 3 次。 |
| **本輪包含<br>Tool Calls？** | node | `src/penna/runtime/loop.py:944` | — |
| **參數驗證、Hook 與權限裁決** | node | `src/penna/runtime/executor.py:512`<br>`src/penna/permission/engine.py:1525` | 遇 ask 則透過 can_use_tool 詢問使用者；auto 模式交由 fail-closed 分類器評估（? / runtime-bound）。 |
| **放行且首次<br>異動檔案？** | node | `src/penna/runtime/executor.py:784` | — |
| **Git Tree 快照** | node | `src/penna/permission/checkpoint.py:144` | 背景執行 git write-tree 並寫入 checkpoint 紀錄（含 fsync）。 |
| **讀並行／寫序列分批執行** | node | `src/penna/runtime/executor.py:632`<br>`src/penna/runtime/executor.py:642` | 已 Early-Launch 工具直接 await 結果；其餘受 max_parallel 與 timeout 保護（? / runtime-bound）。 |
| **未認領之 Early-Launch<br>於分批前統一取消回收** | node | `src/penna/runtime/executor.py:457` | — |
| **寫入工具結果至 WAL** | node | `src/penna/runtime/loop.py:1167` | — |
| **繼續下一輪<br>且未超限？** | node | `src/penna/runtime/loop.py:547`<br>`src/penna/runtime/loop.py:742` | 檢查 LoopGuard 3 層守衛、Steering、on_stop Hook、max_turns 與 Token Budget。 |
| **寫入 Done 並結束請求** | node | `src/penna/runtime/loop.py:1183`<br>`src/penna/runtime/loop.py:1265` | Lead 代理可排程記憶萃取；子代理達 max_turns 會先補跑一輪無工具 wrap-up。 |
| **Yes** | edge | `src/penna/runtime/loop.py:534` | — |
| **No（放行進入主迴圈）** | edge | `src/penna/runtime/loop.py:1226` | — |
| **main_request()** | edge | `src/penna/runtime/loop.py:895` | — |
| **Yes** | edge | `src/penna/runtime/loop.py:935` | — |
| **可重試／壓縮** | edge | `src/penna/runtime/loop.py:547` | — |
| **No（串流正常完成）** | edge | `src/penna/runtime/loop.py:944` | — |
| **Yes（執行工具批次）** | edge | `src/penna/runtime/loop.py:1140` | — |
| **No（Answered 檢查 on_stop / Steering）** | edge | `src/penna/runtime/loop.py:501` | — |
| **Yes** | edge | `src/penna/runtime/executor.py:784` | — |
| **NextTurn（進入下一輪）** | edge | `src/penna/runtime/loop.py:1225` | — |
| **Stop(Terminal)** | edge | `src/penna/runtime/loop.py:1259` | — |

<a id="03-sequence"></a>
## Penna 跨模組執行時序圖 (Streaming Multi-Tool Turn)

> 從 CLI 觸發到串流 Early-Launch、權限審核、Git 快照與 JSONL WAL 寫回

[Interactive HTML](03-sequence.html) · [SVG](03-sequence.svg) · [PNG](03-sequence.png)

![Penna 跨模組執行時序圖 (Streaming Multi-Tool Turn)](03-sequence.svg)

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **CLI / App** | participant | `src/penna/cli/app.py:726` | — |
| **TurnRunner** | participant | `src/penna/runtime/loop.py:475` | — |
| **Session & Compaction** | participant | `src/penna/context/session.py:1`<br>`src/penna/runtime/compaction.py:1066` | — |
| **ModelPool & Client** | participant | `src/penna/model/pool.py:1508`<br>`src/penna/model/client.py:786` | — |
| **Executor & Perm/Hooks** | participant | `src/penna/runtime/executor.py:308`<br>`src/penna/permission/engine.py:1525` | — |
| **Checkpoint & WAL** | participant | `src/penna/permission/checkpoint.py:144`<br>`src/penna/context/session.py:702` | — |
| **#1 query(prompt, agent, can_use_tool)** | step (sync) | `src/penna/cli/app.py:736` | — |
| **#2 repair() + user_prompt_submit + append(user_msg)** | step (sync) | `src/penna/runtime/loop.py:517`<br>`src/penna/runtime/loop.py:531` | Hook 與 LLM 記憶召回屬 ? / runtime-bound。 |
| **#3 _commit({kind: 'message'})** | step (async) | `src/penna/context/session.py:702` | — |
| **#4 prepare_turn() → compact_context()** | step (sync) | `src/penna/runtime/loop.py:797`<br>`src/penna/runtime/compaction.py:1066` | — |
| **#5 _commit({kind: 'compact'}) + _bg_fsync_worker** | step (async) | `src/penna/context/session.py:678` | — |
| **#6 stream_with_fallback(messages, schemas)** | step (infer) | `src/penna/runtime/loop.py:909`<br>`src/penna/model/pool.py:1508` | 實際 Provider 子類別（OpenAI/Anthropic/Gemini/Codex）為 ? / runtime-bound。 |
| **#7 SSE TextDelta / ToolCallStart / ArgsDelta** | step (return) | `src/penna/model/client.py:939` | — |
| **#8 maybe_launch(k)** | step (dispatch) | `src/penna/runtime/loop.py:1071`<br>`src/penna/runtime/executor.py:354` | — |
| **#9 轉發 Typed Event 至 Renderer.handle()** | step (return) | `src/penna/cli/app.py:739` | — |
| **#10 ev.StreamRestart** | step (artifact) | `src/penna/model/pool.py:1620` | — |
| **#11 cancel() 並重建 StreamingToolExecutor** | step (artifact) | `src/penna/runtime/loop.py:935`<br>`src/penna/runtime/loop.py:1086` | — |
| **#12 append(assistant_msg) → 寫入 WAL** | step (sync) | `src/penna/runtime/loop.py:953` | — |
| **#13 finish(calls) → before_tool + decide_async()** | step (dispatch) | `src/penna/runtime/loop.py:1140`<br>`src/penna/runtime/executor.py:512` | Hook 與 auto 模式分類器呼叫屬 ? / runtime-bound。 |
| **#14 PermissionRequest → can_use_tool(req)** | step (sync) | `src/penna/runtime/executor.py:694`<br>`src/penna/cli/app.py:625` | — |
| **#15 PermissionResult (allow / deny)** | step (return) | `src/penna/runtime/executor.py:698` | — |
| **#16 CheckpointManager.snapshot()** | step (dispatch) | `src/penna/runtime/executor.py:784`<br>`src/penna/permission/checkpoint.py:144` | — |
| **#17 bounded_gather 執行完畢 → ToolResult** | step (return) | `src/penna/runtime/executor.py:632`<br>`src/penna/runtime/executor.py:642` | 具體 tool.run() 實作（含 MCP / Browser）為 ? / runtime-bound。 |
| **#18 append(tool_msg) + evaluate_termination()** | step (sync) | `src/penna/runtime/loop.py:1167`<br>`src/penna/runtime/loop.py:547` | — |
| **#19 finalize(Terminal) → record(ev.Done)** | step (async) | `src/penna/runtime/loop.py:1183` | — |
| **#20 yield ev.Done → renderer.end_request()** | step (return) | `src/penna/runtime/loop.py:1265`<br>`src/penna/cli/app.py:745` | — |
