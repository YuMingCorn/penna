# verify-penna：小模型可執行的程式碼稽核

這個資料夾是 penna（`penna/`，一個 CLI coding agent）的靜態稽核工具：先挑出高風險檔案，切成有真實行號的小片段，再交給小模型（7B 級或 Haiku 級）依四個面向檢查，最後用 **Grounding Gate** 丟掉引文對不上原始碼的發現。

原本的第二條路線「部署後驗證」只針對 `penna web`。0.0.328 刪掉網頁 UI 時一併刪除。`scripts/fixture_web.py.txt` 是刪除前的 `cli/web.py`，只給 Grounding Gate 的單元測試當固定輸入。下方盤點一節仍提到 `cli/web.py`，那是當時的稽核紀錄。所有腳本都只用 Python 3 標準函式庫和 Bash，而且不修改 `src/penna/` 的任何程式碼。

## 目錄

| 路徑 | 用途 |
|---|---|
| `run_all.sh` | 總入口：`--static`、`--all`、`--selftest` |
| `scripts/prefilter.py` | 依風險模式評分檔案；切成 150–200 行的片段，相鄰片段重疊 30 行，保留真實行號 |
| `prompts/01_state_machine.md` … `04_invariants_edges.md` | 四個小模型提示詞（在 `claude-haiku-5-5` 上實測為 256、267、277、280 token，每個都少於 300，只輸出 JSON，沒有發現時回 `{"findings": []}`，每筆都要附 `exact_quote`） |
| `scripts/run_small_llm_audit.py` | 呼叫 OpenAI 相容端點，經過 Grounding Gate 之後輸出 JSON 報告 |
| `scripts/test_grounding_gate.py` | Grounding Gate 的單元測試：真實引文會被接受，偽造的會被拒絕 |
| `scripts/fixture_web.py.txt` | Grounding Gate 單元測試的固定輸入（刪除前的 `cli/web.py`） |
| `out/` | 執行結果（`slices.json`、`llm_audit_report.json`），可以隨時刪除 |

## 快速開始

```bash
bash verify-penna/run_all.sh --selftest        # 語法檢查 + Grounding Gate 單元測試 + prefilter 實跑，不需模型
bash verify-penna/run_all.sh --static          # 需要 LLM_BASE_URL、LLM_MODEL（與 LLM_API_KEY）
bash verify-penna/run_all.sh --all             # 上面兩項全部執行；沒有 LLM_* 變數時 static 會失敗並說明，其他步驟照跑，exit 1
```

`run_all.sh` 也接受後面附加參數，會轉交給對應的腳本：

```bash
# 只稽核 runtime/loop.py，先看會花多少 token
bash verify-penna/run_all.sh --static --paths runtime/loop.py --dry-run
```

### 環境變數

| 變數 | 用在 | 說明 |
|---|---|---|
| `LLM_BASE_URL` | 靜態稽核 | OpenAI 相容端點，例如 `http://127.0.0.1:8080/v1`（penna 的 `.env.example` 預設值），或 `https://api.anthropic.com/v1/` |
| `LLM_MODEL` | 靜態稽核 | 例如 `qwen2.5-coder-7b-instruct`、`claude-haiku-5-5` |
| `LLM_API_KEY` | 靜態稽核 | 本機伺服器可以留空。腳本不會把它印出來，也不會寫進報告 |
| `PYTHON` | `run_all.sh` | 要用的直譯器。預設依序找 `.venv/Scripts/python.exe`、`.venv/bin/python`、`python3`、`python` |

部署後驗證的自架模式不需要任何環境變數。它會清掉繼承來的 `AGENT_*`、`OPENAI_*`、`PENNA_*` 變數，把 `HOME` 和 `USERPROFILE` 指到暫存資料夾，再把 penna 指向假模型。

## Step 1：盤點

下面的行號是撰寫這份盤點時的位置，程式改過之後可能已經移動。

### 1.1 狀態機

