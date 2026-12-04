# Changelog

每個版本一段，最新的在最上面。版本號只定義在 `src/penna/__init__.py`。

每個改到 `src/penna/` 的 commit 都要升一號：執行 `python scripts/bump_version.py "說明"`，它會升版並在這裡加一段。
里程碑用 `--minor` 升中間那一位。啟用 commit 前的檢查：`git config core.hooksPath .githooks`。

## 0.0.3

- 啟動畫面左邊的大 G 換成 penna 的靜態羽毛筆（obsidian 配色）；印不出半格方塊的終端機（例如 cp950）改用 ASCII 版。主色改成羽毛筆配色的天藍 #38bdf8。

## 0.0.2

- 設定資料夾名稱 .penna 與環境變數 PENNA_HOME 只定義在 context/config.py，權限規則直接引用，兩邊不會再對不上。

## 0.0.1

- 改成標準的 Python 專案結構：套件在 `src/penna/`，測試在 `tests/`，根目錄只有一個 `pyproject.toml`。
- 移除 `requirements.txt`，相依套件以 `pyproject.toml` 與 `uv.lock` 為準。
- 套件說明書搬到 `docs/penna-manual.zh-TW.md`。

## 0.0.0

- 專案從 giga（`agent_harness`、`GIGA_Harness`）改名為 penna，版本號重新開始。
- 指令只剩 `penna`；移除 `giga`、`giga-harness` 與 `giga harness`。
- 環境變數 `GIGA_*` 改成 `PENNA_*`；使用者設定資料夾 `~/.giga` 改成 `~/.penna`，不自動搬移舊資料夾。
