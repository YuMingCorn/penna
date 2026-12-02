# giga（agent_harness）

仿 Claude Code 的本地 coding agent，跑在 OpenAI 相容的本機模型（Strata 上的 Qwen）之上。

- 核心是 `query()`：一個 async generator，把一次使用者請求跑成一條型別化的事件流（思考、文字、工具呼叫、權限、壓縮等過程事件）。CLI 只是這條事件流的一個消費端。
- 不使用 LangGraph（取捨見 [ADR 0001](../docs/adr/0001-async-generator-core-without-langgraph.md)）；模型層直接使用 openai SDK 串流，以取得 Qwen 的 `reasoning_content`。
- 工具名稱與權限規則語法沿用 Claude Code，既有的 `.claude/settings.json` 可以直接套用。

| 文件 | 內容 |
|---|---|
| [docs/status.md](../docs/status.md) | **目前實作的確切行為**、已做／未做、與設計的差異、已知限制 |
| [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md) | 分層、模組依賴圖、一次 `query()` 的時序、工具階段、事件契約、模組責任表 |
| [docs/design.md](../docs/design.md) | 設計與里程碑 |
| [docs/statechart.md](../docs/statechart.md) | 迴圈、權限、壓縮、任務的狀態圖 |
| [docs/README.md](../docs/README.md) | 文件索引與維護規則（改了程式要更新哪份文件） |
| [CONTEXT.md](../CONTEXT.md) | 專案詞彙 |
| [demos/](demos/) | 每個階段的實機示範步驟與預期結果 |

