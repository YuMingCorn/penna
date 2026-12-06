<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna 羽毛筆圖示"></p>
<h1 align="center">penna</h1>
<p align="center">跑在 OpenAI 相容模型之上的本地 agent。它會寫程式、讀寫 Office 檔案，可以在全螢幕終端機或瀏覽器裡使用。每個人在自己的電腦上執行，連自己的模型伺服器。</p>
<p align="center"><a href="README.md">English README</a> · <a href="docs/penna-manual.zh-TW.md">使用手冊</a> · <a href="docs/penna-subsystems.zh-TW.md">子系統對照</a> · <a href="docs/penna-architecture.zh-TW.md">架構閱讀指南</a> · <a href="CHANGELOG.md">更新紀錄</a></p>

## 1. 概念

penna 是一個 agent，可以連任何 OpenAI 相容的 chat completions 端點：本機或區網上的模型（vLLM、SGLang、Ollama、llama.cpp、LM Studio），或雲端 API。也能直接打 Anthropic、Gemini 與 OpenAI（Codex）的原生 API：在 penna 裡輸入 `/config set provider anthropic` 後重新啟動，或在 `models.nodes` 給某個節點寫 `"provider": "anthropic"`，細節見手冊的「雲端 provider」一節。penna 把你的需求交給模型，執行模型呼叫的工具，在改動任何東西之前先問你，並即時顯示它在做什麼。

penna 一開始是給一位開發者用的 coding agent，現在服務兩種使用者：

- 想在本機或自架模型上用 coding agent 的開發者。penna 會改檔、執行指令、搜尋程式碼，大一點的工作可以用子 agent 與 git worktree。
- 會計與行政人員。penna 讀 Excel、Word、PowerPoint、PDF，寫 Excel 與 Word，也能用 `penna web` 在瀏覽器裡使用。

每個人在自己的電腦上安裝 penna，連自己的模型伺服器。不要把 penna 架成多人共用的服務：那樣 agent 會用服務帳號執行，能讀到每個人的檔案。

## 2. 設計

penna 的核心是 `src/penna/runtime/loop.py` 的 `query()`。它是一個 async generator，把一次請求跑成一個迴圈：呼叫模型、執行模型要的工具、決定要不要再跑一輪。每一步都輸出一個型別化的事件。全螢幕終端機、行內終端機、`penna web` 與單次執行的 `-p` 模式都讀同一條事件流。一個 `Agent` 分成三部分：不可變的設定（`RunConfig`）、整棵 agent 樹共用的服務（`RuntimeServices`）、每個 agent 自己的狀態（`AgentScope`）。

penna 有 25 個內建工具，涵蓋檔案、shell 指令、網頁、Playwright 瀏覽器、程式碼符號、Office 文件、任務與子 agent。部分工具要等模型透過 `ToolSearch` 要求才載入，讓本機模型的提示保持精簡。MCP 客戶端（stdio 與 Streamable HTTP）可以加入 MCP 伺服器提供的工具。Skill 是按需載入的 `SKILL.md` 資料夾。

每個工具呼叫都經過權限引擎：deny、ask、allow 規則，硬拒絕清單，以及六種權限模式，其中一種改由模型分類器代替你判斷。資料夾信任檢查會擋住專案自己會執行程式或改變連線目標的設定（hooks、編輯後檢查指令、MCP 伺服器、模型端點覆寫、不詢問的權限設定），直到你信任這個資料夾。一次請求第一次改檔之前，penna 先拍一個 git-tree 檢查點，`/rewind` 可以回到它。

上下文子系統在對話變長時分三層壓縮，每個專案保留一個記憶資料夾，並把每段對話寫成只往後附加的事件日誌。penna 崩潰後重新載入日誌，告訴你和模型哪些工具呼叫沒有做完。每一個模型呼叫都經過模型池。設定了多個節點時，遇到連線錯誤、逾時或 502、503、504 回應，模型池會換到下一個節點；串流中途斷線時會重送。

程式碼分成 `src/penna/` 底下的八個子套件：七個對應上面的概念（`runtime/`、`model/`、`context/`、`permission/`、`task/`、`tools/`、`cli/`），另外 `utils/` 放只用標準函式庫的小工具。各自的職責見 [README.md](README.md) 第 5 節。層級邊界由 [test_architecture_layers.py](tests/test_architecture_layers.py) 自動檢查。

### 怎麼讀這份程式碼

有兩條閱讀路線，兩條都寫在[架構閱讀指南](docs/penna-architecture.zh-TW.md)裡，每一步都標出要打開的檔案與符號。[docs/penna-architecture.html](docs/penna-architecture.html) 用一步加一個部分的圖呈現同樣的兩條路線；請下載後用瀏覽器開啟。

