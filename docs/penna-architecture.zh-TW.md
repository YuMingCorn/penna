# penna 架構導讀：該讀什麼、按什麼順序讀

這份文件寫給第一次打開這個 repo 的人。它給你兩條閱讀路線、一張「要改 X，先讀 Y」的對照表，以及改完之後怎麼驗證。

逐步建構的圖解版在 [penna-architecture.html](penna-architecture.html)：用瀏覽器打開，按「下一步」或方向鍵，一次加一層。

## 先看這裡

1. penna 是在終端機裡執行的程式助理：它把你的請求送給 OpenAI 相容的模型端點（或 Anthropic、Gemini、Codex 的原生雲端 API），再依模型的回覆執行工具，例如讀寫檔案、執行 Bash、擷取網頁。
2. 一次請求是一串型別明確的事件：`src/penna/runtime/loop.py::query` 一輪一輪地呼叫模型、執行模型要的工具，直到模型回答完成或碰到上限。
3. 每個工具呼叫執行前都會經過 `before_tool` hook 與權限引擎 `src/penna/permission/engine.py::PermissionEngine`；只有判定為「詢問」時才會問你。
4. 程式碼在 `src/penna/` 下分成八個子套件：`cli`（介面）、`runtime`（請求迴圈）、`model`（模型用戶端與模型池）、`tools`（工具）、`permission`（權限）、`task`（任務與子 agent）、`context`（設定、對話存檔、記憶、壓縮）與 `utils`（不依賴其他子套件的小函式）。
5. 想從你看得到的畫面開始讀，走「由上而下」；想先懂資料型別再往上組裝，走「由下而上」；要改某個功能，直接查「要改 X，先讀 Y」。

## 怎麼使用這份文件

- 程式碼的位置一律寫成「路徑::符號」，例如 `src/penna/runtime/loop.py::TurnRunner.start`。打開檔案後搜尋符號名稱即可。這份文件不寫行號，因為行號一改程式就過時。
- `python scripts/check_doc_refs.py` 會檢查 README、`docs/` 下的 Markdown 與 HTML 頁裡的路徑與符號是否還存在；`tests/test_doc_refs.py` 讓每次 pytest 都跑這個檢查。
- 會隨程式變動的數字（模組數、例外數）都標了「0.0.207 時」。重新計算的指令寫在旁邊。

### 先認識幾個名詞

| 名詞 | 意思 | 在程式裡 |
|---|---|---|
| 請求 | 你送出一則訊息，到 penna 產生 `Done` 事件為止 | `src/penna/runtime/loop.py::query` |
| 輪 | 呼叫一次模型，再執行這次回覆裡的所有工具呼叫 | `src/penna/runtime/loop.py::TurnRunner` |
| 事件 | 迴圈送出的每一件事：文字片段、工具呼叫、工具結果、壓縮、結束 | `src/penna/runtime/events.py::Event` |
| agent | 一組設定、共用服務與自己的狀態；你直接對話的是 lead，它派出的是子 agent | `src/penna/runtime/agent.py::Agent` |
| 模型池 | 所有模型節點與角色分流；每一次模型呼叫都經過它 | `src/penna/model/pool.py::ModelPool` |
| 角色 | 模型呼叫的用途：`lead`、`subagent`、`classifier`、`compact` | `src/penna/model/pool.py::VALID_ROLES` |
| 權限模式 | 沒有規則命中時怎麼處理工具呼叫，共六種，例如 `default`、`plan`、`auto` | `src/penna/permission/modes.py::MODES` |
| hook | 在固定時間點執行的指令、HTTP 呼叫、模型呼叫或 Python 函式 | `src/penna/runtime/hooks.py::HookDispatcher` |
| 對話存檔 | 每段對話一個只往後附加的 `.jsonl` 檔，在 `~/.penna/projects/<專案路徑的代號>/` | `src/penna/context/session.py::Session` |
| trace | 每次模型呼叫與工具呼叫的完整紀錄，預設在 `~/.penna/projects/<專案路徑的代號>/traces/`；設成 `trace_dir=project` 時在 `<工作目錄>/.penna/traces/` | `src/penna/runtime/trace.py::Trace` |

## 路線一：由上而下（從 `penna` 指令到葉模組）

這條路線跟著一次啟動與一次請求往下走。每一步寫出要打開的檔案與符號、它負責什麼，以及它把什麼資料交給下一步。

### 第 1 步：入口

- 打開：`pyproject.toml` 的 `[project.scripts]`，它把 `penna` 指向 `penna.cli:main`。`python -m penna` 走 `src/penna/__main__.py`，結果相同。
- 打開：`src/penna/cli/__init__.py::main` 與 `src/penna/cli/args.py::parse_args`。
- 負責：`--version`、`-h`、`--help` 在這裡就回答，不載入 agent。`penna setup` 改寫成 `--init`，`penna web` 改寫成 `--web`，`penna config` 與 `penna skills` 改寫成對應的斜線指令（`src/penna/cli/args.py::SUBCOMMANDS`）。
- 負責：`src/penna/cli/bootstrap.py::BootstrapState` 記下啟動的每個時間點。設 `PENNA_PROFILE_STARTUP=1` 時，結束前會印出這張表。
- 交給下一步：命令列參數與 `BootstrapState`。

