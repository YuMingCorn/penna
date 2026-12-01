# 示範 5：任務系統與子 agent（giga 0.5.0）

驗證：模型用任務清單規劃與追蹤多步驟工作、依賴順序、每 3 輪提醒、TaskCompleted hook，以及派出子 agent 並只拿回報告。
每一步都寫了「應該看到」，跟實際結果不一樣的話，把畫面貼回討論串。

## 0. 準備（PowerShell）

```powershell
mkdir D:\giga-demo5; cd D:\giga-demo5
git init -q
@'
def add(a, b):
    return a - b

def mul(a, b):
    return a + b
'@ | Out-File -Encoding utf8 calc.py
mkdir legacy
1..30 | ForEach-Object { "def f$_():`n    return $_`n" | Out-File -Encoding utf8 "legacy\m$_.py" }
"def secret_helper():`n    return 42`n" | Out-File -Encoding utf8 legacy\m17.py
git add .; git commit -qm init
```

## 1. 用任務規劃多步驟工作

```powershell
giga        # 或 python -m agent_harness
```

輸入：`calc.py 有兩個 bug。請先用任務清單規劃：(1) 寫 test_calc.py (2) 修 add (3) 修 mul (4) 跑測試，其中 2、3 要等 1 完成，4 要等 2 和 3 完成。然後照清單做完。`

應該看到：
- 一連串淡色的 `· 新增任務 ○ #1 …` 到 `#4`，**沒有**權限詢問（任務工具不用確認）
- 開始做某項時出現 `· 任務 ✱ #1 …（lead）`，做完出現綠色的 `· 任務 ✓ #1 …`
- 如果模型想先做 #2，工具結果會是錯誤「任務 #2 還被 #1 擋住，不能開始」，模型會改成先做 #1
- 寫檔、跑 pytest 時照常詢問權限（回 `y` 或 `a`）

做完後輸入 `/tasks`：4 項都是 `✓`。也可以看 `.agent\tasks\default\` 底下的 `1.json`～`4.json`。

## 2. 任務提醒

輸入：`新增一個任務「整理 README」，先不要做。然後連續讀 calc.py、test_calc.py、legacy\m1.py、legacy\m2.py，每次只讀一個檔，最後告訴我總共幾行。`

應該看到：
- 建好任務之後連續讀了 3 個檔，第 3 個 Read 的結果下面出現 `<task-reminder>`，裡面列出還沒完成的「整理 README」（Read 的結果預覽只顯示前幾行，可以在 `/session` 指向的 jsonl 裡確認）
- 模型可能會順便更新那個任務的狀態，或明說會留著不做

## 3. TaskCompleted hook

```powershell
mkdir .agent\hooks -Force
@'
import json, sys, subprocess
p = json.load(sys.stdin)
r = subprocess.run([sys.executable, "-m", "pytest", "-q"], capture_output=True, text=True)
if r.returncode:
    sys.stderr.write("pytest 沒過，任務不能標成完成")
    sys.exit(2)
'@ | Out-File -Encoding utf8 .agent\hooks\done_check.py
@'
{"hooks": {"TaskCompleted": [{"hooks": [{"type": "command", "command": "python .agent/hooks/done_check.py"}]}]}}
'@ | Out-File -Encoding utf8 .agent\settings.json
```

重開 `giga`，輸入：`在 calc.py 加一個 sub(a, b) 函式但故意寫成 a + b，同時在 test_calc.py 加上 sub 的測試，建一個任務追蹤它，做完就把任務標成完成。`

應該看到：
- 模型把任務改成 completed 時，出現黃色的 `· TaskCompleted hook … 阻擋：pytest 沒過，任務不能標成完成`
- 工具結果寫著「任務退回 in_progress」，模型接著修好 sub，再標一次完成，這次就成功了

## 4. 子 agent：只拿回報告

輸入：`派一個子 agent 去 legacy 資料夾找出哪個檔案定義了 secret_helper，以及它回傳什麼。你自己不要讀 legacy 裡的檔案。`

應該看到：
- 洋紅色的 `· 派出子 agent sub1：…`
- 接著是帶 `[sub1]` 前綴的工具呼叫（例如 `⏺ [sub1] Grep(…)`）。子 agent 的思考和文字**不會**即時顯示
- 洋紅色的 `· 子 agent sub1 結束（end_turn，N 輪）：…m17.py…42…`
- lead 根據報告回答 `legacy\m17.py`、回傳 42，lead 自己**沒有**讀 legacy 的檔案
- `.agent\sessions\` 多了一個 `<對話 id>.sub1.jsonl`

## 5. 子 agent 的權限詢問與 plan 模式（選做）

輸入：`派一個子 agent 建立 notes.txt，內容寫 hello`
- 權限詢問的那一行前面有 `[sub1]`，回 `n` 之後子 agent 會回報失敗，lead 再告訴你

輸入 `/mode plan` 之後重複同一句：
- 子 agent 的 Write 直接被紅字拒絕（plan 模式也套用到子 agent），不會出現詢問

## 回報

把每一步「符合／不符合」貼回討論串，不符合的話附上畫面。
