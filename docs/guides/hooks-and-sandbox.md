# Hooks and OS sandboxing

[繁體中文](hooks-and-sandbox.zh-TW.md)

This guide explains how to configure deterministic lifecycle hooks and OS-level process sandboxing with the loopback domain-allowlist proxy.

## Configure lifecycle hooks

Lifecycle hooks run outside the model loop at 13 fixed events. All events dispatch through `HookDispatcher` in `src/penna/runtime/core/hooks.py`.

### Supported hook events

| Event | Matcher field | Can block | Behavior |
|---|---|---|---|
| `before_tool` | `tool_name` | Yes | Runs before permission evaluation. Can deny, override verdict (`allow`, `deny`, or `ask`), rewrite input (`updatedInput`), add context, or halt the batch (`continue: false`). |
| `after_tool` | `tool_name` | No | Runs after each executed tool call. Can append feedback or return `updatedOutput` (applied only to `mcp__` tools). |
| `after_edit` | `tool_name` | No | Runs after successful edit tools (`kind == "edit"`), such as formatters or linters. |
| `on_stop` | None | Yes | Runs when the lead agent or a subagent prepares to stop. Blocking feeds `reason` back to continue the turn up to `max_stop_continuations`. |
| `on_error` | `tool_name` | No | Runs on tool errors (`source="tool"`) or fatal model and loop errors (`source="model"`). |
| `on_permission_denied` | `tool_name` | No | Notify-only hook fired when a permission check denies a tool call. |
| `session_start` | `source` | No | Runs on `startup`, `resume`, or `clear`. Returned `additionalContext` is injected once in `<session-start-hook>`. |
| `session_end` | `reason` | No | Notify-only hook run before exit or session swap (`exit`, `clear`, or `other`). |
| `user_prompt_submit` | None | Yes | Runs on the lead agent before sending user input to the model. Blocking drops the prompt and ends with `hook_stop`. |
| `subagent_start` | `agent_type` | No | Notify-only hook fired before a subagent starts. |
| `subagent_stop` | `agent_type` | No | Notify-only hook fired after a subagent stops. |
| `before_compact` | `trigger` | No | Notify-only hook run once per compaction (`manual` or `auto`). |
| `after_compact` | `trigger` | No | Notify-only hook run after compaction completes with `tokens_before` and `tokens_after`. |

Matchers use full-string regular expression matching (`re.fullmatch`). An empty string or `"*"` matches every value.

### Handler types

| Type | Required field | Timeout cap | Behavior |
|---|---|---|---|
| `command` | `command` | `600` seconds | Spawns a shell command inside the active sandbox policy and sends payload JSON on `stdin`. |
| `http` | `url` | `600` seconds | Sends an HTTP `POST` with payload JSON. Optional `headers` must be a JSON object. |
| `prompt` | `prompt` | `60` seconds | Runs one LLM decision call returning `{"ok": true}` or `{"ok": false, "reason": "..."}`. Disabled by default until `llm_judges_enabled` is `true` in `~/.penna/settings.json`. |
| `python` | None | `600` seconds | Internal API only (`HookDispatcher.add`). Cannot be loaded from `settings.json`. |

The default timeout is `60` seconds (`HOOK_DEFAULT_TIMEOUT_S`). Each event accepts at most `16` configured hooks (`MAX_HOOKS_PER_EVENT`). Matching hooks on the same event run in parallel and merge outcomes in registration order.

### Settings JSON schema

Place hooks in `~/.penna/settings.json`, `.penna/settings.json`, or `.penna/settings.local.json`:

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

### Exit codes and response fields

`command` hooks interpret exit codes as follows:

- Exit code `0` parses `stdout` as a JSON object when `stdout` starts with `{`.
- Exit code `2` blocks the event and uses `stderr` as the reason.
- Any other non-zero exit code or a timeout records a non-blocking error.

For `http` hooks, `2xx` response bodies follow the same JSON parsing rules as `command` stdout. Other HTTP status codes record non-blocking errors.