- **由上而下**：想跟著一次請求走時用這條。從 `penna` 指令往下讀：`cli/__init__.py::main`，接著 `cli/launch.py`（啟動與資料夾信任檢查）、`cli/app.py::build`（組裝 `Agent`）、`cli/app.py::run_session`（互動迴圈）、`runtime/loop.py::TurnRunner`（請求迴圈）、`model/pool.py` 與 `runtime/executor.py`、`permission/engine.py`（模型呼叫，以及帶權限檢查的工具呼叫），最後是 `context/`（設定、對話存檔、記憶、壓縮）。
- **由下而上**：想先認識資料型別時用這條。模組在匯入時沒有循環，所以可以照匯入順序讀：先讀 `utils/`、`model/repetition.py` 與 `runtime/events.py`，再讀 `context/config.py` 與 `tools/base.py`，接著 `model/client.py` 與 `permission/engine.py`，然後 `runtime/executor.py`、`runtime/agent.py`、`runtime/loop.py`，最後是 `cli/`。

同一份指南還有一張「要改 X，先讀 Y」的表，以及一節說明哪些檢查會抓到錯誤（見下面的「測試與發佈」）。另外兩份文件：

- [子系統對照](docs/penna-subsystems.zh-TW.md)：常見的 agent 子系統（Engine、Tools、Skills、Plugins、Permissions、Hooks、Commands、MCP、Memory、Coordinator）各自在 penna 的哪些程式碼裡，以及 penna 沒有哪些。
- [penna 整體架構](docs/penna-architecture-six-subsystems.html)：用逐步疊加的圖一次加上一個子系統，並追蹤一次真實請求經過全部子系統。請下載後用瀏覽器開啟。那次執行來自 [docs/penna-architecture-demo.py](docs/penna-architecture-demo.py)，只有模型是腳本化的。

## 3. 快速開始

1. 安裝 penna。Windows 在 PowerShell 執行：

   ```powershell
   irm https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.ps1 | iex
   ```

   Linux 或 macOS 執行：

   ```bash
   curl -fsSL https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.sh | sh
   ```

2. 建立設定檔 `~/.penna/.env`（Windows 是 `%USERPROFILE%\.penna\.env`）：

   ```bash
   penna setup
   ```

3. 打開 `~/.penna/.env`，填好模型伺服器：

   ```ini
   # 伺服器 OpenAI 相容介面的 /v1 位址
   OPENAI_BASE_URL=http://127.0.0.1:11434/v1
   # 伺服器的金鑰；本機伺服器沒有金鑰時隨便填
   OPENAI_API_KEY=ollama
   # 留空就用伺服器列出的第一個模型
   AGENT_MODEL=qwen3-coder:30b
   # 必須等於伺服器實際的上下文視窗
   AGENT_CONTEXT_TOKENS=65536
   ```

4. 到要工作的資料夾啟動 penna：

   ```bash
   cd your-project
   penna
   ```

   想在瀏覽器裡用，改執行 `penna web`，它會開一個 `127.0.0.1` 的網頁。

模型伺服器必須支援串流的 `/chat/completions` 與 function calling。啟動時 penna 會向伺服器查詢上下文視窗，和 `AGENT_CONTEXT_TOKENS` 不同時會警告。vLLM、SGLang、Ollama、llama.cpp、LM Studio 各自要開的伺服器選項見[使用手冊](docs/penna-manual.zh-TW.md)的「連到推論引擎」一節。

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
3. 印出接下來的步驟：`penna setup`、編輯 `~/.penna/.env`、執行 `penna`。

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

解壓縮後把檔案放進 `PATH` 上的資料夾。執行檔不含 Playwright 的 `Browser` 工具。有兩個功能需要安裝 Python：`penna web --shortcut`，以及 `office` 助理類型的 Python 計算腳本。需要它們時請改用安裝腳本。

### Windows 安裝程式

`packaging/build_exe.py` 在 `dist/release/` 產生四個 EXE 與 `latest.json`：

| 檔案 | 用途 |
|---|---|
| `penna-setup.exe` | 安裝。內含其他三個 EXE，可以單獨發給別人 |
| `penna.exe` | penna 本體 |
| `update.exe` | 更新 |
| `uninstall.exe` | 移除 |

1. 執行 `penna-setup.exe`。它把 EXE 裝進 `%LOCALAPPDATA%\Programs\penna`，加進使用者 `PATH`，並登記到 Windows 的**應用程式**清單。
2. 開一個新的終端機，執行 `penna --version`。

