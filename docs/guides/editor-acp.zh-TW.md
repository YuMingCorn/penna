# 編輯器 ACP 整合指南

[English](editor-acp.md)

本指南說明如何透過 JSON-RPC 2.0 `stdio` 將 Penna 作為 Agent Client Protocol（ACP）伺服器執行，並接入編輯器或外部客戶端。

## 啟動 ACP 伺服器

送出第一個提示前，先在 `~/.penna/settings.json` 設定至少一個模型節點。接著執行 `acp` 子指令啟動伺服器：

```bash
penna acp
```

伺服器在 `stdin` 與 `stdout` 上交換逐行分隔的 JSON-RPC 2.0 訊息。帶有 `[penna-acp]` 前綴的診斷紀錄會寫入 `stderr`。

## 協定版本與能力宣告

Penna 於 `src/penna/cli/acp.py` 實作 `ACP_PROTOCOL_VERSION = 1`。回應 `initialize` 時回傳以下結構：

```json
{
	"protocolVersion": 1,
	"agentCapabilities": {
		"loadSession": true,
		"promptCapabilities": {
			"image": true,
			"audio": false,
			"embeddedContext": true
		}
	},
	"agentInfo": {
		"name": "penna",
		"title": "Penna",
		"version": "0.12.0"
	},
	"authMethods": []
}
```

### 支援的 JSON-RPC 方法

伺服器接受以下客戶端請求與通知：

- `initialize` 協商協定版本與能力。
- `session/new` 針對 `cwd`（預設為伺服器工作目錄）建立新工作階段、啟動已設定的 MCP 伺服器，並回傳 `sessionId` 與 `modes`。
- `session/load` 依 `sessionId` 恢復既有工作階段、透過 `session/update` 重播歷史訊息，並回傳 `modes`。
- `session/set_mode` 切換工作階段的作用中權限模式（`default`、`acceptEdits`、`auto` 或 `plan`）。
- `session/prompt` 以文字、內嵌脈絡或經驗證的 base64 `image` 區塊啟動回合，並持續串流更新直到回傳 `stopReason`。
- `session/cancel` 取消目標工作階段進行中的提示。

伺服器會送出以下訊息給客戶端：

- `session/update` 通知推送 `agent_message_chunk`、`agent_thought_chunk`、`tool_call`、`tool_call_update` 與 `plan` 更新。
- `session/request_permission` 請求將前景與背景權限詢問轉送給客戶端。

## 權限模式、審批與停止原因

### 支援的權限模式

`src/penna/cli/acp.py` 的 `AGENT_MODES` 公開四種模式：

- `default`
- `acceptEdits`
- `auto`
- `plan`

### 權限選項對應

`AcpPermissionBridge` 將客戶端回傳的 `optionId` 轉換為 Penna `PermissionResult`。

| 客戶端 `optionId` | Penna 裁決 |
|---|---|
| `allow_once` | 允許本次呼叫。 |
| `allow_always` | 允許並寫入建議規則（若存在）。 |
| `reject_once` | 拒絕本次呼叫。 |
| `reject_always` | 拒絕並記住該拒絕決定。 |
| 取消結果 | 拒絕並附上取消訊息。 |

### 停止原因對應

| Penna `stop_reason` | ACP `stopReason` |
|---|---|
| `end_turn` | `end_turn` |
| `max_turns` | `max_turn_requests` |
| `token_budget` | `max_tokens` |
| `interrupted` | `cancelled` |
| `hook_stop` | `refusal` |
| `stop_blocked` | `refusal` |
| `error` | `end_turn` |

## 客戶端設定範例

設定支援 ACP 的編輯器啟動 `penna acp`。以下為 Zed（`settings.json`）設定範例：

```json
{
	"agent_servers": {
		"Penna": {
			"command": "penna",
			"args": ["acp"]
		}
	}
}
```

若 Penna 安裝於虛擬環境或透過 `uv` 執行，將 `command` 設為 `penna` 執行檔的絕對路徑。你也可以在目標儲存庫根目錄執行 `uv run penna acp`。
