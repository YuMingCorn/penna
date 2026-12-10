<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna 羽毛筆圖示"></p>
<h1 align="center">penna</h1>
<p align="center">跑在 OpenAI 相容模型之上的本地 agent。它會寫程式、讀寫 Office 檔案，在全螢幕終端機裡使用。每個人在自己的電腦上執行，連自己的模型伺服器。</p>
<p align="center"><a href="README.md">English README</a> · <a href="CHANGELOG.md">更新紀錄</a></p>

## 1. 概念

penna 是一個 agent，可以連任何 OpenAI 相容的 chat completions 端點：本機或區網上的模型（vLLM、SGLang、Ollama、llama.cpp、LM Studio），或雲端 API。也能直接打 Anthropic、Gemini 與 OpenAI（Codex）的原生 API：在 penna 裡輸入 `/config set provider anthropic` 後重新啟動，或在 `models.nodes` 給某個節點寫 `"provider": "anthropic"`。penna 把你的需求交給模型，執行模型呼叫的工具，在改動任何東西之前先問你，並即時顯示它在做什麼。

penna 一開始是給一位開發者用的 coding agent，現在服務兩種使用者：

- 想在本機或自架模型上用 coding agent 的開發者。penna 會改檔、執行指令、搜尋程式碼，大一點的工作可以用子 agent 與 git worktree。
- 會計與行政人員。penna 讀 Excel、Word、PowerPoint、PDF，寫 Excel 與 Word。

每個人在自己的電腦上安裝 penna，連自己的模型伺服器。不要把 penna 架成多人共用的服務：那樣 agent 會用服務帳號執行，能讀到每個人的檔案。

## 2. 設計

penna 的核心是 `src/penna/runtime/loop.py` 的 `query()`。它是一個 async generator，把一次請求跑成一個迴圈：呼叫模型、執行模型要的工具、決定要不要再跑一輪。每一步都輸出一個型別化的事件。全螢幕終端機、行內終端機與單次執行的 `-p` 模式都讀同一條事件流。一個 `Agent` 分成三部分：不可變的設定（`RunConfig`）、整棵 agent 樹共用的服務（`RuntimeServices`）、每個 agent 自己的狀態（`AgentScope`）。

penna 有 25 個內建工具，涵蓋檔案、shell 指令、網頁、Playwright 瀏覽器、程式碼符號、Office 文件、任務與子 agent。部分工具要等模型透過 `ToolSearch` 要求才載入，讓本機模型的提示保持精簡。MCP 客戶端（stdio 與 Streamable HTTP）可以加入 MCP 伺服器提供的工具。伺服器宣告的 `readOnlyHint` 只有在 `mcp.json` 裡該伺服器標了 `"trust": true` 時才算數；沒標的話，它的工具在 `default` 模式會詢問，在 `plan` 模式會被拒絕，因為伺服器可以隨意宣告。stdio 伺服器啟動失敗或逾時時，錯誤訊息會附上它最後寫到 stderr 的幾行。Skill 是按需載入的 `SKILL.md` 資料夾。

每個工具呼叫都經過權限引擎：deny、ask、allow 規則，硬拒絕清單，以及六種權限模式，其中一種改由模型分類器代替你判斷。資料夾信任檢查會擋住專案自己會執行程式或改變連線目標的設定（hooks、編輯後檢查指令、MCP 伺服器、模型端點覆寫、不詢問的權限設定），直到你信任這個資料夾。一次請求第一次改檔之前，penna 先拍一個 git-tree 檢查點，`/rewind` 可以回到它。`/rewind` 還原之前，會先把目前的檔案存成一個新的檢查點，所以還原也可以復原。

上下文子系統在對話變長時分三層壓縮，保留兩個記憶資料夾（使用者層由所有專案共用，寫入前一定先問你；另一個每個專案各一份），並把每段對話寫成只往後附加的事件日誌。penna 崩潰後重新載入日誌，告訴你和模型哪些工具呼叫沒有做完。每一個模型呼叫都經過模型池。設定了多個節點時，遇到連線錯誤、逾時或 502、503、504 回應，模型池會換到下一個節點；串流中途斷線時會重送。

