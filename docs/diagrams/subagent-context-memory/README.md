# Diagram Suite Guide

- **Interactive Suite Viewer**: [index.html](index.html)

## Diagrams

| Diagram | Type | Interactive Viewer | SVG | PNG |
| --- | --- | --- | --- | --- |
| [Penna 子代理前景 vs 背景執行與回傳機制](#sub-01-fg-bg) | `flowchart` | [sub-01-fg-bg.html](sub-01-fg-bg.html) | [sub-01-fg-bg.svg](sub-01-fg-bg.svg) | [sub-01-fg-bg.png](sub-01-fg-bg.png) |
| [Penna Context 壓縮管線與 Memory 讀寫生命週期](#sub-02-compaction-memory) | `flowchart` | [sub-02-compaction-memory.html](sub-02-compaction-memory.html) | [sub-02-compaction-memory.svg](sub-02-compaction-memory.svg) | [sub-02-compaction-memory.png](sub-02-compaction-memory.png) |

<a id="sub-01-fg-bg"></a>
## Penna 子代理前景 vs 背景執行與回傳機制

> Agent Tool・spawn_child() 隔離・Foreground 同步串流 vs Background 非同步通知

[Interactive HTML](sub-01-fg-bg.html) · [SVG](sub-01-fg-bg.svg) · [PNG](sub-01-fg-bg.png)

![Penna 子代理前景 vs 背景執行與回傳機制](sub-01-fg-bg.svg)

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **主代理觸發與隔離建構** | lane | `src/penna/runtime/subagent.py:1140`<br>`src/penna/runtime/agent.py:1038` | Agent 工具禁止串流搶跑（NO_EARLY_LAUNCH），並依 subagent_type 解析內建或自訂代理定義。 |
| **前景同步路徑 (Foreground)** | lane | `src/penna/runtime/subagent.py:1014`<br>`src/penna/runtime/executor.py:811` | 主對話卡住等子代理跑完，事件即時串流到 TUI，但可中途 promote_to_bg() 轉背景。 |
| **背景非同步路徑 (Background・預設)** | lane | `src/penna/runtime/subagent.py:884`<br>`src/penna/task/runner.py:202` | 立即回傳 task_id 讓主代理繼續工作；遇 ask 權限排入 BackgroundPermissionQueue。 |
| **收尾、清理與回傳主對話** | lane | `src/penna/runtime/subagent.py:310`<br>`src/penna/runtime/loop.py:311` | 前景直接回傳 role=tool；背景透過下輪 inject_turn_inputs() 或 IdleWake 注入主對話。 |
| **呼叫 Agent 工具** | node | `src/penna/runtime/executor.py:27`<br>`src/penna/runtime/subagent.py:1582` | — |
| **spawn_child() 建立隔離子代理** | node | `src/penna/runtime/agent.py:1038`<br>`src/penna/runtime/subagent.py:53`<br>`src/penna/runtime/agent.py:900` | 子代理權限不可寬於父代理，用量與 Token 預算透過 outer_ledger 即時上捲。 |
| **background<br>模式？** | node | `src/penna/runtime/subagent.py:1266` | 預設為 True（背景）；顯式指定 background=False 才走前景。 |
| **無論前景或背景：皆跑同一套 query() / TurnRunner 並向 AgentRegistry 報備狀態<br>差別在於「主代理是否等待」、「事件/權限怎麼送」、「結果如何回到主對話」** | node | `src/penna/runtime/subagent.py:131`<br>`src/penna/runtime/agent_registry.py:67` | — |
| **主回合阻塞等待子代理執行** | node | `src/penna/runtime/executor.py:811`<br>`src/penna/runtime/loop.py:1145` | — |
| **中途切換至<br>背景執行？** | node | `src/penna/runtime/subagent.py:1014` | — |
| **即時回傳 ToolOutput** | node | `src/penna/runtime/subagent.py:1137`<br>`src/penna/runtime/loop.py:1168` | — |
| **交給 BackgroundTaskRunner** | node | `src/penna/runtime/subagent.py:884`<br>`src/penna/task/runner.py:136` | — |
| **解耦執行與背景安全防護** | node | `src/penna/runtime/subagent.py:468`<br>`src/penna/runtime/subagent.py:726` | 背景子代理無法直接寫入已關閉的主回合 EventQueue，改以 emit_background_event() 上報。 |
| **存入結果並排入通知佇列** | node | `src/penna/task/runner.py:202` | — |
| **報告封裝與防呆收尾** | node | `src/penna/runtime/loop.py:970`<br>`src/penna/runtime/subagent.py:216` | — |
| **釋放鎖與 Worktree 清理** | node | `src/penna/runtime/subagent.py:513`<br>`src/penna/runtime/subagent.py:776` | — |
| **注入主對話 (Background 回流)** | node | `src/penna/runtime/loop.py:311`<br>`src/penna/cli/idle_wake.py:12` | — |
| **主對話吸收子代理成果** | node | `src/penna/runtime/loop.py:1168` | — |
| **False（前景同步）** | edge | `src/penna/runtime/subagent.py:1266` | — |
| **True（背景預設）** | edge | `src/penna/runtime/subagent.py:1266` | — |
| **Yes（promote_to_bg）** | edge | `src/penna/runtime/subagent.py:1014` | — |
| **role="tool" 直接送回主回合** | edge | `src/penna/runtime/loop.py:1168` | — |
| **drain(_notices)** | edge | `src/penna/runtime/loop.py:311` | — |

<a id="sub-02-compaction-memory"></a>
## Penna Context 壓縮管線與 Memory 讀寫生命週期

> Turn 0 記憶召回・3 階段壓縮（KV Cache 保護＋Sidecar 熱切換）・CAS 萃取與整併

[Interactive HTML](sub-02-compaction-memory.html) · [SVG](sub-02-compaction-memory.svg) · [PNG](sub-02-compaction-memory.png)

![Penna Context 壓縮管線與 Memory 讀寫生命週期](sub-02-compaction-memory.svg)

### Static Grounding Evidence

| Element | Kind / Badge | Source | Notes |
| --- | --- | --- | --- |
| **Memory 讀取路徑 (Recall)** | lane | `src/penna/context/project.py:740`<br>`src/penna/runtime/loop.py:202` | 靜態 MEMORY.md 索引常駐系統提示；Turn 0 依 memory_recall 模式動態挑選相關主題。 |
| **Context 壓縮觸發與前處理** | lane | `src/penna/runtime/compaction.py:1060`<br>`src/penna/runtime/loop.py:582` | 連續 3 次摘要失敗觸發自動熔斷；壓縮前 6 秒搶救 pre_compact 記憶並跑 before_compact Hook。 |
| **3 階段壓縮管線 (Compaction Pipeline)** | lane | `src/penna/runtime/compaction.py:716`<br>`src/penna/context/precompute.py:428` | 子代理強制採 sync（略過 Stage 2 Sidecar）；每階段皆優先保護 KV Prefix Cache。 |
| **Memory 寫入與定期整併 (Extract & Consolidate)** | lane | `src/penna/context/memory_extract.py:624`<br>`src/penna/context/memory.py:986` | project store 採 CAS SHA-256 防衝突與 Prompt Injection 攔截；啟動時達門檻執行跨程序整併。 |
| **MEMORY.md 靜態索引** | node | `src/penna/context/memory.py:287`<br>`src/penna/context/memory.py:946` | — |
| **memory_recall<br>模式？** | node | `src/penna/runtime/loop.py:202` | — |
| **動態挑選相關主題記憶** | node | `src/penna/runtime/loop.py:222`<br>`src/penna/context/memory.py:1408` | — |
| **注入 Turn 0 使用者訊息** | node | `src/penna/runtime/loop.py:322`<br>`src/penna/context/memory.py:1491` | — |
| **觸發壓縮檢查** | node | `src/penna/runtime/loop.py:818`<br>`src/penna/runtime/loop.py:582` | — |
| **自動熔斷停用？<br>（連敗 3 次）** | node | `src/penna/runtime/compaction.py:689` | — |
| **壓縮前記憶搶救與 Hook** | node | `src/penna/runtime/compaction.py:1080` | — |
| **略過自動壓縮** | node | `src/penna/runtime/compaction.py:1100` | — |
| **Stage 1：ToolOutputClearer** | node | `src/penna/runtime/compaction.py:716`<br>`src/penna/context/compact.py:777` | — |
| **Stage 2：SidecarSummarizer** | node | `src/penna/runtime/compaction.py:792`<br>`src/penna/context/precompute.py:428` | — |
| **Stage 3：LLMSummarizer** | node | `src/penna/runtime/compaction.py:841`<br>`src/penna/runtime/compaction.py:951` | — |
| **Refill Thrash<br>連續 ≥ 3 次？** | node | `src/penna/runtime/compaction.py:1032` | 壓完 4 則訊息內又爆滿連 3 次即以 TerminalError 止損；正常則 session.replace() 並跑 after_compact。 |
| **自動記憶萃取觸發** | node | `src/penna/context/memory_extract.py:661`<br>`src/penna/context/memory_extract.py:729` | — |
| **背景 Worker 合併與 CAS 寫入** | node | `src/penna/context/memory_extract.py:751`<br>`src/penna/context/memory.py:986` | — |
| **啟動期定期整併 (Consolidation)** | node | `src/penna/cli/app.py:311`<br>`src/penna/context/memory_extract.py:1103` | — |
| **寫入完成並通知下輪** | node | `src/penna/runtime/loop.py:322` | — |
| **pre_compact 觸發搶救萃取** | edge | `src/penna/runtime/compaction.py:1080` | — |
