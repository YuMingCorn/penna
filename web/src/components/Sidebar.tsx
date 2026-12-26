/** Unified Quill Transcript left terminal index sidebar with surfaces, workspaces, sessions, and live status footer. */

import React from "react";
import {
  Bot,
  Brain,
  Command,
  FolderGit2,
  FolderOpen,
  History,
  MessageSquare,
  Plus,
  Puzzle,
  Settings2,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  X,
} from "lucide-react";
import type { WsStatus } from "../api/client";
import type { ProjectEntry, ViewTab } from "../types";
import { PennaWordmark, PixelQuill } from "./PixelQuill";

export const NAV_ITEMS: { id: ViewTab; label: string; shortcut: string; icon: React.ReactNode }[] = [
  { id: "chat", label: "對話 Transcript", shortcut: "Alt+1", icon: <MessageSquare size={15} /> },
  { id: "files", label: "檔案 & 預覽", shortcut: "Alt+2", icon: <FolderOpen size={15} /> },
  { id: "rewind", label: "Rewind 時間軸", shortcut: "Alt+3", icon: <History size={15} /> },
  { id: "subagents", label: "Subagents", shortcut: "Alt+4", icon: <Bot size={15} /> },
  { id: "models", label: "模型 & 設定", shortcut: "Alt+5", icon: <Settings2 size={15} /> },
  { id: "memory", label: "記憶", shortcut: "Alt+6", icon: <Brain size={15} /> },
  { id: "plugins", label: "插件", shortcut: "Alt+7", icon: <Puzzle size={15} /> },
];

interface SidebarProps {
  projects: ProjectEntry[];
  activeProjectId: string;
  activeSessionId: string;
  activeTab: ViewTab;
  runningSessions: Set<string>;
  pendingBySession: Record<string, number>;
  totalPending: number;
  wsStatus: WsStatus;
  onSelectTab: (tab: ViewTab) => void;
  onSelectProject: (projectId: string) => void;
  onSelectSession: (projectId: string, sessionId: string) => void;
  onCreateSession: (projectId: string) => void;
  onDeleteSession: (projectId: string, sessionId: string) => void;
  onOpenFolder: () => void;
  onOpenPalette: () => void;
  onInspectTrust: (project: ProjectEntry) => void;
  onRemoveProject: (projectId: string) => void;
}