Supported JSON output fields are `continue` (`false` stops execution with `stopReason`), `decision` (`"block"` or `"approve"` on `before_tool`), `reason`, `updatedInput`, `updatedOutput` (`after_tool` on `mcp__` tools only), and `hookSpecificOutput`. Inside `hookSpecificOutput`, Penna reads `permissionDecision`, `permissionDecisionReason`, `additionalContext`, `updatedInput`, and `updatedOutput`.

### Trust gating

- Project hooks in `.penna/settings.json` stay skipped until you trust the workspace with `/trust` or `--trust`.
- When resuming a session in an untrusted workspace, Penna replays the recorded `permission_mode` from the session WAL (`src/penna/context/session_mode.py`), automatically clamps unprompted modes, and surfaces a Trust Downgrade notice in the TUI and `TrustDowngradeBanner` in Web Studio directing you to `/trust`.
- Prompt hooks are disabled by default and require `llm_judges_enabled: true` in user-scoped `~/.penna/settings.json`. When disabled or without an available model, `before_tool` and `user_prompt_submit` fail closed and block.
- Run `/hooks` to inspect active hooks and load errors.

## Configure OS sandboxing

Penna wraps shell and `command` hook execution using `SandboxPolicy` and `detect_sandbox_status()` in `src/penna/sandbox/sandbox.py`.

### Backends and isolation tiers

| Backend setting | Platform | Tier | Network isolation | Notes |
|---|---|---|---|---|
| `bwrap` | Linux | `hard` | Yes | Native bubblewrap namespace isolation with unconditional `--unshare-net` and a `0600` `AF_UNIX` proxy bridge. |
| `seatbelt` | macOS | `hard` | Yes | Native `sandbox-exec` Seatbelt profile. |
| `docker` | Linux, macOS, Windows | `hard` | Yes | Runs commands inside the configured Docker image. |
| `wsl` | Windows | `hard` | Yes | Runs bubblewrap inside WSL. |
| `mxc` | Windows | `hard` | Yes | Native Microsoft Execution Containers isolation when `mxc` is installed. |
| `windows_job` | Windows | `soft` | No | Native Windows Job Object bounds process tree and resources only. Use `mxc`, `docker`, or `wsl` for hard isolation. |
| `none` | Any | `none` | No | Disables OS sandboxing. |
| `auto` | Any | Automatic | Backend-dependent | Selects `bwrap` on Linux, `seatbelt` on macOS, or `mxc` then `windows_job` on Windows. |

Remote SSH sessions (`--ssh`) report `none (remote-ssh)` because Penna does not install a remote OS sandbox. Local permission rules still run.

Protected paths inside the workspace default to `.git`, `.penna`, and `.env` (plus direct `.env.*` siblings).

### Sandbox settings keys

Set these restart-bound keys in `~/.penna/settings.json` or with `penna config set`.

| Key | Type | Default and choices | Behavior |
|---|---|---|---|
| `sandbox_backend` | `str` | `auto`, `bwrap`, `seatbelt`, `docker`, `wsl`, `mxc`, `windows_job`, `none` | Selects the sandbox backend. |
| `sandbox_allow_network` | `bool` | `false` | When `false`, blocks direct outbound network access from sandboxed commands. |
| `sandbox_allowed_domains` | `str` | Empty | Comma-separated domain allowlist enforced by the local proxy (supports exact hosts, subdomains, and `*.example.com`). |
| `sandbox_docker_image` | `str` | `alpine:latest` | Docker image used when `sandbox_backend` is `docker`. |
| `sandbox_wsl_distro` | `str` | Empty | WSL distribution name when `sandbox_backend` is `wsl` (empty uses the default distro). |

### Network allowlist proxy

When you set `sandbox_allowed_domains`, Penna starts `SandboxAllowlistProxy` (`src/penna/sandbox/proxy.py`) on loopback (`127.0.0.1`). It injects `HTTP_PROXY`, `HTTPS_PROXY`, and `ALL_PROXY` (uppercase and lowercase) into the child environment.

The proxy enforces two rules:

- Allows HTTP and HTTPS `CONNECT` requests only when the destination host matches `sandbox_allowed_domains`.
- Rejects loopback, private, link-local, reserved, multicast, unspecified, CGNAT (`100.64.0.0/10`), and cloud metadata IPs (`169.254.169.254`, `100.100.100.200`, and `fd00:ec2::254`).
