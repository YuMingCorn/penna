/** Root Penna Web Studio IDE workbench wiring Activity Rail, Folder Picker, Workspace Trust, Command Palette, and all views. */

import React, { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  FolderOpen,
  GitBranch,
  PanelLeft,
  Plus,
  Search,
  Settings2,
  Shield,
  ShieldAlert,
  ShieldCheck,
} from "lucide-react";
import { ChatView, type ChatViewHandle } from "./components/ChatView";
import { CommandPalette, type PaletteCommand } from "./components/CommandPalette";
import { FolderPickerModal } from "./components/FolderPickerModal";
import { PennaWordmark, PixelQuill } from "./components/PixelQuill";
import { NAV_ITEMS, Sidebar } from "./components/Sidebar";
import { WorkspaceTrustModal } from "./components/WorkspaceTrustModal";
import { useSessionState } from "./hooks/useSessionState";
import { useWebSocketStream } from "./hooks/useWebSocketStream";
import type { PermissionMode, ProjectEntry, ViewTab } from "./types";

const FilesView = lazy(() => import("./components/FilesView").then((m) => ({ default: m.FilesView })));
const RewindPanel = lazy(() => import("./components/RewindPanel").then((m) => ({ default: m.RewindPanel })));
const SubagentsPanel = lazy(() => import("./components/SubagentsPanel").then((m) => ({ default: m.SubagentsPanel })));
const ModelsSettingsPanel = lazy(() =>
  import("./components/ModelsSettingsPanel").then((m) => ({ default: m.ModelsSettingsPanel }))
);
const MemoryPanel = lazy(() => import("./components/MemoryPanel").then((m) => ({ default: m.MemoryPanel })));
const PluginsPanel = lazy(() => import("./components/PluginsPanel").then((m) => ({ default: m.PluginsPanel })));

const TAB_SHORTCUT_ORDER: ViewTab[] = [
  "chat",
  "files",
  "rewind",
  "subagents",
  "models",
  "memory",
  "plugins",
];

class PanelErrorBoundary extends React.Component<
  { resetKey: string; children: React.ReactNode },
  { hasError: boolean }
