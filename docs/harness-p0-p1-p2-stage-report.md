# P0 與 Trace 檔案系統：第一階段報告

## 先說：有檔案在這段期間被刪除（不是這次修改造成的，我沒有還原）
- 被刪除的檔案：
  - repo 根目錄的 `.agent/`。git 有追蹤的部分是 `.agent/skills/verify-giga/*` 與 `.agent/skills/verify-team-protocol/*`。
  - 沒被追蹤的 `VERSION.md`。
  - `dist/` 底下的內容。
- 時間：repo 根目錄的修改時間是 19:35:57，`dist/` 是 19:35:46。之後我跑了好幾次完整測試，也實際跑了一次 `giga`，這兩個時間都沒有再變動，`install.bat` 也還在。可見完整測試與這次的程式改動不會刪除這些檔案。builder 第一次執行 `git status` 時，這些刪除就已經存在了。
- 還原方式：`.agent/skills` 有被 git 追蹤，可以用 `git checkout -- .agent` 還原。`VERSION.md` 沒有被追蹤，git 救不回來。

## 完成的項目
- P0-1：API key 不會送到模型手上。
  - Bash、背景工作、hook、MCP 伺服器等子程序的環境變數會移除兩種變數：
    - `.env` 載入、名稱像金鑰的變數（KEY、TOKEN、SECRET、PASSWORD、PASSWD、CREDENTIAL）。`TOKENS` 這類複數的數量設定不算金鑰。
    - 值等於 harness 正在使用的 API key 的變數。即使使用者是在真實環境裡 export，也會移除。
  - 在 default、acceptEdits、plan、auto 四種模式下，讀取 `.env`、`.env.*` 一律要問使用者，而且不提供「一律允許」。`.example`、`.sample`、`.template` 不受影響。
  - 對整個資料夾做的 Grep、Glob 會略過金鑰檔。
- P0-2：保存完整的原始輸出。
  - 每次工具呼叫的完整輸出都先寫進 trace，再做任何截斷。
  - 模型看到的是開頭與結尾，中間附上完整輸出的檔案路徑。上限是 `tool.max_output`，預設 30,000 字，Agent 工具是 100,000 字。
  - Bash 逾時時，會保留被終止前已經印出的內容。
  - 結束碼是結構化欄位。`ToolResult` 帶有 `exit_code`、`duration_s`、`output_path`。
- P0-3：重複輸出防護的「長度失控」規則不再套用到工具參數，所以寫入一個 5 萬字的檔案不會被中止。逐行重複與片語重複的規則仍然套用。
- P0-4：
  - 刪除 `request_interrupt()`，中斷只走 `task.cancel()`。
  - 取消時會在對話存檔與 trace 裡寫入 `Done(stop_reason="interrupted")`，`CancelledError` 照樣往外拋。
  - Stop hook 一直不放行時，結果是 `stop_blocked`，不再被記成「完成」。
- Trace：每次執行在 `.agent/traces/<run-id>/` 底下建立以下內容：
  - `manifest.json`：含 `harness_source_sha` 原始碼雜湊，用來區分不同的程式版本。
  - `events.jsonl`：seq 嚴格遞增，每個 seq 一行。行程當掉時，殘缺的那行會保留，接續時跳過它的序號。訊息與輸出裡的落單代理字元會原樣保存。
  - `outputs/`：每次工具呼叫的完整原始輸出。
  - `prompts/`、`tools/`、`messages/`：依內容雜湊各存一次。每一輪送給模型的請求都能原樣重建。
  - `requests/`：壓縮與記憶挑選這兩種輔助模型呼叫的完整請求與回應。
- 執行紀錄的保護：checkpoint 的 rewind 不會刪除 `.agent/sessions` 與 `.agent/traces`。對整個資料夾的搜尋也會略過這兩個資料夾。
- 評測：`scripts/eval_closeness.py` 會一併複製 trace，原本的金鑰外洩計數也涵蓋 trace。

## 第二階段：P1-1 壓縮不遺失資料
- 清除舊工具輸出時，佔位字會寫出完整輸出檔的路徑，模型可以直接用 Read 讀取，不必重跑工具。
  - 用 (agent, tool_call_id) 對應。如果模型重用了同一個 id，就不給路徑，避免指到別次呼叫的輸出。
  - 接續對話時，從 `events.jsonl` 把這張對照表接回來。
  - 如果佔位字比原文還長，就不清除那一則。
- 摘要失敗時，保留最近幾輪的訊息，不再全部捨棄。
- 摘要後，目前請求的原文一定會保留。尾段裡沒有它時（例如尾段從背景通知或 stop hook 回饋開始），就把原文寫進摘要標頭的 `<current-request>`。尾段裡已經有它時，不重複寫。
- 手動 `/compact` 時沒有進行中的請求，所以不寫 `<current-request>`。
- 已知限制：worktree 團隊成員的工作目錄在 trace 目錄之外，所以它讀取佔位字指向的檔案時，仍然會詢問權限。

## 第二階段：P2-3 模型類型開關（`AGENT_MODEL_PROFILE`）
- 可以設成 `local`、`frontier` 或 `auto`（預設）。`auto` 只有在以下三個條件都成立時才判定為 frontier：
  - 金鑰不是佔位字。
  - 端點是公開網路上的主機。
  - 模型名稱屬於已知的前沿家族：gpt-、o 系列、claude、gemini、grok。gpt-oss 不算。
