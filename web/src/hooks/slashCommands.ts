/** Slash command dispatcher and `/help` markdown formatter for the Web Studio session controller. */

import type React from "react";
import { api } from "../api/client";
import type { ChatViewHandle } from "../components/ChatView";
import type { SessionLedgerEntry } from "../state/ledger";
import type {
  PermissionMode,
  ProjectEntry,
  SlashCatalogPayload,
  SlashResultCardData,
  ViewTab,
} from "../types";

export interface SlashCommandContext {
  command: string;
  args: string;
  pid: string;
  sid: string;
  projects: ProjectEntry[];
  ledger: Record<string, SessionLedgerEntry>;
  chatViewRef: React.MutableRefObject<ChatViewHandle | null>;
  setActiveTab: React.Dispatch<React.SetStateAction<ViewTab>>;
  setTrustModalProjectId: React.Dispatch<React.SetStateAction<string | null>>;
  setSlashResultBySession: React.Dispatch<
    React.SetStateAction<Record<string, SlashResultCardData | null>>
  >;
  handleCreateSession: (projectId: string) => Promise<void>;
  handleChangeMode: (mode: PermissionMode) => Promise<void>;
  handleChangeModel: (modelNode: string) => Promise<void>;
  loadSessionDetail: (projectId: string, sessionId: string) => Promise<void>;
  notify: (text: string, isError?: boolean) => void;
}

function formatHelpMarkdown(catalog: SlashCatalogPayload | null): string {
  const lines: string[] = [];
  lines.push("### 內建指令");
  if (catalog && catalog.commands.length > 0) {
    lines.push("| 指令 | 參數 | 分組 | 說明 |");
    lines.push("| --- | --- | --- | --- |");
    for (const c of catalog.commands) {
      lines.push(
        `| \`${c.name}\` | ${c.args || "-"} | ${c.group || "-"} | ${c.description || ""} |`
      );
    }
  } else {
    lines.push(
      "- `/new`、`/clear`：建立新對話",
      "- `/mode [default|acceptEdits|auto|plan]`：切換權限模式",
      "- `/plan`：切換至唯讀規劃模式",
      "- `/model [node]`：切換模型節點",
      "- `/compact [重點]`：壓縮目前對話上下文",
      "- `/recap`：整理目前對話摘要",
      "- `/skills`：列出已載入 Skills",
      "- `/files`、`/rewind`、`/subagents`、`/memory`、`/plugins`：切換工作面板",
      "- `/trust`：管理工作區信任設定"
    );
  }
  lines.push("");
  lines.push("### 已載入 Skills");
  if (catalog && catalog.skills.length > 0) {
    lines.push("| Skill | 來源 | 說明 |");
    lines.push("| --- | --- | --- |");
    for (const s of catalog.skills) {
      const sName = s.name.startsWith("/") ? s.name : `/${s.skillName}`;
      lines.push(`| \`${sName}\` | ${s.source} | ${s.description || ""} |`);
    }
  } else {
    lines.push("_目前沒有可用的 Skills。_");
  }
  if (catalog && !catalog.trusted) {
    lines.push("");
    lines.push("> 目前為受限模式，專案層級 Skills 已停用。可使用 `/trust` 管理信任設定。");
  }
  return lines.join("\n");
}