程式碼分成 `src/penna/` 底下的八個子套件：七個對應上面的概念（`runtime/`、`model/`、`context/`、`permission/`、`task/`、`tools/`、`cli/`），另外 `utils/` 放只用標準函式庫的小工具。各自的職責見 [README.md](README.md) 第 5 節。層級邊界由 [test_architecture_layers.py](tests/test_architecture_layers.py) 自動檢查。

### 怎麼讀這份程式碼

有兩條閱讀路線。

- **由上而下**：想跟著一次請求走時用這條。從 `penna` 指令往下讀：`cli/__init__.py::main`，接著 `cli/launch.py`（啟動與資料夾信任檢查）、`cli/app.py::build`（組裝 `Agent`）、`cli/app.py::run_session`（互動迴圈）、`runtime/loop.py::TurnRunner`（請求迴圈）、`model/pool.py` 與 `runtime/executor.py`、`permission/engine.py`（模型呼叫，以及帶權限檢查的工具呼叫），最後是 `context/`（設定、對話存檔、記憶、壓縮）。
- **由下而上**：想先認識資料型別時用這條。模組在匯入時沒有循環，所以可以照匯入順序讀：先讀 `utils/`、`model/repetition.py` 與 `runtime/events.py`，再讀 `context/config.py` 與 `tools/base.py`，接著 `model/client.py` 與 `permission/engine.py`，然後 `runtime/executor.py`、`runtime/agent.py`、`runtime/loop.py`，最後是 `cli/`。

哪些檢查會抓到錯誤，見下面的「測試與發佈」。

## 3. 快速開始

1. 安裝 penna。Windows 在 PowerShell 執行：

   ```powershell
   irm https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.ps1 | iex
   ```

   Linux 或 macOS 執行：

   ```bash
   curl -fsSL https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.sh | sh
   ```