- 其他情況都判定為 local，包括雲端託管的開源模型（例如 Qwen），以及啟動時還不知道名稱的模型。也就是判斷不準時維持原本的行為。
- 各類型的預設值：
  - local：重複偵測開啟，每 3 輪提醒一次任務清單。
  - frontier：重複偵測與任務提醒都預設關閉。
  - JSON 參數修復兩種都開著，因為它對合法的 JSON 不會做任何改動。
- 明確設定一律優先：環境變數、設定檔的 config 區塊、管理員設定。端點在設定檔或 `--base-url` 套用之後才定案，所以類型也在那之後才判斷。
- 已知限制：在執行中用 `/config set base_url` 換端點時，類型不會跟著重新判斷，要重新啟動才會生效。
- trace 的 `request` 紀錄有 `guards` 欄位，記下這次實際生效的護欄。用實際程式跑過兩種類型，結果分別是 true/true 與 false/false。
- 已知限制：
  - model pool 的所有節點共用主端點的護欄設定。
  - 設定檔 config 區塊裡被拒絕的值，仍然會被當成明確設定。
- 還沒做：用兩種設定各跑一次評測（屬於 P2-2）。
- 文件：`AGENT_MODEL_PROFILE` 還沒寫進 `.env.example` 與 `README.md`。這兩個檔案有你尚未提交的修改，所以我沒有動，請你自己補上。

## 驗證結果
- 完整測試：1,606 passed，3 skipped。唯一排除的是 `test_help_and_version_do_not_load_the_agent`：它在改動前就因為 cp950 解碼錯誤而失敗。我改用 UTF-8 輸出手動執行，結果是 `[]`，表示 `giga --help` 沒有載入 asyncio 等重量級模組。
- 實際執行一次：用本機的假模型伺服器跑 `giga -p --output-format stream-json`，不消耗任何額度。只看 trace 就能回答以下問題：
  - 失敗的工具是 Bash，exit_code 為 4。
  - 原始輸出檔有 108,919 字，模型看到 30,123 字，內容包含開頭、檔案路徑與結尾的 FAIL-MARKER。
  - seq 連續。
- 金鑰外洩測試（實際程式）：把金鑰 export 在真實環境（不經 .env），讓模型執行 `env`。輸出裡有 `PATH` 與 `OPENAI_BASE_URL`，證明指令確實跑了。但整個 `.agent` 與 stdout 都找不到金鑰的值，也沒有 `OPENAI_API_KEY` 這個變數。
- 請求重建（實際程式）：假伺服器存下收到的每個請求本文。從 trace 重建的訊息、工具 schema 與取樣欄位，與兩輪的請求本文完全相同。
- `.agent/traces/` 會自動放一個內容是 `*` 的 `.gitignore`，所以完整輸出不會被 commit 進任何 repo。
- 獨立檢查（checker）：
  - 第一輪找到 1 個問題：接續對話時 seq 會重複。已修正。
  - 第二輪找到 2 個問題：落單代理字元會留下空檔案；當掉後接續時 seq 會亂掉。兩個都已修正，也都加了測試。
  - 第三輪找到 1 個問題：`.gitignore` 寫入失敗時，接續序號的步驟會被跳過。已修正。
  - 第四輪檢查 P1-1，找到 2 個問題：手動 `/compact` 時把佔位字當成請求原文；比對請求時會誤中別的字裡的子字串。兩個都已修正。worktree 的權限詢問列為已知限制。
  - 第五輪檢查 P2-3 與上述修正：PASS。附帶的 2 個低嚴重度問題（結尾帶點的主機名稱、Tailscale 位址）也已修正。

## 已知的缺口
- 金鑰：
  - 用 `/config api_key` 設定的金鑰會存進 `.agent/settings.local.json`，讀取這個檔案目前不需要權限。
  - `grep -r KEY .` 這類 shell 遞迴搜尋、`python -c "open('.env')"` 這類指令，以及 PowerShell 的萬用字元，都不在偵測範圍內。
- 部分輸出不完整或沒有存檔：
  - WebFetch 與 Browser 在寫入 trace 之前就自己截斷了，所以這兩種工具的輸出檔不是完整內容。
  - 被拒絕、或被 hook 擋下的呼叫沒有輸出檔。
- 部分模型呼叫沒有記錄：
  - 權限分類器與 prompt hook 的模型呼叫沒有寫進 trace，只記下它們的決定。
  - 啟用 fallback 時，`model_call` 記的是 `ctx.model`，不一定是實際回應的節點。
- worktree 團隊成員的 trace 輸出路徑在它自己的工作目錄之外。
- `cli/render.py` 的 `STOP_LABELS` 沒有 `stop_blocked`，畫面會直接顯示原始值。這個檔案有你尚未提交的修改，所以我沒有動。
- 改成 `stop_blocked` 之後，`eval_closeness.py` 會把 Stop hook 不放行的情況算成「沒有正常完成」。這是預期的語意改變。
- 在 auto 模式下，`cp .env.example .env` 這類指令現在也會詢問。
- 行為改變：hook 或 MCP 伺服器原本會從真實環境繼承 API key，現在拿不到了。MCP 設定裡明確宣告的 env 仍然有效。另外，任何值剛好等於金鑰（8 字以上）的變數也會被移除。
- `.agent/sessions/` 沒有自己的 `.gitignore`。這是改動前就存在的狀況；在這個 repo 裡，根目錄的 `.gitignore` 已經排除整個 `.agent/*`。

## 還在等你決定
- 任務驗收格式（決策 3 的附帶問題），P1-2 需要先決定這一點。我的預設方案是 `acceptance` 純文字，加上一個可選的 `verify` 指令。
