# penna 改名與架構方案（討論稿，2026-12-04）

> **已決定並完成（分支 `feat/penna-rename`，版本 0.0.0 → 0.0.3）：**
> 不搬移 `~/.giga`；不保留任何 `giga` 別名；版本用標準格式，每個改到 `src/penna/` 的 commit 升一號；
> 羽毛筆先只做靜態，動畫與 TUI 參考 Claude Code／Antigravity 後再討論；保留現有歡迎框只換圖示；
> 刪除依賴已刪除 verify-giga 的測試；套件改成標準的 `src/penna/` 結構（第 7 節「不建議現在做」的 src 版面已依你的要求完成）。
> 以下是當時的討論稿原文。

## 目標

把專案從 `giga`／`agent_harness`／`GIGA_Harness` 改名為 **penna**。版本號從 `0.0.00` 重新開始，之後每次修改都更新版本號。品牌素材來自 `docs/penna-ui/`。

## 結論

1. **架構不需要大改。** 現有七個子套件（`runtime`、`model`、`context`、`permission`、`task`、`tools`、`cli`）有分層測試 `test_architecture_layers.py` 守住邊界，目前全數通過。改名應該是純機械式的替換，不在同一步改結構。
2. **建議只加一個小的結構改動：** 把產品名稱、指令名稱、設定資料夾名稱、環境變數名稱集中放在 `penna/__init__.py`，跟 `__version__` 放在一起。現在這些字串散在 110 個檔案裡。
3. **羽毛筆 UI 只先接靜態部分：** 圖示、配色、狀態符號。動畫 spinner（`PennaSpinner`）先不接，原因見第 4 節。

## 1. 現況盤點（實測）

| 舊名字 | 出現範圍 | 用途 |
| --- | --- | --- |
| `agent_harness` | 154 個檔案、1046 行 | Python 匯入名稱與資料夾名稱 |
| `giga`／`GIGA`（不分大小寫） | 110 個檔案、702 行（不含 docs） | 指令名、發行名、環境變數、設定資料夾、說明文字 |
| `GIGA_*` 環境變數 | `GIGA_HOME` 64 處、`GIGA_SHELL` 11 處、`GIGA_BROWSER_PATH` 6 處、`GIGA_LNK_*` 安裝捷徑等 | 使用者設定 |
| `~/.giga` | 使用者層設定資料夾，放 `.env`（API 金鑰）與 `trust.json` | 專案層沒有 `.giga/` 資料夾 |
| `verify-harness/` | 一個資料夾 | 驗證腳本 |

其他事實：

- `permission/bash_policy.py`（已封存）裡沒有任何 `giga` 字樣。改名不需要動它。
- `permission/engine.py` 用 `USER_CONFIG_DIR_NAME = ".giga"` 與 `GIGA_HOME` 的比對來保護放金鑰的資料夾。改名後要同步改，否則保護會失效。
- 目前版本是 `0.10.0`，定義在 `agent_harness/__init__.py`，`pyproject.toml` 從這裡讀。

## 2. 要改名的地方與建議

| # | 項目 | 建議 |
| --- | --- | --- |
| 1 | 顯示名稱與啟動畫面（`GIGA_Harness`、大字 G） | 改成 `penna`，G 換成羽毛筆圖示 |
| 2 | 指令 `giga`、`giga-harness` | 改成 `penna`。`giga-harness` 刪除 |
| 3 | 發行名（兩個 `pyproject.toml`、`uv.lock`、CI 的 `--package giga`、`dist/giga-*.whl`） | 改成 `penna`。根目錄的 `giga-harness-dev` 改成 `penna-dev` |
| 4 | 匯入套件與資料夾 `agent_harness/` | `git mv` 成 `penna/`，連同 `package-dir` 表、coverage 的 `source`、workspace `members`、分層測試裡的 `startswith("agent_harness.")` |
| 5 | `GIGA_*` 環境變數 | 全部改成 `PENNA_*` |
| 6 | `~/.giga` | 改成 `~/.penna`，搬移方式見第 3 節 |
| 7 | `engine.py` 的設定資料夾保護 | 跟著第 5、6 項改，並加測試確認 `~/.penna/.env` 仍受保護 |
| 8 | `install.bat`、`install_windows.ps1`、`GIGA_LNK_*` 捷徑 | 改成 penna。安裝時順便移除舊的 `giga` 工具 |
| 9 | `verify-harness/`、`scripts/`、`.claude/tools/`、兩份 README、`GLOSSARY.md` | 改成 penna。`verify-harness/` 改名為 `verify-penna/` |
| 10 | 本機資料夾 `D:\Projects\agent_harness` | **先不改。** Claude Code 的記憶資料夾是用這個路徑命名的，改了會讓記憶對不上。要改可以之後另外處理 |

