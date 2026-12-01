# giga（agent_harness）狀態圖

> 2026-12-01。依據 `agent_harness/loop.py`、`permissions.py`、`cli.py` 目前程式碼，
> 0.8.0 起 design.md 規劃的狀態都已實作；圖中已不再有〔規劃〕項目。
> 圖用 Mermaid `stateDiagram-v2`，GitHub / VS Code 預覽可直接顯示。

## 1. 一次 `query()`：核心迴圈（已實作）

```mermaid
stateDiagram-v2
    [*] --> 準備: query(prompt)
    準備: 準備\nsession.repair()\n注入背景工作通知\n寫入 user 訊息

    準備 --> 檢查輪數
    檢查輪數 --> 結束_max_turns: turns >= max_turns
    檢查輪數 --> 注入通知: 否

    注入通知: 注入通知\n（第 2 輪起）drain 背景工作
    注入通知 --> 模型串流: TurnStart

    state 模型串流 {
        [*] --> 接收中
        接收中 --> 接收中: TextDelta / ThinkingDelta /\nToolCallStart / ArgsDelta / Usage
        接收中 --> [*]: 串流結束
    }

    模型串流 --> 結束_error: 模型例外
    模型串流 --> 組裝回覆: 寫入 assistant 訊息

    組裝回覆 --> 結束_end_turn: 沒有 tool_calls
    組裝回覆 --> 工具階段: 有 tool_calls（TurnEnd tool_use）

    state 工具階段 {
        [*] --> 解析參數
        解析參數 --> 權限判定: 每個 call 送出 ToolCall
        權限判定 --> 執行: 見 §2
        state 執行 {
            [*] --> 分批
            分批 --> 唯讀並行: 連續 read_only
            分批 --> 依序執行: 其他
            唯讀並行 --> [*]
            依序執行 --> [*]
        }
        執行 --> [*]: 依原順序送 ToolResult
    }

    工具階段 --> 檢查輪數: 寫入 tool 訊息

    結束_end_turn --> [*]: Done
    結束_max_turns --> [*]: Done
    結束_error --> [*]: Done

    note right of 模型串流
        任何狀態收到 Ctrl-C（CancelledError）
        → session.repair() 補齊缺結果的 tool call
        → stop_reason = interrupted，CLI 不退出
    end note
```

## 2. 單一工具呼叫的權限流程（已實作）

```mermaid
stateDiagram-v2
    [*] --> 參數檢查
    參數檢查 --> 失敗結果: 未知工具 / JSON 錯 / 缺必填
    參數檢查 --> 規則判定: OK

    state 規則判定 {
        [*] --> deny規則
        deny規則 --> 拒絕: 命中
        deny規則 --> 硬拒絕清單: 未命中
        硬拒絕清單 --> 拒絕: 命中 DENY_PATTERNS
        硬拒絕清單 --> auto_allow: 未命中
        auto_allow --> 允許: 工具自帶允許
        auto_allow --> plan模式: 否
        plan模式 --> 拒絕: plan 且非唯讀
        plan模式 --> ask規則: 否
        ask規則 --> 詢問: 命中
        ask規則 --> allow規則: 未命中
        allow規則 --> 允許: 命中（複合指令每段都要命中）
        allow規則 --> 模式層: 未命中
        模式層 --> 允許: bypassPermissions 模式
        模式層 --> 工具預設: 其他模式
        工具預設 --> 允許: 工作區內唯讀 / acceptEdits 下的編輯
        工具預設 --> 詢問: 其他（含讀工作區外）
        詢問 --> 分類器: auto 模式（check_async）
        分類器 --> 允許: ALLOW（record=True，source=classifier）
        分類器 --> 拒絕: DENY
        分類器 --> 詢問: ASK／失敗／逾時／已停用
        詢問 --> 允許: dontAsk 模式（record=True，source=mode）
    }

    state 詢問 {
        [*] --> 有回呼?
        有回呼? --> 等待使用者: 互動模式（PermissionRequest）
        有回呼? --> 自動拒絕: 非互動
        等待使用者 --> 使用者允許
        等待使用者 --> 使用者拒絕
        使用者允許 --> 記住規則: 選 a（一律允許）
        記住規則 --> 寫入設定檔: Bash 前綴規則 / WebFetch 網域
        記住規則 --> 本次對話: Edit 或 rm 這類指令
    }

    允許 --> 執行工具
    詢問 --> 執行工具: 允許
    詢問 --> 失敗結果: 拒絕
    拒絕 --> 失敗結果
    執行工具 --> [*]: ToolResult
    失敗結果 --> [*]: ToolResult(is_error)
```

