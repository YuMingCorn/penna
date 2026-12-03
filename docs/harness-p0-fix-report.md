# P0 修復回報（P0-1～P0-4 與 2.1-10）

日期：2026-12-04。依據 `docs/harness-architecture-review.md` 第 4 節的 P0 表格，以及使用者在 2026-12-03 拍板的決策。每一項都先寫重現問題的測試並確認失敗，才修改正式程式碼。沒有 commit。

## 結果總覽

| 項目 | 狀態 | 新增測試 | 實際結果 |
| --- | --- | --- | --- |
| P0-1 唯讀判定（含 2.1-10） | 完成 | `tests/test_p0_readonly_bypass.py` | 先紅（53 失敗）後綠 |
| P0-2 行程樹 | 完成（POSIX 只讀碼確認） | `tests/test_p0_process_tree.py` | 先紅（8 失敗）後綠 |
| P0-3 壓縮不失憶 | 完成 | `tests/test_p0_compaction_memory.py` | 先紅（8 失敗）後綠 |
| P0-4 任務認領與子 agent 寫入 | 完成 | `tests/test_p0_task_and_subagent.py` | 先紅（3 失敗）後綠 |

完整測試套件：1876 passed、3 skipped、1 failed。唯一的失敗是 `test_packaging_metadata.py::test_help_and_version_do_not_load_the_agent`：開工前的基準測試就失敗了（子行程輸出的 cp950／UTF-8 解碼錯誤），與 P0 無關。

另外請 sonnet checker 獨立審查。它找到 3 個問題與 1 個小缺口，都已經先補紅燈測試再修正（見各項「審查後補修」）。

## P0-1 唯讀判定（含 2.1-10）

修改檔案：`permission/bash_policy.py`、`permission/engine.py`、`tools/symbols.py`。

核心改法：

- `env`、`printenv` 移出唯讀清單。`env` 會執行後面的指令，`printenv` 會印出金鑰。
- 唯讀指令裡「會寫檔或執行其他程式」的選項，集中寫成一張依指令分類的表（`UNSAFE_OPTIONS`、`SUBCOMMAND_UNSAFE_OPTIONS`），並且設定運算元上限（`MAX_OPERANDS`：`uniq IN OUT`、`hostname NAME`）。帶到這些選項就降級為非唯讀：default 模式詢問，plan 模式拒絕。這張表只列每個唯讀指令有限的寫檔選項，不是對任意指令的黑名單。
- 無法靜態確認的語法一律降級，做法是 fail-closed：
  - 引號外的 `(`：子殼層、PowerShell 子運算式、`@()`。
  - 除了丟掉輸出（`>/dev/null`、`2>$null`，Windows 上加 `nul`）與合併 fd（`2>&1`）之外的所有 `>`。
  - `&&` 以外的 `&`，包括 `ls & rm x`、`|&`。
- 「一律允許」不再能透過 `env` 包裝替 `rm` 這類指令產生規則。`env` 後面每個可能是指令的詞都會檢查；`env` 帶選項時只記住整段原文，不給前綴。修這一項時另外發現一個更嚴重的問題：`env NODE_ENV=test npm run build` 原本會建議 `Bash(env:*)`，這條規則之後會放行任何 `env ...`。這個問題也一起修掉了。
- 2.1-10：SymbolOutline 與 RepoMap 拿掉 `auto_allow`，改為照一般讀取的規則判斷：工作區外的路徑要詢問。

審查後補修：

- `env -u X rm x` 會讓 `X` 看起來像指令名稱。已修正。
- `less +!cmd` 與 `git diff/log --ext-diff` 已降級為非唯讀。
- `>nul` 只在 Windows 上算安全；POSIX 上它會建立一個名為 `nul` 的檔案。

取捨：表格比審查報告列的項目多了 `date -s`、`hostname NAME`、`file -C`、`less -o/+`、`sort --compress-program`、`git grep -O`、`go env -w`。這幾個都是唯讀指令的寫入或執行選項，屬於同一類問題。

## P0-2 行程樹

修改檔案：`tools/shell.py`、`tools/bash.py`、`runtime/checks.py`、`runtime/hooks.py`、`cli/app.py`。

核心改法：

