/** Session and project CRUD, trust decisions, Reconciliation Ledger wiring, draft override/restore, attachments, and turn actions. */

import type React from "react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, type PennaWsClient } from "../api/client";
import {
  BUILTIN_SLASH_COMMANDS,
  type ChatViewHandle,
  type DraftOverride,
} from "../components/ChatView";
import {
  createEmptyEntry,
  draftStore,
  getSessionFence,
  giveBackAttachments,
  isSnapshotStale,
  nextFenceTimestamp,
  reconcileSessionSnapshot,
  recordSessionFence,
  removeLedgerArtifact,
  toOptimisticWebAttachment,
  upsertLedgerArtifact,
  type PendingAttachment,
  type SessionLedgerEntry,
} from "../state/ledger";
import { useSessionAttachments } from "./useSessionAttachments";
import type {
  ArtifactSummary,
  PendingApproval,
  PendingQuestion,
  PermissionMode,
  ProjectEntry,
  SlashCatalogPayload,
  SlashResultCardData,
  ViewTab,
  WebMessage,
} from "../types";
import { runSlashCommand } from "./slashCommands";

export interface ToastItem {
  id: number;
  text: string;
  isError?: boolean;
}

export function pushToastItem(
  prev: readonly ToastItem[],
  next: ToastItem,
  maxCount = 2
): ToastItem[] {
  const deduped = prev.filter(
    (item) => !(item.text === next.text && Boolean(item.isError) === Boolean(next.isError))
  );
  return [...deduped.slice(-(Math.max(1, maxCount) - 1)), next];
}

const EMPTY_ATTACHMENTS: PendingAttachment[] = [];
const EMPTY_APPROVALS: PendingApproval[] = [];
const EMPTY_QUESTIONS: PendingQuestion[] = [];

export interface UseSessionStateOptions {
  activeTab: ViewTab;
  setActiveTab: React.Dispatch<React.SetStateAction<ViewTab>>;
  chatViewRef: React.MutableRefObject<ChatViewHandle | null>;
}

