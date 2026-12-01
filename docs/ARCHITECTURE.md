# giga（agent_harness）程式碼架構圖

> 2026-12-01，對應 `__version__ = 0.8.0`。
> 圖由實際 `import` 關係與 `loop.py` 的執行順序產生；文字說明與 `docs/status.md`、`docs/statechart.md` 一致。
> 所有圖用 Mermaid，GitHub / VS Code 預覽可直接顯示。

讀圖順序：**§1 分層** → **§2 依賴圖** → **§3 一次請求的時序** → **§4 工具階段** → **§5 擴充機制** → **§6 事件契約** → **§7 磁碟狀態** → **§8 模組責任表**。

---

## 1. 分層總覽

只有四個真正的「層」：顯示層只消費事件、編排層是唯一的状态機、能力層被編排層呼叫、契約層被所有人共用。

```mermaid
flowchart TD
    subgraph L0["顯示層（只消費 Event，不含業務邏輯）"]
        CLI["cli.py<br/>參數、互動迴圈、權限詢問、斜線指令"]
        RENDER["render.py<br/>Event → 終端機輸出"]
        BANNER["banner.py<br/>啟動畫面"]
    end

    subgraph L1["編排層"]
        LOOP["loop.py<br/>query() async generator、AgentContext、compact_now()"]
    end

    subgraph L2["能力層（被 loop 呼叫，彼此不互相呼叫）"]
        MODEL["model.py + thinking.py"]
        TOOLS["tools/*"]
        PERM["permissions.py + settings.py"]
        COMPACT["compact.py"]
        HOOKS["hooks.py"]
        CTX["context.py"]
        TASKS["tasks.py"]
        SUB["subagent.py"]
        TEAM["team.py"]
        WT["worktree.py"]
    end

    subgraph L3["契約與基礎（無內部依賴）"]
        EVENTS["events.py<br/>28 個事件類別（含基底 Event）"]
        SESSION["session.py"]
        CONFIG["config.py"]
        PROMPT["prompt.py"]
        SHELL["tools/shell.py"]
    end

    CLI --> LOOP
    CLI --> RENDER
    CLI --> BANNER
    CLI -->|"啟動時建立並掛上"| L2

    LOOP --> MODEL
    LOOP --> TOOLS
    LOOP --> PERM
    LOOP --> COMPACT
    LOOP --> HOOKS
    LOOP --> CTX
    LOOP --> TASKS
    LOOP -.->|"工具執行期才匯入"| SUB
    LOOP -.->|"工具執行期才匯入"| TEAM

    SUB --> LOOP
    TEAM --> LOOP
    TOOLS --> TASKS
    TOOLS --> WT

    L1 --> EVENTS
    L2 --> EVENTS
    L0 --> EVENTS
    LOOP --> SESSION
    CLI --> CONFIG

    style L1 fill:#1f2b3d,stroke:#7aa2f7,color:#fff
    style EVENTS fill:#2d3a2d,stroke:#9ece6a,color:#fff
```

**依賴方向單向向下**；唯一的向上邊是 `subagent.py` / `team.py` / `tools/tasks.py` 在函式內部 `from .loop import query`（見 §5），這是刻意迴避模組層循環匯入。

---

## 2. 模組依賴圖（實測 import）

實線 = 模組頂端 import；虛線 = 函式內部延遲 import（迴避循環）。

