# 示範 09：互動輸入層與選單（Interactive CLI）

驗證：在 TTY 終端機啟動 `giga` 時，斜線指令補全、方向鍵選擇選單（權限詢問、`/menu`、`/mode`、`/resume`、`/language`、`/compact`）都能正常運作；未安裝 `prompt_toolkit` 或在非 TTY / `-p` 模式下會安全降級，行為與原本完全一致。

> 需要互動終端機並安裝 `prompt_toolkit` 才能看到方向鍵選單與補全；未安裝時啟動會看到一行淡色提示 `· 互動選單未啟用（未安裝 prompt_toolkit）` 並自動降級成文字輸入。

## 0. 準備（PowerShell）

```powershell
mkdir D:\giga-demo09; cd D:\giga-demo09
git init -q
"print('hello')`n" | Out-File -Encoding utf8 app.py
git add .; git commit -qm init
```

若要體驗方向鍵選單與補全，確認虛擬環境已安裝 `prompt_toolkit`：

```powershell
pip install prompt_toolkit
```

## 1. 斜線指令補全與 `/menu`

```powershell
giga
```

1. 在 `>` 提示後輸入 `/m`：
   - 應該看到補全清單出現 `/menu`、`/mode`、`/model`，附帶各指令說明。
   - 按 Tab 或方向鍵選取 `/menu` 後按 Enter。
2. 進入 `/menu` 選單：
   - 應該看到依群組（`[一般]`、`[規劃]`、`[資訊]`、`[對話]`、`[權限]`、`[設定]`）排列的指令清單。
   - 用 `↑` / `↓` 選取 `/status` 按 Enter，直接印出目前狀態。

## 2. 互動參數選擇器（`/mode`、`/resume`、`/language`、`/compact`）

1. 輸入 `/mode`（不帶參數）：
   - 應該出現六種權限模式選單，預設停在目前模式。
   - 選取 `acceptEdits` 按 Enter，顯示 `權限模式：acceptEdits`。
2. 輸入 `/language`（不帶參數）：
   - 應該出現常用語言選項與「自訂」。
   - 選取「繁體中文」或「自訂」輸入語言，確認下一輪生效。
3. 先聊一句後輸入 `/new`，再輸入 `/resume`（不帶參數）：
   - 應該列出最近對話存檔（附時間與檔案大小），選取舊對話即可切換回去。
4. 在有訊息的對話輸入 `/compact`（不帶參數）：
   - 應該出現預設壓縮與常用壓縮指示選項，挑選後立刻執行壓縮。

## 3. 權限詢問選單與自由文字理由

切回預設模式（`/mode default`），請模型執行一個需要確認的指令，例如：

`請用 Bash 印出目前資料夾的檔案列表`

應該看到：
- 出現 `[y] 允許`、`[a] 一律允許 (...)`、`[n] 拒絕 — 可輸入 n <理由>` 選項。
- 按 `↑` / `↓` 與 Enter 可直接選擇，或按 `:` 進入自由輸入模式輸入 `n 先不要跑` 附上拒絕理由。

## 4. 非 TTY 與 `-p` 行為不變

```powershell
echo "/mode" | giga
giga -p "簡短介紹 app.py"
```

應該看到：
- 不啟動 `prompt_toolkit` 選單、不印降級提示。
- `echo "/mode" | giga` 直接印出六種模式表格並結束，不卡住等待互動選擇。
- `giga -p` 與原本行為 100% 相同。
