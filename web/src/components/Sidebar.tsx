/** IDE Activity Rail and Workspace Explorer Sidebar with Open Folder CTA and per-project Workspace Trust shields. */

import React from "react";
import {
  Bot,
  Brain,
  Command,
  FolderGit2,
  FolderOpen,
  History,
  Loader2,
  MessageSquare,
  Plus,
  Puzzle,
  Settings2,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  X,
} from "lucide-react";
import type { ProjectEntry, ViewTab } from "../types";

export const NAV_ITEMS: { id: ViewTab; label: string; shortcut: string; icon: React.ReactNode }[] = [
  { id: "chat", label: "對話", shortcut: "Alt+1", icon: <MessageSquare size={18} /> },
  { id: "files", label: "檔案 & 預覽", shortcut: "Alt+2", icon: <FolderOpen size={18} /> },
  { id: "rewind", label: "Rewind 時間軸", shortcut: "Alt+3", icon: <History size={18} /> },
  { id: "subagents", label: "Subagents", shortcut: "Alt+4", icon: <Bot size={18} /> },
  { id: "models", label: "模型 & 設定", shortcut: "Alt+5", icon: <Settings2 size={18} /> },
  { id: "memory", label: "記憶", shortcut: "Alt+6", icon: <Brain size={18} /> },
  { id: "plugins", label: "插件", shortcut: "Alt+7", icon: <Puzzle size={18} /> },
];

interface ActivityRailProps {
  activeTab: ViewTab;
  totalPending: number;
  onSelectTab: (tab: ViewTab) => void;
  onOpenFolder: () => void;
  onOpenPalette: () => void;
}

export const ActivityRail: React.FC<ActivityRailProps> = ({
  activeTab,
  totalPending,
  onSelectTab,
  onOpenFolder,
  onOpenPalette,
}) => {
  return (
    <nav className="activity-rail" aria-label="主導覽列">
      <div className="rail-brand" title="Penna Studio">
        P
      </div>

      <div className="rail-nav">
        {NAV_ITEMS.map((item) => (
          <button
            key={item.id}
            type="button"
            className={`rail-btn${activeTab === item.id ? " active" : ""}`}
            onClick={() => onSelectTab(item.id)}
            title={`${item.label} (${item.shortcut})`}
            aria-label={item.label}
          >
            {item.icon}
            {item.id === "chat" && totalPending > 0 && <span className="rail-badge-dot" />}
          </button>
        ))}
      </div>

      <div className="rail-spacer" />

      <div className="rail-nav">
        <button
          type="button"
          className="rail-btn"
          onClick={onOpenFolder}
          title="開啟資料夾 (Ctrl+O)"
          aria-label="開啟資料夾"
        >
          <FolderOpen size={17} />
        </button>
        <button
          type="button"
          className="rail-btn"
          onClick={onOpenPalette}
          title="指令面板 (Ctrl+K)"
          aria-label="指令面板"
        >
          <Command size={17} />
        </button>
      </div>
    </nav>
  );
};

interface SidebarProps {
  projects: ProjectEntry[];
  activeProjectId: string;
  activeSessionId: string;
  activeTab: ViewTab;
  runningSessions: Set<string>;
  pendingBySession: Record<string, number>;
  onSelectTab: (tab: ViewTab) => void;
  onSelectProject: (projectId: string) => void;
  onSelectSession: (projectId: string, sessionId: string) => void;
  onCreateSession: (projectId: string) => void;
  onDeleteSession: (projectId: string, sessionId: string) => void;
  onOpenFolder: () => void;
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
  onSelectTab,
  onSelectProject,
  onSelectSession,
  onCreateSession,
  onDeleteSession,
  onOpenFolder,
  onInspectTrust,
  onRemoveProject,
}) => {
  return (
    <aside className="sidebar" aria-label="工作區與對話清單">
      <div className="sidebar-header">
        <span className="sidebar-heading">工作區</span>
        <span style={{ fontSize: 11.5, color: "var(--text-muted)" }}>
          {projects.length} 個專案
        </span>
      </div>

      <button
        type="button"
        className="open-folder-cta"
        onClick={onOpenFolder}
        title="開啟本機資料夾作為工作區 (Ctrl+O)"
      >
        <span style={{ display: "inline-flex", alignItems: "center", gap: 7 }}>
          <FolderOpen size={15} />
          開啟資料夾…
        </span>
        <span className="kbd">Ctrl+O</span>
      </button>

      <div className="sidebar-scroll">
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
                    size={14}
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
                        <ShieldAlert size={14} color="var(--amber)" />
                      ) : (
                        <ShieldCheck size={14} color="var(--emerald)" />
                      )}
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn-icon"
                    title="開新對話"
                    onClick={() => onCreateSession(proj.id)}
                  >
                    <Plus size={14} />
                  </button>
                  {projects.length > 1 && (
                    <button
                      type="button"
                      className="btn-icon"
                      title="從工作區清單移除"
                      onClick={() => onRemoveProject(proj.id)}
                    >
                      <X size={13} />
                    </button>
                  )}
                </div>
              </div>

              <div className="session-list">
                {proj.sessions.length === 0 ? (
                  <div style={{ padding: "4px 8px", fontSize: 12, color: "var(--text-muted)" }}>
                    尚無對話，點 + 開始
                  </div>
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
                        <span className="session-title" title={sess.title}>
                          {sess.title}
                        </span>
                        {isRunning && <Loader2 size={13} className="spin" color="var(--accent)" />}
                        {pendingCount > 0 && (
                          <span className="badge badge-warn" title="等待核准 / 提問">
                            {pendingCount}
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
                          <Trash2 size={12} />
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
    </aside>
  );
};