```mermaid
flowchart LR
    classDef tbase fill:#2d3a2d,stroke:#9ece6a,color:#fff
    classDef core fill:#1f2b3d,stroke:#7aa2f7,color:#fff
    classDef disp fill:#3d2d2d,stroke:#f7768e,color:#fff
    classDef ext fill:#3d3620,stroke:#e0af68,color:#fff

    cli["cli.py"]:::disp
    render["render.py"]:::disp
    banner["banner.py"]:::disp

    loop["loop.py"]:::core
    events["events.py"]:::tbase
    session["session.py"]:::tbase
    config["config.py"]:::tbase
    prompt["prompt.py"]:::tbase
    thinking["thinking.py"]:::tbase
    settings["settings.py"]:::tbase
    tasks["tasks.py"]:::tbase
    worktree["worktree.py"]:::tbase
    context["context.py"]:::tbase
    compact["compact.py"]:::tbase

    model["model.py"]:::core
    perms["permissions.py"]
    hooks["hooks.py"]
    sub["subagent.py"]:::ext
    team["team.py"]:::ext

    tbase["tools/base.py"]:::tbase
    shell["tools/shell.py"]:::tbase
    bash["tools/bash.py"]
    files["tools/files.py"]
    web["tools/web.py"]
    browser["tools/browser.py"]
    proj["tools/project.py"]
    ttasks["tools/tasks.py"]:::ext
    twt["tools/worktree.py"]:::ext

    cli --> loop & render & banner
    cli --> config & model & perms & session & settings & compact & context & tasks & worktree & team
    cli --> browser & shell

    loop --> events & session & prompt & compact & hooks & model & perms & context & tasks
    loop --> tbase
    loop -.-> sub & team & ttasks & twt & browser & proj

    sub -.-> loop
    team -.-> loop & twt & tasks
    team --> tbase
    ttasks -.-> loop & worktree
    ttasks --> tasks & tbase
    twt --> tasks & worktree

    model --> events & thinking
    session --> events
    perms -.-> settings
    perms --> web & tbase
    hooks --> shell
    prompt --> shell
    bash --> tbase & shell
    files --> tbase
    web --> tbase
    browser --> tbase
    proj --> tbase
    ttasks --> tbase
    twt --> tbase
```

要點：

- `events.py` 是**所有層共用的資料契約**，本身零依賴 → 換顯示端（CLI、Web、測試）不用動核心。
- `permissions.py` 只依賴 `tools/base.py`（讀 Tool 的中繼資料）與 `tools/web.py`（`url_host`），不依賴 `loop.py`。
- `compact.py`、`context.py`、`tasks.py`、`worktree.py`、`settings.py`、`config.py` 都是**純資料/純檔案模組**，可單獨測試。

---

## 3. 一次 `query()` 的時序

`query()` 是 async generator：每產生一個 Event 就 `yield`，同時 `session.record()` 存檔、標上 `agent` 欄位。

```mermaid
sequenceDiagram
    autonumber
    participant U as 使用者 / CLI
    participant Q as loop.query()
    participant H as hooks.HookManager
    participant S as Session JSONL
    participant M as model.stream()
    participant P as PermissionEngine
    participant T as tools/*.run()

    Note over Q: session.repair() 修復被中斷的對話
    Q->>H: UserPromptSubmit(prompt)
    H-->>Q: block / additional_context
    Q->>S: append(user：背景工作通知 + 信件 + prompt + hook 上下文)

    loop 每一輪（直到沒有 tool_calls 或達上限）
        Note over Q: 結束條件：max_turns / token 預算
        Q->>S: drain 背景工作通知、團隊信件 → append(user)
        Q->>Q: 壓縮檢查（門檻 clear_at / summarize_at）
        Q->>M: stream(system + messages, tools.schemas())
        M-->>Q: ThinkingDelta / TextDelta / ToolCallStart / ArgsDelta / Usage
        Q-->>U: 每個事件即時 yield
        Q->>S: append(assistant：content + tool_calls + _thinking)

        alt 沒有 tool_calls
            Q->>H: Stop / SubagentStop
            H-->>Q: block → 注入 feedback 再跑一輪（最多 3 次）
        else 有 tool_calls
            Q->>H: PreToolUse
            Q->>P: check(tool, args) → allow / deny / ask
            P-->>Q: Decision（ask 時先 yield PermissionRequest）
            Q->>T: run(args, ToolContext)（唯讀批次並行）
            T-->>Q: ToolOutput；工具送出的事件經 emit 即時轉送
            Q->>H: PostToolUse
            Q->>S: append(tool 結果，重複失敗達 3 次加提醒)
        end
    end

    Q-->>U: Done(final_text, stop_reason, turns, usage)
```

