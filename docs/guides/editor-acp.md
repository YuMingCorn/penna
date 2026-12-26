# Editor integration with ACP

[繁體中文](editor-acp.zh-TW.md)

This guide explains how to run Penna as an Agent Client Protocol (ACP) server over JSON-RPC 2.0 `stdio` and connect an editor or client.

## Start the ACP server

Launch Penna with the `acp` subcommand:

```bash
penna acp
```

The server speaks line-delimited JSON-RPC 2.0 on `stdin` and `stdout`, and writes diagnostic logs prefixed with `[penna-acp]` to `stderr`. Make sure you have at least one configured model node in `~/.penna/settings.json` before starting a prompt.

## Protocol version and capabilities

Penna implements `ACP_PROTOCOL_VERSION = 1` in `src/penna/cli/acp.py`. In response to `initialize`, it returns:

```json
{
	"protocolVersion": 1,
	"agentCapabilities": {
		"loadSession": true,
		"promptCapabilities": {
			"image": false,
			"audio": false,
			"embeddedContext": true
		}
	},
	"agentInfo": {
		"name": "penna",
		"title": "Penna",
		"version": "0.10.0"
	},
	"authMethods": []
}
```

### Supported JSON-RPC methods

Client-to-server requests and notifications:

- `initialize`: negotiates protocol version and capabilities.
- `session/new`: creates a new session for `cwd` (defaults to the server working directory), begins the session, starts configured MCP servers, and returns `sessionId` and `modes`.
- `session/load`: resumes an existing session by `sessionId`, replays history as `session/update` notifications, and returns `modes`.
- `session/prompt`: starts a turn and streams updates until returning `stopReason`.
- `session/cancel`: cancels an active prompt in the given session.

Server-to-client messages:

- `session/update` notifications: emits `agent_message_chunk`, `agent_thought_chunk`, `tool_call`, `tool_call_update`, and `plan` updates.
- `session/request_permission` requests: forwards foreground and background permission prompts to the client.

## Modes, permissions, and stop reasons

### Supported modes

`AGENT_MODES` in `src/penna/cli/acp.py` exposes four modes:

- `default`
- `acceptEdits`
- `auto`
- `plan`

### Permission option mapping

`AcpPermissionBridge` translates client `optionId` selections back to Penna `PermissionResult` values:

| Client `optionId` | Penna result |
|---|---|
| `allow_once` | Allow once. |
| `allow_always` | Allow and persist the suggested rule when present. |
| `reject_once` | Deny once. |
| `reject_always` | Deny and remember the rejection. |
| Cancelled outcome | Deny with cancellation message. |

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

Configure your ACP-compatible editor to spawn `penna acp`. For example, in Zed (`settings.json`):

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

If Penna is installed inside a virtual environment or via `uv`, set `command` to the absolute path of the `penna` binary or run `uv run penna acp` with the working directory set to your repository.
