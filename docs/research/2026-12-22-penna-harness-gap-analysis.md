ds# Penna 架構差距分析與反過度工程評估（SWE Harness 藍圖對照）

> **日期**：2026-12-22  
> **定位**：研究與架構評估筆記（**非**已定案 ADR；所有候選改動皆須先通過觸發門檻與 `Harness Lift` 實測，避免過度工程）  
> **前置研究**：[2026-12-22-swe-agent-harness-problem-solving.md](2026-12-22-swe-agent-harness-problem-solving.md)

---

## 1. 評估原則：反過度工程（Anti-Over-Engineering Guardrails）

Penna 現有架構在 Level 1–2（ACI、上下文壓縮、子代理隔離、三層迴圈防護）已具備極高成熟度。為避免盲目追逐論文機制而增加維護複雜度與延遲，任何後續強化均須遵守三條門檻：

1. **先測 `Harness Lift`，再寫正式架構**：所有新機制必須先以最小實驗在 `benchmarks/`（`Live Harness Benchmark` / `Peer Harness Comparison`）證明可量化的通過率或 Token 效率提升，否則不併入主幹。
2. **可剝離（Peelable）優先**：比照 [loop_guard.py](../../src/penna/runtime/core/loop_guard.py) 的三層可剝離設計，任何針對弱模型補強的護欄都必須能透過設定關閉，隨底層模型能力提升而無痛退役。
3. **優先組合現有積木，不另起爐灶**：Penna 已內建 `Checkpoint`、`Worktree Isolation`、`Subagent`、`Lifecycle Hooks` 與 `PermissionEngine`，新能力應盡量作為薄編排層或預設 Hook／規則組合，避免新增重型子系統。

---

## 2. Penna 現況對照四層藍圖矩陣

| 藍圖層級 | 現況成熟度 | Penna 已有能力（實作位置） | 觀察到的差距（Gap） |
| :--- | :---: | :--- | :--- |
| **Level 1：ACI 與防呆** | **~90%** | 結構化 `Read`/`Edit`（[tools/files/](../../src/penna/tools/files/)）、權限前 `validate_args`、Git 臨時索引 [checkpoint.py](../../src/penna/permission/checkpoint.py)、可配置 [checks.py](../../src/penna/runtime/core/checks.py) | `postEditChecks` 屬事後回饋且需手動配置；尚無零設定的寫入前語法攔截（如 Python `ast.parse`） |
| **Level 2：上下文與防卡死** | **~95%** | 三階段壓縮 + Sidecar 預計算 + Context Pointer + File Rehydration（[compaction.py](../../src/penna/runtime/core/compaction.py)、[precompute.py](../../src/penna/context/precompute.py)）、Frozen System Prefix、Subagent 隔離與 Partial Handoff（[runner.py](../../src/penna/runtime/subagent/runner.py)）、三層 [loop_guard.py](../../src/penna/runtime/core/loop_guard.py) | [symbols.py](../../src/penna/tools/symbols.py) 尚未建立跨檔依賴圖 PageRank 排序；`LoopGuard` 尚未與 `Checkpoint` 串接自動回溯 |
| **Level 3：驗證與防作弊閉環** | **~45%** | 6 模式 [engine.py](../../src/penna/permission/engine.py)、OS [sandbox.py](../../src/penna/sandbox/sandbox.py)、13 事件 [hooks.py](../../src/penna/runtime/core/hooks.py)、`Task` DAG（[task/store.py](../../src/penna/task/store.py)） | 缺一等公民的 Fail-to-Pass 重現測試閘門、修 Bug 模式下的測試目錄防竄改鎖（Read-Only Test Harness）、任務內 Reflexion 筆記 |
| **Level 4：推理期算力擴展** | **~15%** | 底層積木齊全：[worktree.py](../../src/penna/task/worktree.py)、[slots.py](../../src/penna/runtime/subagent/slots.py)、[pool.py](../../src/penna/model/pool.py)、[recorder.py](../../src/penna/trace/recorder.py) | 尚未組裝多路 Best-of-N 平行修補篩選或 MCTS 狀態樹搜尋 |

---

## 3. 候選演進項目：觸發條件與明確不做（Non-Goals）

### 候選 P0：卡死自動回溯與輕量語法預檢
- **構想**：
  1. 在 `LoopGuard` 偵測到連續無進展或乒乓震盪時，提供可選的「回溯至最近乾淨 `Checkpoint` + 注入結構化失敗反思」恢復動作，而非僅警告或中止。
  2. 在 `Edit` 流程提供可關閉的零設定語法預檢（優先支援 Python `ast.parse`），語法壞掉直接拒絕寫入。
- **何時才值得做（Trigger Signal）**：在 `Execution Trace` 或 `Live Harness Benchmark` 事後檢視中，發現 >10% 的失敗案例源於「語法改壞後陷入連環除錯」或「LoopGuard 觸發後仍在同一份髒程式碼上原地打轉」。
- **明確不做（Non-Goals）**：不內建多語言外部 Linter 下載器；不取代既有的 `postEditChecks` 專案自訂檢查。

### 候選 P1：修 Bug 驗證模式（防 Test Hacking + Fail-to-Pass）
- **構想**：利用既有 `PermissionEngine` 與 `Lifecycle Hooks`，提供一種可選的「修 Bug 驗證預設組」——唯讀鎖定既有 `tests/` 目錄防止模型弱化斷言，並要求先驗證重現測試在原狀態下確實 Fail。
- **何時才值得做（Trigger Signal）**：在實機除錯或評測中實際觀察到模型擅自修改既有測試或跳過重現步驟導致假通過。
- **明確不做（Non-Goals）**：不修改既有 6 模式權限模型核心；不將此模式設為一般開發（需要正常改寫測試）的預設值。

### 候選 P2：Worktree 平行 Best-of-N 補丁篩選
- **構想**：在現有 `task/worktree.py` + `runtime/subagent/` 之上，提供選用的高算力解題編排（平行跑 $N$ 個隔離 Worktree 候選修補 → 以確定性測試套件過濾 → 擇優合併）。
- **何時才值得做（Trigger Signal）**：當單軌代理在困難任務上已達模型能力瓶頸，且使用者明確願意為高價值任務支付 $N\times$ Token 成本時。
- **明確不做（Non-Goals）**：**現階段明確不做完整 MCTS（SWE-Search 式 Value Agent + Discriminator Agent）**——實作與調校複雜度過高、延遲過長，且在互動式終端機（TUI）場景下投資報酬率極低；也不重寫 `symbols.py` 引入重型 Tree-sitter C 擴充依賴，除非現行 `Grep`/`Glob` + `Explore` 子代理被證實成為大型 Repo 定位瓶頸。

---

## 4. 下一步建議

- 維持**只記錄、不動程式碼**，將上述觸發條件作為後續觀察 `Execution Trace` 與 `benchmarks/` 失敗案例的檢查清單。
- 若未來某項觸發條件被實測數據命中，再將該單一項目獨立升級為正式 ADR（`docs/adr/0010-*.md`）並設定可量化的驗收門檻。