2. 在 `~/.penna/`（Windows 是 `%USERPROFILE%\.penna\`）建立設定檔，並指向你的模型伺服器：

   ```bash
   penna setup --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
   ```

   `penna setup` 會寫出 `~/.penna/settings.json`（完整的設定檔，每個設定與常數都列出預設值）和只放金鑰的 `~/.penna/.env`（本機伺服器沒有金鑰時隨便填）。三個旗標都可省略：`--base-url`、`--model` 會當成你自己的值寫進 `settings.json`，`--api-key` 寫進 `.env`。已存在的檔案不會被覆寫。之後的版本改了預設值，你沒動過的值會跟著更新，啟動時用一行告訴你；你自己設的值不動。手動改過檔案後用 `/config reload` 重新讀取。

3. 要調整其他設定就打開 `~/.penna/settings.json`：在 `model` 區塊裡，`base_url` 是伺服器位址，`name` 是模型（留空就用伺服器列出的第一個模型），`context_tokens` 必須等於伺服器實際的上下文視窗。金鑰與 token 不要放在這個檔案，放 `.env`。

4. 到要工作的資料夾啟動 penna：

   ```bash
   cd your-project
   penna
   ```

模型伺服器必須支援串流的 `/chat/completions` 與 function calling。啟動時 penna 會向伺服器查詢上下文視窗，和 `context_tokens` 設定不同時會警告。

## 4. 安裝

除了預先建置的執行檔，penna 需要 Python 3.11 以上。安裝腳本會幫你準備 Python。

### 一行安裝腳本

| 系統 | 指令 |
|---|---|
| Windows（PowerShell） | `irm https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.ps1 \| iex` |
| Linux 與 macOS | `curl -fsSL https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.sh \| sh` |

腳本做三件事：

1. `PATH` 上沒有 `uv` 時，用官方安裝程式安裝 [uv](https://docs.astral.sh/uv/)。
2. 對最新 GitHub Release 的 wheel 執行 `uv tool install --python 3.12`。沒有 Python 3.12 時 uv 會自動下載。
3. 印出接下來的步驟：`penna setup`、編輯 `~/.penna/settings.json` 與 `~/.penna/.env`、執行 `penna`。

要從別的來源安裝，執行腳本前先設定 `PENNA_SOURCE`。值可以是 git 網址、wheel 檔案或網址，或本機資料夾：

```bash
curl -fsSL https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.sh | PENNA_SOURCE=git+https://github.com/OWNER/penna.git sh
```

```powershell
$env:PENNA_SOURCE = "D:\src\penna"; irm https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.ps1 | iex
```

要更新 penna，再執行一次腳本。之後如果找不到 `penna` 指令，執行 `uv tool update-shell` 再開一個新的終端機。

### 預先建置的執行檔

每個 [GitHub Release](https://github.com/OWNER/penna/releases/latest) 都附有不需要 Python 的單檔執行檔：

| 系統 | 下載 | 內容 |
|---|---|---|
| Windows x64 | [penna-windows-x64.zip](https://github.com/OWNER/penna/releases/latest/download/penna-windows-x64.zip) | `penna.exe` |
| Linux x64 | [penna-linux-x64.tar.gz](https://github.com/OWNER/penna/releases/latest/download/penna-linux-x64.tar.gz) | `penna` |

解壓縮後把檔案放進 `PATH` 上的資料夾。執行檔不含 Playwright 的 `Browser` 工具。`office` 助理類型的 Python 計算腳本需要安裝 Python。需要時請改用安裝腳本。

### Windows 安裝程式

`packaging/build_exe.py` 在 `dist/release/` 產生四個 EXE 與 `latest.json`：

| 檔案 | 用途 |
|---|---|
| `penna-setup.exe` | 安裝。內含其他三個 EXE，可以單獨發給別人 |
| `penna.exe` | penna 本體 |
| `update.exe` | 更新 |
| `uninstall.exe` | 移除 |

1. 執行 `penna-setup.exe`。它把 EXE 裝進 `%LOCALAPPDATA%\Programs\penna`，加進使用者 `PATH`（若使用者 `PATH` 上已有其他 `penna`，會把安裝資料夾排在它前面），並登記到 Windows 的**應用程式**清單。若 `PATH` 上仍偵測到其他位置的 `penna`，`penna-setup.exe` 與 `update.exe` 會印出提醒與移除建議。
2. 開一個新的終端機，執行 `penna --version`。

更新：執行 `update.exe`。它讀更新來源的 `latest.json`，版本較新才下載，核對每個檔案的 SHA-256 後才換檔。任何一個檔案不符就一個都不換。更新來源預設是安裝時 `penna-setup.exe` 所在的資料夾。要換來源，把資料夾或 http(s) 網址當參數傳給 `update.exe`，或設定 `PENNA_UPDATE_SOURCE`。`update.exe --check` 只檢查不下載。換檔中途失敗時，已換好的檔案會還原成舊版，這次才新加的檔案會被移開。有檔案沒能還原時，訊息會列出檔名，請重新執行 `update.exe`。

移除：從**設定 > 應用程式**移除 penna，或執行 `uninstall.exe`。它只刪 penna 裝的檔案，資料夾裡沒有 `install.json` 就不刪。`~/.penna`（設定、對話存檔、trace、記憶）預設保留。要一併刪除，回答提示時選 `y`，或加 `--purge`。

發佈新版：執行 `uv run --no-project --with pyinstaller --with-editable . python packaging/build_exe.py`，再把整個 `dist/release/` 複製到更新來源。

### 從原始碼安裝

clone 這個 repo 之後，用 uv 或 pip 安裝：

```bash
uv tool install .                 # 安裝 penna 指令
uv sync --extra test              # 或：在 .venv 建立開發環境
pip install -e ".[test]"          # 或：用 pip 裝進你自己的虛擬環境
```

Windows 上也可以執行 repo 根目錄的 `install.bat`：它用 uv 建置 wheel，再從 wheel 安裝 `penna` 指令。

## 5. 參考

### 套件資訊

- 套件名稱：`penna`（Python 匯入名稱相同）。啟動指令：`penna` 或 `python -m penna`。
- 版本：只定義在 `src/penna/__init__.py`，`penna --version` 會印出。
- 執行期依賴：`httpx`、`rich`、`python-dotenv`、`prompt_toolkit`、`pypdf`。
- 品牌外觀：羽毛筆圖示在 `assets/penna-icon.svg`。配色主題在 `src/penna/cli/theme.py`，預設主題 `nebula` 的主色是天藍（`#38bdf8`）。

### 在 penna 裡設定模型 IP、API Key 與模型名稱

啟動後輸入 `/settings` 指令即可切換。預設寫進使用者層的 `~/.penna/settings.json`，每個專案都用得到；加 `--scope project` 或 `--scope local` 改寫專案內的 `.penna/settings.json` 或 `.penna/settings.local.json`。金鑰不寫進任何設定檔，只存進 `~/.penna/.env`（變數 `PENNA_KEY_DEFAULT`），設定檔只記變數名稱：

