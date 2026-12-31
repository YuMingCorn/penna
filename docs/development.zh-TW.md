# 開發、測試與打包

[English](development.md)

本指南說明貢獻者如何建置本機開發環境、執行驗證閘門與實機評測、建置套件與發布 `penna` 版本。

## 建置開發環境

複製儲存庫並以 `uv` 或 `pip` 安裝測試相依套件：

```bash
git clone https://github.com/YuMingCorn/penna.git
cd penna
uv sync --extra test
# 或使用 pip 安裝
pip install -e ".[test]"
```

若要執行選配的 Playwright 瀏覽器測試，安裝 `browser` 額外相依與 Chromium：

```bash
pip install -e ".[browser,test]"
playwright install chromium
```

### 建置 Web Studio 前端（`web/`）

本機 Web Studio 前端位於 `web/`，採用 TypeScript 5.8、React 19 與 Vite 6。建置前端需要 Node.js。建置產物會直接輸出至 `src/penna/web/static/`，並由 Python 打包與 PyInstaller 收錄為套件資料：

```bash
cd web
npm ci
npm run typecheck   # tsc --noEmit
npm run build       # tsc --noEmit && vite build -> ../src/penna/web/static/
```

進行前端熱重載開發時，在第一個終端啟動 `penna web --no-browser`（監聽 `8765`），並在第二個終端執行 `npm run dev`（監聽 `5173`）。Vite 會將 `/api` 與 `/ws` 代理至 `127.0.0.1:8765`。

## 執行檢查與測試

離線測試不需要啟動模型伺服器。在非 UTF-8 語系的 Windows 終端機執行 `pytest` 前，先設定 `PYTHONUTF8=1`。

```bash
# 與 CI 一致的統一驗證閘門
uv run python scripts/verify.py --tier fast       # Ruff（含 ANN401）、AST 護欄、codemap、mypy-core、mypy-guard-scripts
uv run python scripts/verify.py --tier precommit  # + mypy-cli 上限、決定性啟動預算探針、H1 至 H11 稽核
uv run python scripts/verify.py --tier full       # + 啟動耗時探針、完整稽核、全量離線 pytest
uv run python scripts/verify.py --tighten         # 重建 codemap 並調降 scripts/arch_baseline.json 上限

# 單元、性質、證明與架構分層測試
uv run pytest -n auto -m "not e2e and not terminal and not live_llm"

# 零 Mock E2E 測試（真實 penna 行程與腳本化 HTTP 模型伺服器）
uv run pytest -n auto tests/e2e -m "not e2e_tui and not terminal"

# 全螢幕互動 TUI E2E 測試（建議使用較低併發數）
uv run pytest -n 6 tests/e2e -m "e2e_tui or terminal"

# 真實 PTY 終端機測試
uv run pytest -n auto tests/terminal
```

`.github/workflows/ci.yml` 中的 CI 會在 Ubuntu 與 Windows 上跨 Python 3.11、3.12 與 3.13 執行完整驗證。

## 驗證與架構閘門

- **靜態與型別檢查（`scripts/verify.py`）。** 執行 `ruff`（含禁止函式註記裸 `Any` 的 `ANN401`）與 11 個非 CLI 子套件的 `mypy --strict`。
- **AST 與基線護欄（`scripts/guard.py`）。** 強制檢查 12 個子套件的無循環 DAG、零執行期循環、零裸 `Any`（`quality.bare_any`）、圈複雜度上限 `40`、`scripts/arch_baseline.json` 只降不升上限，以及 `tests/e2e/test_*.py` 與 `tests/terminal/test_*.py` 零 mock 規則。
- **啟動預算與稽核探針。** `scripts/startup_probe.py` 檢查冷啟動模組與記憶體預算。`scripts/harness_audit.py` 驗證 WAL、Trace、TUI 靜止、渲染快取、CI、測試確定性、延遲 barrel、跨 OS 行為、PyInstaller 打包一致性、啟動預載序列化與 KV-Cache／單槽壓縮不變量（H1 至 H11）。
- **性質與證明測試。** Hypothesis 套件（`tests/test_props_*.py`）與不變量測試（`tests/test_prove_*.py`）驗證權限、密鑰遮罩、WAL 重播、rewind 隔離、壓縮、記憶完整性、plugins、Web UI 協定與設定檔。