**A. penna web 的一次執行與確認卡**（`cli/web.py`）。狀態由三個欄位組合而成：`running`（`asyncio.Task` 或 None）、`pending` 與 `questions`（以 `tool_call_id` 為鍵、值為 Future 的字典）。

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
| Running 時再送 `/ask` | 409 | 409 | 部署後測試 `race_ask`，16 個請求同時送出，結果正好 1 個 200、15 個 409 |
| 同一張卡回答兩次 | 第二次 404 | 404 | `race_answer` 有 16 個同時的回答 |
| 用確認卡格式回答提問 | 400 | 400 | `ask_user_answer_shape` |
| 停止後才回答 | 404 | 404 | `stop_cancels_card` |
| `{"allow": "false"}`（字串） | 拒絕 | 拒絕：只有 JSON `true` 才允許 | `security_regressions` |
| `{"always": "false"}` | 不記住 | 不記住：只有 JSON `true` 才記住 | `security_regressions` |

會不會卡住：這三個欄位都只存在記憶體裡。程序結束後全部消失，不會留下需要回收的中間狀態。卡片和提問各有 600 秒逾時，所以 `pending` 和 `questions` 不會永遠留著。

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

可能卡住的情況：認領任務的程序如果在**另一台主機**上結束，它的任務會永遠停在 `in_progress`。原因是 `_claimer_is_gone` 對其他主機一律回 False（`store.py:287-289`）。

**D. Agent 迴圈的終止原因**（`runtime/events.py`；`runtime/loop.py:902` 會送出 Done）共有八種：`end_turn`、`interrupted`、`token_budget`、`hook_stop`、`max_turns`、`blocked`、`stop_blocked`、`error`。執行被取消時，Done 只會寫進 session 檔，不會送給呼叫端（`loop.py:892-898`）。所以 penna web 停止之後，頁面不會收到 done 事件。

### 1.2 共享狀態與鎖

| 資源 | 寫入者 | 保護方式 | 風險 |
|---|---|---|---|
| `WebApp.running`、`pending`、`questions` | 每個 HTTP 連線各自的協程 | 單一事件迴圈；檢查與指派之間沒有 `await` 會讓出執行權 | 低（實測 16 個同時請求都正確） |
| 上傳檔案 | 多個 `/upload` | `open(..., "xb")`，也就是 O_EXCL（`web.py:254`） | 實測 16 個同時上傳，只有 1 個成功 |
| `.agent/tasks/<list>/*.json` | 多個 agent 與程序 | 跨程序的檔案鎖（`msvcrt.locking` 或 `fcntl.flock`，`store.py:54-88`），加上 tmp 檔與 `os.replace`（`:156-160`） | 鎖超過 10 秒會丟 TaskError（`:138-144`） |
| `.agent/settings.local.json`（記住的「一律允許」） | 多個 agent 與程序 | **沒有鎖**：先讀、再改、再用固定的 `.json.tmp` 取代（`context/settings.py:349-363`） | 兩個程序同時寫入時可能遺失其中一筆（lost update） |
| `trust.json` | 每個 penna 程序 | **沒有鎖**：清單在啟動時讀一次（`permission/trust.py:124-135`），`_save` 用 tmp 加 replace，並把 OSError 吞掉（`:141-149`） | 兩個程序各自存檔時，後寫的覆蓋先寫的 |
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
| penna web 上傳 | 不重試 | 先佔住檔名，再寫內容；任何一步失敗都會刪掉剛建立的檔案 |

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

- `prefilter.py` 的預設門檻是 `--min-score 40`。一次實際執行的例子：掃描 71 個檔案，保留 27 個，切成 95 段。`--include` 可以強制保留某個檔案，`--top N` 只取分數最高的 N 個。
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
- **被接受的發現只是線索，不是已證實的缺陷**。Grounding Gate 只能證明「引文是真的」，不能證明「推論是對的」。每一項都要經過人工分類：成立、假設、被實測推翻，或屬於刻意的設計。

## 驗證盲區

- **Grounding Gate 的限制**：它只擋得住捏造的引文，擋不住推論錯誤；也可能讓一段真實、但與結論無關的引文通過。
