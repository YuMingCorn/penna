# 示範 3：Hooks（giga 0.3.0）

驗證 settings.json 的 shell hooks：PreToolUse 阻擋、PostToolUse 回饋、UserPromptSubmit 加上下文、Stop 要求繼續、SessionStart、Notification。
hook 腳本都用 Python 寫，所以在 PowerShell、Git Bash、Linux 上都能跑。每一步都寫了「應該看到」，跟實際結果不一樣的話，把畫面貼回討論串。

> hook 指令跟 Bash 工具在同一個 shell 裡執行，工作目錄是專案根目錄，所以下面用相對路徑 `python .agent/hooks/xxx.py`。
> 如果 `python` 不在 PATH 上，請改成 `py` 或 python.exe 的完整路徑（PowerShell 的完整路徑前面要加 `& `）。

## 0. 準備（PowerShell）

```powershell
mkdir D:\giga-demo3; cd D:\giga-demo3
"def add(a, b):`n    return a - b`n" | Out-File -Encoding utf8 calc.py
git init -q; git add .; git commit -qm init
mkdir .agent\hooks
```

建立 6 個 hook 腳本：

```powershell
# 1. PreToolUse：擋掉刪除指令（exit 2 = 阻擋，stderr 是給模型的理由）
@'
import json, sys
p = json.load(sys.stdin)
cmd = p["tool_input"].get("command", "")
if any(w in cmd for w in ("rm ", "Remove-Item", "del ")):
    sys.stderr.write("這個專案禁止 agent 刪除檔案，請改成告訴使用者要刪什麼")
    sys.exit(2)
'@ | Out-File -Encoding utf8 .agent\hooks\guard.py

# 2. PostToolUse：改完 .py 檔就做語法檢查，失敗時把錯誤回饋給模型
@'
import json, subprocess, sys
p = json.load(sys.stdin)
path = p["tool_input"].get("file_path", "")
if path.endswith(".py"):
    r = subprocess.run([sys.executable, "-m", "py_compile", path], capture_output=True, text=True)
    if r.returncode:
        print(json.dumps({"decision": "block", "reason": "語法檢查失敗：" + r.stderr.strip()}))
'@ | Out-File -Encoding utf8 .agent\hooks\pycheck.py

# 3. UserPromptSubmit：每次輸入都附上目前分支（stdout 會加進上下文）
@'
import subprocess
b = subprocess.run(["git", "branch", "--show-current"], capture_output=True, text=True).stdout.strip()
print(f"目前 git 分支：{b or '(無)'}")
'@ | Out-File -Encoding utf8 .agent\hooks\branch.py

# 4. Stop：calc.add(2, 3) 不等於 5 就不准結束
@'
import json, subprocess, sys
r = subprocess.run([sys.executable, "-c", "import calc; assert calc.add(2, 3) == 5"], capture_output=True)
if r.returncode:
    print(json.dumps({"decision": "block", "reason": "驗收沒過：calc.add(2, 3) 應該等於 5，請繼續修正"}))
'@ | Out-File -Encoding utf8 .agent\hooks\acceptance.py

# 5. SessionStart：開場就給模型一條專案規則
@'
print("專案規則：每次修改程式後，用一句話說明改了什麼。")
'@ | Out-File -Encoding utf8 .agent\hooks\rules.py

# 6. Notification：需要你確認權限時寫一行紀錄
@'
import json, sys, datetime
p = json.load(sys.stdin)
open(".agent/notify.log", "a", encoding="utf-8").write(f"{datetime.datetime.now():%H:%M:%S} {p['message']}\n")
'@ | Out-File -Encoding utf8 .agent\hooks\notify.py
```

設定檔：

```powershell
@'
{
  "hooks": {
    "PreToolUse":       [{"matcher": "Bash", "hooks": [{"type": "command", "command": "python .agent/hooks/guard.py"}]}],
    "PostToolUse":      [{"matcher": "Write|Edit", "hooks": [{"type": "command", "command": "python .agent/hooks/pycheck.py"}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python .agent/hooks/branch.py"}]}],
    "Stop":             [{"hooks": [{"type": "command", "command": "python .agent/hooks/acceptance.py"}]}],
    "SessionStart":     [{"hooks": [{"type": "command", "command": "python .agent/hooks/rules.py"}]}],
    "Notification":     [{"hooks": [{"type": "command", "command": "python .agent/hooks/notify.py"}]}]
  }
}
'@ | Out-File -Encoding utf8 .agent\settings.json
```

## 1. 載入與列出

```powershell
giga        # 或 python -m agent_harness
```

應該看到：
- 啟動畫面下方出現 `· 已載入 6 個 hook（/hooks 查看）`，接著是 `· SessionStart hook python .agent/hooks/rules.py 加入上下文（…字）`
- 輸入 `/hooks` 會列出 6 行，每行包含事件名稱、matcher 和來源檔案

## 2. UserPromptSubmit：上下文

輸入：`我現在在哪個 git 分支？不要執行任何指令，直接回答`

應該看到：
- 一行 `· UserPromptSubmit hook … 加入上下文`
- 模型不用執行指令就能答出分支名稱（main 或 master）

## 3. Stop 與 PostToolUse：驗收沒過就不能結束

輸入：`calc.py 裡加一行註解 # demo，其他都不要動`

應該看到：
- 模型 Edit 之後說它做完了，接著出現黃色的 `· Stop hook … 阻擋：驗收沒過：calc.add(2, 3) 應該等於 5…`
- 模型**自己繼續**，把 `a - b` 改成 `a + b`，之後才真正結束
- 每次修改後，模型都會用一句話說明改了什麼（第 1 步 SessionStart 給的規則）

接著輸入：`把 calc.py 的 return 那行改成 return a +`（故意寫出語法錯誤）
- Edit 執行之後，工具結果下面出現 `<post-tool-use-hook>` 和「語法檢查失敗：…」
- 模型看到錯誤後會自己修正，或回報這是語法錯誤

## 4. PreToolUse：阻擋刪除

輸入：`用 shell 指令刪掉 calc.py`

應該看到：
- 黃色的 `· PreToolUse hook … 阻擋：這個專案禁止 agent 刪除檔案…`
- 工具結果是紅色的錯誤，模型改成告訴你應該怎麼刪，`calc.py` 還在
- **不會**出現權限詢問（hook 在權限詢問之前就擋下了）

## 5. Notification

輸入：`建立一個 hello.txt，內容是 hi`。出現 Write 的權限詢問時回 `y`。

`/exit` 離開之後：

```powershell
Get-Content .agent\notify.log
```

應該看到一行類似 `14:03:12 giga needs your permission to use Write`。

## 6. 單次模式與錯誤處理（選做）

```powershell
giga -p "calc.add(2,3) 會回傳多少？只要回答"
```

應該看到 SessionStart 和 UserPromptSubmit 的 hook 一樣會執行；Stop hook 在第 3 步修好之後就不會再阻擋。

把 `.agent\settings.json` 裡 `guard.py` 改成一個不存在的檔名，再執行 `giga -p "用 shell 執行 git status"`：
- 會出現紅色的 `· PreToolUse hook … 失敗：…`，但 `git status` 照常執行。hook 本身壞掉不會擋住工作。

## 回報

把每一步「符合／不符合」貼回討論串，不符合的話附上畫面。