錯誤處理：模型丟出「上下文太長」類錯誤（`compact.is_context_overflow`）且尚未收到任何輸出時，**強制壓縮並重試一次**（`force_reason="overflow"`），第二次才真的報 `Error`。

---

## 4. 工具階段：解析 → hook → 權限 → 執行

`loop._run_tools()` 的三段式，順序固定（deny 規則永遠優先於 hook）。

```mermaid
flowchart TD
    A["模型回傳的 tool_calls"] --> B["1. 解析參數<br/>JSON 解析 + required 檢查<br/>→ 每個 call 送出 ToolCall 事件"]
    B --> C["2. 逐一判定"]

    C --> C1["PreToolUse hook（matcher 比對工具名）"]
    C1 --> C2{"permissions.check()"}
    C2 -->|"deny 規則 / 硬拒絕清單"| DENY["deny（hook 無法覆蓋）"]
    C2 -->|"allow / acceptEdits / bypass / 唯讀白名單"| OK["allowed"]
    C2 -->|"ask"| ASK["送出 PermissionRequest<br/>+ Notification hook"]
    ASK --> ASK1{"can_use_tool 回呼"}
    ASK1 -->|"None（-p 非互動）"| DENY
    ASK1 -->|"y"| OK
    ASK1 -->|"a（remember）"| OKR["permissions.remember()<br/>寫入 settings.local.json"] --> OK
    ASK1 -->|"n / n 理由"| DENY
    C1 -->|"hook block / hook 決定"| C2

    OK --> D["3. 執行"]
    DENY --> D
    D --> D1{"連續的 read_only 呼叫？"}
    D1 -->|"是"| P2["同一批次 asyncio.gather 並行"]
    D1 -->|"否"| SEQ["依序執行（一批一個）"]
    P2 --> E["執行期間工具送出的事件<br/>經 ToolContext.emit → Queue → 即時轉送（_Forwarded）"]
    SEQ --> E
    E --> F["PostToolUse hook<br/>block / additional_context 附在結果後面"]
    F --> G["送出 ToolResult 事件<br/>→ append 為 role=tool 訊息"]

    style DENY fill:#3d2d2d,stroke:#f7768e,color:#fff
    style OK fill:#2d3a2d,stroke:#9ece6a,color:#fff
    style ASK fill:#3d3620,stroke:#e0af68,color:#fff
```

---

## 5. 擴充機制：子 agent、團隊、任務、worktree

這四者都**复用同一個 `query()`**，差別只在 `AgentContext` 怎麼組、事件往哪裡送。

