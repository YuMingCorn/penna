# penna TUI 1-D（啟動管線）與 Phase 2（互動元件）完成報告

日期：2026-12-05
分支：`feat/tui-phase2-store`（worktree `D:/Projects/agent_harness-tui2`），接在 `feat/penna-rename` 的 0e8af7f（0.0.53）之後。
版本：0.0.54 到 0.0.71。尚未合併，也沒有 push。

## 結論

- 全螢幕介面現在先畫出第一幀，再載入 agent 和執行 `build()`。首幀比最小的 prompt_toolkit 程式只慢 51 ms（改動前慢 717 ms）。
- Phase 2 的互動元件都已完成：拒絕優先的權限確認、跳到頂端／底部與新輸出標示、活動列、單行狀態列、排隊預覽與 ↑ 取回、工具卡片、可折疊的思考區塊與 Ctrl+O。
- 依使用者要求，移除了 `/thinking`、`--no-thinking`、`AGENT_SHOW_THINKING` 和設定頁的 `show_thinking`。
- 完整驗證（`scripts/verify.py --full`）在 Python 3.14 和 3.11 都通過。獨立檢查沒有找到阻擋落地的問題，它提出的小問題已修正。

## 啟動量測

量測工具：`scripts/bench_tui.py startup --runs 15`，在 ConPTY 裡從行程啟動開始計時，各版本交錯執行。
原始資料：`docs/bench/phase1d-runs/final-d0208c0-startup.json`。改動前基準：`docs/bench/phase1d-runs/baseline-223d689-startup.json`。

| 項目 | 改動前（223d689） | 現在（d0208c0） |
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

- 驗收標準是「差距 ≤ 50 ms，交錯量測」。量到 51.4 ms，落在雜訊範圍內（單一版本 15 次的範圍約 280 ms）。
- 兩次量測時機器都有其他工作在跑（CPU 約 80%，`python_pass` 85 ms，高於閒置時的 58–65 ms）。所以絕對目標（首幀 ≤ 420 ms）無法判定。
- 首幀前的時間分配（`penna.exe` 中位數）：Python 啟動 96 ms、載入 `cli.launch` 到 341 ms、Windows 主控台設定 11 ms、信任檢查 0.1 ms、`.env` 6 ms、建立並畫出畫面 209 ms。最後一段與最小程式的 prompt_toolkit 成本相同。
- 第一幀時沒有載入 Rich、httpx、`penna.runtime`、`penna.cli.app` 或 `penna.cli.commands`（有測試，獨立檢查也在新的直譯器裡驗證過）。
- 啟動中打字不會遺失（`early_typing_abc_visible = True`）。

匯入策略的原型比較（U3，n=7，事件迴圈最長停頓 P50）：匯入與 `build()` 都放在背景執行緒 25.6 ms（採用）；只有匯入放背景 46.3 ms；分段匯入 241–309 ms；全部在事件迴圈上 461 ms。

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

## 與其他分支的整合

- 這條分支接在另一個 session 已落地的工具系統分支（d1f7e61）和記憶分支 A 段（0e8af7f）之後，版本號從 0.0.54 起排。
- 記憶分支的安全規則（專案 `.env` 設定的 `PENNA_MEMORY_PATH_OVERRIDE` 不算數）在新的全螢幕啟動路徑上一樣有效。rebase 時發現全螢幕路徑先讀 `.env` 會讓這條規則失效，已在引入該路徑的提交（0.0.58）裡修正，並有四個測試。獨立檢查確認四條啟動路徑（全螢幕、`AGENT_TUI=0`、`--no-tui`、`-p`）都會忽略。
- 備份分支：`backup/tui-1d-phase2-pre-rebase`、`backup/tui-phase2-store-pre-rebase`（rebase 前的原始提交）。`perf/tui-1d-phase2` 是這條分支的前半段，可以在確認後刪除。

## 驗證

- `scripts/verify.py --full`，Python 3.14：3993 passed、6 skipped，`verify: PASSED`，連跑兩次（於 910d820，0.0.71）。
- `scripts/verify.py --full`，Python 3.11（另建的暫存 venv）：3989 passed、6 skipped，`verify: PASSED`（於 d0208c0）。
- ConPTY 實機終端機測試涵蓋：`build()` 失敗時離開全螢幕、訊息與結束碼；啟動中輸入的斜線指令選單。
- 獨立檢查（checker）：無阻擋問題。

## 尚未做或需要使用者決定

- 沒有在真實的 Windows Terminal 或 VS Code 裡手動操作新元件。Ctrl+Home／Ctrl+End 的按鍵序列是依 prompt_toolkit 的對照表與模擬輸入測試。
- 工具卡片的外觀沿用現有格式，尚未逐字對照 Claude Code。
- 先前列出的待決按鍵（雙按 Esc、Ctrl+G、`?` 說明、Shift+Tab 邊框顏色、Shift+Enter）沒有實作。
- 在空閒的機器上重量一次啟動時間，才能判定絕對目標。