```text
/settings ip 192.168.1.50:8080
/settings api-key 你的金鑰
/settings model 模型名稱
/settings
```

只輸入 IP 與埠（例如 `192.168.1.50:8080`）會自動補成 `http://192.168.1.50:8080/v1`，畫面上的金鑰會遮罩。`/model add`、`/model remove`、`/model route` 一樣預設寫進 `~/.penna/settings.json`，可加 `--scope user|project|local`；`/model add --api-key` 的金鑰存在 `~/.penna/.env` 的 `PENNA_KEY_<節點名稱>`。要寫的那一層被更高優先的來源（環境變數、命令列旗標、local 或專案設定）蓋過時，指令會說出真正生效的是哪一個。

在互動終端機只輸入 `/model` 會開啟鍵盤管理面板：↑／↓ 選節點，Enter 換主模型（只在這次對話有效），`a` 新增、`e` 編輯、`d` 刪除（再按 `d` 或 `y` 確認），`p` 探測選到的節點、`P` 探測全部（在背景跑），Tab 切到角色分流，用 ←／→ 換角色的節點或寫入範圍，Esc 關閉。`/model list` 照舊印出表格。

### 設定來源與優先順序

每個設定都依同一個順序決定，由低到高：內建預設值、套件內附的 `.env`、使用者設定檔裡 penna 自動產生的預設值、`~/.penna/.env`、使用者設定檔 `~/.penna/settings.json`（你自己設的值）、專案的 `.penna/settings.json`、專案的 `.env`、`.penna/settings.local.json`、真實的環境變數、命令列旗標。`/config get <名稱>` 會顯示目前生效的值、它來自哪一層，以及被它蓋過的值。

- 使用者設定檔列出每個設定與可調常數。`~/.penna/settings.baseline.json` 記下哪些值是 penna 自動寫的；之後的版本改了預設值，你沒動過的值會跟著更新，你自己設的值不動。
- 手動改檔後用 `/config reload` 重新讀取，不必重啟；`/config reset <名稱>` 還原成內建預設值。
- `/settings` 面板的第五個分頁「常數」列出每個常數的值、來源、預設值與範圍。`/` 篩選，`s` 切換要寫入的檔案，Enter 修改，`r` 還原。啟動時就決定大小的常數（標示「重啟」）要下次啟動才生效。
- 注意：使用者設定檔裡你自己設的值，順位高於 `~/.penna/.env`；penna 自動寫的預設值（`/config get` 標成「user（自動產生）」）順位低於 `~/.penna/.env`、高於套件內附的 `.env`，所以你在 `~/.penna/.env` 手動加的行會生效。`/config set` 與 `/config reset` 預設寫使用者設定檔，要寫專案檔加 `--scope local` 或 `--scope project`。
- `/config reload` 不套用標示「重啟」的常數，只列出它們，下次啟動才生效。`.env` 不是 UTF-8 時，啟動會略過那個檔並警告。

### 上下文壓縮策略

預設的 `sync` 策略在上下文達門檻時當場摘要。可選的 `precompute` 策略（`compaction_strategy`，環境變數 `AGENT_COMPACTION_STRATEGY`）會先在背景寫好摘要：

- 用量到摘要點的 80%（`compact_precompute_ratio`）時開始背景摘要。前綴達 100,000 token（`compact_shard_min_tokens`）時分成三個錯開送出的請求，否則一個請求。
- 到摘要點時直接換上寫好的摘要，加上一段接續說明，最近幾則訊息一併保留。使用者訊息一律逐字保留；若換上摘要後對話縮短不到 12%（`COMPACT_MIN_REDUCTION_RATIO`），保留的最近訊息裡過長的工具輸出可能被截短。`compact_swap_cap_tokens` 可另設摘要點上限（0 表示不設）；`compact_user_messages_budget`（8,000 token）是摘要裡列出所有使用者訊息那一節的預算。
- 摘要回覆被截斷（重複迴圈保護、`length` 或 `max_tokens`）時視為失敗：重試一次，仍失敗就退回。背景摘要失敗或對話在它寫的期間被改動時，退回同步摘要。子 agent 一律用 `sync`。
- 摘要漏掉使用者訊息清單時，penna 用先前的標頭與之後的訊息逐字補回這一節，並在壓縮完成那行說明。
- `precompute` 策略下不單獨清除舊工具輸出：清除點等於摘要點。