export async function runSlashCommand(ctx: SlashCommandContext): Promise<void> {
  const {
    command,
    args,
    pid,
    sid,
    projects,
    ledger,
    chatViewRef,
    setActiveTab,
    setTrustModalProjectId,
    setSlashResultBySession,
    handleCreateSession,
    handleChangeMode,
    handleChangeModel,
    loadSessionDetail,
    notify,
  } = ctx;

  const rawCmd = command.trim().toLowerCase();
  const cmd = rawCmd.startsWith("/") ? rawCmd : `/${rawCmd}`;
  const trimmedArgs = args.trim();

  if (cmd === "/new" || cmd === "/clear") {
    if (!pid) return;
    if (sid) {
      setSlashResultBySession((prev) => ({ ...prev, [sid]: null }));
    }
    await handleCreateSession(pid);
    return;
  }

  if (cmd === "/mode") {
    if (!trimmedArgs) {
      setActiveTab("chat");
      window.requestAnimationFrame(() => chatViewRef.current?.openModeMenu());
      return;
    }
    const modeMap: Record<string, PermissionMode> = {
      default: "default",
      acceptedits: "acceptEdits",
      auto: "auto",
      plan: "plan",
    };
    const norm = modeMap[trimmedArgs.toLowerCase()];
    if (!norm) {
      notify("無效的權限模式，可用：default、acceptEdits、auto、plan", true);
      return;
    }
    await handleChangeMode(norm);
    notify(`已切換權限模式為 ${norm}`);
    return;
  }

  if (cmd === "/plan") {
    await handleChangeMode("plan");
    notify("已切換權限模式為 plan（唯讀規劃）");
    return;
  }

  if (cmd === "/model") {
    const available = sid ? ledger[sid]?.availableModels ?? [] : [];
    if (!trimmedArgs) {
      if (available.length === 0) {
        setActiveTab("models");
        return;
      }
      setActiveTab("chat");
      window.requestAnimationFrame(() => chatViewRef.current?.openModelMenu());
      return;
    }
    const matched = available.find((m) => m.toLowerCase() === trimmedArgs.toLowerCase());
    if (!matched) {
      notify(`找不到模型節點「${trimmedArgs}」`, true);
      return;
    }
    await handleChangeModel(matched);
    notify(`已切換模型節點為 ${matched}`);
    return;
  }

  if (
    cmd === "/files" ||
    cmd === "/rewind" ||
    cmd === "/subagents" ||
    cmd === "/memory" ||
    cmd === "/plugins"
  ) {
    setActiveTab(cmd.slice(1) as ViewTab);
    return;
  }

  if (cmd === "/artifact" || cmd === "/artifacts") {
    setActiveTab("chat");
    window.requestAnimationFrame(() => {
      if (trimmedArgs) chatViewRef.current?.openArtifactsDrawer(trimmedArgs);
      else chatViewRef.current?.toggleArtifactsDrawer();
    });
    return;
  }

  if (cmd === "/trust") {
    const proj = projects.find((p) => p.id === pid);
    if (proj) setTrustModalProjectId(proj.id);
    return;
  }

  if (cmd === "/help") {
    if (!sid) return;
    setSlashResultBySession((prev) => ({
      ...prev,
      [sid]: { command: "/help", title: "Slash 指令與 Skills", markdown: "", loading: true },
    }));
    try {
      const catalog = pid ? await api.getSlashCatalog(pid, sid) : null;
      setSlashResultBySession((prev) => ({
        ...prev,
        [sid]: {
          command: "/help",
          title: "Slash 指令與 Skills 說明",
          markdown: formatHelpMarkdown(catalog),
          loading: false,
        },
      }));
    } catch (err) {
      const msg = err instanceof Error ? err.message : "無法取得指令清單";
      setSlashResultBySession((prev) => ({
        ...prev,
        [sid]: {
          command: "/help",
          title: "無法載入說明",
          markdown: `載入失敗：${msg}`,
          loading: false,
        },
      }));
    }
    return;
  }

  if (!pid || !sid) return;
  setSlashResultBySession((prev) => ({
    ...prev,
    [sid]: {
      command: cmd,
      title: `${cmd} 執行中…`,
      markdown: "",
      loading: true,
    },
  }));
  try {
    const res = await api.execSlashCommand(pid, sid, cmd, trimmedArgs);
    setSlashResultBySession((prev) => ({
      ...prev,
      [sid]: {
        command: res.command || cmd,
        title: res.title || cmd,
        markdown: res.markdown || "",
        notice: res.notice,
        fallbackReason: res.fallbackReason,
        loading: false,
      },
    }));
    if (res.refreshSession) {
      await loadSessionDetail(pid, sid);
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : "Slash 指令執行失敗";
    setSlashResultBySession((prev) => ({
      ...prev,
      [sid]: {
        command: cmd,
        title: `${cmd} 執行失敗`,
        markdown: msg,
        loading: false,
      },
    }));
    notify(msg, true);
  }
}
