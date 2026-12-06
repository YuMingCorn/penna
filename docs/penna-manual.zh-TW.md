# penna 使用手冊

仿 Claude Code 的本地 coding agent，跑在任何 OpenAI 相容的 chat completions 端點之上：本機推論引擎（vLLM、SGLang、Ollama、llama.cpp、LM Studio 上的 Qwen 等模型）或雲端 API。見[連到推論引擎](#連到推論引擎)。

- 核心是 `query()`：一個 async generator，把一次使用者請求跑成一條型別化的事件流（思考、文字、工具呼叫、權限、壓縮等過程事件）。CLI 只是這條事件流的一個消費端。
- 不使用 LangGraph；模型層直接用 httpx 讀 chat completions 的 SSE 串流（不用 openai SDK），可直接取得 Qwen 的 `reasoning_content`。
- 工具名稱與權限規則語法沿用 Claude Code；penna 的設定、Skill 與說明檔，專案層放在 `<workdir>/.penna/`，使用者層放在 `~/.penna/`（`PENNA_HOME` 可改位置）。舊的 `.agent/` 與 `~/.agent/` 不再讀取，penna 也不會搬移它們。

---

## 需求

- Python 3.11 以上
- 一個 OpenAI 相容的 chat completions 端點（支援串流與 function calling），例如 vLLM、SGLang、Ollama、llama.cpp 或雲端 API
- 選用：`rg`（ripgrep，Grep 較快）、Git for Windows（Windows 上 Bash 工具優先使用 Git Bash；`penna skills add <git 網址>` 也需要 git）、Playwright（Browser 工具）

## 安裝

> 最簡單的方式是 README 的一行安裝指令，或 GitHub Releases 上的執行檔。下面是從原始碼安裝的方式。`pipx install` 尚未實測。

### 方式 A：直接從原始碼執行

```powershell
# 解壓原始碼，得到 <dir>\（裡面有 pyproject.toml）
cd <dir>
py -m venv .venv
.venv\Scripts\python.exe -m pip install -e .
.venv\Scripts\python.exe -m penna --workdir D:\code\your-repo
```

Linux／macOS 把路徑換成 `.venv/bin/python` 即可。

### 方式 B：安裝成 `penna` 指令

用 [uv](https://docs.astral.sh/uv/)（一行裝好，含獨立的 Python 環境）：

```powershell
uv tool install <dir>\penna     # 更新版本：加 --force
penna setup                              # 建立 %USERPROFILE%\.penna\.env
notepad $HOME\.penna\.env                # 填端點，見「連到推論引擎」
```

或用 pipx：

```powershell
py -m pip install --user pipx
py -m pipx ensurepath           # 執行後重開終端機
cd <dir>\penna
pipx install .                  # 更新版本：pipx install . --force
penna setup                      # 建立 %USERPROFILE%\.penna\.env（同 penna --init）
notepad $HOME\.penna\.env
```

找不到 `penna` 時，代表 Python 的 Scripts 目錄不在 `PATH`（uv 可用 `uv tool update-shell` 修正）；可改用 `py -m penna`。

### 方式 C：Windows 安裝程式

不需要 Python。執行 `penna-setup.exe`，開新的終端機輸入 `penna --version` 確認。更新執行 `update.exe`，移除執行 `uninstall.exe` 或從**設定 > 應用程式**移除。選項：

| 程式 | 選項 |
|---|---|
| `penna-setup.exe` | `--dir <資料夾>` 換安裝位置；`--source <資料夾或網址>` 換更新來源；`--no-register` 不改 `PATH`、不登記到 Windows |
| `update.exe` | `[來源]` 這次用的更新來源；`--check` 只檢查；`--force` 版本相同也重裝 |
| `uninstall.exe` | `--dir <資料夾>` 指定安裝資料夾；`--purge` 一併刪除 `~/.penna`；`--yes` 不詢問 |

`update.exe` 換檔中途失敗時，已換好的檔案會還原成舊版，這次才新加的檔案會被移開。有檔案沒能還原時，訊息會列出檔名，重新執行 `update.exe` 即可。

`uninstall.exe` 只刪 penna 裝的檔案。資料夾裡沒有 `install.json` 時，它不刪任何檔案。

怎麼打包與發佈新版，見 README 的「Windows 安裝程式」。

## 連到推論引擎

地端推論引擎都走同一種協定：OpenAI 相容的 chat completions（串流加 function calling）。Anthropic、Gemini、Codex 的原生雲端 API 不在這一節，見「雲端 provider」。每個人連自己的伺服器，設定都在 `~/.penna/.env`（`penna setup` 建立）。
三件事一定要對：`OPENAI_BASE_URL` 指到伺服器的 `/v1`、伺服器有開工具呼叫、`AGENT_CONTEXT_TOKENS` 等於伺服器實際的上下文視窗。

| 引擎 | `OPENAI_BASE_URL` | 伺服器端要注意 |
|---|---|---|
| vLLM | `http://127.0.0.1:8000/v1` | 工具呼叫要加 `--enable-auto-tool-choice --tool-call-parser <parser>`：Qwen2.5 用 `hermes`，Qwen3-Coder 用 `qwen3_xml`。視窗由 `--max-model-len` 決定 |
| SGLang | 伺服器的 `/v1` | 照 SGLang 官方文件為你的模型開啟 tool call parser |
| Ollama | `http://127.0.0.1:11434/v1` | 金鑰隨便填（例如 `ollama`）。**OpenAI 相容介面不能設定視窗**，伺服器預設很小（顯存不足 24 GiB 時是 4k）：在伺服器設 `OLLAMA_CONTEXT_LENGTH`（建議 65536 以上），penna 的 `AGENT_CONTEXT_TOKENS` 設成同一個數字。沒設時 penna 啟動會警告 |
| llama.cpp（`llama-server`） | `http://127.0.0.1:<port>/v1` | 工具呼叫要加 `--jinja`；視窗用 `-c`。預設埠號在不同版本變過，請用 `--port` 明確指定 |
| LM Studio | `http://127.0.0.1:1234/v1` | 在 LM Studio 的伺服器頁啟動 |
| 雲端 API | 供應商的 OpenAI 相容網址 | `OPENAI_API_KEY` 填金鑰；`AGENT_MODEL` 填模型名稱 |

```ini
# ~/.penna/.env 範例：本機 Ollama 上的 Qwen
OPENAI_BASE_URL=http://127.0.0.1:11434/v1
OPENAI_API_KEY=ollama
AGENT_MODEL=qwen3-coder:30b
AGENT_CONTEXT_TOKENS=65536
```

- **視窗大小**：第一次請求（系統提示、全部工具說明加上任務本身）平均約 8k token（實測值；不同模型的分詞會有差異）。建議視窗至少 32k，64k 以上較順手；8k 的視窗連第一次請求都很難放下。
- **引擎（`AGENT_ENGINE`）**：預設 `auto`，啟動時從伺服器的回應判斷是 vllm、sglang、ollama、llamacpp 或 generic；判斷錯了才需要指定。引擎只影響兩件事：同時送出幾個請求（vLLM、SGLang 預設 8，其他預設 2；llama.cpp 會改用伺服器回報的槽位數）與上下文視窗怎麼查。指向同一個伺服器的模型節點共用這個上限。
- **模型類型（`AGENT_MODEL_PROFILE`）**：`local`（開源或小模型）或 `frontier`（雲端前沿模型），預設 `auto` 依端點、金鑰與模型名稱判斷。它決定一組補救開關的預設值（重複迴圈偵測、任務提醒、文字裡的 `<tool_call>`、Edit 縮排比對、每次請求前挑記憶、壓縮門檻上限），見下方環境變數表中標著「local／frontier 預設」的列。判斷錯了就明確設 `local` 或 `frontier`。
- 換端點不必重新安裝：改 `~/.penna/.env`，或在 penna 裡用 `/model` 與 `/config`。

## 設定

### 讀取順序

命令列參數 > 真實環境變數 > 從目前目錄往上找到的第一個 `.env` > `~/.penna/.env`（`PENNA_HOME` 可改目錄）> 套件目錄的 `.env` > 程式預設值。
同一個變數只取優先順序最高的來源（python-dotenv 不覆蓋既有值）。

專案資料夾裡的 `.env` 可能來自別人的 repo，所以它不能設定會改變程式怎麼執行的變數。下列名稱與前綴會被忽略，啟動時 penna 會列出被忽略的名稱；要用請放進你自己的環境變數或 `~/.penna/.env`：

- 名稱：`AGENT_TRUST`、`AGENT_WORKDIR`、`AGENT_MODE`、`PENNA_HOME`、`PENNA_SHELL`、`PENNA_BROWSER_PATH`、`BASH_ENV`、`ENV`、`PROMPT_COMMAND`、`PS4`、`SHELLOPTS`、`BASHOPTS`、`ZDOTDIR`、`NODE_OPTIONS`、`NODE_PATH`、`PERL5OPT`、`PERL5LIB`、`RUBYOPT`、`RUBYLIB`、`JAVA_TOOL_OPTIONS`、`_JAVA_OPTIONS`、`JDK_JAVA_OPTIONS`、`RIPGREP_CONFIG_PATH`
- 前綴：`GIT_`、`LD_`、`DYLD_`、`XDG_`、`PYTHON`、`NPM_CONFIG_`（不分大小寫）

### 環境變數

| 變數 | 預設 | 說明 |
|---|---|---|
| `OPENAI_BASE_URL` | `http://127.0.0.1:8080/v1` | 端點。只填 `host:port` 時自動補 `http://` 與 `/v1` |
| `OPENAI_API_KEY` | `local` | 伺服器以 `--api-key` 啟動時填同一個值；Ollama 隨便填；雲端 API 填金鑰 |
| `AGENT_PROVIDER` | `openai` | 主模型的 provider：`openai`（OpenAI 相容端點，地端伺服器用這個）、`anthropic`、`gemini`、`codex`。設成雲端 provider 時，位址、金鑰與模型預設用該 provider 的，見「雲端 provider」 |
| `AGENT_ENGINE` | `auto` | 推論引擎：`auto`（啟動時偵測）、`vllm`、`sglang`、`ollama`、`llamacpp`、`generic`。見「連到推論引擎」 |
| `AGENT_MODEL` | 空 | 空字串時向 `/models` 查詢第一個模型 |
| `AGENT_TEMPERATURE` | `0` | |
| `AGENT_TOP_P` `AGENT_TOP_K` `AGENT_MIN_P` `AGENT_PRESENCE_PENALTY` `AGENT_REPETITION_PENALTY` `AGENT_MAX_TOKENS` `AGENT_SEED` | 空 | 取樣參數；空 = 不送出，用伺服器預設。見下方「取樣參數」 |
| `AGENT_EXTRA_BODY` | 空 | 原樣附加到請求的 JSON 物件，例如 `{"mirostat": 2}` |
| `AGENT_CONTEXT_TOKENS` | `256000` | **上下文視窗的唯一事實來源**，必須等於伺服器實際的視窗（vLLM `--max-model-len`、llama.cpp `-c`、Ollama `OLLAMA_CONTEXT_LENGTH`）。啟動時向伺服器查得到就比對 |
| `AGENT_COMPACT_CLEAR_RATIO` | `0.5` | 壓縮第 1 層門檻（清舊工具輸出）= 視窗 × 這個比例；`Skill` 載入的全文與 `AskUser` 的回答不清 |
| `AGENT_COMPACT_THRESHOLD` | `0.8` | 壓縮第 2 層門檻（摘要）= 視窗 × 這個比例；每個 Skill 的最新全文與每筆 `AskUser` 問答原文帶進摘要標頭（上限為這個門檻的四分之一，放不下就丟最舊的並指向完整原文） |
| `AGENT_COMPACT_KEEP_RECENT` | `2` | 第 2 層摘要時原樣保留的最近輪數（0 到 50） |
| `AGENT_COMPACT_CLEAR_TOKENS` | `64000`／`0` | 第 1 層門檻的上限，`0` 不封頂（local／frontier 預設） |
| `AGENT_COMPACT_SUMMARY_TOKENS` | `100000`／`0` | 第 2 層門檻的上限，`0` 不封頂（local／frontier 預設） |
| `AGENT_MAX_QUERY_TOKENS` | `0` | 單次請求（含子 agent）的 token 預算。`0` 是自動：模型視窗 × 100，視窗未知時 500 萬；沒有「不限」。子 agent 用掉的 token 也從這份預算扣，用完時請求結束（停止原因 `token_budget`） |
| `AGENT_INSTRUCTION_MAX_CHARS` | `12000` | 專案說明檔合計放進系統提示的字元上限 |
| `PENNA_DISABLE_AUTO_MEMORY` | 空 | 設為 `1`／`true` 就關掉自動記憶：系統提示沒有記憶段落、不挑選記憶、記憶資料夾不再免提示（預設開） |
| `PENNA_MEMORY_PATH_OVERRIDE` | 絕對路徑 | 改放記憶資料夾的位置。只有你自己的環境變數或 `~/.penna/.env` 有效，專案裡的 `.env` 會被忽略 |
| `AGENT_TEAM_MEMORY` | `false` | `true` 時多一個團隊記憶區（記憶資料夾下的 `team/`） |
| `AGENT_TASK_LIST` | `default` | 任務清單名稱（`.penna/tasks/<名稱>/`） |
| `AGENT_MODEL_PROFILE` | `auto` | 模型類型 `local`（開源／小模型）或 `frontier`（雲端前沿模型）；`auto` 依端點、金鑰與模型名稱判斷。下面標著「local／frontier 預設」的開關沒明確設定時，依模型類型取預設值 |
| `AGENT_REPETITION_GUARD` | `true`／`false` | 偵測模型的重複迴圈輸出：第一次截掉重複的回覆，附上警告請模型重答；連續第二次才結束請求（local／frontier 預設） |
| `AGENT_REPETITION_MAX_REPEATS` | `4` | 重複偵測開啟時，同一片段連續重複幾次就算重複迴圈（2 到 100） |
| `AGENT_REPETITION_MAX_CHARS` | `32000` | 重複偵測開啟時，一次回覆的文字或思考超過這個字元數就中止（至少 1000） |
| `AGENT_TASK_REMINDER_TURNS` | `3`／`0` | 連續幾輪沒碰任務工具就提醒，`0` 關閉（local／frontier 預設） |
| `AGENT_INLINE_TOOL_CALLS` | `true`／`false` | 把文字裡的 `<tool_call>…</tool_call>` 當工具呼叫（本機模型的補救；local／frontier 預設） |
| `AGENT_EDIT_REINDENT` | `true`／`false` | Edit 找不到 old_string 時，容許整段縮排位移再比對（本機模型的補救；local／frontier 預設） |
| `AGENT_MEMORY_SELECT` | `true`／`false` | 每次請求前挑出相關記憶放進訊息（多一次 classifier 角色的模型呼叫，不算一輪）；`false` 只留系統提示裡的記憶索引，模型自己用 `Read` 讀全文（local 與 frontier 都預設 `false`：本機伺服器的前綴快取幫不上挑選請求，每輪會多等一次冷的提示處理） |
| `AGENT_SUBAGENT_MAX_TURNS` | `50` | 子 agent 的輪數上限 |
| `AGENT_BROWSER` | `true` | 是否提供 Browser 工具 |
| `AGENT_BROWSER_HEADLESS` | `true` | `false` 時顯示瀏覽器視窗 |
| `PENNA_BROWSER_PATH` | 空 | 指定既有的 Chromium／Chrome 執行檔 |
| `AGENT_HISTORY_SIZE` | `100` | 輸入歷史（↑ 叫出）保留的筆數 |
| `AGENT_WORKTREES` | `true` | `isolation=worktree` 的任務是否建立 git worktree、是否提供 `MergeTaskWorktree` |
| `AGENT_MODE` | `default` | 權限模式：`default` `acceptEdits` `plan` `bypassPermissions` `dontAsk` `auto`（`bypass` 是 `bypassPermissions` 的別名） |
| `AGENT_CLASSIFIER_MODEL` | 空 | `auto` 模式的權限分類器用哪個模型（在主端點 `OPENAI_BASE_URL` 上改用這個模型名稱，下次啟動生效）；留空＝用模型池 `classifier` 角色的節點，沒有分流時就是 lead 的模型。挑記憶不受影響，一律用 `classifier` 角色 |
| `AGENT_CLASSIFIER_TIMEOUT` | `60` | 分類器單次判定的秒數上限，逾時就改回詢問 |
| `AGENT_CLASSIFIER_FAIL_LIMIT` | `2` | 分類器連續失敗幾次就暫停（改回逐一詢問）；`0` = 不因失敗暫停 |
| `AGENT_CLASSIFIER_RETRY_AFTER` | `60` | 暫停多久之後再給分類器一次機會（秒） |
| `AGENT_WORKDIR` | 目前目錄 | 工作目錄 |
| `AGENT_MAX_TURNS` | `100` | 單次請求的模型呼叫輪數上限 |
| `AGENT_MAX_CONCURRENT_MODEL_CALLS` | 依引擎 | 同一個伺服器同時處理的模型請求上限（lead 與子 agent 共用）。沒設時：llama.cpp 用伺服器回報的槽位數，否則 vLLM、SGLang 為 8，其他為 2。設定檔的節點 `max_concurrency` 優先 |
| `AGENT_LANGUAGE` | `繁體中文` | 回覆使用的語言（系統提示的 `<language>` 區塊，只管回覆語言，不管模型內部推理）。留空 = 不加這個區塊，完全保持原有英文提示 |
| `PENNA_SHELL` | 自動偵測 | Bash 工具使用的 shell，例如 `pwsh` 或 Git Bash 的完整路徑 |
| `PENNA_HOME` | `~/.penna` | 使用者層設定目錄 |
| `AGENT_TRACE_DIR` | `user` | trace 放的位置。`user` 放在 `~/.penna/projects/<專案路徑的代號>/traces/<run-id>/`；`project` 放在 `<workdir>/.penna/traces/`。也可用 settings 的 `config.trace_dir` |
| `PENNA_THEME` | `nebula` | 全螢幕介面啟動時的配色主題：`nebula`、`sunset`、`forest`、`sakura`。不認得的名稱用 `nebula`。執行中用 `/theme` 切換 |

其中 28 個設定也可以寫進 settings.json 的 `config` 區塊：用 `/config set <鍵> <值> [--scope user|project|local]` 或 `penna config set`（預設寫進 local）。鍵名是環境變數去掉 `AGENT_` 後改成小寫，例如 `AGENT_COMPACT_KEEP_RECENT` 對應 `compact_keep_recent`；例外是 `base_url`、`api_key` 對應 `OPENAI_BASE_URL`、`OPENAI_API_KEY`，`permission_mode` 對應 `AGENT_MODE`。`penna config list` 列出全部的鍵、目前的值與來源範圍。

範本：[.env.example](../src/penna/.env.example)。`.env` 含金鑰，已列入 [.gitignore](../.gitignore)，打包時也會排除。

### 權限設定檔

依序讀取並合併（後者優先）：`~/.penna/settings.json`（user）、`<workdir>/.penna/settings.json`（project）、`<workdir>/.penna/settings.local.json`（local）。penna 只讀 `.penna/`，舊的 `.agent/` 與 `~/.agent/` 不再讀取，也不讀其他工具的設定資料夾。

```json
{
  "permissions": {
    "allow": ["Bash(npm run test:*)", "Edit(src/**)", "WebFetch(domain:python.org)"],
    "ask":   ["Bash(git push:*)"],
    "deny":  ["Read(*.env)", "Read(//etc/**)"],
    "defaultMode": "default"
  }
}
```

| 規則 | 意義 |
|---|---|
| `Bash` | 所有 Bash 指令 |
| `Bash(npm run test:*)` | 前綴比對 |
| `Bash(git status)` | 完整比對，可用 `*` |
| `Read(src/**)`、`Edit(*.md)` | 路徑 glob。`Read` 規則也套用 `Glob`/`Grep`，`Edit` 規則也套用 `Write`。不含 `/` 的樣式比對任意深度的檔名 |
| `Read(//etc/**)` | 絕對路徑。Windows 上對任何磁碟機都成立；`//c/Users/**` 指定磁碟機 |
| `Read(~/.ssh/**)` | 家目錄 |
| `WebFetch(domain:x.com)` | 網域與子網域 |
| `Browser(domain:x.com)` | 瀏覽器在該網域上的所有動作 |

deny 一律優先於 allow 規則與 hook。沒有範圍的 deny（例如 `"Bash"`）會讓這個工具（和依附它的 BashOutput、KillShell）根本不送給模型，小模型就不會一直嘗試被拒絕的呼叫。

### 助理類型（profile）

`profile` 決定系統提示的開頭：

| 值 | 給誰 | 行為 |
|---|---|---|
| `coding`（預設） | 工程人員 | 原本的寫程式提示 |
| `office` | 會計、行政 | 用白話回答；以 `'工作表'!B12` 標出儲存格；金額用腳本計算；不改原始檔；結果另存新檔；刪除前先問；個資留在本機 |

office 類型不載入寫程式用的任務清單與 worktree 工具，而且每輪都送出辦公室工具（`WriteSpreadsheet`、`UpdateSpreadsheet`、`AggregateCells`、`WriteDocument`）；coding 類型把這四個工具延遲載入，模型要用時透過 `ToolSearch` 取得。以預設設定量測，coding 送給模型 19 個工具，office 送 18 個，IT 再禁止 Bash 時是 15 個。

設定方式：`/config set profile office`、環境變數 `AGENT_PROFILE`。子 agent 沿用同一個類型。

### Office 文件

`Read` 可以讀 `.xlsx`、`.docx`、`.pptx`、`.pdf`：

- Excel：每個工作表一段，保留列號與欄名，日期顯示為 `YYYY-MM-DD`，公式顯示為 `[=SUM(...)]`，隱藏的工作表會標出來。
- Word：標題、清單、表格。PowerPoint：依投影片順序。PDF：逐頁文字（掃描檔沒有文字辨識）。
- 文字檔除了 UTF-8，也認得 Big5（cp950）與 UTF-16，台灣 Excel 匯出的 CSV 可以直接讀。
- `.xls`、`.doc`、`.ppt` 等舊格式會提示先另存新格式。

`Write` 與 `Edit` 拒絕寫入這些格式，避免把活頁簿換成純文字。要產生 Excel 用 `WriteSpreadsheet`：數字是數值，`YYYY-MM-DD` 是日期，`=` 開頭是公式（開頭加 `'` 則照字面當文字）。它只會覆寫自己產生、之後沒被 Excel 另存過的檔案，所以不會蓋掉使用者的活頁簿。

要寫備忘錄、公文、報告或會議紀錄，用 `WriteDocument` 產生 Word 檔：標題（3 層）、段落（`**粗體**`、換行）、項目符號與編號清單、表格（數字靠右、加千分位）與分頁。版面是 A4，中文字型為微軟正黑體。和 `WriteSpreadsheet` 一樣，只覆寫自己產生、之後沒被 Word 另存過的檔案。

要算合計、筆數或依客戶／科目分組的小計，用 `AggregateCells`：直接讀 `.xlsx` 或 `.csv`，用十進位精確計算（不會出現 0.1 + 0.2 = 0.30000000000000004 這種誤差），可以篩選（像 SUMIF）或分組（像樞紐分析表），並列出沒算進去的文字、日期、錯誤與尚未計算的公式。不需要 Bash，IT 關掉 Bash 時也能用。CSV 的金額可以有千分位與 `(1,200.00)` 負數寫法。

要改既有的活頁簿（加合計列、填值、改某一格）用 `UpdateSpreadsheet`：它把來源檔複製成新檔，只改指定的儲存格或在最後一列後面加列，格式、公式、圖表、表格、條件格式與其他工作表都保留，來源檔不動。新儲存格沿用上方儲存格的數字格式；公式在 Excel 開檔時重新計算。合併儲存格的內部、表格標題列、共用公式與陣列公式的儲存格會被拒絕。來源檔也要通過 `Read` 的 deny／ask 規則。寫了新數字、公式或日期的欄若太窄，會加寬（數字與日期 14 個字元、日期加時間 17 個字元），Excel 才不會顯示成 `####`。

### 瀏覽器介面（penna web）

不想用終端機的人可以在資料夾裡執行 `penna web`。penna 會開啟瀏覽器，畫面左邊問問題、右邊列出資料夾裡的檔案，可以上傳與下載。需要確認的動作（例如寫檔）會在頁面上顯示「允許／一律允許／拒絕」。

- 只聽 `127.0.0.1`，別台電腦連不進來。每次啟動產生一組隨機密鑰放在網址裡，其他網站無法替使用者送指令；不要把網址分享給別人。
- 和終端機版是同一個 agent：權限規則、助理類型全部相同。上傳與下載也要通過權限規則（例如 `Read(機密/**)` 的 deny 也擋下載）。
- 回答裡的表格、粗體、標題、清單與程式碼會排版顯示，表格裡的數字靠右對齊。排版只用瀏覽器的 DOM API，不把模型的文字當成 HTML，所以回答裡的 `<script>` 或 `<img onerror>` 只會顯示成文字。
- 上傳不會覆蓋同名檔案。確認對話框 10 分鐘沒有回應、或分頁被關掉時，當成拒絕並停止這次執行。
- 桌面捷徑：在要處理的資料夾執行一次 `penna web --shortcut`（或 `penna web --shortcut --workdir D:\共用\月結`），桌面就會出現「penna（月結）」。之後點兩下即可開啟，不必再開終端機；關掉黑色視窗就結束 penna。資料夾若沒有專案 hook、MCP 伺服器或端點設定，從捷徑開啟不會問任何問題；若有，`penna web` 沒有終端機可以回答，會以受限模式開啟（略過那些專案項目）。要讓捷徑信任並載入它們，建立捷徑時加上 `--trust`：`penna web --shortcut --trust --workdir 資料夾`，penna 會把信任記在使用者層的 `~/.penna/trust.json`，從捷徑開啟時就不再受限。IT 用部署腳本替使用者建立時也用這個寫法。penna 啟動失敗時視窗會停住，顯示錯誤訊息。目前只支援 Windows。
- 選項：`--port 8080` 固定連接埠，`--no-browser` 不自動開瀏覽器，`--workdir` 指定資料夾。
- 這是給每個人在自己電腦上用的。不要放在共用伺服器給多人用：那樣 agent 會用服務帳號執行，能讀到每個人的檔案。

### 六種權限模式

規則層（`deny` → 硬拒絕清單 → 工具自帶放行 → `plan` 唯讀限制 → `ask` → `allow`）永遠優先於模式；
合併 worktree（`NO_ALWAYS_KINDS`）在任何模式下都要使用者親自確認。

| 模式 | 行為 |
|---|---|
| `default` | 標準互動模式。使用者逐一批准每個操作。 |
| `acceptEdits` | 工作區內的檔案編輯自動批准，受保護的檔案除外（任何 `.git` 資料夾、專案的 `.penna/`（`worktrees/` 與 `plans/` 除外）、整個使用者層的 `~/.penna/`、`.env` 檔、`AGENTS.md`、`agent.md`、`.env.*`）；其他所有變更操作需提示。 |
| `plan` | 唯讀。所有變更操作被阻擋。 |
| `bypassPermissions` | 一切允許、不詢問；規則層照常生效。僅內部/測試用。 |
| `dontAsk` | 全部允許，不提示使用者。放行時仍發出 `PermissionDecision` 事件。 |
| `auto` | 對話分類器（LLM）決定允許/拒絕。 |

- `bypass` 是 `bypassPermissions` 的別名，`--mode bypass` 與 `/mode bypass` 都可以用。
- `dontAsk` 與 `auto` 放行時仍會發出 `PermissionDecision` 事件（`source` 各為 `mode`／`classifier`）。這個事件會寫進對話存檔（`~/.penna/projects/<專案路徑的代號>/` 下的 JSONL），從存檔看得出是哪個模式或分類器放行的。
- `auto` 只接管「本來要詢問」的呼叫：判定 `ASK`、逾時或出錯就退回詢問，連續失敗 `AGENT_CLASSIFIER_FAIL_LIMIT` 次後暫停，`AGENT_CLASSIFIER_RETRY_AFTER` 秒後再試一次。分類器不是安全邊界，危險指令在它之前就被 deny 規則與硬拒絕清單擋掉。
- `/plan` 會記住之前的模式，`/build` 還原它（不會一律掉回 `default`）。

### 資料夾信任

別人的 repo 可能帶有會自動執行指令或改變連線的設定。penna 在載入專案的 `.env`、settings.json 與說明檔之前，先找出專案資料夾裡的這些項目：

- hook：專案 settings 裡的 `command` 與 `http` hooks，以及 `postEditChecks`。
- MCP 伺服器：專案 settings 裡的 `mcpServers` 與 `.penna/mcp.json`。
- 端點：專案 settings 裡的位址、金鑰、模型名稱與 `models.nodes`，以及專案 `.env` 裡的 `OPENAI_BASE_URL`、`OPENAI_API_KEY`、`AGENT_MODEL`、`AGENT_PROVIDER`、`HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`SSL_CERT_FILE`、`SSL_CERT_DIR`。
- 權限：專案的 allow 規則，以及把 `defaultMode` 設成 `bypassPermissions`、`dontAsk` 或 `auto`。

沒有這些項目的資料夾直接開啟，不詢問。有的話：

- 互動模式列出項目並詢問：`1`（或 `y`）信任並記住，`2`（或 `s`）只信任這次，其他回答（預設）不信任。
- 不信任時，或在非互動模式（`-p`、`penna web`、輸入不是終端機）下，penna 以受限模式繼續執行：上面列出的項目不載入，並顯示一次說明。聊天、讀寫檔案、說明檔與 Skill 照常可用。
- `--trust` 或 `AGENT_TRUST=1` 只信任這次。記住的資料夾存在 `~/.penna/trust.json`；用 `/trust` 檢視，用 `/trust add`、`/trust remove` 管理。
- 使用者層的 `~/.penna/settings.json` 不受信任檢查影響。

### Hooks

同樣寫在上述 settings.json。三個設定檔的 hooks 都會載入並累加，後面的檔案不會蓋掉前面的。事件只有下面六個；其他名稱（例如 `PreToolUse`、`PostToolUse`、`Stop`）不會載入，啟動時會顯示錯誤。

| 事件 | 時機 | 能做什麼 |
|---|---|---|
| `before_tool` | 權限判定前 | 擋下這次呼叫、改寫權限判定（allow／deny／ask）、改寫工具輸入（`updatedInput`）、附上額外上下文；`{"continue": false}` 讓這一批工具跑完後結束請求 |
| `after_tool` | 每個執行過的工具呼叫之後（成功或失敗都跑） | 回饋附在工具結果後面 |
| `after_edit` | 改檔工具成功之後 | 例如格式化、lint；回饋附在工具結果後面 |
| `on_stop` | 模型不再呼叫工具、準備結束時（主 agent 與子 agent 都跑） | 擋下＝把理由交給模型繼續做，最多 3 次 |
| `on_error` | 工具結果是錯誤，或請求因模型呼叫失敗、重複迴圈而結束 | 工具錯誤時回饋附在結果後面；請求結束時只通知 |
| `on_permission_denied` | 工具呼叫被拒絕時 | 只通知；payload 有 `tool_name`、`tool_input`、`reason` |

```json
{
  "hooks": {
    "before_tool": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python .penna/hooks/guard.py"}]}],
    "after_edit":  [{"matcher": "Write|Edit", "hooks": [{"type": "command", "command": "python .penna/hooks/pycheck.py", "timeout": 30}]}],
    "on_stop":     [{"hooks": [{"type": "command", "command": "python .penna/hooks/acceptance.py"}]}]
  }
}
```

`matcher` 是正規表示式（完整比對），空字串或 `*` 代表全部；`on_stop` 以外的事件比對工具名稱。hook 類型有三種：

- `command`：shell 指令，在工作目錄執行，環境變數 `PENNA_PROJECT_DIR` 是工作目錄的路徑。stdin 收到事件的 JSON；exit 2 表示擋下（stderr 為理由）；exit 0 時 stdout 可回傳 `{"decision": "block", "reason": ...}`、`{"continue": false}` 或 `hookSpecificOutput`；其他結束碼或逾時算錯誤，但不擋下。
- `http`：用 POST 送出事件的 JSON；2xx 回應的本文照 `command` 的 stdout 規則處理，其他狀態碼算錯誤，但不擋下。
- `prompt`：請模型判斷一次（只呼叫一次模型，不呼叫工具、不派生 agent），和其他模型呼叫一樣有備援節點。

其他類型會在啟動時顯示錯誤。每個 hook 都有逾時：預設 60 秒，`command`／`http` 最多 600 秒，`prompt` 最多 60 秒。一個事件最多 16 個設定檔 hook；符合 matcher 的 hooks 並行執行。
程式介面可用 `agent.services.hooks.add("before_tool", func, matcher="Bash")` 註冊 Python hook。函式可回傳 `None`、字串或 `HookOutcome`：`HookOutcome` 照欄位處理；`before_tool` 回傳非空字串會擋下這次呼叫（字串是模型看到的理由），`on_stop` 回傳非空字串會讓模型再多跑一輪（字串是給模型的提示），其他事件的字串是附加的上下文；`None` 或空字串沒有效果。

> 升級說明：以前所有事件的字串都只是額外上下文。現在 `before_tool` 與 `on_stop` 的字串會擋下或續行。要在這兩個事件附上下文又不擋下，改回傳 `HookOutcome(additional_context="...")`。設定檔的 hook 不受影響。

### 編輯後檢查

想在模型每次寫檔後自動跑 lint 或型別檢查，用 `postEditChecks`，不必自己寫 hook 包裝輸出：

```json
{
  "postEditChecks": [
    {"glob": "*.py", "command": "ruff check {file}", "timeout": 30},
    {"glob": "*.ts", "command": "npx tsc --noEmit"}
  ]
}
```

`Write` 或 `Edit` 成功後，符合 `glob`（比對相對路徑或檔名）的檢查會並行執行；`{file}` 換成加了引號、以 `./` 開頭的相對路徑。結束碼不是 0 或逾時（預設 60 秒）時，輸出（最多 3000 字）附在工具結果後面給模型看；通過的檢查不輸出任何東西。工作目錄外的檔案不檢查；檔名只能含文字、數字、空白與 `_ . / - @ + , = # ( ) [ ]`，含其他字元（例如 `$`、引號、`;`、`%`）時不放進指令，該檢查會略過並告訴模型原因。和 hooks 一樣，專案的 `.penna/settings.json` 裡的 `postEditChecks` 在你信任資料夾後才會執行（沒信任時是受限模式，會略過），開啟別人的專案前先看過。

### 多個模型節點與 API key

環境變數（`OPENAI_BASE_URL`、`AGENT_MODEL`）設定的是主模型。要加其他模型，寫進設定檔的 `models` 區塊：放 `~/.penna/settings.json` 所有專案都能用，放專案的 `.penna/settings.local.json` 只有這個專案用（`/model add` 寫在這裡）。資料夾還沒被信任時，專案兩個設定檔裡的節點、`routing` 與 `fallback_order` 都不採用，見「資料夾信任」。

`models.nodes.<名稱>` 可以掛多個推論節點，`models.routing` 決定哪個角色（`lead`、`subagent`、`classifier`、`compact`）用哪個節點。節點名稱叫 `default` 的那一筆就是主模型的節點，它只蓋過環境變數；`--base-url`、`--model`、`--api-key`、`models` 與 `config` 區塊的值都比它高。節點可以寫的欄位：

| 欄位 | 說明 |
|---|---|
| `base_url`、`model`、`tier` | 位址（只填主機:埠會自動補 `/v1`）、模型名稱、層級（`primary`、`fast`、`low`） |
| `api_key_env` | API key 所在的環境變數名稱。**建議用這個**：設定檔裡不會留下金鑰，penna 每次建立這個節點的連線時才從環境變數讀。變數沒設時啟動會警告（只寫變數名稱，不寫值） |
| `api_key` | 直接寫金鑰。還能用，但金鑰會明文留在設定檔；有 `api_key_env` 時以環境變數為準，`to_dict` 也不會寫出字面金鑰 |
| `provider` | 這個節點打哪一家：`openai`（預設，OpenAI 相容端點）、`anthropic`、`gemini`、`codex`。雲端節點可以不寫 `base_url`、`model`、`api_key_env`，見「雲端 provider」；寫錯名稱時啟動會列出錯誤，這個節點改用 `openai` |
| `timeout_s` | 這個節點的讀取逾時（秒）。沒設用全域預設（讀取 600 秒、連線 10 秒）；只影響這個節點 |
| `context_tokens`、`engine`、`max_concurrency` | 這個節點的視窗設定、引擎方言、同時請求上限 |

不必手改 JSON：`/model add <節點名稱> <位址> [模型名稱] [primary|fast|low] [--key-env 變數名稱] [--ctx N] [--engine 名稱] [--timeout 秒] [--provider openai|anthropic|gemini|codex]`。`--ctx` 接受 `32768` 或 `32k`。雲端節點的位址可以寫 `-`，表示用該 provider 的官方位址，例如 `/model add claude - claude-haiku-5-5 --provider anthropic`；這時沒給 `--key-env` 就讀該 provider 慣用的金鑰變數（見「雲端 provider」）。例：

```
/model add side http://10.0.0.5:11434 qwen3:8b low --key-env SIDE_API_KEY --ctx 32k --engine ollama --timeout 120
```

**備援、重送與斷路器。** `models.fallback_order`（節點名稱清單）決定某個節點連不上時改用哪些節點。每個呼叫模型的地方都走同一套備援：lead、子 agent、壓縮摘要、`auto` 模式的分類器、記憶挑選與 `prompt` 類型的 hook。先試該角色的節點，再依清單試其他節點（略過重複）。只有可切換的錯誤（502、503、504、連線失敗、逾時）才會切換或重送，其他錯誤直接回報：

- 回覆還沒開始輸出時，立刻換下一個還沒試過的節點。
- 回覆輸出到一半串流才中斷，或所有節點都試過了：等一下再重送（第 1 次等 0.5 秒、第 2 次等 1 秒），最多重送 2 次，優先用還沒試過的節點。只有一個節點時也會重送。輸出到一半的那段回覆會作廢：終端機另起一行標明「· 上面這段回覆不完整，已作廢」，瀏覽器介面直接把它拿掉。那段回覆裡已經提早開始的唯讀工具會被取消；會改檔的工具要等回覆完整才執行，所以不會被作廢的回覆觸發。
- 重送用完仍失敗時，這次請求以錯誤結束。壓縮摘要例外：所有節點都失敗時捨棄較早的對話、保留最近幾輪，並在摘要的位置註明摘要失敗與完整紀錄的檔案。

每個節點有斷路器：連續 2 次這類錯誤之後暫停使用 60 秒，期間備援排序會略過它；暫停結束後放行一次試探請求，成功就恢復，失敗就再暫停。如果所有候選節點都在暫停中（例如只有一個節點），penna 仍然會照原順序試，不會沒試就失敗。節點暫停與恢復時會顯示一則通知，`/model` 列表的「狀態」欄也看得到。輔助角色（壓縮、分類器）的通知會在下一輪開始時才顯示。獨立指定的 `AGENT_CLASSIFIER_MODEL` 不在節點表裡，沒有備援。

節點寫進 `settings.local.json` 時只存 `api_key_env`，不存金鑰。`/model <模型>` 與 `/model <節點>:<模型>` 只換 lead 的模型；別的角色用 `/model route <角色> <節點>` 換。沒有自己分流的角色跟著 lead 走。如果別的角色明確分流到同一個節點，penna 會複製出 lead 自己的節點（名稱像 `default-lead`），原節點與其他角色的模型不變。

### 雲端 provider（Anthropic、Gemini、Codex）

penna 除了 OpenAI 相容端點（地端 llama.cpp、vLLM、Ollama 等），也能直接打三家雲端的原生 API。每個模型節點各自選 provider，各自用自己的 API key；同一個設定檔可以同時放地端與雲端的節點，再用 `models.routing` 決定哪個角色用哪一個。

| provider | 預設位址 | 金鑰環境變數（依序找第一個有值的） |
|---|---|---|
| `openai` | 依 `OPENAI_BASE_URL` | `OPENAI_API_KEY`（地端服務通常不驗證，填什麼都行） |
| `anthropic` | `https://api.anthropic.com/v1` | `ANTHROPIC_API_KEY` |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta` | `GEMINI_API_KEY`、`GOOGLE_API_KEY` |
| `codex` | `https://api.openai.com/v1` | `CODEX_API_KEY`、`OPENAI_API_KEY` |

**在 penna 裡設定。** 在 penna 裡輸入 `/config set provider anthropic`（或 `gemini`、`codex`；改回地端用 `openai`），重新啟動 penna 後生效。它和模型名稱、金鑰一起存在 `.penna/settings.local.json` 的 `model` 區塊，效果和環境變數 `AGENT_PROVIDER` 一樣，而且優先於它。設定好的例子：

```json
{"model": {"provider": "anthropic", "name": "claude-haiku-5-5", "api_key": "<你的金鑰>"}}
```

這時 `model` 區塊裡的 `name` 與 `api_key` 直接給雲端用，啟動時不會警告。`base_url` 不必寫；寫了也只在它就是該 provider 的官方主機時安靜略過，寫的是別的位址（例如本機或區網伺服器）時一樣不採用並警告。`/config reset provider` 會移除這個設定。

**用環境變數快速試。** 不改設定檔，一行指令就能換成雲端：

```
# PowerShell
$env:AGENT_PROVIDER = "anthropic"
$env:ANTHROPIC_API_KEY = "<你的金鑰>"
penna

# Git Bash
AGENT_PROVIDER=anthropic ANTHROPIC_API_KEY=<你的金鑰> penna
```

`AGENT_PROVIDER` 設成雲端 provider 時，主模型（`default` 節點）用該 provider 的預設位址；`AGENT_MODEL` 沒設就用該 provider 的預設模型。金鑰只認 `--api-key`、settings 裡的 `api_key`、以及該 provider 自己的環境變數；**不會**拿 `OPENAI_API_KEY` 去打別家。`OPENAI_BASE_URL`、settings 的 `model`／`config` 區塊存的 `base_url`（例如 `/config set base_url` 寫的），以及沒寫 `provider` 的 `default` 節點的 `base_url`，都是給本機服務的，雲端 provider **一律不採用**，免得雲端金鑰被送到本機或區網的伺服器；啟動時會用一行警告說明它被略過（只寫名稱，不寫值）。要換成自己的代理伺服器，用 `--base-url` 旗標，或在 `models.nodes` 寫一個有 `provider` 與 `base_url` 的節點。settings 裡留著給本機服務用的 `model` 或 `api_key` 仍會被拿去打雲端，啟動時同樣會警告；把它們註解掉或移掉，或改用下面「寫進 settings.json」的做法。雲端 provider 一律當成前沿模型（`frontier`）：本機模型的補救開關（重複偵測、文字裡的工具呼叫等）預設關閉，需要時仍可用各自的環境變數打開。模型類型只看 `default` 節點；用 `models.routing` 把角色分流到別的節點時，開關仍照 `default` 節點的類型。

**寫進 settings.json。** 檔案放在 `~/.penna/settings.json`（所有專案）、`<專案>/.penna/settings.json` 或 `<專案>/.penna/settings.local.json`（只有這個專案；`/model add` 寫在這裡）。節點寫在 `models.nodes` 底下，下面的例子有三個節點：本機 llama.cpp、Anthropic、Gemini。金鑰只寫環境變數的名稱（`api_key_env`），不寫金鑰本身；雲端節點的 `base_url` 可以省略，省略 `api_key_env` 時用上表的慣用變數：

```json
{
  "models": {
    "nodes": {
      "default": {"base_url": "http://127.0.0.1:8080/v1", "tier": "primary"},
      "claude": {"provider": "anthropic", "tier": "fast"},
      "gemini": {"provider": "gemini", "api_key_env": "GEMINI_API_KEY", "tier": "fast"}
    },
    "routing": {"lead": "claude", "subagent": "default", "compact": "gemini"},
    "fallback_order": ["claude", "gemini", "default"]
  }
}
```

例子裡的雲端節點都沒寫 `model`，用該 provider 的預設模型；要指定就加 `"model": "<該家的模型名稱>"`。雲端節點的 `base_url` 照寫的值使用，不會自動補 `/v1`（Gemini 的路徑是 `/v1beta`）；省略時用上表的預設位址，這時不看 `OPENAI_BASE_URL`。節點設了 `provider` 卻找不到金鑰時，啟動會警告並列出可以設的環境變數名稱（不印任何金鑰的值）。金鑰會登記為機密：不會出現在錯誤訊息裡，也不會傳給 Bash 工具啟動的子行程。

**對話中換雲端模型。** `/model <名稱>` 換的是 lead 所在節點的模型，對話歷史不動，下一個請求就用新模型。lead 在 Anthropic 節點時，可以用和 Claude Code 一樣的簡稱（不分大小寫）：`opus`、`sonnet`、`haiku`、`fable`、`best`（等於 `opus`），例如 `/model sonnet`。雲端節點換模型前，penna 會先問該 provider 這個模型存不存在（不花錢）：provider 回答沒有（HTTP 404）就不切換，顯示「沒有切換：找不到模型 …；仍使用 …」，原模型照用。連不上或金鑰有問題時不擋，照常切換，錯誤留到第一個請求再報。這次的切換只在這次對話有效，不寫進設定；要改預設模型，改 settings 裡 `model` 區塊的 `name`，或節點的 `model` 欄位。雲端節點在對話中不能用 `/config set base_url` 改位址（免得金鑰被送到別的主機），provider 的變更在下次啟動才生效。

雲端節點照常參與備援（`fallback_order`）與斷路器。`/model` 列表在有雲端節點時多一欄「供應商」；`/model probe` 對雲端節點不發請求（不花錢），視窗用已知值。專案的 settings 在資料夾還沒被信任前，裡面的節點（含雲端節點）不採用，見「資料夾信任」。

### 取樣參數

`temperature` 以外的取樣參數預設都不送出，由伺服器決定。設定分三層，後者優先：

1. 全域：`/config set top_p 0.9`（或 `penna config set …`、`AGENT_TOP_P`）。
2. 節點：`models.nodes.<名稱>` 裡直接寫同名欄位。
3. 角色：`models.sampling.<角色>`，角色是 `lead`、`subagent`、`classifier`、`compact`。

```json
{
  "models": {
    "nodes": {"edge": {"base_url": "10.0.0.5:8080", "model": "qwen-small", "temperature": 0, "top_k": 20}},
    "routing": {"compact": "edge"},
    "sampling": {"compact": {"max_tokens": 4096}, "lead": {"top_p": 0.95, "presence_penalty": 1.5}}
  }
}
```

`temperature`、`top_p`、`presence_penalty`、`max_tokens`、`seed` 放在請求本體；`top_k`、`min_p`、`repetition_penalty` 與 `extra_body` 的內容放進 `extra_body`（llama.cpp、vLLM 認得）。值不合法時啟動會列出錯誤並略過那一項。在 Windows PowerShell 5.1 用 `penna config set extra_body` 時，傳給程式的引號會被去掉，要寫成 `'{\"mirostat\": 2}'`；在互動模式用 `/config set` 沒有這個問題。

### 專案說明檔、Skill、記憶

| 類型 | 位置 | 進入系統提示的方式 |
|---|---|---|
| 專案說明檔 | `~/.penna/AGENTS.md`，以及根目錄到工作目錄每一層的 `.penna/AGENTS.md`、`AGENTS.md`、`agent.md` | 全文（上限 `AGENT_INSTRUCTION_MAX_CHARS`）；同層以 `agent.md` 優先，較深的目錄優先；支援 `@路徑` 匯入。`/init` 可以請模型掃描專案後寫出 `AGENTS.md` |
| Skill | settings 的 `skillPaths`、`~/.penna/skills/`、`<workdir>/.penna/skills/` 下的 `<名稱>/SKILL.md`（優先度由低到高） | 只有名稱與描述；模型用 `Skill` 工具載入全文。使用者輸入 `/<名稱> [文字]`（互動模式或 `-p`）會直接把全文放進這次的使用者訊息，清除舊工具輸出時不會被清掉；內建指令同名時內建優先。frontmatter 可加 `platforms`（`windows`、`macos`、`linux`、`posix`）與 `requires-tools`（penna 工具名稱），條件不符的 Skill 不列入清單，但仍可用 `/<名稱>` 載入 |
| 記憶 | 每個專案一個資料夾：`~/.penna/projects/<專案路徑的代號>/memory/`（專案 = 從工作目錄往上第一個有 `.git` 的祖先，git worktree 指回主 repo，沒有 `.git` 就是工作目錄，所以同一個 repo 的 worktree 共用同一份），索引 `MEMORY.md` | 索引（上限 200 行與 25 KB）；內文模型用 `Read`、`Write`、`Edit` 讀寫，沒有專屬的記憶工具。記憶資料夾內的檔案不需要確認 |

說明檔或 `SKILL.md` 在對話中改變（`/init`、手動編輯、安裝 Skill）時，互動模式會在這次請求結束後重新載入，下一輪就生效。

**安裝別人寫的 Skill**：

```bash
penna skills add mattpocock/skills                 # GitHub 簡寫；裝進 <專案>/.penna/skills/
penna skills add https://example.com/x.git tdd     # 只裝名為 tdd 的 Skill
penna skills add D:\shared\skills --scope user     # 本機資料夾；裝進 ~/.penna/skills/
penna skills add <來源> --force                    # 覆蓋同名 Skill
penna skills remove tdd [--scope user]
```

來源裡每個含 `SKILL.md` 的資料夾都會安裝（不複製 `.git`）；frontmatter 缺 `description` 或名稱含路徑字元的會略過並說明原因。互動模式用 `/skills add …`，含空白的路徑要加引號。Skill 是給模型的指示，安裝後先用 `/skills <名稱>` 看過內容。想直接使用其他工具的 Skill 資料夾而不複製，在 settings.json 加 `"skillPaths": ["vendor/skills"]`（相對路徑以工作目錄為準）。

### 任務與子 agent

模型用 `TaskCreate` / `TaskUpdate` / `TaskList` / `TaskGet` 管理存在 `.penna/tasks/<清單>/` 的任務（有依賴關係與認領鎖，不經權限詢問），用 `Agent` 派出獨立上下文的子 agent 並只拿回最後報告。子 agent 的數量與深度有上限，見下一節。

### 執行上限

每個上限都有預設值，不能設成無限。「同時」類的上限，超過的呼叫會排隊等；總數、深度與背景工作的上限，超過時直接回傳錯誤給模型，模型會看到原因並換做法。

| 項目 | 預設 |
|---|---|
| 單一工具呼叫的時間 | 120 秒；個別工具可以自己宣告，最多 3600 秒。逾時就取消這次呼叫並回報逾時 |
| 一個 agent 同時執行的工具呼叫 | 8 個 |
| 一個 agent 同時執行的子 agent | 4 個 |
| 一次請求最多派生的子 agent（含背景） | 16 個 |
| 子 agent 的巢狀深度 | 3 層 |
| 同時在跑的背景子 agent | 8 個 |
| 同時在跑的背景 Bash | 8 個 |
| 同一個呼叫（同工具、同參數）連續失敗 | 3 次之後，一模一樣的呼叫直接拒絕、不執行。同一個呼叫成功就清掉它自己的次數；有一個不是唯讀的呼叫（可能改了工作區）成功就全部重新計算。每次請求、每個 agent 各自計算 |
| 一次請求（含子 agent）的 token | `AGENT_MAX_QUERY_TOKENS`；`0`（預設）＝模型視窗 × 100，視窗未知時 500 萬 |

token 預算以外的上限目前只能從程式介面的 `RunConfig` 調整。結束 penna 時，還在跑的背景 Bash 會連同它們的子行程一起終止。

### 瀏覽器（選用）

```bash
pip install playwright && python -m playwright install chromium     # 或 pip install ".[browser]"
```

`Browser` 工具可開網頁、讀渲染後的文字與可點元素、輸入、點擊、截圖。讀取與截圖不用確認；開網頁、點擊、輸入依網域詢問，可用 `Browser(domain:example.com)` 規則放行。

### 任務 worktree

`TaskCreate(isolation="worktree")` 的任務在認領時會建立 git worktree（`.penna/worktrees/task-<id>`，分支 `agent/task-<id>`），認領任務（標成進行中）的 agent 會在工具結果裡收到 worktree 的路徑，並被要求所有改檔與指令都在那裡進行（penna 不會自動切換它的工作目錄）。標成完成前必須在 worktree 裡 commit。lead 用 `MergeTaskWorktree` 合併回主目錄，每次都要你確認：bypassPermissions、dontAsk、auto 模式都不會自動放行，確認時也沒有「一律允許」的選項。唯一的例外是你在 settings 檔裡親手寫的 allow 規則（例如 `"allow": ["MergeTaskWorktree"]`），penna 把它當成你事先確認過，在 plan 以外的模式直接合併；plan 模式一律拒絕，deny 和 ask 規則也照樣優先。有衝突時自動 `git merge --abort`、主目錄不變，任務改成 needs_attention 交給你處理。工作目錄不是 git repo 時直接失敗，不會退回主目錄工作。

### 對話存檔與崩潰復原

每段對話存成 `~/.penna/projects/<專案路徑的代號>/<id>.jsonl`（子 agent 的對話是同一個資料夾裡的 `<id>.<子 agent 名稱>.jsonl`），只會往後附加：訊息、壓縮、檢查點、被使用者中斷的回合、子 agent／背景子 agent／背景 Bash 的開始與結束、用量。`/session` 顯示目前的檔案。

penna 崩潰或被強制結束後，用 `--continue` 或 `--resume` 接續時：

- 最後一行若只寫了一半，會被截掉並顯示警告，對話照常載入。
- 畫面顯示「上次執行沒有正常結束（行程崩潰或被終止）。」沒有執行完的工具會補上結果，寫明是行程結束而不是使用者中斷；會改檔的工具另外提醒「繼續前先檢查檔案與 git status」。
- 當時還在跑的背景子 agent 與背景 Bash 會列出來；下一次請求時也會告訴模型它們的結果不會回來了，需要的話重新執行。
- `/rewind` 的檢查點清單從存檔重建，可以回到崩潰前拍下的檔案快照。

### 把 trace 匯出成訓練資料

每次執行的 trace 存在 `~/.penna/projects/<專案路徑的代號>/traces/<run-id>/`。`AGENT_TRACE_DIR=project` 時改存 `<專案>/.penna/traces/<run-id>/`。trace 記下每次模型呼叫實際送出的請求與模型的完整回應，包含文字、推理與工具呼叫。

```bash
penna trace export ~/.penna/projects/<代號>/traces -o train.jsonl   # 匯出底下所有 run
penna trace export <run 目錄> -o one.jsonl --agents all            # 只匯出一個 run，連子 agent 一起
```

每行是一筆樣本 `{"messages", "tools", "meta"}`，格式是 OpenAI 對話格式，TRL、Axolotl、LLaMA-Factory 可以直接讀：

- `messages`：那次請求的系統提示與訊息，最後一則是要學的 assistant 回應。推理放在 `reasoning_content`。
- `tools`：那次請求帶的工具定義。
- `meta`：`run_id`、`seq`、`agent`、`model`、`node`、`finish`、`usage`、`restarts`、`error`、`sampling`、`harness_version`。

預設只匯出主 agent（`--agents lead`），並跳過出錯的呼叫（`--include-errors` 可以加回來）。串流被重送過的呼叫只留最後一次的回應，`meta.restarts` 記下重送次數。0.0.233 及更早版本的 trace 沒有存回應，不會匯出。

## 使用

```bash
penna                                   # 互動模式，在目前目錄工作
penna -p "說明這個專案" --mode plan     # 單次執行；需要詢問的呼叫一律拒絕
penna --continue                        # 接續此目錄最近一段對話
penna --resume 20261201-031500-a1b2c3   # 接續指定對話
penna --workdir D:\code\repo
penna --no-tui                          # 不用全螢幕，輸出直接印在終端機的捲動區（或設 AGENT_TUI=0）
penna -p "跑測試" --output-format json  # 結束時在 stdout 印一個 JSON 結果物件（stream-json＝每個事件一行）
penna config list                       # 不連線模型，列出、讀取或寫入設定（同 /config）
penna config set max_turns 50 --scope user
penna skills                            # 列出 Skill 與可用狀態；penna skills <名稱> 看內容
penna skills add mattpocock/skills      # 安裝 Skill（見上方「安裝別人寫的 Skill」）
penna setup                             # 建立 ~/.penna/.env 後結束
```

| 旗標 | 說明 |
|---|---|
| `setup`（同 `--init`） | 建立 `~/.penna/.env` 後結束 |
| `-p, --print` | 單次執行；結束碼 0 表示正常結束 |
| `--output-format` | `-p` 的輸出：`text`（預設）、`json`、`stream-json`；非 text 時其他訊息改印到 stderr |
| `--workdir` | 工作目錄（預設：目前目錄） |
| `--mode` | 覆寫權限模式 |
| `--base-url` `--model` `--api-key` | 覆寫對應的環境變數 |
| `--continue` / `--resume ID` | 接續對話 |
| `--trust` | 這次直接信任工作目錄（見「資料夾信任」）；給 `-p` 與 CI 用 |
| `--web` | 同 `penna web`；可加 `--port`、`--no-browser`、`--shortcut`（見「瀏覽器介面」） |
| `--version` | 顯示版本後結束 |
| `--tui` / `--no-tui` | 全螢幕介面，在終端機裡預設開啟；`--no-tui` 或 `AGENT_TUI=0` 改用行內介面，`--tui` 可蓋過 `AGENT_TUI=0`（`-p`、`penna web` 與管線輸入時不啟用）。PgUp／PgDn 或滑鼠滾輪捲動對話紀錄；請求執行中仍可輸入，送出的文字成為中途指示；權限詢問出現後 0.5 秒內的按鍵不算數。往上捲時分隔線顯示「↑ 第 i / N 行」，有新輸出時加上「↓ 有新輸出」；Ctrl+Home／Ctrl+End 跳到最上面／回到底部。請求執行中，分隔線上方的活動列顯示目前在做什麼與已經過的時間；排隊中的輸入顯示在輸入框上方，輸入框空著時按 ↑ 取回最新一則。每個工具呼叫是一張原地更新的卡片；思考內容收合成一行「✻ 思考 N 字」，Ctrl+O 展開或收合最近一個被截斷的卡片或思考區塊。權限詢問的預設選項是「拒絕」。離開時對話紀錄會印回主畫面。滑鼠啟用時，多數終端機要按住 Shift 才能選取文字。終端機支援同步輸出（DEC 2026）時自動使用，`PENNA_SYNC_OUTPUT=1`／`0` 強制開／關；Windows 上的 VS Code 終端機裡國旗算 2 格，`PENNA_FLAG_WIDTH=2`／`4` 可指定 |

互動模式的指令（`/help` 隨時可看；實作在 `cli/commands.py`，用 `@command` 裝飾器註冊，不必另外同步清單）：

| 指令 | 說明 |
|---|---|
| `/help` | 顯示說明 |
| `/exit` | 離開（別名 `/quit`、`/q`；也可 Ctrl-D） |
| `/plan [需求]` | 切到 `plan` 模式（唯讀）並請模型提出計畫，計畫存進 `.penna/plans/`；不傳需求就用目前對話脈絡 |
| `/build [指示]` | 離開 `plan` 模式，先建立檢查點，再請模型照剛才的計畫實作 |
| `/init [補充說明]` | 請模型掃描專案並寫出根目錄的 `AGENTS.md`；檔案已存在時先列出要改的地方，等你確認後才寫入 |
| `/tasks` | 列出任務清單 |
| `/usage` | token 用量與上下文使用率（別名 `/tokens`、`/cost`）；有子 agent 時依 agent 拆分 |
| `/status` | 模型、服務位址、權限模式、上下文、語言、任務等狀態 |
| `/stats` | 這個工作目錄所有對話的累計統計與每日活動 |
| `/context` | 以格子圖顯示各來源佔多少 token，並列出已載入的專案說明檔、Skill、記憶 |
| `/skills [名稱\|add\|remove]` | 列出 Skill 的來源、可用狀態（`platforms`／`requires-tools` 不符時標出原因）與使用次數；給名稱則顯示路徑、條件與內容預覽；`add`／`remove` 安裝或移除 |
| `/settings [list\|get\|set\|reset] …` | 檢視或調整設定並寫入 user／project／local 設定檔（別名 `/config`） |
| `/session` | 顯示目前對話存檔路徑 |
| `/sessions` | 列出這個工作目錄的對話存檔（別名 `/ls-sessions`） |
| `/new` | 展開新對話（舊存檔保留），並重置 token 帳本 |
| `/resume <id>` | 接續指定的對話存檔 |
| `/clear` | 清空目前對話的上下文 |
| `/rewind [id]` | 把工作區的檔案回溯到先前的檢查點快照（不動 git 歷史）；接續對話後（包括崩潰之後）也能用 |
| `/compact [指示]` | 立即摘要壓縮；`[指示]` 會當成摘要的額外要求（例：`/compact 保留所有檔案路徑`） |
| `/mode [模式]` | 切換權限模式；不給參數就列出六種模式與說明 |
| `/permissions` | 列出權限模式與 allow / ask / deny 規則（別名 `/perm`、`/rules`） |
| `/allow <規則>` | 本次對話一律允許，例：`/allow Bash(git *)` |
| `/deny <規則>` | 本次對話一律拒絕，例：`/deny Edit(src/**)` |
| `/tools` | 列出已註冊的工具與它的 kind／唯讀標記 |
| `/model [名稱]` | 顯示或切換 lead 的模型（只在這次對話有效；Anthropic 節點可用 `opus`、`sonnet`、`haiku` 等簡稱，雲端節點會先確認模型存在）；`/model probe` 探測每個節點的健康、引擎與視窗；`/model add` 新增節點（`--key-env`、`--ctx`、`--engine`、`--timeout`、`--provider`），`/model route <角色> <節點>` 分流 |
| `/language [語言]` | 顯示或切換回覆語言（`/language` 空值關閉，下一輪起生效） |
| `/theme [名稱]` | 不給名稱時列出配色主題與目前的主題；給名稱就切換（`nebula`、`sunset`、`forest`、`sakura`）。只影響這次執行，要每次啟動都用同一個主題請設 `PENNA_THEME` |
| `/hooks` | 列出已載入的 hooks 與來源 |
| `/worktrees` | 列出任務的 worktree |
| `/diff [stat]` | 檢視工作區尚未 commit 的 git diff |
| `/mcp [status\|reconnect]` | 檢視或重新連線設定好的 MCP 伺服器 |
| `/trust [add\|remove]` | 檢視或管理這個專案資料夾的信任狀態（`~/.penna/trust.json`） |
| `/menu` | 開啟互動指令選單 |
| Ctrl-C | 只中斷目前這次請求 |

輸入列的按鍵（prompt_toolkit 已是必要相依）：

| 按鍵 | 作用 |
|---|---|
| ↑ ↓、Ctrl-R | 歷史紀錄與反向搜尋；歷史存在 `~/.penna/input_history.jsonl`（所有專案共用），跨對話保留。只記主提示送出的行：最多 100 筆（`/config set history_size <筆數>`，下次啟動生效）、連續相同的只記一次、多行輸入算一筆；權限詢問的回答與執行中的插話不記；`/settings api-key …`、`/config set` 的鍵名含 `key`／`token`／`secret`，以及長得像金鑰（`sk-`、`gsk_`、`xai-`、`ghp_`、`Bearer …`）的輸入不記。舊的 `~/.penna/history` 不再讀取，也不會被搬移或刪除 |
| `@` 加路徑開頭 | 補完工作目錄下的檔案與資料夾（略過 `.git`、`node_modules` 等） |
| Esc Enter 或 Ctrl-J | 換行但不送出；貼上多行文字會整段送出 |
| Shift-Tab | 在 `default` → `acceptEdits` → `plan` 之間切換權限模式 |
| Tab | 補完斜線指令 |

**邊做邊調整方向（中途指示）**：模型還在跑的時候直接打字，那些字會在下一輪開始時注入成一句使用者訊息（`<user-steering>` 區塊），模型立刻看得到，不用等整段請求跑完。畫面會顯示「· 已注入你的中途指示：…」讓你確認字沒有被吃掉。跑到一半打的斜線指令不會注入模型，而是先排著，這次請求結束（或被 Ctrl-C 中斷）後依序執行。行內模式（`--no-tui`）的終端機上，請求執行中畫面底部會有一行「↳」輸入框，狀態列改畫在它底下的工具列：Enter 之後出現「↳ 已排入：…」；Ctrl-C 照舊中斷這次請求；Ctrl-D 在請求執行中不會結束 penna；沒送出的字會留到下一個提示。確認選單或 AskUser 跳出來時輸入框先收起、字先記著，選單前 0.5 秒內的 Enter 與字母鍵不算數（那些字還給輸入框），問完輸入框再回來。串流中的回覆在輸入框開著時改成一行一行出現。

**Glob／Grep 的搜尋範圍**：不進入 `.git`、`.venv`、`node_modules`、快取資料夾，以及 `.gitignore` 裡不含萬用字元的單層資料夾名稱（`path` 或樣式開頭直接指進去時例外）。Grep 另外略過隱藏檔與二進位檔，並支援 `output_mode`（`content`、`files_with_matches`、`count`）、`context`（前後文行數）與 `head_limit`。

`/plan` 與 `/build` 是一組：`/plan` 把權限切到 `plan`（寫入類工具被擋）並送出一個要求計畫的提示，看完計畫後用 `/build` 切回進入 `plan` 前的模式（沒有記錄時是 `default`）並開始實作。
`/usage` 的上下文算法與壓縮門檻相同（伺服器回報的 `prompt_tokens` 與純估計取大），所以數字和實際觸發壓縮的判斷一致。

權限詢問的回答：選項依序是「拒絕、允許、一律允許」，直接按 Enter 是拒絕；`y` 允許一次；子 agent 發出的詢問前面標有 `[名字]`；`a` 一律允許（會顯示將新增的規則與存放位置，刪除類指令不提供；修改檔案只記住這個資料夾裡的檔案，受保護的檔案（見「六種權限模式」的 `acceptEdits` 一列）每次都問，工作資料夾外的檔案不提供）；`n` 拒絕，`n <理由>` 會把理由交給模型。

## 程式介面

```python
import asyncio
from pathlib import Path
from penna import Agent, PermissionResult, query
from penna.model.client import OpenAIModel
from penna.context.session import Session

async def main():
    workdir = Path(".")
    model = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local")
    agent = Agent.create(workdir, model, Session.create(workdir))

    async def can_use_tool(req):              # req: events.PermissionRequest
        return PermissionResult(allow=True)   # 或 PermissionResult(False, "理由")、remember=True

    try:
        async for event in query("修好測試", agent, can_use_tool=can_use_tool):
            print(event.type, event.to_dict())
    finally:
        await agent.services.aclose()

asyncio.run(main())
```

`Agent` 由三個物件組成：

- `agent.config`（`RunConfig`）：不可變的設定，例如權限模式、輪數、token 預算、各項執行上限與工具時間上限。要改時用 `agent.reconfigure(max_turns=50)` 換掉整組設定。
- `agent.services`（`RuntimeServices`）：整棵 agent 樹共用的服務，例如權限引擎 `permissions`、`hooks`（`HookDispatcher`）、模型池、背景工作、檢查點、MCP。
- `agent.scope`（`AgentScope`）：每個 agent 自己的狀態，例如工作目錄、模型（實作 `ModelClient` 協定即可）、工具、對話、用量 `usage`。子 agent 的用量會加總到上層。

擴充功能：專案說明檔用 `agent.use_project(ProjectContext.load(workdir))`，任務用 `agent.use_tasks(TaskStore.for_workdir(workdir))`，子 agent 用 `agent.enable_subagents()`，瀏覽器用 `agent.use_browser()`，worktree 用 `agent.use_worktrees(WorktreeManager(workdir))`（在 `use_tasks` 之後）。結束時 `await agent.services.aclose()`。

## 架構

`src/penna/` 分成八個子套件：七個各管一個概念，加上放共用小工具的 `utils/`。要從哪裡開始讀程式碼，見 [架構導讀](penna-architecture.zh-TW.md)；它有由上而下與由下而上兩條路線。

| 子套件 | 責任 |
|---|---|
| `runtime/` | `query()` 與 `TurnRunner`（每一輪分成準備、串流、執行工具、判斷是否結束、收尾）、`Agent`（`agent.py`）、事件型別、工具執行器（時間上限與熔斷）、執行上限與 token 預算（`limits.py`）、`HookDispatcher`（`hooks.py`）、編輯後檢查（`checks.py`）、用量（`usage.py`） |
| `model/` | OpenAI 相容串流客戶端、取樣參數（`sampling.py`）、多節點 `ModelPool`（角色分流、備援、重送、斷路器）、`<think>` 分離、重複輸出偵測、`auto` 模式分類器 |
| `context/` | `.env` 與設定、settings.json、系統提示、專案說明檔／Skill／記憶、Skill 安裝（`skill_install.py`）、三層壓縮、對話存檔（只往後附加的事件日誌與崩潰復原） |
| `permission/` | 六種權限模式、allow/ask/deny 規則、唯讀 Bash 白名單、資料夾信任、git-tree 檢查點 |
| `task/` | 任務儲存與依賴圖、子 agent 與背景子 agent、git worktree |
| `tools/` | 檔案、Bash、Shell、網頁、瀏覽器、AST 符號、任務、worktree 與 MCP 工具 |
| `cli/` | `penna` 進入點、斜線指令、輸入層、Rich 渲染器與狀態列 |
| `utils/` | 檔案鎖、JSON 文字、私有檔案、遮蔽金鑰、暫存檔；不匯入其他子套件 |

`tests/test_architecture_layers.py` 強制檢查依賴方向。由上到下的順序是 `cli`、`runtime`、`tools`、`task`、`permission`、`model`、`context`、`utils`。下層匯入上層只能用 `UPWARD_IMPORT_EXCEPTIONS` 列出的組合。另外，`cli/` 以外的子套件不匯入 `cli/`；`model/`、`context/`、`permission/` 也不匯入 `task/`。

## 開發

```bash
# 在專案根目錄（pyproject.toml 所在處）
uv sync --extra test
uv run pytest -q    # 全部使用假模型與假 SSE 伺服器，不需真的模型
uv run pytest tests --cov=penna --cov-branch --cov-report=json:temp/coverage.json --junitxml=temp/junit.xml -q
uv run python scripts/test_scorecard.py --junit temp/junit.xml --coverage temp/coverage.json
```

Windows 繁中系統（cp950）跑測試前先設 `PYTHONUTF8=1`。記分卡門檻：通過率 100%、總時間 90 秒內、行覆蓋率 95%、分支覆蓋率 90%，核心模組各 95%／90%。

CI（`.github/workflows/ci.yml`）另有 `gates` 工作：`mypy --strict`（`runtime`、`context`、`model`）、分層與並行上限檢查、確定性 eval 與 cassette 回放、SIGKILL 崩潰復原、執行上限與熔斷、全角色備援。

- 測試用的腳本化假模型在 `tests/fake.py`：`FakeModel(call("Read", {...}), text("..."))`，每次 `stream()` 吐出下一組事件，並記下收到的請求。
- 新功能的完成標準：假模型測試全過、記分卡全部通過。
- `PENNA_PROFILE_STARTUP=1`：結束時把啟動各階段花的時間印到 stderr（`cli/bootstrap.py`）。
- 改程式時跑 `python scripts/verify.py`；合併前跑 `python scripts/verify.py --full`（penna-lint、全部測試並行、自我檢查）。其他檢查（`scripts/penna_lint.py`、性質測試、版本號 hook、`scripts/coupling_report.py`）見架構導讀的「安全網」一節。
- 打包：`uv build --out-dir dist` 產生 wheel 與 sdist；推送 `v*` 標籤時，`.github/workflows/release.yml` 另外用 PyInstaller 產生 Windows 與 Linux 的單檔執行檔，一起放上 GitHub Release。

## 疑難排解

| 現象 | 原因與處理 |
|---|---|
| 啟動時 404 | `OPENAI_BASE_URL` 少了 `/v1`，或模型名稱不存在 |
| 啟動畫面警告上下文不一致 | `AGENT_CONTEXT_TOKENS` 與伺服器實際的視窗不同，改 `.env` |
| 啟動時警告 Ollama 的視窗可能只有 4k | 在 Ollama 伺服器設 `OLLAMA_CONTEXT_LENGTH`，penna 的 `AGENT_CONTEXT_TOKENS` 設成同一個數字 |
| PowerShell 中 `&&` 報錯 | Windows PowerShell 5.1 不支援；安裝 Git for Windows 或 PowerShell 7，或設定 `PENNA_SHELL` |
| 中文亂碼 | 使用 Windows Terminal；penna 會把主控台與 PowerShell 輸出切到 UTF-8 |
| 接續對話時顯示「上次執行沒有正常結束」 | 上次 penna 崩潰或被強制結束。照提示檢查列出的檔案與 `git status`；需要時用 `/rewind` 回到先前的檢查點。見「對話存檔與崩潰復原」 |
| 想撤銷一律允許的規則 | 編輯 `<workdir>/.penna/settings.local.json` 的 `permissions.allow` |