### 首次開啟專案的資料夾信任確認

penna 會檢查專案的設定檔（`.penna/settings.json`、`.penna/settings.local.json`、`.penna/mcp.json`）與專案的 `.env`。只有帶著下列內容的資料夾才會詢問：

- 專案的 `command` 或 `http` hook，或編輯後檢查指令（`postEditChecks`）。
- 專案的 MCP 伺服器。
- 改掉的模型端點、金鑰、模型名稱或 proxy 設定。
- 讓 penna 不再詢問就動手的設定：專案的 `allow` 規則，或預設權限模式設成 `bypassPermissions`、`auto`。`dontAsk` 只拒絕、不動手，比 default 更嚴，不在此列。

沒有這些的資料夾直接開啟，不問任何問題。

有這些內容而且還沒信任時，penna 會在載入它們之前先顯示確認框，逐項列出偵測到的內容。請選擇：

1. 輸入 `1` 或 `y`：信任此資料夾並記住（寫入使用者層的 `~/.penna/trust.json`，`PENNA_HOME` 可以改位置）。
2. 輸入 `2` 或 `s`：僅本次對話信任，不寫入磁碟。
3. 輸入 `3` 或 `n`：不信任（預設）。penna 以受限模式繼續：略過上面那些專案項目，聊天、讀寫檔案、說明檔與 Skill 照常。
4. 按 Ctrl-C：直接以結束碼 130 離開，不開啟畫面也不寫入信任清單。

非互動模式（`-p` 或 stdin 不是終端機）不詢問：直接以受限模式繼續，並在 stderr 印一次怎麼信任的說明，結束碼不受影響。要載入那些項目，請加上 `--trust` 或設定 `AGENT_TRUST=1`。信任清單不放在專案資料夾裡，所以 repo 夾帶的 `.penna/trust.json` 不會生效。

### 全螢幕介面與斜線指令

在終端機裡 penna 預設開全螢幕介面，`--no-tui` 或 `AGENT_TUI=0` 改用行內介面。PgUp／PgDn 或滑鼠滾輪捲動對話紀錄，Ctrl+Home／Ctrl+End 跳到最上面或回到底部。每個工具呼叫是一張原地更新的卡片並顯示單次耗時（超過 1 分鐘為 `1m0s`、超過 1 小時為 `1h0m0s`），Bash 大檔或失控串流會在上限安全截斷並即時回報進度；模型的思考收合成一行「✻ 思考 N 字」，Ctrl+O 一次展開或收合全部被截斷的卡片與思考區塊。`AskUser` 表單於分隔線下方原地展開而不蓋掉上方對話，所有選項清單的最後一項下方都直接提供 `(type something)` 輸入框，純靠方向鍵與打字即可自訂回答，不必按 Tab。全站文字輸入框（包含 `/settings`、主輸入框與提問表單）共用 Ctrl+A 全選、Ctrl+Shift+方向鍵選取與直接刪除／覆蓋。請求或需要等模型的斜線指令（例如 `/compact`、`/recap`）執行中按 Esc 可中斷它（全螢幕 TUI 與行內 steering 行為一致，優先關閉開啟中的覆蓋層、補全選單或提問卡片）；輸入支援雙模式：Ctrl+Enter（不支援 kitty 協定或 modifyOtherKeys 的終端機可用 Alt+S）立即注入：馬上停下模型串流或正在跑的工具批次，下一輪帶著這段指示繼續，Enter 則排隊等待當前請求跑完再送出，輸入框空白時按 ↑ 取回最新一則。`/mode` 切換後輸入框旁保持乾淨不加標籤，僅於底端狀態列同步顯示目前模式；上下文壓縮完成當下即刻更新進度條，清除舊工具輸出時僅在佔位符確實省下 token 時才替換，並以 append-only `clear_outputs` 紀錄持久化（磁碟保留原始輸出，重載還原清除後狀態），連續兩次低收益清除自動升級摘要，針對 64k／128k／256k 視窗控制單次讀檔量、重讀去重與冷卻門檻以防止讀檔壓縮死循環。新增或修改 Skill 免重啟即自動熱重載，可直接透過 `/<skill>` 呼叫並出現在 `/` 補全選單，並支援斜線指令別名補全。`/model add` 不帶參數時進入互動引導流程，內建本機與雲端常用預設。`/exit` 並行關閉服務與子行程並還原終端機狀態。