### 第 2 步：啟動與信任檢查

- 打開：`src/penna/cli/launch.py::main` 與 `src/penna/cli/launch.py::run_fullscreen`。
- 負責：決定走全螢幕還是一般模式。全螢幕時，先用 `src/penna/cli/trust_gate.py::ensure_workspace_trust` 問你是否信任這個資料夾，再開全螢幕畫面 `src/penna/cli/screen.py::FullScreen`，然後才在背景執行緒匯入 `cli.app`。這樣第一個畫面不必等整個 agent 載入。
- 負責：一般模式（`--no-tui`、`-p`、`penna web`、子指令）直接交給 `src/penna/cli/app.py::main`。
- 信任檢查只看專案設定裡會在啟動或編輯後自動執行的項目：command 與 http hook、`postEditChecks`、MCP 伺服器、改寫模型端點的設定，以及專案 `.env` 裡的端點變數。掃描在 `src/penna/permission/trust.py::scan_workspace_risks`，信任清單由 `src/penna/permission/trust.py::TrustStore` 存在 `~/.penna/trust.json`。
- 交給下一步：參數、信任結果，以及已經開好的畫面（全螢幕時）。

### 第 3 步：組裝 agent

- 打開：`src/penna/cli/app.py::build`。
- 負責：把設定檔與環境變數變成一個可以執行的 `Agent`。順序如下：
  1. `src/penna/context/settings.py::load_settings` 合併三層 `settings.json`；`src/penna/context/config.py::Config` 讀環境變數與 `.env`。
  2. `src/penna/permission/engine.py::PermissionEngine.from_strings` 用 allow、ask、deny 規則建立權限引擎。
  3. `src/penna/model/pool.py::ModelPool.from_settings` 建立模型池。
  4. `src/penna/context/session.py::Session` 建立新的對話存檔，或用 `--continue`、`--resume` 載入舊的。
  5. `src/penna/runtime/agent.py::RuntimeServices` 放整棵 agent 樹共用的東西：權限、hook、模型池、背景工作、檢查點。
  6. `src/penna/runtime/agent.py::Agent` 掛上工具 `src/penna/tools/__init__.py::default_tools`，再用 `Agent.use_project`、`Agent.use_tasks`、`Agent.enable_subagents`、`Agent.use_worktrees`、`Agent.use_browser` 加上專案說明、任務、子 agent、worktree 與瀏覽器。
  7. `src/penna/runtime/hooks.py::HookDispatcher.load_settings` 載入 `settings.json` 裡的 hook。
- 交給下一步：一個 `Agent` 與它的 `Config`。

### 第 4 步：互動迴圈與畫面

- 打開：`src/penna/cli/app.py::run_session` 與 `src/penna/cli/app.py::run_once`。
- 負責：`run_session` 探測模型、處理 `-p` 與 `penna web`、顯示歡迎畫面，然後進入互動迴圈。你輸入的一行由 `src/penna/cli/input_layer.py::InputRouter` 讀取。斜線開頭的一行交給 `src/penna/cli/commands.py::dispatch`；其他內容交給 `run_once`，它呼叫 `query` 並把每個事件交給 `src/penna/cli/render.py::Renderer`。
- 負責：請求執行中你打的字是「中途指示」，由 `src/penna/cli/steering.py::SteerInput` 收集，在下一輪開始時送進模型。
- 負責：權限詢問由 `src/penna/cli/app.py::make_permission_prompt` 建立，它就是傳給 `query` 的 `can_use_tool`。
- 交給下一步：一則使用者訊息、`Agent`，以及 `can_use_tool`。

### 第 5 步：請求迴圈（runtime）

- 打開：`src/penna/runtime/loop.py::query` 與 `src/penna/runtime/loop.py::TurnRunner`。
- 負責：一次請求的所有階段。每個階段是 `TurnRunner` 的一個方法，可以單獨測試：
  - `TurnRunner.start`：修補上次中斷留下的對話、挑記憶、寫入第一則使用者訊息。
  - `TurnRunner.evaluate_termination`：唯一決定要不要結束的地方。它看上一輪的結果（`FirstTurn`、`ToolsRan`、`Answered`、`ModelFailed`、`RepetitionCut`）與上限，回傳 `NextTurn` 或 `Stop`。
  - `TurnRunner.prepare_turn`：上下文溢位時強制壓縮、寫入 `on_stop` hook 的回饋、取出背景工作的通知與中途指示。
  - `TurnRunner.stream_model_turn`：串流模型的回覆。參數已完整、而且是唯讀的工具呼叫，會在串流還沒結束時先開始執行（`src/penna/runtime/executor.py::StreamingToolExecutor.maybe_launch`）。
  - `TurnRunner.execute_tool_batch`：執行這一輪的所有工具呼叫，結果依呼叫順序寫回對話。
  - `TurnRunner.finalize`：唯一的出口，產生 `Done` 事件。中斷走 `TurnRunner.interrupt`，程式錯誤走 `TurnRunner.crash`。
