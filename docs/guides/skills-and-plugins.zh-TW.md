# Skills 與 Plugin Packs 指南

[English](skills-and-plugins.md)

本指南說明排序 Skill 探索機制、`SKILL.md` frontmatter 格式、Plugin Pack 結構、Marketplace 與執行信任閘門。

## 使用排序 Skills

Skills 是按需載入的程序型 markdown 套件，可透過 `Skill` 工具載入，或在輸入框直接輸入 `/<skill-name>` 呼叫。

### Skill 來源優先序

當兩個無前綴的 Skill 同名時，順位較高的來源勝出。`src/penna/context/project.py` 的 `skill_roots()` 定義以下由高到低的優先順序：

1. 專案 `.penna/skills/`（`project`，須信任工作區）
2. 個人 `~/.penna/skills/`（`personal`）
3. 專案 `.agents/skills/`（`agents_project`，須信任工作區）
4. 個人 `~/.agents/skills/`（`agents_personal`）
5. 專案 `.claude/skills/`（`claude_project`，須信任工作區）
6. 個人 `~/.claude/skills/`（`claude_personal`）
7. 專案 `.gemini/skills/`（`gemini_project`，須信任工作區）
8. 個人 `~/.gemini/skills/`（`gemini_personal`）
9. `skillPaths` 設定的額外目錄（`extra`）
10. 隨套件附帶的內建 Skills（`bundled`）

來自 Plugin Pack 的 Skill 一律帶有 `<Prefix>:<name>` 命名空間，不會與無前綴 Skill 碰撞或互相覆寫。未信任工作區會略過所有專案層 Skill 目錄。

### `SKILL.md` 結構與 frontmatter

Penna 會在每個 Skill 根目錄掃描 `*/SKILL.md` 與 `*/*/SKILL.md`。兩層巢狀路徑會組成 `<group>:<name>`。隱藏目錄一律略過。

```markdown
---
name: release-check
description: Verify release artifacts, changelog entries, and tags before publishing.
platforms: [linux, macos, windows]
requires-tools: [Bash, Read]
---

Check that `pyproject.toml`, `CHANGELOG.md`, and the release tag match.
```

| 欄位 | 必填 | 行為 |
|---|---|---|
| `name` | 否 | 預設使用父目錄名稱。 |
| `description` | 是 | 顯示於 Skill 目錄中。缺少 `description` 的檔案會回報錯誤並略過。 |
| `platforms` | 否 | 依 `windows`、`macos`、`linux` 或 `posix` 篩選可用平台（亦接受 `win`、`darwin` 與 `unix` 別名）。 |
| `requires-tools` | 否 | 列出此 Skill 所需的工具名稱（亦接受 `requires_tools`）。 |

在 TUI 使用 `/skills [name|add|remove]`，或在命令列使用 `penna skills [name|add|remove]` 管理 Skills。

## 管理 Plugin Packs

Plugin Pack 將具備命名空間的 Skills、指令、具名代理，以及可選且受信任閘門管控的 Hooks 或 MCP 伺服器打包成單一套件。

### 目錄結構與 Manifest

在套件根目錄放置 `.claude-plugin/plugin.json` 或 `plugin.json`：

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

Penna 會驗證所有宣告路徑都落在套件根目錄內。任何逃逸根目錄的符號連結或路徑都會以 `security:containment` 錯誤拒絕。

`plugin.json` 範例：

```json
{
	"name": "my-pack",
	"version": "1.0.0",
	"description": "Reusable review skills and agents."
}
```

### 探索來源

Penna 從四個來源探索 Plugin Packs：

1. 安裝於 `~/.penna/plugins/` 的使用者套件。
2. 專案範圍套件（未信任工作區前會略過）。
3. 透過 `plugin_paths` 設定的目錄。
4. 來自 `~/.claude/plugins/installed_plugins.json` 的 Claude Code 已安裝套件（並遵循 `~/.claude/settings.json` 中的 `enabledPlugins`）。

### Marketplaces

Plugin Marketplace 是包含 `.claude-plugin/marketplace.json` 或 `marketplace.json`（內含 `plugins` 清單）的 Git 儲存庫。Penna 會將 clone 下來的 Marketplace 快取於 `~/.penna/marketplaces/` 並寫入 `.penna-marketplace.json` 中繼檔。

允許的 Git URL 使用 `https://`、`http://`、`ssh://` 或 `git@` SCP 語法。Penna 拒絕 `file://`、`ext::`、本機檔案路徑與 `..` 路徑穿越。

### 可執行資產的信任閘門

宣告式資產（Skills、指令與具名代理）會在套件啟用後直接於 `<Prefix>:<name>` 命名空間下載入。

可執行的 Hooks 與 MCP 伺服器預設保持停用，直到你明確核准該套件前綴：

- `hooks`（`hooks/hooks.json`、`hooks/` 目錄或 manifest 中的 `hooks`）
- `mcpServers`（`.mcp.json` 或 manifest 中的 `mcpServers`）

執行 `/plugins trust <prefix>` 或 `/plugins untrust <prefix>` 核准或撤銷執行權限。

### Plugin 指令

在 TUI 執行 `/plugins`（別名 `/plugin`），或在命令列執行 `penna plugin`（別名 `penna plugins`）：

- `list` 與 `reload` 列出已探索套件、提醒與信任狀態。
- `add <source>` 與 `install <source>` 從 Git URL、本機目錄或 `<plugin>@<marketplace>` 安裝套件。
- `update [<prefix>|--all] [--scope user|project] [--source <source>]` 更新已安裝套件（別名 `upgrade`）。
- `remove <name>` 移除使用者層已安裝套件。
- `enable <name>` 與 `disable <name>` 啟用或停用套件而不刪除檔案。
- `trust <prefix>` 與 `untrust <prefix>` 核准或撤銷 `<prefix>` 的可執行 Hooks 與 MCP 伺服器。
- `marketplace [list|add|remove|update]` 管理快取的 Plugin Marketplaces（`update` 別名 `refresh`）。

安裝、移除與更新操作會顯示新對話提醒（`NEW_SESSION_NOTICE`），提醒你開啟新工作階段以套用更新後的外掛資產。在 Web Studio 中，`PluginsPanel` 提供相同的更新操作，並會為新工作階段接上已核准的外掛 hooks 與 MCP 伺服器。