已完成與未完成的範圍見 [status.md §1](../docs/status.md#1-里程碑進度)。

---

## 需求

- Python 3.11 以上
- 一個 OpenAI 相容的 chat completions 端點（支援串流與 function calling），例如 Strata
- 選用：`rg`（ripgrep，Grep 較快）、Git for Windows（Windows 上 Bash 工具優先使用 Git Bash）、Playwright（Browser 工具）

## 安裝

> 狀態：`python -m agent_harness` 已在 Windows 實機使用；`pipx install` 流程尚未在實機驗證。

### 方式 A：直接從原始碼執行

```powershell
# 解壓 agent_harness.zip，得到 <dir>\agent_harness\
cd <dir>
py -m venv .venv
.venv\Scripts\python.exe -m pip install -r agent_harness\requirements.txt
.venv\Scripts\python.exe -m agent_harness --workdir D:\code\your-repo
```

Linux／macOS 把路徑換成 `.venv/bin/python` 即可。

### 方式 B：安裝成 `giga` 指令

```powershell
py -m pip install --user pipx
py -m pipx ensurepath           # 執行後重開終端機
cd <dir>\agent_harness
pipx install .                  # 更新版本：pipx install . --force
giga --init                     # 建立 %USERPROFILE%\.giga\.env
notepad $HOME\.giga\.env
```

找不到 `giga` 時，代表 Python 的 Scripts 目錄不在 `PATH`；可改用 `py -m agent_harness`。

## 設定

### 讀取順序

命令列參數 > 真實環境變數 > 從目前目錄往上找到的第一個 `.env` > `~/.giga/.env`（`GIGA_HOME` 可改目錄）> 套件目錄的 `.env` > 程式預設值。
同一個變數只取優先順序最高的來源（python-dotenv 不覆蓋既有值）。

### 環境變數

| 變數 | 預設 | 說明 |
|---|---|---|
| `OPENAI_BASE_URL` | `http://127.0.0.1:8080/v1` | 端點。只填 `host:port` 時自動補 `http://` 與 `/v1` |
| `OPENAI_API_KEY` | `local` | Strata 以 `--api-key` 啟動時填同一個值 |
| `AGENT_MODEL` | 空 | 空字串時向 `/models` 查詢第一個模型 |
| `AGENT_TEMPERATURE` | `0` | |
| `AGENT_CONTEXT_TOKENS` | `256000` | **上下文視窗的唯一事實來源**，必須等於 Strata 的 `--context`。啟動時與伺服器 `/props` 比對 |
| `AGENT_COMPACT_CLEAR_TOKENS` | `64000` | 壓縮第 1 層門檻（清舊工具輸出），上限為視窗的 50% |
| `AGENT_COMPACT_SUMMARY_TOKENS` | `100000` | 壓縮第 2 層門檻（摘要），上限為視窗的 80% |
| `AGENT_MAX_QUERY_TOKENS` | `0` | 單次請求累計 token 上限，`0` 表示不限 |
| `AGENT_INSTRUCTION_MAX_CHARS` | `12000` | 專案說明檔合計放進系統提示的字元上限 |
| `AGENT_MEMORY_INDEX_MAX_LINES` | `200` | 記憶索引放進系統提示的行數上限 |
| `AGENT_TASK_LIST` | `default` | 任務清單名稱（`.agent/tasks/<名稱>/`） |
| `AGENT_TASK_REMINDER_TURNS` | `3` | 連續幾輪沒碰任務工具就提醒，`0` 關閉 |
| `AGENT_SUBAGENT_MAX_TURNS` | `50` | 子 agent 的輪數上限 |
| `AGENT_BROWSER` | `true` | 是否提供 Browser 工具 |
| `AGENT_BROWSER_HEADLESS` | `true` | `false` 時顯示瀏覽器視窗 |
| `GIGA_BROWSER_PATH` | 空 | 指定既有的 Chromium／Chrome 執行檔 |
| `AGENT_TEAM` | `true` | 是否提供團隊工具（`SpawnTeammate`、`SendMessage`、`TeamStatus`） |
| `AGENT_TEAM_MAX_MEMBERS` | `3` | 同時在線的團隊成員上限 |
| `AGENT_WORKTREES` | `true` | `isolation=worktree` 的任務是否建立 git worktree、是否提供 `MergeTaskWorktree` |
| `AGENT_MODE` | `default` | 權限模式：`default` `acceptEdits` `plan` `bypassPermissions` `dontAsk` `auto`（`bypass` 是舊別名） |
| `AGENT_CLASSIFIER_MODEL` | 空 | `auto` 模式的對話分類器用哪個模型；留空 = 用 `AGENT_MODEL` 同一個 |
| `AGENT_CLASSIFIER_TIMEOUT` | `60` | 分類器單次判定的秒數上限，逾時就改回詢問 |
| `AGENT_CLASSIFIER_FAIL_LIMIT` | `2` | 分類器連續失敗幾次就暫停（改回逐一詢問）；`0` = 不因失敗暫停 |
| `AGENT_CLASSIFIER_RETRY_AFTER` | `60` | 暫停多久之後再給分類器一次機會（秒） |
| `AGENT_WORKDIR` | 目前目錄 | 工作目錄 |
| `AGENT_MAX_TURNS` | `100` | 單次請求的模型呼叫輪數上限 |
| `AGENT_MAX_CONCURRENT_MODEL_CALLS` | `2` | 全域同時模型呼叫上限（lead、子 agent、團隊成員共用） |
| `AGENT_SHOW_THINKING` | `true` | 是否顯示思考內容（CLI 內 `/thinking` 切換） |
| `AGENT_LANGUAGE` | `繁體中文` | 思考與回覆的語言（系統提示的 `<language>` 區塊）。留空 = 不加這個區塊，完全保持原有英文提示 |
| `GIGA_SHELL` | 自動偵測 | Bash 工具使用的 shell，例如 `pwsh` 或 Git Bash 的完整路徑 |
| `GIGA_HOME` | `~/.giga` | 使用者層設定目錄 |

範本：[.env.example](.env.example)。`.env` 含金鑰，已列入 [.gitignore](.gitignore)，打包時也會排除。

### 權限設定檔

依序讀取並合併（後者優先）：`~/.claude/settings.json`、`~/.agent/settings.json`、`<workdir>/.claude/settings.json`、`<workdir>/.agent/settings.json`、`<workdir>/.claude/settings.local.json`、`<workdir>/.agent/settings.local.json`。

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

判定順序與各工具的預設行為見 [status.md §2.4](../docs/status.md#24-權限permissionspysettingspy)。

### 六種權限模式

規則層（`deny` → 硬拒絕清單 → 工具自帶放行 → `plan` 唯讀限制 → `ask` → `allow`）永遠優先於模式；
建立團隊成員與合併 worktree（`NO_ALWAYS_KINDS`）在任何模式下都要使用者親自確認。

| 模式 | 行為 |
|---|---|
| `default` | 標準互動模式。使用者逐一批准每個操作。 |
| `acceptEdits` | 檔案編輯自動批准；其他所有變更操作需提示。 |
| `plan` | 唯讀。所有變更操作被阻擋。 |
| `bypassPermissions` | 一切允許。不檢查。僅內部/測試用。 |
| `dontAsk` | 全部允許，但仍記錄。不提示使用者。 |
| `auto` | 對話分類器（LLM）決定允許/拒絕。 |

- `bypass` 是 `bypassPermissions` 的舊別名，`--mode bypass` 與 `/mode bypass` 仍可用。
- `dontAsk` 與 `auto` 放行時仍會發出 `PermissionDecision` 事件（`source` 各為 `mode`／`classifier`），記錄與 `/usage` 才看得出「是誰放行的」。
- `auto` 只接管「本來要詢問」的呼叫：判定 `ASK`、逾時或出錯就退回詢問，連續失敗 `AGENT_CLASSIFIER_FAIL_LIMIT` 次後整個停用。分類器不是安全邊界，危險指令在它之前就被 deny 規則與硬拒絕清單擋掉。
- `/plan` 會記住之前的模式，`/build` 還原它（不會一律掉回 `default`）。

### Hooks

同樣寫在上述 settings.json，格式與 Claude Code 相容：

```json
{
  "hooks": {
    "PreToolUse":  [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python .agent/hooks/guard.py"}]}],
    "PostToolUse": [{"matcher": "Write|Edit", "hooks": [{"type": "command", "command": "python .agent/hooks/pycheck.py", "timeout": 30}]}],
    "Stop":        [{"hooks": [{"type": "command", "command": "python .agent/hooks/acceptance.py"}]}]
  }
}
```

stdin 收到事件的 JSON；exit 2 表示阻擋（stderr 為理由），stdout 可回傳 `{"decision": "block", "reason": ...}`、`{"continue": false}` 或 `hookSpecificOutput`。支援 `UserPromptSubmit`、`PreToolUse`、`PostToolUse`、`Notification`、`Stop`、`PreCompact`、`SessionStart`、`SessionEnd`。各事件的觸發點與效果見 [status.md §2.5](../docs/status.md#25-hookshookspy)，完整範例見 [demos/03_hooks.md](demos/03_hooks.md)。
程式介面可用 `ctx.hooks.add("PreToolUse", func, matcher="Bash")` 註冊 Python hook。

### 專案說明檔、Skill、記憶

| 類型 | 位置 | 進入系統提示的方式 |
|---|---|---|
| 專案說明檔 | `~/.claude/CLAUDE.md`、`~/.agent/AGENTS.md`，以及根目錄到工作目錄每一層的 `CLAUDE.md`、`.claude/CLAUDE.md`、`AGENTS.md`、`agent.md` | 全文（上限 `AGENT_INSTRUCTION_MAX_CHARS`）；衝突時 AGENTS.md / agent.md 與較深的目錄優先；支援 `@路徑` 匯入 |
| Skill | `~/.claude/skills/`、`~/.agent/skills/`、`<workdir>/.claude/skills/`、`<workdir>/.agent/skills/` 下的 `<名稱>/SKILL.md` | 只有名稱與描述；模型用 `Skill` 工具載入全文。使用者輸入 `/<名稱> [文字]`（互動模式或 `-p`）會直接把全文放進這次的使用者訊息，清除舊工具輸出時不會被清掉；內建指令同名時內建優先。frontmatter 可加 `platforms`（`windows`、`macos`、`linux`、`posix`）與 `requires-tools`（giga 工具名稱），條件不符的 Skill 不列入清單，但仍可用 `/<名稱>` 載入 |
| 記憶 | `~/.agent/memory/`（user）、`<workdir>/.agent/memory/`（project），索引 `MEMORY.md` | 索引（上限 `AGENT_MEMORY_INDEX_MAX_LINES` 行）；內文用 `Memory` 工具讀寫 |

細節見 [status.md §2.6](../docs/status.md#26-專案說明檔skill記憶contextpytoolsprojectpy)，示範見 [demos/04_instructions_skills_memory.md](demos/04_instructions_skills_memory.md)。

### 任務與子 agent

模型用 `TaskCreate` / `TaskUpdate` / `TaskList` / `TaskGet` 管理存在 `.agent/tasks/<清單>/` 的任務（有依賴關係與認領鎖，不經權限詢問），用 `Agent` 派出獨立上下文的子 agent 並只拿回最後報告。見 [status.md §2.7–2.8](../docs/status.md#27-任務系統taskspytoolstaskspy)、[demos/05_tasks_subagents.md](demos/05_tasks_subagents.md)。

### 瀏覽器（選用）

```bash
pip install playwright && python -m playwright install chromium     # 或 pip install ".[browser]"
```

`Browser` 工具可開網頁、讀渲染後的文字與可點元素、輸入、點擊、截圖。讀取與截圖不用確認；開網頁、點擊、輸入依網域詢問，可用 `Browser(domain:example.com)` 規則放行。見 [status.md §2.9](../docs/status.md#29-瀏覽器toolsbrowserpy)、[demos/06_browser.md](demos/06_browser.md)。

### 團隊成員

lead 用 `SpawnTeammate` 建立有固定名字的長駐成員（每個都要你確認，不提供一律允許，同時最多 `AGENT_TEAM_MAX_MEMBERS` 個）。成員和 lead 並行工作，用 `SendMessage` 互相寄信；信在收件者下一輪開始時自動注入上下文，lead 閒置時收到信會自動醒來處理。成員閒置時會從任務清單認領可做的任務。協定訊息：`shutdown_request` / `shutdown_response`（請成員關機）、`plan_approval_request` / `plan_approval_response`（以 `require_plan_approval` 建立的成員要先送計畫、核准後才能改檔）。見 [status.md §2.10](../docs/status.md#210-團隊信箱teampy)、[demos/07_team.md](demos/07_team.md)。

### 任務 worktree

`TaskCreate(isolation="worktree")` 的任務在認領時會建立 git worktree（`.agent/worktrees/task-<id>`，分支 `agent/task-<id>`），自動認領的成員就在那裡工作，彼此不會改到同一份檔案。標成完成前必須在 worktree 裡 commit。lead 用 `MergeTaskWorktree` 合併回主目錄，每次都要你確認；有衝突時自動 `git merge --abort`、主目錄不變，任務改成 needs_attention 交給你處理。工作目錄不是 git repo 時直接失敗，不會退回主目錄工作。見 [status.md §2.11](../docs/status.md#211-任務-worktreeworktreepytoolsworktreepy)、[demos/08_worktree.md](demos/08_worktree.md)。

## 使用

```bash
giga                                   # 互動模式，在目前目錄工作
giga -p "說明這個專案" --mode plan     # 單次執行；需要詢問的呼叫一律拒絕
giga --continue                        # 接續此目錄最近一段對話
giga --resume 20261201-031500-a1b2c3   # 接續指定對話
giga --workdir D:\code\repo
giga -p "跑測試" --output-format json  # 結束時在 stdout 印一個 JSON 結果物件（stream-json＝每個事件一行）
giga config list                       # 不連線模型，列出、讀取或寫入設定（同 /config）
giga config set max_turns 50 --scope user
giga skills                            # 列出 Skill 與可用狀態；giga skills <名稱> 看內容
```

| 旗標 | 說明 |
|---|---|
| `--init` | 建立 `~/.giga/.env` 後結束 |
| `-p, --print` | 單次執行；結束碼 0 表示正常結束 |
| `--output-format` | `-p` 的輸出：`text`（預設）、`json`、`stream-json`；非 text 時其他訊息改印到 stderr |
| `--mode` | 覆寫權限模式 |
| `--base-url` `--model` `--api-key` | 覆寫對應的環境變數 |
| `--continue` / `--resume ID` | 接續對話 |
| `--no-thinking` | 不顯示思考 |

互動模式的指令（`/help` 隨時可看；實作在 `commands.py`，新增指令時同步 `COMMANDS` 清單即可）：

| 指令 | 說明 |
|---|---|
| `/help` | 顯示說明 |
| `/exit` | 離開（也可 Ctrl-D） |
| `/plan [需求]` | 切到 `plan` 模式（唯讀）並請模型提出計畫；不傳需求就用目前對話脈絡 |
| `/build [指示]` | 離開 `plan` 模式，請模型照剛才的計畫實作 |
| `/tasks` | 列出任務清單 |
| `/usage` | token 用量與上下文使用率（別名 `/tokens`、`/cost`）；有子 agent／成員時依 agent 拆分 |
| `/status` | 模型、服務位址、權限模式、上下文、語言、任務、團隊等狀態 |
| `/context` | 列出已載入的專案說明檔、Skill、記憶 |
| `/skills [名稱]` | 列出 Skill 的來源、可用狀態（`platforms`／`requires-tools` 不符時標出原因）與使用次數；給名稱則顯示路徑、條件與內容預覽 |
| `/config [list\|get\|set\|reset] …` | 檢視或調整設定並寫入 user／project／local 設定檔（別名 `/settings`） |
| `/session` | 顯示目前對話存檔路徑 |
| `/sessions` | 列出這個工作目錄的對話存檔 |
| `/new` | 展開新對話（舊存檔保留），並重置 token 帳本 |
| `/resume <id>` | 接續指定的對話存檔 |
| `/clear` | 清空目前對話的上下文 |
| `/compact [指示]` | 立即摘要壓縮；`[指示]` 會當成摘要的額外要求（例：`/compact 保留所有檔案路徑`） |
| `/mode [模式]` | 切換權限模式；不給參數就列出六種模式與說明 |
| `/permissions` | 列出權限模式與 allow / ask / deny 規則（別名 `/perm`、`/rules`） |
| `/allow <規則>` | 本次對話一律允許，例：`/allow Bash(git *)` |
| `/deny <規則>` | 本次對話一律拒絕，例：`/deny Edit(src/**)` |
| `/tools` | 列出已註冊的工具與它的 kind／唯讀標記 |
| `/model [名稱]` | 顯示或切換模型 |
| `/thinking` | 切換思考顯示 |
| `/language [語言]` | 顯示或切換思考／回覆語言（`/language` 空值關閉，下一輪起生效） |
| `/hooks` | 列出已載入的 hooks 與來源 |
| `/team` | 列出團隊成員與狀態 |
| `/worktrees` | 列出任務的 worktree |
| Ctrl-C | 只中斷目前這次請求 |

**邊做邊調整方向（中途指示）**：模型還在跑的時候直接打字，那些字會在下一輪開始時注入成一句使用者訊息（`<user-steering>` 區塊），模型立刻看得到，不用等整段請求跑完。畫面會顯示「· 已注入你的中途指示：…」讓你確認字沒有被吃掉。跑到一半打的斜線指令不會注入模型，而是先排著，這次請求結束（或被 Ctrl-C 中斷）後依序執行。見 [status.md §2.16](../docs/status.md#216-中途指示steeringloopyclipy)、[demos/10_steering.md](demos/10_steering.md)。

**Glob／Grep 的搜尋範圍**：不進入 `.git`、`.venv`、`node_modules`、快取資料夾，以及 `.gitignore` 裡不含萬用字元的單層資料夾名稱（`path` 或樣式開頭直接指進去時例外）。Grep 另外略過隱藏檔與二進位檔，並支援 `output_mode`（`content`、`files_with_matches`、`count`）、`context`（前後文行數）與 `head_limit`。

`/plan` 與 `/build` 是一組：`/plan` 把權限切到 `plan`（寫入類工具被擋）並送出一個要求計畫的提示，看完計畫後用 `/build` 切回 `default` 並開始實作。
`/usage` 的上下文算法與壓縮門檻相同（伺服器回報的 `prompt_tokens` 與純估計取大），所以數字和實際觸發壓縮的判斷一致。

權限詢問的回答：`y` 允許一次；成員發出的詢問前面標有 `[名字]`；`a` 一律允許（會顯示將新增的規則與存放位置，刪除類指令不提供）；`n` 拒絕，`n <理由>` 會把理由交給模型。

## 程式介面

```python
import asyncio
from agent_harness import AgentContext, PermissionResult, query
from agent_harness.model import OpenAIModel
from agent_harness.session import Session

async def main():
    ctx = AgentContext(workdir=".", model=OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local"))

    async def can_use_tool(req):              # req: events.PermissionRequest
        return PermissionResult(allow=True)   # 或 PermissionResult(False, "理由")、remember=True

    async for event in query("修好測試", ctx=ctx, session=Session.create(ctx.workdir),
                             can_use_tool=can_use_tool):
        print(event.type, event.to_dict())

asyncio.run(main())
```

`AgentContext` 的主要欄位：`workdir`、`model`（實作 `ModelClient` 協定即可）、`tools`、`permissions`、`jobs`、`agent_name`、`max_turns`、`system_prompt_extra`、`compaction`（`CompactionConfig`）、`hooks`（`HookManager`）、`project`（`ProjectContext`，用 `ctx.use_project(ProjectContext.load(workdir))` 掛上）、`tasks`（`ctx.use_tasks(TaskStore.for_workdir(workdir))`）、`hook_context`。子 agent 用 `ctx.enable_subagents()` 開啟，瀏覽器用 `ctx.use_browser()`，團隊用 `ctx.use_team(Team(ctx, session, can_use_tool))`（`from agent_harness.team import Team`），worktree 用 `ctx.use_worktrees(WorktreeManager(workdir))`（在 `use_tasks` 之後）；結束時 `await ctx.aclose()`。

## 架構

```
cli.py / render.py / banner.py      顯示層：只消費 Event
            │
         loop.py                    編排：模型 ↔ 權限 ↔ 工具 ↔ 壓縮 ↔ 存檔
   ┌────────┼──────────┬──────────┐
model.py  tools/   permissions.py  compact.py  hooks.py  subagent.py  team.py
   │        │          │
thinking.py base.py  settings.py
            │
        events.py  session.py  config.py  prompt.py
```

依賴方向單向向下；`events.py` 是所有層共用的資料契約。

| 檔案 | 責任 |
|---|---|
| `loop.py` | `query()`、`AgentContext`、`compact_now()`；每輪流程與結束條件 |
| `events.py` | 全部事件型別 |
| `model.py` | `ModelClient` 協定、`OpenAIModel`（串流、`reasoning_content`、`usage`、`/props` 探測、全域並發上限） |
| `thinking.py` | 跨 chunk 切分 `<think>…</think>` |
| `prompt.py` | 系統提示、`<env>`、依 shell 的語法提醒 |
| `permissions.py` | 規則解析與比對、模式、硬拒絕清單、唯讀白名單、一律允許的規則建議 |
| `settings.py` | settings.json 合併、`settings.local.json` 原子寫入 |
| `compact.py` | token 估計、三層壓縮、超長錯誤辨識 |
| `context.py` | 專案說明檔（含 `@import` 與長度上限）、Skill 探索、記憶索引；組成系統提示的專案段落 |
| `tasks.py` | 任務儲存、檔案鎖、依賴圖與認領 |
| `subagent.py` | `Agent` 工具：派生子 agent、轉送事件、回傳報告 |
| `worktree.py` | 任務 worktree 的建立、檢查、合併、刪除（git 指令） |
| `team.py` | 團隊成員、信箱、協定訊息、閒置自動認領；`SpawnTeammate` / `SendMessage` / `TeamStatus` 工具 |
| `hooks.py` | Hook 註冊（settings.json shell 指令與 Python 函式）、執行、Claude Code 相容的結果解析 |
| `session.py` | JSONL 對話存檔、接續、中斷修復 |
| `config.py` | `.env` 與環境變數 |
| `tools/` | `base.py` 介面、`bash.py`（含背景工作）、`files.py`、`web.py`、`project.py`（Skill、Memory）、`tasks.py`（任務工具與提醒 hook）、`browser.py`（Playwright）、`worktree.py`（MergeTaskWorktree）、`shell.py`（跨平台 shell） |

## 開發

```bash
# 在 agent_harness 的上一層目錄
python -m pip install -r agent_harness/requirements.txt
python -m pytest agent_harness/tests -q  # 全部使用假模型與假 SSE 伺服器，不需真的模型
```

- 測試用的腳本化假模型在 `tests/fake.py`：`FakeModel(call("Read", {...}), text("..."))`，每次 `stream()` 吐出下一組事件，並記下收到的請求。
- 新功能的完成標準：假模型測試全過，並在 `demos/` 加一份可在 Strata 上實機執行的示範（步驟與預期結果）。
- 打包：在上一層目錄重建 `agent_harness.zip`，排除 `.env`、`.agent/`、`__pycache__/`。

## 疑難排解

| 現象 | 原因與處理 |
|---|---|
| 啟動時 404 | `OPENAI_BASE_URL` 少了 `/v1`，或模型名稱不存在 |
| 啟動畫面警告上下文不一致 | `AGENT_CONTEXT_TOKENS` 與 Strata `--context` 不同，改 `.env` |
| PowerShell 中 `&&` 報錯 | Windows PowerShell 5.1 不支援；安裝 Git for Windows 或 PowerShell 7，或設定 `GIGA_SHELL` |
| 中文亂碼 | 使用 Windows Terminal；giga 會把主控台與 PowerShell 輸出切到 UTF-8 |
| 想撤銷一律允許的規則 | 編輯 `<workdir>/.agent/settings.local.json` 的 `permissions.allow` |