- 交給下一步：訊息清單與工具定義交給模型；工具呼叫交給執行器。

### 第 6 步：模型用戶端與模型池（model）

- 打開：`src/penna/model/pool.py::ModelPool`、`src/penna/model/pool.py::FailoverModel`、`src/penna/model/client.py::OpenAIModel.stream`。
- 負責：`ModelPool.for_role` 依角色選節點，`ModelPool.failover` 把它包成 `FailoverModel`。連線錯誤、逾時、502、503、504 時，`FailoverModel` 換到備用節點；`src/penna/model/pool.py::CircuitBreaker` 暫時跳過一直失敗的節點。
- 負責：`OpenAIModel.stream` 用 `httpx` 送出 `/chat/completions`，自己解析 SSE，把回覆轉成事件：`TextDelta`、`ThinkingDelta`、`ToolCallStart`、`ToolCallArgsDelta`、`Usage`。思考內容由 `src/penna/model/thinking.py::ThinkSplitter` 分開；模型陷入重複時由 `src/penna/model/repetition.py::RepetitionDetector` 切斷。
- 負責：雲端原生 API 在 `src/penna/model/providers/`：`src/penna/model/providers/base.py::ProviderModel` 繼承 `OpenAIModel`，每家（`AnthropicModel`、`GeminiModel`、`CodexModel`）只改請求格式與回應解析，對外一樣送出上面那些事件，所以模型池、備援與 agent loop 不必分辨地端或雲端。節點的 `provider` 欄位由 `src/penna/model/providers/__init__.py::make_model` 決定用哪個類別；`ProviderModel.check_model` 讓 `/model` 切換前先確認模型存在，`ProviderModel.full_name` 把 `sonnet` 這類簡稱換成完整名稱。
- 負責：各推論引擎的差異集中在 `src/penna/model/dialect.py::DIALECTS`，一個引擎一列 `EngineDialect`：vllm、sglang、llamacpp、ollama 與 generic。
- 交給下一步：事件流回到 `TurnRunner.stream_model_turn`。

### 第 7 步：工具執行與權限檢查（runtime、permission、tools）

- 打開：`src/penna/runtime/executor.py::StreamingToolExecutor`。
- 負責：每個工具呼叫依序經過這些步驟：
  1. `before_tool` hook（可以擋下，也可以改寫參數）。
  2. 權限判定 `src/penna/permission/engine.py::PermissionEngine.check_async`：先看 deny 規則與硬拒絕清單，再看 ask 規則，再看 allow 規則；都沒命中才輪到權限模式的預設。`auto` 模式下，不是由 ask 規則產生、也不涉及受保護檔案的「詢問」，交給 `src/penna/model/classifier.py::PermissionClassifier` 決定。
  3. 判定為「詢問」時呼叫 `can_use_tool`，也就是問你。
  4. 執行工具 `src/penna/tools/base.py::Tool`，有時間限制。
  5. `after_tool` hook（檔案修改後還有 `after_edit`）。
  6. 產生 `ToolResult` 事件。
- 負責：同一個呼叫（同工具、同參數）連續失敗 3 次後，`src/penna/runtime/executor.py::CallBreaker` 直接拒絕這個呼叫。這個呼叫成功，或任何一個不是唯讀的呼叫成功，計數就清掉。
- 工具本身：`src/penna/tools/base.py::ToolRegistry` 存放所有工具；`src/penna/tools/__init__.py::default_tools` 列出內建工具。子 agent 是 `src/penna/runtime/subagent.py::agent_tool` 建立的 `Agent` 工具。
- 交給下一步：`ToolResult` 寫回對話，回到第 5 步的下一輪。

### 第 8 步：上下文（context）

這一層是其他層都會讀的資料。

- 設定：`src/penna/context/config.py::Config` 與 `src/penna/context/config.py::CONFIG_SPECS`（`/config` 能改的鍵）；`src/penna/context/settings.py::Settings` 是三層 `settings.json` 合併後的結果。
- 對話存檔：`src/penna/context/session.py::Session`。程式當掉後，`Session.load` 會切掉寫到一半的最後一行，並把沒完成的工具呼叫補上結果（`src/penna/context/session.py::Recovery`）。
- 記憶：`src/penna/context/memory.py::resolve_layout` 決定記憶資料夾的位置。`memory_select` 開啟時（預設關閉，用 `AGENT_MEMORY_SELECT=1` 開啟），`src/penna/context/memory.py::select_relevant_memories` 在每次請求開始時挑出相關的記憶。
- 壓縮：`src/penna/context/compact.py::CompactionConfig` 有兩個門檻。第 1 層 `clear_old_tool_outputs` 清除較舊的工具輸出；第 2 層 `summarize` 請模型摘要較早的對話。壓縮模型和主模型在同一個伺服器時，`src/penna/runtime/loop.py::_summary_on_main_prefix` 把摘要指示接在主對話下一次會送的請求後面（同樣的系統提示、訊息與工具清單），本機伺服器的前綴快取整段都吃得到；伺服器不同、整段放不進視窗或模型沒給出摘要時，退回不帶工具的冷請求。門檻的算法見「要改 X，先讀 Y」的壓縮那一列。
- 系統提示：`src/penna/context/prompt.py::static_system_blocks`。
- 專案說明與 Skill：`src/penna/context/project.py::ProjectContext`。