更新：執行 `update.exe`。它讀更新來源的 `latest.json`，版本較新才下載，核對每個檔案的 SHA-256 後才換檔。任何一個檔案不符就一個都不換。更新來源預設是安裝時 `penna-setup.exe` 所在的資料夾。要換來源，把資料夾或 http(s) 網址當參數傳給 `update.exe`，或設定 `PENNA_UPDATE_SOURCE`。`update.exe --check` 只檢查不下載。換檔中途失敗時，已換好的檔案會還原成舊版，這次才新加的檔案會被移開；有檔案沒能還原時，訊息會列出檔名，請重新執行 `update.exe`。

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

啟動後輸入 `/settings` 指令即可切換，並寫入專案內的 `.penna/settings.local.json`（不會進 git）：

```text
/settings ip 192.168.1.50:8080
/settings api-key 你的金鑰
/settings model 模型名稱
/settings
```

只輸入 IP 與埠（例如 `192.168.1.50:8080`）會自動補成 `http://192.168.1.50:8080/v1`，畫面上的金鑰會遮罩。跨專案的預設值放在 `penna setup` 建立的 `~/.penna/.env`。

### 首次開啟專案的資料夾信任確認

penna 會檢查專案的設定檔（`.penna/settings.json`、`.penna/settings.local.json`、`.penna/mcp.json`）與專案的 `.env`。只有帶著下列內容的資料夾才會詢問：

- 專案的 `command` 或 `http` hook，或編輯後檢查指令（`postEditChecks`）。
- 專案的 MCP 伺服器。
- 改掉的模型端點、金鑰、模型名稱或 proxy 設定。
- 讓 penna 不再詢問就動手的設定：專案的 `allow` 規則，或預設權限模式設成 `bypassPermissions`、`dontAsk`、`auto`。

沒有這些的資料夾直接開啟，不問任何問題。

有這些內容而且還沒信任時，penna 會在載入它們之前先顯示確認框，逐項列出偵測到的內容。請選擇：

1. 輸入 `1` 或 `y`：信任此資料夾並記住（寫入使用者層的 `~/.penna/trust.json`，`PENNA_HOME` 可以改位置）。
2. 輸入 `2` 或 `s`：僅本次對話信任，不寫入磁碟。
3. 輸入 `3` 或 `n`：不信任（預設）。penna 以受限模式繼續：略過上面那些專案項目，聊天、讀寫檔案、說明檔與 Skill 照常。

非互動模式（`-p`、`penna web` 或 stdin 不是終端機）不詢問：直接以受限模式繼續，並在 stderr 印一次怎麼信任的說明，結束碼不受影響。要載入那些項目，請加上 `--trust` 或設定 `AGENT_TRUST=1`。信任清單不放在專案資料夾裡，所以 repo 夾帶的 `.penna/trust.json` 不會生效。

### 全螢幕介面與斜線指令

在終端機裡 penna 預設開全螢幕介面，`--no-tui` 或 `AGENT_TUI=0` 改用行內介面。PgUp／PgDn 或滑鼠滾輪捲動對話紀錄，Ctrl+Home／Ctrl+End 跳到最上面或回到底部。每個工具呼叫是一張原地更新的卡片，模型的思考收合成一行「✻ 思考 N 字」，Ctrl+O 展開或收合最近一個被截斷的卡片或思考區塊。請求執行中送出的文字先排在輸入框上方的預覽裡，輸入框空著時按 ↑ 取回最新一則。權限詢問把「拒絕」列在第一個，直接按 Enter 就是拒絕。`/theme` 在執行中切換配色主題（`nebula`、`sunset`、`forest`、`sakura`），環境變數 `PENNA_THEME` 指定啟動時的主題。

在 penna 裡輸入 `/help` 會列出全部斜線指令（`test_commands.py::test_help_lists_every_handler` 檢查清單完整）。每個指令的說明見[使用手冊](docs/penna-manual.zh-TW.md)。

### 執行上限、崩潰復原與模型備援

- **執行上限**：每個工具呼叫都有時間上限（預設 120 秒，個別工具最多 3600 秒）。同時執行的工具、子 agent 與背景工作都有硬上限。同一個呼叫（同一個工具、同樣的參數）連續失敗 3 次後直接拒絕；這個呼叫成功時它的計數歸零，可能改動檔案的呼叫成功時全部計數歸零。
- **崩潰復原**：對話存成只往後附加的事件日誌。penna 崩潰或被強制結束後，用 `--continue` 或 `--resume` 接續時，會說明哪些工具沒做完、哪些背景工作的結果不會回來，`/rewind` 也能回到崩潰前的檢查點。
- **模型備援**：所有模型呼叫（主 agent、子 agent、壓縮、分類器、記憶挑選、prompt hook）都經過模型池。設定了多個節點時，連線錯誤、逾時或 502、503、504 會換到 `fallback_order` 的下一個節點。回覆輸出到一半才斷線時，作廢已輸出的部分並重送，最多 2 次。

