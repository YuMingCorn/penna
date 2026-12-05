# penna TUI 1-D（啟動管線）與 Phase 2（互動元件）完成報告

日期：2026-12-05
分支：`feat/tui-phase2-store`（worktree `D:/Projects/agent_harness-tui2`），接在 `feat/penna-rename` 的 0e8af7f（0.0.53）之後。
版本：0.0.54 到 0.0.72。尚未合併，也沒有 push。

## 結論

- 全螢幕介面現在先畫出第一幀，再載入 agent 和執行 `build()`。首幀比最小的 prompt_toolkit 程式慢 51–90 ms（三次量測，中位數 59 ms；改動前慢 717 ms）。**「差距 ≤ 50 ms」的目標沒有達到**，差 1–40 ms，見下方「未達標的原因」。
- Phase 2 的互動元件都已完成：拒絕優先的權限確認、跳到頂端／底部與新輸出標示、活動列、單行狀態列、排隊預覽與 ↑ 取回、工具卡片、可折疊的思考區塊與 Ctrl+O。
- 依使用者要求，移除了 `/thinking`、`--no-thinking`、`AGENT_SHOW_THINKING` 和設定頁的 `show_thinking`。
- 完整驗證（`scripts/verify.py --full`）在 Python 3.14 和 3.11 都通過。獨立檢查沒有找到阻擋落地的問題，它提出的小問題已修正。
- 在真實終端機（ConPTY）裡跑真正的 `penna.exe` 搭配假模型伺服器，七個情境都通過；過程中找到的「排隊中的輸入提早出現在對話紀錄」問題已在 0.0.72 修正。

## 啟動量測

量測工具：`scripts/bench_tui.py startup --runs 15`，在 ConPTY 裡從行程啟動開始計時，各版本交錯執行。
原始資料：`docs/bench/phase1d-runs/final-d0208c0-startup.json`（第 1 次）、`final-08148f9-startup-2.json`、`final-08148f9-startup-3.json`。改動前基準：`docs/bench/phase1d-runs/baseline-223d689-startup.json`。

| 項目 | 改動前（223d689） | 現在（d0208c0，第 1 次） |
|---|---|---|
| 最小 prompt_toolkit 程式首幀 P50 | 608 ms | 525 ms |
| `penna.exe` 首幀 P50 | 1326 ms | 576 ms |
| 差距（penna − 最小程式） | 717 ms | 51.4 ms |
| `penna.exe (trust.json)` 首幀 P50 | 1342 ms | 599 ms |
| `penna.exe (scan)` 首幀 P50 | 1209 ms | 562 ms |
| `build()` 完成 P50（`penna.exe`） | 在首幀之前（首幀要等它） | 968 ms（首幀之後，在背景執行緒） |
| 首幀後事件迴圈最長停頓 | 無資料 | 26.6 ms |
| `penna.exe --version` P50 | 316 ms | 127 ms |
| `python -I -c pass` P50（機器負載指標） | 79 ms | 85 ms |

說明：

- 驗收標準是「差距 ≤ 50 ms，交錯量測」。三次量測（每次每個版本 15 次）的差距是 51.4、90.4、58.8 ms，中位數 58.8 ms：**未達標**。第 3 次機器較空（`python_pass` 71 ms），最小程式 342 ms、`penna.exe` 401 ms。各版本最快一次的差距是 63、59、42 ms。
- 兩次量測時機器都有其他工作在跑（CPU 約 80%，`python_pass` 85 ms，高於閒置時的 58–65 ms）。所以絕對目標（首幀 ≤ 420 ms）無法判定。
- 首幀前的時間分配（`penna.exe` 中位數）：Python 啟動 96 ms、載入 `cli.launch` 到 341 ms、Windows 主控台設定 11 ms、信任檢查 0.1 ms、`.env` 6 ms、建立並畫出畫面 209 ms。最後一段與最小程式的 prompt_toolkit 成本相同。
- 第一幀時沒有載入 Rich、httpx、`penna.runtime`、`penna.cli.app` 或 `penna.cli.commands`（有測試，獨立檢查也在新的直譯器裡驗證過）。
- 啟動中打字不會遺失（`early_typing_abc_visible = True`）。

未達標的原因（推論自檢查點中位數）：差距由第一幀前的固定工作組成，`penna.exe` 啟動器比 `python` 多約 11 ms，載入 `penna.cli` 套件約 13 ms，Windows 主控台設定約 11 ms，`.env` 讀取約 6 ms，信任檢查 0.1 ms。信任檢查與 `.env` 是使用者決定必須在第一幀前做的事。可以再省的部分合計約 15–20 ms，小於量測之間的波動（約 ±40 ms），所以沒有再做（原本考慮把 `.env` 讀取從設定模組拆出，只能省約 6 ms）。要判定是否真的超標，需要在空閒機器上重量。

