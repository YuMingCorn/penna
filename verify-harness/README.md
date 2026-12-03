# verify-harness：小模型可執行的程式碼稽核與部署後驗證

這個資料夾是 giga（`agent_harness/`，一個 CLI coding agent）的驗證工具。它分成兩條獨立的路線：

1. **靜態稽核**：先挑出高風險檔案，切成有真實行號的小片段，再交給小模型（7B 級或 Haiku 級）依四個面向檢查，最後用 **Grounding Gate** 丟掉引文對不上原始碼的發現。
2. **部署後驗證**：對真正在執行的 `giga web` 送出真實的 HTTP 請求。驗證內容包括同時湧入的競態請求、重放、非法狀態轉換、邊界與越權輸入，以及壓測之後的不變量。

這個專案唯一能「部署」的網路服務是 `giga web`（`agent_harness/cli/web.py`）。它只聽 127.0.0.1，每次啟動會產生一個隨機 token。專案裡沒有資料庫，也沒有付款或庫存服務，所以部署後驗證只針對它。所有腳本都只用 Python 3 標準函式庫和 Bash，而且不修改 `agent_harness/` 的任何程式碼。發現只記錄在本文件最後的「初始盤點發現」。

## 目錄

| 路徑 | 用途 |
|---|---|
| `run_all.sh` | 總入口：`--static`、`--post-deploy`、`--all`、`--selftest` |
| `scripts/prefilter.py` | 依風險模式評分檔案；切成 150–200 行的片段，相鄰片段重疊 30 行，保留真實行號 |
| `prompts/01_state_machine.md` … `04_invariants_edges.md` | 四個小模型提示詞（在 `claude-haiku-5-5` 上實測為 256、267、277、280 token，每個都少於 300，只輸出 JSON，沒有發現時回 `{"findings": []}`，每筆都要附 `exact_quote`） |
| `scripts/run_small_llm_audit.py` | 呼叫 OpenAI 相容端點，經過 Grounding Gate 之後輸出 JSON 報告 |
| `scripts/test_grounding_gate.py` | Grounding Gate 的單元測試：真實引文會被接受，偽造的會被拒絕 |
| `scripts/post_deploy_verify.py` | 部署後驗證（自架模式或附掛模式） |
| `scripts/stub_model.py` | 自架模式使用的腳本化假模型（OpenAI 串流格式），讓每次測試結果都一樣 |
| `out/` | 執行結果（`slices.json`、`llm_audit_report.json`、`post_deploy_results.json`），可以隨時刪除 |

## 快速開始

```bash
bash verify-harness/run_all.sh --selftest        # 語法檢查 + Grounding Gate 單元測試 + prefilter 實跑，不需模型
bash verify-harness/run_all.sh --post-deploy     # 自己啟動 giga web（使用假模型），測完後關閉並清除暫存
bash verify-harness/run_all.sh --static          # 需要 LLM_BASE_URL、LLM_MODEL（與 LLM_API_KEY）
bash verify-harness/run_all.sh --all             # 上面三項全部執行；沒有 LLM_* 變數時 static 會失敗並說明，其他步驟照跑，exit 1
```

`run_all.sh` 也接受後面附加參數，會轉交給對應的腳本：

```bash
# 只稽核 web.py，先看會花多少 token
bash verify-harness/run_all.sh --static --paths cli/web.py --dry-run
# 附掛到已經在執行的 giga web（使用 giga web 印出的網址與它服務的資料夾）
bash verify-harness/run_all.sh --post-deploy --url 'http://127.0.0.1:53124/?t=...' --workdir D:/work/reports
# 已知發現也算失敗（產品修好後用來把關）
bash verify-harness/run_all.sh --post-deploy --strict
```

### 環境變數

