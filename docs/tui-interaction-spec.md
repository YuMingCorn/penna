# Penna TUI 互動規格書

狀態：已實作並通過驗證
基準架構：Penna 現有 Python + `prompt_toolkit` + `rich` 全螢幕 TUI（`src/penna/cli/`）與 `--no-tui` 行內後備模式
一級相容環境：Windows Terminal、tmux、SSH、80 欄窄終端視窗（含 CJK 全形字）
相關文件：`GLOSSARY.md`、`docs/adr/0001-async-subagents-with-queued-permissions.md`、`docs/adr/0009-unix-tui-panel-interaction-contract.md`、`docs/adr/0010-inline-turn-flow-and-single-queue-tui.md`、`docs/adr/0012-dedicated-exploration-tools-and-honest-tui-display.md`

---

## 1. 核心原則與可驗證效能標準

1. 隨時可打斷優先於完整跑完：輸入框永遠不鎖死，系統執行中仍可打字排隊，按 `Esc` 立即安全中止。
2. 預設摘要優先於完整輸出：工具輸出與思考過程預設摺疊，維持高訊噪比。
3. 行內上下文優先於全螢幕彈窗：回合內決策一律留在主對話流，低頻管理才進獨立面板。
4. 摩擦力分級優先於一律最快：唯讀操作零摩擦直跑，寫入與外部指令必先預覽影響再確認。
5. 空間穩定優先於動態重排：歷史輸出穩定往上捲，展開收合鎖定視窗頂端，不閃爍、不把使用者強制拉回底部。
6. 鍵盤單一迴圈優先於切換視窗與滑鼠：斜線指令、檔案引用、本機 Shell 都在同一輸入框靠前綴完成。

### 可驗證回饋標準
- 按鍵可見反應時間 <= 100 ms（含 `ESC_TIMEOUT_S = 0.05` 與 30 FPS 節流重繪）。
- 長時間執行狀態列必須持續顯示：spinner（200 ms 節拍）+ 具體動作動詞 + 經過秒數 + `Esc 中斷` 提示。
- 摺疊卡片必須顯示剩餘行數與展開快捷鍵提示：`… 另 N 行（共 M 字）（Ctrl+O 展開）`。

---

## 2. 畫面架構與互動邊界

### 2.1 行內對話流 vs ADR 0009 獨立面板
不採用常駐多欄切版。畫面交互嚴格二分：

| 類別 | 涵蓋介面 | 呈現方式 | 互動契約 |
|---|---|---|---|
| 回合內互動 | 權限確認、編輯前 diff 預覽、`AskUser` 單選／複選表單、`/` 指令補全、`@` 檔案補全、`!` Shell 執行、行內 `Rewind` 選單、待送佇列預覽 | 主對話流與輸入框上方行內呈現 | 單鍵快選、直接打字附理由、不切換主畫面 |
| 低頻管理與長文檢視 | `/model`、`NodeForm`、`/config`、`/jobs`、`PagerPanel`（子代理逐字稿與超大工具輸出） | 全螢幕獨立面板 | 嚴格沿用 `docs/adr/0009-unix-tui-panel-interaction-contract.md`（`j`/`k`/`g`/`G`、兩段式 `Enter`、`Esc`/`q` 單層退回、`y`/`n` 破壞性確認） |

### 2.2 焦點優先序（Focus Stack）
`MODAL > SEARCH > APPROVAL > REWIND > AUTOCOMPLETE > RUNNING > COMPOSER`

補充規則：
- 當 `COMPOSER` 存在非空草稿時，來自 **Background Subagent** 的 **Permission Queue** 請求不可搶佔焦點進入 `APPROVAL`（詳見第 5.2 節）。

---

## 3. 狀態 × 按鍵完整矩陣

### 3.1 主對話流按鍵表