匯入策略的原型比較（U3，n=7，事件迴圈最長停頓 P50）：匯入與 `build()` 都放在背景執行緒 25.6 ms（採用）；只有匯入放背景 46.3 ms；分段匯入 241–309 ms；全部在事件迴圈上 461 ms。

## 渲染量測（Phase 2 是否讓 Phase 1 變慢）

量測工具：`scripts/bench_tui.py render`（in-process）與 `conpty`，這條分支（08148f9）與改動前 trunk（0e8af7f）交錯各跑兩輪。
原始資料：`docs/bench/phase1d-runs/phase2-{head,base}-{render,conpty}-r{1,2}.json`。機器有其他工作在跑。

| 項目 | trunk 0e8af7f（兩輪） | 這條分支（兩輪） |
|---|---|---|
| 閒置 10 秒的幀數 | 0、0 | 0、0 |
| 串流時幀率（in-process） | 20.0、19.2 fps | 18.0、19.3 fps |
| 串流時每幀 render+flush P50（in-process） | 2.8、3.7 ms | 5.3、3.5 ms |
| 串流時每幀 render+flush P95（in-process） | 6.4、10.7 ms | 13.8、15.1 ms |
| 按鍵到畫面 P50／P95（in-process） | 11.9／15.9、12.3／18.7 ms | 12.9／23.2、12.5／22.1 ms |
| 按鍵到畫面 P50／P95（ConPTY） | 13.8／23.1、16.8／33.4 ms | 16.0／32.9、15.2／25.4 ms |

說明：閒置仍然不重畫，串流幀率與中位數延遲沒有明顯差異。這條分支的 P95 每幀時間與 in-process 按鍵延遲 P95 高約 4–7 ms，
ConPTY 的數字兩邊互有高低，落在雜訊內。可能原因是串流時活動列每秒重畫 5 次、狀態列多了幾個欄位（推測，未驗證）。

## 真實終端機驗證

在 ConPTY（120×40，pyte 模擬螢幕）裡執行真正的 `penna.exe --trust`，模型端是一個送出 SSE 串流的假伺服器（含思考內容、Read／Write 工具呼叫、慢速串流）。
腳本與每一步的畫面：`C:/Users/Corn/.claude/jobs/2c0e4f40/tmp/demo/`（暫存目錄，不在 repo 內）。

1. 啟動：第一幀只有分隔線與輸入框，接著出現歡迎框；分隔線、輸入框、狀態列的位置從頭到尾不變。通過。
2. 思考與工具卡片：`✻ 思考中… N 字` 字數遞增，結束變成 `✻ 思考 176 字（Ctrl+O 展開）`；Read 卡片從 `⎿ 執行中…` 變成結果，截斷行是 `… 另 56 行（共 4,079 字）（Ctrl+O 展開）`；活動列 `✳ 執行 Read… (3.2s · Ctrl-C 中斷)`；狀態列一行。通過。
3. Ctrl+O 展開，再按一次回到完全相同的收合畫面。通過。
4. 排隊預覽與 ↑ 取回：預覽與取回正常，取回的行沒有送給模型。發現排隊時對話紀錄提早出現 `> 那一行`，取回後仍留著；0.0.72 修正，修正後在同樣的實機腳本 19 項檢查全部通過。
5. 權限確認：`❯ [n] 拒絕` 排第一；剛出現時的 Enter 被忽略，0.8 秒後 Enter 拒絕，檔案沒有寫入。通過。
6. 串流中 PageUp：`↑ 第 14 / 86 行 · ↓ 有新輸出 · Ctrl+End 回到底部`，新內容進來時畫面停在原位；Ctrl+End 回到底部、標示清除。通過。
7. Ctrl-D：結束碼 0，完整對話紀錄印回主畫面。通過。

## 各單元

