# Agent Harness

一個仿 Claude Code 的本地 coding agent：在本機 OpenAI 相容模型（Strata 上的 Qwen）之上，提供迴圈、工具、權限、擴充與協作機制。

## Language

### 迴圈與事件

**Agent 迴圈 (Agent Loop)**:
一次使用者請求從送出到模型不再呼叫工具為止的完整過程；對外表現為一條非同步事件流。
_Avoid_: graph, runner, executor

**事件 (Event)**:
Agent 迴圈對外輸出的一個帶型別的單位，消費端（CLI 或程式）據此顯示或回應。
_Avoid_: message, chunk, callback

**思考 (Thinking)**:
模型本身產生的推理內容，與最終回答文字分開輸出。
_Avoid_: reasoning log, chain of thought

**過程事件 (Process Event)**:
由 harness 而非模型產生的事件，例如壓縮、權限判定、hook 執行、子 agent 派生、任務狀態變化。
_Avoid_: log, trace

**中途指示 (Steering)**:
模型還在跑的時候使用者打的字，在下一輪開始時注入成一句使用者訊息，讓模型邊做邊調整方向。與背景工作通知、信箱共用同一個注入位置（上一輪工具結果之後、這一輪請求之前）。
_Avoid_: queue, interrupt, 打斷, 插話

**互動輸入層 (Interactive Input Layer)**:
CLI 唯一擁有 stdin 的輸入路由（`InputRouter`）。在 TTY 且已安裝 `prompt_toolkit` 時提供斜線指令補全、輸入歷史、反斜線多行續行與方向鍵互動選單（`ask_choice`、`ask_text`）；非 TTY、`-p` 或未安裝 `prompt_toolkit` 時自動降級為純文字 `input()` 路徑。
_Avoid_: TUI, REPL framework, readline wrapper

### 上下文

**上下文視窗 (Context Window)**:
模型單次呼叫能接受的 token 上限。唯一事實來源是 `.env` 的 `AGENT_CONTEXT_TOKENS`（目前 256000），必須等於 Strata 的 `--context`。
_Avoid_: context length, num_ctx

**壓縮 (Compaction)**:
在接近上下文視窗上限時，把較舊的對話內容換成摘要或縮短版本的動作。
_Avoid_: summarization, truncation

**壓縮門檻 (Compaction Threshold)**:
觸發壓縮的估計 token 數，分「清舊工具輸出」與「摘要」兩個，以絕對值設定、不超過視窗的 50% / 80%。
_Avoid_: 百分比門檻

**token 估計 (Token Estimate)**:
送出請求前對上下文大小的估算：ASCII 4 字元算 1 token、非 ASCII 1 字算 1 token，並以上次伺服器回報的 `prompt_tokens` 為錨。
_Avoid_: token count（易誤解為伺服器的精確值）

### 持久化

**記憶 (Memory)**:
跨對話保存、由 agent 自己讀寫的事實檔集合；分使用者層與專案層，各有一份索引 MEMORY.md。
_Avoid_: history, transcript

**對話存檔 (Session Transcript)**:
一次對話完整內容的紀錄，用來之後接續同一段對話。
_Avoid_: memory, checkpoint

### 權限

**權限模式 (Permission Mode)**:
決定沒有規則命中時工具呼叫預設如何處理的整體設定，共六種：default、acceptEdits、plan、bypassPermissions（舊別名 bypass）、dontAsk、auto。
_Avoid_: level, profile

**Plan 模式 (Plan Mode)**:
只允許唯讀工具、禁止任何修改的權限模式。
_Avoid_: dry run, read-only mode

**dontAsk 模式**:
一律放行、不再提示使用者，但每次放行仍發出 PermissionDecision 留下記錄的權限模式。
_Avoid_: silent allow, auto-yes

**auto 模式**:
把本來要詢問的工具呼叫交給對話分類器判定 ALLOW／DENY／ASK 的權限模式；分類器失敗或回 ASK 就退回詢問使用者，它不是安全邊界。
_Avoid_: AI 模式, smart allow

**對話分類器 (Permission Classifier)**:
auto 模式使用的獨立模型呼叫，看最近幾則對話與這次工具呼叫的參數，回一行判定與理由；有逾時與連續失敗上限。
_Avoid_: guardrail, 安全濾網

**權限規則 (Permission Rule)**:
以「工具名(模式)」形式寫成的 allow、ask 或 deny 條目；判定時 deny 優先於硬拒絕清單、ask、allow，最後才看權限模式。
_Avoid_: policy, ACL

**權限詢問 (Permission Request)**:
某個 agent 的工具呼叫需要使用者確認時發出的請求，標明發出者。
_Avoid_: interrupt, prompt

**一律允許 (Always Allow)**:
使用者在權限詢問回答 `a` 時新增的規則。Bash 為前綴規則（例如 `Bash(git commit:*)`）、WebFetch 為網域規則，兩者寫入專案的 `.agent/settings.local.json`；修改檔案只在本次對話有效；刪除類指令不提供。
_Avoid_: remember, whitelist