## 3. 完整的 agent 生命週期（含 hooks、壓縮、信箱）

> 0.2.0 起上下文壓縮已實作（`compact.py`）：清舊工具輸出、摘要、超長重試、`/compact`。
> 0.3.0 起 hooks 已實作（`hooks.py`）：圖中 SessionStart、UserPromptSubmit、PreToolUse、PostToolUse、Stop、PreCompact、SessionEnd 都已接上；0.5.0 起子 agent（SubagentStop）與任務提醒（PostToolUse 內建 hook）也已實作；0.7.0 起信箱注入與 lead 收信喚醒也已實作。
> 另外每輪開始前會檢查 token 預算（`AGENT_MAX_QUERY_TOKENS`），超過就以 `token_budget` 結束。

```mermaid
stateDiagram-v2
    [*] --> SessionStart: hook
    SessionStart --> 閒置
    閒置 --> UserPromptSubmit: 使用者輸入
    閒置 --> 喚醒: 收到信箱訊息（lead 閒置時）
    喚醒 --> 回合
    UserPromptSubmit --> 回合: hook 通過
    UserPromptSubmit --> 閒置: hook 阻擋（exit 2）

    state 回合 {
        [*] --> 上下文檢查
        上下文檢查 --> 清舊工具輸出: ≥ clear 門檻（預設 64k）
        上下文檢查 --> PreCompact回呼: ≥ summary 門檻（預設 100k）
        PreCompact回呼 --> 自動摘要
        清舊工具輸出 --> 模型串流
        自動摘要 --> 模型串流
        上下文檢查 --> 注入: 足夠
        注入: 注入背景通知與信箱訊息
        注入 --> 模型串流
        模型串流 --> PreCompact回呼: 伺服器回報超長 → 強制壓縮後重試一次
        模型串流 --> 工具
        state 工具 {
            [*] --> PreToolUse
            PreToolUse --> 權限
            權限 --> 執行
            執行 --> 子agent: Agent 工具
            子agent --> SubagentStop
            SubagentStop --> PostToolUse
            執行 --> PostToolUse
            PostToolUse --> [*]
        }
        工具 --> 上下文檢查: 下一輪
        模型串流 --> [*]: 無工具呼叫
    }

    回合 --> Stop
    Stop --> 回合: hook 阻擋（最多連續 3 次）
    Stop --> 閒置
    閒置 --> SessionEnd: /exit
    SessionEnd --> [*]
```

### 團隊成員（階段 6，0.7.0 已實作）

```mermaid
stateDiagram-v2
    [*] --> starting: SpawnTeammate（使用者確認）
    starting --> working: 執行第一個 prompt
    working --> idle: query() 結束
    idle --> working: 收到信（注入 mail 區塊）
    idle --> working: 自動認領可做的任務\n（等計畫核准時不認領）
    idle --> idle: 每 2 秒檢查
    working --> stopped: 已回 shutdown_response approve=true\n且這次工作結束
    idle --> stopped: CLI 結束（強制停止）
    working --> stopped: CLI 結束（強制停止）
    stopped --> [*]
```

`require_plan_approval=true` 的成員：plan 模式（只能唯讀）→ 寄 `plan_approval_request` → lead 回 `plan_approval_response approve=true` → 權限模式切回 lead 的模式。

### 任務（階段 4，0.5.0 已實作；worktree 部分 0.8.0 已實作）

```mermaid
stateDiagram-v2
    [*] --> pending: task_create
    pending --> pending: blockedBy 未全部完成（不可認領）
    pending --> in_progress: 認領（檔案鎖，只一人成功）\nisolation=worktree 時建立 worktree
    pending --> needs_attention: worktree 建立失敗（非 git repo 等）
    in_progress --> completed: 完成（worktree 需先 commit；TaskCompleted hook 可退回）
    completed --> needs_attention: MergeTaskWorktree 衝突（merge --abort）
    completed --> 已合併: MergeTaskWorktree 成功\n刪 worktree、保留分支
    needs_attention --> in_progress: lead／使用者處理後
    completed --> [*]
    已合併 --> [*]
```
