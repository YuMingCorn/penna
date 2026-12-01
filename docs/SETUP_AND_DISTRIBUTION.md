# Windows 安裝、打包分發與 IP / API Key 設定指南

本指南說明兩件事：拿到檔案的使用者如何在 Windows 上安裝並設定 IP 或 API key，以及開發者如何把 GIGA_Harness 打包成安裝包或單檔執行檔（`.exe`）交給其他人。

## 一、給使用者：安裝後如何啟動與設定

### 1. 安裝（擇一）

如果你拿到的是 `giga-0.8.0-py3-none-any.whl` 搭配 `scripts\install_windows.ps1`：

1. 開啟 Windows PowerShell。
2. 執行安裝腳本：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1
```

3. 關閉並重開終端機，確認指令可用：

```powershell
giga --version
giga-harness --version
```

如果你拿到的是單檔執行檔 `giga-harness.exe`：

1. 把 `giga-harness.exe` 放進固定資料夾（例如 `C:\Tools\giga\`）。
2. 把該資料夾加進 Windows 環境變數 `Path`。
3. 重開終端機後，直接輸入 `giga-harness` 或 `giga harness`（若複製一份命名為 `giga.exe`）即可啟動。

### 2. 啟動方式

移動到你的專案資料夾後，以下四種啟動方式完全等效：

```powershell
giga harness
giga-harness
giga
giga --tui
```

首次開啟資料夾時會出現工作區信任確認框，輸入 `y` 信任並記住（狀態存於該專案的 `.agent\trust.json`），之後重開不再重複詢問。

### 3. 設定模型 IP、API Key 與模型名稱（三種方法）

#### 方法 A：啟動後直接用 `/settings` 指令（最推薦）

進入互動畫面後直接輸入以下指令，會立即熱切換連線並寫入專案內的 `.agent\settings.local.json`（已被 `.gitignore` 排除，不會進 git）：

```text
/settings ip 192.168.1.50:8080
/settings api-key sk-your-api-key
/settings model your-model-name
```

只輸入 `IP:埠`（例如 `192.168.1.50:8080` 或 `127.0.0.1:11434`）會自動補齊成 `http://192.168.1.50:8080/v1`。輸入 `/settings`（不帶參數）可檢視目前設定，金鑰會自動遮罩顯示。

#### 方法 B：編輯設定檔（適合固定跨專案預設值）

1. 執行初始化指令建立使用者層設定檔 `%USERPROFILE%\.giga\.env`：

```powershell
giga --init
```

2. 用記事本或編輯器開啟 `%USERPROFILE%\.giga\.env`，填入以下三個欄位：

```ini
OPENAI_BASE_URL=http://192.168.1.50:8080/v1
OPENAI_API_KEY=local
AGENT_MODEL=你的模型名稱
AGENT_CONTEXT_TOKENS=131072
```

若要針對單一專案設定，也可直接建立 `<專案目錄>\.agent\settings.local.json`：

```json
{
	"model": {
		"ip": "192.168.1.50",
		"port": 8080,
		"api_key": "local",
		"name": "你的模型名稱",
		"context_tokens": 131072
	}
}
```

#### 方法 C：單次命令列旗標覆蓋（最高優先權）

```powershell
giga harness --base-url http://192.168.1.50:8080/v1 --api-key sk-xxx --model gpt-4o-mini
```

### 4. 設定優先順序

當多處同時設定時，由高到低依序生效：

1. 命令列旗標（`--base-url`、`--api-key`、`--model`）
2. 專案與使用者層 `settings.local.json` / `settings.json`
3. 系統環境變數與 `.env`（專案目錄 `.env` > `%USERPROFILE%\.giga\.env`）
4. 程式預設值（`http://127.0.0.1:8080/v1`、`local`）

---

## 二、給分發者：如何打包交給別人

### 方案 A：跨平台 Wheel 加上 Windows 一鍵腳本（推薦，約 130 KB）

適用對象：目標 Windows 機器已安裝 Python 3.11 以上或 `uv`。

1. 在 repo 根目錄建置 wheel：

```powershell
uv build --package giga --out-dir dist
```

2. 將以下兩個檔案打包成 zip 交給對方：
   - `dist\giga-0.8.0-py3-none-any.whl`
   - `scripts\install_windows.ps1`
3. 對方解壓後執行 `powershell -ExecutionPolicy Bypass -File install_windows.ps1` 即可全域取得 `giga`、`giga-harness` 與 `giga harness`（同時安裝 `prompt_toolkit` 啟用方向鍵選單）。

### 方案 B：免 Python 的 Windows 單檔執行檔（`giga-harness.exe`）

適用對象：目標 Windows 機器完全沒有安裝 Python。

1. 在建置機器的 `.venv` 安裝 PyInstaller 與 `prompt_toolkit`：

```powershell
uv pip install --python .venv\Scripts\python.exe pyinstaller "prompt_toolkit>=3"
```

2. 建置單一 Windows 執行檔（必須附上 `agent_harness/.env.example`，否則 `--init` 會找不到範本）：

```powershell
.venv\Scripts\pyinstaller.exe --onefile --name giga-harness ^
	--add-data "agent_harness\.env.example;agent_harness" ^
	agent_harness\__main__.py
```

3. 建置完成後，產物位於 `dist\giga-harness.exe`。先在本機乾淨目錄做 smoke 驗證：

```powershell
.\dist\giga-harness.exe --version
.\dist\giga-harness.exe --help
```

4. 將 `dist\giga-harness.exe` 交給對方放進 `Path` 目錄即可直接呼叫（若要支援 `giga harness`，可同時複製一份命名為 `giga.exe` 放進同一目錄）。

### 打包前安全檢查

分發前確認產物不含本機金鑰或私有 IP：

```powershell
.venv\Scripts\pytest.exe agent_harness\tests\test_packaging_metadata.py -q
```
