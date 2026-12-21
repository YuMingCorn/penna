# Diagram Suite Guide

- **Interactive Suite Viewer**: [index.html](index.html)

## Diagrams

| Diagram | Type | Interactive Viewer | SVG | PNG |
| --- | --- | --- | --- | --- |
| [Penna v0.8.0 — 系統架構總覽（11 子套件全景）](#01-overview) | `architecture` | [01-overview.html](01-overview.html) | [01-overview.svg](01-overview.svg) | [01-overview.png](01-overview.png) |
| [Penna CLI — 啟動管線・全螢幕 TUI・面板・指令與協定（C4 L3）](#02-cli-tui-protocols) | `architecture` | [02-cli-tui-protocols.html](02-cli-tui-protocols.html) | [02-cli-tui-protocols.svg](02-cli-tui-protocols.svg) | [02-cli-tui-protocols.png](02-cli-tui-protocols.png) |
| [Penna Runtime — 核心執行引擎與子代理調度（C4 L3）](#03-runtime-and-subagents) | `architecture` | [03-runtime-and-subagents.html](03-runtime-and-subagents.html) | [03-runtime-and-subagents.svg](03-runtime-and-subagents.svg) | [03-runtime-and-subagents.png](03-runtime-and-subagents.png) |
| [Penna Context — Session WAL・壓縮側車・記憶與外掛生態（C4 L3）](#04-context-memory-plugins) | `architecture` | [04-context-memory-plugins.html](04-context-memory-plugins.html) | [04-context-memory-plugins.svg](04-context-memory-plugins.svg) | [04-context-memory-plugins.png](04-context-memory-plugins.png) |
| [Penna Model & Trace — 多模型路由容錯・原生 Provider 與無損軌跡（C4 L3）](#05-model-and-trace) | `architecture` | [05-model-and-trace.html](05-model-and-trace.html) | [05-model-and-trace.svg](05-model-and-trace.svg) | [05-model-and-trace.png](05-model-and-trace.png) |
| [Penna 安全與執行能力 — 權限・工具箱・MCP・沙箱與任務工作樹（C4 L3）](#06-permission-tools-sandbox-task) | `architecture` | [06-permission-tools-sandbox-task.html](06-permission-tools-sandbox-task.html) | [06-permission-tools-sandbox-task.svg](06-permission-tools-sandbox-task.svg) | [06-permission-tools-sandbox-task.png](06-permission-tools-sandbox-task.png) |
| [Penna — 單輪執行與串流工具生命週期（Turn Lifecycle）](#07-turn-lifecycle) | `sequence` | [07-turn-lifecycle.html](07-turn-lifecycle.html) | [07-turn-lifecycle.svg](07-turn-lifecycle.svg) | [07-turn-lifecycle.png](07-turn-lifecycle.png) |

<a id="01-overview"></a>
## Penna v0.8.0 — 系統架構總覽（11 子套件全景）

> Local-First 終端機 AI Coding Agent・189 檔・80,316 行・無環分層 DAG・點擊卡片可下鑽各業務詳圖

[Interactive HTML](01-overview.html) · [SVG](01-overview.svg) · [PNG](01-overview.png)

![Penna v0.8.0 — 系統架構總覽（11 子套件全景）](01-overview.svg)

### Dependency Summary

| Element | Fan-in | Fan-out | Cycle |
| --- | ---: | ---: | --- |
| **TurnRunner・LoopGuard<br>與 13 事件 Hooks** | 1 | 2 | — |
| **Execution Trace v2・觀測與 SFT/ATIF 匯出** | 1 | 1 | — |
| **StreamingTool<br>Executor & Breaker** | 0 | 2 | — |
| **Subagent Runner<br>Policy・Slots** | 0 | 2 | — |
| **Session WAL・凍結前綴與分層設定** | 1 | 0 | — |
| **結構化輸出・重複偵測與 Auto 分類器** | 1 | 0 | — |
| **ModelPool・角色路由・熔斷與槽位控制** | 1 | 0 | — |
| **PermissionEngine &<br>Git Checkpoints** | 1 | 0 | — |
| **Agent & Services<br>Named AgentDefs** | 1 | 0 | — |
| **OS 沙箱・網域代理<br>與 Task Worktrees** | 1 | 0 | — |
| **ToolRegistry &<br>內建工具箱** | 1 | 0 | — |
| **Fullscreen TUI・延遲啟動與 -p 管線** | 0 | 1 | — |
| **ACP Server・Trace CLI・Python SDK** | 0 | 1 | — |

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **入口介面與協定層（cli/ 62 檔・SDK）** | zone | `src/penna/__init__.py:5`<br>`src/penna/cli/__init__.py:13` | 頂層編排層，唯一允許匯入全部 10 個下層子套件。 |
| **上下文、記憶與擴充（context/ 23 檔）** | zone | `src/penna/context/session.py:457`<br>`src/penna/context/project.py:592` | 僅允許依賴 config、model、trace、utils；嚴禁依賴 runtime、tools、permission。 |
| **核心引擎（runtime/）** | zone | `src/penna/runtime/core/loop.py:509`<br>`src/penna/runtime/agent/agent.py:215` | 系統確定性控制平面中樞；嚴禁反向依賴 cli/。 |
| **模型路由與推論層（model/ 17 檔）** | zone | `src/penna/model/pool.py:640`<br>`src/penna/model/client.py:587` | 僅依賴 config 與 utils；唯一承擔 LLM HTTP/SSE 推論連線。 |
| **權限・工具・沙箱・任務** | zone | `src/penna/permission/engine.py:1124`<br>`src/penna/tools/base.py:244` | 包含 6 模式權限、Git 快照、23 檔內建與 MCP 工具、跨平台 OS 沙箱與 Task Worktree。 |
| **觀測與基礎設施** | zone | `src/penna/trace/recorder.py:229`<br>`src/penna/config/primitives.py:177` | config 零內部依賴；utils 僅依賴 config；trace 僅依賴 config、model、utils。 |
| **Fullscreen TUI・延遲啟動與 -p 管線** | card (自建) | `src/penna/cli/launch.py:214`<br>`src/penna/cli/screen/fullscreen.py:155` | ? / runtime-bound：app.py::_LAZY_IMPORTS 與 launch.py 背景預載。 |
| **斜線指令與互動模態面板** | card (自建) | `src/penna/cli/commands/__init__.py:72`<br>`src/penna/cli/panels/panel.py:181` | ? / runtime-bound：斜線指令與面板回呼於執行期動態分派。 |
| **ACP Server・Trace CLI・Python SDK** | card (自建) | `src/penna/cli/acp.py:562`<br>`src/penna/cli/trace_cli.py:330`<br>`src/penna/__init__.py:5` | 提供非互動與外部協定整合入口。 |
| **Session WAL・凍結前綴與分層設定** | card (自建) | `src/penna/context/session.py:457`<br>`src/penna/context/prompt.py:176` | 確保跨行程安全寫入與高命中率 Prompt Cache。 |
| **壓縮演算法・側車預計算與 /recap** | card (自建) | `src/penna/context/compact.py:225`<br>`src/penna/context/precompute.py:80` | 背景 Sidecar 預先產生摘要，壓縮時可即時切換。 |
| **作用域記憶・Skills 與聲明式 Plugin Packs** | card (自建) | `src/penna/context/memory/store.py:276`<br>`src/penna/context/plugins/discovery.py:248` | ? / runtime-bound：動態掃描磁碟技能與外掛套件。 |
| **Agent & Services<br>Named AgentDefs** | card (自建) | `src/penna/runtime/agent/agent.py:91`<br>`src/penna/runtime/agent/wiring.py:19` | 裝配主代理與子代理繼承邊界。 |
| **TurnRunner・LoopGuard<br>與 13 事件 Hooks** | card (自建) | `src/penna/runtime/core/loop.py:509`<br>`src/penna/runtime/core/loop_guard.py:365` | 點擊箭頭可檢視單輪互動時序圖（Tab 07）。 |
| **StreamingTool<br>Executor & Breaker** | card (自建) | `src/penna/runtime/core/executor.py:314` | 串流中即可安全啟動唯讀工具並防連續失敗風暴。 |
| **Subagent Runner<br>Policy・Slots** | card (自建) | `src/penna/runtime/subagent/runner.py:1143`<br>`src/penna/runtime/subagent/policy.py:247` | 控制前景／背景子代理併發槽位與收斂交接。 |
| **ModelPool・角色路由・熔斷與槽位控制** | card (自建) | `src/penna/model/pool.py:640`<br>`src/penna/model/endpoint.py:170` | ? / runtime-bound：依即時健康度與 /slots 探測動態派工。 |
| **OpenAI 本地端點與雲端原生 Provider** | card (外部服務) | `src/penna/model/providers/__init__.py:42`<br>`src/penna/model/client.py:587` | ? / runtime-bound：make_model() 動態選用對應協定客戶端。 |
| **結構化輸出・重複偵測與 Auto 分類器** | card (自建) | `src/penna/model/structured.py:51`<br>`src/penna/model/classifier.py:157` | 確保模型輸出受結構與安全邊界約束。 |
| **PermissionEngine &<br>Git Checkpoints** | card (自建) | `src/penna/permission/engine.py:1124`<br>`src/penna/permission/checkpoint.py:94` | 寫入前先建立 Git 樹快照，支援 /rewind 安全還原。 |
| **ToolRegistry &<br>內建工具箱** | card (自建) | `src/penna/tools/base.py:244`<br>`src/penna/tools/__init__.py:17` | ? / runtime-bound：延遲工具透過 ToolSearch 動態激活。 |
| **現代 MCP 客戶端<br>OAuth / Elicitation** | card (自建) | `src/penna/tools/mcp/client.py:655`<br>`src/penna/tools/mcp/oauth.py:310` | ? / runtime-bound：連線後動態合成 deferred MCP 工具。 |
| **OS 沙箱・網域代理<br>與 Task Worktrees** | card (自建) | `src/penna/sandbox/sandbox.py:407`<br>`src/penna/task/worktree.py:38` | 跨平台行程隔離、網域白名單代理與每任務 Git 工作樹。 |
| **Execution Trace v2・觀測與 SFT/ATIF 匯出** | card (自建) | `src/penna/trace/recorder.py:229`<br>`src/penna/trace/export.py:627` | 離線可對軌跡執行零 LLM 成本重播與 A/B 差異分析。 |
| **Config 葉節點 & Utils 基礎設施** | card (自建) | `src/penna/config/primitives.py:177`<br>`src/penna/utils/events.py:22` | 全系統單向依賴基座，所有環境變數與原子檔案 I/O 皆收斂於此。 |
| **build() / Agent.create** | connector | `src/penna/cli/app.py:276` | CLI 組合根建立 Agent 並啟動非同步事件流。 |
| **query() 事件流** | connector | `src/penna/cli/acp.py:562` | ACP 與 SDK 直接消費 Typed Event 串流。 |
| **WAL / 記憶** | connector | `src/penna/runtime/core/loop.py:547` | 修復 Session、組裝凍結前綴並觸發壓縮與記憶萃取。 |
| **SSE 串流** | connector | `src/penna/runtime/core/loop.py:1076` | 透過 ModelPool 執行主推論與輔助審判。 |
| **權限裁決 / Checkpoint** | connector | `src/penna/runtime/core/executor.py:580` | 工具執行前經過 6 模式權限判定與寫入前 Git 快照。 |
| **ov_rt_exec -> ov_tools** | connector | `src/penna/runtime/core/executor.py:637` | 派發唯讀與寫入內建工具及 MCP 工具。 |
| **Worktree / Task** | connector | `src/penna/runtime/subagent/runner.py:808` | 子代理綁定 TaskStore 任務與獨立 Git Worktree。 |
| **Trace** | connector | `src/penna/trace/recorder.py:709` | 無損寫入推論請求、工具結果與 5 支柱觀測日誌。 |
| **ov_trace -> ov_model_guard** | connector | `src/penna/trace/recorder.py:100` | trace/ 匯入 model.client 與 model.structured 以包裝串流與記錄輔助審判（單向 trace -> model）。 |

<a id="02-cli-tui-protocols"></a>
## Penna CLI — 啟動管線・全螢幕 TUI・面板・指令與協定（C4 L3）

> src/penna/cli/（62 檔・28,683 行）・延遲載入啟動・非阻塞 prompt_toolkit TUI・Rich 渲染・ACP 與 Trace CLI

[Interactive HTML](02-cli-tui-protocols.html) · [SVG](02-cli-tui-protocols.svg) · [PNG](02-cli-tui-protocols.png)

![Penna CLI — 啟動管線・全螢幕 TUI・面板・指令與協定（C4 L3）](02-cli-tui-protocols.svg)

### Dependency Summary

| Element | Fan-in | Fan-out | Cycle |
| --- | ---: | ---: | --- |
| **cli/launch.py（早期幀與背景預載）** | 1 | 2 | — |
| **cli/app.py（組合根 & -p 管線）** | 1 | 1 | — |
| **cli/render/（8 檔 Rich / JSON 渲染）** | 1 | 1 | — |
| **cli/trust_gate.py** | 1 | 1 | — |
| **interactive.py & input_layer.py** | 0 | 2 | — |
| **cli/acp.py（ACP JSON-RPC 2.0 Stdio 伺服器）** | 1 | 0 | — |
| **cli/panels/（9 檔互動模態與底欄面板）** | 1 | 0 | — |
| **cli/screen/（6 檔全螢幕應用）** | 1 | 0 | — |
| **cli/trace_cli.py（離線 Trace CLI）** | 1 | 0 | — |
| **cli/__init__.py・args・bootstrap** | 0 | 1 | — |

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **啟動分流・信任閘門與組合根（cli/ 入口）** | zone | `src/penna/cli/__init__.py:13`<br>`src/penna/cli/launch.py:214`<br>`src/penna/cli/app.py:276` | cli/__init__ 先處理 --version / acp / trace / --help，互動模式由 launch.py 先畫早期幀再背景裝配 app.py。 |
| **全螢幕 TUI 與輸入層** | zone | `src/penna/cli/screen/fullscreen.py:155`<br>`src/penna/cli/interactive.py:91` | 管理全螢幕排版、Transcript 環形緩衝、Kitty/VT 按鍵、Steering 排隊與優雅關閉。 |
| **渲染・面板與斜線指令** | zone | `src/penna/cli/render/renderer.py:94`<br>`src/penna/cli/commands/__init__.py:72` | render/ 嚴禁反向匯入 app/screen/panels；commands/ 透過 _EXPORT_MAP 延遲載入。 |
| **無頭協定・離線分析與終端工具組** | zone | `src/penna/cli/acp.py:562`<br>`src/penna/cli/trace_cli.py:330` | 涵蓋外部編輯器整合、離線軌跡診斷工具與終端能力封裝。 |
| **cli/__init__.py・args・bootstrap** | card (自建) | `src/penna/cli/__init__.py:13`<br>`src/penna/cli/args.py:1`<br>`src/penna/cli/bootstrap.py:1` | 避免短指令載入 prompt_toolkit、rich 或 runtime。 |
| **cli/launch.py（早期幀與背景預載）** | card (自建) | `src/penna/cli/launch.py:214`<br>`src/penna/cli/launch.py:329` | ? / runtime-bound：_BACKGROUND_PRELOAD_MODULES 透過 importlib 背景預載。 |
| **cli/trust_gate.py** | card (自建) | `src/penna/cli/trust_gate.py:1` | 受限制工作區自動隔離專案層設定與外部指令。 |
| **cli/app.py（組合根 & -p 管線）** | card (自建) | `src/penna/cli/app.py:42`<br>`src/penna/cli/app.py:276` | ? / runtime-bound：透過 __getattr__ 延遲解析 45 項符號並注入權限回呼。 |
| **cli/screen/（6 檔全螢幕應用）** | card (自建) | `src/penna/cli/screen/fullscreen.py:155`<br>`src/penna/cli/screen/transcript.py:1` | 使用 prompt_toolkit 管理全螢幕佈局與非同步重繪泵。 |
| **interactive.py & input_layer.py** | card (自建) | `src/penna/cli/interactive.py:91`<br>`src/penna/cli/input_layer.py:1` | 協調 REPL 回合循環、背景活動投影與多輪佇列輸入。 |
| **keymap・completion・steering** | card (自建) | `src/penna/cli/keymap.py:1`<br>`src/penna/cli/completion.py:1`<br>`src/penna/cli/steering.py:1` | 提供類原生編輯器體驗與安全命令歷史。 |
| **lifecycle・shell_escape・idle_wake** | card (自建) | `src/penna/cli/lifecycle.py:1`<br>`src/penna/cli/shell_escape.py:1` | 確保 Ctrl+C 兩段式中斷與非守護執行緒收尾不卡死。 |
| **cli/render/（8 檔 Rich / JSON 渲染）** | card (自建) | `src/penna/cli/render/renderer.py:94`<br>`src/penna/cli/render/cards.py:1` | 受 guard.py 邊界隔離，嚴禁反向依賴 app/screen/panels。 |
| **views・tui_state・theme・pager** | card (自建) | `src/penna/cli/views.py:1`<br>`src/penna/cli/tui_state.py:1`<br>`src/penna/cli/theme.py:1` | 將狀態計算與終端渲染分離。 |
| **cli/panels/（9 檔互動模態與底欄面板）** | card (自建) | `src/penna/cli/panels/panel.py:181`<br>`src/penna/cli/panels/model.py:1`<br>`src/penna/cli/panels/activity.py:1` | ? / runtime-bound：透過 ModelsCallbacks 注入儲存與探測回呼。 |
| **cli/commands/（9 檔斜線指令）** | card (自建) | `src/penna/cli/commands/__init__.py:72`<br>`src/penna/cli/commands/registry.py:34` | ? / runtime-bound：首次呼叫 dispatch() 時載入全部子指令模組。 |
| **cli/acp.py（ACP JSON-RPC 2.0 Stdio 伺服器）** | card (自建) | `src/penna/cli/acp.py:562` | 對應 ADR 0024，提供標準 Agent Client Protocol 互通介面。 |
| **cli/trace_cli.py（離線 Trace CLI）** | card (自建) | `src/penna/cli/trace_cli.py:330` | 結合 trace/diagnostics.py、trace/export.py 與 runtime/core/replay.py。 |
| **終端能力與 UI 輔助元件** | card (自建) | `src/penna/cli/term.py:1`<br>`src/penna/cli/clipboard.py:1`<br>`src/penna/cli/editor.py:1` | 處理跨平台終端寬度、同步輸出緩衝與無外掛剪貼簿複製。 |
| **cli/ 外部與下層依賴邊界總結（禁止任何下層套件反向匯入 cli/）** | card (自建) | `CODEBASE_MAP.md:20` | 除 __main__.py 外無任何模組匯入 penna.cli。 |
| **c_init -> c_launch** | connector | `src/penna/cli/__init__.py:50` | 互動啟動進入 launch.main。 |
| **c_launch -> c_trust** | connector | `src/penna/cli/launch.py:242` | 未信任目錄觸發互動信任閘門。 |
| **c_trust -> c_app** | connector | `src/penna/cli/launch.py:300` | 通過信任檢核後進入組合根 build()。 |
| **Frame 1** | connector | `src/penna/cli/launch.py:345` | 先開全螢幕畫面，背景再載入 app 與 Agent。 |
| **Event 串流** | connector | `src/penna/cli/interactive.py:91` | 將 Runtime 事件流交由 Renderer 或 JsonOutput 輸出。 |
| **c_inter -> c_panels** | connector | `src/penna/cli/commands/registry.py:417` | 斜線指令與快捷鍵開啟對應模態面板。 |
| **c_inter -> c_acp** | connector | `src/penna/cli/acp.py:18` | ACP 共用 app.build() 與 trust_gate。 |
| **c_render -> c_trace_cli** | connector | `src/penna/cli/trace_cli.py:11` | Trace CLI 使用 Rich 表格與面板輸出診斷報告。 |

<a id="03-runtime-and-subagents"></a>
## Penna Runtime — 核心執行引擎與子代理調度（C4 L3）

> src/penna/runtime/（22 檔・11,144 行）・確定性控制平面・串流工具管線・三層防迴圈與子代理隔離

[Interactive HTML](03-runtime-and-subagents.html) · [SVG](03-runtime-and-subagents.svg) · [PNG](03-runtime-and-subagents.png)

![Penna Runtime — 核心執行引擎與子代理調度（C4 L3）](03-runtime-and-subagents.svg)

### Dependency Summary

| Element | Fan-in | Fan-out | Cycle |
| --- | ---: | ---: | --- |
| **TurnRunner & query() SDK** | 2 | 1 | — |
| **agent_tool & Subagent Runner** | 1 | 1 | — |
| **context/（WAL・壓縮・記憶・外掛）** | 1 | 0 | — |
| **sandbox・task・trace・base** | 1 | 0 | — |
| **model/（ModelPool & 輔助審判）** | 1 | 0 | — |
| **permission/ & tools/（裁決與執行）** | 1 | 0 | — |
| **Agent & RuntimeServices** | 0 | 1 | — |
| **三階段壓縮（Compaction）** | 0 | 1 | — |
| **StreamingToolExecutor** | 0 | 1 | — |
| **AgentRegistry & SubagentTimeline** | 0 | 1 | — |
| **能力裝配器（agent/wiring.py）** | 0 | 1 | — |

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **Agent 裝配（agent/）** | zone | `src/penna/runtime/agent/agent.py:91`<br>`src/penna/runtime/agent/config.py:83` | 管理共享 RuntimeServices、AgentScope 衍生與 Named AgentDefs。 |
| **核心控制平面（core/）** | zone | `src/penna/runtime/core/loop.py:509`<br>`src/penna/runtime/core/executor.py:314` | 確定性控制平面：權限、壓縮、防迴圈、鉤子與工具執行皆受 Python 狀態機強制約束。 |
| **子代理調度（subagent/）** | zone | `src/penna/runtime/subagent/runner.py:1143`<br>`src/penna/runtime/subagent/registry.py:86` | 子代理透過 agent_tool 派發並遞迴呼叫 query()，共享唯讀服務與獨立預算。 |
| **下游領域邊界** | zone | `scripts/guard.py:52`<br>`tests/test_architecture_layers.py:101` | runtime/ 可呼叫下層 9 個子套件，但絕不反向依賴 cli/。 |
| **Agent & RuntimeServices** | card (自建) | `src/penna/runtime/agent/agent.py:91`<br>`src/penna/runtime/agent/agent.py:215` | 主代理與子代理共用 RuntimeServices 容器以協調共享資源。 |
| **RunConfig・AgentScope & BG Queue** | card (自建) | `src/penna/runtime/agent/config.py:83`<br>`src/penna/runtime/agent/config.py:424` | ? / runtime-bound：ask_user 與背景權限回呼於執行期注入。 |
| **Named AgentDefs & 外掛合併** | card (自建) | `src/penna/runtime/agent/defs.py:137`<br>`src/penna/runtime/agent/defs.py:329` | ? / runtime-bound：動態掃描專案與已核准外掛的 Agent Markdown 定義。 |
| **能力裝配器（agent/wiring.py）** | card (自建) | `src/penna/runtime/agent/wiring.py:19` | 按設定將可選工具與子代理能力掛載至 Agent。 |
| **TurnRunner & query() SDK** | card (自建) | `src/penna/runtime/core/loop.py:509`<br>`src/penna/runtime/core/loop.py:1271` | 系統執行心臟，所有 UI 與協定皆消費 query() 事件流。 |
| **StreamingToolExecutor** | card (自建) | `src/penna/runtime/core/executor.py:44`<br>`src/penna/runtime/core/executor.py:314` | 經 TLA+ 形式化驗證工具生命週期與配對不變數。 |
| **三層可剝離防迴圈（LoopGuard）** | card (自建) | `src/penna/runtime/core/loop_guard.py:365` | 防止模型陷入無意義重複呼叫或拒絕死循環。 |
| **三階段壓縮（Compaction）** | card (自建) | `src/penna/runtime/core/compaction.py:699`<br>`src/penna/runtime/core/compaction.py:1193` | 壓縮後自動再水合近期修改檔並保留 Context Pointers。 |
| **13 事件鉤子與編後檢查** | card (自建) | `src/penna/runtime/core/hooks.py:377`<br>`src/penna/runtime/core/checks.py:86` | ? / runtime-bound：鉤子清單於執行期自設定與外掛載入。 |
| **離線重播・額度帳本與用量追蹤** | card (自建) | `src/penna/runtime/core/replay.py:416`<br>`src/penna/runtime/limits.py:19`<br>`src/penna/runtime/usage.py:25` | 確保預算硬上限與回歸驗證可重現。 |
| **agent_tool & Subagent Runner** | card (自建) | `src/penna/runtime/subagent/runner.py:1143` | 超輪次強制執行無工具 wrap-up 並回收資源。 |
| **權限收斂・槽位與 Partial Handoff** | card (自建) | `src/penna/runtime/subagent/policy.py:247`<br>`src/penna/runtime/subagent/slots.py:75` | 無 Worktree 時預設透過共享寫入鎖序列化子代理寫檔。 |
| **AgentRegistry & SubagentTimeline** | card (自建) | `src/penna/runtime/subagent/registry.py:86`<br>`src/penna/runtime/subagent/transcript.py:168` | 驅動 TUI 底部面板與 Alt+J ActivityPanel。 |
| **context/（WAL・壓縮・記憶・外掛）** | card (自建) | `src/penna/context/session.py:457` | 點箭頭檢視 Tab 04。 |
| **model/（ModelPool & 輔助審判）** | card (自建) | `src/penna/model/pool.py:1730` | 點箭頭檢視 Tab 05。 |
| **permission/ & tools/（裁決與執行）** | card (自建) | `src/penna/permission/engine.py:1124` | 點箭頭檢視 Tab 06。 |
| **sandbox・task・trace・base** | card (自建) | `src/penna/sandbox/sandbox.py:407`<br>`src/penna/trace/recorder.py:229` | 基礎設施與觀測邊界。 |
| **r_agent -> r_loop** | connector | `src/penna/runtime/agent/agent.py:215` | Agent 封裝服務與工作區供 TurnRunner 驅動。 |
| **r_wire -> r_sub_run** | connector | `src/penna/runtime/agent/wiring.py:44` | attach_subagents 將 agent_tool 掛載進主代理工具箱。 |
| **遞迴 query()** | connector | `src/penna/runtime/subagent/runner.py:1143` | 子代理派生獨立 AgentScope 後重用同一套 TurnRunner。 |
| **r_comp -> d_ctx** | connector | `src/penna/runtime/core/compaction.py:1193` | 讀寫 Session WAL、Sidecar 與記憶萃取。 |
| **r_loop -> d_model** | connector | `src/penna/runtime/core/loop.py:1076` | 主串流與 LoopGuard / Compaction 輔助推論。 |
| **r_exec -> d_perm_tools** | connector | `src/penna/runtime/core/executor.py:580` | 工具權限判定、寫入快照與實際工具執行。 |
| **r_sub_reg -> d_infra** | connector | `src/penna/runtime/subagent/runner.py:808` | 建立任務工作樹、執行沙箱鉤子與寫入 Trace。 |

<a id="04-context-memory-plugins"></a>
## Penna Context — Session WAL・壓縮側車・記憶與外掛生態（C4 L3）

> src/penna/context/（23 檔・14,067 行）・崩潰可修復日誌・KV-Cache 凍結前綴・作用域記憶與聲明式外掛

[Interactive HTML](04-context-memory-plugins.html) · [SVG](04-context-memory-plugins.svg) · [PNG](04-context-memory-plugins.png)

![Penna Context — Session WAL・壓縮側車・記憶與外掛生態（C4 L3）](04-context-memory-plugins.svg)

### Dependency Summary

| Element | Fan-in | Fan-out | Cycle |
| --- | ---: | ---: | --- |
| **compact.py（壓縮演算法核心）** | 1 | 1 | — |
| **memory/extract.py（背景萃取整合）** | 1 | 1 | — |
| **plugins/discovery・loader・models** | 1 | 1 | — |
| **project.py & frontmatter.py** | 1 | 1 | — |
| **session.py（Append-Only WAL）** | 0 | 2 | — |
| **memory/store.py（安全記憶倉）** | 1 | 0 | — |
| **prompt.py（凍結前綴組裝）** | 1 | 0 | — |
| **settings.py（三層設定讀寫）** | 1 | 0 | — |
| **precompute.py（背景側車預計算）** | 1 | 0 | — |
| **config.py & user_file.py** | 0 | 1 | — |
| **plugins/install & marketplace** | 0 | 1 | — |

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **分層設定・專案指令與前綴（config / settings / project / prompt）** | zone | `src/penna/context/config.py:567`<br>`src/penna/context/settings.py:613`<br>`src/penna/context/prompt.py:176` | 管理 dotenv、三層 settings.json、baseline 同步、@import 展開與靜態系統提示詞。 |
| **對話持久化・壓縮與側車** | zone | `src/penna/context/session.py:457`<br>`src/penna/context/compact.py:225`<br>`src/penna/context/precompute.py:80` | Append-only JSONL WAL 與背景 Sidecar 預先摘要，支援長對話無痛壓縮與 /recap。 |
| **作用域持久化記憶（context/memory/ 3 檔・ADR 0007）** | zone | `src/penna/context/memory/store.py:276`<br>`src/penna/context/memory/extract.py:624` | 路徑穿越防護、秘密與注入消毒、零工具背景萃取與定期整合。 |
| **聲明式外掛套件與技能生態（context/plugins/ 6 檔 & skills/ 3 檔）** | zone | `src/penna/context/plugins/discovery.py:248`<br>`src/penna/context/skills/install.py:232` | ? / runtime-bound：動態掃描本地與市集外掛，hooks/MCP 必須經 exec-approved 才啟用。 |
| **config.py & user_file.py** | card (自建) | `src/penna/context/config.py:567`<br>`src/penna/context/user_file.py:276` | ADR 0002：區分使用者明示覆寫與系統產生預設槽位。 |
| **settings.py（三層設定讀寫）** | card (自建) | `src/penna/context/settings.py:79`<br>`src/penna/context/settings.py:613` | 單一分層設定讀寫引擎，支援本地模型與路由即時更新。 |
| **project.py & frontmatter.py** | card (自建) | `src/penna/context/project.py:592`<br>`src/penna/context/frontmatter.py:151` | ? / runtime-bound：動態掃描磁碟指令檔與技能目錄。 |
| **prompt.py（凍結前綴組裝）** | card (自建) | `src/penna/context/prompt.py:167`<br>`src/penna/context/prompt.py:176` | 最大化 vLLM / SGLang / Anthropic Prompt Cache 命中率。 |
| **session.py（Append-Only WAL）** | card (自建) | `src/penna/context/session.py:143`<br>`src/penna/context/session.py:457` | 經真實 SIGKILL 崩潰復原測試驗證資料不遺失。 |
| **compact.py（壓縮演算法核心）** | card (自建) | `src/penna/context/compact.py:41`<br>`src/penna/context/compact.py:524` | 2,321 行純演算法層，供 runtime/core/compaction.py 編排。 |
| **precompute.py（背景側車預計算）** | card (自建) | `src/penna/context/precompute.py:46`<br>`src/penna/context/precompute.py:80` | 避免使用者在對話滿載時長時間等待同步摘要。 |
| **recap.py（唯讀對話回顧）** | card (自建) | `src/penna/context/recap.py:201`<br>`src/penna/context/recap.py:277` | 服務 /recap 斜線指令快速恢復工作脈絡。 |
| **memory/store.py（安全記憶倉）** | card (自建) | `src/penna/context/memory/store.py:253`<br>`src/penna/context/memory/store.py:276` | tools/files/edit.py 寫入記憶檔亦受其衝突雜湊保護。 |
| **memory/extract.py（背景萃取整合）** | card (自建) | `src/penna/context/memory/extract.py:346`<br>`src/penna/context/memory/extract.py:624` | ? / runtime-bound：動態選用輔助模型進行 turn_batch 萃取。 |
| **context/ 依賴邊界與外部介面摘要** | card (自建) | `CODEBASE_MAP.md:14` | 由 scripts/guard.py 正向白名單持續守門。 |
| **plugins/discovery・loader・models** | card (自建) | `src/penna/context/plugins/discovery.py:248`<br>`src/penna/context/plugins/loader.py:834` | ? / runtime-bound：未獲 exec-approved 之外掛不可執行 hooks/MCP。 |
| **plugins/install & marketplace** | card (自建) | `src/penna/context/plugins/install.py:74`<br>`src/penna/context/plugins/marketplace.py:295` | 非同步 Git 複製避免阻塞 TUI 事件迴圈。 |
| **skills/install.py & skills/usage.py（技能安裝與遙測）** | card (自建) | `src/penna/context/skills/install.py:232`<br>`src/penna/context/skills/usage.py:21` | 支援從本機路徑與專案技能庫安全部署。 |
| **cx_config -> cx_settings** | connector | `src/penna/context/config.py:567` | 合併環境變數與分層設定產生最終 Config。 |
| **cx_project -> cx_prompt** | connector | `src/penna/context/prompt.py:176` | 將專案指令與技能目錄併入系統提示前綴。 |
| **cx_session -> cx_compact** | connector | `src/penna/context/compact.py:524` | 估算對話訊息 Token 並決定壓縮切點。 |
| **cx_compact -> cx_sidecar** | connector | `src/penna/context/precompute.py:178` | 背景 Sidecar 依據壓縮提示預先摘要歷史分片。 |
| **turn_batch** | connector | `src/penna/context/memory/extract.py:624` | 回合結束後背景萃取長期記憶。 |
| **cx_mem_ext -> cx_mem_store** | connector | `src/penna/context/memory/extract.py:931` | 經脫敏與雜湊檢查後原子寫入 FileMemoryStore。 |
| **外掛技能** | connector | `src/penna/context/project.py:592` | 將已啟用外掛的技能與設定匯入 ProjectContext。 |
| **cx_plug_inst -> cx_plug_disc** | connector | `src/penna/context/plugins/install.py:74` | 安裝或更新外掛後即供探索載入。 |

<a id="05-model-and-trace"></a>
## Penna Model & Trace — 多模型路由容錯・原生 Provider 與無損軌跡（C4 L3）

> src/penna/model/（17 檔・6,868 行）與 src/penna/trace/（6 檔・3,307 行）・僅依賴 config / utils 與 httpx

[Interactive HTML](05-model-and-trace.html) · [SVG](05-model-and-trace.svg) · [PNG](05-model-and-trace.png)

![Penna Model & Trace — 多模型路由容錯・原生 Provider 與無損軌跡（C4 L3）](05-model-and-trace.svg)

### Dependency Summary

| Element | Fan-in | Fan-out | Cycle |
| --- | ---: | ---: | --- |
| **model/client.py（OpenAI SSE 客戶端）** | 2 | 1 | — |
| **trace/diagnostics.py（離線診斷）** | 1 | 1 | — |
| **providers/__init__ & base.py** | 0 | 2 | — |
| **model/pool.py（ModelPool & 熔斷）** | 0 | 2 | — |
| **trace/recorder.py（無損 Trace v2）** | 0 | 2 | — |
| **providers/anthropic.py** | 1 | 0 | — |
| **model/classifier.py（Auto 模式權限分類器）** | 1 | 0 | — |
| **model/endpoint.py（並發槽位控制）** | 1 | 0 | — |
| **providers/gemini.py & codex.py** | 1 | 0 | — |
| **repetition.py & thinking.py** | 1 | 0 | — |
| **trace/export.py & _redaction.py** | 1 | 0 | — |
| **model/structured.py（結構化輸出）** | 0 | 1 | — |

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **多模型池・槽位控制與方言協商（model/pool・endpoint・dialect・capabilities）** | zone | `src/penna/model/pool.py:640`<br>`src/penna/model/endpoint.py:170`<br>`src/penna/model/dialect.py:37` | ? / runtime-bound：依 live CircuitBreaker 與 /slots 探測決定主推論與輔助節點。 |
| **推論串流客戶端與雲端原生 Provider（model/client & providers/）** | zone | `src/penna/model/client.py:587`<br>`src/penna/model/providers/__init__.py:42` | ? / runtime-bound：make_model() 依節點 provider 動態實例化四大原生客戶端。 |
| **輸出品質・計費與 Auto 權限分類器（structured・repetition・thinking・classifier）** | zone | `src/penna/model/structured.py:51`<br>`src/penna/model/repetition.py:37`<br>`src/penna/model/classifier.py:157` | 負責 Schema 驗證、重複切斷、<think> 拆分與 Auto 模式分類審判。 |
| **Trace v2 與觀測匯出** | zone | `src/penna/trace/recorder.py:229`<br>`src/penna/trace/diagnostics.py:714`<br>`src/penna/trace/export.py:627` | 僅依賴 config、model、utils，無損記錄全請求並匯出 SFT / ATIF v2.0。 |
| **model/pool.py（ModelPool & 熔斷）** | card (自建) | `src/penna/model/pool.py:575`<br>`src/penna/model/pool.py:640`<br>`src/penna/model/pool.py:1730` | ? / runtime-bound：執行期依健康度自動切換備援鏈。 |
| **model/endpoint.py（並發槽位控制）** | card (自建) | `src/penna/model/endpoint.py:15`<br>`src/penna/model/endpoint.py:170`<br>`src/penna/model/endpoint.py:374` | 避免主代理與子代理同時塞爆單機 GPU 推論槽位。 |
| **model/dialect.py（本地引擎方言）** | card (自建) | `src/penna/model/dialect.py:37`<br>`src/penna/model/dialect.py:75`<br>`src/penna/model/dialect.py:157` | ? / runtime-bound：依端點回傳 JSON 特徵動態評分選方言。 |
| **capabilities・sampling・pricing** | card (自建) | `src/penna/model/capabilities.py:99`<br>`src/penna/model/sampling.py:31`<br>`src/penna/model/pricing.py:44` | ADR 0020 能力協商模型設定單一真相來源。 |
| **model/client.py（OpenAI SSE 客戶端）** | card (自建) | `src/penna/model/client.py:369`<br>`src/penna/model/client.py:437`<br>`src/penna/model/client.py:587` | 基於 httpx 串接所有 OpenAI 相容端點。 |
| **providers/__init__ & base.py** | card (自建) | `src/penna/model/providers/__init__.py:42`<br>`src/penna/model/providers/base.py:39` | ? / runtime-bound：依設定字串選用 openai/anthropic/gemini/codex。 |
| **providers/anthropic.py** | card (外部服務) | `src/penna/model/providers/anthropic.py:534` | 對接 Anthropic 原生協定與快取斷點。 |
| **providers/gemini.py & codex.py** | card (外部服務) | `src/penna/model/providers/gemini.py:203`<br>`src/penna/model/providers/codex.py:66` | 統一轉譯為內部 Typed Event 供 TurnRunner 消費。 |
| **model/structured.py（結構化輸出）** | card (自建) | `src/penna/model/structured.py:51`<br>`src/penna/model/structured.py:317` | 支援 CLI --output-schema 與內部分類器嚴格 JSON 回應。 |
| **repetition.py & thinking.py** | card (自建) | `src/penna/model/repetition.py:37`<br>`src/penna/model/thinking.py:6` | 防止本地開源模型陷入無限思考或複讀輸出。 |
| **model/classifier.py（Auto 模式權限分類器）** | card (自建) | `src/penna/model/classifier.py:53`<br>`src/penna/model/classifier.py:157` | 由 permission/engine.py 於 auto 模式下非同步呼叫。 |
| **trace/recorder.py（無損 Trace v2）** | card (自建) | `src/penna/trace/recorder.py:229`<br>`src/penna/trace/recorder.py:709`<br>`src/penna/trace/recorder.py:820` | ADR 0021：預設 opt-in，提供完整可重現執行軌跡。 |
| **trace/observability.py（5 支柱觀測）** | card (自建) | `src/penna/trace/observability.py:58`<br>`src/penna/trace/observability.py:222` | ? / runtime-bound：register_trace_factory 註冊 Session 對應實例。 |
| **trace/diagnostics.py（離線診斷）** | card (自建) | `src/penna/trace/diagnostics.py:714`<br>`src/penna/trace/diagnostics.py:976`<br>`src/penna/trace/diagnostics.py:1073` | ADR 0022：對應 penna trace inspect / cache / diff。 |
| **trace/export.py & _redaction.py** | card (自建) | `src/penna/trace/export.py:627`<br>`src/penna/trace/_redaction.py:51` | 對應 penna trace export，可直接銜接微調與評測管線。 |
| **m_pool -> m_end** | connector | `src/penna/model/pool.py:640` | 透過 Endpoint 控制同 URL 並發槽位。 |
| **SSE 派發** | connector | `src/penna/model/pool.py:1730` | 依角色與熔斷狀態呼叫 OpenAI 或雲端 Provider。 |
| **m_factory -> m_anth** | connector | `src/penna/model/providers/__init__.py:42` | 動態建立 AnthropicModel。 |
| **m_factory -> m_gem_codex** | connector | `src/penna/model/providers/__init__.py:42` | 動態建立 GeminiModel 或 CodexModel。 |
| **m_openai -> m_rep** | connector | `src/penna/model/client.py:587` | 串流解碼即時經過 ThinkSplitter 與 RepetitionDetector。 |
| **m_struct -> m_class** | connector | `src/penna/model/classifier.py:157` | PermissionClassifier 套用嚴格 OutputSchema。 |
| **trace_stream 包裝** | connector | `src/penna/trace/recorder.py:100`<br>`src/penna/trace/recorder.py:709` | 單向依賴 trace -> model：recorder.py 匯入 model.client/structured，於執行期由 runtime 經 trace_stream() 包裝串流。 |
| **t_rec -> t_diag** | connector | `src/penna/trace/diagnostics.py:714` | 離線讀取 manifest 與 events.jsonl 分析快取與差異。 |
| **t_diag -> t_exp** | connector | `src/penna/trace/export.py:627` | 共用脫敏解析器輸出 SFT 與 ATIF 訓練軌跡。 |

<a id="06-permission-tools-sandbox-task"></a>
## Penna 安全與執行能力 — 權限・工具箱・MCP・沙箱與任務工作樹（C4 L3）

> permission/ (5 檔)・tools/ (23 檔)・sandbox/ (3 檔)・task/ (4 檔)｜嚴禁反向依賴 runtime 與 cli

[Interactive HTML](06-permission-tools-sandbox-task.html) · [SVG](06-permission-tools-sandbox-task.svg) · [PNG](06-permission-tools-sandbox-task.png)

![Penna 安全與執行能力 — 權限・工具箱・MCP・沙箱與任務工作樹（C4 L3）](06-permission-tools-sandbox-task.svg)

### Dependency Summary

| Element | Fan-in | Fan-out | Cycle |
| --- | ---: | ---: | --- |
| **task & tools worktree** | 2 | 0 | — |
| **tools/base・schema・__init__** | 2 | 0 | — |
| **sandbox/sandbox.py（分級 OS 隔離）** | 1 | 1 | — |
| **permission/engine.py（6 模式裁決）** | 0 | 2 | — |
| **bash_policy.py（詞法策略）** | 1 | 0 | — |
| **sandbox/proxy.py（網域白名單代理）** | 1 | 0 | — |
| **mcp/client.py（Stdio / HTTP）** | 0 | 1 | — |
| **task/store.py & task/runner.py** | 0 | 1 | — |
| **tools/bash.py（Shell 與背景工作）** | 0 | 1 | — |
| **Web・文件・符號・瀏覽器・互動工具** | 0 | 1 | — |

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **確定性權限與 Git 快照（src/penna/permission/ 5 檔）** | zone | `src/penna/permission/engine.py:1124`<br>`src/penna/permission/checkpoint.py:94` | 實作 6 種權限模式、Bash 詞法安全策略、工作區信任與暫存 Git Index 快照回溯。 |
| **ToolRegistry 與內建工具箱（src/penna/tools/ 18 檔）** | zone | `src/penna/tools/base.py:244`<br>`src/penna/tools/__init__.py:17` | 統一 Schema 驗證與唯讀/寫入分類，按需透過 ToolSearch 展開延遲工具。 |
| **現代 MCP 客戶端（src/penna/tools/mcp/ 5 檔・ADR 0024）** | zone | `src/penna/tools/mcp/client.py:655`<br>`src/penna/tools/mcp/oauth.py:310` | ? / runtime-bound：連線後動態合成 deferred MCP 工具並註冊至 ToolRegistry。 |
| **OS 沙箱與任務工作樹** | zone | `src/penna/sandbox/sandbox.py:407`<br>`src/penna/task/worktree.py:38` | 提供跨平台行程隔離、網域白名單代理、檔案鎖 Task DAG 與 Git Worktree 隔離合併。 |
| **permission/engine.py（6 模式裁決）** | card (自建) | `src/penna/permission/engine.py:1112`<br>`src/penna/permission/engine.py:1124`<br>`src/penna/permission/engine.py:1594` | 唯讀模式直接於源頭遮罩寫入工具 Schema。 |
| **bash_policy.py（詞法策略）** | card (自建) | `src/penna/permission/bash_policy.py:38`<br>`src/penna/permission/bash_policy.py:218` | 以詞法結構而非脆弱正規式防堵危險 Shell 拼接。 |
| **permission/trust.py（工作區信任）** | card (自建) | `src/penna/permission/trust.py:113`<br>`src/penna/permission/trust.py:247` | 確保進入陌生 Repo 時不自動載入專案指令或憑證。 |
| **permission/checkpoint.py（Git 快照）** | card (自建) | `src/penna/permission/checkpoint.py:94`<br>`src/penna/permission/checkpoint.py:145` | 不污染使用者既有 git staging area 與 commit 歷史。 |
| **tools/base・schema・__init__** | card (自建) | `src/penna/tools/base.py:244`<br>`src/penna/tools/schema.py:121`<br>`src/penna/tools/__init__.py:17` | ? / runtime-bound：延遲工具經 ToolSearch 動態激活（上限 24）。 |
| **tools/files/（5 檔檔案工具組）** | card (自建) | `src/penna/tools/files/__init__.py:58`<br>`src/penna/tools/files/edit.py:506`<br>`src/penna/tools/files/search.py:217` | ? / runtime-bound：自動偵測 PATH 上的 ripgrep (rg)。 |
| **tools/bash.py（Shell 與背景工作）** | card (自建) | `src/penna/tools/bash.py:120`<br>`src/penna/tools/bash.py:598` | 透過 sandbox/spawn_sandboxed_shell 落實行程隔離。 |
| **Web・文件・符號・瀏覽器・互動工具** | card (自建) | `src/penna/tools/web_search.py:509`<br>`src/penna/tools/documents.py:453`<br>`src/penna/tools/browser.py:189` | ? / runtime-bound：pypdf 與 playwright 採首次使用才延遲載入。 |
| **mcp/client.py（Stdio / HTTP）** | card (自建) | `src/penna/tools/mcp/client.py:219`<br>`src/penna/tools/mcp/client.py:386`<br>`src/penna/tools/mcp/client.py:655` | ? / runtime-bound：read_only 標記受伺服器 trust 與 readOnlyHint 雙重把關。 |
| **mcp/http.py & mcp/oauth.py** | card (自建) | `src/penna/tools/mcp/http.py:17`<br>`src/penna/tools/mcp/oauth.py:310` | 使用 httpx 串接現代遠端 MCP 伺服器。 |
| **mcp/elicitation.py（MCP 互動詢問轉接器）** | card (自建) | `src/penna/tools/mcp/elicitation.py:69`<br>`src/penna/tools/mcp/elicitation.py:286` | 統一外部 MCP 工具與內建工具之使用者互動體驗。 |
| **sandbox/sandbox.py（分級 OS 隔離）** | card (自建) | `src/penna/sandbox/sandbox.py:37`<br>`src/penna/sandbox/sandbox.py:407` | ? / runtime-bound：執行期以 shutil.which 與 ctypes 偵測可用後端。 |
| **sandbox/proxy.py（網域白名單代理）** | card (自建) | `src/penna/sandbox/proxy.py:59`<br>`src/penna/sandbox/proxy.py:196` | ADR 0023：搭配沙箱實作最小權限網路出口控制。 |
| **task/store.py & task/runner.py** | card (自建) | `src/penna/task/store.py:206`<br>`src/penna/task/runner.py:64` | 透過 tools/tasks.py 暴露 TaskCreate/Update/List/Get。 |
| **task & tools worktree** | card (自建) | `src/penna/task/worktree.py:38`<br>`src/penna/tools/worktree.py:42` | 讓並行子代理於隔離分支修改程式碼而不互相干擾。 |
| **p_eng -> p_bash** | connector | `src/penna/permission/engine.py:1124` | Bash 權限判定委派詞法分析器。 |
| **Tool 元資料** | connector | `src/penna/permission/engine.py:65` | 讀取 Tool 唯讀旗標與標準化目標路徑。 |
| **合成工具** | connector | `src/penna/tools/mcp/client.py:761` | 動態將 MCP 工具註冊進 ToolRegistry。 |
| **沙箱啟動** | connector | `src/penna/tools/bash.py:15` | Shell 指令經由分級 OS 沙箱啟動。 |
| **sb_core -> sb_proxy** | connector | `src/penna/sandbox/sandbox.py:26` | 注入回環代理環境變數限制網路出口。 |
| **tl_extra -> tk_wt** | connector | `src/penna/tools/worktree.py:6` | Task 與 MergeWorktree 工具呼叫 WorktreeManager。 |
| **tk_store -> tk_wt** | connector | `src/penna/task/worktree.py:8` | 共用 task_id 驗證與任務生命週期。 |

<a id="07-turn-lifecycle"></a>
## Penna — 單輪執行與串流工具生命週期（Turn Lifecycle）

> CLI / TurnRunner / Context & Session / ModelPool / StreamingToolExecutor / Permission & Tools & Sandbox

[Interactive HTML](07-turn-lifecycle.html) · [SVG](07-turn-lifecycle.svg) · [PNG](07-turn-lifecycle.png)

![Penna — 單輪執行與串流工具生命週期（Turn Lifecycle）](07-turn-lifecycle.svg)

### Dependency Summary

| Element | Fan-in | Fan-out | Cycle |
| --- | ---: | ---: | --- |
| **TurnRunner** | 4 | 10 | Yes |
| **StreamingToolExecutor** | 3 | 4 | Yes |
| **Context & Session** | 5 | 0 | — |
| **Permission & Tools** | 3 | 1 | Yes |
| **CLI / TUI / ACP** | 1 | 1 | Yes |
| **ModelPool** | 1 | 1 | Yes |

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **CLI / TUI / ACP** | participant | `src/penna/cli/app.py:1212`<br>`src/penna/cli/acp.py:562` | 消費 Typed Event 串流並透過回呼回應權限詢問（? / runtime-bound）。 |
| **TurnRunner** | participant | `src/penna/runtime/core/loop.py:509`<br>`src/penna/runtime/core/loop.py:1271` | 多輪執行狀態機，協調壓縮、推論、工具批次與 LoopGuard。 |
| **Context & Session** | participant | `src/penna/context/session.py:457`<br>`src/penna/runtime/core/compaction.py:699` | JSONL WAL 持久化、崩潰修復、三階段壓縮與背景記憶萃取。 |
| **ModelPool** | participant | `src/penna/model/pool.py:640`<br>`src/penna/model/pool.py:1730` | 多節點角色路由、熔斷容錯與 SSE 串流（中斷重試發出 StreamRestart）。 |
| **StreamingToolExecutor** | participant | `src/penna/runtime/core/executor.py:314`<br>`src/penna/runtime/core/executor.py:519` | 唯讀工具前綴守門早期平行啟動、CallBreaker 與寫入工具序列化。 |
| **Permission & Tools** | participant | `src/penna/permission/engine.py:1124`<br>`src/penna/tools/base.py:244`<br>`src/penna/sandbox/sandbox.py:407` | 6 模式權限裁決、寫前 Git 快照、OS 沙箱與內建／MCP 工具實際執行。 |
| **#1 query(prompt, agent)** | step (sync) | `src/penna/runtime/core/loop.py:1271` | — |
| **#2 session.repair() & _select_memories()** | step (sync) | `src/penna/runtime/core/loop.py:547`<br>`src/penna/context/session.py:457` | — |
| **#3 hooks.user_prompt_submit** | step (dispatch) | `src/penna/runtime/core/loop.py:552` | — |
| **#4 prepare_turn() / compact_context()** | step (sync) | `src/penna/runtime/core/loop.py:833`<br>`src/penna/runtime/core/compaction.py:1193` | — |
| **#5 stream_with_fallback(messages, tools)** | step (infer) | `src/penna/runtime/core/loop.py:1076`<br>`src/penna/model/pool.py:1730` | — |
| **#6 TextDelta / ThinkingDelta / ToolCallStart** | step (return) | `src/penna/runtime/core/loop.py:1106` | — |
| **#7 maybe_launch(tool_call)** | step (async) | `src/penna/runtime/core/executor.py:361` | — |
| **#8 validate_args() & decide_async()** | step (dispatch) | `src/penna/runtime/core/executor.py:361` | — |
| **#9 session.append(assistant_msg)** | step (sync) | `src/penna/runtime/core/loop.py:945` | — |
| **#10 execute_tool_batch() / finish()** | step (sync) | `src/penna/runtime/core/loop.py:1188`<br>`src/penna/runtime/core/executor.py:519` | — |
| **#11 decide_async() & checkpoint.snapshot()** | step (sync) | `src/penna/runtime/core/executor.py:580`<br>`src/penna/permission/checkpoint.py:145` | — |
| **#12 _dispatch_batches()（執行工具）** | step (dispatch) | `src/penna/runtime/core/executor.py:637` | — |
| **#13 ToolResult & hooks.after_call** | step (return) | `src/penna/runtime/core/executor.py:661` | — |
| **#14 ToolResult Events → session.append()** | step (return) | `src/penna/runtime/core/loop.py:1214` | — |
| **#15 evaluate_termination() & LoopGuard** | step (dispatch) | `src/penna/runtime/core/loop.py:583`<br>`src/penna/runtime/core/loop_guard.py:365` | — |
| **#16 memory_extraction('turn_batch')** | step (async) | `src/penna/runtime/core/loop.py:1006`<br>`src/penna/context/memory/extract.py:624` | — |
| **#17 ev.Done(terminal)** | step (return) | `src/penna/runtime/core/loop.py:1271` | — |