export const Sidebar: React.FC<SidebarProps> = ({
  projects,
  activeProjectId,
  activeSessionId,
  activeTab,
  runningSessions,
  pendingBySession,
  totalPending,
  wsStatus,
  onSelectTab,
  onSelectProject,
  onSelectSession,
  onCreateSession,
  onDeleteSession,
  onOpenFolder,
  onOpenPalette,
  onInspectTrust,
  onRemoveProject,
}) => {
  const wsLabel =
    wsStatus === "connected"
      ? "ws:ok"
      : wsStatus === "reconnecting"
        ? "ws:retry"
        : "ws:connecting";

  return (
    <aside className="sidebar" aria-label="導覽與工作區清單">
      <div className="brand-row">
        <PixelQuill size={26} />
        <div className="brand-meta">
          <div className="brand-title">
            <PennaWordmark />
          </div>
          <div className="brand-sub">local web</div>
        </div>
      </div>

      <div className="sidebar-scroll">
        <div className="sidebar-sec-label">SURFACES</div>
        <nav className="surface-nav" aria-label="主導覽列">
          {NAV_ITEMS.map((item) => {
            const isActive = activeTab === item.id;
            return (
              <button
                key={item.id}
                type="button"
                className={`surface-item${isActive ? " active" : ""}`}
                onClick={() => onSelectTab(item.id)}
                title={`${item.label} (${item.shortcut})`}
              >
                <span className="surface-label">{item.label}</span>
                <span className="surface-right">
                  {item.id === "chat" && totalPending > 0 && (
                    <span className="pending-bang" title={`${totalPending} 筆等待處理`}>
                      !{totalPending}
                    </span>
                  )}
                  <span className="surface-kbd">{item.shortcut}</span>
                </span>
              </button>
            );
          })}
        </nav>

        <div className="sidebar-sec-label sidebar-sec-row">
          <span>WORKSPACES</span>
          <span>{projects.length}</span>
        </div>

        <button
          type="button"
          className="open-folder-cta"
          onClick={onOpenFolder}
          title="開啟本機資料夾作為工作區 (Ctrl+O)"
        >
          <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <FolderOpen size={13} />
            開啟資料夾…
          </span>
          <span className="kbd">Ctrl+O</span>
        </button>

        {projects.map((proj) => {
          const isSelected = proj.id === activeProjectId;
          const isRestricted = Boolean(proj.trust?.restricted);
          const trustLabel =
            proj.trust?.status === "restricted"
              ? "受限模式（點擊檢視 Workspace Trust）"
              : proj.trust?.status === "trusted"
                ? "已永久信任（點擊管理）"
                : proj.trust?.status === "session"
                  ? "本次工作階段已信任（點擊管理）"
                  : "工作區信任狀態（點擊檢視）";

          return (
            <div key={proj.id} className="project-group">
              <div
                className={`project-row${isSelected ? " selected" : ""}`}
                onClick={() => onSelectProject(proj.id)}
                title={proj.path}
              >
                <div className="project-meta">
                  <FolderGit2
                    size={13}
                    color={proj.isGit ? "var(--accent)" : "var(--text-muted)"}
                    style={{ flexShrink: 0 }}
                  />
                  <span className="project-name">{proj.name}</span>
                </div>
                <div className="project-actions" onClick={(e) => e.stopPropagation()}>
                  {proj.trust && (
                    <button
                      type="button"
                      className="btn-icon"
                      title={trustLabel}
                      onClick={() => onInspectTrust(proj)}
                    >
                      {isRestricted ? (
                        <ShieldAlert size={13} color="var(--amber)" />
                      ) : (
                        <ShieldCheck size={13} color="var(--emerald)" />
                      )}
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn-icon"
                    title="開新對話"
                    onClick={() => onCreateSession(proj.id)}
                  >
                    <Plus size={13} />
                  </button>
                  {projects.length > 1 && (
                    <button
                      type="button"
                      className="btn-icon"
                      title="從工作區清單移除"
                      onClick={() => onRemoveProject(proj.id)}
                    >
                      <X size={12} />
                    </button>
                  )}
                </div>
              </div>

              <div className="session-list">
                {proj.sessions.length === 0 ? (
                  <div className="session-empty">尚無對話，點 + 開始</div>
                ) : (
                  proj.sessions.map((sess) => {
                    const isRunning = runningSessions.has(sess.id) || sess.running;
                    const pendingCount = pendingBySession[sess.id] ?? sess.pendingCount ?? 0;
                    const isActive = isSelected && sess.id === activeSessionId;
                    return (
                      <div
                        key={sess.id}
                        className={`session-item${isActive ? " active" : ""}`}
                        onClick={() => {
                          onSelectSession(proj.id, sess.id);
                          if (
                            activeTab !== "chat" &&
                            activeTab !== "rewind" &&
                            activeTab !== "subagents"
                          ) {
                            onSelectTab("chat");
                          }
                        }}
                      >
                        <span
                          className={`session-glyph${isRunning ? " running" : ""}`}
                          aria-hidden="true"
                        >
                          {isRunning ? "●" : "○"}
                        </span>
                        <span className="session-title" title={sess.title}>
                          {sess.title}
                        </span>
                        {pendingCount > 0 && (
                          <span className="pending-bang" title="等待核准 / 提問">
                            !{pendingCount}
                          </span>
                        )}
                        <button
                          type="button"
                          className="btn-icon session-del"
                          title="刪除對話"
                          onClick={(e) => {
                            e.stopPropagation();
                            onDeleteSession(proj.id, sess.id);
                          }}
                        >
                          <Trash2 size={11} />
                        </button>
                      </div>
                    );
                  })
                )}
              </div>
            </div>
          );
        })}
      </div>

      <div className="sidebar-footer">
        <button
          type="button"
          className="sidebar-palette-btn"
          onClick={onOpenPalette}
          title="開啟指令面板 (Ctrl+K)"
        >
          <span style={{ display: "inline-flex", alignItems: "center", gap: 5 }}>
            <Command size={12} />
            指令面板
          </span>
          <span className="kbd">Ctrl+K</span>
        </button>
        <div className="sidebar-status-row" title={`WebSocket: ${wsStatus}`}>
          <span className="sidebar-status-label">link</span>
          <span className={`ws-state ${wsStatus}`}>
            <span className={`ws-dot ${wsStatus}`} />
            {wsLabel}
          </span>
        </div>
      </div>
    </aside>
  );
};
