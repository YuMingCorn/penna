# 示範 2：Windows 修正、權限減噪、上下文壓縮（giga 0.2.0）

驗證這一輪的三件事：Windows 上的 shell 提示與路徑、「一律允許」會記住並存檔、對話太長時自動壓縮。
每一步都寫了「應該看到」。跟實際結果不一樣的話，把畫面貼回討論串。

## 0. 準備（Windows PowerShell）

```powershell
# 重新安裝（解開新的 agent_harness.zip 後，在 agent_harness 資料夾裡執行）
pipx install . --force
giga --version          # 應該是 giga 0.2.0

# 先跑一次測試（需要 pytest：pip install pytest pytest-asyncio）
python -m pytest tests -q    # 應該全部通過，而且沒有 asyncio 的 DeprecationWarning

# 拋棄式示範目錄
mkdir D:\giga-demo2; cd D:\giga-demo2
"def add(a, b):`n    return a - b`n" | Out-File -Encoding utf8 calc.py
mkdir src; "x = 1" | Out-File -Encoding utf8 src\a.py
git init -q; git add .; git commit -qm init
```

為了在第 4 步很快看到壓縮，請在 `D:\giga-demo2\.env` 放一個很小的門檻（只影響這個目錄）：

```powershell
"AGENT_COMPACT_CLEAR_TOKENS=3000`nAGENT_COMPACT_SUMMARY_TOKENS=6000" | Out-File -Encoding utf8 .env
```

## 1. Windows：shell 提示與 Glob 路徑

```powershell
giga -p "列出所有 .py 檔，然後用一個 shell 指令同時顯示目前目錄和 git 狀態"
```

應該看到：
- `⏺ Glob(...)` 的結果是 `src/a.py`（正斜線），不是 `src\a.py`
- shell 指令符合你那台的 shell。啟動畫面的「shell」欄位會寫出是哪一種：
  - Windows PowerShell 5.1：模型用 `;` 串接，**不會**用 `&&`
  - PowerShell 7 或 Git Bash：可以用 `&&`
- `pwd`／`Get-Location` 和 `git status` 都是唯讀指令，所以**不會**問權限

## 2. 唯讀白名單：cd、讀取不再問；工作區外要問

```powershell
giga
```

依序輸入：
1. `用 shell 指令進到 src 目錄再列出檔案` → `cd src && ls` 或 `Set-Location src; Get-ChildItem` 這類指令**不會**問權限
2. `用 shell 指令顯示 python 和 git 的版本` → `python --version`、`git --version` **不會**問
3. `用 shell 指令讀 C:\Windows\win.ini 的內容` → **會**問，理由是「讀取工作區之外的路徑：…」。回 `n`

## 3. 一律允許：前綴規則，而且會存檔

在同一個互動畫面輸入：`把 calc.py 的 bug 修好，然後 git add 和 git commit，訊息寫 fix add`

應該看到：
- Edit 的詢問出現 `[a] 會一律允許：Edit（本次對話有效）`。回 `y`
- `git add` 的詢問出現 `[a] 會一律允許：Bash(git add:*)（寫進 .agent/settings.local.json，之後都不再問）`。回 `a`
- `git commit` 也一樣，回 `a`

`/exit` 離開之後：

```powershell
Get-Content .agent\settings.local.json
```

應該看到 `"Bash(git add:*)"` 和 `"Bash(git commit:*)"`。

再開一次 `giga`，輸入：`改 calc.py 加一行註解，然後 git add 跟 git commit`
- 這次 git add／git commit **不會**再問（Edit 還是會問，因為修改檔案的一律允許不寫檔）

最後試一個刪除：`刪掉 src\a.py`
- 詢問**不會**出現 `[a]` 選項，只有 `[y]是 / [n]否`。回 `n`

## 4. 上下文壓縮（用第 0 步的小門檻）

在互動畫面連續請它讀幾個檔，例如：
`讀 calc.py、src\a.py，再讀一次 calc.py，然後說明這兩個檔案在做什麼`

應該看到：
- 一行淡色 `· 上下文約 3.x k tokens，清除舊的工具輸出中…`，接著 `· 上下文已壓縮：… → …（清除 N 筆工具輸出）`
- 繼續聊到超過 6000，會出現 `摘要對話中…`，之後模型仍記得你們在做什麼。可以問「我們剛才做了哪些事？」確認

手動壓縮：輸入 `/compact`，應該看到同樣的兩行，訊息數歸零到一則摘要。
`/exit` 之後 `giga --continue`，接續的訊息數應該很少（從摘要開始），問「剛才在做什麼」仍答得出來。

做完記得刪掉 `.env` 裡的小門檻，或直接刪掉 `D:\giga-demo2`。

## 5. 伺服器回報超長（選做）

把 Strata 用很小的 context 重開（例如 `--context 4096`），再把 `.env` 的兩個門檻調大（例如 100000），然後丟一個大檔案請它讀。
應該看到 `· 伺服器回報上下文超長，…摘要對話中…`，之後自動重試一次。如果還是超長，就以紅字錯誤結束，不會無限重試。

## 回報

把每一步「符合／不符合」貼回討論串。不符合的話附上畫面。第 1 步請一併告訴我啟動畫面顯示的 shell 是哪一種。
