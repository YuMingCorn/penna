# Skills and plugin packs

[繁體中文](skills-and-plugins.zh-TW.md)

This guide covers ranked skill discovery, `SKILL.md` frontmatter, plugin pack structure, marketplaces, and trust gating.

## Use ranked skills

Skills are on-demand procedural markdown packages loaded through the `Skill` tool or invoked inline with `/<skill-name>`.

### Skill source ranking

When two unprefixed skills share the same name, the higher-ranked source wins. `skill_roots()` in `src/penna/context/project.py` defines this order from highest to lowest priority:

1. Project `.penna/skills/` (`project`, requires workspace trust)
2. Personal `~/.penna/skills/` (`personal`)
3. Project `.agents/skills/` (`agents_project`, requires workspace trust)
4. Personal `~/.agents/skills/` (`agents_personal`)
5. Project `.claude/skills/` (`claude_project`, requires workspace trust)
6. Personal `~/.claude/skills/` (`claude_personal`)
7. Project `.gemini/skills/` (`gemini_project`, requires workspace trust)
8. Personal `~/.gemini/skills/` (`gemini_personal`)
9. Extra directories listed in `skillPaths` (`extra`)
10. Bundled built-in skills (`bundled`)

Skills from plugin packs always carry a `<Prefix>:<name>` namespace and cannot collide with or override unprefixed skills. Untrusted workspaces skip all project-level skill directories.

### `SKILL.md` layout and frontmatter

Penna discovers `*/SKILL.md` and `*/*/SKILL.md` inside each skill root. Nested paths form `<group>:<name>`. Hidden directories are skipped.

```markdown
---
name: release-check
description: Verify release artifacts, changelog entries, and tags before publishing.
platforms: [linux, macos, windows]
requires-tools: [Bash, Read]
---

Check that `pyproject.toml`, `CHANGELOG.md`, and the release tag match.
```

| Field | Required | Behavior |
|---|---|---|
| `name` | No | Defaults to the parent directory name. |
| `description` | Yes | Shown in the skill catalog. Files missing `description` are skipped with an error. |
| `platforms` | No | Filters availability using `windows`, `macos`, `linux`, or `posix` (aliases such as `win`, `darwin`, and `unix` are accepted). |
| `requires-tools` | No | Lists tool names required for the skill (also accepts `requires_tools`). |

Manage skills with `/skills [name|add|remove]` inside the TUI or `penna skills [name|add|remove]` from the shell.

## Manage plugin packs

A plugin pack bundles namespaced skills, commands, named agents, and optional trust-gated hooks or MCP tool servers.

### Directory layout and manifest

Place manifests at `.claude-plugin/plugin.json` or `plugin.json` inside the pack root:

```text
my-pack/
├── .claude-plugin/
│   └── plugin.json
├── skills/
│   └── <skill-name>/
│       └── SKILL.md
├── commands/
│   └── <command-name>.md
├── agents/
│   └── <agent-name>.md
├── hooks/
│   └── hooks.json
└── .mcp.json
```

Penna verifies that every declared path stays inside the pack root. Symlinks or paths that escape the pack root fail with a `security:containment` error.

Example `plugin.json`:

```json
{
	"name": "my-pack",
	"version": "1.0.0",
	"description": "Reusable review skills and agents."
}
```

### Discovery sources

Penna discovers plugin packs from four sources:

1. User-installed packs under `~/.penna/plugins/`.
2. Project-scoped packs (skipped until the workspace is trusted).
3. Directories configured in `plugin_paths`.
4. Claude Code packs listed in `~/.claude/plugins/installed_plugins.json` (respecting `enabledPlugins` in `~/.claude/settings.json`).

### Marketplaces

A plugin marketplace is a Git repository containing `.claude-plugin/marketplace.json` or `marketplace.json` with a `plugins` list. Penna caches cloned marketplaces under `~/.penna/marketplaces/` with a `.penna-marketplace.json` metadata file.

Allowed Git URLs use `https://`, `http://`, `ssh://`, or `git@` SCP syntax. Penna rejects `file://`, `ext::`, local filesystem paths, and `..` path traversal.

### Trust gating for executable assets

Declarative assets (skills, commands, and named agents) load under the pack prefix (`<Prefix>:<name>`) when the pack is enabled.

Executable hooks and MCP servers stay inactive until you approve the pack prefix:

- `hooks` (`hooks/hooks.json`, `hooks/` directory, or manifest `hooks`)
- `mcpServers` (`.mcp.json` or manifest `mcpServers`)

Approve or revoke execution rights with `/plugins trust <prefix>` or `/plugins untrust <prefix>`.

### Plugin commands

Run these actions inside the TUI with `/plugins` (alias `/plugin`) or from the shell with `penna plugin` (alias `penna plugins`):

- `list` and `reload` list discovered packs, notices, and trust status.
- `add <source>` and `install <source>` install a pack from a Git URL, local directory, or `<plugin>@<marketplace>`.
- `update [<prefix>|--all] [--scope user|project] [--source <source>]` updates installed packs (alias `upgrade`).
- `remove <name>` removes a user-installed pack.
- `enable <name>` and `disable <name>` toggle a pack without deleting its files.
- `trust <prefix>` and `untrust <prefix>` approve or revoke executable hooks and MCP servers for `<prefix>`.
- `marketplace [list|add|remove|update]` manages cached plugin marketplaces (`update` alias `refresh`).

Install, remove, and update actions emit a new-session notice (`NEW_SESSION_NOTICE`) reminding you to start a new session so updated assets apply. In Web Studio, `PluginsPanel` exposes the same update actions and wires approved plugin hooks and MCP servers into new sessions.
