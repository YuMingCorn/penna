# 開發、測試與打包

[English](development.md)

本文件面向參與開發 **penna** 本體的貢獻者。

---

## 開發環境建置

```bash
git clone https://github.com/YuMingCorn/penna.git
cd penna
uv sync --extra test
# 或
pip install -e ".[test]"
```

若需執行 Playwright 瀏覽器測試：

```bash
pip install -e ".[browser,test]"
playwright install chromium
```

---

## 執行檢查與測試

離線測試不需啟動任何模型伺服器。在非 UTF-8 語系的 Windows 終端機執行 `pytest` 前，請先設定 `PYTHONUTF8=1`。

```bash
# 嚴格型別與 ruff 靜態檢查（與 CI 一致）
uv run mypy
uvx ruff check --select F821,F401,F811,F841,F823,B023,B018,B904,B007,I001,RUF022,UP035,TID252 src/penna benchmarks

# 單元、性質測試、證明與架構分層測試
uv run pytest -n auto -m "not e2e and not terminal and not live_llm"

# 零 Mock E2E 測試（真實 penna 行程 + 腳本化 HTTP 模型伺服器）
uv run pytest -n auto tests/e2e -m "not e2e_tui and not terminal"

# 全螢幕互動 TUI E2E 測試（建議較低併發數）
uv run pytest -n 6 tests/e2e -m "e2e_tui or terminal"

# 真實 PTY 終端機測試
uv run pytest -n auto tests/terminal
```

CI（`.github/workflows/ci.yml`）會於 Ubuntu 與 Windows 的 Python 3.11、3.12、3.13 執行完整驗證。

---

## 驗證與架構閘門

- **套件邊界與架構護欄**：`tests/test_architecture_layers.py` 檢查 `src/penna/` 十一個子套件的分層、複雜度／延遲匯入棘輪，並禁止在 `tests/e2e/test_*.py` 使用 mock。
- **性質與證明測試**：Hypothesis 性質測試（`tests/test_props_*.py`）與不變量測試（`tests/test_prove_*.py`）涵蓋權限、密鑰遮罩、WAL 重播、rewind 隔離、壓縮、記憶完整性、plugins 與設定檔。

---

## 實機評測基準

針對任一本機 OpenAI 相容伺服器執行公開基準評測：

```bash
uv run python benchmarks/fetch_datasets.py --core
uv run python benchmarks/run_bench.py \
  --tier 1 \
  --harnesses penna,mcode \
  --base-url http://127.0.0.1:8080/v1 \
  --model <model-id> \
  --timeout 300
```

---

## 打包與發布

建置跨平台純 Python wheel 與原始碼套件：

```bash
uv build --out-dir dist
```

使用 PyInstaller 建置並冒煙測試 Windows 獨立安裝組件（`dist/release/`）：

```bash
uv run --python 3.12 --no-project --with pyinstaller --with . python packaging/build_exe.py
```

推送版本 tag（例如 `v0.8.0`）即自動觸發 `.github/workflows/release.yml`，建置 wheel、sdist 與 Windows / Linux / macOS 單檔執行檔並自動發布至 [GitHub Releases](https://github.com/YuMingCorn/penna/releases)。

---

## 建議程式碼導讀路線

- **由上而下：** `src/penna/cli/__init__.py::main` -> `src/penna/cli/launch.py` -> `src/penna/cli/app.py`（`build`、`run_session`）-> `src/penna/runtime/core/loop.py::TurnRunner` -> `src/penna/model/pool.py`、`src/penna/runtime/core/executor.py`、`src/penna/permission/engine.py`、`src/penna/context/`。
- **由下而上：** `src/penna/utils/` -> `src/penna/utils/events.py` -> `src/penna/context/config.py` -> `src/penna/tools/base.py` -> `src/penna/model/client.py` -> `src/penna/permission/engine.py` -> `src/penna/runtime/core/executor.py` -> `src/penna/runtime/agent/agent.py` -> `src/penna/runtime/core/loop.py` -> `src/penna/cli/`。
