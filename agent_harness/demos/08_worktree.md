# 示範 8：任務 worktree（giga 0.8.0）

驗證：`isolation=worktree` 的任務在認領時建立 git worktree、成員在 worktree 裡工作、沒 commit 不能完成、lead 合併時每次都要確認、衝突時主目錄不變並改成 needs_attention、非 git 目錄直接失敗。
每一步都寫了「應該看到」，跟實際結果不一樣的話，把畫面貼回討論串。

> 需要 git，而且 `git config user.name` / `user.email` 已設定（成員要 commit）。

## 0. 準備（PowerShell）

```powershell
mkdir D:\giga-demo8; cd D:\giga-demo8
git init -q
@'
def add(a, b):
    return a - b

def mul(a, b):
    return a + b
'@ | Out-File -Encoding utf8 calc.py
git add .; git commit -qm init
giga
```

## 1. 成員在 worktree 裡修 bug

輸入：`建立一個團隊成員 fixer（角色：修 bug）。然後建立兩個 isolation 設成 worktree 的任務：(1) 修好 calc.py 的 add (2) 修好 calc.py 的 mul。讓 fixer 去做，你自己不要做。`

應該看到：
- `SpawnTeammate` 權限詢問（只有 y／n），回 `y`；兩個任務建立時清單上有 `{worktree}` 標記
- `· fixer 自動認領任務 #1：…`，接著青色的 `· [fixer] 建立 worktree：任務 #1 → D:\giga-demo8\.agent\worktrees\task-1（agent/task-1）`
- fixer 的 `Edit` 路徑在 `.agent\worktrees\task-1` 底下（權限詢問照常回 `y`），**主目錄的 calc.py 沒有變**（可以另開視窗 `type D:\giga-demo8\calc.py` 確認）
- fixer 在 worktree 裡 `git add` / `git commit`（PowerShell 5.1 應該用 `;` 分開，不會出現 `&&` 錯誤），再把 #1 標成完成，寄信給 lead
- 接著自動認領 #2，建立 `task-2` worktree，重複一次
- 輸入 `/worktrees`：列出 `#1 agent/task-1 …`、`#2 agent/task-2 …`
- 主目錄 `git status` 是乾淨的（`.agent/` 已自動加進 `.git\info\exclude`）

（如果 fixer 想在沒 commit 的情況下標成完成，工具結果會是錯誤「worktree 還有未 commit 的變更」，它會先 commit 再標。）

## 2. 合併：每次都要確認

輸入：`把任務 1 的 worktree 合併回主目錄。`

應該看到：
- `⏺ MergeTaskWorktree(taskId="1")` 後出現權限詢問 `合併任務 #1 的 worktree 到主目錄`，選項**只有** `[y]是 / [n]否`（沒有一律允許）。回 `y`
- 結果：`已把 agent/task-1 的 N 個 commit 合併進主目錄（xxxxxxx）`、`已刪除 worktree …（分支 agent/task-1 保留）`
- `git log --oneline` 最上面是 `Merge task #1 (agent/task-1)`；`git branch` 仍有 `agent/task-1`；`.agent\worktrees\task-1` 已經不見

## 3. 合併衝突：主目錄不變

#2 和 #1 都改了 calc.py，但改的是不同行，通常可以直接合併。要看衝突的話，先在主目錄（另開視窗）製造一個：

```powershell
cd D:\giga-demo8
(Get-Content calc.py) -replace 'return a \+ b', 'return a + b  # main' | Set-Content calc.py
git commit -qam "main 改 mul"
```

回到 giga 輸入：`把任務 2 的 worktree 合併回主目錄。`（權限詢問回 `y`）

應該看到：
- 紅色的工具錯誤：`合併 agent/task-2 發生衝突，已執行 git merge --abort，主目錄維持原狀。衝突檔案：calc.py`
- `· 任務 ! #2 …`（needs_attention），lead 告訴你有衝突、需要你決定
- 主目錄 `git status` 乾淨、calc.py 還是 `# main` 那一版；`.agent\worktrees\task-2` 還在

## 4. 非 git 目錄（選做）

```powershell
mkdir D:\giga-demo8-nogit; cd D:\giga-demo8-nogit
giga
```

輸入：`建立一個 isolation 為 worktree 的任務「測試」，然後把它標成 in_progress。`

應該看到：工具錯誤「工作目錄 … 不是 git repo，無法建立隔離工作區（不會退回主目錄工作）」，`/tasks` 顯示 `! #1 測試`（needs_attention）。

## 5. 其他（選做）

- `/mode plan` 之後要求合併：`MergeTaskWorktree` 直接被拒絕
- 不想用 worktree：`.env` 設定 `AGENT_WORKTREES=false`，模型就看不到 `MergeTaskWorktree`，成員也不會認領 worktree 任務

## 回報

把每一步「符合／不符合」貼回討論串，不符合的話附上畫面。
