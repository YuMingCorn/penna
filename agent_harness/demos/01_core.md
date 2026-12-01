# 示範 1：核心迴圈（Strata 上的 Qwen）

驗證這一階段的五件事：思考內容串流、工具呼叫、權限詢問、plan 模式、背景工作，加上對話接續。
每一步都寫了「應該看到」，跟實際結果不同就把畫面貼回討論串。

## 0. 準備

```bash
# 在 Strata 的 repo 裡，context 與 .env 的 AGENT_CONTEXT_TOKENS 一致（目前 256000）
./setup.sh --context 256000

# 安裝 giga（步驟見 agent_harness/README.md，Windows 也適用）
cd agent_harness && pipx install . && giga --init
# 編輯 ~/.giga/.env，確認 OPENAI_BASE_URL 指向 Strata

# 做一個拋棄式的示範目錄
mkdir -p /tmp/harness-demo && cd /tmp/harness-demo
printf 'def add(a, b):\n    return a - b\n' > calc.py
git init -q && git add . && git commit -qm init
```

之後的指令都在 `/tmp/harness-demo` 執行（Windows 換成任一個空資料夾即可）。

## 1. 單次執行：思考與唯讀工具

```bash
giga -p "calc.py 的 add 函式有什麼問題？只要回答，不要修改。"
```

應該看到：
- 淡色斜體、以 ✻ 開頭的思考內容（Qwen 的 reasoning_content 或 `<think>` 區塊）
- `⏺ Read(calc.py)` 和 `⎿` 開頭的結果預覽，**沒有**權限詢問（工作區內的讀取預設放行）
- 最後指出 `a - b` 應為 `a + b`

## 2. 互動模式：修改檔案要確認

```bash
giga
```

輸入：`修好 calc.py 的 bug`

應該看到：
- `⏺ Edit(...)` 之後出現黃色的 `? Edit 需要確認：修改檔案`
- 提示 `允許？ [y]是 / [a]一律允許 / [n]否（可接理由）`（Edit 的一律允許只在本次對話有效）
  - 先輸入 `n 先不要改，告訴我你打算怎麼改` → 模型收到理由並改用文字說明
  - 再輸入 `照你說的改`，這次回 `y` → 檔案被修改

接著輸入：`跑 python -c "import calc; print(calc.add(2,3))" 驗證`
- 應該看到 Bash 的權限詢問（非唯讀指令），回 `y` 後輸出 `5`

## 3. plan 模式

在同一個互動畫面輸入 `/mode plan`，然後：`在 calc.py 加一個 sub 函式`

應該看到：
- 模型讀檔後嘗試 Write/Edit 時出現紅色 `· 已拒絕 Edit：plan 模式只允許唯讀操作…`
- 模型改成提出計畫而不是修改；`git diff` 只會有第 2 步的修改

輸入 `/mode default` 恢復。

## 4. 背景工作

輸入：`在背景執行 sleep 5 && echo 背景完成，然後告訴我你啟動了什麼`

應該看到：
- `⏺ Bash(...)` 的參數包含 `run_in_background`，權限詢問回 `y`
- 結果是 `Started background job bg_1…`，模型立刻回覆
- 等 5 秒以上再輸入任何話（例如 `背景那個好了嗎`），畫面先出現 `· 背景工作 bg_1 結束（exit 0）`，模型回覆提到「背景完成」

## 5. 對話接續

輸入 `/session` 記下檔名，`/exit` 離開，然後：

```bash
giga --continue
```

輸入：`我們剛才修了哪個函式？`
應該看到：啟動訊息顯示「接續，N 則訊息」，模型答出 `add`。

## 6. 權限規則（選做）

```bash
mkdir -p .agent && cat > .agent/settings.json <<'JSON'
{"permissions": {"allow": ["Bash(python -c:*)"], "deny": ["Bash(git push:*)"]}}
JSON
giga -p "執行 python -c 'print(1+1)'，然後執行 git push"
```

應該看到：`python -c` 直接執行不詢問；`git push` 被紅字拒絕（命中 deny 規則）。

## 回報

把每一步「符合 / 不符合」和不符合時的畫面貼回討論串即可。
