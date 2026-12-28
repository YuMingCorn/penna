# Lifecycle Hooks 與 OS 沙盒指南

[English](hooks-and-sandbox.md)

本指南說明如何設定決定性 Lifecycle Hooks，以及如何啟用作業系統層級行程沙盒與本機網域白名單代理。

## 設定 Lifecycle Hooks

Lifecycle Hooks 在模型迴圈之外的 13 個固定事件點執行。所有事件皆由 `src/penna/runtime/core/hooks.py` 的 `HookDispatcher` 分派。

### 支援的 Hook 事件

| 事件 | 比對欄位 | 可阻斷 | 行為 |
|---|---|---|---|
| `before_tool` | `tool_name` | 是 | 於權限評估前執行。可拒絕、覆寫裁決（`allow`、`deny` 或 `ask`）、改寫參數（`updatedInput`）、附加脈絡或中止批次（`continue: false`）。 |
| `after_tool` | `tool_name` | 否 | 於每次工具執行後觸發。可附加回饋，或回傳 `updatedOutput`（僅套用於 `mcp__` 工具）。 |
| `after_edit` | `tool_name` | 否 | 於編輯工具（`kind == "edit"`）成功後觸發，適合執行格式化器或 linter。 |
| `on_stop` | 無 | 是 | 於主代理或子代理準備停止時觸發。阻斷時會將 `reason` 餵回模型繼續執行，上限為 `max_stop_continuations`。 |
| `on_error` | `tool_name` | 否 | 於工具錯誤（`source="tool"`）或致命模型與迴圈錯誤（`source="model"`）時觸發。 |
| `on_permission_denied` | `tool_name` | 否 | 通知型 Hook，於權限檢查拒絕工具呼叫時觸發。 |
| `session_start` | `source` | 否 | 於 `startup`、`resume` 或 `clear` 時執行。回傳的 `additionalContext` 會注入一次 `<session-start-hook>`。 |
| `session_end` | `reason` | 否 | 通知型 Hook，於結束或切換工作階段（`exit`、`clear` 或 `other`）前執行。 |
| `user_prompt_submit` | 無 | 是 | 於主代理將使用者輸入送往模型前執行。阻斷時捨棄該輸入並以 `hook_stop` 結束。 |
| `subagent_start` | `agent_type` | 否 | 通知型 Hook，於子代理啟動前觸發。 |
| `subagent_stop` | `agent_type` | 否 | 通知型 Hook，於子代理結束後觸發。 |
| `before_compact` | `trigger` | 否 | 通知型 Hook，每次脈絡壓縮（`manual` 或 `auto`）前觸發一次。 |
| `after_compact` | `trigger` | 否 | 通知型 Hook，壓縮完成後觸發並附帶 `tokens_before` 與 `tokens_after`。 |

比對器採用完整字串正規表達式比對（`re.fullmatch`）。空字串或 `"*"` 會比對所有值。

### 處理器類型

| 類型 | 必填欄位 | 逾時上限 | 行為 |
|---|---|---|---|
| `command` | `command` | `600` 秒 | 於作用中沙盒策略內啟動 shell 指令，並從 `stdin` 傳入 payload JSON。 |
| `http` | `url` | `600` 秒 | 發送夾帶 payload JSON 的 HTTP `POST`。選填 `headers` 必須是 JSON 物件。 |
| `prompt` | `prompt` | `60` 秒 | 執行單次 LLM 判斷呼叫，回傳 `{"ok": true}` 或 `{"ok": false, "reason": "..."}`。預設停用，須於 `~/.penna/settings.json` 設定 `llm_judges_enabled: true`。 |
| `python` | 無 | `600` 秒 | 僅供內部 API 使用（`HookDispatcher.add`），不可從 `settings.json` 載入。 |

預設逾時為 `60` 秒（`HOOK_DEFAULT_TIMEOUT_S`）。每個事件最多可註冊 `16` 個 Hook（`MAX_HOOKS_PER_EVENT`）。同一事件命中的 Hook 會平行執行，並依註冊順序合併結果。

### Settings JSON 格式

將 Hooks 寫入 `~/.penna/settings.json`、`.penna/settings.json` 或 `.penna/settings.local.json`：

```json
{
	"hooks": {
		"before_tool": [
			{
				"matcher": "Bash|Edit",
				"hooks": [
					{
						"type": "command",
						"command": "python3 scripts/check_tool.py",
						"timeout": 30
					}
				]
			}
		],
		"after_edit": [
			{
				"matcher": "Edit|Write",
				"hooks": [
					{
						"type": "command",
						"command": "ruff check .",
						"timeout": 60
					}
				]
			}
		]
	}
}
```

### 結束碼與回傳欄位

`command` Hook 依以下規則解讀結束碼：

- 結束碼 `0` 會在 `stdout` 以 `{` 開頭時，將其解析為 JSON 物件。
- 結束碼 `2` 會阻斷事件，並以 `stderr` 作為原因。
- 其他非零結束碼或逾時會記錄為非阻斷錯誤。

對於 `http` Hook，`2xx` 回應內文遵循與 `command` `stdout` 相同的 JSON 解析規則。其他 HTTP 狀態碼會記錄為非阻斷錯誤。

