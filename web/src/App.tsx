/** Root Penna Web Studio IDE workbench wiring Activity Rail, Folder Picker, Workspace Trust, Command Palette, and all views. */

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  FolderOpen,
  GitBranch,
  PanelLeft,
  Plus,
  Search,
  Shield,
  ShieldAlert,
  ShieldCheck,
} from "lucide-react";
import { api, PennaWsClient, type WsStatus } from "./api/client";
import { isRasterImagePath } from "./api/imagePrep";
import { ChatView, type DraftOverride } from "./components/ChatView";
import { CommandPalette, type PaletteCommand } from "./components/CommandPalette";
import { FilesView } from "./components/FilesView";
import { FolderPickerModal } from "./components/FolderPickerModal";
import { MemoryPanel } from "./components/MemoryPanel";
import { ModelsSettingsPanel } from "./components/ModelsSettingsPanel";
import { PennaWordmark, PixelQuill } from "./components/PixelQuill";
import { PluginsPanel } from "./components/PluginsPanel";
import { RewindPanel } from "./components/RewindPanel";
import { NAV_ITEMS, Sidebar } from "./components/Sidebar";
import { SubagentsPanel } from "./components/SubagentsPanel";
import { WorkspaceTrustModal } from "./components/WorkspaceTrustModal";
import {
  createEmptyEntry,
  draftStore,
  giveBackAttachments,
  reconcileSessionSnapshot,
  toOptimisticWebAttachment,
  type PendingAttachment,
  type SessionLedgerEntry,
} from "./state/ledger";
import type {
  PendingApproval,
  PendingQuestion,
  PermissionMode,
  ProjectEntry,
  RunningSnapshotPayload,
  SubagentRow,
  ViewTab,
  WebAttachment,
  WebMessage,
  WorkspaceTrustInfo,
  WsFrame,
} from "./types";

interface ToastItem {
  id: number;
  text: string;
  isError?: boolean;
}

interface PendingDeltas {
  text: Record<string, string>;
  thinking: Record<string, string>;
}

const EMPTY_ATTACHMENTS: PendingAttachment[] = [];
const EMPTY_APPROVALS: PendingApproval[] = [];
const EMPTY_QUESTIONS: PendingQuestion[] = [];

const TAB_SHORTCUT_ORDER: ViewTab[] = [
  "chat",
  "files",
  "rewind",
  "subagents",
  "models",
  "memory",
  "plugins",
];