注意：不是每個 `harness` 都是產品名。例如 `scripts/eval_closeness.py` 裡「harness（5 題）」是評測題組的類別名稱，`model/dialect.py` 裡的 `giga` 才是產品名。所以不做全域盲目取代，而是用一份對照表加上逐條檢查（見第 6 節）。

## 3. 需要你決定的事

### 3.1 舊的 `~/.giga` 怎麼處理

- **A（建議）：第一次啟動時自動搬。** `~/.penna` 不存在而 `~/.giga` 存在時，把整個資料夾改名為 `~/.penna`，並印一行提示。若使用者有設 `GIGA_HOME`，提示他改成 `PENNA_HOME`。用「改名」而不是「複製」，舊位置就不會留下一份失去保護的金鑰。
- B：不搬。隊友自己跑 `penna setup`，再手動把 `.env` 複製過去。程式最簡單，但舊的 `~/.giga/.env` 會留在原地，而且不再受權限規則保護。

### 3.2 要不要保留 `giga` 指令當別名

- **建議不保留。** 這是個人工具，版本號也重新開始，乾淨切換最清楚。安裝腳本會先移除舊的 `giga`。
- 保留的話，要決定保留多久，並在使用 `giga` 時印出改名提示。

### 3.3 版本號格式

實測：Python 的版本標準（PEP 440）會把 `0.0.00` 正規化成 `0.0.0`，`0.0.01` 變成 `0.0.1`。所以 wheel 檔名與套件資訊會顯示 `0.0.1`，跟 `0.0.01` 對不上。

- **A（建議）：用標準格式 `0.0.0`、`0.0.1`、`0.0.2`……** 所有地方顯示都一致。
- B：保留兩位數顯示 `0.0.00`、`0.0.01`。`penna --version` 與啟動畫面顯示兩位數，但 wheel 與 `pip` 顯示 `0.0.1`。

另外兩件要定的事：

- **「一次修改」怎麼算。** 建議：每個改到 `penna/` 程式碼的 commit 都升一號；只改 docs 的 commit 不升。
- **升到 `0.0.99` 之後。** `0.0.100` 在標準裡是合法的，也可以改升成 `0.1.0`。建議由你在重要里程碑時手動升中間那一位，其餘都升最後一位。

### 3.4 羽毛筆動畫要不要接

`PennaSpinner` 用一條背景執行緒加上 Rich 的 `Live` 來重畫畫面。目前的 CLI 由 prompt_toolkit 管理終端機輸入，`cli/` 裡沒有用到 `Live`。兩者同時寫終端機，容易互相蓋掉畫面，打斷現有的中斷與插話（steering）功能。

- **建議第一步不接。** 先只換靜態圖示、配色、狀態符號。動畫之後另開一步，先做原型確認不會跟 prompt_toolkit 衝突。

### 3.5 啟動畫面版面

`penna_ui.py` 的 `render_header()` 是無框線的新版面。我們先前定的原則是「照 Claude Code 的版面」，現在的啟動畫面是 Claude Code 風格的歡迎框。

- **建議保留現有歡迎框，只把左邊的 G 換成羽毛筆、標題換成 penna。**
- 若你想要 `render_header()` 的無框線版面，請明說，這會偏離「照 Claude Code」的原則。

### 3.6 依賴已刪除資料夾的測試

測試基準（2026-12-04 實測）：**2919 通過、3 略過、10 失敗、8 錯誤。** 這 18 個失敗與錯誤全部來自 4 個測試檔：`test_engine_env.py`、`test_env_template.py`、`test_eval_closeness.py`、`test_eval_compare.py`。它們都會讀 `.agent/skills/verify-giga/`，而這個資料夾已被你刪除。