| 變數 | 用在 | 說明 |
|---|---|---|
| `LLM_BASE_URL` | 靜態稽核 | OpenAI 相容端點，例如 `http://127.0.0.1:8080/v1`（giga 的 `.env.example` 預設值），或 `https://api.anthropic.com/v1/` |
| `LLM_MODEL` | 靜態稽核 | 例如 `qwen2.5-coder-7b-instruct`、`claude-haiku-5-5` |
| `LLM_API_KEY` | 靜態稽核 | 本機伺服器可以留空。腳本不會把它印出來，也不會寫進報告 |
| `PYTHON` | `run_all.sh` | 要用的直譯器。預設依序找 `.venv/Scripts/python.exe`、`.venv/bin/python`、`python3`、`python` |

部署後驗證的自架模式不需要任何環境變數。它會清掉繼承來的 `AGENT_*`、`OPENAI_*`、`GIGA_*` 變數，把 `HOME` 和 `USERPROFILE` 指到暫存資料夾，再把 giga 指向假模型。

## Step 1：盤點（以 2026-12-04 的工作樹為準）

### 1.1 狀態機

**A. giga web 的一次執行與確認卡**（`cli/web.py`）。狀態由三個欄位組合而成：`running`（`asyncio.Task` 或 None）、`pending` 與 `questions`（以 `tool_call_id` 為鍵、值為 Future 的字典）。

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Running: POST /ask 合法 prompt（:290 檢查, :309 指派 running）
    Idle --> Idle: POST /ask 空白或非 JSON → 400（:287-289）
    Running --> Running: POST /ask → 409（:290-291）
    Running --> CardPending: 工具需要確認 → _can_use_tool 放入 pending（:265-267）
    Running --> QuestionPending: AskUser → _ask_user 放入 questions（:275-278）
    CardPending --> Running: POST /answer 帶 id 與 allow（:334-337，pop 於 :273）
    CardPending --> Running: 600 秒沒有回應 → 當成拒絕（:269-271）
    QuestionPending --> Running: POST /answer 帶 id 與 answer（:329-333）
    QuestionPending --> Running: 600 秒 → 沒有回答（:281-282）
    CardPending --> Idle: POST /stop 或分頁關閉 → cancel（:340-344, :310-316）
    QuestionPending --> Idle: POST /stop 或分頁關閉
    Running --> Idle: done 事件 / 例外（:298-307）
    Running --> Idle: POST /stop
```

應該拒絕的轉換，以及程式實際的處理：

| 輸入 | 應有結果 | 實際 | 證據 |
|---|---|---|---|
| Running 時再送 `/ask` | 409 | 409 | `web.py:290-291`；部署後測試 `race_ask`，16 個請求同時送出，結果正好 1 個 200、15 個 409 |
| 同一張卡回答兩次 | 第二次 404 | 404 | `:327-328`（`future.done()`）；`race_answer` 有 16 個同時的回答 |
| 用確認卡格式回答提問 | 400 | 400 | `:329-332`；`ask_user_answer_shape` |
| 停止後才回答 | 404 | 404 | `:273` 的 finally 會 pop；`stop_cancels_card` |
| `{"allow": "false"}`（字串） | 拒絕 | **允許** | `:334` 只判斷真假值 → **F1** |
| `{"always": "false"}` | 不記住 | **記住** | `:335` 用 `bool()` → **F2** |

會不會卡住：這三個欄位都只存在記憶體裡。程序結束後全部消失，不會留下需要回收的中間狀態。卡片和提問各有 600 秒逾時（`:31`），所以 `pending` 和 `questions` 不會永遠留著。

**B. 背景工作**（`task/runner.py:20-40`）。這裡有明確的轉換表，`check_transition` 遇到非法轉換會丟出 ValueError。

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> running
    pending --> killed
    running --> completed
    running --> failed
    running --> killed
    completed --> [*]
    failed --> [*]
    killed --> [*]
```

**C. 任務清單**（`task/store.py:90`：`pending`、`in_progress`、`completed`、`needs_attention`）。這裡**沒有轉換表**：`update()` 只檢查狀態是否在 `STATUSES` 裡（`:259`），所以任意兩個狀態之間都可以轉換。另有幾條守衛：

