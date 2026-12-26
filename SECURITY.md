# Security policy

## Supported versions

Only the latest `0.11.x` release receives security fixes.

| Version | Supported |
|---|---|
| `0.11.x` | Yes |
| `< 0.11.0` | No |

## Deployment model

Penna is a single-user local terminal agent. Do not expose Penna as a shared multi-user service or behind an unauthenticated network endpoint.

The interactive TUI, local loopback Web Studio (`penna web`), model credentials, permission engine, and Session WAL stay on your local machine. `penna web` binds to `127.0.0.1` by default and validates request origins through `OriginGuardMiddleware`.

## Trust boundaries

- **Workspace configuration and hooks.** Project `.penna/settings.json`, `.penna/settings.local.json`, lifecycle hooks, and project MCP servers stay disabled until you trust the workspace with `/trust` in the TUI or `--trust` in `-p` mode.
- **Plugin packs.** Executables and `.mcp.json` servers bundled in plugin packs stay disabled until you run `/plugins trust <prefix>` or `penna plugin trust <prefix>`.
- **MCP servers.** Registered MCP tools default to non-read-only, so `default` mode prompts before running them and `plan` mode denies them. Penna honors a server's `readOnlyHint` annotation only when you set `"trust": true` on that server.
- **SSH remote targets.** Remote project `.penna/settings.json`, hooks, MCP servers, memory writes, checkpoints, worktrees, and background shell jobs are disabled in v1. Remote `Bash` runs without a remote OS sandbox, so local permission prompts remain the guard.
- **Secrets and environment variables.** Store API keys in `~/.penna/.env` and pass them only to endpoints you trust. Penna reads environment variables only through `penna.config.primitives` and redacts known secrets from logs and traces.

## Reporting a vulnerability

Do not open a public issue for a security vulnerability.

Report vulnerabilities privately using [GitHub Security Advisories](https://github.com/YuMingCorn/penna/security/advisories/new). If you cannot access Security Advisories, contact the repository maintainer directly through [GitHub](https://github.com/YuMingCorn).

Include these details in your report:

1. Affected version (`penna --version`) and operating system.
2. Steps to reproduce the issue, including the command, flags, and configuration files involved.
3. Expected behavior and actual behavior.
4. Impact and any suggested fix.

The maintainer will acknowledge the report, reproduce the issue on the supported version, and publish a fix and advisory once verified.
