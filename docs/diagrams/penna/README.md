# Diagram Suite Guide

- **Interactive Suite Viewer**: [index.html](index.html)

## Diagrams

| Diagram | Type | Interactive Viewer | SVG | PNG |
| --- | --- | --- | --- | --- |
| [Penna v0.8.0 — 系統架構總覽](#01-overview) | `architecture` | [01-overview.html](01-overview.html) | [01-overview.svg](01-overview.svg) | [01-overview.png](01-overview.png) |
| [Penna Runtime Core — 內部元件架構（C4 L3）](#02-runtime-core) | `architecture` | [02-runtime-core.html](02-runtime-core.html) | [02-runtime-core.svg](02-runtime-core.svg) | [02-runtime-core.png](02-runtime-core.png) |
| [Penna — 單輪執行與串流工具生命週期（Turn Lifecycle）](#03-turn-lifecycle) | `sequence` | [03-turn-lifecycle.html](03-turn-lifecycle.html) | [03-turn-lifecycle.svg](03-turn-lifecycle.svg) | [03-turn-lifecycle.png](03-turn-lifecycle.png) |

<a id="01-overview"></a>
## Penna v0.8.0 — 系統架構總覽

> Local-First 終端機 AI Agent Harness・11 個核心套件（189 檔）・無環分層 DAG（src/penna）

[Interactive HTML](01-overview.html) · [SVG](01-overview.svg) · [PNG](01-overview.png)

![Penna v0.8.0 — 系統架構總覽](01-overview.svg)

### Dependency Summary

| Element | Fan-in | Fan-out | Cycle |
| --- | ---: | ---: | --- |
| **TurnRunner &<br>Loop Guard** | 2 | 3 | Yes |
| **Session WAL & Frozen Prompt** | 1 | 1 | Yes |
| **ModelPool & Role Routing** | 1 | 1 | — |
| **StreamingTool<br>Executor** | 0 | 2 | — |
| **Config & Utils Foundation** | 1 | 0 | — |
| **Trace Recorder & SFT/ATIF Export** | 1 | 0 | — |
| **PermissionEngine & Git Checkpoints** | 1 | 0 | — |
| **Agent &<br>RuntimeServices** | 1 | 0 | — |
| **Task DAG Store・Runner & Worktrees** | 1 | 0 | — |
| **ToolRegistry・Built-in Tools & MCP** | 1 | 0 | — |
| **ACP Server・Trace CLI・Python SDK** | 0 | 1 | — |
| **Fullscreen TUI & -p 管線** | 0 | 1 | — |
| **Subagent Runner<br>& Registry** | 0 | 1 | — |

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **入口介面與協定層（cli/ & SDK）** | zone | `src/penna/__main__.py:1`<br>`src/penna/cli/__init__.py:13` | 頂層編排層，唯一允許同時匯入所有下層套件的區域。 |
| **上下文、記憶與擴充（context/）** | zone | `src/penna/context/session.py:457`<br>`src/penna/context/project.py:592` | 僅允許匯入 config、model、trace、utils（禁止依賴 runtime、tools、permission）。 |
| **核心執行引擎（runtime/）** | zone | `src/penna/runtime/agent/agent.py:215`<br>`src/penna/runtime/core/loop.py:509` | 系統控制平面中樞；禁止反向匯入 cli。 |
| **模型路由與推論層（model/）** | zone | `src/penna/model/pool.py:640`<br>`src/penna/model/client.py:587` | 僅依賴 config 與 utils，外部第三方套件僅使用 httpx；Provider 選擇屬 ? / runtime-bound。 |
| **權限、工具、沙箱與任務（permission / tools / sandbox / task）** | zone | `src/penna/permission/engine.py:1116`<br>`src/penna/tools/base.py:244` | 均禁止匯入 runtime 與 cli；MCP Server、Playwright 與外掛工具為 ? / runtime-bound。 |
| **觀測與基礎設施（trace / config / utils）** | zone | `src/penna/trace/recorder.py:229`<br>`src/penna/config/specs.py:169` | config 為零內部依賴葉節點；utils 僅依賴 config；trace 僅依賴 config、model、utils。 |
| **Fullscreen TUI & -p 管線** | card (自建) | `src/penna/cli/launch.py:214`<br>`src/penna/cli/app.py:1393`<br>`src/penna/cli/screen/fullscreen.py:155` | 採 prompt_toolkit 全螢幕介面與 Rich 渲染，啟動時先載入 Frame 1 再非同步裝配 Agent。 |
| **Slash Commands & Modal Panels** | card (自建) | `src/penna/cli/commands/registry.py:417`<br>`src/penna/cli/panels/panel.py:181` | ? / runtime-bound：斜線指令與內嵌技能展開於執行期透過 HANDLERS 與 ProjectContext 動態分派。 |
| **ACP Server・Trace CLI・Python SDK** | card (自建) | `src/penna/cli/acp.py:562`<br>`src/penna/cli/trace_cli.py:330`<br>`src/penna/__init__.py:3` | 提供 JSON-RPC 2.0 stdio 協定橋接、離線 Trace 工具與嵌入式 Python API。 |
| **Session WAL & Frozen Prompt** | card (自建) | `src/penna/context/session.py:457`<br>`src/penna/context/prompt.py:176`<br>`src/penna/context/settings.py:613` | Append-only JSONL 持久化、崩潰修復與 rewind；靜態前綴最大化 KV-Cache 命中率。 |
| **Compaction & Sidecar Precompute** | card (自建) | `src/penna/context/compact.py:870`<br>`src/penna/context/precompute.py:80`<br>`src/penna/context/recap.py:277` | 提供 Context Pointer 外置、背景分片摘要 Sidecar 與壓縮後修改檔再水合。 |
| **Memory・Skills・Plugin Packs** | card (自建) | `src/penna/context/memory/store.py:276`<br>`src/penna/context/memory/extract.py:624`<br>`src/penna/context/plugins/discovery.py:248` | ? / runtime-bound：動態掃描 SKILL.md、Plugin Manifest 與外掛 hooks/MCP（受 /plugins trust 閘門控制）。 |
| **Agent &<br>RuntimeServices** | card (自建) | `src/penna/runtime/agent/agent.py:91`<br>`src/penna/runtime/agent/agent.py:215`<br>`src/penna/runtime/agent/wiring.py:19` | 共享服務容器與作用域衍生（derive），負責裝配權限、模型池、工具與子代理。 |
| **TurnRunner &<br>Loop Guard** | card (自建) | `src/penna/runtime/core/loop.py:509`<br>`src/penna/runtime/core/loop_guard.py:365`<br>`src/penna/runtime/core/hooks.py:377` | 核心多輪狀態機與三層防迴圈守衛；HookDispatcher 屬 ? / runtime-bound 動態載入。 |
| **StreamingTool<br>Executor** | card (自建) | `src/penna/runtime/core/executor.py:314`<br>`src/penna/runtime/core/executor.py:519` | 串流中對唯讀工具執行 prefix-gated early launch，並對寫入工具強制序列與 Checkpoint。 |
| **Subagent Runner<br>& Registry** | card (自建) | `src/penna/runtime/subagent/runner.py:1045`<br>`src/penna/runtime/subagent/registry.py:86`<br>`src/penna/runtime/subagent/policy.py:247` | 支援前景與背景子代理、端點槽位控制、權限收斂與 max_turns Partial Handoff。 |
| **ModelPool & Role Routing** | card (自建) | `src/penna/model/pool.py:640`<br>`src/penna/model/pool.py:1218`<br>`src/penna/model/endpoint.py:170` | ? / runtime-bound：依設定檔、健康熔斷與即時 /slots 探測結果動態分派推論節點。 |
| **OpenAI Client & Local Dialects** | card (開源) | `src/penna/model/client.py:587`<br>`src/penna/model/dialect.py:38`<br>`src/penna/model/structured.py:51` | 以 httpx 串接 OpenAI 相容端點，自動偵測 vLLM、SGLang、llama.cpp、Ollama、LM Studio 方言。 |
| **Cloud LLM Providers** | card (外部服務) | `src/penna/model/providers/anthropic.py:534`<br>`src/penna/model/providers/gemini.py:203`<br>`src/penna/model/providers/codex.py:66` | ? / runtime-bound：透過 make_model() 動態選用 Anthropic Messages、Gemini SSE 或 OpenAI Responses API。 |
| **PermissionEngine & Git Checkpoints** | card (自建) | `src/penna/permission/engine.py:1116`<br>`src/penna/permission/bash_policy.py:38`<br>`src/penna/permission/checkpoint.py:94` | 實作 6 種權限模式、Bash 詞法安全策略、工作區信任閘門與 Git 快照回溯。 |
| **ToolRegistry・Built-in Tools & MCP** | card (自建) | `src/penna/tools/base.py:244`<br>`src/penna/tools/mcp/client.py:655`<br>`src/penna/tools/browser.py:189` | ? / runtime-bound：支援延遲工具激活、動態合成 MCP stdio/HTTP 工具與選配 Playwright 瀏覽器。 |
| **OS Sandbox & Network Allowlist Proxy** | card (自建) | `src/penna/sandbox/sandbox.py:407`<br>`src/penna/sandbox/proxy.py:196` | 提供跨平台行程隔離與本機 HTTP/CONNECT 網域白名單代理。 |
| **Task DAG Store・Runner & Worktrees** | card (自建) | `src/penna/task/store.py:206`<br>`src/penna/task/runner.py:64`<br>`src/penna/task/worktree.py:38` | 管理任務相依 DAG、背景任務執行器與 Git Worktree 分支隔離合併。 |
| **Trace Recorder & SFT/ATIF Export** | card (自建) | `src/penna/trace/recorder.py:229`<br>`src/penna/trace/export.py:158`<br>`src/penna/trace/observability.py:58` | 無損紀錄執行軌跡與 5 支柱觀測日誌，可匯出脫敏後的 SFT JSONL 與 ATIF v2.0 訓練軌跡。 |
| **Config & Utils Foundation** | card (自建) | `src/penna/config/specs.py:169`<br>`src/penna/config/primitives.py:177`<br>`src/penna/utils/events.py:22` | 集中管控 os.environ 讀取邊界、分層設定優先序、串流事件型別、檔案鎖與秘密脫敏。 |
| **Agent.create / query()** | connector | `src/penna/cli/app.py:276` | CLI 組合根建立 Agent 並啟動非同步事件流。 |
| **Event Stream / ACP** | connector | `src/penna/cli/acp.py:562` | ACP 伺服器橋接 JSON-RPC 與 Runtime 事件流。 |
| **WAL / 記憶** | connector | `src/penna/runtime/core/loop.py:547` | 讀寫 Session WAL、組裝凍結前綴並觸發背景壓縮與記憶萃取。 |
| **SSE 串流** | connector | `src/penna/runtime/core/loop.py:1076` | 透過 ModelPool.stream_with_fallback 串流推論，容錯重試時發出 StreamRestart。 |
| **權限裁決 / Checkpoint** | connector | `src/penna/runtime/core/executor.py:580` | 執行工具前進行 6 模式裁決與寫入前 Git 快照。 |
| **工具派發** | connector | `src/penna/runtime/core/executor.py:637` | 依序或平行派發唯讀／寫入工具與 MCP 工具。 |
| **Worktree / Task** | connector | `src/penna/runtime/subagent/runner.py:808` | 子代理綁定 TaskStore 任務並建立 Git Worktree 隔離。 |
| **Trace 記錄** | connector | `src/penna/runtime/core/loop.py:1076` | trace_stream 與 ObservabilityLog 紀錄全生命週期事件。 |
| **Config / Events** | connector | `src/penna/model/pool.py:13` | 讀取分層設定與發出 Typed Event。 |

<a id="02-runtime-core"></a>
## Penna Runtime Core — 內部元件架構（C4 L3）

> src/penna/runtime/（agent・core・subagent）與受 DAG 守門規範的下游邊界

[Interactive HTML](02-runtime-core.html) · [SVG](02-runtime-core.svg) · [PNG](02-runtime-core.png)

![Penna Runtime Core — 內部元件架構（C4 L3）](02-runtime-core.svg)

### Dependency Summary

| Element | Fan-in | Fan-out | Cycle |
| --- | ---: | ---: | --- |
| **TurnRunner & query()** | 2 | 2 | Yes |
| **agent_tool & Subagent Runner** | 2 | 2 | Yes |
| **Session WAL & Memory** | 1 | 0 | — |
| **Task Worktree & Trace** | 1 | 0 | — |
| **ModelPool & Aux Dispatch** | 1 | 0 | — |
| **PermissionEngine & Tools** | 1 | 0 | — |
| **Agent & RuntimeServices** | 0 | 1 | — |
| **Wiring & Named AgentDefs** | 0 | 1 | — |
| **CompactionPipeline** | 0 | 1 | — |
| **StreamingToolExecutor** | 0 | 1 | — |

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **Agent 裝配與設定邊界（runtime/agent/）** | zone | `src/penna/runtime/agent/agent.py:91`<br>`src/penna/runtime/agent/config.py:83` | 負責建立主代理與子代理繼承邊界（Inherit / derive）。 |
| **核心狀態機與工具管線（runtime/core/）** | zone | `src/penna/runtime/core/loop.py:509`<br>`src/penna/runtime/core/executor.py:314` | 確定性控制平面核心；所有事件以 Typed Event 串流輸出。 |
| **子代理調度與隔離（runtime/subagent/）** | zone | `src/penna/runtime/subagent/runner.py:1045`<br>`src/penna/runtime/subagent/registry.py:86` | 透過 agent_tool 派發前景或背景子代理，並向 UI 廣播即時時間軸。 |
| **下游依賴邊界（DAG 規範：下層套件嚴禁反向匯入 runtime）** | zone | `tests/test_architecture_layers.py:156`<br>`docs/ARCHITECTURE.md:23` | 受 tests/test_architecture_layers.py 強制驗證為無環單向依賴。 |
| **Agent & RuntimeServices** | card (自建) | `src/penna/runtime/agent/agent.py:91`<br>`src/penna/runtime/agent/agent.py:215` | 封裝主代理狀態與所有跨子代理共享服務（鎖、槽位、權限、模型池）。 |
| **RunConfig・AgentScope & BG Queue** | card (自建) | `src/penna/runtime/agent/config.py:83`<br>`src/penna/runtime/agent/config.py:192`<br>`src/penna/runtime/agent/config.py:424` | 定義代理執行參數、背景權限佇列與子代理繼承規則（? / runtime-bound 回呼注入）。 |
| **Wiring & Named AgentDefs** | card (自建) | `src/penna/runtime/agent/wiring.py:19`<br>`src/penna/runtime/agent/defs.py:137`<br>`src/penna/runtime/agent/defs.py:329` | ? / runtime-bound：動態掛載 Task/Browser/Worktree/Subagents 並合併外掛定義之 Named Agents。 |
| **TurnRunner & query()** | card (自建) | `src/penna/runtime/core/loop.py:509`<br>`src/penna/runtime/core/loop.py:1271` | 驅動單輪與多輪執行流程，處理 StreamRestart、重試、wrapup 與終止條件。 |
| **StreamingToolExecutor** | card (自建) | `src/penna/runtime/core/executor.py:314`<br>`src/penna/runtime/core/executor.py:361`<br>`src/penna/runtime/core/executor.py:637` | 串流期間搶先啟動唯讀工具，寫入工具單批序列化並先建 Checkpoint。 |
| **Tiered LoopGuard** | card (自建) | `src/penna/runtime/core/loop_guard.py:365`<br>`src/penna/runtime/core/loop.py:666` | 偵測重複失敗與停滯迴圈，必要時向 classifier 角色發起輔助審判。 |
| **CompactionPipeline** | card (自建) | `src/penna/runtime/core/compaction.py:699`<br>`src/penna/runtime/core/compaction.py:1193` | 三階段上下文壓縮管線，依序清除舊工具輸出、取用預計算 Sidecar 或呼叫摘要模型。 |
| **HookDispatcher & Checks** | card (自建) | `src/penna/runtime/core/hooks.py:377`<br>`src/penna/runtime/core/checks.py:86` | ? / runtime-bound：於執行期由設定檔、外掛與 wiring.py 動態註冊生命週期鉤子與 EditCheck。 |
| **Replay・Limits & Usage** | card (自建) | `src/penna/runtime/core/replay.py:416`<br>`src/penna/runtime/limits.py:1`<br>`src/penna/runtime/usage.py:1` | 提供離線 Trace 重播分歧偵測、Token/Turn 額度帳本（RunLimits）與用量彙總。 |
| **agent_tool & Subagent Runner** | card (自建) | `src/penna/runtime/subagent/runner.py:560`<br>`src/penna/runtime/subagent/runner.py:613`<br>`src/penna/runtime/subagent/runner.py:1045` | 處理 spawn/status/stop 指令，於結束時清理工作樹、鎖定、背景任務與孤兒行程。 |
| **Policy・Slot Control & Partial Handoff** | card (自建) | `src/penna/runtime/subagent/policy.py:60`<br>`src/penna/runtime/subagent/policy.py:247`<br>`src/penna/runtime/subagent/slots.py:75` | 收斂子代理權限模式與工具清單、控管端點併發槽位，並於超限時格式化交接報告。 |
| **AgentRegistry & SubagentTimeline** | card (自建) | `src/penna/runtime/subagent/registry.py:86`<br>`src/penna/runtime/subagent/transcript.py:168` | 追蹤主代理、子代理與背景活動（Sidecar/Memory），透過監聽器更新 TUI ActivityPanel。 |
| **ModelPool & Aux Dispatch** | card (自建) | `src/penna/model/pool.py:640`<br>`src/penna/model/pool.py:1730` | 提供主推論串流與 classifier/compact 輔助模型分派。 |
| **Session WAL & Memory** | card (自建) | `src/penna/context/session.py:457`<br>`src/penna/context/memory/extract.py:624` | 對話歷史持久化、壓縮邏輯與 turn_batch 背景記憶萃取。 |
| **PermissionEngine & Tools** | card (自建) | `src/penna/permission/engine.py:1116`<br>`src/penna/tools/base.py:244` | 非同步權限裁決、Git 快照建立與延遲工具激活執行。 |
| **Task Worktree & Trace** | card (自建) | `src/penna/task/worktree.py:38`<br>`src/penna/trace/recorder.py:229` | 子代理工作樹隔離、背景任務執行器與無損 Trace 記錄。 |
| **建立並驅動** | connector | `src/penna/runtime/agent/agent.py:687` | Agent 提供服務容器與作用域供 TurnRunner 執行。 |
| **attach_subagents** | connector | `src/penna/runtime/agent/wiring.py:44` | 將 agent_tool 與 AgentDefs 掛載進主代理工具箱。 |
| **spawn / query** | connector | `src/penna/runtime/subagent/runner.py:120` | 主代理呼叫 agent_tool 啟動子代理，子代理再遞迴呼叫 query()。 |
| **SSE 串流 / Judge** | connector | `src/penna/runtime/core/loop.py:1076` | 主推論串流、Compaction 摘要與 LoopGuard Tier 3 審判。 |
| **WAL / 壓縮 / 記憶** | connector | `src/penna/runtime/core/compaction.py:1193` | 操作 Session WAL、Compaction 與 MemoryExtractor。 |
| **權限裁決 / 工具執行** | connector | `src/penna/runtime/core/executor.py:580` | 呼叫 PermissionEngine、CheckpointManager 與 ToolRegistry。 |
| **Worktree / Task / Trace** | connector | `src/penna/runtime/subagent/runner.py:808` | 建立隔離工作樹、綁定背景任務與寫入 Trace。 |

<a id="03-turn-lifecycle"></a>
## Penna — 單輪執行與串流工具生命週期（Turn Lifecycle）

> TurnRunner・ModelPool・StreamingToolExecutor・PermissionEngine・Session WAL 互動時序

[Interactive HTML](03-turn-lifecycle.html) · [SVG](03-turn-lifecycle.svg) · [PNG](03-turn-lifecycle.png)

![Penna — 單輪執行與串流工具生命週期（Turn Lifecycle）](03-turn-lifecycle.svg)

### Dependency Summary

| Element | Fan-in | Fan-out | Cycle |
| --- | ---: | ---: | --- |
| **TurnRunner** | 5 | 10 | Yes |
| **StreamingToolExecutor** | 3 | 4 | Yes |
| **Context & Session** | 4 | 0 | — |
| **Permission & Tools** | 3 | 1 | Yes |
| **CLI / TUI / ACP** | 1 | 1 | Yes |
| **ModelPool** | 1 | 1 | Yes |

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **CLI / TUI / ACP** | participant | `src/penna/cli/app.py:1212`<br>`src/penna/cli/acp.py:562` | 消費 Typed Event 串流並透過回呼回應權限詢問（? / runtime-bound）。 |
| **TurnRunner** | participant | `src/penna/runtime/core/loop.py:509`<br>`src/penna/runtime/core/loop.py:1271` | 多輪執行狀態機，協調壓縮、推論、工具批次與 LoopGuard。 |
| **Context & Session** | participant | `src/penna/context/session.py:457`<br>`src/penna/runtime/core/compaction.py:699` | JSONL WAL 持久化、崩潰修復、三階段壓縮與記憶萃取。 |
| **ModelPool** | participant | `src/penna/model/pool.py:640`<br>`src/penna/model/pool.py:1730` | 多節點路由、容錯切換與 SSE 串流（中斷重試時發出 StreamRestart）。 |
| **StreamingToolExecutor** | participant | `src/penna/runtime/core/executor.py:314`<br>`src/penna/runtime/core/executor.py:519` | 管理唯讀工具早期平行啟動、CallBreaker 與寫入工具序列化。 |
| **Permission & Tools** | participant | `src/penna/permission/engine.py:1116`<br>`src/penna/tools/base.py:244` | 6 模式權限裁決、Git Checkpoint 與內建／MCP 工具實際執行。 |
| **#1 query(prompt, agent)** | step (sync) | `src/penna/runtime/core/loop.py:1271` | — |
| **#2 session.repair() & _select_memories()** | step (sync) | `src/penna/runtime/core/loop.py:547`<br>`src/penna/context/session.py:834` | — |
| **#3 hooks.user_prompt_submit** | step (dispatch) | `src/penna/runtime/core/loop.py:552` | ? / runtime-bound：由設定檔與外掛註冊的鉤子可攔截或注入提示。 |
| **#4 prepare_turn() / compact_context()** | step (sync) | `src/penna/runtime/core/loop.py:833`<br>`src/penna/runtime/core/compaction.py:1193` | — |
| **#5 stream_with_fallback(messages)** | step (infer) | `src/penna/runtime/core/loop.py:1076`<br>`src/penna/model/pool.py:1730` | — |
| **#6 TextDelta / ThinkingDelta / ToolCallStart** | step (return) | `src/penna/model/pool.py:1843`<br>`src/penna/runtime/core/loop.py:1106` | — |
| **#7 maybe_launch(tool_call)** | step (async) | `src/penna/runtime/core/executor.py:361` | — |
| **#8 before_tool & decide_async()** | step (dispatch) | `src/penna/runtime/core/executor.py:361` | — |
| **#9 session.append(assistant_msg)** | step (sync) | `src/penna/runtime/core/loop.py:945` | — |
| **#10 execute_tool_batch() / finish()** | step (sync) | `src/penna/runtime/core/loop.py:1188`<br>`src/penna/runtime/core/executor.py:519` | — |
| **#11 decide_async() & _checkpoint()** | step (sync) | `src/penna/runtime/core/executor.py:580`<br>`src/penna/runtime/core/executor.py:795` | ? / runtime-bound：ask 裁決透過 can_use_tool 回呼 TUI 或 ACP。 |
| **#12 _dispatch_batches()** | step (dispatch) | `src/penna/runtime/core/executor.py:637` | — |
| **#13 ToolResult & hooks.after_call** | step (return) | `src/penna/runtime/core/executor.py:661` | — |
| **#14 ToolResult Events → session.append()** | step (return) | `src/penna/runtime/core/loop.py:1214` | — |
| **#15 evaluate_termination() & LoopGuard** | step (dispatch) | `src/penna/runtime/core/loop.py:583`<br>`src/penna/runtime/core/loop.py:666` | — |
| **#16 memory_extraction("turn_batch")** | step (async) | `src/penna/runtime/core/loop.py:1006`<br>`src/penna/context/memory/extract.py:624` | — |
| **#17 ev.Done(terminal)** | step (return) | `src/penna/runtime/core/loop.py:1271` | — |