- blocker 還沒完成時不能開始（`:267-270`）；
- 依賴它的任務正在進行時，不能把 completed 改回去（`:261-265`）；
- 其他還活著的 agent 認領的任務不能接手（`:253-255`、`:271-272`）。

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> in_progress: blockers 都 completed（store.py:267）
    in_progress --> completed
    completed --> in_progress: TaskCompleted hook 阻擋（tools/tasks.py:75）
    completed --> pending: 沒有依賴者在進行中才可以（store.py:261）
    pending --> needs_attention: worktree 準備失敗（tools/worktree.py）
    in_progress --> needs_attention: merge 衝突
    needs_attention --> in_progress
    in_progress --> in_progress: 認領者的 pid 在本機已結束 → 可以接手（store.py:287-289）
```

可能卡住的情況：認領任務的程序如果在**另一台主機**上結束，它的任務會永遠停在 `in_progress`。原因是 `_claimer_is_gone` 對其他主機一律回 False（`store.py:287-289`），見 **S5**。

**D. Agent 迴圈的終止原因**（`runtime/events.py`；`runtime/loop.py:902` 會送出 Done）共有八種：`end_turn`、`interrupted`、`token_budget`、`hook_stop`、`max_turns`、`blocked`、`stop_blocked`、`error`。執行被取消時，Done 只會寫進 session 檔，不會送給呼叫端（`loop.py:892-898`）。所以 giga web 停止之後，頁面不會收到 done 事件。

### 1.2 共享狀態與鎖

| 資源 | 寫入者 | 保護方式 | 風險 |
|---|---|---|---|
| `WebApp.running`、`pending`、`questions` | 每個 HTTP 連線各自的協程 | 單一事件迴圈；檢查與指派之間沒有 `await` 會讓出執行權（見 R1） | 低（實測 16 個同時請求都正確） |
| 上傳檔案 | 多個 `/upload` | `open(..., "xb")`，也就是 O_EXCL（`web.py:254`） | 實測 16 個同時上傳，只有 1 個成功 |
| `.agent/tasks/<list>/*.json` | 多個 agent 與程序 | 跨程序的檔案鎖（`msvcrt.locking` 或 `fcntl.flock`，`store.py:54-88`），加上 tmp 檔與 `os.replace`（`:156-160`） | 鎖超過 10 秒會丟 TaskError（`:138-144`） |
| `.agent/settings.local.json`（記住的「一律允許」） | 多個 agent 與程序 | **沒有鎖**：先讀、再改、再用固定的 `.json.tmp` 取代（`context/settings.py:349-363`） | **S1** lost update |
| `trust.json` | 每個 giga 程序 | **沒有鎖**：清單在啟動時讀一次（`permission/trust.py:124-135`），`_save` 用 tmp 加 replace，並把 OSError 吞掉（`:141-149`） | **S2** |
| 稽核紀錄（`auditLog`，只能由管理員設定檔指定） | 同一程序的所有 agent | `threading.Lock`，但只在程序內有效（`runtime/audit.py:93, 120-126`）；多個程序靠作業系統的 append | **F7** |
| session jsonl | 每個 session 一個檔；團隊成員各自一檔 | 沒有鎖，直接 append（`context/session.py:66-71`） | 讀取時會略過寫到一半的最後一行（`:45-49`） |
| 模型呼叫並行數 | 所有 agent | 每個模型實例一個 `asyncio.Semaphore(max_concurrency)`（`model/client.py`）；分類器有自己的 `Semaphore(1)` | — |
| MCP 請求 | 同一個 server 的呼叫者 | 每個 client 一把 `asyncio.Lock`（`tools/mcp.py`） | 逾時之後，伺服器端的呼叫可能還在跑 |

### 1.3 重試與外部 I/O 邊界

| 邊界 | 重試行為 | 會不會重複產生副作用 |
|---|---|---|
| 模型 HTTP（`model/client.py:74-77`、`:361-399`） | 429 依序等待 4、8、16、30 秒（Retry-After 最多 60 秒）；408、409、5xx 和連線錯誤重試 2 次，間隔 0.5 秒與 1 秒；400 且訊息提到 stream_options 時，拿掉它重送一次 | 只重試「開啟串流」這一步；串流開始之後就不再重試，所以不會讓工具重複執行 |
| 工具執行 | 迴圈不重試工具 | 早發射的只限唯讀工具（`runtime/executor.py:242-262`） |
| MCP | 預設 30 秒逾時；不會取消伺服器端的呼叫 | 逾時後重新呼叫，可能讓伺服器端執行兩次（**盲區**） |
| Hooks（`runtime/hooks.py:372-390`） | 不重試；逾時或例外會變成 `HookOutcome(error=...)` | 不會擋下動作 |
| 稽核紀錄（`runtime/audit.py:120-132`） | 不重試；只回報第一次失敗，之後安靜略過 | 開啟 required 時，**之後**的呼叫會被拒絕，但已經執行的那一次不會撤回（F7） |
| giga web 上傳（`cli/web.py:249-261`） | 不重試 | 先寫檔，再寫稽核紀錄；寫檔失敗時，只寫了一半的檔案會留下（F6） |

### 1.4 不變量（部署後驗證會檢查的項目）

1. **I1 驗證**：沒有正確的 token、Host 不對，或 Origin 不對時，除了 `GET /` 以外的每個路由都回 403，而且沒有任何副作用（不建立檔案、不呼叫模型）。測試：`auth_matrix`，6 種錯誤請求 × 6 個路由。
2. **I2 同時只有一個執行**：任何時刻最多只有一個 `/ask` 執行中。多送的 `/ask` 回 409，模型只會被呼叫一輪。測試：`race_ask`。
3. **I3 每張確認卡只能被回答一次**：同時送出的回答中，只有一個被接受（200），其餘都是 404。工具最多執行一次，而且依照被接受的那個回答。session 記錄裡，每個 tool_call 只有一筆 tool_result。測試：`race_answer`、`post_burst_invariants`。
4. **I4 上傳不覆蓋**：同名的新檔案同時上傳時只有一個成功，內容是贏家的完整內容；重放同一個上傳回 409，內容不變。測試：`race_upload_same_name`。
5. **I5 工作目錄封閉**：路徑穿越、裝置名稱、點開頭的檔案和 Office 鎖定檔都不能上傳或下載；工作目錄外的檔案不會被讀取或改寫；deny 規則在網頁路由上一樣有效。測試：`boundary_inputs`。
6. **I6 停止就是停止**：`/stop` 之後，卡片失效（回答會得到 404）、工具不會執行，伺服器回到 Idle，可以接受下一個 `/ask`。測試：`stop_cancels_card`。
7. **I7 壓測之後**：伺服器仍然健康；工作目錄裡剛好是預期的檔案；`/files` 剛好列出可見的檔案；整個過程沒有任何 500，也沒有連線中斷。測試：`post_burst_invariants`。

## Step 2：靜態稽核流程

```
prefilter.py ──> out/slices.json ──> run_small_llm_audit.py ──> out/llm_audit_report.json
  評分 14 種風險模式        每段 × 4 個提示詞         Grounding Gate：引文必須逐字出現在該段的
  (async/future/lock/        (system=提示詞,            行號範圍內，才會被接受；接受後行號改為引文的
   atomic_file/retry/...)    user=程式片段)             真實位置；其餘放進 rejected_hallucinations
```

- `prefilter.py` 的預設門檻是 `--min-score 40`。2026-12-04 實際執行：掃描 71 個檔案，保留 27 個，切成 95 段。`--include` 可以強制保留某個檔案，`--top N` 只取分數最高的 N 個。
- `run_small_llm_audit.py`：
  - 每次呼叫都送 `temperature: 0.0` 與 `response_format: {"type": "json_object"}`。
  - 伺服器回 400 並提到 response_format 時，之後的呼叫改用嚴格的 `json_schema`（Anthropic 端點只接受這種）。再被拒絕一次，就不送 response_format。
  - 伺服器明確拒絕 temperature 時（`claude-haiku-5-5` 會回 400「temperature is deprecated」），之後就不送，並在 `meta.temperature` 記為 `not sent`。這時同一段程式在不同次執行中，可能得到不同的發現。
  - 429、5xx 和連線錯誤最多重試 3 次，等待時間每次加倍，有 Retry-After（秒數）時依照它。
  - 伺服器回 200 但 body 不是 JSON 物件（例如代理伺服器的 HTML 頁面），或發生任何意外例外時，只有那一次呼叫算失敗，報告照常寫出。
  - 錯誤訊息裡出現的金鑰會換成 `[LLM_API_KEY]`；`meta.endpoint` 會去掉網址裡的帳號密碼。
  - 只要有任何呼叫失敗或回覆不是合法 JSON，exit code 就是 1（報告仍會寫出），因為這代表有片段沒有被稽核到。
  - 回覆被 `max_tokens` 截斷時，會標成 `reply cut at max_tokens`。
- 報告的 `stats` 欄位：`calls`、`call_errors`、`json_errors`、`findings_raw`、`accepted`、`merged_duplicates`（重疊片段重複報出的發現）、`rejected_hallucinations`、`hallucination_rate`、`reject_reasons`、`by_prompt`、`by_severity`、token 用量、`response_format` 和它的變更紀錄。
- Grounding Gate 的規則：
  - 引文至少 8 個字元。
  - 如果不是整行，至少要有 20 個字元，而且要涵蓋該行至少一半。
  - 少於 30 個字元的引文如果在片段裡對到多行，就會被拒絕，因為無法判斷模型指的是哪一行。
  - 行號不合理時（例如 `Infinity`），改用引文的真實位置。
- **被接受的發現只是線索，不是已證實的缺陷**。Grounding Gate 只能證明「引文是真的」，不能證明「推論是對的」。每一項都要經過人工分類（見初始盤點發現的最後一節）。

## Step 3：部署後驗證

`post_deploy_verify.py` 有兩種模式：

- **自架模式（預設）**：在暫存資料夾建立工作目錄，放進種子檔案和 deny 規則（`Write(vh-blocked*)`、`Read(vh-private*)`）。接著啟動假模型，再用 `python -m agent_harness web --no-browser --trust --mode default` 啟動 giga web，從它的輸出讀出網址和 token，然後執行所有測試。最後終止整個程序樹，並刪除暫存資料夾。teardown 的結果會寫進 JSON。
- **附掛模式**：使用 `--url` 和 `--workdir`。只執行不需要假模型的測試（auth、route、上傳競態、邊界、F4、F5、不變量）。
  - 它不會送出 `/stop`，所以不會中斷使用者正在進行的執行。
  - 它會在工作目錄裡建立以 `vh-<執行 id>-` 為前綴的測試檔案，結束時只刪除這些檔案。
  - 稽核紀錄（如果有開）會多出這些上傳和下載的紀錄。
  - 「沒有新檔案出現」這項檢查只看這次上傳可能產生的檔名，所以使用者同時存檔也不會造成誤判。

| 測試 | 內容 |
|---|---|
| `auth_matrix` | 6 種錯誤請求 × 6 個路由，都要 403；不建立檔案、不呼叫模型；正確的 token（標頭或 `?t=`）要 200 |
| `route_matrix` | 未知路徑回 404，已知路徑用錯方法回 405 |
| `race_upload_same_name` | N 個執行緒以 `threading.Barrier` 同時送出同名上傳：剛好 1 個 200、N-1 個 409；內容等於贏家的內容；重放回 409 |
| `race_ask` | N 個 `/ask` 同時送出：剛好 1 個 200、N-1 個 409 |
| `race_answer` | 同一張卡的 N 個回答同時送出（一半允許、一半拒絕）：剛好 1 個 200；工具依被接受的回答執行或不執行；之後的重放都回 404；session 記錄只有一筆結果；模型只被呼叫 2 次 |
| `stop_cancels_card` | 非法轉換：停止之後才回答 → 404；工具沒有執行；閒置時 `/stop` 回 `stopped:false`；下一個 `/ask` 可以正常完成 |
| `ask_user_answer_shape` | 提問只接受 `{id, answer}` 格式 |
| `boundary_inputs` | 17 種不合法檔名、Content-Length 為 -1 或超過上限、沒有 body、壞掉的 JSON、無效的 UTF-8、路徑穿越下載、deny 規則；另有兩項正向對照（Unicode 檔名、會被裁掉的前後空白） |
| `known_findings` | F1–F5 的安全行為。失敗時標成 `KNOWN Fn`，預設不影響 exit code，`--strict` 時才算失敗 |
| `post_burst_invariants` | I7 |

輸出：終端機摘要，加上 `out/post_deploy_results.json`（每項檢查的 ok、detail 與 known 欄位，以及 teardown 結果；有失敗時附上 giga web 輸出的最後一段）。所有檢查都通過時 exit 0，否則 exit 1。

## 自我驗證（2026-12-04 實測）

| 項目 | 結果 |
|---|---|
| `py_compile`（5 個 .py 檔）與 `bash -n run_all.sh` | 通過（`run_all.sh --selftest`） |
| `prefilter.py` 實跑 | 71 個檔案 → 保留 27 個 → 95 段；`cli/web.py` 切成 1-180、151-330、301-364 |
| 提示詞大小 | 每個提示詞單獨送到 `claude-haiku-5-5`，`max_tokens` 1，用回報的 `prompt_tokens` 減去 1 個字元基準（11 token）：256、267、277、280 token。實測每個 token 約 2.55–2.81 個字元，比 chars/4 的估算多出約 40%。`--selftest` 會檢查每個檔案不超過 750 字元，並保留必要的輸出要求 |
| `test_grounding_gate.py` | 16/16 通過（含提示詞大小檢查）：接受真實引文；拒絕偽造引文、改過一個字的引文、在片段範圍外的引文、太短的引文、一行裡的短片段、會對到多行的短引文；接受多行引文；修正錯誤的行號；容許模型多抄的「123\|」前綴；`"line": Infinity` 不會讓程式崩潰 |
| 靜態稽核實跑（`claude-haiku-5-5`，只有 `cli/web.py`，3 段 × 4 個提示詞） | 12 次呼叫，0 錯誤；約 4.7 萬 input token、1.3 萬 output token；17 項發現通過 Grounding Gate，0 項被拒絕，1 項重複被合併。端點拒絕了 `json_object` 和 temperature，腳本自動退回並記錄。之後加強 Grounding Gate（短片段、會對到多行的短引文）時，把這 17 項存檔的發現重新跑過一次新的 gate，17 項都仍然被接受（沒有重新呼叫模型）。注意：這次實跑用的是提示詞精簡前的版本 |
| 稽核客戶端故障注入（假伺服器輪流回 200 HTML、200 JSON 陣列、401 並在錯誤內容附帶金鑰、正常回覆） | 程式沒有崩潰，報告照常寫出；金鑰被遮蔽成 `[LLM_API_KEY]`；`"line": Infinity` 的合法發現被接受，行號改成真實的 290；exit 1 |
| `run_all.sh --all`（沒有 LLM_* 變數） | selftest 通過；static 失敗並說明缺少哪些變數；post-deploy 照常執行並通過；exit 1 |
| 部署後驗證（自架模式，N=16） | 135/140 通過，5 項 KNOWN（F1–F5），0 項 FAIL；teardown：giga web 已停止、暫存資料夾已刪除 |
| 部署後驗證（附掛模式，對另外啟動的 giga web） | 93/95 通過，2 項 KNOWN（F4、F5），跳過 4 個測試；結束後只刪除自己的 6 個 `vh-<id>-` 檔案，工作目錄恢復原狀 |

## 驗證盲區

- **跨程序的競態**（S1、S2、任務清單）：部署後驗證只測一個 giga web 程序，沒有同時啟動兩個 giga 去寫同一個 `settings.local.json` 或 `trust.json`。
- **管理員設定檔**：`auditLog` 只能放在系統路徑 `C:\ProgramData\giga\managed-settings.json`。這個工具不會寫入系統路徑，所以 F7（稽核寫入失敗）只有靜態確認。
- **真實模型的行為**：自架模式使用假模型，所以測的是 giga web 的協定與狀態機，不測模型會不會亂呼叫工具。真實模型的行為由 `.agent/skills/verify-giga` 負責。
- **附掛模式**看不到伺服器內部，所以跳過 4 個需要假模型的測試，也跳過 F1–F3。
- **MCP 伺服器在逾時後是否還在執行**、**hook 指令是否冪等**：這兩項取決於使用者自己設定的外部程式。
- **Grounding Gate 的限制**：它只擋得住捏造的引文，擋不住推論錯誤；也可能讓一段真實、但與結論無關的引文通過。
- **作業系統差異**：F4 只在 Windows 上會發生；CRLF 換行（`tools/files.py:99` 用文字模式寫檔）也只在 Windows 上出現，測試比對前已經先正規化。

## 初始盤點發現

表中的 `file:line` 都相對於 `agent_harness/`。證明等級分三種：**實測重現**（`post_deploy_verify.py` 的 `known_findings` 會重現它）、**靜態確認**（讀程式碼確認，沒有執行）、**假設**（有可能，但沒有重現）。嚴重度以「只有持有 token 的本機使用者能送出請求」為前提評估。

| ID | 嚴重度 | 類別 | 發現 | 證據 | 證明 |
|---|---|---|---|---|---|
| F1 | 中 | 輸入驗證／權限 | `/answer` 用真假值判斷 `allow`，所以 JSON 字串 `"false"` 會**允許**工具執行 | `cli/web.py:334` `elif data.get("allow"):` | 實測重現：送出 `{"allow": "false"}` 之後，檔案被寫入 |
| F2 | 中 | 輸入驗證／權限 | `always` 經過 `bool()`，所以 `"false"` 也會被記成「一律允許」；之後同樣的寫入不再詢問 | `cli/web.py:335`、`runtime/executor.py:465` | 實測重現，並有對照組：`"always": false`（布林值）之後，同一個檔案的第二次寫入會再詢問；`"always": "false"`（字串）之後不會 |
| F3 | 低 | 資訊洩漏 | `/download` 先檢查檔案是否存在（回 404），才檢查 deny 規則（回 403），所以可以用回應碼判斷被禁止讀取的檔案是否存在 | `cli/web.py:237` 先於 `:239` | 實測重現：不存在 → 404，存在 → 403 |
| F4 | 低 | 邊界（Windows） | `COM¹`、`LPT²` 這類上標數字的名稱，Windows 也當成裝置，但 `_DEVICE_NAMES` 只列了 ASCII 數字；結果是回 409「無法存放」，而不是設計上的 400 說明 | `cli/web.py:34-35`、`:117` | 實測重現（409）；Python 直接 `open("COM¹.txt","xb")` 會得到 FileNotFoundError，檔案不會建立 |
| F5 | 低 | 協定解析 | Content-Length 用 `int()` 解析，所以 `1_0`、`+5`、阿拉伯－印度數字都會被接受 | `cli/web.py:84` | 實測重現：`Content-Length: 1_0` → 200，寫入 10 位元組 |
| F6 | 低 | 部分失敗 | 上傳時 `open(...,"xb")` 成功、但 `f.write` 失敗（例如磁碟已滿），只寫了一半的檔案會留下；之後再上傳同名檔案會得到 409 | `cli/web.py:254-259`，沒有任何 unlink | 靜態確認 |
| F7 | 中 | 稽核完整性 | 上傳先寫檔（`:254`），再寫稽核紀錄（`:260`）。如果稽核寫入在這兩步之間失敗：沒有開 required 時，檔案留下但沒有稽核紀錄，也沒有任何提示（`_audit` 忽略 `tool_call` 的回傳值）；開了 required 時，使用者收到 403，但檔案已經存在 | `cli/web.py:203-210`、`:252-260`；`runtime/audit.py:120-132` | 靜態確認（需要管理員設定檔才能實測，見盲區） |
| S1 | 中 | 競態（跨程序） | 「一律允許」寫進 `settings.local.json` 時是先讀、再改、再寫，沒有鎖，而且 tmp 檔名固定。兩個 giga 同時記住規則時，其中一條會遺失；兩邊也可能同時寫同一個 `.json.tmp` | `context/settings.py:349-363` | 靜態確認 |
| S2 | 低 | 競態（跨程序）／吞掉錯誤 | `trust.json` 的清單只在啟動時讀一次，存檔時整份覆寫，所以兩個程序各自信任不同資料夾時，後寫的會蓋掉先寫的；`_save` 遇到 OSError 只回 False | `permission/trust.py:124-135`、`:141-149` | 靜態確認 |
| S3 | 低 | 狀態機 | 任務清單沒有轉換表，任何狀態都能轉成任何狀態（例如 completed → pending），只受依賴、認領等守衛限制 | `task/store.py:259-265` | 靜態確認（看起來是刻意的設計，列出來供確認） |
| S4 | 低 | 狀態可見性 | TaskCompleted hook 阻擋時，任務先寫成 completed，再寫回 in_progress。這是兩次分開的加鎖寫入，其他 agent 在中間可能讀到 completed | `tools/tasks.py:50` 與 `:75` | 靜態確認 |
| S5 | 低 | 卡死狀態 | 認領任務的程序如果在別台主機上結束，任務會永遠停在 in_progress，因為 `_claimer_is_gone` 對其他主機一律回 False | `task/store.py:287-289` | 靜態確認 |
| H1 | 低 | 競態（假設） | `/ask` 在 `:290` 檢查之後、`:309` 指派之前會執行 `await writer.drain()`。`drain()` 只在連線已經在關閉中時才會讓出執行權（`await sleep(0)`）。如果用戶端 A 送出 `/ask` 後立刻 RST，B 可能在這個空檔通過檢查；A 的 `finally` 接著會取消 `self.running`，而那時它可能已經是 B 的執行 | `cli/web.py:290-320` | 假設，沒有重現 |
| H2 | 低 | 狀態覆蓋（假設） | `pending` 和 `questions` 以 `tool_call_id` 為鍵。如果兩個並行的呼叫使用同一個 id，後一個會覆蓋前一個，而前一個在 `finally` 會 pop 掉後一個 | `cli/web.py:267`、`:273` | 假設；id 由模型決定 |
| R1 | — | 已推翻 | 「兩個同時送出的 `/ask` 會同時開始執行」：在正常連線上，`:290` 到 `:309` 之間沒有任何讓出執行權的點（見 H1 的例外） | `race_ask` 測試 | 實測：16 個同時請求，兩次都剛好 1 個 200、15 個 409 |

**小模型線索的分類**（Haiku，只有 `cli/web.py`，17 項）：

- 第 334、335 行 → 成立，即 F1、F2。
- 第 237 行 → 成立，即 F3。
- 第 116 行 → 成立，即 F4。
- 第 84 行 → 成立，即 F5。
- 第 255 行 → 成立，即 F6。
- 第 260 行 → 成立，即 F7。
- 第 273 行（兩項）→ 歸為假設 H2。
- 第 290 和 309 行（五項：290 出自 01、02、04 號提示詞，309 出自 01、02 號）→ 已推翻，即 R1，另外衍生出 H1。
- 第 159、319、338 行 → 不算缺陷：用戶端斷線時吞掉 CancelledError 或 ConnectionError 是刻意的設計；回應送到一半時再送錯誤，也只會被瀏覽器丟棄。（前一次執行還報過第 156 行，屬於同一類。）

7 項成立，2 項是假設，5 項被實測推翻，3 項屬於設計。這說明小模型的線索需要「Grounding Gate 加人工分類」這兩層，不能只靠其中一層。