在 penna 裡輸入 `/help` 會列出全部斜線指令（`test_commands.py::test_help_lists_every_handler` 檢查清單完整）。`/effort`（或啟動旗標 `--effort`、`AGENT_EFFORT`、`penna config set effort`）可調整模型推論程度，依目前 provider 轉成對應欄位（OpenAI 相容端點送 `reasoning_effort`、Codex 送 `reasoning.effort`、支援的 Anthropic 模型送 `output_config.effort`、Gemini 依版本送 `thinkingLevel` 或 `thinkingBudget`）；不支援的 provider 或模型不送出該欄位，`/status` 也會顯示目前推論程度。`penna config list|get|set|reset` 透過快速路徑執行，不建構完整 agent 也不連線模型。子 agent 執行中會即時回報進度，結束後回報任務內容、token 與估算美元費用並計入總帳（`/usage` 可看各 agent 費用明細）。

### 執行上限、崩潰復原、可觀測紀錄與模型備援

- **執行上限與迴圈保護**：每個工具呼叫都有時間上限（預設 120 秒，個別工具最多 3600 秒）。同時執行的工具、子 agent 與背景工作都有硬上限。`CallBreaker` 會拒絕連續失敗 3 次的相同呼叫，也會熔斷連續回傳相同結果的重複工具迴圈；輸出變化或可能改動檔案的呼叫成功時重置計數。
- **崩潰復原與邊界保護**：對話存成只往後附加的事件日誌（含 `clear_outputs` 清除標記，磁碟保留原始輸出）。送往模型前會將截斷或無法解析的工具呼叫 JSON 參數淨化為合法物件。penna 崩潰或被強制結束後，用 `--continue` 或 `--resume` 接續時，會說明哪些工具沒做完、哪些背景工作的結果不會回來，`/rewind` 也能回到崩潰前的檢查點。
- **五類可觀測紀錄**：`src/penna/utils/observability.py` 將應用生命週期（`lifecycle`）、關鍵路徑入口／檢查點／出口（`path`）、元件間資料流（`dataflow`）、系統資源與持續增長異常偵測（`resource`）、以及含完整堆疊與秘密遮罩的錯誤脈絡（`error`）寫入每次執行的 `events.jsonl`，可供除錯與自動化驗證直接查詢。
- **模型備援與串流安全**：所有模型呼叫（主 agent、子 agent、壓縮、分類器、記憶挑選、prompt hook）都經過模型池。記憶挑選預設關閉，`/config set memory_select true` 或 `AGENT_MEMORY_SELECT=1` 可以開啟。設定了多個節點時，連線錯誤、串流讀取／協定錯誤、逾時或 502、503、504 會換到 `fallback_order` 的下一個節點。回覆輸出到一半才斷線時，會先結算已提早啟動的工具任務，作廢已輸出的部分並重送，最多 2 次。若回應因 `finish_reason="length"` 截斷，會寫入 trace 並顯示截斷提示。Anthropic 端點支援將系統提示拆成兩段可快取區塊。

### 用 trace 當訓練資料

每次執行的 trace 記下每次模型呼叫實際送出的請求與完整回應（文字、推理、工具呼叫）。`penna trace export <traces 目錄> -o train.jsonl` 把主 agent 的每一輪轉成一行 `{messages, tools, meta}`，格式是 OpenAI 對話格式。

### 升級到 0.1.0

- **專案資料夾**：`~/.penna/projects/<鍵>/` 的鍵改成 `<名字>-<16 位十六進位>`，雜湊算自正規化後的完整路徑。`foo-bar`、`foo/bar`、`foo.bar` 不再共用對話、trace 與記憶。
  - 第一次啟動時，舊鍵資料夾裡每次執行的 `~/.penna` trace manifest 都指向這個路徑，penna 才把它改名成新鍵，並印一行說明。
  - 無法證明歸屬的資料夾留在原地，並印出原因。例如只有 `memory/` 的資料夾（總在 repo 子目錄啟動時就是這樣，因為專案記憶以 git 根為鍵），或設了 `trace_dir=project`。請手動搬到新鍵，說明裡列有新舊兩個路徑。