| 單元 | 版本 | 內容 |
|---|---|---|
| U0 | — | 壓測工具量測真實的信任路徑、`build()` 完成時間與首幀後停頓 |
| U1 | 0.0.54 | `--version` 快速路徑；啟動檢查點模組 `cli/bootstrap.py`（`PENNA_PROFILE_STARTUP=1` 印出表格） |
| U2 | 0.0.55 | `screen.py` 在第一幀前只載入 prompt_toolkit；指令清單與歷史可以事後接上 |
| U3 | 0.0.56–0.0.61 | 信任檢查與主控台設定移到 `cli/trust_gate.py`、`cli/launch.py`；先畫第一幀再匯入 `cli.app` 並在背景執行緒執行 `build()`；啟動中送出的行保留並依序處理、寫進歷史；啟動前按 Ctrl-C 結束碼 130；指令清單接上前不補全 |
| U6 | 0.0.62–0.0.63 | 輸入框上方預覽排隊中的輸入（`↳ 待送：…`、`↳ +N 則待送`、`↳ 待執行：/cmd`）；空輸入按 ↑ 取回最新一則 |
| U4 | 0.0.64 | 型別化、不可變的 `AppStateStore`（`cli/tui_state.py`）取代 `ReactiveStore`/`UIState`；`screen.ui`（`UiContext`）；請求結束時清空狀態（中斷的請求也一樣） |
| U5 | 0.0.65 | 權限確認把「拒絕」放第一並當預設（全螢幕、選單、`--no-tui` 文字模式） |
| U8 | 0.0.66 | Ctrl+Home／Ctrl+End；往上捲時有新輸出，分隔線顯示「↓ 有新輸出」；分隔線永遠一行 |
| U7 | 0.0.67–0.0.68 | 活動列 `✻ 回覆中… (12s · Ctrl-C 中斷)`（整個請求的總時間）；狀態列永遠一行，依序丟掉模式提示、token 細項、上次耗時；context 顏色依真實壓縮門檻（綠／黃／紅），`/usage`、`/status` 同一套 |
| U9 | 0.0.69–0.0.70 | 工具呼叫是原地更新的卡片（執行中／成功／失敗／已中斷）；思考收合成一行，Ctrl+O 展開或收合最近一個被截斷的項目，視線所在的行不移動；移除 `/thinking` 相關開關，舊設定鍵靜默忽略 |
| U10 | 0.0.71 | 獨立檢查的修正：請求摘要行的 context 顏色改用同一套門檻；補 Ctrl+O 在詢問與搜尋模式下的測試 |
| U6 修正 | 0.0.72 | 請求執行中送出的行只出現在預覽，真正用到時才進對話紀錄一次（注入、成為下一個提示、或排著的斜線指令執行時）；↑ 取回不留痕跡 |

## 與其他分支的整合

- 這條分支接在另一個 session 已落地的工具系統分支（d1f7e61）和記憶分支 A 段（0e8af7f）之後，版本號從 0.0.54 起排。
- 記憶分支的安全規則（專案 `.env` 設定的 `PENNA_MEMORY_PATH_OVERRIDE` 不算數）在新的全螢幕啟動路徑上一樣有效。rebase 時發現全螢幕路徑先讀 `.env` 會讓這條規則失效，已在引入該路徑的提交（0.0.58）裡修正，並有四個測試。獨立檢查確認四條啟動路徑（全螢幕、`AGENT_TUI=0`、`--no-tui`、`-p`）都會忽略。
- 備份分支：`backup/tui-1d-phase2-pre-rebase`、`backup/tui-phase2-store-pre-rebase`（rebase 前的原始提交）。`perf/tui-1d-phase2` 是這條分支的前半段，可以在確認後刪除。

## 驗證

- `scripts/verify.py --full`，Python 3.14：4004 passed、6 skipped，`verify: PASSED`（於 08148f9，0.0.72）。
- `scripts/verify.py --full`，Python 3.11（另建的暫存 venv）：3993 passed、6 skipped，`verify: PASSED`（於 77b3213，0.0.71；0.0.72 只在 3.14 上跑過完整驗證）。
- ConPTY 實機終端機測試涵蓋：`build()` 失敗時離開全螢幕、訊息與結束碼；啟動中輸入的斜線指令選單。
- 獨立檢查（checker）：整條分支（0105d19）、0.0.71 的修正、0.0.72 的修正各檢查一次，都沒有阻擋問題。

## 尚未做或需要使用者決定

- 沒有在真實的 Windows Terminal 或 VS Code 裡用手操作（ConPTY 腳本已跑過）。Ctrl+Home／Ctrl+End 在 VS Code 裡送出的序列沒有實測。
- 實機時看到、這次沒改的既有行為：狀態列的 `⏺ idle` 是任務清單摘要，請求執行中也顯示 idle；Write 卡片的路徑參數顯示雙反斜線並在檔名處截斷；拒絕後卡片顯示英文 `Permission denied (user)`。
- 既有限制（檢查時發現，非這次引入）：注入紀錄只顯示排隊行的前 80 字；由斜線指令啟動的請求期間排的斜線指令，要等下一個一般提示結束才執行；被取消的請求裡已注入的行沒有紀錄。
- 工具卡片的外觀沿用現有格式，尚未逐字對照 Claude Code。
- 先前列出的待決按鍵（雙按 Esc、Ctrl+G、`?` 說明、Shift+Tab 邊框顏色、Shift+Enter）沒有實作。
- 在空閒的機器上重量一次啟動時間，才能判定絕對目標。