export const App: React.FC = () => {
  const [projects, setProjects] = useState<ProjectEntry[]>([]);
  const [activeProjectId, setActiveProjectId] = useState("");
  const [activeSessionId, setActiveSessionId] = useState("");
  const [activeTab, setActiveTab] = useState<ViewTab>("chat");
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [wsStatus, setWsStatus] = useState<WsStatus>("connecting");

  // Modals & Command Palette
  const [folderPickerOpen, setFolderPickerOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [trustModalProjectId, setTrustModalProjectId] = useState<string | null>(null);

  // Single Reconciliation Ledger keyed by sessionId
  const [ledger, setLedger] = useState<Record<string, SessionLedgerEntry>>({});
  const [runningSessions, setRunningSessions] = useState<Set<string>>(new Set());
  const [approvals, setApprovals] = useState<PendingApproval[]>([]);
  const [questions, setQuestions] = useState<PendingQuestion[]>([]);
  const [draftOverride, setDraftOverride] = useState<DraftOverride | null>(null);
  const [pendingAttachmentsBySession, setPendingAttachmentsBySession] = useState<
    Record<string, PendingAttachment[]>
  >({});
  const [attachmentErrorBySession, setAttachmentErrorBySession] = useState<
    Record<string, string>
  >({});
  const [toasts, setToasts] = useState<ToastItem[]>([]);

  const tombstonesRef = useRef<Set<string>>(new Set());
  const promptedTrustIdsRef = useRef<Set<string>>(new Set());
  const wsRef = useRef<PennaWsClient | null>(null);
  const deltaBufRef = useRef<PendingDeltas>({ text: {}, thinking: {} });
  const deltaTimerRef = useRef<number | null>(null);
  const activeProjectRef = useRef(activeProjectId);
  const activeSessionRef = useRef(activeSessionId);
  const activeTabRef = useRef(activeTab);
  const draftRevRef = useRef(0);
  activeProjectRef.current = activeProjectId;
  activeSessionRef.current = activeSessionId;
  activeTabRef.current = activeTab;

  const notify = useCallback((text: string, isError = false) => {
    const id = Date.now() + Math.random();
    setToasts((prev) => [...prev.slice(-3), { id, text, isError }]);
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
      const requestedAt = Date.now();
      try {
        const detail = await api.getSession(projectId, sessionId);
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
        setRunningSessions((prev) => {
          const copy = new Set(prev);
          if (detail.running) copy.add(sessionId);
          else copy.delete(sessionId);
          return copy;
        });
      } catch (err) {
        notify(err instanceof Error ? err.message : "載入對話失敗", true);
      }
    },
    [notify]
  );

  // Flush coalesced streaming deltas at ~30fps (33ms cadence)
  const flushDeltas = useCallback(() => {
    deltaTimerRef.current = null;
    const textMap = deltaBufRef.current.text;
    const thinkMap = deltaBufRef.current.thinking;
    const sids = new Set([...Object.keys(textMap), ...Object.keys(thinkMap)]);
    if (sids.size === 0) return;
    deltaBufRef.current = { text: {}, thinking: {} };

    setLedger((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const sid of sids) {
        const cur = next[sid];
        if (!cur) continue;
        changed = true;
        next[sid] = {
          ...cur,
          streamText: cur.streamText + (textMap[sid] ?? ""),
          streamThinking: cur.streamThinking + (thinkMap[sid] ?? ""),
        };
      }
      return changed ? next : prev;
    });
  }, []);

  const queueDelta = useCallback(
    (kind: "text" | "thinking", sid: string, chunk: string) => {
      if (!chunk) return;
      deltaBufRef.current[kind][sid] = (deltaBufRef.current[kind][sid] ?? "") + chunk;
      if (deltaTimerRef.current === null) {
        deltaTimerRef.current = window.setTimeout(flushDeltas, 33);
      }
    },
    [flushDeltas]
  );

  const handleWsFrame = useCallback(
    (frame: WsFrame) => {
      const type = frame.type;
      if (type === "running_snapshot") {
        const snap = frame as unknown as RunningSnapshotPayload;
        const runSet = new Set(snap.runningSessions.map((r) => r.sessionId));
        setRunningSessions(runSet);
        setApprovals(snap.pendingApprovals ?? []);
        setQuestions(snap.pendingQuestions ?? []);
        setLedger((prev) => {
          const next = { ...prev };
          for (const [sid, rows] of Object.entries(snap.subagentsBySession ?? {})) {
            if (next[sid]) {
              next[sid] = { ...next[sid], subagents: rows };
            }
          }
          for (const sid of Object.keys(next)) {
            const isRun = runSet.has(sid);
            if (next[sid].running !== isRun) {
              next[sid] = { ...next[sid], running: isRun };
            }
          }
          return next;
        });
        if (activeProjectRef.current && activeSessionRef.current) {
          void loadSessionDetail(activeProjectRef.current, activeSessionRef.current);
        }
        return;
      }

      if (type === "project_trust_updated") {
        const pid = String(frame.projectId ?? "");
        const trust = frame.trust as WorkspaceTrustInfo | undefined;
        if (pid && trust) {
          setProjects((prev) =>
            prev.map((p) => (p.id === pid ? { ...p, trust } : p))
          );
        }
        return;
      }

      if (type === "approval_show") {
        const item = frame.approval as PendingApproval | undefined;
        if (!item) return;
        setApprovals((prev) =>
          prev.some((a) => a.requestId === item.requestId) ? prev : [...prev, item]
        );
        return;
      }

      if (type === "approval_resolved") {
        const reqId = String(frame.requestId ?? "");
        setApprovals((prev) => prev.filter((a) => a.requestId !== reqId));
        return;
      }

      if (type === "question_show") {
        const item = frame.question as PendingQuestion | undefined;
        if (!item) return;
        setQuestions((prev) =>
          prev.some((q) => q.requestId === item.requestId) ? prev : [...prev, item]
        );
        return;
      }

      if (type === "question_resolved") {
        const reqId = String(frame.requestId ?? "");
        setQuestions((prev) => prev.filter((q) => q.requestId !== reqId));
        return;
      }

      const sid = String(frame.sessionId ?? "");
      const pid = String(frame.projectId ?? "");

      if (type === "session_created" || type === "session_deleted") {
        if (type === "session_deleted" && sid) {
          tombstonesRef.current.add(sid);
          setLedger((prev) => {
            const copy = { ...prev };
            delete copy[sid];
            return copy;
          });
        }
        void refreshProjects();
        return;
      }

      if (!sid) return;

      if (type === "text_delta") {
        queueDelta("text", sid, String(frame.text ?? ""));
        return;
      }

      if (type === "thinking_delta") {
        queueDelta("thinking", sid, String(frame.text ?? ""));
        return;
      }

      if (type === "user_message") {
        const optId = String(frame.optimisticId ?? "");
        const serverAtts = Array.isArray(frame.attachments)
          ? (frame.attachments as WebAttachment[])
          : null;
        if (!optId || !serverAtts) return;
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return {
            ...prev,
            [sid]: {
              ...cur,
              messages: cur.messages.map((m) =>
                m.optimisticId === optId ? { ...m, attachments: serverAtts } : m
              ),
            },
          };
        });
        return;
      }

      if (type === "session_running") {
        const running = Boolean(frame.running);
        const now = Date.now();
        setRunningSessions((prev) => {
          const copy = new Set(prev);
          if (running) copy.add(sid);
          else copy.delete(sid);
          return copy;
        });

        setLedger((prev) => {
          const cur = prev[sid] ?? createEmptyEntry(pid, sid);
          const serverMessages = Array.isArray(frame.messages)
            ? (frame.messages as WebMessage[])
            : null;
          const startOptId = String(frame.optimisticId ?? "");
          const startAtts = Array.isArray(frame.attachments)
            ? (frame.attachments as WebAttachment[])
            : null;
          const nextEntry: SessionLedgerEntry = {
            ...cur,
            running,
            mode: (frame.mode as PermissionMode) || cur.mode,
            modelNode: typeof frame.modelNode === "string" ? frame.modelNode : cur.modelNode,
            entryFence: Math.max(cur.entryFence, now),
            lastError: running ? "" : cur.lastError,
            lastNotice: running ? "" : cur.lastNotice,
          };
          nextEntry.streamText = "";
          nextEntry.streamThinking = "";
          nextEntry.streamToolCalls = [];
          nextEntry.streamToolResults = {};
          if (running && startOptId && startAtts) {
            nextEntry.messages = cur.messages.map((m) =>
              m.optimisticId === startOptId ? { ...m, attachments: startAtts } : m
            );
          }
          if (!running && serverMessages) {
            nextEntry.messages = serverMessages;
          }
          return { ...prev, [sid]: nextEntry };
        });

        if (!running) {
          void refreshProjects();
        }
        return;
      }

      if (type === "session_meta_updated") {
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return {
            ...prev,
            [sid]: {
              ...cur,
              mode: (frame.mode as PermissionMode) || cur.mode,
              modelNode: typeof frame.modelNode === "string" ? frame.modelNode : cur.modelNode,
            },
          };
        });
        return;
      }

      if (type === "stream_restart") {
        delete deltaBufRef.current.text[sid];
        delete deltaBufRef.current.thinking[sid];
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return {
            ...prev,
            [sid]: {
              ...cur,
              streamText: "",
              streamThinking: "",
              streamToolCalls: [],
              streamToolResults: {},
              lastNotice: `串流重試中（第 ${String(frame.attempt ?? 1)} 次 · ${String(
                frame.reason ?? ""
              )}）`,
            },
          };
        });
        return;
      }

      if (type === "tool_call_start") {
        const id = String(frame.id ?? "");
        const name = String(frame.name ?? "");
        if (!id) return;
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          if (cur.streamToolCalls.some((t) => t.id === id)) return prev;
          return {
            ...prev,
            [sid]: {
              ...cur,
              streamToolCalls: [
                ...cur.streamToolCalls,
                { id, name, args: {}, startedAt: Number(frame.startedAt ?? 0) },
              ],
            },
          };
        });
        return;
      }

      if (type === "tool_call") {
        const id = String(frame.id ?? "");
        const name = String(frame.name ?? "");
        const args = (frame.args as Record<string, unknown>) ?? {};
        if (!id) return;
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          const idx = cur.streamToolCalls.findIndex((t) => t.id === id);
          const updated =
            idx >= 0
              ? cur.streamToolCalls.map((t, i) => (i === idx ? { ...t, name, args } : t))
              : [...cur.streamToolCalls, { id, name, args }];
          return { ...prev, [sid]: { ...cur, streamToolCalls: updated } };
        });
        return;
      }

      if (type === "tool_progress") {
        const id = String(frame.toolCallId ?? "");
        const message = String(frame.message ?? "");
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return {
            ...prev,
            [sid]: {
              ...cur,
              streamToolCalls: cur.streamToolCalls.map((t) =>
                t.id === id ? { ...t, progress: message } : t
              ),
            },
          };
        });
        return;
      }

      if (type === "tool_result") {
        const id = String(frame.toolCallId ?? "");
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return {
            ...prev,
            [sid]: {
              ...cur,
              streamToolResults: {
                ...cur.streamToolResults,
                [id]: {
                  content: String(frame.content ?? ""),
                  isError: Boolean(frame.isError),
                  exitCode:
                    typeof frame.exitCode === "number" ? frame.exitCode : null,
                  durationS:
                    typeof frame.durationS === "number" ? frame.durationS : undefined,
                  outputPath:
                    typeof frame.outputPath === "string" ? frame.outputPath : undefined,
                  truncated: Boolean(frame.truncated),
                  fullLength:
                    typeof frame.fullLength === "number" ? frame.fullLength : undefined,
                },
              },
            },
          };
        });
        return;
      }

      if (type === "usage_update") {
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return {
            ...prev,
            [sid]: {
              ...cur,
              usage: {
                promptTokens: cur.usage.promptTokens + Number(frame.promptTokens ?? 0),
                completionTokens: cur.usage.completionTokens + Number(frame.completionTokens ?? 0),
                cachedTokens: cur.usage.cachedTokens + Number(frame.cachedTokens ?? 0),
              },
            },
          };
        });
        return;
      }

      if (type === "session_notice") {
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return { ...prev, [sid]: { ...cur, lastNotice: String(frame.text ?? "") } };
        });
        return;
      }

      if (type === "turn_error") {
        const message = String(frame.message ?? "Turn failed");
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return { ...prev, [sid]: { ...cur, lastError: message } };
        });
        notify(message, true);
        return;
      }

      if (type === "subagents_updated") {
        const rows = (frame.subagents as SubagentRow[]) ?? [];
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return { ...prev, [sid]: { ...cur, subagents: rows } };
        });
      }
    },
    [loadSessionDetail, notify, queueDelta, refreshProjects]
  );

  // Initial load + WebSocket lifecycle
  useEffect(() => {
    const client = new PennaWsClient(handleWsFrame, setWsStatus);
    wsRef.current = client;
    client.connect();

    void (async () => {
      const list = await refreshProjects();
      if (list.length > 0) {
        const firstProj = list[0];
        setActiveProjectId(firstProj.id);
        maybePromptTrustForProject(firstProj);
        if (firstProj.sessions.length > 0) {
          const firstSess = firstProj.sessions[0];
          setActiveSessionId(firstSess.id);
          await loadSessionDetail(firstProj.id, firstSess.id);
        } else {
          try {
            const created = await api.createSession(firstProj.id);
            await refreshProjects();
            setActiveSessionId(created.sessionId);
            await loadSessionDetail(firstProj.id, created.sessionId);
          } catch {
            // Leave empty state
          }
        }
      }
    })();

    return () => {
      if (deltaTimerRef.current !== null) {
        window.clearTimeout(deltaTimerRef.current);
      }
      client.close();
    };
  }, [handleWsFrame, loadSessionDetail, maybePromptTrustForProject, refreshProjects]);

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

  const handleSelectProject = useCallback(
    (projectId: string) => {
      setActiveProjectId(projectId);
      const proj = projects.find((p) => p.id === projectId);
      maybePromptTrustForProject(proj);
      if (proj && proj.sessions.length > 0) {
        const sid = proj.sessions[0].id;
        setActiveSessionId(sid);
        void loadSessionDetail(projectId, sid);
      } else {
        setActiveSessionId("");
      }
    },
    [loadSessionDetail, maybePromptTrustForProject, projects]
  );

  const handleSelectSession = useCallback(
    (projectId: string, sessionId: string) => {
      setActiveProjectId(projectId);
      setActiveSessionId(sessionId);
      void loadSessionDetail(projectId, sessionId);
    },
    [loadSessionDetail]
  );

  const handleCreateSession = useCallback(
    async (projectId: string) => {
      if (!projectId) return;
      try {
        const res = await api.createSession(projectId);
        await refreshProjects();
        setActiveProjectId(projectId);
        setActiveSessionId(res.sessionId);
        setActiveTab("chat");
        await loadSessionDetail(projectId, res.sessionId);
      } catch (err) {
        notify(err instanceof Error ? err.message : "無法建立對話", true);
      }
    },
    [loadSessionDetail, notify, refreshProjects]
  );

  const handleDeleteSession = useCallback(
    async (projectId: string, sessionId: string) => {
      if (!window.confirm("確定要刪除此對話嗎？本地 WAL 檔案將被移除。")) return;
      tombstonesRef.current.add(sessionId);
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
            setActiveSessionId(nextSess.id);
            await loadSessionDetail(projectId, nextSess.id);
          } else {
            setActiveSessionId("");
          }
        }
        notify("已刪除對話");
      } catch (err) {
        tombstonesRef.current.delete(sessionId);
        notify(err instanceof Error ? err.message : "刪除對話失敗", true);
      }
    },
    [loadSessionDetail, notify, refreshProjects]
  );

  const handleAddProject = async (path: string, name?: string) => {
    const res = await api.addProject(path, name);
    await refreshProjects();
    setActiveProjectId(res.project.id);
    if (res.project.sessions.length > 0) {
      const sid = res.project.sessions[0].id;
      setActiveSessionId(sid);
      await loadSessionDetail(res.project.id, sid);
    } else {
      await handleCreateSession(res.project.id);
    }
    notify(`已開啟資料夾「${res.project.name}」`);
    if (res.project.trust?.restricted) {
      promptedTrustIdsRef.current.add(res.project.id);
      setTrustModalProjectId(res.project.id);
    }
  };

  const handleDecideTrust = async (
    projectId: string,
    decision: "remember" | "session" | "restrict" | "revoke"
  ) => {
    try {
      const res = await api.updateProjectTrust(projectId, decision);
      setProjects((prev) =>
        prev.map((p) => (p.id === projectId ? { ...p, trust: res.trust } : p))
      );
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
  };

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
            setActiveProjectId("");
            setActiveSessionId("");
          }
        }
        notify("已從工作區清單移除");
      } catch (err) {
        notify(err instanceof Error ? err.message : "移除專案失敗", true);
      }
    },
    [handleSelectProject, notify, refreshProjects]
  );

  const handleOpenFolder = useCallback(() => setFolderPickerOpen(true), []);
  const handleOpenPalette = useCallback(() => setPaletteOpen(true), []);
  const handleInspectTrust = useCallback((proj: ProjectEntry) => {
    setTrustModalProjectId(proj.id);
  }, []);
  const handleCreateSessionVoid = useCallback(
    (pid: string) => {
      void handleCreateSession(pid);
    },
    [handleCreateSession]
  );
  const handleDeleteSessionVoid = useCallback(
    (pid: string, sid: string) => {
      void handleDeleteSession(pid, sid);
    },
    [handleDeleteSession]
  );
  const handleRemoveProjectVoid = useCallback(
    (pid: string) => {
      void handleRemoveProject(pid);
    },
    [handleRemoveProject]
  );

  const handleAddFiles = useCallback(
    (files: File[]) => {
      const pid = activeProjectRef.current;
      const sid = activeSessionRef.current;
      if (!pid || !sid || files.length === 0) return;
      setAttachmentErrorBySession((prev) => ({ ...prev, [sid]: "" }));

      for (const file of files) {
        const localId = `att-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const isImg =
          file.type.startsWith("image/") || isRasterImagePath(file.name || "");
        const previewUrl = isImg ? URL.createObjectURL(file) : undefined;
        const placeholder: PendingAttachment = {
          localId,
          kind: isImg ? "image" : "file",
          name: file.name || (isImg ? "clipboard.png" : "upload.bin"),
          mediaType: file.type || "application/octet-stream",
          byteSize: file.size,
          previewUrl,
          uploading: true,
        };
        setPendingAttachmentsBySession((prev) => ({
          ...prev,
          [sid]: [...(prev[sid] ?? []), placeholder],
        }));

        void (async () => {
          try {
            const uploaded = await api.uploadAttachment(pid, sid, file, file.name);
            setPendingAttachmentsBySession((prev) => ({
              ...prev,
              [sid]: (prev[sid] ?? []).map((item) =>
                item.localId === localId
                  ? {
                      ...item,
                      kind: uploaded.kind,
                      name: uploaded.name,
                      mediaType: uploaded.mediaType,
                      byteSize: uploaded.byteSize,
                      width: uploaded.width,
                      height: uploaded.height,
                      url: uploaded.url,
                      attachmentId: uploaded.id,
                      uploading: false,
                    }
                  : item
              ),
            }));
            if (previewUrl) {
              URL.revokeObjectURL(previewUrl);
            }
          } catch (err) {
            const msg = err instanceof Error ? err.message : "附件上傳失敗";
            if (previewUrl) {
              URL.revokeObjectURL(previewUrl);
            }
            setPendingAttachmentsBySession((prev) => ({
              ...prev,
              [sid]: (prev[sid] ?? []).filter((item) => item.localId !== localId),
            }));
            setAttachmentErrorBySession((prev) => ({ ...prev, [sid]: msg }));
            notify(msg, true);
          }
        })();
      }
    },
    [notify]
  );

  const handleAddWorkspaceFile = useCallback(
    (workspacePath: string, switchToChat = false) => {
      const pid = activeProjectRef.current;
      const sid = activeSessionRef.current;
      if (!pid || !sid || !workspacePath.trim()) return;
      const rel = workspacePath.trim();
      const isImg = isRasterImagePath(rel);
      const name = rel.split("/").pop() || rel;
      setAttachmentErrorBySession((prev) => ({ ...prev, [sid]: "" }));
      setPendingAttachmentsBySession((prev) => {
        const cur = prev[sid] ?? [];
        if (cur.some((a) => a.workspacePath === rel)) return prev;
        return {
          ...prev,
          [sid]: [
            ...cur,
            {
              localId: `ws-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
              kind: isImg ? "image" : "file",
              name,
              mediaType: isImg ? "image/*" : "application/octet-stream",
              byteSize: 0,
              workspacePath: rel,
              previewUrl: isImg ? api.previewUrl(pid, rel) : undefined,
              uploading: false,
            },
          ],
        };
      });
      if (switchToChat) {
        setActiveTab("chat");
        notify(`已附加 ${rel} 至對話`);
      }
    },
    [notify]
  );

  const handleRemoveAttachment = useCallback((localId: string) => {
    const sid = activeSessionRef.current;
    if (!sid) return;
    setPendingAttachmentsBySession((prev) => {
      const cur = prev[sid] ?? [];
      const removed = cur.find((a) => a.localId === localId);
      if (removed?.previewUrl && removed.previewUrl.startsWith("blob:")) {
        URL.revokeObjectURL(removed.previewUrl);
      }
      return { ...prev, [sid]: cur.filter((a) => a.localId !== localId) };
    });
  }, []);

  const handleAddWorkspaceFileInline = useCallback(
    (wp: string) => handleAddWorkspaceFile(wp, false),
    [handleAddWorkspaceFile]
  );

  const handleClearAttachmentError = useCallback(() => {
    const sid = activeSessionRef.current;
    if (!sid) return;
    setAttachmentErrorBySession((prev) => ({ ...prev, [sid]: "" }));
  }, []);

  const handleSend = useCallback(
    async (rawText: string) => {
      const text = rawText.trim();
      const sid = activeSessionRef.current;
      const pid = activeProjectRef.current;
      if (!pid || !sid) return;
      const curAtts = pendingAttachmentsBySession[sid] ?? [];
      if (curAtts.some((a) => a.uploading)) return;
      if (!text && curAtts.length === 0) return;

      const attachmentIds = curAtts
        .map((a) => a.attachmentId)
        .filter((x): x is string => Boolean(x));
      const workspacePaths = curAtts
        .map((a) => a.workspacePath)
        .filter((x): x is string => Boolean(x));
      const optimisticAttachments = curAtts.map(toOptimisticWebAttachment);
      const optimisticId = `opt-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      const now = Date.now();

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
        await api.sendMessage(pid, sid, {
          text,
          optimisticId,
          attachmentIds: attachmentIds.length > 0 ? attachmentIds : undefined,
          workspacePaths: workspacePaths.length > 0 ? workspacePaths : undefined,
        });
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
    [notify, pendingAttachmentsBySession]
  );

  const handleSendVoid = useCallback(
    (text: string) => {
      void handleSend(text);
    },
    [handleSend]
  );

  const handleStop = useCallback(async () => {
    const pid = activeProjectRef.current;
    const sid = activeSessionRef.current;
    if (!pid || !sid) return;
    wsRef.current?.sendImmediate({
      type: "stop",
      projectId: pid,
      sessionId: sid,
    });
    try {
      await api.stopSession(pid, sid);
    } catch (err) {
      notify(err instanceof Error ? err.message : "停止執行失敗", true);
    }
  }, [notify]);

  const handleStopVoid = useCallback(() => {
    void handleStop();
  }, [handleStop]);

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

  const handleChangeModeVoid = useCallback(
    (mode: PermissionMode) => {
      void handleChangeMode(mode);
    },
    [handleChangeMode]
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

  const handleChangeModelVoid = useCallback(
    (modelNode: string) => {
      void handleChangeModel(modelNode);
    },
    [handleChangeModel]
  );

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

  const pendingBySession = useMemo(() => {
    const map: Record<string, number> = {};
    for (const a of approvals) {
      map[a.sessionId] = (map[a.sessionId] ?? 0) + 1;
    }
    for (const q of questions) {
      map[q.sessionId] = (map[q.sessionId] ?? 0) + 1;
    }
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
  }, [activeProject, activeProjectId, handleChangeMode, handleCreateSession]);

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
          {/* Slim Restricted Mode Banner */}
          {activeProject?.trust?.restricted && (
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
              project={activeProject}
              entry={activeEntry}
              draftOverride={draftOverride}
              pendingAttachments={activePendingAttachments}
              attachmentError={activeAttachmentError}
              approvals={sessionApprovals}
              questions={sessionQuestions}
              onSend={handleSendVoid}
              onStop={handleStopVoid}
              onAddFiles={handleAddFiles}
              onAddWorkspaceFile={handleAddWorkspaceFileInline}
              onRemoveAttachment={handleRemoveAttachment}
              onClearAttachmentError={handleClearAttachmentError}
              onChangeMode={handleChangeModeVoid}
              onChangeModel={handleChangeModelVoid}
              onOpenFolder={handleOpenFolder}
              onOpenPalette={handleOpenPalette}
              onSelectTab={setActiveTab}
              onDecideApproval={handleDecideApproval}
              onAnswerQuestion={handleAnswerQuestion}
            />
          )}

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
                  draftStore.set(activeSessionId, restoredPrompt);
                  draftRevRef.current += 1;
                  setDraftOverride({
                    sessionId: activeSessionId,
                    text: restoredPrompt,
                    rev: draftRevRef.current,
                  });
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
            <PluginsPanel projectId={activeProjectId} onNotify={notify} />
          )}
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
