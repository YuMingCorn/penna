# 示範 4：專案說明檔、Skill、記憶（giga 0.4.0）

驗證三件事：CLAUDE.md / AGENTS.md / agent.md 自動載入且 AGENTS.md 優先、Skill 只放描述並按需載入、記憶跨對話保存。
每一步都寫了「應該看到」，跟實際結果不一樣的話，把畫面貼回討論串。

## 0. 準備（PowerShell）

```powershell
mkdir D:\giga-demo4\web -Force; cd D:\giga-demo4
git init -q

# 同一層的 CLAUDE.md 與 AGENTS.md 互相衝突：AGENTS.md 應該贏
"測試框架：unittest。回答結尾加上「— CLAUDE.md」。" | Out-File -Encoding utf8 CLAUDE.md
@'
測試框架：pytest（與 CLAUDE.md 衝突時以本檔為準）。
程式風格見 @docs/style.md
'@ | Out-File -Encoding utf8 AGENTS.md
mkdir docs; "函式名稱一律 snake_case，每個函式要有一行中文 docstring。" | Out-File -Encoding utf8 docs\style.md

# 子目錄的 agent.md：只有在 web 目錄啟動時才會載入
"這個目錄是前端，回答時提醒使用者先跑 npm install。" | Out-File -Encoding utf8 web\agent.md

# 一個專案層 Skill
mkdir .agent\skills\release -Force
@'
---
name: release
description: 發佈新版本的固定流程（更新版本號、寫 CHANGELOG、打 tag）
---

1. 讀 VERSION 檔，把第三段版本號加 1 後寫回。
2. 在 CHANGELOG.md 最上面加一節「## <新版本>」，列出使用者提供的變更。
3. 用 git 建立 tag v<新版本>（不要 push）。
4. 最後回報新版本號與 tag 名稱。
'@ | Out-File -Encoding utf8 .agent\skills\release\SKILL.md
"0.1.0" | Out-File -Encoding ascii -NoNewline VERSION
"# CHANGELOG" | Out-File -Encoding utf8 CHANGELOG.md
git add .; git commit -qm init
```

## 1. 載入狀態

```powershell
giga        # 或 python -m agent_harness
```

應該看到：
- 啟動畫面下方出現 `· 已載入 2 個專案說明檔、1 個 Skill（/context 查看）`。如果你的 `~/.claude/CLAUDE.md` 存在，會是 3 個
- 輸入 `/context`：說明檔依序是 `CLAUDE.md`、`AGENTS.md`（AGENTS.md 在後面，代表優先度較高），Skill 列出 `release — 發佈新版本…`，記憶兩個 scope 都是 0 個主題

## 2. AGENTS.md 優先、@import

輸入：`這個專案用什麼測試框架？函式命名規則是什麼？不要讀任何檔案，直接根據你已知的專案說明回答`

應該看到：
- 答 **pytest**，而不是 unittest
- 命名規則答 snake_case、要有中文 docstring（這是從 `@docs/style.md` 匯入的內容）
- 沒有任何 Read 工具呼叫

## 3. Skill：先載入再照做

輸入：`幫我發佈新版本，變更內容是「修正登入錯誤」`

應該看到：
- `⏺ Skill(release)` 出現，**沒有**權限詢問
- 接著模型照 SKILL.md 的步驟做：讀 VERSION、把 0.1.0 改成 0.1.1（Edit 會問權限，回 `y`）、CHANGELOG.md 加上 `## 0.1.1`、`git tag v0.1.1`（Bash 會問，回 `y`）
- 最後回報 `0.1.1` 與 `v0.1.1`

確認：`git tag` 有 `v0.1.1`，`Get-Content VERSION` 是 `0.1.1`。

## 4. 記憶：寫入、下一輪看得到、跨對話保存

輸入：`請記住：我偏好 commit 訊息用中文、而且用祈使句。記在專案層。`

應該看到：
- `⏺ Memory(...)`，參數裡有 `"command": "write"`，出現權限詢問（寫入要確認）。回 `y`
- `.agent\memory\` 底下多了一個 `.md` 檔，`MEMORY.md` 也多了一行索引

`/exit` 離開，**開新對話**（不要用 --continue）：

```powershell
giga
```

輸入：`我對 commit 訊息有什麼偏好？`
- 模型直接答出「中文、祈使句」。索引已經在系統提示裡，它可能會再用 `Memory(read)` 讀內文，這時**不會**問權限

## 5. 子目錄的 agent.md（選做）

```powershell
cd web; giga -p "這個目錄是做什麼的？"
```

應該看到：回答會提醒先跑 `npm install`。回到上一層再問一次就不會出現這個提醒。

## 回報

把每一步「符合／不符合」貼回討論串，不符合的話附上畫面。
