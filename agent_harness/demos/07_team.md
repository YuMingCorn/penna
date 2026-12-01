# 示範 7：團隊信箱（giga 0.7.0）

驗證：lead 建立長駐的團隊成員、成員之間用信箱溝通、lead 閒置時被信喚醒、關機協定、計畫核准協定、閒置成員自動認領任務。
每一步都寫了「應該看到」，跟實際結果不一樣的話，把畫面貼回討論串。

> 團隊成員和 lead 共用同一個模型與並發上限（`AGENT_MAX_CONCURRENT_MODEL_CALLS`，預設 2）。Strata 若只開 1 個 slot，成員會輪流等模型，速度會比較慢，但結果應該一樣。

## 0. 準備（PowerShell）

```powershell
mkdir D:\giga-demo7; cd D:\giga-demo7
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

## 1. 建立成員，等它回報

輸入：`建立一個團隊成員，名字 tester，角色是測試員。請它為 calc.py 寫 test_calc.py（先不要修 calc.py），跑 pytest，然後用 SendMessage 把失敗的測試名稱回報給你。你自己先不要動手。`

應該看到：
- `⏺ SpawnTeammate(name="tester", …)` 後出現權限詢問 `SpawnTeammate 需要確認：建立團隊成員 tester`，選項**只有** `[y]是 / [n]否`（沒有一律允許）。回 `y`
- 藍色的 `· 建立團隊成員 tester：測試員`，lead 回答後回到 `>` 提示
- 接著出現帶 `[tester]` 前綴的工具呼叫（`⏺ [tester] Write(…)`、`⏺ [tester] Bash(…pytest…)`）。tester 寫檔、跑 pytest 的權限詢問前面也有 `[tester]`，回 `y`
- tester 寄信時出現藍色的 `✉ tester → lead …失敗的測試…`
- **你不用輸入任何東西**，lead 會自己醒來：`· 收到團隊成員的信（1 封），lead 處理中`，接著 lead 告訴你 tester 回報了什麼

輸入 `/team`：`tester  idle  測試員`。
`.agent\sessions\` 多了 `<對話 id>.tester.jsonl`，`.agent\mailboxes\lead.jsonl` 有剛剛那封信。

## 2. 閒置成員自動認領任務

輸入：`用任務清單建立兩個任務：(1) 修好 calc.py 的 add (2) 修好 calc.py 的 mul。你自己不要做，讓 tester 去做。`

應該看到：
- lead 建立兩個任務（`· 新增任務 ○ #1 …`、`#2`），沒有權限詢問
- 幾秒內出現 `· tester 自動認領任務 #1：…` 與 `· [tester] 任務 ✱ #1 …（tester）`，tester 開始修改（權限詢問照常回 `y`）
- 做完 `· [tester] 任務 ✓ #1 …`，接著自動認領 #2。每做完一項 tester 會寄信給 lead，lead 醒來回報
- 最後 `/tasks` 兩項都是 `✓`，owner 是 tester

（如果 lead 自己把任務標成 in_progress 開始做，代表模型沒照指示，tester 就不會認領；把畫面貼回來即可。）

## 3. 關機協定

輸入：`請 tester 關機。`

應該看到：
- `✉ lead → tester [shutdown_request] …`
- `✉ tester → lead [shutdown_response] …`
- 藍色淡色的 `· 團隊成員 tester 已停止：已核准關機`
- lead 醒來確認 tester 已關機；`/team` 顯示 `tester  stopped`

## 4. 計畫核准協定

輸入：`建立一個成員 docs，角色是文件撰寫，require_plan_approval 設成 true。請它為 calc.py 寫一份 README.md。它送計畫來時，你看過覺得合理就核准。`

應該看到：
- 建立 docs（回 `y`）。docs 一開始是 plan 模式：它可以讀 calc.py，但如果它直接嘗試 Write，會被紅字拒絕（plan 模式）
- `✉ docs → lead [plan_approval_request] 計畫：…`，`/team` 顯示 `[等 lead 核准計畫]`
- lead 醒來，回 `✉ lead → docs [plan_approval_response] …`
- docs 接著寫 README.md（這時才出現 Write 的權限詢問，回 `y`），完成後寄信回報

## 5. 上限與限制（選做）

- 連續要求建立 4 個成員：第 4 個的工具結果是錯誤「同時在線最多 3 個成員」
- `/mode plan` 之後要求建立成員：`SpawnTeammate` 直接被拒絕（plan 模式不能建立成員）
- 有成員在線時輸入 `/exit`：顯示 `· 團隊成員 … 已停止：強制停止`，giga 正常結束
- 不想提供團隊功能：`.env` 設定 `AGENT_TEAM=false`，模型就看不到這些工具

## 回報

把每一步「符合／不符合」貼回討論串，不符合的話附上畫面。