支援的 JSON 回傳欄位包含 `continue`（`false` 時以 `stopReason` 停止執行）、`decision`（於 `before_tool` 支援 `"block"` 或 `"approve"`）、`reason`、`updatedInput`、`updatedOutput`（僅限 `after_tool` 的 `mcp__` 工具）與 `hookSpecificOutput`。在 `hookSpecificOutput` 內，Penna 會讀取 `permissionDecision`、`permissionDecisionReason`、`additionalContext`、`updatedInput` 與 `updatedOutput`。

### 信任閘門

- 專案層 `.penna/settings.json` 的 Hooks 會保持略過，直到你以 `/trust` 或 `--trust` 信任工作區。
- 在未信任工作區接續工作階段時，Penna 會從 Session WAL 重播記錄的 `permission_mode`（`src/penna/context/session_mode.py`），自動將免詢問模式降級限制，並在 TUI 顯示信任降級通知、在 Web Studio 顯示 `TrustDowngradeBanner`，引導你透過 `/trust` 管理。
- `prompt` Hook 預設停用，須於使用者層 `~/.penna/settings.json` 設定 `llm_judges_enabled: true`。停用或無可用模型時，`before_tool` 與 `user_prompt_submit` 採 fail-closed 阻斷。
- 執行 `/hooks` 檢視已啟用的 Hooks 與載入錯誤。

## 設定 OS 沙盒

Penna 透過 `src/penna/sandbox/sandbox.py` 的 `SandboxPolicy` 與 `detect_sandbox_status()` 包裝 shell 與 `command` Hook 執行環境。

### 後端與隔離層級

| 後端設定 | 平台 | 隔離等級 | 網路隔離 | 說明 |
|---|---|---|---|---|
| `bwrap` | Linux | `hard` | 是 | 原生 bubblewrap namespace 隔離，無條件啟用 `--unshare-net` 並透過 `0600` `AF_UNIX` 代理橋接。 |
| `seatbelt` | macOS | `hard` | 是 | 原生 `sandbox-exec` Seatbelt 設定檔隔離。 |
| `docker` | Linux、macOS、Windows | `hard` | 是 | 於指定 Docker 映像內執行指令。 |
| `wsl` | Windows | `hard` | 是 | 在 WSL 內呼叫 bubblewrap。 |
| `mxc` | Windows | `hard` | 是 | 已安裝 `mxc` 時使用的原生 Microsoft Execution Containers 隔離。 |
| `windows_job` | Windows | `soft` | 否 | 原生 Windows Job Object 僅限制行程樹與資源。需要硬隔離時請改用 `mxc`、`docker` 或 `wsl`。 |
| `none` | 全部 | `none` | 否 | 停用 OS 沙盒。 |
| `auto` | 全部 | 自動 | 視後端而定 | Linux 選 `bwrap`、macOS 選 `seatbelt`、Windows 優先選 `mxc` 再退回 `windows_job`。 |

遠端 SSH 工作階段（`--ssh`）回報 `none (remote-ssh)`，因為 Penna 不在遠端安裝沙盒。本機權限檢查仍照常執行。

工作區內預設受保護路徑為 `.git`、`.penna` 與 `.env`（含同層 `.env.*`）。

### 沙盒設定鍵

於 `~/.penna/settings.json` 或透過 `penna config set` 設定以下鍵值。這些鍵值皆須重啟生效。

| 設定鍵 | 型別 | 預設與選項 | 行為 |
|---|---|---|---|
| `sandbox_backend` | `str` | `auto`、`bwrap`、`seatbelt`、`docker`、`wsl`、`mxc`、`windows_job`、`none` | 選擇沙盒後端。 |
| `sandbox_allow_network` | `bool` | `false` | 設為 `false` 時，阻斷沙盒指令的直接對外連線。 |
| `sandbox_allowed_domains` | `str` | 空字串 | 以逗號分隔的網域白名單，由本機代理強制執行（支援精確主機、子網域與 `*.example.com`）。 |
| `sandbox_docker_image` | `str` | `alpine:latest` | 當 `sandbox_backend` 為 `docker` 時使用的映像名稱。 |
| `sandbox_wsl_distro` | `str` | 空字串 | 當 `sandbox_backend` 為 `wsl` 時使用的發行版名稱（留空則使用預設發行版）。 |

### 網域白名單代理

設定 `sandbox_allowed_domains` 後，Penna 會在迴路介面（`127.0.0.1`）啟動 `SandboxAllowlistProxy`（`src/penna/sandbox/proxy.py`），並將 `HTTP_PROXY`、`HTTPS_PROXY` 與 `ALL_PROXY`（大小寫皆含）注入子行程環境。

代理強制執行兩項防護規則：

- 僅放行目的地主機符合 `sandbox_allowed_domains` 的 HTTP 與 HTTPS `CONNECT` 請求。
- 拒絕迴路位址、私有網段、link-local、保留位址、多播、未指定位址、CGNAT（`100.64.0.0/10`）與雲端中繼資料 IP（`169.254.169.254`、`100.100.100.200` 與 `fd00:ec2::254`）。