- **記憶**：分兩層：使用者層（`~/.penna/memory`，所有專案都載入，每次寫入先問你）與專案層。使用者層寫入的確認畫面列出完整路徑與內容。
- **`-p` 文字模式**：stdout 只留答案；通知、工具卡、狀態列改走 stderr。`-p "/compact"` 這類內建指令回傳 2，不送給模型。
- **壓縮**：`sync` 策略的摘要改用六節的「Context Compaction」提示詞。壓縮流程搬到 `runtime/compaction.py`（由 stage 組成的管線）。Python 呼叫端：`main_request(agent)` 改成 `agent.main_request()`；`compact_now` 改從 `penna.runtime.compaction` 匯入。
- **重播工具**：`scripts/replay_compaction.py` 用另一份摘要提示詞重播 trace 裡記下的壓縮請求，並計算摘要保留了多少識別字（路徑、符號、指令）。預設只送到本機或私有網段的 `--base-url`（`--allow-remote` 可解除）。

### 從 0.0.21 或更早的版本升級

0.0.22 到 0.0.33 重建了執行期。升級時請檢查下列項目：

- **Hooks**：`settings.json` 的 hooks 只接受這十三個事件：`before_tool`、`after_tool`、`after_edit`、`on_stop`、`on_error`、`on_permission_denied`（工具呼叫被拒絕時執行，payload 有 `tool_name`、`tool_input`、`reason`，只通知），以及下面幾個生命週期事件。`session_start`（payload 的 `source`：`startup`、`resume` 或 `clear`；它的 `additionalContext` 會在下一則沒被擋下的訊息裡送給模型一次）與 `session_end`（payload 的 `reason`：`exit`、`clear` 或 `other`）包住一段對話，`-p` 也會跑。`user_prompt_submit`（payload 有 `prompt`）在訊息送給模型之前跑：exit code 2 或 `{"decision": "block"}` 會丟掉這則訊息、把理由顯示給使用者，這次請求以 `hook_stop` 結束；`additionalContext` 附在訊息後面。`subagent_start`（payload 有 `agent_type`、`description`、`prompt`）與 `subagent_stop`（payload 有 `agent_type`、`description`、`stop_reason`、`final_text`）在子 agent 前後跑，只通知。`before_compact`（payload 的 `trigger`：手動 `/compact` 是 `manual`，門檻是 `auto`）與 `after_compact`（payload 有 `trigger`、`tokens_before`、`tokens_after`）在主 agent 每次壓縮時各跑一次，只通知。`matcher` 是正規表示式：工具事件比對工具名稱，子 agent 事件比對 `agent_type`，壓縮事件比對 `trigger`，`session_start` 比對 `source`，`session_end` 比對 `reason`；`on_stop` 與 `user_prompt_submit` 不看 matcher。`after_tool` hook 可以回 `updatedOutput` 取代 MCP 工具的輸出；內建工具的輸出不會被改，只警告一次。舊名稱（例如 `PreToolUse`、`PostToolUse`、`Stop`）不會載入，啟動時會顯示錯誤。對應方式：`PreToolUse` 改成 `before_tool`；`PostToolUse` 改成 `after_tool`（每個執行過的呼叫之後都會跑，失敗的也算），只需要在改檔後執行時用 `after_edit`；`PostToolUseFailure` 改成 `on_error`；`Stop` 改成 `on_stop`，主 agent 與子 agent 結束時都會跑（payload 有 `agent_name` 與 `depth`，hook 可以據此區分）；`SubagentStart`、`SubagentStop` 改成 `subagent_start`、`subagent_stop`；`SessionStart`、`SessionEnd`、`UserPromptSubmit` 改成 `session_start`、`session_end`、`user_prompt_submit`；`PreCompact`、`PostCompact` 改成 `before_compact`、`after_compact`。其他舊事件沒有替代。hook 腳本從 stdin 讀到的 `hook_event_name` 也變成新名稱，所以除了設定檔，腳本也要一起改。
- **具名 agent 與 Monitor**：具名子 agent 是 `~/.penna/agents/`（使用者）與 `.penna/agents/`（專案，受限模式下略過）裡的 Markdown 檔，frontmatter 有 `name`、`description`、`tools`、`disallowedTools`、`model`、`permissionMode`、`maxTurns`，內文加在子 agent 規則之前。有定義時 `Agent` 工具才多出 `subagent_type`；`/agents` 列出定義；`subagent_start`/`subagent_stop` hook 依 agent 類型比對（沒指定時是 `general-purpose`）。`Monitor` 在背景執行指令，每一行 stdout 都是送給模型的事件（200 毫秒內的行合成一個事件；預設時限 300 秒，最多 1800 秒；一分鐘超過 30 行就停止）。`Bash` 權限規則也管 `Monitor`，`KillShell` 可以停掉它。主 agent 閒置而背景工作、監看或任務有新消息時，penna 會自己開始一輪（最多連續 5 次，你在打字時不會）。
- **Hook 類型**：`agent` 類型已移除，改用 `command`、`http` 或 `prompt`。
- **team 功能**：已移除，包括 `SpawnTeammate`、`SendMessage`、`TeamStatus` 工具、`/team` 指令、`AGENT_TEAM`、`AGENT_TEAM_MAX_MEMBERS`，以及模型角色 `teammate`。`models.routing` 裡的 `teammate` 會被忽略，`models.sampling` 裡的會在啟動時列為錯誤。
- **token 預算**：`AGENT_MAX_QUERY_TOKENS=0` 現在是「自動」（模型視窗 × 100，視窗未知時 500 萬），不再是不限。
- **Python 介面**：`AgentContext` 改名 `Agent`，用 `Agent.create(...)` 建立；`query()` 直接收 agent（`query(prompt, agent, can_use_tool=...)`），不再收 `ctx=` 與 `session=`。範例見 [README.md](README.md) 的 Python library 一節。
- **行為**：只有一個模型節點時，串流中途斷線也會重送，最多 2 次。一次請求裡第一次出現重複迴圈時，penna 截掉重複的回覆，附上警告請模型重答；連續第二次才結束請求。