export function useSessionState({
  activeTab,
  setActiveTab,
  chatViewRef,
}: UseSessionStateOptions) {
  const [projects, setProjects] = useState<ProjectEntry[]>([]);
  const [activeProjectId, setActiveProjectId] = useState("");
  const [activeSessionId, setActiveSessionId] = useState("");
  const [trustModalProjectId, setTrustModalProjectId] = useState<string | null>(null);

  const [ledger, setLedger] = useState<Record<string, SessionLedgerEntry>>({});
  const [runningSessions, setRunningSessions] = useState<Set<string>>(new Set());
  const [stoppingSessions, setStoppingSessions] = useState<Set<string>>(new Set());
  const [approvals, setApprovals] = useState<PendingApproval[]>([]);
  const [questions, setQuestions] = useState<PendingQuestion[]>([]);
  const [draftOverride, setDraftOverride] = useState<DraftOverride | null>(null);
  const [slashResultBySession, setSlashResultBySession] = useState<
    Record<string, SlashResultCardData | null>
  >({});
  const [slashCatalogVersion, setSlashCatalogVersion] = useState(0);
  const [liveSlashCatalogs, setLiveSlashCatalogs] = useState<
    Record<string, SlashCatalogPayload>
  >({});
  const [toasts, setToasts] = useState<ToastItem[]>([]);

  const tombstonesRef = useRef<Set<string>>(new Set());
  const sessionFencesRef = useRef<Map<string, number>>(new Map());
  const promptedTrustIdsRef = useRef<Set<string>>(new Set());
  const wsRef = useRef<PennaWsClient | null>(null);
  const clearSessionDeltaBufRef = useRef<(sid: string) => void>(() => {});
  const runningSessionsRef = useRef<Set<string>>(new Set());
  const activeProjectRef = useRef(activeProjectId);
  const activeSessionRef = useRef(activeSessionId);
  const activeTabRef = useRef(activeTab);
  const prevTabRef = useRef<ViewTab>(activeTab);
  const draftRevRef = useRef(0);
  const ledgerRef = useRef(ledger);
  const projectsRef = useRef(projects);
  activeProjectRef.current = activeProjectId;
  activeSessionRef.current = activeSessionId;
  activeTabRef.current = activeTab;
  ledgerRef.current = ledger;
  projectsRef.current = projects;

  const setActiveProject = useCallback((projectId: string) => {
    activeProjectRef.current = projectId;
    setActiveProjectId(projectId);
  }, []);

  const setActiveSession = useCallback((sessionId: string) => {
    activeSessionRef.current = sessionId;
    setActiveSessionId(sessionId);
  }, []);

  useEffect(() => {
    if (
      (prevTabRef.current === "plugins" ||
        prevTabRef.current === "files" ||
        prevTabRef.current === "models") &&
      activeTab === "chat"
    ) {
      setSlashCatalogVersion((v) => v + 1);
    }
    prevTabRef.current = activeTab;
  }, [activeTab]);

  const notify = useCallback((text: string, isError = false) => {
    const id = Date.now() + Math.random();
    setToasts((prev) => pushToastItem(prev, { id, text, isError }));
    window.setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 4200);
  }, []);

  const refreshProjects = useCallback(async () => {
    try {
      const res = await api.listProjects();
      setProjects(res.projects);
      return res.projects;
    } catch (err) {
      notify(err instanceof Error ? err.message : "無法載入專案列表", true);
      return [];
    }
  }, [notify]);

  const maybePromptTrustForProject = useCallback((proj: ProjectEntry | undefined) => {
    if (!proj || !proj.trust?.restricted) return;
    if (promptedTrustIdsRef.current.has(proj.id)) return;
    promptedTrustIdsRef.current.add(proj.id);
    setTrustModalProjectId(proj.id);
  }, []);

  const loadSessionDetail = useCallback(
    async (projectId: string, sessionId: string) => {
      if (!projectId || !sessionId || tombstonesRef.current.has(sessionId)) return;
      const requestedAt = nextFenceTimestamp();
      try {
        const detail = await api.getSession(projectId, sessionId);
        if (tombstonesRef.current.has(sessionId)) return;
        const stale = isSnapshotStale(
          getSessionFence(sessionFencesRef.current, sessionId),
          requestedAt
        );
        if (!stale) {
          recordSessionFence(sessionFencesRef.current, sessionId, requestedAt);
        }
        setLedger((prev) => {
          const next = reconcileSessionSnapshot(
            prev[sessionId],
            detail,
            requestedAt,
            tombstonesRef.current
          );
          if (!next) return prev;
          return { ...prev, [sessionId]: next };
        });
        if (stale) return;
        if (detail.running) runningSessionsRef.current.add(sessionId);
        else runningSessionsRef.current.delete(sessionId);
        setRunningSessions((prev) => {
          const copy = new Set(prev);
          if (detail.running) copy.add(sessionId);
          else copy.delete(sessionId);
          return copy;
        });
        if (!detail.running) {
          setStoppingSessions((prev) => {
            if (!prev.has(sessionId)) return prev;
            const copy = new Set(prev);
            copy.delete(sessionId);
            return copy;
          });
        }
      } catch (err) {
        notify(err instanceof Error ? err.message : "載入對話失敗", true);
      }
    },
    [notify]
  );

  const handleSelectProject = useCallback(
    (projectId: string) => {
      setActiveProject(projectId);
      const proj = projects.find((p) => p.id === projectId);
      maybePromptTrustForProject(proj);
      if (proj && proj.sessions.length > 0) {
        const sid = proj.sessions[0].id;
        setActiveSession(sid);
        void loadSessionDetail(projectId, sid);
      } else {
        setActiveSession("");
      }
    },
    [loadSessionDetail, maybePromptTrustForProject, projects, setActiveProject, setActiveSession]
  );

  const handleSelectSession = useCallback(
    (projectId: string, sessionId: string) => {
      setActiveProject(projectId);
      setActiveSession(sessionId);
      void loadSessionDetail(projectId, sessionId);
    },
    [loadSessionDetail, setActiveProject, setActiveSession]
  );

  const handleCreateSession = useCallback(
    async (projectId: string) => {
      if (!projectId) return;
      try {
        const res = await api.createSession(projectId);
        await refreshProjects();
        setActiveProject(projectId);
        setActiveSession(res.sessionId);
        setActiveTab("chat");
        await loadSessionDetail(projectId, res.sessionId);
      } catch (err) {
        notify(err instanceof Error ? err.message : "無法建立對話", true);
      }
    },
    [loadSessionDetail, notify, refreshProjects, setActiveProject, setActiveSession, setActiveTab]
  );

  const handleDeleteSession = useCallback(
    async (projectId: string, sessionId: string) => {
      if (!window.confirm("確定要刪除此對話嗎？本地 WAL 檔案將被移除。")) return;
      tombstonesRef.current.add(sessionId);
      runningSessionsRef.current.delete(sessionId);
      clearSessionDeltaBufRef.current(sessionId);
      try {
        await api.deleteSession(projectId, sessionId);
        draftStore.clear(sessionId);
        setLedger((prev) => {
          const copy = { ...prev };
          delete copy[sessionId];
          return copy;
        });
        const updated = await refreshProjects();
        if (activeSessionRef.current === sessionId) {
          const proj = updated.find((p) => p.id === projectId);
          const nextSess = proj?.sessions[0];
          if (nextSess) {
            setActiveSession(nextSess.id);
            await loadSessionDetail(projectId, nextSess.id);
          } else {
            setActiveSession("");
          }
        }
        notify("已刪除對話");
      } catch (err) {
        tombstonesRef.current.delete(sessionId);
        notify(err instanceof Error ? err.message : "刪除對話失敗", true);
      }
    },
    [loadSessionDetail, notify, refreshProjects, setActiveSession]
  );

  const handleAddProject = useCallback(
    async (path: string, name?: string) => {
      const res = await api.addProject(path, name);
      await refreshProjects();
      setActiveProject(res.project.id);
      if (res.project.sessions.length > 0) {
        const sid = res.project.sessions[0].id;
        setActiveSession(sid);
        await loadSessionDetail(res.project.id, sid);
      } else {
        await handleCreateSession(res.project.id);
      }
      notify(`已開啟資料夾「${res.project.name}」`);
      if (res.project.trust?.restricted) {
        promptedTrustIdsRef.current.add(res.project.id);
        setTrustModalProjectId(res.project.id);
      }
    },
    [handleCreateSession, loadSessionDetail, notify, refreshProjects, setActiveProject, setActiveSession]
  );

  const handleDecideTrust = useCallback(
    async (
      projectId: string,
      decision: "remember" | "session" | "restrict" | "revoke"
    ) => {
      try {
        const res = await api.updateProjectTrust(projectId, decision);
        setProjects((prev) =>
          prev.map((p) => (p.id === projectId ? { ...p, trust: res.trust } : p))
        );
        setSlashCatalogVersion((v) => v + 1);
        if (decision === "remember") {
          notify("已永久信任此工作區並寫入 trust.json");
        } else if (decision === "session") {
          notify("已於本次工作階段信任此工作區");
        } else if (decision === "revoke") {
          notify("已撤銷此工作區的永久信任");
        } else {
          notify("已切換為受限模式（專案 Hooks / MCP / 自動放行已停用）");
        }
        if (projectId === activeProjectId && activeSessionId) {
          await loadSessionDetail(projectId, activeSessionId);
        }
      } catch (err) {
        notify(err instanceof Error ? err.message : "更新工作區信任狀態失敗", true);
      }
    },
    [activeProjectId, activeSessionId, loadSessionDetail, notify]
  );

  const handleRemoveProject = useCallback(
    async (projectId: string) => {
      if (!window.confirm("從側邊欄移除此專案？（不會刪除磁碟上的任何檔案）")) return;
      try {
        await api.removeProject(projectId);
        const list = await refreshProjects();
        if (activeProjectRef.current === projectId) {
          const fallback = list[0];
          if (fallback) {
            handleSelectProject(fallback.id);
          } else {
            setActiveProject("");
            setActiveSession("");
          }
        }
        notify("已從工作區清單移除");
      } catch (err) {
        notify(err instanceof Error ? err.message : "移除專案失敗", true);
      }
    },
    [handleSelectProject, notify, refreshProjects, setActiveProject, setActiveSession]
  );

  const {
    pendingAttachmentsBySession,
    setPendingAttachmentsBySession,
    attachmentErrorBySession,
    setAttachmentErrorBySession,
    handleAddFiles,
    handleAddWorkspaceFile,
    handleRemoveAttachment,
    handleClearAttachmentError,
  } = useSessionAttachments({
    activeProjectRef,
    activeSessionRef,
    setActiveTab,
    notify,
  });

  const handleChangeMode = useCallback(
    async (mode: PermissionMode) => {
      const pid = activeProjectRef.current;
      const sid = activeSessionRef.current;
      if (!pid || !sid) return;
      try {
        await api.patchSession(pid, sid, { mode });
      } catch (err) {
        notify(err instanceof Error ? err.message : "切換模式失敗", true);
      }
    },
    [notify]
  );

  const handleChangeModel = useCallback(
    async (modelNode: string) => {
      const pid = activeProjectRef.current;
      const sid = activeSessionRef.current;
      if (!pid || !sid || !modelNode) return;
      try {
        await api.patchSession(pid, sid, { modelNode });
      } catch (err) {
        notify(err instanceof Error ? err.message : "切換模型節點失敗", true);
      }
    },
    [notify]
  );

  const handleDismissSlashResult = useCallback(() => {
    const sid = activeSessionRef.current;
    if (!sid) return;
    setSlashResultBySession((prev) => ({ ...prev, [sid]: null }));
  }, []);

  const handleRunSlashCommand = useCallback(
    async (command: string, args: string) => {
      await runSlashCommand({
        command,
        args,
        pid: activeProjectRef.current,
        sid: activeSessionRef.current,
        projects: projectsRef.current,
        ledger: ledgerRef.current,
        chatViewRef,
        setActiveTab,
        setTrustModalProjectId,
        setSlashResultBySession,
        handleCreateSession,
        handleChangeMode,
        handleChangeModel,
        loadSessionDetail,
        notify,
      });
    },
    [chatViewRef, handleChangeMode, handleChangeModel, handleCreateSession, loadSessionDetail, notify, setActiveTab]
  );

  const handleSend = useCallback(
    async (rawText: string) => {
      const text = rawText.trim();
      const sid = activeSessionRef.current;
      const pid = activeProjectRef.current;
      if (!pid || !sid) return;
      const curAtts = pendingAttachmentsBySession[sid] ?? [];
      if (curAtts.some((a) => a.uploading)) return;
      if (!text && curAtts.length === 0) return;

      const slashParts = /^(\/[a-zA-Z0-9_-]+)(?:\s+([\s\S]*))?$/.exec(text);
      if (slashParts && BUILTIN_SLASH_COMMANDS.has(slashParts[1].toLowerCase())) {
        await handleRunSlashCommand(slashParts[1], slashParts[2] ?? "");
        return;
      }

      const attachmentIds = curAtts
        .map((a) => a.attachmentId)
        .filter((x): x is string => Boolean(x));
      const workspacePaths = curAtts
        .map((a) => a.workspacePath)
        .filter((x): x is string => Boolean(x));
      const optimisticAttachments = curAtts.map(toOptimisticWebAttachment);
      const optimisticId = `opt-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      const now = nextFenceTimestamp();
      recordSessionFence(sessionFencesRef.current, sid, now);

      draftStore.clear(sid);
      setPendingAttachmentsBySession((prev) => ({ ...prev, [sid]: [] }));
      setAttachmentErrorBySession((prev) => ({ ...prev, [sid]: "" }));

      const optimisticMsg: WebMessage = {
        slotId: `optimistic:${optimisticId}`,
        role: "user",
        content: text,
        attachments: optimisticAttachments.length > 0 ? optimisticAttachments : undefined,
        optimisticId,
        pending: true,
      };

      setLedger((prev) => {
        const cur = prev[sid] ?? createEmptyEntry(pid, sid);
        return {
          ...prev,
          [sid]: {
            ...cur,
            messages: [...cur.messages, optimisticMsg],
            entryFence: Math.max(cur.entryFence, now),
            lastError: "",
          },
        };
      });

      try {
        const res = await api.sendMessage(pid, sid, {
          text,
          optimisticId,
          attachmentIds: attachmentIds.length > 0 ? attachmentIds : undefined,
          workspacePaths: workspacePaths.length > 0 ? workspacePaths : undefined,
        });
        if (res.status === "queued") {
          setLedger((prev) => {
            const cur = prev[sid];
            if (!cur) return prev;
            return {
              ...prev,
              [sid]: {
                ...cur,
                messages: cur.messages.filter((m) => m.optimisticId !== optimisticId),
                queuedTurns: res.queuedTurns ?? cur.queuedTurns,
              },
            };
          });
          return;
        }
        if (
          (res.skills && res.skills.length > 0) ||
          typeof res.displayContent === "string"
        ) {
          setLedger((prev) => {
            const cur = prev[sid];
            if (!cur) return prev;
            return {
              ...prev,
              [sid]: {
                ...cur,
                messages: cur.messages.map((m) =>
                  m.optimisticId === optimisticId
                    ? {
                        ...m,
                        ...(res.skills && res.skills.length > 0 ? { skills: res.skills } : {}),
                        ...(typeof res.displayContent === "string"
                          ? { content: res.displayContent }
                          : {}),
                      }
                    : m
                ),
              },
            };
          });
        }
      } catch (err) {
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return {
            ...prev,
            [sid]: {
              ...cur,
              messages: cur.messages.filter((m) => m.optimisticId !== optimisticId),
              lastError: err instanceof Error ? err.message : "送出訊息失敗",
            },
          };
        });
        if (text) {
          if (activeSessionRef.current === sid && activeTabRef.current === "chat") {
            draftRevRef.current += 1;
            setDraftOverride({
              sessionId: sid,
              text,
              rev: draftRevRef.current,
              prepend: true,
            });
          } else {
            draftStore.giveBack(sid, text);
          }
        }
        if (curAtts.length > 0) {
          setPendingAttachmentsBySession((prev) => ({
            ...prev,
            [sid]: giveBackAttachments(prev[sid] ?? [], curAtts),
          }));
        }
        notify(err instanceof Error ? err.message : "送出訊息失敗", true);
      }
    },
    [handleRunSlashCommand, notify, pendingAttachmentsBySession]
  );

  const handleRemoveQueuedTurn = useCallback(
    async (turnId: string) => {
      const pid = activeProjectRef.current;
      const sid = activeSessionRef.current;
      if (!pid || !sid || !turnId) return;
      try {
        const res = await api.removeQueuedTurn(pid, sid, turnId);
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return { ...prev, [sid]: { ...cur, queuedTurns: res.queuedTurns } };
        });
      } catch (err) {
        notify(err instanceof Error ? err.message : "取消排隊訊息失敗", true);
      }
    },
    [notify]
  );

  const handleClearQueue = useCallback(async () => {
    const pid = activeProjectRef.current;
    const sid = activeSessionRef.current;
    if (!pid || !sid) return;
    try {
      const res = await api.clearQueue(pid, sid);
      setLedger((prev) => {
        const cur = prev[sid];
        if (!cur) return prev;
        return { ...prev, [sid]: { ...cur, queuedTurns: res.queuedTurns } };
      });
    } catch (err) {
      notify(err instanceof Error ? err.message : "清空排隊佇列失敗", true);
    }
  }, [notify]);

  const handleStop = useCallback(async () => {
    const pid = activeProjectRef.current;
    const sid = activeSessionRef.current;
    if (!pid || !sid) return;
    setStoppingSessions((prev) => {
      if (prev.has(sid)) return prev;
      const copy = new Set(prev);
      copy.add(sid);
      return copy;
    });
    wsRef.current?.sendImmediate({ type: "stop", projectId: pid, sessionId: sid });
    try {
      await api.stopSession(pid, sid);
    } catch (err) {
      setStoppingSessions((prev) => {
        if (!prev.has(sid)) return prev;
        const copy = new Set(prev);
        copy.delete(sid);
        return copy;
      });
      notify(err instanceof Error ? err.message : "停止執行失敗", true);
    }
  }, [notify]);

  const handleDecideApproval = useCallback(
    async (
      requestId: string,
      action: "allow_once" | "allow_always" | "deny",
      note = ""
    ) => {
      try {
        await api.decideApproval(requestId, action, note);
      } catch (err) {
        notify(err instanceof Error ? err.message : "送出核准決定失敗", true);
      }
    },
    [notify]
  );

  const handleAnswerQuestion = useCallback(
    async (
      requestId: string,
      answers: { selected: string[]; text?: string; skipped?: boolean }[]
    ) => {
      try {
        await api.answerQuestion(requestId, answers);
      } catch (err) {
        notify(err instanceof Error ? err.message : "送出回答失敗", true);
      }
    },
    [notify]
  );

  const patchActiveEntry = useCallback(
    (fn: (cur: SessionLedgerEntry) => SessionLedgerEntry) => {
      const sid = activeSessionRef.current;
      if (!sid) return;
      setLedger((prev) => (prev[sid] ? { ...prev, [sid]: fn(prev[sid]) } : prev));
    },
    []
  );
  const handleArtifactChanged = useCallback(
    (a: ArtifactSummary) =>
      patchActiveEntry((c) => ({ ...upsertLedgerArtifact(c, a), entryFence: Math.max(c.entryFence, nextFenceTimestamp()) })),
    [patchActiveEntry]
  );
  const handleArtifactDeleted = useCallback(
    (id: string) =>
      patchActiveEntry((c) => ({ ...removeLedgerArtifact(c, id), entryFence: Math.max(c.entryFence, nextFenceTimestamp()) })),
    [patchActiveEntry]
  );
  const handleArtifactsSynced = useCallback(
    (artifacts: ArtifactSummary[]) => patchActiveEntry((c) => ({ ...c, artifacts })),
    [patchActiveEntry]
  );

  const restoreRewoundDraft = useCallback((sessionId: string, restoredPrompt: string) => {
    draftStore.set(sessionId, restoredPrompt);
    draftRevRef.current += 1;
    setDraftOverride({
      sessionId,
      text: restoredPrompt,
      rev: draftRevRef.current,
    });
  }, []);

  const bumpSlashCatalogVersion = useCallback(() => {
    setSlashCatalogVersion((v) => v + 1);
  }, []);

  const pendingBySession = useMemo(() => {
    const map: Record<string, number> = {};
    for (const a of approvals) map[a.sessionId] = (map[a.sessionId] ?? 0) + 1;
    for (const q of questions) map[q.sessionId] = (map[q.sessionId] ?? 0) + 1;
    return map;
  }, [approvals, questions]);

  const totalPending = approvals.length + questions.length;
  const activeProject = projects.find((p) => p.id === activeProjectId);
  const trustModalProject = trustModalProjectId
    ? projects.find((p) => p.id === trustModalProjectId) ?? null
    : null;
  const activeEntry = activeSessionId ? ledger[activeSessionId] : undefined;
  const activePendingAttachments = activeSessionId
    ? (pendingAttachmentsBySession[activeSessionId] ?? EMPTY_ATTACHMENTS)
    : EMPTY_ATTACHMENTS;
  const activeAttachmentError = activeSessionId
    ? (attachmentErrorBySession[activeSessionId] ?? "")
    : "";
  const activeSlashResult = activeSessionId
    ? (slashResultBySession[activeSessionId] ?? null)
    : null;

  const sessionApprovals = useMemo(() => {
    if (!activeSessionId || approvals.length === 0) return EMPTY_APPROVALS;
    const filtered = approvals.filter((a) => a.sessionId === activeSessionId);
    return filtered.length > 0 ? filtered : EMPTY_APPROVALS;
  }, [approvals, activeSessionId]);

  const sessionQuestions = useMemo(() => {
    if (!activeSessionId || questions.length === 0) return EMPTY_QUESTIONS;
    const filtered = questions.filter((q) => q.sessionId === activeSessionId);
    return filtered.length > 0 ? filtered : EMPTY_QUESTIONS;
  }, [questions, activeSessionId]);

  return {
    projects,
    setProjects,
    activeProjectId,
    setActiveProjectId: setActiveProject,
    activeSessionId,
    setActiveSessionId: setActiveSession,
    trustModalProjectId,
    setTrustModalProjectId,
    trustModalProject,
    activeProject,
    activeEntry,
    runningSessions,
    setRunningSessions,
    stoppingSessions,
    setStoppingSessions,
    setLedger,
    setApprovals,
    setQuestions,
    draftOverride,
    activePendingAttachments,
    activeAttachmentError,
    activeSlashResult,
    slashCatalogVersion,
    setSlashCatalogVersion,
    bumpSlashCatalogVersion,
    liveSlashCatalogs,
    setLiveSlashCatalogs,
    toasts,
    pendingBySession,
    totalPending,
    sessionApprovals,
    sessionQuestions,
    tombstonesRef,
    sessionFencesRef,
    runningSessionsRef,
    activeProjectRef,
    activeSessionRef,
    wsRef,
    clearSessionDeltaBufRef,
    notify,
    refreshProjects,
    maybePromptTrustForProject,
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
    handleDecideApproval,
    handleAnswerQuestion,
    handleArtifactChanged,
    handleArtifactDeleted,
    handleArtifactsSynced,
    restoreRewoundDraft,
  };
}