> {
  state = { hasError: false };

  static getDerivedStateFromError(): { hasError: boolean } {
    return { hasError: true };
  }

  componentDidUpdate(prevProps: { resetKey: string }): void {
    if (this.state.hasError && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ hasError: false });
    }
  }

  render(): React.ReactNode {
    if (this.state.hasError) {
      return (
        <div role="alert" style={{ padding: 24, display: "grid", gap: 12, justifyItems: "start" }}>
          <p style={{ margin: 0, color: "var(--text-primary)" }}>
            面板載入失敗，請重新載入頁面再試。
          </p>
          <button type="button" className="btn" onClick={() => window.location.reload()}>
            重新載入
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}

export const App: React.FC = () => {
  const [activeTab, setActiveTab] = useState<ViewTab>("chat");
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [folderPickerOpen, setFolderPickerOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const chatViewRef = useRef<ChatViewHandle | null>(null);

  const session = useSessionState({ activeTab, setActiveTab, chatViewRef });
  const {
    projects,
    activeProjectId,
    activeSessionId,
    trustModalProjectId,
    setTrustModalProjectId,
    trustModalProject,
    activeProject,
    activeEntry,
    runningSessions,
    stoppingSessions,
    draftOverride,
    activePendingAttachments,
    activeAttachmentError,
    activeSlashResult,
    slashCatalogVersion,
    bumpSlashCatalogVersion,
    liveSlashCatalogs,
    toasts,
    pendingBySession,
    totalPending,
    sessionApprovals,
    sessionQuestions,
    notify,
    loadSessionDetail,
    handleSelectProject,
    handleSelectSession,
    handleCreateSession,
    handleDeleteSession,
    handleAddProject,
    handleDecideTrust,
    handleRemoveProject,
    handleAddFiles,
    handleAddWorkspaceFile,
    handleRemoveAttachment,
    handleClearAttachmentError,
    handleChangeMode,
    handleChangeModel,
    handleDismissSlashResult,
    handleRunSlashCommand,
    handleSend,
    handleRemoveQueuedTurn,
    handleClearQueue,
    handleStop,
    handleDismissRecovery,
    handleRestoreRecoveredInbox,
    handleDecideApproval,
    handleAnswerQuestion,
    handleArtifactChanged,
    handleArtifactDeleted,
    handleArtifactsSynced,
    restoreRewoundDraft,
  } = session;

  const { wsStatus } = useWebSocketStream({
    wsRef: session.wsRef,
    clearSessionDeltaBufRef: session.clearSessionDeltaBufRef,
    tombstonesRef: session.tombstonesRef,
    sessionFencesRef: session.sessionFencesRef,
    runningSessionsRef: session.runningSessionsRef,
    activeProjectRef: session.activeProjectRef,
    activeSessionRef: session.activeSessionRef,
    setProjects: session.setProjects,
    setActiveProjectId: session.setActiveProjectId,
    setActiveSessionId: session.setActiveSessionId,
    setLedger: session.setLedger,
    setRunningSessions: session.setRunningSessions,
    setStoppingSessions: session.setStoppingSessions,
    setApprovals: session.setApprovals,
    setQuestions: session.setQuestions,
    setSlashCatalogVersion: session.setSlashCatalogVersion,
    setLiveSlashCatalogs: session.setLiveSlashCatalogs,
    refreshProjects: session.refreshProjects,
    loadSessionDetail: session.loadSessionDetail,
    maybePromptTrustForProject: session.maybePromptTrustForProject,
    notify: session.notify,
  });

  // Global IDE keyboard shortcuts (Ctrl+K, Ctrl+O, Alt+1..7)
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((v) => !v);
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "o") {
        e.preventDefault();
        setFolderPickerOpen(true);
        return;
      }
      if (e.altKey && !e.ctrlKey && !e.metaKey && e.key >= "1" && e.key <= "7") {
        const idx = Number(e.key) - 1;
        const tab = TAB_SHORTCUT_ORDER[idx];
        if (tab) {
          e.preventDefault();
          setActiveTab(tab);
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const handleOpenFolder = useCallback(() => setFolderPickerOpen(true), []);
  const handleOpenPalette = useCallback(() => setPaletteOpen(true), []);
  const handleInspectTrust = useCallback(
    (proj: ProjectEntry) => setTrustModalProjectId(proj.id),
    [setTrustModalProjectId]
  );
  const handleCreateSessionVoid = useCallback(
    (pid: string) => void handleCreateSession(pid),
    [handleCreateSession]
  );
  const handleDeleteSessionVoid = useCallback(
    (pid: string, sid: string) => void handleDeleteSession(pid, sid),
    [handleDeleteSession]
  );
  const handleRemoveProjectVoid = useCallback(
    (pid: string) => void handleRemoveProject(pid),
    [handleRemoveProject]
  );
  const handleAddWorkspaceFileInline = useCallback(
    (wp: string) => handleAddWorkspaceFile(wp, false),
    [handleAddWorkspaceFile]
  );
  const handleRunSlashCommandVoid = useCallback(
    (command: string, args: string) => void handleRunSlashCommand(command, args),
    [handleRunSlashCommand]
  );
  const handleSendVoid = useCallback((text: string) => void handleSend(text), [handleSend]);
  const handleRemoveQueuedTurnVoid = useCallback(
    (turnId: string) => void handleRemoveQueuedTurn(turnId),
    [handleRemoveQueuedTurn]
  );
  const handleClearQueueVoid = useCallback(() => void handleClearQueue(), [handleClearQueue]);
  const handleStopVoid = useCallback(() => void handleStop(), [handleStop]);
  const handleDismissRecoveryVoid = useCallback(() => void handleDismissRecovery(), [handleDismissRecovery]);
  const handleRestoreRecoveredInboxVoid = useCallback(
    () => void handleRestoreRecoveredInbox(),
    [handleRestoreRecoveredInbox]
  );
  const handleChangeModeVoid = useCallback(
    (mode: PermissionMode) => void handleChangeMode(mode),
    [handleChangeMode]
  );
  const handleChangeModelVoid = useCallback(
    (modelNode: string) => void handleChangeModel(modelNode),
    [handleChangeModel]
  );

  const paletteCommands: PaletteCommand[] = useMemo(() => {
    const cmds: PaletteCommand[] = [
      {
        id: "open-folder",
        label: "開啟本機專案資料夾…",
        section: "工作區",
        shortcut: "Ctrl+O",
        icon: <FolderOpen size={15} color="var(--accent)" />,
        run: () => setFolderPickerOpen(true),
      },
      {
        id: "new-chat",
        label: "在目前專案開新對話",
        section: "對話",
        icon: <Plus size={15} color="var(--emerald)" />,
        run: () => {
          if (activeProjectId) void handleCreateSession(activeProjectId);
        },
      },
    ];

    if (activeProject) {
      cmds.push({
        id: "manage-trust",
        label: `管理「${activeProject.name}」的 Workspace Trust 信任設定`,
        section: "安全",
        icon: <Shield size={15} color="var(--amber)" />,
        run: () => setTrustModalProjectId(activeProject.id),
      });
    }

    for (const item of NAV_ITEMS) {
      cmds.push({
        id: `tab-${item.id}`,
        label: `切換至 ${item.label}`,
        section: "導覽",
        shortcut: item.shortcut,
        icon: item.icon,
        run: () => setActiveTab(item.id),
      });
    }

    const modeOptions: { mode: PermissionMode; label: string }[] = [
      { mode: "default", label: "切換權限模式：Default（逐一詢問）" },
      { mode: "acceptEdits", label: "切換權限模式：Accept Edits（編輯自動放行）" },
      { mode: "auto", label: "切換權限模式：Auto（分類器審查）" },
      { mode: "plan", label: "切換權限模式：Plan（唯讀規劃）" },
    ];
    for (const opt of modeOptions) {
      cmds.push({
        id: `mode-${opt.mode}`,
        label: opt.label,
        section: "權限",
        run: () => void handleChangeMode(opt.mode),
      });
    }
    return cmds;
  }, [activeProject, activeProjectId, handleChangeMode, handleCreateSession, setTrustModalProjectId]);

  const hideRestrictedForChatDowngrade =
    activeTab === "chat" &&
    Boolean(
      activeEntry?.trustDowngrade?.downgraded ||
        activeProject?.trust?.trustDowngrade?.downgraded
    );

  return (
    <div className="ide-root">
      <header className="app-header">
        <div className="app-header-left">
          <button
            type="button"
            className="app-brand"
            onClick={() => setActiveTab("chat")}
            title="回到對話主頁"
          >
            <PixelQuill size={20} />
            <PennaWordmark />
          </button>
          <div className="app-header-tools">
            <button
              type="button"
              className={`header-icon-btn${sidebarCollapsed ? "" : " active"}`}
              onClick={() => setSidebarCollapsed((v) => !v)}
              title={sidebarCollapsed ? "展開側邊欄" : "收合側邊欄"}
              aria-label={sidebarCollapsed ? "展開側邊欄" : "收合側邊欄"}
            >
              <PanelLeft size={16} />
            </button>
            <button
              type="button"
              className="header-icon-btn"
              onClick={() => setPaletteOpen(true)}
              title="搜尋與指令面板 (Ctrl+K)"
              aria-label="搜尋與指令面板"
            >
              <Search size={15} />
            </button>
          </div>
        </div>

        <div className="app-header-center">
          {activeProject && (
            <>
              <span style={{ color: "var(--text-primary)", fontWeight: 500 }}>
                {activeProject.name}
              </span>
              {activeSessionId && activeTab === "chat" && (
                <>
                  <span style={{ opacity: 0.4 }}>/</span>
                  <span className="mono" style={{ fontSize: 11.5, color: "var(--text-muted)" }}>
                    {activeSessionId.slice(0, 12)}
                  </span>
                </>
              )}
            </>
          )}
        </div>

        <div className="app-header-right">
          {activeProject?.trust && (
            <button
              type="button"
              className={`header-pill-btn${activeProject.trust.restricted ? " warn" : ""}`}
              onClick={() => setTrustModalProjectId(activeProject.id)}
              title="管理工作區信任狀態"
            >
              {activeProject.trust.restricted ? (
                <ShieldAlert size={13} />
              ) : (
                <ShieldCheck size={13} color="var(--emerald)" />
              )}
              <span>
                {activeProject.trust.restricted
                  ? "受限模式"
                  : activeProject.trust.status === "trusted"
                    ? "已信任"
                    : "開放"}
              </span>
            </button>
          )}
          <span className="mobile-header-status">
            <button
              type="button"
              className="mobile-ws-indicator"
              onClick={() => setPaletteOpen(true)}
              title={`連線狀態：${
                wsStatus === "connected"
                  ? "已連線"
                  : wsStatus === "reconnecting"
                    ? "重新連線中…"
                    : "連線中…"
              }`}
              aria-label={`WebSocket 連線狀態：${wsStatus}`}
            >
              <span className={`ws-dot ${wsStatus}`} />
            </button>
            <button
              type="button"
              className={`header-icon-btn${activeTab === "models" ? " active" : ""}`}
              onClick={() => setActiveTab(activeTab === "models" ? "chat" : "models")}
              title="設定與模型 (Alt+5)"
              aria-label="設定與模型"
            >
              <Settings2 size={15} />
            </button>
          </span>
          <button
            type="button"
            className={`header-icon-btn${activeTab === "files" ? " active" : ""}`}
            onClick={() => setActiveTab(activeTab === "files" ? "chat" : "files")}
            title="切換檔案與 Git Diff (Alt+2)"
            aria-label="切換檔案與 Git Diff"
          >
            <GitBranch size={15} />
          </button>
        </div>
      </header>

      <div className="ide-body">
        <Sidebar
          collapsed={sidebarCollapsed}
          projects={projects}
          activeProjectId={activeProjectId}
          activeSessionId={activeSessionId}
          activeTab={activeTab}
          runningSessions={runningSessions}
          pendingBySession={pendingBySession}
          totalPending={totalPending}
          wsStatus={wsStatus}
          onSelectTab={setActiveTab}
          onSelectProject={handleSelectProject}
          onSelectSession={handleSelectSession}
          onCreateSession={handleCreateSessionVoid}
          onDeleteSession={handleDeleteSessionVoid}
          onOpenFolder={handleOpenFolder}
          onOpenPalette={handleOpenPalette}
          onInspectTrust={handleInspectTrust}
          onRemoveProject={handleRemoveProjectVoid}
        />

        <div className={`stage-frame${sidebarCollapsed ? " sidebar-collapsed" : ""}`}>
          {activeProject?.trust?.restricted && !hideRestrictedForChatDowngrade && (
            <div className="restricted-banner">
              <div className="restricted-banner-left">
                <ShieldAlert size={14} color="var(--amber)" style={{ flexShrink: 0 }} />
                <span>
                  <strong>受限模式</strong> · 偵測到 {activeProject.trust.risks.length}{" "}
                  項專案設定，已停用 Hooks、MCP、自訂端點與自動放行規則。
                </span>
              </div>
              <button
                type="button"
                className="btn btn-warn"
                style={{ height: 26, padding: "0 10px", fontSize: 12 }}
                onClick={() => setTrustModalProjectId(activeProject.id)}
              >
                管理信任
              </button>
            </div>
          )}

          {activeTab === "chat" && (
            <ChatView
              ref={chatViewRef}
              project={activeProject}
              entry={activeEntry}
              stopping={Boolean(activeSessionId && stoppingSessions.has(activeSessionId))}
              modalOpen={folderPickerOpen || paletteOpen || Boolean(trustModalProjectId)}
              draftOverride={draftOverride}
              pendingAttachments={activePendingAttachments}
              attachmentError={activeAttachmentError}
              approvals={sessionApprovals}
              questions={sessionQuestions}
              slashCatalogVersion={slashCatalogVersion}
              liveSlashCatalog={activeProjectId ? liveSlashCatalogs[activeProjectId] : undefined}
              slashResult={activeSlashResult}
              onDismissSlashResult={handleDismissSlashResult}
              onRunSlashCommand={handleRunSlashCommandVoid}
              onSend={handleSendVoid}
              onRemoveQueuedTurn={handleRemoveQueuedTurnVoid}
              onClearQueue={handleClearQueueVoid}
              onRestoreRecovery={handleRestoreRecoveredInboxVoid}
              onDismissRecovery={handleDismissRecoveryVoid}
              onStop={handleStopVoid}
              onAddFiles={handleAddFiles}
              onAddWorkspaceFile={handleAddWorkspaceFileInline}
              onRemoveAttachment={handleRemoveAttachment}
              onClearAttachmentError={handleClearAttachmentError}
              onChangeMode={handleChangeModeVoid}
              onChangeModel={handleChangeModelVoid}
              onOpenFolder={handleOpenFolder}
              onOpenPalette={handleOpenPalette}
              onOpenTrustModal={
                activeProject ? () => setTrustModalProjectId(activeProject.id) : undefined
              }
              onSelectTab={setActiveTab}
              onArtifactChanged={handleArtifactChanged}
              onArtifactDeleted={handleArtifactDeleted}
              onArtifactsSynced={handleArtifactsSynced}
              onNotify={notify}
              onDecideApproval={handleDecideApproval}
              onAnswerQuestion={handleAnswerQuestion}
            />
          )}

          <PanelErrorBoundary resetKey={activeTab}>
            <Suspense fallback={null}>
            {activeTab === "files" && (
              <FilesView
                projectId={activeProjectId}
                projectName={activeProject?.name ?? ""}
                onNotify={notify}
                onAttachToChat={(wp) => handleAddWorkspaceFile(wp, true)}
              />
            )}

            {activeTab === "rewind" && (
              <RewindPanel
                projectId={activeProjectId}
                sessionId={activeSessionId}
                onNotify={notify}
                onRewindCompleted={(restoredPrompt) => {
                  if (restoredPrompt && activeSessionId) {
                    restoreRewoundDraft(activeSessionId, restoredPrompt);
                  }
                  if (activeProjectId && activeSessionId) {
                    void loadSessionDetail(activeProjectId, activeSessionId);
                  }
                  setActiveTab("chat");
                }}
              />
            )}

            {activeTab === "subagents" && (
              <SubagentsPanel
                projectId={activeProjectId}
                sessionId={activeSessionId}
                liveRows={activeEntry?.subagents ?? []}
                liveTasks={activeEntry?.tasks ?? []}
                onNotify={notify}
              />
            )}

            {activeTab === "models" && (
              <ModelsSettingsPanel
                projectId={activeProjectId}
                onNotify={notify}
                onModelsChanged={() => {
                  if (activeProjectId && activeSessionId) {
                    void loadSessionDetail(activeProjectId, activeSessionId);
                  }
                }}
              />
            )}

            {activeTab === "memory" && (
              <MemoryPanel projectId={activeProjectId} onNotify={notify} />
            )}

            {activeTab === "plugins" && (
              <PluginsPanel
                projectId={activeProjectId}
                onNotify={notify}
                onPluginsChanged={bumpSlashCatalogVersion}
              />
            )}
            </Suspense>
          </PanelErrorBoundary>
        </div>
      </div>

      {/* Modals */}
      <FolderPickerModal
        open={folderPickerOpen}
        initialPath={activeProject?.path ?? ""}
        onClose={() => setFolderPickerOpen(false)}
        onSelectFolder={handleAddProject}
      />

      <WorkspaceTrustModal
        project={trustModalProject}
        onClose={() => setTrustModalProjectId(null)}
        onDecide={handleDecideTrust}
      />

      <CommandPalette
        open={paletteOpen}
        commands={paletteCommands}
        onClose={() => setPaletteOpen(false)}
      />

      {toasts.length > 0 && (
        <div className="toast-stack">
          {toasts.map((t) => (
            <div key={t.id} className={`toast${t.isError ? " error" : ""}`}>
              {t.text}
            </div>
          ))}
        </div>
      )}
    </div>
  );
};
