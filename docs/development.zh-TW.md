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

### Web Studio 前端建置（`web/`）

本機 Web Studio 前端原始碼位於 `web/`（TypeScript 5.8、React 19、Vite 6）。建置前端需要 Node.js，產物會直接輸出至 `src/penna/web/static/`，由 Python wheel 打包與 PyInstaller 一併收錄：

```bash
cd web
npm ci
npm run typecheck   # tsc --noEmit
npm run build       # tsc --noEmit && vite build -> ../src/penna/web/static/
```

進行前端熱重載開發時，在第一個終端啟動 `penna web --no-browser`（監聽 `8765`），在第二個終端執行 `npm run dev`（監聽 `5173`）。Vite 會將 `/api` 與 `/ws` 反向代理至 `127.0.0.1:8765`。

---

## 執行檢查與測試

離線測試不需啟動任何模型伺服器。在非 UTF-8 語系的 Windows 終端機執行 `pytest` 前，請先設定 `PYTHONUTF8=1`。

```bash
# 統一驗證閘門入口（與 CI 一致）
uv run python scripts/verify.py --tier fast       # Ruff（含 ANN401）、AST 護欄、codemap、mypy-core、mypy-guard-scripts
uv run python scripts/verify.py --tier precommit  # + mypy-cli 棘輪、決定性啟動預算探針、H1 至 H8 稽核
uv run python scripts/verify.py --tier full       # + 啟動耗時探針、完整稽核、全量離線 pytest
uv run python scripts/verify.py --tighten         # 重建 codemap 並單調收緊 scripts/arch_baseline.json 上限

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

- **統一靜態與分層護欄。** `scripts/verify.py` 串接 `ruff`（含禁止函式裸 `Any` 的 `ANN401`）、`scripts/guard.py`（檢查十二個子套件無循環 DAG、零執行期模組循環、零容忍裸 `Any` 紅線 `quality.bare_any`、圈複雜度上限 `<= 40`、`scripts/arch_baseline.json` 單調棘輪，以及 `tests/e2e/test_*.py` 與 `tests/terminal/test_*.py` 零 mock 規則）、十一個非 CLI 子套件的 `mypy --strict`、`scripts/startup_probe.py` 冷啟動預算與 `scripts/harness_audit.py`（H1 至 H8 的 WAL、Trace、TUI、渲染快取、CI、延遲 barrel 與跨 OS 決定性檢查）。
- **性質與證明測試。** Hypothesis 性質測試（`tests/test_props_*.py`）與不變量測試（`tests/test_prove_*.py`）涵蓋權限、密鑰遮罩、WAL 重播、rewind 隔離、壓縮、記憶完整性、plugins、Web UI 協定不變量與設定檔。

---

## 實機評測基準

針對任一本機 OpenAI 相容伺服器執行確定性基準評測（六大軌跡、三種測試規模、Harbor 預設組合與三層零污染依賴請見 [benchmarks/README.zh-TW.md](../benchmarks/README.zh-TW.md)）：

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

---

## 打包與發布

Penna 採用 SemVer `0.x` 版號規則：次版本號（minor）包含新功能或相容性變更，修訂版本號（patch）包含錯誤修正。

建置跨平台純 Python wheel 與原始碼套件：

```bash
uv build --out-dir dist
```

發布流程：

1. 更新 `src/penna/__init__.py` 的 `__version__`。
2. 在 `CHANGELOG.md` 補上本次發布紀錄。
3. 建立附註標籤（annotated tag）並推送（例如 `git tag -a v0.10.0 -m "v0.10.0"` 後執行 `git push origin v0.10.0`）。

推送版本 tag（例如 `v0.10.0`）會觸發 `.github/workflows/release.yml`，由 `packaging/penna.spec` 建置 wheel、sdist 與 Windows、Linux、macOS 獨立執行檔套件（`onedir` 壓縮檔與 `SHA256SUMS.txt`）並發布至 [GitHub Releases](https://github.com/YuMingCorn/penna/releases)。

舊版僅供本機 Windows 使用的打包腳本（與 `.github/workflows/release.yml` 分離）：

```bash
uv run --python 3.12 --no-project --with pyinstaller --with . python packaging/build_exe.py
```

`packaging/build_exe.py` 僅用於在本機 Windows 建置與冒煙測試 `dist/release/` 套件，自動化發布流程不會呼叫它。

---

## 建議程式碼導讀路線

- **由上而下。** 從 `src/penna/cli/__init__.py::main` 開始，接著閱讀 `src/penna/cli/launch.py`、`src/penna/cli/app.py`、`src/penna/cli/session_runner.py`（`build`、`run_session`）、Web 路徑的 `src/penna/web/server.py` 與 `src/penna/web/manager.py`，再進入 `src/penna/runtime/core/loop.py::TurnRunner`、`src/penna/model/pool.py`、`src/penna/runtime/core/executor.py`、`src/penna/permission/engine.py` 與 `src/penna/context/`（`session.py`、`compact.py`、`compact_clearing.py`、`rehydration.py`）。
- **由下而上。** 從 `src/penna/config/` 與 `src/penna/utils/`（`events.py`、`attachments.py`）開始，接著閱讀 `src/penna/context/config.py`、`src/penna/tools/base.py` 與 `src/penna/tools/archive.py`、`src/penna/model/client.py`、`src/penna/permission/engine.py`、`src/penna/runtime/core/executor.py`、`src/penna/runtime/agent/agent.py`、`src/penna/runtime/core/loop.py`、`src/penna/web/` 與 `src/penna/cli/`。