- **建議：** 刪掉這些測試裡依賴該資料夾的測試案例，讓基準回到全數通過，再開始改名。否則改名後很難分辨失敗是改名造成的，還是原本就壞的。
- 若 verify-giga 會以 verify-penna 的名字回來，請告訴我放在哪裡，我改成指向新位置。

## 4. 羽毛筆 UI 怎麼接進程式

- **放的位置：** `penna/cli/quill.py`。`docs/` 不會被打包進 wheel，所以執行時不能從 `docs/penna-ui/` 讀檔。分層測試也只允許套件根目錄有 `__init__.py` 與 `__main__.py`，而圖示屬於畫面層，放在 `cli/` 下符合分層規則。
- **只留一份素材來源：** 羽毛筆的圖案現在有三份（`penna_ui.py` 的字元格、`penna_sprites.json`、`penna_skin.yaml`）。專案相依套件裡沒有 YAML 解析器。建議以 `penna_ui.py` 的字元格與配色為唯一來源，搬進 `quill.py`。`docs/penna-ui/` 保留作設計原稿，不在執行時讀取。
- **只搬需要的部分：** 第一步只搬 obsidian 配色、8 列與 6 列的靜態圖案（idle 狀態）、狀態符號。其他三種主題與 `/theme` 指令之後再說。
- **舊終端機的降級：** 實測 cp950（舊版 cmd 的編碼）印不出 `▀`、`✒`、`◈`、`✦`、`✖`、`❯`、`⎿`。`banner.py` 已經有「印不出就改用 ASCII 圖」的機制，羽毛筆沿用這個機制，另外準備一個 ASCII 版本。
- **主色：** 現在的主色是 `#3b82f6`（藍），`test_banner.py` 固定檢查這個值。建議換成羽毛筆配色裡的 ink `#38bdf8`（同色系的天藍），並更新測試。也可以改用金色 `#facc15`，由你決定。

## 5. 版本號規則怎麼落實

只靠「記得升」很容易漏。建議用工具與測試落實：

- `CHANGELOG.md`：每個版本一段，寫這次改了什麼。
- `scripts/bump_version.py`：升版本號並在 `CHANGELOG.md` 開一段新的。
- 一個測試：`CHANGELOG.md` 最上面的版本必須等於 `penna.__version__`。忘了升版或忘了寫紀錄，測試就會失敗。

## 6. 執行順序（你同意後才開始）

每一步結束都跑完整測試，通過數必須等於基準。每一步各自升一個版本號。

| 步驟 | 內容 | 版本 |
| --- | --- | --- |
| 0 | 處理 3.6 的 18 個失敗與錯誤，讓基準全數通過 | — |
| 1 | 機械式改名：寫一支改名腳本 `scripts/rename_to_penna.py`，內含舊名對新名的對照表；`git mv agent_harness penna`；重新產生 `uv.lock`；最後用一個 grep 檢查確認沒有殘留的舊名（白名單只有 CHANGELOG 與搬移程式碼） | 0.0.0 |
| 2 | 版本規則工具（第 5 節）與身分常數集中到 `penna/__init__.py` | 0.0.1 |
| 3 | `~/.giga` 搬移與設定資料夾保護測試 | 0.0.2 |
| 4 | 啟動畫面換成羽毛筆（靜態、含 ASCII 降級） | 0.0.3 |
| 5 | README、GLOSSARY、安裝腳本說明文字整理，用 `penna --version`、`penna --init` 在乾淨的 venv 實際安裝驗證 | 0.0.4 |

第 1 步是單一個純機械式的 commit，方便審查：差異只會是名字，不會有邏輯改動。

## 7. 不建議現在做的事

- **改成 `src/penna/` 版面、把測試移出套件。** 現在「資料夾本身就是套件、`pyproject.toml` 放在套件裡」的做法確實少見，但它能運作，而且跟改名同時做會讓第 1 步的差異混入結構改動，難以審查。若要做，等改名穩定後另外一步。
- **接上動畫 spinner 與多主題。** 理由見 3.4。