```mermaid
flowchart TB
    subgraph LEAD["lead（CLI 建立的 AgentContext）"]
        LC["AgentContext<br/>agent_name='lead'"]
        LQ["query()"]
        LC --> LQ
    end

    subgraph SUBG["子 agent（subagent.py，一次性）"]
        SC["新 AgentContext<br/>agent_name='sub1'<br/>工具減掉 Agent/團隊/MergeTaskWorktree<br/>stop_event='SubagentStop'"]
        SQ["query()"]
        SC --> SQ
    end

    subgraph TEAMG["團隊（team.py，長駐並行）"]
        TM["Team：Mailbox（JSONL）+ 成員狀態機"]
        MC["成員 AgentContext<br/>agent_name='tester'<br/>共用 model/hooks/project/tasks/browser"]
        MQ["query() 迴圈：有信就處理，<br/>否則從任務清單認領"]
        TM --> MC --> MQ
    end

    subgraph TASKG["任務（tasks.py）"]
        TS["TaskStore<br/>.agent/tasks/<list>/ + .lock 檔案鎖<br/>依賴圖 + 認領"]
    end

    subgraph WTG["worktree（worktree.py）"]
        WM["WorktreeManager<br/>.agent/worktrees/task-<id><br/>分支 agent/task-<id>"]
    end

    LQ -->|"Agent 工具<br/>事件即時轉送，只回傳最終報告"| SQ
    LQ -->|"SpawnTeammate / SendMessage / TeamStatus"| TM
    LQ -->|"TaskCreate/Update/List/Get"| TS
    LQ -->|"MergeTaskWorktree（每次都要使用者確認）"| WM
    MQ -->|"TaskCreate/Update + 自動認領"| TS
    MQ -->|"isolation=worktree 時<br/>ctx.for_workdir() 換工作區"| WM
    TM -.->|"信件在收件者下一輪開始時注入上下文"| LQ
    TM -.->|"MailReceived / TeammateSpawned / MailDelivered"| LEAD

    style LEAD fill:#1f2b3d,stroke:#7aa2f7,color:#fff
    style SUBG fill:#24283b,stroke:#565f89,color:#c0caf5
    style TEAMG fill:#3d3620,stroke:#e0af68,color:#fff
```

共用 vs 隔離：

|          | 模型          | 權限引擎                                       | hooks          | 專案上下文 | 任務  | 瀏覽器 | Session                    |
| -------- | ----------- | ------------------------------------------ | -------------- | ----- | --- | --- | -------------------------- |
| 子 agent  | 共用（含全域並發上限） | 共用                                         | 共用             | 共用    | 共用  | 共用  | **獨立** `<id>.sub1.jsonl`   |
| 團隊成員     | 共用          | **各自一份**（`require_plan_approval` → `plan`） | 共用             | 共用    | 共用  | 共用  | **獨立** `<id>.<name>.jsonl` |
| worktree | 同上          | `for_workdir()` 換 workdir 的複本              | 共用（workdir 不變） | 共用    | 共用  | 共用  | 沿用成員的                      |

---

## 6. 事件契約（`events.py`）

`Event` 是 dataclass 基底，帶 `agent` 欄位（區分 lead / sub1 / tester）與 `to_dict()`。27 個事件型別分四組：

```mermaid
flowchart LR
    E["Event（基底：agent、to_dict）"]

    E --> A["模型串流<br/>ThinkingDelta · TextDelta<br/>ToolCallStart · ToolCallArgsDelta · Usage"]
    E --> B["工具與權限<br/>ToolCall · PermissionRequest · PermissionDecision · ToolResult · BackgroundJobDone"]
    E --> C["過程事件（harness 產生）<br/>Notice · CompactionStarted/Done · HookRan · TaskChanged<br/>SubagentSpawned/Finished · TeammateSpawned/Stopped · MailDelivered/Received<br/>WorktreeCreated/Removed"]
    E --> D["邊界<br/>TurnStart · TurnEnd · Error · Done"]
```

只有 `PermissionRequest` 需要**雙向**：CLI 收到後呼叫 `can_use_tool(req)` 回呼，回傳 `PermissionResult(allow, message, remember)`。其餘事件單向輸出。

Hook 事件（`hooks.EVENTS`，與 Claude Code 相容）：`UserPromptSubmit`、`PreToolUse`、`PostToolUse`、`Stop`、`SubagentStop`、`PreCompact`、`SessionStart`、`SessionEnd`、`Notification`、`TaskCompleted`。

---

## 7. 磁碟上的狀態（`<workdir>/.agent/`）