- `spawn()` 改建在 `spawn_tree()` 上，回傳 `(行程, 行程樹)`。新增共用的 `collect()`，負責寫 stdin、邊跑邊收輸出、處理逾時，並且結束時一律收掉整棵行程樹。前景 Bash、編輯後檢查與 command hook 都改用它。
- 不能用 `proc.wait()` 判斷 shell 已結束：Python 3.12 起它要等所有管線關閉才返回。所以改為輪詢 `returncode`。shell 結束後最多再等 1 秒讓管線關閉；還沒關，就收掉整棵樹，並在輸出後面加一行說明。
- 背景工作的 `Job` 帶著行程樹。KillShell 在 shell 已結束時也能殺掉孫行程。`shutdown()` 最多等待 0.4 秒，之後取消剩下的讀取工作。
- Windows 上有 Job Object 時，`ProcessTree.kill()` 只結束 job，不再跑同步的 `taskkill`，免得卡住事件迴圈。
- Python hook 加上逾時（`HookManager.add(timeout=...)`）：
  - 非同步函式用 `wait_for`。
  - 同步函式改在 daemon 執行緒執行，卡住時會被放棄，也不會擋住行程結束。
  - 編輯後檢查的 hook 逾時取最長的檢查時間再加上收尾時間。

實測結果（Windows）：

| 情境 | 結果 |
| --- | --- |
| 前景指令留下握著管線的孫行程 | 約 1.2 秒返回，孫行程已結束（修改前要等到逾時 30 秒） |
| `JobManager.shutdown()` | 不到 1 秒返回 |
| 卡住的同步 Python hook（`timeout=1`） | 約 1.2 秒放棄，子行程正常結束 |
| 測試結束後的孤兒行程 | 系統行程清單裡沒有殘留的 sleeper 行程 |

行為變更：

- 前景 Bash 結束時，會一併結束它留在背景的行程（例如 `cmd &`）。工具說明已經寫明，並提示長時間執行的程式改用 `run_in_background`。
- 同步的 Python hook 現在不在事件迴圈執行緒上執行。依賴事件迴圈的同步 hook 會受影響；目前內建的兩個 hook（任務提醒、編輯後檢查）都不受影響。

POSIX：只讀碼確認。在 WSL 實測需要下載 pip，系統拒絕了這個動作，所以沒有執行。

## P0-3 壓縮不失憶

修改檔案：`context/compact.py`、`runtime/loop.py`（`_compact`）。

核心改法：

- `select_recent_tail`：仍然優先保留最近幾則 user 請求的完整內容。放不進預算，或只有一則 user 訊息的長任務時，改從「發出工具呼叫的 assistant」處切段，保留放得進預算的最多輪。純文字的一問一答不改變行為。
- 溢位時的處理：
  - 先把過長的訊息截成頭尾（`shorten_message`）。
  - 尾段照樣保留，但預算較小。
  - 要摘要的內容用 `shrink_for_summary` 縮到預算內：先截頭尾，再從最舊的輪次開始丟，並換成一行說明。
- 摘要失敗時，最近幾輪仍在。
- 摘要標頭寫出對話存檔與 trace 目錄的路徑。
- 任何切法都不拆散 tool_calls 與工具結果的配對。checker 用 3000 組隨機對話模糊測試，沒有找到反例。

既有測試的調整：`test_compact.py` 的一個測試原本鎖定「只有一則 user 訊息時壓縮後一輪都不留」，這正是 P0-3 要修的行為。已改成預期保留最近一輪。

## P0-4 任務認領與子 agent 寫入

修改檔案：`task/store.py`、`tools/base.py`、`runtime/executor.py`、`task/subagent.py`。

核心改法：

- `TaskStore.update`：別人正在做、而且程序還活著的任務，只要結果仍是 in_progress，就不能換持有者，也不能重新認領，帶 `owner` 參數也一樣。下面三種情況仍然可以：
  - 把任務放回待辦並改派。
  - 標成完成。
  - 持有者自己交棒給別人。

  原本兩個重複的檢查合併成一個。
- 審查後補修：非持有者帶 `owner=<目前持有者>` 認領，也會被拒絕。否則持有者的行程紀錄會被換成呼叫者的。
- `Tool` 新增 `changes_files_fn` 與 `changes_files()`，用來判斷「這次呼叫可能改到檔案，執行前要拍檢查點」。Agent 工具在不是 plan 模式時回傳 True。所以子 agent 寫入的檔案可以用 `/rewind` 還原，而唯讀的 plan 子 agent 不會多拍檢查點。
- 依使用者決策 (b)，「子 agent 預設在 worktree 寫入」屬於 P2-4，這一輪沒有做。

## 其他

- 工作樹快照 `917ab23`（`git stash create`，在 P0-1 完成後建立），可用 `git diff 917ab23 -- agent_harness` 查看 P0-2 之後的修改。
- 本輪期間，`.agent/skills/verify-giga/` 有檔案被另一個工作階段修改。這些檔案和本輪的修改沒有重疊。