| 按鍵 | `COMPOSER`（閒置輸入） | `RUNNING`（處理／串流中） | `APPROVAL`（行內權限確認） | `AUTOCOMPLETE`（補全選單） | `REWIND`（行內回溯選單） |
|---|---|---|---|---|---|
| `Enter` | 送出訊息或執行斜線／`!` 指令 | 排入單一佇列，於下個回合邊界注入（不中斷進行中工具） | 確認目前高亮選項（預設為 `1. 允許`） | 接受補全（`/` 直接送出，`@` 僅插入路徑） | 確認選中回合／範圍 |
| `Shift+Enter` / `Alt+Enter` / `Ctrl+J` / 行尾 `\`+`Enter` | 插入換行 | 插入換行 | — | 關閉補全並換行 | — |
| `Esc` | 關閉 `?` 快捷鍵說明；輸入框空白時連按兩下進入 `REWIND`；**永不清空已輸入草稿** | 立刻中斷目前串流與執行中工具，保留已產生內容與草稿 | 拒絕並中止目前回合（若在自由輸入理由模式，先退回選項列表） | 關閉補全選單，保留輸入文字 | 關閉回溯選單，保留輸入文字 |
| `Ctrl+C` | 有草稿：第一次清空草稿；空白：連按兩下離開（若有存活背景工作則顯示 `y` 確認） | 有草稿：清空草稿並提示再按一次中斷；空白：立刻中斷目前任務 | 拒絕並中止目前回合 | 關閉選單 | 取消回溯 |
| `Ctrl+D` | 有字：向後刪一字；空白：連按兩下離開（受背景工作離開防護約束） | 同左 | 取消 | — | 取消 |
| `↑` / `↓` | 空白：`↑` 歷史、`↓` 焦點進入底部 Agent 面板；多行：移游標 | 空白：`↑` 依序取回佇列中最後一筆訊息回輸入框編輯，無佇列則查歷史；多行：移游標 | 切換選項（下移到底進入自由輸入理由列） | 切換補全候選 | 切換歷史回合或回溯範圍 |
| `Shift+Tab` | 循環切換權限模式（`default` → `acceptEdits` → `plan`） | 同左 | — | — | — |
| `Ctrl+O` | 切換全域精簡／詳情檢視（展開或收合全部卡片，鎖定視窗頂端） | 同左 | 同左 | — | — |
| `Ctrl+T` | 顯示／隱藏任務清單 | 同左 | 同左 | — | — |
| `Ctrl+B` / `F4` | — | 將前景執行中的子代理或長指令轉入背景（`Ctrl+B` 僅輸入框空白時生效；tmux 可連按兩次 `Ctrl+B` 或單按 `F4`） | — | — | — |
| `Alt+A` | 展開待處理的 **Permission Queue**（若有） | 同左 | — | — | — |
| `F2` / `/select` | 切換終端機原生滑鼠選取模式 | 同左 | 同左 | — | — |
| `F3` / `/copy` | 複製最後一則助理回覆（原生剪貼簿或 OSC 52 / tmux passthrough） | 同左 | 同左 | — | — |
| `PgUp` / `PgDn` / `Ctrl+Home` / `Ctrl+End` | 捲動對話／回頂端／回底部 | 同左 | 同左（允許先向上捲動看上下文再決定） | — | — |
| `?` | 輸入框空白時開關兩欄快捷鍵說明 | 同左 | — | — | — |

### 3.2 行內編輯鍵與終端機相容契約（對齊 Claude Code）
- `Ctrl+A`：**還原為移至行首**（與 `Ctrl+E` 行尾、`Ctrl+U` 刪至行首、`Ctrl+K` 刪至行尾、`Ctrl+W` 刪前詞、`Ctrl+R` 歷史搜尋維持標準 Readline 一致性）。
- `Ctrl+Shift+A`：全選（僅於 Kitty 鍵盤協定或 xterm `modifyOtherKeys` 支援之終端生效；不再佔用 `Ctrl+A`）。
- 換行後備階梯：`Shift+Enter`（Kitty 協定／modifyOtherKeys 終端）→ `Alt+Enter` → `Ctrl+J` → 行尾 `\` 加 `Enter`。規格必須在 `?` 說明與空提示列清楚標示跨終端可用鍵。
- 背景化後備階梯：`Ctrl+B`（對齊 Claude Code，tmux 連按兩次）+ `F4`（單鍵免穿透）+ `/bg` 斜線指令。
- 功能鍵斜線後備：`F2` 對應 `/select`、`F3` 對應 `/copy`、`F4` 對應 `/bg`。
- **退場舊綁定**：移除 `Ctrl+Enter`、`Alt+S`（立即注入）與 `Ctrl+X Ctrl+S`（中斷並強送佇列），消除 tmux／SSH 下組合鍵退化與雙佇列心智負擔。

---

## 4. 輸入前綴與防洗版契約

| 前綴／動作 | 觸發條件 | 行為規範 |
|---|---|---|
| `/` | 行首輸入 `/` | 游標下方浮動顯示斜線指令與已載入 **Skill** 清單，附單行說明與模糊過濾；`Enter` 接受並執行。執行中輸入的斜線指令維持暫存於待執行清單，待回合結束後依序執行。 |
| `@` | 任意詞首輸入 `@` | 背景掃描專案檔案模糊補全（遵守 `read_denied` 過濾規則）；`Enter` 僅插入路徑不送出訊息。 |
| `!` | 行首輸入 `!` | 進入本機 Shell 快捷模式：提示符與輸入邊框切換為醒目警示色並顯示 `[Shell]` 標記。執行時走本機 Shell runner，即時串流輸出且支援 `Esc` 中斷。因屬使用者主動下達，**不經模型權限詢問也不受 Plan Mode 唯讀阻擋**；結束後將指令、退出碼與經密鑰遮罩且受字數上限裁切的 stdout／stderr，以明確的「使用者本機執行」標記注入對話上下文。 |
| 大段貼上 | BracketedPaste 超過 `PASTE_COLLAPSE_LINES`（預設 10 行）或 `PASTE_COLLAPSE_CHARS`（預設 1,000 字） | 輸入框內收合為單一佔位 `[貼上的文字 #N，共 L 行]`，送出時展開為原文；回顯對話與按 `↑` 取回時保持收合顯示，最多保留最近 20 段。 |

---

## 5. 摩擦力分級、行內確認與 AskUser

### 5.1 摩擦力邊界
- **零摩擦直跑**：工作區內唯讀工具（讀檔、搜尋、符號檢索）、經 `is_read_only_bash` 判定安全的唯讀指令、唯讀瀏覽器操作，以及 `tool.is_read_only(args)` 為真之工具。
- **刻意加摩擦**：任何檔案寫入／編輯、非唯讀或跨工作區 Bash 指令、受保護路徑（`.git`、`.penna` 非 worktrees/plans 區、`.env*`、`AGENTS.md`）、`git_merge` 及使用者層記憶寫入。

### 5.2 行內權限確認規範（修正現行盲按缺口）
在呈現選項之前，**必須先在對話流中輸出可審視的影響範圍**：
1. **Edit / Write 工具**：預先計算 unified diff，套用紅綠彩色高亮並顯示最多 `DIFF_PREVIEW_LINES = 12` 行；超過時標註 `… 另 N 行（Ctrl+O 展開完整 diff）`。新檔案顯示目標路徑與前 12 行內容預覽。
2. **Bash 工具**：完整顯示欲執行指令與工作目錄，不可截斷成單行 80 字。
3. **選項順序與預設焦點**：
   - `1. 允許`（預設焦點，搭配 0.5 秒 `CHOICE_GUARD_S` 防誤觸緩衝；按 `1`、`y` 或 `Enter` 確認）。
   - `2. 本專案／本次不再詢問`（僅在 `req.suggestion` 存在且非受保護規則時顯示；**永遠不可為預設焦點**；明確標註作用範圍為「本次對話」或「寫入 `.penna/settings.local.json`」）。
   - `3. 拒絕並說明改怎麼做 (Esc)`（按 `3`、`n` 或直接開始打字即輸入替代指示並讓回合繼續；按 `Esc` 或 `Ctrl+C` 則拒絕並立即中止目前回合）。

### 5.3 Background Subagent 權限佇列不搶焦點規則
- 來自 **Background Subagent** 的工具核准請求進入 **Permission Queue**，均附帶來源標記（例如 `[subagent-name]`）與相同之影響預覽。
- **若輸入框目前有未送出草稿**：絕不搶佔鍵盤焦點；改在狀態列第一優先區與輸入分隔線顯示高對比提示 `⚠ 待核准 N 件（清空輸入或按 Alt+A 處理）`。
- **展開時機**：輸入框清空（送出或清空草稿）後自動展開佇列第一筆，或使用者隨時按 `Alt+A`（保留草稿）主動開啟行內確認；取消單筆背景核准（`Esc`）僅拒絕該背景請求，不中斷前景主對話（維持 `interrupt_on_cancel=False`）。

### 5.4 AskUser 互動表單
沿用現行 `src/penna/cli/ask_form.py` 與 `src/penna/tools/ask_user.py`：
- 支援單次 1–4 題、每題 0–4 選項、單選與 `multi_select: true` 複數勾選（`[ ]` / `[✔]`，`Space` / `Enter` / 數字鍵切換）、任意自由輸入列、多題 Tab 導覽與送出前確認頁。
- 確認規則：`Esc` 略過目前題目、`Ctrl+C` 取消整份表單。

---

## 6. 執行中排隊、打斷與統一回溯（Rewind）

### 6.1 單一佇列模型
- 執行中輸入文字按 `Enter`：訊息加入單一回合佇列，輸入框上方顯示 `↳ 待送：<摘要>`（最多顯示 2 行，超過顯示 `↳ +N 則待送`）。
- 注入時機：等待目前正在執行的工具或單步自然完成後，於**下一個回合邊界**自動以使用者補充指示送入模型，不粗暴中止進行中的工具。
- 取回修改：輸入框空白時按 `↑`，把佇列中最後一筆訊息拉回輸入框編輯（保留貼上收合標記）。

### 6.2 中途硬中斷
- 按 `Esc`（或輸入框空白時按 `Ctrl+C`）：立刻取消進行中的模型串流與執行中工具批次，透過 `session.repair()` 補齊未回應的 tool call 結果，保留已產生的文字、已改動的檔案與輸入框草稿，並印出 `· 已中斷`，讓使用者直接補一句新指示接續。

### 6.3 統一回溯（Rewind）
- 觸發方式：閒置且輸入框空白時**連按兩下 `Esc`**（0.8 秒窗口），或輸入 `/rewind`。
- 行內選單流程：
  1. 列出本次對話的歷史使用者回合（含簡短摘要、相對時間，以及是否關聯工作區 **Checkpoint**）。
  2. 選定目標回合後，提供三種範圍選項（若無對應檔案快照則僅顯示對話選項）：
     - `1. 同時回溯對話與檔案`（預設焦點）
     - `2. 只回溯對話（保留目前工作區檔案）`
     - `3. 只還原檔案（保留目前對話紀錄）`
- 安全網：任何檔案還原前必須先自動建立 `undo=True` 的 **Checkpoint** 並寫入 session 紀錄，同時顯示一行還原指令提示；對話截斷與分岔必須在 `session.py` 維持嚴格的 tool-call／tool-result 配對完整性，並回填該回合原始使用者訊息到輸入框供直接修改重送。

---

## 7. 資訊密度、摺疊與 80 欄狀態列預算

### 7.1 預設摺疊與 `Ctrl+O` 切換
- 一般工具輸出預設顯示前 **3 行**（`RESULT_PREVIEW_LINES = 3`），其餘摺疊並顯示 `… 另 N 行（共 M 字）（Ctrl+O 展開）`。
- Diff 結果卡片預設顯示前 **12 行**（`DIFF_PREVIEW_LINES = 12`）。
- 思考卡片（`ThinkingCard`）串流中僅顯示 `思考中… N 字`，完成後收為單行；子代理卡片（`AgentCard`）維持 2 行標題與狀態摘要，子工具收於內層。
- 按 `Ctrl+O`：在「精簡對話流」與「全域詳情模式」之間切換（對齊 Claude Code），切換前後透過 `Transcript.hold_top()` 鎖定畫面頂端列位置不跳動。
- 單卡展開上限維持 `CARD_EXPANDED_LINES = 400` 行；超過上限時自動落盤至本機暫存檔，卡片底部顯示暫存檔路徑與開啟分頁器（`PagerPanel`）的提示。
- `Glob`、`Grep`、`Read` 卡片使用精簡標題（樣式、路徑、行號範圍）與單行語意摘要收合（`Glob` 顯示符合檔案數與截斷加號；`Grep` 依 `output_mode` 顯示檔案與符合數；`Read` 區分一般檔案行數與分頁剩餘行數、目錄項目數、空檔、圖片、`already in context` 與 `loop breaker`）；任何錯誤狀態（`error` 或 `Error:` 開頭）一律維持紅色原文，不得用語意摘要遮蔽。
- 處於語意摘要收合且隱藏原文的卡片，即使原文僅 1 至 3 行仍視為可展開卡片，按 `Ctrl+O` 展開原文（上限 `CARD_EXPANDED_LINES = 400` 並沿用落盤與 `/pager` 機制）並可再次收合。
- `--no-tui` 行內模式不顯示 `Ctrl+O` 提示，輸出單行語意摘要並照常保留最多 `RESULT_PREVIEW_LINES` 行預覽或錯誤原文。
- `Bash` 維持誠實顯示原始指令與輸出，不做搜尋或讀檔轉譯偽裝；不做連續多卡探索群組折疊；展開 `AgentCard` 內層子卡片時維持現有展開契約，僅套用精簡標題。

### 7.2 狀態列 80 欄四級裁切預算
狀態列維持單行，窄終端機（<= 80 欄，含 CJK 全形寬度換算）依以下優先序由低到高依序裁切，**高優先級永不被低優先級擠掉**：

| 優先級 | 欄位內容 | 80 欄行為 |
|---|---|---|
| 1（最高保底） | `[選取模式 F2]`（開啟時）、非預設權限模式（`⏵⏵ acceptEdits` / `plan`）、待核准權限徽章（`⚠ 待核准 N`） | 永遠保留，不省略 |
| 2 | 上下文水位（`ctx XX%` + 色彩分級） | <= 80 欄時自動隱藏進度條與 `used/window`，只留 `ctx XX%` |
| 3 | 執行中背景代理／Shell 數或目前 **Task** 摘要 | 空間不足時先截短任務標題至最少 8 格，最後再隱去 |
| 4（最先退讓） | Token 累計（`↑in ↓out · N 輪`）、上次請求耗時、背景摘要狀態、預設模式提示 | 寬視窗才顯示，窄視窗依序優先移除 |

---

## 8. 最壞情境與收尾契約

1. **退出時仍有存活背景工作**：
   - 使用者連按兩次 `Ctrl+C`、連按兩次 `Ctrl+D` 或執行 `/exit` 時，檢查是否尚有未結束的 **Background Subagent** 或 **Background Shell Job**。
   - 若數量為 0：立即結束並將保留的對話內容重印回主終端機捲動緩衝區。
   - 若數量 > 0：顯示一行行內確認 `尚有 N 個背景工作執行中，按 y 強制中止並離開，其他鍵返回`；按 `y` 後依序中止所有背景工作並印出已中止清單，按其他任意鍵（含 `Enter`、`Esc`）取消離開並返回對話。
2. **超長輸出與緩衝上限**：
   - `Transcript` 維持 `MAX_LINES = 5000` 記憶體上限以確保 30 FPS 繪圖流暢；頂端被裁掉時顯示 `已略過前 N 行`。
   - 單次工具或 `!` Shell 輸出超過 `CARD_EXPANDED_LINES`（400 行）時，完整原文自動寫入暫存檔，避免撐爆螢幕或遺失除錯資訊。
3. **80 欄窄視窗與 CJK 折行**：
   - 所有行內元件、狀態列與卡片均以 `get_cwidth` / `cell_len` 計算顯示寬度，不切斷半個全形字；權限預覽與 `AskUser` 選項支援自動軟折行。
4. **網路斷線與模型逾時**：
   - 重試期間於活動列持續顯示 spinner、`重試 k/N · 倒數 Xs` 與 `Esc 中斷`。
   - 重試耗盡或串流中斷後，保留已收到的半截回覆與輸入框草稿，記錄錯誤狀態並於下方印出明確重試提示，絕不讓畫面卡死或清空對話。
5. **連按中斷與競態防護**：
   - 連續快速按 `Esc` 具冪等性，不重複觸發狀態損毀；與 `session.py` / `executor.py` / `loop.py` 的中斷收尾必須維持工具呼叫與結果嚴格配對。

---

## 9. 實作變更對照表（供工程師／AI 分批實作）

| 優先序 | 變更項目 | 對應檔案 | 備註／驗證要點 |
|---|---|---|---|
| P0 | 編輯／寫檔前彩色 diff 預覽與完整 Bash 指令預覽；調整選項順序與預設焦點至 `1. 允許` | `src/penna/cli/app.py`、`src/penna/cli/render.py`、`src/penna/tools/files.py` | 新增預執行 diff 產生器；保持 0.5s `CHOICE_GUARD_S`；保護規則不顯示 `[2]` |
| P0 | Background Subagent `Permission Queue` 在輸入框有草稿時不搶焦點，改顯示待核准徽章與 `Alt+A` 展開 | `src/penna/cli/app.py`、`src/penna/cli/screen.py`、`src/penna/cli/tui_state.py` | 補 PTY 測試：打字中途背景請求抵達不丟字、不搶焦點 |
| P0 | 移除 `Esc-Esc` 清空草稿；`Ctrl+A` 還原為移至行首；退場 `Ctrl+Enter`／`Alt+S`／`Ctrl+X Ctrl+S` | `src/penna/cli/screen.py`、`src/penna/cli/keymap.py` | 同步更新 `HINTS` 與 `SHORTCUTS`；新增 `/select`、`/bg` 斜線指令 |
| P1 | 單一佇列模型：`Enter` 執行中排隊並於下個回合邊界溫和注入（不中止進行中工具） | `src/penna/cli/input_layer.py`、`src/penna/runtime/loop.py`、`src/penna/runtime/executor.py` | 修改 `loop.py`／`executor.py` 前須跑 `verify-tool-turn-lifecycle` TLA+ 驗證 |
| P1 | 統一 `Rewind`：閒置空白 `Esc-Esc` 與 `/rewind` 共用行內選單，支援對話分岔＋檔案還原＋安全還原點 | `src/penna/context/session.py`、`src/penna/permission/checkpoint.py`、`src/penna/cli/commands.py`、`src/penna/cli/screen.py` | 修改 `session.py` 須驗證 tool-call/result 配對與 `/resume` 重放相容 |
| P1 | 新增 `!` 本機 Shell 前綴（提示變色、繞過 `Plan Mode`、密鑰遮罩與截斷注入上下文） | `src/penna/cli/app.py`、`src/penna/cli/screen.py`、`src/penna/cli/commands.py` | 驗證 `Esc` 中斷、大輸出落盤與密鑰不外洩 |
| P2 | 預設摺疊改為 3 行／diff 12 行；超大輸出落盤暫存＋分頁器入口；狀態列四級 80 欄裁切 | `src/penna/config/defaults.py`、`src/penna/cli/render.py`、`src/penna/cli/screen.py` | 補 80 欄含 CJK 與 pending permission 徽章的快照測試 |
| P2 | 有存活背景工作時的行內退出確認；網路逾時重試倒數與保留半截回覆 | `src/penna/cli/app.py`、`src/penna/cli/screen.py`、`src/penna/model/pool.py` | 補 `pytest -m terminal` 偽終端機整合測試 |