```mermaid
flowchart TD
    W["<workdir>/"] --> A[".agent/"]
    A --> S["sessions/<id>.jsonl<br/>對話存檔（append-only；repair() 修復中斷）"]
    A --> S2["sessions/<id>.<agent>.jsonl<br/>子 agent / 團隊成員"]
    A --> T["tasks/<list>/<id>.json + .lock<br/>任務與依賴圖"]
    A --> M["mailboxes/<name>.jsonl<br/>團隊信箱"]
    A --> WT["worktrees/task-<id>/<br/>git worktree"]
    W --> C1[".claude/settings.json<br/>.agent/settings.json<br/>+ settings.local.json（'a' 一律允許時原子寫入）"]
    W --> C2["CLAUDE.md / AGENTS.md / agent.md<br/>.claude/skills/<名>/SKILL.md<br/>.agent/memory/ + MEMORY.md"]
    H["~/.giga/.env、~/.agent/、~/.claude/"] --> C1
    H --> C2
```

設定優先序（`config.load_env` + `settings.settings_files`）：
命令列參數 > 真實環境變數 > 往上找到的第一個 `.env` > `~/.giga/.env` > 套件目錄 `.env` > 程式預設值。

---

## 8. 模組責任表

| 模組                        | 行數       | 責任                                                                                                                                                                                              | 主要匯入                                   |
| ------------------------- | --------:| ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------- |
| `loop.py`                 | 576      | `query()`、`AgentContext`（`use_tasks`/`use_team`/`use_worktrees`/`use_browser`/`use_project`/`enable_subagents`/`for_workdir`）、`_run_tools()`、`_compact()`、`compact_now()`、`session_start/end()` | 幾乎全部                                   |
| `cli.py`                  | 413      | 參數、`build()` 組裝 ctx、`InputRouter`（執行期也能輸入）、`make_permission_prompt()`、斜線指令、Ctrl-C 只中斷當次請求                                                                                                       | loop、model、perms、team、worktree、browser |
| `permissions.py`          | 446      | 規則解析（`Bash(x:*)`、`Read(**)`、`WebFetch(domain:)`）、四種模式、硬拒絕清單、唯讀白名單、`suggest_rules()`/`remember()`                                                                                                | tools.base、tools.web、settings          |
| `events.py`               | 265      | 28 個事件類別（含基底 `Event`）＝資料契約                                                                                                                                                                      | —                                      |
| `hooks.py`                | 258      | `HookManager`：settings.json 的 shell 指令與 Python 函式、matcher 正規式、exit 2 / stdout JSON → `HookOutcome`                                                                                              | tools.shell                            |
| `team.py`                 | 350      | `Mailbox`/`Teammate`/`Team`：成員派生、協定訊息（shutdown / plan approval）、閒置自動認領、`SpawnTeammate`/`SendMessage`/`TeamStatus`                                                                               | loop、session、tasks、tools.worktree      |
| `tasks.py`                | 232      | `TaskStore`：檔案鎖、依賴圖循環偵測、`claim()` 認領鎖、`available()`                                                                                                                                             | —                                      |
| `worktree.py`             | 203      | `WorktreeManager`：`ensure()`/`dirty()`/`commits_ahead()`/`merge()`（衝突自動 abort）/`remove()`                                                                                                       | —                                      |
| `context.py`              | 276      | 專案說明檔（`@路徑` 匯入、字元上限）、Skill 探索（frontmatter）、記憶索引 → 系統提示的專案段落                                                                                                                                     | —                                      |
| `compact.py`              | 110      | token 估計（ASCII 4 字元=1、非 ASCII 1 字=1）、兩層壓縮、overflow 字樣辨識                                                                                                                                         | events                                 |
| `model.py`                | 126      | `ModelClient` 協定、`OpenAIModel` 串流、`reasoning_content`、`/props` 探測視窗、`/models` 解析名稱、全域並發上限                                                                                                       | events、thinking                        |
| `session.py`              | 96       | JSONL 存檔、`create/load/latest`、`repair()`                                                                                                                                                        | events                                 |
| `subagent.py`             | 85       | `Agent` 工具：派生獨立 ctx、轉送事件、只回傳最終報告（截 20k 字）                                                                                                                                                       | loop、session、tools.base                |
| `render.py` / `banner.py` | 158 / 71 | Event → rich 輸出；啟動畫面                                                                                                                                                                            | events、rich                            |
| `config.py`               | 149      | `.env` 分層載入、`Config.from_env()`、`normalize_base_url()`                                                                                                                                          | dotenv                                 |
| `settings.py`             | 81       | 六個 settings.json 合併、`add_local_allow()` 原子寫入                                                                                                                                                    | —                                      |
| `prompt.py`               | 63       | 系統提示、`<env>`、依 shell 的語法提醒                                                                                                                                                                      | tools.shell                            |
| `thinking.py`             | 56       | `ThinkSplitter`：跨 chunk 切分 `<think>…</think>`                                                                                                                                                   | —                                      |
| `tools/base.py`           | 104      | `Tool`（name/schema/read_only/auto_allow/target_path）、`ToolContext`（含 `emit`）、`ToolRegistry`、`truncate`                                                                                          | —                                      |
| `tools/shell.py`          | 132      | 跨平台 shell 偵測（Git Bash / pwsh）、`spawn`/`kill_tree`/`decode`                                                                                                                                      | —                                      |
| `tools/bash.py`           | 140      | `Bash`（含 `run_in_background`）、`BashOutput`、`KillShell`、`JobManager`                                                                                                                             | base、shell                             |
| `tools/files.py`          | 177      | `Read`/`Write`/`Edit`/`Glob`/`Grep`（有 `rg` 用 `rg`）                                                                                                                                              | base                                   |
| `tools/tasks.py`          | 152      | `TaskCreate/Update/List/Get` + 任務提醒 hook（PostToolUse）                                                                                                                                           | tasks、worktree、loop                    |
| `tools/browser.py`        | 240      | `Browser`：`BrowserBackend` 協定 + `PlaywrightBackend`、`BrowserSession`                                                                                                                            | base、playwright                        |
| `tools/project.py`        | 106      | `Skill`（載入全文）、`Memory`（讀寫 + 更新 MEMORY.md 索引）                                                                                                                                                    | base                                   |
| `tools/web.py`            | 71       | `WebFetch`（HTML → 文字）、`url_host`（給權限規則用）                                                                                                                                                        | base、httpx                             |
| `tools/worktree.py`       | 74       | `MergeTaskWorktree`、`prepare_worktree()`                                                                                                                                                        | tasks、worktree                         |