詳細的預設值與行為見[使用手冊](docs/penna-manual.zh-TW.md)的「執行上限」「對話存檔與崩潰復原」「多個模型節點與 API key」三節。

### 用 trace 當訓練資料

每次執行的 trace 記下每次模型呼叫實際送出的請求與完整回應（文字、推理、工具呼叫）。`penna trace export <traces 目錄> -o train.jsonl` 把主 agent 的每一輪轉成一行 `{messages, tools, meta}`，格式是 OpenAI 對話格式。細節見[使用手冊](docs/penna-manual.zh-TW.md)的「把 trace 匯出成訓練資料」。

### 從 0.0.21 或更早的版本升級

0.0.22 到 0.0.33 重建了執行期。升級時請檢查下列項目：

- **Hooks**：`settings.json` 的 hooks 只接受六個事件：`before_tool`、`after_tool`、`after_edit`、`on_stop`、`on_error`、`on_permission_denied`（工具呼叫被拒絕時執行，payload 有 `tool_name`、`tool_input`、`reason`，只通知）。`after_tool` hook 可以回 `updatedOutput` 取代 MCP 工具的輸出；內建工具的輸出不會被改，只警告一次。舊名稱（例如 `PreToolUse`、`PostToolUse`、`Stop`）不會載入，啟動時會顯示錯誤。對應方式：`PreToolUse` 改成 `before_tool`；`PostToolUse` 改成 `after_tool`（每個執行過的呼叫之後都會跑，失敗的也算），只需要在改檔後執行時用 `after_edit`；`PostToolUseFailure` 改成 `on_error`；`Stop` 與 `SubagentStop` 都改成 `on_stop`，主 agent 與子 agent 結束時都會跑（payload 有 `agent_name` 與 `depth`，hook 可以據此區分）。其他舊事件沒有替代。hook 腳本從 stdin 讀到的 `hook_event_name` 也變成新名稱，所以除了設定檔，腳本也要一起改。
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

其他檢查：`python scripts/penna_lint.py` 的結果必須是 `0 new, 0 stale`；`tests/test_architecture_layers.py` 擋下沒登記的往上匯入與模組之間的匯入循環；Hypothesis 性質測試找到的失敗輸入用 `@example(...)` 釘住，不用 `@seed`；`python scripts/coupling_report.py` 重算耦合數字；`python scripts/check_doc_refs.py` 檢查文件裡的程式碼參照，`tests/test_doc_refs.py` 讓每次 pytest 都跑這個檢查。每一項的說明見[架構閱讀指南](docs/penna-architecture.zh-TW.md)的「安全網」一節。

CI 的 `gates` 工作另外檢查 `mypy --strict`（`runtime`、`context`、`model`）、分層與並行上限、確定性 eval 與 cassette 回放、SIGKILL 崩潰復原、執行上限與熔斷、全角色備援。專案支援的最低版本是 Python 3.11，部分 `asyncio` 行為在 3.11 上不同：改到 asyncio 相關程式時，落地前也用 3.11 跑一次測試（`uv sync --python 3.11 --extra test`）。

推送 `v0.0.74` 這類標籤就會發佈：[release.yml](.github/workflows/release.yml) 建置 wheel 與 sdist，用 [packaging/penna.spec](packaging/penna.spec) 以 PyInstaller 建置 Windows 與 Linux 的執行檔，確認執行檔能印出版本並建立 `.env`，再把四個檔案放上 GitHub Release。

### 文件導覽

| 想做什麼 | 讀這裡 |
|---|---|
| 決定先讀哪個檔案、照什麼順序讀 | [架構閱讀指南](docs/penna-architecture.zh-TW.md)：由上而下與由下而上兩條路線、「要改 X，先讀 Y」表、安全網；[docs/penna-architecture.html](docs/penna-architecture.html) 用逐步的圖呈現同樣的兩條路線（離線可用） |
| 第一次認識 penna 的架構 | [penna 整體架構](docs/penna-architecture-six-subsystems.html)（逐步疊加的圖，附一次真實執行；示範腳本 [docs/penna-architecture-demo.py](docs/penna-architecture-demo.py)） |
| 查某個子系統對應哪些程式碼 | [子系統對照](docs/penna-subsystems.zh-TW.md)：Engine、Tools、Skills、Plugins、Permissions、Hooks、Commands、MCP、Memory、Coordinator 各自在 penna 的哪裡 |
| 安裝、設定、每個環境變數與指令 | [使用手冊](docs/penna-manual.zh-TW.md) |
| 每個版本改了什麼 | [CHANGELOG.md](CHANGELOG.md)：每版附 commit、子系統與行為改變 |
| `penna web` 的稽核與部署後驗證 | [verify-penna/README.md](verify-penna/README.md) |
