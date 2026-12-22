# Subagent 啟動效能與記憶體用量調查

> **歸檔來源**：原 `.scratch/subagent-startup-perf/investigation.md`（已併入 `docs/research/` 作為後續優化依據）

## 目標與範圍

以唯讀方式調查 Penna 啟動 subagent 的效能瓶頸與記憶體用量，不修改專案程式碼。

## 摘要結論

Subagent 在純 Python 記憶體層的啟動極快且輕量，真正的主瓶頸在 `WorktreeManager` 的重複 `git` 子行程呼叫（measured）。

| 項目 | 中位數 | 最小值 | 最大值 | 樣本數 | 備註 |
| --- | ---: | ---: | ---: | ---: | --- |
| `spawn_child(inherit_static_prefix=True)` | `0.030 ms` | `0.029 ms` | `0.114 ms` | 20 | 純 Python 物件建立 |
| `spawn_child(inherit_static_prefix=False)` | `0.026 ms` | `0.026 ms` | `0.030 ms` | 20 | 僅建立物件，尚未組 prompt |
| `spawn_child` + `main_request()` (`inherit=True`) | `0.052 ms` | `0.051 ms` | `0.069 ms` | 20 | 繼承父層靜態前綴 |
| `spawn_child` + `main_request()` (`inherit=False`) | `0.728 ms` | `0.691 ms` | `0.843 ms` | 20 | 需重組 `ProjectContext.section_texts()` |
| `WorktreeManager.is_git()` | `52.7 ms` | `50.8 ms` | `56.0 ms` | 5 | 執行 2 次 `git rev-parse` |
| `WorktreeManager.main_dirty()` | `84.1 ms` | `79.9 ms` | `84.4 ms` | 5 | 執行 2 次 `git rev-parse` + 1 次 `git status` |

### 記憶體用量（`tracemalloc`，20 個存活 subagent）

- **`inherit_static_prefix=True`**：總計 `198.3 KiB`（約 `9.9 KiB/child`），峰值 `227.3 KiB`。
  - `src/penna/runtime/agent/agent.py`：`41.5 KiB`
  - `src/penna/context/session.py`：`34.5 KiB`
  - `src/penna/runtime/agent/config.py`：`30.6 KiB`
  - `threading.py`（鎖物件）：`18.4 KiB`
- **`inherit_static_prefix=False`**：總計 `611.0 KiB`（約 `30.6 KiB/child`），峰值 `640.1 KiB`。
  - 多出約 `20.7 KiB/child`，主要來自重複組裝 `src/penna/context/project.py`（`331 KiB`）與 `src/penna/context/memory/store.py`（`73.6 KiB`）的字串區塊。

## 啟動路徑與瓶頸分析

1. **啟動編排**：`_run_subagent`（`src/penna/runtime/subagent/runner.py`）依序執行參數解析、配額記帳、`model_pool.dispatch_auxiliary` 取得模型與槽位預約。
2. **Worktree 前置檢查（主瓶頸）**：`_prepare_subagent_worktree` 在預設 `isolation="auto"` 下，透過 `asyncio.to_thread` 呼叫 `WorktreeManager.is_git()` 與 `main_dirty()`。
   - `WorktreeManager.toplevel()`（`src/penna/task/worktree.py`）沒有快取，每次都啟動 2 個 `git rev-parse` 子行程。
   - 單次 `isolation="auto"` 在 dirty repo（最終跳過 worktree）就會串行啟動 5 個 `git` 子行程，合計約 `137 ms`，超過純 Python 啟動時間的 2,600 倍。
   - 若 repo 乾淨而進入 `WorktreeManager.ensure()`，還會再串行執行多次 `toplevel()`、`worktree list`、`rev-parse` 與 `git worktree add`，累計超過 13 次 `git` 子行程（inferred）。
3. **子 Agent 衍生**：`Agent.spawn_child`（`src/penna/runtime/agent/agent.py`）透過 `derive()`（`src/penna/runtime/agent/config.py`）共享 `RuntimeServices`，並建立獨立的 `AgentScope`、`child_session` 與過濾後的 `ToolRegistry`。
4. **執行期記憶體上限**：`AgentRegistry`（`src/penna/runtime/subagent/registry.py`）以 `KEEP_FINISHED = 20` 與 `LOG_LIMIT = 400` 限制歷史紀錄，不會隨 session 無限成長。

## 注意事項與未量測項目

- **使用 worktree 會破壞靜態前綴繼承**：`Agent.spawn_child` 要求 `child_workdir == self.scope.workdir` 且 `child_window == self.window_tokens()` 才會繼承 `inherited_static_prefix`。啟用 worktree 或切換不同 context window 的模型時，會退回重建系統提示詞（多約 `0.68 ms` 與 `20.7 KiB/child`）。
- **未量測項目**：本次唯讀測試使用 `persist=False` 的記憶體 session，未量測 `persist=True` / Execution Trace 磁碟寫入、真實 `git worktree add` 耗時，以及遠端端點 `dispatch_auxiliary` 排隊時間。

## 後續建議（依效益排序）

1. **快取 `WorktreeManager.toplevel()` 並合併 `is_git()` / `main_dirty()` 檢查（最高效益）**
   將預設 `isolation="auto"` 的 `git` 子行程從 5 次降到 1 至 2 次，預期每次啟動省下約 80 至 100 ms（inferred）。
2. **補測磁碟與真實 worktree 建立開銷（選做）**
   在暫存 git repo 實測 `persist=True`、`Execution Trace` 寫入與 `git worktree add` 延遲。
3. **不對記憶體做微優化**
   每個 subagent 僅約 `9.9 KiB` 至 `30.6 KiB`，且已有 `KEEP_FINISHED = 20` 上限，目前不構成瓶頸。