**21 個工具**：`Bash` `BashOutput` `KillShell` `Read` `Write` `Edit` `Glob` `Grep` `WebFetch` `Skill` `Memory` `TaskCreate` `TaskUpdate` `TaskList` `TaskGet` `Agent` `Browser` `SpawnTeammate` `SendMessage` `TeamStatus` `MergeTaskWorktree`。

---

## 9. 測試對應

`tests/` 全部用 `tests/fake.py` 的腳本化假模型（`FakeModel(call("Read", {...}), text("..."))`）與假 SSE 伺服器，不需要真的模型：

| 測試                                                    | 覆蓋的模組                                           |
| ----------------------------------------------------- | ----------------------------------------------- |
| `test_core.py`                                        | `loop.py`、`session.py`、`prompt.py`              |
| `test_model_and_tools.py`                             | `model.py`、`thinking.py`、`tools/bash·files·web` |
| `test_permissions.py`                                 | `permissions.py`、`settings.py`                  |
| `test_compact.py`                                     | `compact.py`、`loop._compact()`                  |
| `test_hooks.py`                                       | `hooks.py` 與迴圈各時點                               |
| `test_context.py`                                     | `context.py`、`tools/project.py`                 |
| `test_tasks.py` / `test_team.py` / `test_worktree.py` | 協作三件套                                           |
| `test_browser.py`                                     | `tools/browser.py`（假 backend）                   |
| `test_packaging_windows.py`                           | `pyproject.toml`、Windows 路徑                     |
