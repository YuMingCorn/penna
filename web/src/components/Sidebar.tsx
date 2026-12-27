/** AGY-proportioned Penna sidebar with New Conversation CTA, icon-led workspace views, quiet Projects/Conversations lists, and bottom Settings/Status footer. */

import React from "react";
import {
  Bot,
  Brain,
  FolderGit2,
  FolderOpen,
  FolderPlus,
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

export const NAV_ITEMS: { id: ViewTab; label: string; shortcut: string; icon: React.ReactNode }[] = [
  { id: "chat", label: "對話", shortcut: "Alt+1", icon: <MessageSquare size={15} /> },
  { id: "files", label: "檔案 & 預覽", shortcut: "Alt+2", icon: <FolderOpen size={15} /> },
  { id: "rewind", label: "Rewind 時間軸", shortcut: "Alt+3", icon: <History size={15} /> },
  { id: "subagents", label: "Subagents", shortcut: "Alt+4", icon: <Bot size={15} /> },
  { id: "models", label: "模型 & 設定", shortcut: "Alt+5", icon: <Settings2 size={15} /> },
  { id: "memory", label: "記憶", shortcut: "Alt+6", icon: <Brain size={15} /> },
  { id: "plugins", label: "插件", shortcut: "Alt+7", icon: <Puzzle size={15} /> },
];

const PRIMARY_SIDEBAR_TABS: ViewTab[] = ["files", "rewind", "subagents", "memory", "plugins"];

function formatRelativeAge(updatedAt?: number): string {
  if (!updatedAt) return "";
  const diffSec = Math.max(0, Math.floor(Date.now() / 1000 - updatedAt));
  if (diffSec < 60) return "now";
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h`;
  return `${Math.floor(diffSec / 86400)}d`;
}

interface SidebarProps {
  collapsed: boolean;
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

export const Sidebar: React.FC<SidebarProps> = React.memo(({
  collapsed,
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
  const activeProject = projects.find((p) => p.id === activeProjectId) ?? projects[0];
  const primaryNavItems = NAV_ITEMS.filter((item) => PRIMARY_SIDEBAR_TABS.includes(item.id));
  const wsLabel =
    wsStatus === "connected"
      ? "Local Web"
      : wsStatus === "reconnecting"
        ? "重新連線中…"
        : "連線中…";

  return (
    <aside
      className={`sidebar${collapsed ? " collapsed" : ""}`}
      aria-label="導覽與工作區清單"
      aria-hidden={collapsed}
    >
      <div className="sidebar-top-cta">
        <button
          type="button"
          className="new-chat-btn"
          onClick={() => {
            if (activeProject) {
              onCreateSession(activeProject.id);
            } else {
              onOpenFolder();
            }
          }}
          title={activeProject ? `在 ${activeProject.name} 開新對話` : "開啟專案資料夾"}
        >
          <Plus size={15} />
          <span>新對話</span>
        </button>
      </div>

      <div className="sidebar-scroll">
        <nav className="surface-nav" aria-label="主導覽列">
          {primaryNavItems.map((item) => {
            const isActive = activeTab === item.id;
            return (
              <button
                key={item.id}
                type="button"
                className={`surface-item${isActive ? " active" : ""}`}
                onClick={() => onSelectTab(item.id)}
                title={`${item.label} (${item.shortcut})`}
              >
                <span className="surface-left">
                  <span className="surface-icon">{item.icon}</span>
                  <span className="surface-label">{item.label}</span>
                </span>
              </button>
            );
          })}
        </nav>

        <div className="sidebar-sec-head">
          <span>Projects</span>
          <span className="sidebar-sec-actions">
            <button
              type="button"
              className="btn-icon"
              onClick={onOpenFolder}
              title="開啟本機資料夾作為工作區 (Ctrl+O)"
            >
              <FolderPlus size={14} />
            </button>
          </span>
        </div>

        <div className="project-list">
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
              <div
                key={proj.id}
                className={`project-row${isSelected ? " selected" : ""}`}
                tabIndex={0}
                role="button"
                aria-pressed={isSelected}
                onClick={() => onSelectProject(proj.id)}
                onKeyDown={(e) => {
                  if (e.target !== e.currentTarget) return;
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onSelectProject(proj.id);
                  }
                }}
                title={proj.path}
              >
                <div className="project-meta">
                  <FolderGit2
                    size={14}
                    color={isSelected ? "var(--accent)" : "var(--text-muted)"}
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
            );
          })}
        </div>

        <div className="sidebar-sec-head">
          <span>Conversations</span>
          <span className="sidebar-sec-actions">
            {totalPending > 0 && (
              <span className="pending-pill" title={`${totalPending} 筆等待處理`}>
                !{totalPending}
              </span>
            )}
            {activeProject && (
              <button
                type="button"
                className="btn-icon"
                onClick={() => onCreateSession(activeProject.id)}
                title="在此專案開新對話"
              >
                <Plus size={14} />
              </button>
            )}
          </span>
        </div>

        <div className="session-list">
          {!activeProject || activeProject.sessions.length === 0 ? (
            <div className="session-empty">尚無對話，點擊上方「新對話」開始</div>
          ) : (
            activeProject.sessions.map((sess) => {
              const isRunning = runningSessions.has(sess.id) || sess.running;
              const pendingCount = pendingBySession[sess.id] ?? sess.pendingCount ?? 0;
              const isActive = activeTab === "chat" && sess.id === activeSessionId;
              const age = formatRelativeAge(sess.updatedAt);

              const handleSelectSession = () => {
                onSelectSession(activeProject.id, sess.id);
                if (
                  activeTab !== "chat" &&
                  activeTab !== "rewind" &&
                  activeTab !== "subagents"
                ) {
                  onSelectTab("chat");
                }
              };

              return (
                <div
                  key={sess.id}
                  className={`session-item${isActive ? " active" : ""}`}
                  tabIndex={0}
                  role="button"
                  aria-current={isActive ? "page" : undefined}
                  onClick={handleSelectSession}
                  onKeyDown={(e) => {
                    if (e.target !== e.currentTarget) return;
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      handleSelectSession();
                    }
                  }}
                >
                  <span className="session-title" title={sess.title}>
                    {sess.title}
                  </span>
                  <span className="session-right">
                    {pendingCount > 0 && (
                      <span className="pending-pill" title="等待核准 / 提問">
                        !{pendingCount}
                      </span>
                    )}
                    {isRunning && <span className="session-dot" title="執行中" />}
                    {!isRunning && age && <span className="session-time">{age}</span>}
                    <button
                      type="button"
                      className="btn-icon session-del"
                      title="刪除對話"
                      onClick={(e) => {
                        e.stopPropagation();
                        onDeleteSession(activeProject.id, sess.id);
                      }}
                    >
                      <Trash2 size={12} />
                    </button>
                  </span>
                </div>
              );
            })
          )}
        </div>
      </div>

      <div className="sidebar-footer">
        <button
          type="button"
          className={`surface-item${activeTab === "models" ? " active" : ""}`}
          onClick={() => onSelectTab("models")}
          title="模型與系統設定 (Alt+5)"
        >
          <span className="surface-left">
            <span className="surface-icon">
              <Settings2 size={15} />
            </span>
            <span className="surface-label">設定與模型</span>
          </span>
        </button>

        <button
          type="button"
          className="sidebar-status-pill"
          onClick={onOpenPalette}
          title={`開啟指令面板 (Ctrl+K) · WebSocket: ${wsStatus}`}
        >
          <span className={`ws-state ${wsStatus}`}>
            <span className={`ws-dot ${wsStatus}`} />
            <span>{wsLabel}</span>
          </span>
          <span className="kbd">Ctrl+K</span>
        </button>
      </div>
    </aside>
  );
});
