# giga — 本地 coding agent（`agent_harness`）

一個仿 Claude Code 的本地 coding agent：跑在 **OpenAI 相容的本機模型**（例如 Strata 上的 Qwen）之上，
提供 Agent 迴圈、21 個工具、權限治理、上下文壓縮、hooks、記憶、任務系統、子 agent、團隊信箱與 git worktree。

- 套件／CLI 名稱：**giga**（`giga` 或 `python -m agent_harness`）
- 版本：`0.8.0`（`agent_harness/__init__.py`）
- Python 3.11 以上；執行期依賴只有 `openai`、`httpx`、`rich`、`python-dotenv`
- 不使用 LangGraph：核心是一個手寫的 async generator（取捨見 [ADR 0001](docs/adr/0001-async-generator-core-without-langgraph.md)）

```
使用者 ──▶ cli.py ──▶ loop.query() ──▶ 模型串流 ──▶ 事件流（ThinkingDelta / TextDelta / ToolCall / …）
                          │                              │
                          └── 權限 ─ 工具 ─ 壓縮 ─ hooks ─ 存檔 ──▶ render.py 顯示
```

---

## 1. 這個 repo 的組成

```
agent_harness/            套件本體（也是 giga 的安裝根）
├── loop.py               核心：query() async generator、AgentContext
├── events.py             28 個事件類別＝所有層共用的資料契約
├── cli.py commands.py    顯示層：參數、互動迴圈、斜線指令
├── render.py banner.py   Event → Rich 輸出、啟動畫面
├── model.py thinking.py  OpenAI 相容串流、`reasoning_content`、`<think>` 切分
├── permissions.py        規則／模式／硬拒絕清單／唯讀白名單
├── compact.py usage.py   上下文壓縮、token 帳本
├── context.py prompt.py  專案說明檔／Skill／記憶 → 系統提示
├── hooks.py settings.py  Hook 機制（Claude Code 相容）、settings.json 合併
├── tasks.py subagent.py  任務與依賴圖、子 agent
├── team.py worktree.py   團隊成員與信箱、git worktree 隔離
├── session.py config.py  JSONL 對話存檔、.env 分層載入
├── tools/                21 個工具與跨平台 shell
├── tests/                144 個測試，全部用腳本化假模型，不需真的模型
├── demos/                8 個階段的實機示範步驟與預期結果
└── README.md             套件的完整使用手冊（安裝／設定／指令／程式介面）

docs/                     架構圖、狀態圖、設計、實作狀態、ADR
CONTEXT.md                專案詞彙（同名概念的唯一定義）
```

---

## 2. 功能總覽

| 能力 | 目前行為 | 主要程式 |
|---|---|---|
| Agent 迴圈 | `query()` 把一次請求跑成一條型別化事件流；結束條件 `end_turn`／`max_turns`／`token_budget`／`blocked`／`hook_stop`／`error`／`interrupted` | `loop.py` `events.py` |
| 思考顯示 | 分離輸出模型的 `reasoning_content` 或 `<think>…</think>`；`/thinking` 切換，思考只存檔不送回模型 | `thinking.py` `model.py` |
| 工具 | 21 個：檔案、Bash（含背景工作）、Web、瀏覽器、Skill、記憶、任務、子 agent、團隊、worktree | `tools/` |
| 權限治理 | 規則（`Bash(git commit:*)`、`Edit(src/**)`、`WebFetch(domain:x.com)`）＋四種模式＋硬拒絕清單＋唯讀白名單；`a` 一律允許會寫進 `.agent/settings.local.json` | `permissions.py` `settings.py` |
| 上下文壓縮 | 三層：清舊工具輸出（≥64k）→ 摘要對話（≥100k）→ 伺服器回報超長時強制壓縮重試；門檻以視窗 50%／80% 為上限 | `compact.py` `loop.py` |
| token 帳本 | lead、子 agent、團隊成員共用一本帳；`/usage`、`/status`、每輪與結束的用量顯示 | `usage.py` `commands.py` |
| 專案上下文 | 自動載入 `AGENTS.md`／`agent.md`／`CLAUDE.md`（含 `@import`）、`SKILL.md`、`MEMORY.md` 記憶索引 | `context.py` `tools/project.py` |
| Hooks | 10 種事件，settings.json 的 shell 指令或 Python 函式；exit 2 / `{"decision":"block"}` 可擋下工具、擋下輸入、要求模型繼續 | `hooks.py` |
| 任務系統 | 存在磁碟的任務（狀態、負責人、`blockedBy` 依賴圖、檔案鎖認領），取代 TodoWrite；連續 3 輪沒碰會自動提醒 | `tasks.py` `tools/tasks.py` |
| 子 agent | `Agent` 工具派出獨立上下文的一次性 agent，事件即時轉送、只拿回最終報告 | `subagent.py` |
| 團隊 | `SpawnTeammate` 建立長駐成員（每次都要確認）、信箱自動注入、關機／計畫核准協定、閒置自動認領任務 | `team.py` |
| worktree | `isolation=worktree` 的任務在認領時建立 `.agent/worktrees/task-<id>`，`MergeTaskWorktree` 合併（每次確認、衝突自動 abort） | `worktree.py` `tools/worktree.py` |
| 對話存檔 | `.agent/sessions/<id>.jsonl`；`--continue`／`--resume`／`/new`／`/sessions`；中斷時 `repair()` 補齊缺結果的 tool call | `session.py` |
| Windows 支援 | shell 自動偵測（Git Bash → pwsh → PowerShell → cmd）、跨磁碟機路徑規則、UTF-8 主控台、無法顯示的字元降級成 ASCII | `tools/shell.py` `render.py` `banner.py` |