## 路線二：由下而上（從工具函式到 TUI）

這條路線從不依賴其他模組的檔案開始，一層一層往上。每一層只依賴它下面的層，所以讀到某一層時，它用到的東西你都已經讀過。

### 先說清楚：子套件之間有循環，模組之間沒有

如果只看子套件，`context`、`model`、`permission`、`runtime`、`task`、`tools` 這六個子套件在匯入時互相依賴，形成一個循環。原因是小型的共用模組放在較高層的子套件裡。例如 `src/penna/runtime/events.py` 和 `src/penna/runtime/limits.py` 屬於 `runtime`，但 `model` 也用它們。

如果看單一模組，匯入時沒有任何循環（0.0.207 時：90 個模組，0 個匯入時的模組循環）。所以下面的層次是依模組排的，不是依子套件排的。

這個結構由 `tests/test_architecture_layers.py` 守住：

- `tests/test_architecture_layers.py::SUBPACKAGE_LAYERS_TOP_FIRST` 定義子套件由上到下的順序。
- `tests/test_architecture_layers.py::UPWARD_IMPORT_EXCEPTIONS` 列出所有允許的「往上匯入」（0.0.207 時共 29 筆，其中 15 筆指向 `runtime.events` 或 `runtime.limits`）。新增往上匯入而沒有登記，測試會失敗。
- `tests/test_architecture_layers.py::test_top_level_imports_never_form_a_module_cycle` 確保模組之間不會出現匯入時的循環。

在函式裡面延後執行的匯入（deferred import）也不能形成模組循環。`tests/test_architecture_layers.py::test_no_module_cycle_even_through_deferred_imports` 把延後匯入也算進去檢查循環；`tests/test_architecture_layers.py::test_no_deferred_import_dodges_a_module_cycle` 確保沒有任何延後匯入是為了躲開循環才放進函式裡。

重新計算這些數字：

```bash
PYTHONUTF8=1 python scripts/coupling_report.py
```

### 第 0 層：最底層的模組

先讀這些。它們在匯入時幾乎不匯入 penna 的其他模組：唯一的例外是 `src/penna/runtime/events.py` 匯入 `src/penna/model/repetition.py`。

| 模組 | 重要型別或函式 | 為什麼先讀 |
|---|---|---|
| `src/penna/utils/` | `src/penna/utils/file_lock.py::file_lock`、`src/penna/utils/json_text.py::loads_untrusted`、`src/penna/utils/redact.py::redact`、`src/penna/utils/temp_files.py::sibling_temp`、`src/penna/utils/private_files.py::create_private_text` | 跨程序的檔案鎖、解析不可信的 JSON、遮蔽金鑰、只有擁有者能讀寫的暫存檔與私人檔案。這些模組只用標準函式庫，任何一層都可以用。 |
| `src/penna/runtime/events.py` | `Event`、`TextDelta`、`ToolCall`、`ToolResult`、`Done`、`TerminalCompleted` 等結束原因 | 整個系統的共同語言。模型產生事件，迴圈轉送事件，畫面顯示事件。 |
| `src/penna/runtime/limits.py` | `src/penna/runtime/limits.py::RunLimits`、`src/penna/runtime/limits.py::BudgetLedger`、`src/penna/runtime/limits.py::bounded_gather` | 一次請求共用的 token 預算與子 agent 總數上限。 |
| `src/penna/runtime/usage.py` | `src/penna/runtime/usage.py::UsageTracker` | 每個 agent 的 token 用量。寫入時一路加到上層，所以 lead 的合計就是整段對話的用量。 |
| `src/penna/model/dialect.py`、`src/penna/model/endpoint.py`、`src/penna/model/thinking.py`、`src/penna/model/repetition.py` | `EngineDialect`、`src/penna/model/endpoint.py::Endpoint`、`ThinkSplitter`、`RepetitionDetector` | 推論引擎的差異、同一個伺服器共用的並發上限、思考內容切分、重複偵測。 |
| `src/penna/permission/modes.py`、`src/penna/permission/bash_policy.py`、`src/penna/permission/checkpoint.py` | `MODES`、`src/penna/permission/bash_policy.py::is_read_only_bash`、`src/penna/permission/checkpoint.py::CheckpointManager` | 六種權限模式、唯讀 Bash 指令的判斷、`/rewind` 用的檔案檢查點。 |
| `src/penna/tools/schema.py`、`src/penna/tools/shell.py`、`src/penna/tools/documents.py` | `src/penna/tools/schema.py::validate_args` | 工具參數的檢查、跨平台的子程序啟動與終止、把 Office 文件與 PDF 轉成文字。 |
| `src/penna/context/project.py`、`src/penna/task/worktree.py` | `ProjectContext`、`src/penna/task/worktree.py::WorktreeManager` | 專案說明檔與 Skill 的探索、git worktree。 |