## 執行發布前實機 Dogfooding

可重複使用的獨立 dogfooding 腳本位於 `scripts/dogfood/`，以零 mock 方式透過本機 loopback OpenAI SSE 伺服器實測真實的 `penna web`、PTY/ConPTY TUI、`penna -p` 與 `ModelPool`。安裝需求與 `--out-dir` 參數請見 [scripts/dogfood/README.md](../scripts/dogfood/README.md)。

```bash
uv run python scripts/dogfood/exam_stress.py      # 決定性 5 情境壓力測試
uv run python scripts/dogfood/dogfood_web.py      # 實機 Playwright Web Studio 驗證（需 browser extra）
uv run python scripts/dogfood/dogfood_tui.py      # 實機 PTY/ConPTY TUI、CLI、溢位校準與 Tier-1 路由
uv run python scripts/dogfood/ui_previews.py      # 獨立 Web + 2x TUI 視覺預覽截圖庫
```

## 執行實機評測基準

針對任一本機 OpenAI 相容伺服器執行確定性基準評測。六大評測軌跡、Harbor 預設組合與三層零污染依賴請見 [評測指南](../benchmarks/README.zh-TW.md)。

```bash
uv run python benchmarks/run_bench.py --list-tracks
uv run python benchmarks/run_bench.py --show-deps
uv run python benchmarks/run_bench.py --track all --profile smoke --dry-run
uv run python benchmarks/run_bench.py \
  --track workspace --tier 1 --trials 3 --metering-proxy \
  --harnesses minimal,penna \
  --base-url http://127.0.0.1:8080/v1 \
  --model <model-id> \
  --timeout 300
```

## 打包與發布

Penna 採用 SemVer `0.x` 版號規則。次版本號（minor）包含新功能或相容性變更，修訂版本號（patch）包含錯誤修正。

建置純 Python wheel 與原始碼套件：

```bash
uv build --out-dir dist
```

依下列步驟發布新版本：

1. 更新 `src/penna/__init__.py` 中的 `__version__`。
2. 在 `CHANGELOG.md` 補上本次發布紀錄。
3. 建立附註 Git 標籤並推送，例如先執行 `git tag -a v0.12.0 -m "v0.12.0"`，再執行 `git push origin v0.12.0`。

推送版本標籤會觸發 `.github/workflows/release.yml`。該流程依 `packaging/penna.spec` 建置 wheel、原始碼套件與 Windows、Linux、macOS 獨立 `onedir` 壓縮檔及 `SHA256SUMS.txt`，並發布至 [GitHub Releases](https://github.com/YuMingCorn/penna/releases)。

若要在自動化流程之外於本機 Windows 建置並冒煙測試 `dist/release/` 套件，執行舊版打包腳本：

```bash
uv run --python 3.12 --no-project --with pyinstaller --with . python packaging/build_exe.py
```

## 程式碼導讀路線

- **由上而下。** 從 `src/penna/cli/__init__.py::main` 開始，依序閱讀 `src/penna/cli/launch.py`、`src/penna/cli/app.py` 與 `src/penna/cli/session_runner.py`（`build` 與 `run_session`）。Web Studio 路徑可閱讀 `src/penna/web/server.py` 與 `src/penna/web/manager.py`。接著進入 `src/penna/runtime/core/loop.py::TurnRunner`、`src/penna/model/pool.py`、`src/penna/runtime/core/executor.py`、`src/penna/permission/engine.py` 與 `src/penna/context/`（`session.py`、`compact.py`、`compact_clearing.py`、`compact_incremental.py` 與 `rehydration.py`）。
- **由下而上。** 從 `src/penna/config/` 與 `src/penna/utils/`（`events.py` 與 `attachments/`）開始。接著閱讀 `src/penna/context/config.py`、`src/penna/tools/base.py`、`src/penna/tools/archive.py`、`src/penna/model/client.py`、`src/penna/permission/engine.py`、`src/penna/runtime/core/executor.py`、`src/penna/runtime/agent/agent.py`、`src/penna/runtime/core/loop.py`、`src/penna/web/` 與 `src/penna/cli/`。
