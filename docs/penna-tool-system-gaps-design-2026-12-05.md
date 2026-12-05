# penna 工具系統補強設計（2026-12-05）

目標：把 penna 的工具系統補到使用者列的九個模組（統一契約、註冊、標準管線、分層權限、延遲載入、輸出預算、狀態回寫）。取捨的依據是 penna 的定位：個人工具，連到地端 OpenAI 相容模型，上下文常常只有 32k 到 128k。

## 已有，不動

統一 `Tool` dataclass 與 `default_tools()` 註冊表；所有內建與 MCP 工具走 `runtime/executor.py` 同一條路；
PreToolUse（`before_tool`：拒絕、改判、改寫輸入、加上下文、停止）；六種權限模式（default、acceptEdits、plan、dontAsk、bypassPermissions、auto）與規則樣式 `Bash(git *)`、`Edit(src/**)`、`WebFetch(domain:x)`；
延遲載入（`<deferred-tools>` 只列名稱、ToolSearch 啟用 schema、MCP 預設延遲）；單一工具輸出上限 `max_output`（頭尾保留）；
前景子 agent 的權限詢問走父 agent 的回呼（等於規格的 bubble）；Edit 的讀後外部修改偵測、replace_all、唯一性檢查；Read 的行號、offset/limit、Office 與 PDF。

## 要做（第一級）

| # | 項目 | 做法 | 大小 |
|---|---|---|---|
| T1 | 參數 schema 驗證 | 新增純函式 `tools/schema.py: validate_args(schema, args) -> tuple[dict, list[str]]`：檢查 required、type（string/integer/number/boolean/array/object）、enum、array items 一層。對地端模型常見錯誤做寬鬆轉換：`"5"`→5、`"true"`→True、JSON 字串形式的陣列或物件→解析、單一值→`[值]`（schema 要 array 時）。轉換不了才算錯；錯誤訊息逐欄寫出期望型別與收到的值。取代 `executor.py` 目前只查 required 的那段 | M |
| T2 | 未載入的延遲工具 | 呼叫一個 `defer=True` 且尚未啟用的工具：參數通過 T1 → 照常執行並啟用它；不通過 → 錯誤訊息加「先用 ToolSearch `select:<名稱>` 載入完整 schema」 | S |
| T3 | 超大輸出一定落地 | 目前沒有 trace 時，超限輸出只有「the full output was not saved」。改成：沒有 trace 時寫到 `<workdir>/.agent/tool-results/<session-id>/<call-id>.txt`；模型看到的截斷標記一律帶路徑，並說明可用 Read 的 offset 讀取 | S |
| T4 | 對話層級的工具輸出總預算 | 新設定 `tool_result_budget`（預設：上下文視窗 token 數 × 30% × 每 token 約 3.5 字元；設定可蓋過）。每個工具批次結束後，若「仍保留原文的工具輸出」總字元超過預算，從最舊的開始換成佔位字（沿用 `clear_old_tool_outputs` 的佔位字與保護清單），一次清到預算的 60%，不是剛好低於預算。理由：清除會改動對話中段，地端引擎的前綴快取從那一點之後失效；一次多清一些，失效次數較少 | M |
| T5 | Read 自我截斷與目錄 | Read 不再被 `limit_output` 從中間切掉：依 `max_output` 只回傳完整的行，結尾註明「還有 N 行，用 offset=M 繼續」。Read 指向資料夾時回傳一層的目錄清單（名稱、資料夾加 `/`），不是錯誤 | S |
| T6 | Grep 分頁 | `head_limit=0` 表示不限（仍受 `max_output` 限制）；新增 `offset`；`PRUNE_DIRS` 補上 `.bzr`、`.jj`、`.sl` | S |
| T7 | Edit 引號正規化 | 找不到 `old_string` 時，把彎引號（‘ ’ “ ”）視同直引號再比對一次；命中時用檔案裡的原字元替換 | S |
| T8 | Hook 補強 | 新 hook 事件 `on_permission_denied`（payload：tool_name、tool_input、reason）；`after_tool` 可回傳 `updatedOutput` 改寫輸出（只對 MCP 工具生效，內建工具忽略並記一行警告） | S |
| T9 | 規則來源 | `Rule` 加 `source`（managed、user、project、local、cli、session）；`/permissions` 顯示來源；被規則拒絕時訊息帶來源 | S |

## 不做（有理由）

| 項目 | 理由 |
|---|---|
| `contextModifier`、`newMessages` 結果型別 | 重構 `ToolOutput`、執行器、迴圈，大；penna 目前的模式切換與工作目錄變更經由 agent 狀態，沒有實際問題 |
| 背景子 agent 的 bubble | 背景子 agent 刻意不詢問、改在報告寫出卡點；前景已有 |
| 兩階段分類器 | auto 模式已有分類器與 guarded 排除；兩階段在地端模型上多一次呼叫 |
| 影像結果、Read 讀影像與 notebook | 需要模型端的視覺支援；常見地端模型沒有 |
| sed 預覽、Bash stdout 影像偵測、Bash AST | `bash_policy.py` 已封存 |
| 舊名稱別名、功能旗標、abort 物件 | 沒有觀察到的需求 |
| 凍結系統提示 | 和記憶系統的索引更新互相影響，留到記憶系統 B 段一起設計 |

## 交付順序（每項一個 commit、bump 版本、`scripts/verify.py`）

T1+T2 → T3 → T5 → T6 → T7 → T4 → T8 → T9。T4 放後面，因為它會改動對話內容，最需要先有其他項目的測試護欄。

## 查證後的修訂（advisor 審查後）

- **T4 取消**：`runtime/loop.py` 的 `_compact` 在估計上下文 ≥ `clear_at`（視窗 × `compact_clear_ratio`）時已經清掉較舊的工具輸出。再加一個字元預算會讓同一份狀態有兩個擁有者。
- **T3 取消**：`Session.trace` 只有在 `persist=False` 時是 None，這是刻意不存檔的狀態，不能另外寫檔。
- **T1 有兩個解析點**：串流中提早啟動的唯讀呼叫走 `_strict_args`（`executor.py:178`），其餘在 `_finish` 走 `repair_tool_json` 加 required 檢查。兩處都呼叫同一個 `validate_args`；`_strict_args` 遇到需要轉換或有錯誤時回傳 None，交給 `_finish`。
- **T1 不能弄壞 MCP 工具**：MCP schema 是任意 JSON Schema（`anyOf`、`$ref`、`type` 為清單、nullable）。看不懂的結構一律放行，只拒絕明確不符的型別。先讀 `model/client.py` 的 `repair_tool_json`，不重複它已做的修補。Python 的 `True` 是 `int`，integer 檢查要排除 bool。
- **T5 確認成立**：Read 預設 2000 行，但 `max_output` 預設 30000 字元，長檔案會被 `limit_output` 從中間切掉。
- **T9 最後做**：`permission/engine.py` 同時被三個分支修改。若規則有去重或用相等比較，`source` 欄位要設 `compare=False`。
- **每一項先在原始碼確認「缺少」屬實**；已經有的不重做，在報告裡列出。

最終範圍：T1+T2 → T5 → T6 → T7 → T8 → T9。