往上之前，你應該能回答：一個 `Done` 事件帶了哪些結束原因？為什麼 `bash -c 'rm x'` 這種會執行別的指令的寫法不能算唯讀？（看 `src/penna/permission/bash_policy.py` 的說明。）

### 第 1 到 2 層：設定、壓縮與工具的基礎

- `src/penna/context/config.py`：`Config`、`CONFIG_SPECS`、`src/penna/context/config.py::PROFILE_REGISTRY`（local 與 frontier 模型的預設值表）、`src/penna/context/config.py::user_config_dir`（`~/.penna`，`PENNA_HOME` 可改位置）。
- `src/penna/context/compact.py`：`CompactionConfig`、`src/penna/context/compact.py::estimate_tokens`。
- `src/penna/tools/base.py`：`Tool`、`ToolContext`、`ToolOutput`、`ToolRegistry`。一個工具有送給模型的名稱、說明與參數的 JSON Schema，一個執行函式 `run`，以及 penna 自己用的欄位，例如 `kind`、`read_only`、`timeout_s`、`defer`。
- `src/penna/task/store.py::TaskStore`：待辦清單，存在 `.penna/tasks/<清單名稱>/`，每個任務一個 JSON 檔，多個 agent 共用。`src/penna/task/runner.py::BackgroundTaskRunner`：背景工作的狀態機（pending → running → completed、failed 或 killed）。
- `src/penna/context/settings.py`：`Settings`、`load_settings`。
- `src/penna/model/sampling.py`：取樣參數（`temperature`、`top_p` 等）。值依「全域 < 節點 < 角色」疊加。
- `src/penna/runtime/trace.py`：`Trace`、`src/penna/runtime/trace.py::TracedAuxModel`。
- `src/penna/context/memory.py`、`src/penna/context/prompt.py`：記憶資料夾與系統提示。

往上之前，你應該能回答：兩個 `.env` 檔設了同一個變數時，哪一個贏？三層 `settings.json` 設了同一個鍵時，哪一層贏？（答案在 `src/penna/context/config.py::load_env` 與 `src/penna/context/settings.py` 開頭的說明。）

### 第 3 到 4 層：模型用戶端、權限引擎、工具

- `src/penna/model/client.py`：`OpenAIModel`、`src/penna/model/client.py::ModelClient`（模型要符合的介面）、`src/penna/model/client.py::explain_model_error`。
- `src/penna/context/session.py`：`Session`。
- `src/penna/runtime/hooks.py`：`HookDispatcher`、`src/penna/runtime/hooks.py::HOOK_EVENTS`。
- `src/penna/permission/trust.py`：`TrustStore`、`scan_workspace_risks`。
- `src/penna/tools/` 下的各個工具：`bash.py`、`files.py`、`web.py`、`ask_user.py`、`mcp.py`、`tasks.py` 等。
- `src/penna/model/pool.py`：`ModelPool`、`FailoverModel`、`CircuitBreaker`。
- `src/penna/permission/engine.py`：`PermissionEngine`、`src/penna/permission/rules.py::parse_rule`、`src/penna/permission/engine.py::Decision`。

往上之前，你應該能回答：一條 `Bash(git status:*)` 規則怎麼被解析？一個節點失敗時，`FailoverModel` 怎麼選下一個？

### 第 5 到 7 層：執行器、agent、迴圈

- `src/penna/runtime/executor.py`：`StreamingToolExecutor`、`CallBreaker`、`src/penna/runtime/executor.py::PermissionResult`。
- `src/penna/model/classifier.py`：`PermissionClassifier`。
- `src/penna/runtime/subagent.py`：`agent_tool`。
- `src/penna/runtime/agent.py`：`Agent`、`src/penna/runtime/agent.py::RunConfig`（不可變的設定；要改就用 `Agent.reconfigure` 換掉整個值）、`RuntimeServices`、`src/penna/runtime/agent.py::AgentScope`（每個 agent 自己的工作目錄、模型、工具、對話存檔與用量）。
- `src/penna/runtime/loop.py`：`query`、`TurnRunner`。

往上之前，你應該能回答：一個唯讀的工具呼叫為什麼能在模型還沒說完時就開始執行？取消請求時，已經開始的工具會怎樣？

### 最上層：介面（cli）

`cli` 子套件在最上面。它的模組分布在第 0 層到第 9 層：小零件在下面，`cli.app` 在最頂端。它依賴所有其他子套件，其他子套件都不匯入它（`tests/test_architecture_layers.py::test_domain_layers_never_import_cli`）。