---

## 3. 快速開始

```bash
# 1) 裝依賴（或 pip install -e agent_harness）
python -m pip install -r agent_harness/requirements.txt

# 2) 建立設定檔（~/.giga/.env；Windows 是 %USERPROFILE%\.giga\.env）
python -m agent_harness --init

# 3) 填好 OPENAI_BASE_URL（例：http://127.0.0.1:8080/v1），然後在 repo 裡啟動
python -m agent_harness --workdir D:\code\your-repo
```

啟動後直接打字即可；`/help` 看指令，Ctrl-C 中斷這次請求，Ctrl-D 離開。
完整的安裝方式（含 `pipx install .` 裝成 `giga` 指令）、環境變數表、權限與 hooks 設定語法見
[agent_harness/README.md](agent_harness/README.md)；要打包成 wheel 分發給別人見本檔 [7. 打包與分發](#7-打包與分發)。

> 模型端需要支援**串流**與 **function calling** 的 OpenAI 相容 `/chat/completions`。
> 上下文視窗的唯一事實來源是 `.env` 的 `AGENT_CONTEXT_TOKENS`，必須等於伺服器的 `--context`；
> 啟動時 giga 會向 `/props` 比對，不一致會警告。

---

## 4. 常用指令

互動模式共 25 個斜線指令（`/help` 隨時可看；實作在 `agent_harness/commands.py`，新增指令只要列進 `COMMANDS`，`/help` 與測試會自動同步）：

| 分組 | 指令 |
|---|---|
| 一般 | `/help` `/exit` |
| 計畫／實作 | `/plan [需求]`（切 plan 模式並要計畫）`/build [指示]`（還原原本的模式並開始實作）`/tasks` |
| 狀態 | `/usage`（別名 `/tokens`、`/cost`）`/status` `/context`（逐區塊估 token）`/session` |
| 對話 | `/sessions` `/new` `/resume <id>` `/clear` `/compact [指示]` |
| 權限 | `/mode [模式]`（不給參數＝列出六種模式）`/permissions`（`/perm`、`/rules`）`/allow <規則>` `/deny <規則>` `/tools` |
| 設定 | `/model [名稱]` `/thinking` `/language [語言]` `/hooks` `/team` `/worktrees` |

旗標：`--init`、`-p/--print`、`--workdir`、`--mode`、`--base-url`、`--model`、`--api-key`、`--continue`、`--resume ID`、`--no-thinking`、`--version`。
`-p` 單次模式沒有互動詢問，所有需要確認的呼叫一律拒絕；結束碼 `end_turn` 為 0、其他為 1。

六種權限模式（`--mode`／`/mode`；規則層永遠優先於模式）：

| 模式 | 行為 |
|---|---|
| `default` | 標準互動模式。使用者逐一批准每個操作。 |
| `acceptEdits` | 檔案編輯自動批准；其他所有變更操作需提示。 |
| `plan` | 唯讀。所有變更操作被阻擋。 |
| `bypassPermissions` | 一切允許。不檢查。僅內部/測試用。 |
| `dontAsk` | 全部允許，但仍記錄。不提示使用者。 |
| `auto` | 對話分類器（LLM）決定允許/拒絕。 |

---

## 5. 文件地圖

| 文件 | 什麼時候讀 |
|---|---|
| [agent_harness/README.md](agent_harness/README.md) | **使用手冊**：安裝、環境變數、權限規則與 hooks 語法、全部指令、程式介面 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | **程式碼地圖**：分層、模組依賴圖、一次 `query()` 的時序、工具階段、擴充機制、事件契約、磁碟狀態、模組責任表（Mermaid） |
| [docs/status.md](docs/status.md) | **目前實作的確切行為**、里程碑進度、與設計的差異、已知限制（與程式碼不一致時以這份＋程式碼為準） |
| [docs/statechart.md](docs/statechart.md) | 迴圈、權限、壓縮、團隊成員、任務的狀態圖 |
| [docs/design.md](docs/design.md) | 設計意圖與里程碑（歷史決策，現況以 status.md 為準） |
| [docs/adr/](docs/adr/) | 架構取捨記錄 |
| [CONTEXT.md](CONTEXT.md) | 詞彙表：每個概念（Agent 迴圈、壓縮、工作區、子 agent vs 團隊成員…）的唯一定義 |
| [agent_harness/demos/](agent_harness/demos/) | 每個階段的實機示範步驟與預期結果 |
| [docs/README.md](docs/README.md) | 文件索引與維護規則（改了程式要更新哪份文件） |

---

## 6. 開發

```bash
python -m pytest agent_harness/tests -q
```

- 測試全部用 `agent_harness/tests/fake.py` 的腳本化假模型（`FakeModel(call("Read", {...}), text("..."))`）
  與假 SSE 伺服器，**不需要真的模型**；瀏覽器測試在沒有 Chromium 時自動略過。
- 一項功能的完成標準：假模型測試全過，**且**在主力模型上實際跑過一次 `demos/` 裡的示範情境。
- 加斜線指令：在 `commands.py` 的 `COMMANDS` 與 `HANDLERS` 各加一筆，`test_commands.py` 會檢查兩者一致。
- 依賴有兩處要同步：`agent_harness/pyproject.toml` 與 `agent_harness/requirements.txt`。
- 執行期狀態（`.agent/`、`.env`）已在 `.gitignore`；`.agent/skills/` 反向納入版控。

## 7. 打包與分發

一個 wheel 同時提供 **CLI**（`giga` 指令）與 **harness 程式庫**（`from agent_harness import query, AgentContext, Event`），
不需要拆成兩個套件。依賴全是純 Python 套件，所以產物是單一跨平台的 `py3-none-any` wheel，不需 per-OS 編譯。

### 7.1 建置

```bash
# 必須在 agent_harness/ 裡跑（它是安裝根，見 agent_harness/pyproject.toml 的 package-dir 對應）
cd agent_harness
uv build --out-dir ../dist          # 或：python -m build --outdir ../dist
```

產出 `dist/giga-<版本>-py3-none-any.whl`（約 120 KB）與 `giga-<版本>.tar.gz`（約 146 KB）。
版本號來自 `agent_harness/__init__.py` 的 `__version__`（`dynamic = ["version"]`），不用手改 pyproject。
建置會在 `agent_harness/` 留下 `build/` 與 `giga.egg-info/`，兩者已在 `.gitignore`。

> 目前 `uv build` 從 repo 根跑會失敗（根 `pyproject.toml` 是開發用空殼，沒有 workspace 宣告）。
> 這與 `requires-python` 根層 3.14 / 套件層 3.11 不一致是同一組待辦，見 7.6。

### 7.2 檢查產物內容

```bash
python - <<'PY'
import zipfile, tarfile
z = zipfile.ZipFile('dist/giga-0.8.0-py3-none-any.whl')
print([n for n in z.namelist() if not n.endswith('.py')])
# 期望：agent_harness/.env.example + dist-info/*（.env.example 是唯一的 package data）
print(z.read('giga-0.8.0.dist-info/entry_points.txt').decode())   # giga = agent_harness.cli:main
print([n for n in tarfile.open('dist/giga-0.8.0.tar.gz').getnames() if '.env' in n])
# 期望：只有 .env.example，不含本機 .env（金鑰）
PY
```

`agent_harness/.env.example` 是 `giga --init` 唯一依賴的資源檔（`config.py` 用 `Path(__file__)` 讀它），
漏進 wheel 的話 `--init` 會壞掉——這是打包最容易踩的一點。

### 7.3 安裝（三種，依隔離需求選）

```bash
uv tool install dist/giga-0.8.0-py3-none-any.whl    # 推薦：獨立 venv + 自動進 PATH
pipx install dist/giga-0.8.0-py3-none-any.whl       # 同上，不需要 uv
pip install dist/giga-0.8.0-py3-none-any.whl        # 與專案共用環境（會一起解析依賴）
```

開發時要邊改邊用，裝 editable：

```bash
pip install -e agent_harness            # 或 uv sync 後 uv run giga
```

選用功能要另外裝依賴（不在核心依賴裡）：

```bash
pip install "giga[browser]" && playwright install chromium   # Browser 工具
pip install "giga[test]"                                     # 跑測試
```

裝完後初始化設定並啟動：

```bash
giga --init                 # 建立 ~/.giga/.env（Windows：%USERPROFILE%\.giga\.env）
$EDITOR ~/.giga/.env        # 填 OPENAI_BASE_URL
giga --version && giga
```

### 7.4 裝完後的 smoke 驗證

在**乾淨 venv**（不是開發環境）驗證，才能抓到漏帶的資源檔與依賴：

```bash
uv venv smoke --python 3.12
uv pip install --python smoke/Scripts/python.exe dist/giga-0.8.0-py3-none-any.whl   # Linux 是 smoke/bin/python
GIGA_HOME=$PWD/gh smoke/Scripts/giga.exe --version    # 期望：giga 0.8.0
GIGA_HOME=$PWD/gh smoke/Scripts/giga.exe --help
GIGA_HOME=$PWD/gh smoke/Scripts/giga.exe --init       # 期望：建立 gh/.env；重跑一次不覆寫
```

`GIGA_HOME` 把設定檔導向暫存目錄，避免動到真的 `~/.giga/.env`。
上面這序列已在 Windows + Python 3.12 實測通過（含 `--init` 能讀出套件內的 `.env.example`）。

### 7.5 執行期的外部依賴（裝不到 wheel 裡）

| 依賴 | 缺了會怎樣 | 偵測點 |
|---|---|---|
| OpenAI 相容模型服務 | 無法跑 | 啟動時比對 `/models`、`/props` |
| shell（Git Bash → pwsh → PowerShell → cmd） | Bash 工具不可用 | `tools/shell.py::detect_shell`，可用 `GIGA_SHELL` 指定 |
| `git` | worktree 隔離停用並報明確錯誤 | `worktree.py` |
| Playwright + Chromium | Browser 工具出安裝提示，其他功能正常 | `tools/browser.py::INSTALL_HINT` |

### 7.6 已知缺口與待辦

| 缺口 | 影響 | 對應任務 |
|---|---|---|
| 根 `pyproject.toml` 是空殼（`requires-python>=3.14` vs 套件 `>=3.11`，無 `[tool.uv.workspace]`） | repo 根 `uv venv --python 3.12` 會報 incompatible；`uv build` 不能從根跑 | #26 |
| 依賴清單兩處（`pyproject.toml` 與 `requirements.txt`）無一致性檢查 | 改依賴只改一處 → wheel 少依賴 | #26 #27 |
| 缺 PyPI metadata（license／authors／classifiers／urls） | 無法公開發布 | #26 |
| 無 CI 與多版本驗證（`>=3.11` 只有 3.12 實測過） | 版本相容性靠運氣 | #28 |
| `tests/test_packaging_windows.py` 名稱誤會：測的是 shell 偵測與設定檔，**不測打包產物** | 打包壞掉不會被測試抓到 | #27 |

### 7.7 單檔執行檔（`giga.exe`）的取捨

目前**不建議**做 PyInstaller／Nuitka，除非目標機器沒有 Python：

- 可行條件：無 C 擴充依賴、無 `importlib.resources`；但 `config.py` 有兩處 `Path(__file__)`，
  需要 `--add-data ".env.example;agent_harness"`，或先把這兩處改成 `importlib.resources` 較穩。
- 成本：體積 15–25 MB、啟動多 0.5–2 秒（openai + pydantic 匯入）、pydantic/openai 的動態 import 要除錯 hidden-import。
- 分發障礙：Windows SmartScreen／防毒會擋未簽章 exe；`InputRouter` 的 daemon 執行緒與 `sys.stdin.isatty()`
  在 frozen 環境下要重測（`-p`、管線輸入、Ctrl-C）。
- 較輕的替代：`python -m zipapp` 產出單一 `giga.pyz`，仍需 Python 但零依賴解析問題。

## 8. 安全說明

- 路徑不會被硬性禁止存取工作目錄以外，「內／外」由權限層改為詢問；真正的邊界是權限模式與使用者確認。
- settings.json 裡的 hook 等於可執行任意指令；專案層的 hooks 來自 repo 本身，啟動畫面會顯示載入數量，`/hooks` 可列來源。
- `.env` 可能含金鑰：已列入 `.gitignore`，打包時排除。曾經外流的金鑰應輪換。
