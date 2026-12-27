# Editor integration with ACP

[繁體中文](editor-acp.zh-TW.md)

This guide explains how to run Penna as an Agent Client Protocol (ACP) server over JSON-RPC 2.0 `stdio` and connect an editor or client.

## Start the ACP server

Configure at least one model node in `~/.penna/settings.json` before starting a prompt. Then start the ACP server with the `acp` subcommand:

```bash
penna acp
```

The server exchanges line-delimited JSON-RPC 2.0 messages on `stdin` and `stdout`. Diagnostic logs prefixed with `[penna-acp]` go to `stderr`.

## Protocol version and capabilities

Penna implements `ACP_PROTOCOL_VERSION = 1` in `src/penna/cli/acp.py`. In response to `initialize`, it returns this payload:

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

### Supported JSON-RPC methods

The server accepts these client requests and notifications:

- `initialize` negotiates protocol version and capabilities.
- `session/new` creates a session for `cwd` (defaulting to the server working directory), starts configured MCP servers, and returns `sessionId` and `modes`.
- `session/load` resumes an existing session by `sessionId`, replays history as `session/update` notifications, and returns `modes`.
- `session/set_mode` switches the active permission mode (`default`, `acceptEdits`, `auto`, or `plan`) for the session.
- `session/prompt` starts a turn with text, embedded context, or validated base64 `image` blocks and streams updates until returning `stopReason`.
- `session/cancel` cancels an active prompt in the target session.

The server sends these messages to the client:

- `session/update` notifications emit `agent_message_chunk`, `agent_thought_chunk`, `tool_call`, `tool_call_update`, and `plan` updates.
- `session/request_permission` requests forward foreground and background permission prompts to the client.

## Modes, permissions, and stop reasons

### Supported modes

`AGENT_MODES` in `src/penna/cli/acp.py` exposes four modes:

- `default`
- `acceptEdits`
- `auto`
- `plan`

### Permission option mapping

`AcpPermissionBridge` translates client `optionId` selections into Penna `PermissionResult` values.

| Client `optionId` | Penna result |
|---|---|
| `allow_once` | Allows once. |
| `allow_always` | Allows and persists the suggested rule when present. |
| `reject_once` | Denies once. |
| `reject_always` | Denies and remembers the rejection. |
| Cancelled outcome | Denies with a cancellation message. |

### Stop reason mapping

| Penna `stop_reason` | ACP `stopReason` |
|---|---|
| `end_turn` | `end_turn` |
| `max_turns` | `max_turn_requests` |
| `token_budget` | `max_tokens` |
| `interrupted` | `cancelled` |
| `hook_stop` | `refusal` |
| `stop_blocked` | `refusal` |
| `error` | `end_turn` |

## Client configuration example

Configure your ACP editor to spawn `penna acp`. This example configures Zed in `settings.json`:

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

If Penna lives inside a virtual environment or runs through `uv`, set `command` to the absolute path of the `penna` binary. You can also run `uv run penna acp` from your repository root.