**唯讀指令 (Read-only Command)**:
權限層判定不會改變任何狀態的 Bash 指令或指令串；在工作區內自動放行，讀到工作區外仍要詢問。
_Avoid_: safe command

**工作區 (Workspace)**:
`AGENT_WORKDIR`（預設啟動時所在目錄）及其子目錄。權限的「內／外」都以此為界。
_Avoid_: project root, cwd

### 協作

**主 agent (Lead)**:
直接與使用者對話的那個 agent，負責派生子 agent、建立團隊成員與分派任務。
_Avoid_: main agent, orchestrator

**子 agent (Subagent)**:
由某個 agent 派生的一次性 agent，有獨立上下文，完成後只回傳一段結果並消失，沒有信箱。
_Avoid_: worker, child, teammate

**團隊成員 (Teammate)**:
有固定名字、可跨多個任務存活、擁有信箱並能自行認領任務的 agent。由 lead 以 `SpawnTeammate` 建立，每個都要使用者確認。
_Avoid_: subagent, worker

**信箱 (Mailbox)**:
屬於一個 agent 的收件匣，其他 agent 以 `SendMessage` 非同步投遞訊息到這裡；收件者在下一輪開始時自動讀到（`<mail>` 區塊），lead 閒置時收到信會被喚醒。
_Avoid_: inbox queue, channel

**任務 (Task)**:
存在磁碟、可由團隊共用的工作項目，有狀態、負責人與依賴（blockedBy）；取代 TodoWrite 清單。
_Avoid_: todo, job, ticket

**依賴圖 (Task Graph)**:
任務之間 blockedBy 關係構成的圖；一個任務只有在所有前置任務完成後才可被認領。
_Avoid_: DAG, pipeline

**隔離工作區 (Worktree)**:
綁定在單一任務上的獨立 git 工作目錄與分支（`.agent/worktrees/task-<id>`、`agent/task-<id>`），只給 `isolation=worktree` 的任務使用；認領時建立，合併成功後刪除、分支保留。
_Avoid_: sandbox, workspace, branch

**協定訊息 (Protocol Message)**:
信箱中有固定格式、需要對方回應的訊息，目前只有關機請求和計畫核准請求兩種（各自配一個回應，以 `request_id` 對應、`approve` 表示同意與否）。
_Avoid_: command, signal

**背景工作 (Background Job)**:
不阻塞 Agent 迴圈、完成時才通知的長時間指令。
_Avoid_: background task（避免與「任務」混淆）, daemon

### 擴充

**Skill**:
一份帶名稱與描述的說明文件；平時只有描述在上下文中，被呼叫時才載入全文。
_Avoid_: plugin, prompt template

**Hook**:
在 Agent 迴圈特定時點（例如工具呼叫前後、使用者送出提示時、停止時）被執行的外部指令或函式，可觀察或改變該時點的行為。
_Avoid_: plugin, middleware, callback

**阻擋 (Block)**:
Hook 以 exit code 2 或 `{"decision": "block"}` 表示的結果；效果依事件而定（擋下工具、擋下輸入、要求模型繼續）。deny 規則永遠優先於 hook 的放行。
_Avoid_: reject, veto

### 工具

**網頁擷取 (Web Fetch)**:
抓取一個網址並轉成文字的唯讀工具。
_Avoid_: browser

**瀏覽器 (Browser)**:
由 agent 操控的無頭瀏覽器工具，可導航、點擊、輸入、讀取頁面與截圖。
_Avoid_: web fetch, scraper

### 評測與改善

**接近度 (Closeness)**:
以任務能力衡量：同一批評測任務的完成率除以對照組的完成率，而不是介面或行為長得像。
_Avoid_: 像 Claude Code、行為相似

**評測任務 (Eval Task)**:
從使用者自己 repo 的 git 歷史取出的一個真實寫程式任務，附一個自動檢查（測試通過或輸出符合）判定是否完成。
_Avoid_: 測試題、benchmark

**對照組 (Baseline)**:
同一批評測任務由真的 Claude Code 跑一次得到的完成率，作為接近度的天花板。

**失敗類型 (Failure Type)**:
評測任務沒完成時歸類的原因，例如工具呼叫格式錯、上下文爆掉、改錯檔、放棄。出現最多的失敗類型就是下一個改善方向。

**邊界條件 (Boundary)**:
主力模型在執行時的限制（上下文、速度、工具呼叫可靠度、安全底線），從評測的失敗類型量出來，不事先設定。
_Avoid_: 範圍、功能清單

**功能完成 (Feature Done)**:
一項功能的假模型自動測試通過，並且使用者已在主力模型上實際跑過一次示範情境。

**專案說明檔 (Project Instructions)**:
每次啟動自動載入給模型看的 repo 說明文字（CLAUDE.md、AGENTS.md、agent.md）；以 AGENTS.md / agent.md 為主，CLAUDE.md 為輔，衝突時以 AGENTS.md 為準，較深目錄的檔案優先於上層。
_Avoid_: system prompt（系統提示是組合後的整體，專案說明檔只是其中一段）
