# 下次工作待辦與改善方向（已審計整理）

> **更新時間**：2026-12-22  
> **來源**：整併原 `.scratch/harness-benchmark/TODO.md`、`.scratch/subagent-startup-perf/investigation.md`（現為 [2026-12-22-subagent-startup-perf.md](2026-12-22-subagent-startup-perf.md)），以及 [2026-12-22-penna-harness-gap-analysis.md](2026-12-22-penna-harness-gap-analysis.md) 的觸發條件清單。  
> **已排除的過時項目**：原 2026-12-19 待辦中的「整理並分批 Commit 工作樹變更」、`/btw`、`memory_cmd.py`、拆分 `screen/` 與 `plugins/`、ADR 0020 能力協商皆已合併完成，不再重複列出。

---

## P1 — 高確定性、可直接執行

### 1. 快取 `WorktreeManager.toplevel()` 並合併 `is_git()` / `main_dirty()`
- **依據**：[2026-12-22-subagent-startup-perf.md](2026-12-22-subagent-startup-perf.md) 實測，單次 `isolation="auto"` 在 dirty repo 串行啟動 5 個 `git` 子行程（~137 ms），超過純 Python subagent 啟動（0.03 ms）的 2,600 倍。
- **改善方向**：在 `src/penna/task/worktree.py` 快取 `toplevel()` 結果，並提供單次合併查詢（取代 `is_git()` + `main_dirty()` 分開呼叫），將 `git` 子行程從 5 次降到 1–2 次。
- **預期效益**：每次 subagent 啟動省下 ~80–100 ms（inferred）。

### 2. 跑 Harbor Terminal-Bench 2.0 Stage 1（15 題 `Penna` vs `Terminus-2`）
- **依據**：原 `.scratch/harness-benchmark/TODO.md`；環境已就緒（Docker 29.10.2、Harbor 0.30.0、`host_proxy.py` 已驗證）。
- **指令**：
  ```powershell
  .\benchmarks\harbor\run_harbor.ps1 -Stage 1
  harbor view benchmarks/harbor/jobs
  ```
- **用途**：同時作為 `2026-12-22-penna-harness-gap-analysis.md` 候選 P0/P1/P2 的真實失敗案例觀測來源。

---

## P2 — 長時間評測與次要效能收尾

### 3. 跑 Harbor Terminal-Bench 2.0 Stage 2（全量 89 題）
- **指令**：`.\benchmarks\harbor\run_harbor.ps1 -Stage 2`（單卡 1-slot 預估 15–30 小時，適合過夜搭配 `/goal`）。

### 4. `penna.tools/__init__.py` 與 `runtime.agent.defs` 殘餘冷啟動鏈（選做）
- **依據**：Wave 2 實測 `penna.tools.files.search` 仍為父套件 `penna.tools/__init__.py` 支付 ~100 ms（急切載入 `tools.base` / `asyncio`）；`runtime.agent.defs` 仍經由 `context.project -> context.memory.store -> model.client` 間接拉入 `httpx`。
- **改善方向**：視需要將 `penna.tools/__init__.py` 改為靜態延遲 barrel，或切斷 `memory/store.py` 頂層對 `model.client` 的急切依賴。

---

## P3 — 觸發式候選（未命中門檻前不動程式碼）

詳見 [2026-12-22-penna-harness-gap-analysis.md](2026-12-22-penna-harness-gap-analysis.md)，須先從 Harbor / Execution Trace 實測證據命中觸發條件才立項為 ADR：

- **P0 卡死自動回溯與輕量語法預檢**：>10% 失敗案例源於語法改壞連環除錯，或 `LoopGuard` 觸發後仍在髒程式碼原地打轉。
- **P1 修 Bug 驗證模式（Read-Only `tests/` + Fail-to-Pass）**：實測觀察到模型擅自修改既有測試或跳過重現步驟導致假通過。
- **P2 Worktree 平行 Best-of-N 補丁篩選**：單軌代理達模型能力瓶頸且願意支付 $N\times$ Token 成本。