- 小零件：`src/penna/cli/theme.py`（配色）、`src/penna/cli/keymap.py`（按鍵）、`src/penna/cli/term.py`（終端機能力）、`src/penna/cli/tui_state.py::AppStateStore`（畫面狀態）。
- 畫面：`src/penna/cli/screen.py::FullScreen`、`src/penna/cli/render.py::Renderer`、`src/penna/cli/render.py::status_line`、`src/penna/cli/views.py`。
- 輸入：`src/penna/cli/input_layer.py::InputRouter`、`src/penna/cli/steering.py::SteerInput`。
- 指令：`src/penna/cli/commands.py`（斜線指令）、`src/penna/cli/panel.py::SettingsPanel`（`/settings` 打開的 Settings 頁；`/usage`、`/status`、`/stats` 打開它的其他分頁）。
- 瀏覽器介面：`src/penna/cli/web.py::WebApp`、`src/penna/cli/web_page.py`。
- 最上層：`src/penna/cli/app.py`（`build`、`run_session`）。它匯入 35 個模組（0.0.207 時，含延後匯入），是全專案最多的。

## 要改 X，先讀 Y

每一列寫出要先讀的符號，以及改完後要跑的測試。測試路徑可以直接交給 pytest，例如 `python -m pytest tests/test_hooks.py`。