### 測試與發佈

測試都在離線狀態執行，不需要真實模型：

```bash
python scripts/verify.py          # 改程式時：只跑受影響的測試
python scripts/verify.py --full   # 落地前：平行跑全部測試，再跑 verify-penna
```

每個改到 `src/penna/` 的 commit 都要升版號：執行 `python scripts/bump_version.py "說明"`，它會升版並在 [CHANGELOG.md](CHANGELOG.md) 加一段。每個 clone 執行一次 `git config core.hooksPath .githooks`，忘了升版的 commit 就會被擋下。這個 pre-commit 也對暫存的檔案跑 `scripts/penna_lint.py --staged`。

其他檢查：`python scripts/penna_lint.py` 的結果必須是 `0 new, 0 stale`；`tests/test_architecture_layers.py` 擋下沒登記的往上匯入與模組之間的匯入循環；Hypothesis 性質測試找到的失敗輸入用 `@example(...)` 釘住，不用 `@seed`；`python scripts/coupling_report.py` 重算耦合數字；`python scripts/check_doc_refs.py` 檢查文件裡的程式碼參照，`tests/test_doc_refs.py` 讓每次 pytest 都跑這個檢查。

CI 的 `gates` 工作另外檢查 `mypy --strict`（`runtime`、`context`、`model`）、分層與並行上限、確定性 eval 與 cassette 回放、SIGKILL 崩潰復原、執行上限與熔斷、全角色備援。專案支援的最低版本是 Python 3.11，部分 `asyncio` 行為在 3.11 上不同：改到 asyncio 相關程式時，落地前也用 3.11 跑一次測試（`uv sync --python 3.11 --extra test`）。

推送 `v0.0.74` 這類標籤就會發佈：[release.yml](.github/workflows/release.yml) 建置 wheel 與 sdist，用 [packaging/penna.spec](packaging/penna.spec) 以 PyInstaller 建置 Windows 與 Linux 的執行檔，確認執行檔能印出版本並建立 `.env`，再把四個檔案放上 GitHub Release。

### 文件導覽

| 想做什麼 | 讀這裡 |
|---|---|
| 每個版本改了什麼 | [CHANGELOG.md](CHANGELOG.md)：每版附 commit、子系統與行為改變 |
| 小模型靜態程式碼稽核 | [verify-penna/README.md](verify-penna/README.md) |