| 要改什麼 | 先讀 | 守住它的測試 |
|---|---|---|
| 新增一個工具 | `src/penna/tools/base.py::Tool`、`src/penna/tools/__init__.py::default_tools`；參考一個現有工具，例如 `src/penna/tools/files.py` | `tests/test_tool_arguments.py`、`tests/test_props_tools.py`、`tests/test_tool_hiding.py::test_only_tools_a_bare_deny_rule_blocks_are_hidden` |
| 新增一個斜線指令 | `src/penna/cli/commands.py::command`（裝飾器）、`src/penna/cli/commands.py::COMMANDS`、`src/penna/cli/commands.py::dispatch` | `tests/test_commands.py::test_help_lists_every_handler`、`tests/test_cov_cli_commands.py` |
| 新增一個命令列旗標或子指令 | `src/penna/cli/args.py::parse_args`、`src/penna/cli/args.py::SUBCOMMANDS`、`src/penna/cli/launch.py::main` | `tests/test_cov_cli_commands.py::test_parse_args_flags`、`tests/test_cli_readability.py::test_parse_args_routes_subcommands_and_keeps_empty_values`、`tests/test_startup_bootstrap.py` |
| 改權限規則的語法或比對 | `src/penna/permission/rules.py::parse_rule`、`src/penna/permission/rules.py::Rule`、`src/penna/permission/engine.py::PermissionEngine._rule_check` | `tests/test_permissions.py::test_parse_rule`、`tests/test_prove_permission.py`、`tests/test_props_permission.py`、`tests/test_rule_path_spellings.py` |
| 改某個權限模式的行為 | `src/penna/permission/modes.py::MODES`、`src/penna/permission/engine.py::PermissionEngine.check_async` | `tests/test_permission_modes.py::test_six_modes_and_labels`、`tests/test_permission_modes.py::test_auto_uses_classifier_for_asks_only` |
| 改受保護的檔案清單 | `src/penna/permission/engine.py::PROTECTED_NAMES`、`src/penna/permission/engine.py::PermissionEngine.suggest_rules` | `tests/test_user_config_protection.py`、`tests/test_prove_permission.py` |
| 改唯讀 Bash 指令的判斷 | `src/penna/permission/bash_policy.py::is_read_only_bash`。這個檔案由維護者鎖定，penna-lint 不掃描它（`scripts/penna_lint.py::SEALED_PATHS`） | `tests/test_prove_bash_policy.py`、`tests/test_bash_command_wrappers.py`、`tests/test_bash_opaque_commands.py` |
| 新增推論引擎的差異處理 | `src/penna/model/dialect.py::EngineDialect`、`src/penna/model/dialect.py::DIALECTS`、`src/penna/model/dialect.py::parse_engine` | `tests/test_engine_dialect.py::test_every_field_is_set_differently_by_at_least_one_dialect`、`tests/test_engine_dialect.py::test_the_dialect_table_is_frozen`、`tests/test_props_model_engine.py` |
| 改壓縮的門檻 | `src/penna/context/compact.py::CompactionConfig.for_window`、`src/penna/context/config.py::compaction_for`。清除點 = 視窗 × `compact_clear_ratio`（預設 0.5），摘要點 = 視窗 × `compact_threshold`（預設 0.8）；local 模型另外封頂在 64,000 與 100,000 token（`src/penna/context/config.py::PROFILE_REGISTRY`） | `tests/test_compact_thresholds.py::test_thresholds_by_window_and_profile`、`tests/test_prove_compact.py`、`tests/test_compact.py` |
| 改壓縮的做法（清什麼、摘要什麼、保留什麼） | `src/penna/context/compact.py::clear_old_tool_outputs`、`src/penna/context/compact.py::summarize`、`src/penna/context/compact.py::summarize_on_main_prefix`、`src/penna/context/compact.py::select_recent_tail`、`src/penna/runtime/loop.py::compact_now` | `tests/test_compact.py`、`tests/test_compact_keep.py`、`tests/test_p0_compaction_memory.py`、`tests/test_cache_safe_summary.py` |
| 新增一個 hook 事件 | `src/penna/runtime/hooks.py::HOOK_EVENTS`、`src/penna/runtime/hooks.py::HookDispatcher`；觸發點在 `src/penna/runtime/executor.py` 與 `src/penna/runtime/loop.py` | `tests/test_hooks.py::test_six_events_three_configurable_types_and_four_executors`、`tests/test_hook_denied_output.py` |
| 改 TUI 的狀態列 | `src/penna/cli/render.py::status_line`、`src/penna/cli/views.py::status_view`、`src/penna/cli/tui_state.py::AppState` | `tests/test_statusline.py`、`tests/test_screen.py`、`tests/terminal/` |
| 改全螢幕的按鍵 | `src/penna/cli/keymap.py::add_prompt_bindings`、`src/penna/cli/screen.py::FullScreen` | `tests/test_keymap.py`、`tests/test_props_screen.py`、`tests/terminal/` |
| 新增一個配色主題 | `src/penna/cli/theme.py::THEMES`、`src/penna/cli/theme.py::Theme` | `tests/test_theme.py::test_every_theme_is_a_complete_palette` |
| 新增一個 `/config` 設定鍵或環境變數 | `src/penna/context/config.py::Config`、`src/penna/context/config.py::CONFIG_SPECS`、`src/penna/context/config.py::_ENV_NAMES`；local／frontier 預設不同的開關登記在 `src/penna/context/config.py::PROFILE_REGISTRY`，並寫進 `src/penna/.env.example` | `tests/test_env_template.py`、`tests/test_props_config.py`、`tests/test_state_and_config.py` |
| 新增一個 `settings.json` 的鍵 | `src/penna/context/settings.py::load_settings`、`src/penna/context/settings.py::Settings`；如果它會在啟動時執行專案的東西，也要加進 `src/penna/permission/trust.py::scan_workspace_risks` | `tests/test_prove_settings.py`、`tests/test_settings_file_robustness.py`、`tests/test_workspace_trust.py` |
| 新增模型角色或改換節點的規則 | `src/penna/model/pool.py::VALID_ROLES`、`src/penna/model/pool.py::ModelPool.for_role`、`src/penna/model/pool.py::FailoverModel`、`src/penna/model/pool.py::CircuitBreaker` | `tests/test_failover_all_roles.py`、`tests/test_failover.py`、`tests/test_model_pool.py`、`tests/test_props_model_pool.py` |
| 改模型錯誤的說明文字 | `src/penna/model/client.py::explain_model_error` | `tests/test_model_error_text.py::test_each_failure_gets_advice_and_keeps_the_details`、`tests/test_error_text_secrets.py` |
| 新增一種事件 | `src/penna/runtime/events.py::Event`；畫面在 `src/penna/cli/render.py::Renderer` 處理它 | `tests/test_prune_characterization_events.py::test_event_type_names_are_pinned`、`tests/test_run_record_events.py` |
| 改對話存檔的格式或當機後的復原 | `src/penna/context/session.py::Session`、`src/penna/context/session.py::Recovery` | `tests/test_session_wal.py`、`tests/test_sigkill_recovery.py`、`tests/test_prove_persistence.py` |
| 改執行上限（時間、並發、深度） | `src/penna/runtime/agent.py::RunConfig`、`src/penna/runtime/agent.py::DEFAULT_TOOL_TIMEOUT_S`、`src/penna/runtime/limits.py::RunLimits` | `tests/test_concurrency_limits.py`、`tests/test_concurrency_bounds.py`、`tests/test_limits.py` |
| 改記憶的位置或挑選方式 | `src/penna/context/memory.py::resolve_layout`、`src/penna/context/memory.py::select_relevant_memories` | `tests/test_auto_memory.py`、`tests/test_memory_select_switch.py`、`tests/test_props_memory.py` |
| 改系統提示 | `src/penna/context/prompt.py::static_system_blocks`、`src/penna/context/prompt.py::mode_blocks` | `tests/test_request_prefix.py::test_system_blocks_end_with_deferred_catalog_then_mode_blocks`、`tests/test_profiles.py` |
| 改子 agent | `src/penna/runtime/subagent.py::agent_tool`、`src/penna/runtime/agent.py::Agent.spawn_child`、`src/penna/runtime/agent.py::ChildSpec` | `tests/test_p0_task_and_subagent.py`、`tests/test_props_runtime_task.py`、`tests/test_concurrency_limits.py` |
| 改 MCP 伺服器的連線 | `src/penna/tools/mcp.py::MCPManager`、`src/penna/tools/mcp.py::MCPClient` | `tests/test_tool_search_and_mcp.py::test_mcp_client_end_to_end`、`tests/test_mcp_process_tree.py` |
| 改 `penna web` | `src/penna/cli/web.py::WebApp`、`src/penna/cli/web_page.py` | `tests/test_web.py`、`tests/test_web_security.py`、`tests/test_props_cli_web.py` |
| 改工作區信任檢查 | `src/penna/cli/trust_gate.py::ensure_workspace_trust`、`src/penna/permission/trust.py::scan_workspace_risks`、`src/penna/permission/trust.py::TrustStore` | `tests/test_workspace_trust.py`、`tests/test_trust.py`、`tests/test_props_permission_trust.py` |
| 新增一條 penna-lint 規則 | `scripts/penna_lint.py::Rule`、`scripts/penna_lint.py::RULES` | `tests/test_penna_lint.py::test_every_rule_has_a_positive_and_a_negative_case` |

## 安全網：怎麼驗證你的修改

| 工具 | 怎麼跑 | 它抓到什麼 |
|---|---|---|
| `scripts/verify.py` | `python scripts/verify.py`（改程式時）；`python scripts/verify.py --full`（合併前） | 快速模式先跑 penna-lint，再用 pytest-testmon 只跑受影響的測試；改到 `src/penna/cli/` 時也跑 `tests/terminal/`。`--full` 平行跑全部測試，再跑 `verify-penna/run_all.sh` 的 `--selftest` 與 `--post-deploy`。`--full` 需要 bash（Windows 上用 Git Bash）。`verify-penna` 的這兩項檢查不需要真的模型伺服器：`--post-deploy` 自己啟動一個用假模型的 `penna web`。 |
| `scripts/penna_lint.py` | `python scripts/penna_lint.py` | 用 AST 找已知的錯誤類型，例如沒寫 `encoding=` 的文字讀寫。舊的違規列在 `scripts/penna_lint_allowlist.txt`。結果必須是 `0 new, 0 stale`：新增違規或允許清單裡有已修好的項目都會失敗。`--list-rules` 列出每條規則與它要抓的錯誤。 |
| `tests/test_architecture_layers.py` | `python -m pytest tests/test_architecture_layers.py` | 匯入方向與耦合：沒登記的往上匯入、模組之間的匯入循環、子套件 `cli` 被下層匯入、模組讀取別的模組的私有名稱或改寫別的模組的全域變數。 |
| Hypothesis 性質測試 | `tests/test_props_*.py` | 用大量產生的輸入檢查不變式，例如「受保護的檔案不論路徑怎麼寫，每一種權限模式都一樣對待它」（`tests/test_props_permission.py::test_every_mode_treats_a_protected_file_the_same_whatever_its_spelling`）。設定固定隨機來源（`derandomize=True`），每次跑的例子相同。找到的反例用 `@example` 釘在測試上；不要用 `@seed`。 |
| 窮舉測試 | `tests/test_prove_*.py` | 在小的有限範圍裡列出所有組合，逐一檢查，例如每一種權限模式與規則的組合（`tests/test_prove_permission.py::test_deny_beats_ask_beats_allow_for_every_mode_and_rule_combination`）。 |
| `scripts/bump_version.py` 與 `.githooks/pre-commit` | `git config core.hooksPath .githooks`（每個 clone 一次）；`python scripts/bump_version.py "說明"` | 改到 `src/penna/` 而沒有升版的 commit，pre-commit 會拒絕。`bump_version.py` 升版時同時在 `CHANGELOG.md` 加一筆說明。pre-commit 也對暫存的檔案跑 `penna_lint.py --staged`。 |
| `scripts/coupling_report.py` | `python scripts/coupling_report.py` | 子套件之間的匯入矩陣、匯入循環、延後匯入。它只報告，不會失敗；規則由 `tests/test_architecture_layers.py` 執行。 |
| `scripts/check_doc_refs.py` | `python scripts/check_doc_refs.py` | README、`docs/*.md` 與 `docs/*.html`（`<code>` 標籤）裡寫到的路徑、`路徑::符號`、`penna.模組.符號` 與連結是否還存在；也擋下寫了行號的參照。`tests/test_doc_refs.py` 在每次 pytest 時跑它，也實際執行一次 `docs/penna-architecture-demo.py`。 |

在 Windows 的 cp950 語系下自己呼叫 pytest 時，先設 `PYTHONUTF8=1`。`scripts/verify.py` 會自動設定。

## 看一次真實的執行

[penna-architecture-demo.py](penna-architecture-demo.py) 用真的 `query`、執行器、任務清單、記憶挑選、hook 與對話存檔跑一次請求，只有模型是寫好的腳本。在 repo 根目錄執行：

```bash
PYTHONUTF8=1 PYTHONPATH=src python docs/penna-architecture-demo.py <一個空的暫存資料夾>
```

輸出會逐輪印出模型看到什麼、哪些 hook 執行了、產生了哪些事件，最後列出磁碟上留下的檔案。[penna-architecture-six-subsystems.html](penna-architecture-six-subsystems.html) 第 8 節逐步解說這次執行，其他各節說明任務、對話存檔、記憶與 hook 的細節。
