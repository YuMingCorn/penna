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
import {
  BUILTIN_SLASH_COMMANDS,
  ChatView,
  type ChatViewHandle,
  type DraftOverride,
} from "./components/ChatView";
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
  LoadedSkillRef,
  PendingApproval,
  PendingQuestion,
  PermissionMode,
  ProjectEntry,
  RunningSnapshotPayload,
  SlashCatalogPayload,
  SlashResultCardData,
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

function findCleanBreak(buf: string, target: number): number {
  let idx = Math.min(buf.length, Math.max(1, target));
  if (idx >= buf.length) return buf.length;
  const minBack = Math.max(1, idx - 20);
  for (let i = idx; i >= minBack; i -= 1) {
    if (/\s/.test(buf[i - 1])) {
      idx = i;
      break;
    }
  }
  // Avoid splitting a UTF-16 surrogate pair.
  if (idx > 0 && idx < buf.length) {
    const code = buf.charCodeAt(idx - 1);
    if (code >= 0xd800 && code <= 0xdbff) {
      idx += 1;
    }
  }
  return Math.min(buf.length, Math.max(1, idx));
}

function splitPacedDelta(buf: string): [string, string] {
  if (buf.length <= 64) return [buf, ""];
  if (buf.length > 2000) {
    const fastLen = Math.min(buf.length, Math.ceil(buf.length * 0.35));
    const cut = findCleanBreak(buf, fastLen);
    return [buf.slice(0, cut), buf.slice(cut)];
  }
  const target = Math.min(160, Math.max(48, Math.round(48 + (buf.length - 64) * 0.08)));
  if (target >= buf.length) return [buf, ""];
  const cut = findCleanBreak(buf, target);
  return [buf.slice(0, cut), buf.slice(cut)];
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
  const [stoppingSessions, setStoppingSessions] = useState<Set<string>>(new Set());
  const [approvals, setApprovals] = useState<PendingApproval[]>([]);
  const [questions, setQuestions] = useState<PendingQuestion[]>([]);
  const [draftOverride, setDraftOverride] = useState<DraftOverride | null>(null);
  const [pendingAttachmentsBySession, setPendingAttachmentsBySession] = useState<
    Record<string, PendingAttachment[]>
  >({});
  const [attachmentErrorBySession, setAttachmentErrorBySession] = useState<
    Record<string, string>
  >({});
  const [slashResultBySession, setSlashResultBySession] = useState<
    Record<string, SlashResultCardData | null>
  >({});
  const [slashCatalogVersion, setSlashCatalogVersion] = useState(0);
  const [liveSlashCatalogs, setLiveSlashCatalogs] = useState<
    Record<string, SlashCatalogPayload>
  >({});
  const [toasts, setToasts] = useState<ToastItem[]>([]);

  const chatViewRef = useRef<ChatViewHandle | null>(null);
  const tombstonesRef = useRef<Set<string>>(new Set());
  const promptedTrustIdsRef = useRef<Set<string>>(new Set());
  const wsRef = useRef<PennaWsClient | null>(null);
  const deltaBufRef = useRef<PendingDeltas>({ text: {}, thinking: {} });
  const deltaRafRef = useRef<number | null>(null);
  const runningSessionsRef = useRef<Set<string>>(new Set());
  const activeProjectRef = useRef(activeProjectId);
  const activeSessionRef = useRef(activeSessionId);
  const activeTabRef = useRef(activeTab);
  const prevTabRef = useRef<ViewTab>(activeTab);
  const draftRevRef = useRef(0);
  activeProjectRef.current = activeProjectId;
  activeSessionRef.current = activeSessionId;
  activeTabRef.current = activeTab;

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

  const hasBufferedDeltas = useCallback(() => {
    const { text, thinking } = deltaBufRef.current;
    for (const k in text) {
      if (text[k]) return true;
    }
    for (const k in thinking) {
      if (thinking[k]) return true;
    }
    return false;
  }, []);

  const clearSessionDeltaBuf = useCallback(
    (sid: string) => {
      delete deltaBufRef.current.text[sid];
      delete deltaBufRef.current.thinking[sid];
      if (!hasBufferedDeltas() && deltaRafRef.current !== null) {
        window.cancelAnimationFrame(deltaRafRef.current);
        deltaRafRef.current = null;
      }
    },
    [hasBufferedDeltas]
  );

  // Flush coalesced streaming deltas on animation frames with gentle burst pacing.
  const flushDeltas = useCallback(() => {
    deltaRafRef.current = null;
    const textMap = deltaBufRef.current.text;
    const thinkMap = deltaBufRef.current.thinking;
    const sids = new Set([...Object.keys(textMap), ...Object.keys(thinkMap)]);
    if (sids.size === 0) return;

    const emitText: Record<string, string> = {};
    const emitThink: Record<string, string> = {};
    const nextTextBuf: Record<string, string> = {};
    const nextThinkBuf: Record<string, string> = {};
    let hasMore = false;

    for (const sid of sids) {
      if (!runningSessionsRef.current.has(sid)) continue;
      const rawT = textMap[sid] ?? "";
      const rawTh = thinkMap[sid] ?? "";
      if (rawT) {
        const [head, rest] = splitPacedDelta(rawT);
        emitText[sid] = head;
        if (rest) {
          nextTextBuf[sid] = rest;
          hasMore = true;
        }
      }
      if (rawTh) {
        const [head, rest] = splitPacedDelta(rawTh);
        emitThink[sid] = head;
        if (rest) {
          nextThinkBuf[sid] = rest;
          hasMore = true;
        }
      }
    }

    deltaBufRef.current = { text: nextTextBuf, thinking: nextThinkBuf };

    const emitSids = new Set([...Object.keys(emitText), ...Object.keys(emitThink)]);
    if (emitSids.size > 0) {
      setLedger((prev) => {
        let changed = false;
        const next = { ...prev };
        for (const sid of emitSids) {
          const cur = next[sid];
          if (!cur || !cur.running) continue;
          const addT = emitText[sid] ?? "";
          const addTh = emitThink[sid] ?? "";
          if (!addT && !addTh) continue;
          changed = true;
          next[sid] = {
            ...cur,
            streamText: cur.streamText + addT,
            streamThinking: cur.streamThinking + addTh,
          };
        }
        return changed ? next : prev;
      });
    }

    if (hasMore && hasBufferedDeltas()) {
      deltaRafRef.current = window.requestAnimationFrame(flushDeltas);
    }
  }, [hasBufferedDeltas]);

  const queueDelta = useCallback(
    (kind: "text" | "thinking", sid: string, chunk: string) => {
      if (!chunk || !runningSessionsRef.current.has(sid)) return;
      deltaBufRef.current[kind][sid] = (deltaBufRef.current[kind][sid] ?? "") + chunk;
      if (deltaRafRef.current === null) {
        deltaRafRef.current = window.requestAnimationFrame(flushDeltas);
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
        runningSessionsRef.current = runSet;
        setRunningSessions(runSet);
        setStoppingSessions((prev) => {
          let changed = false;
          const copy = new Set(prev);
          for (const sid of copy) {
            if (!runSet.has(sid)) {
              copy.delete(sid);
              changed = true;
            }
          }
          return changed ? copy : prev;
        });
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
          setSlashCatalogVersion((v) => v + 1);
        }
        return;
      }

      if (type === "skills_updated") {
        const pid = String(frame.projectId ?? "");
        if (pid && Array.isArray(frame.skills) && Array.isArray(frame.commands)) {
          const payload: SlashCatalogPayload = {
            projectId: pid,
            trusted: Boolean(frame.trusted),
            commands: frame.commands as SlashCatalogPayload["commands"],
            skills: frame.skills as SlashCatalogPayload["skills"],
            errors: Array.isArray(frame.errors)
              ? frame.errors.map((e) => String(e))
              : [],
          };
          setLiveSlashCatalogs((prev) => ({ ...prev, [pid]: payload }));
          setSlashCatalogVersion((v) => v + 1);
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
          runningSessionsRef.current.delete(sid);
          clearSessionDeltaBuf(sid);
          setStoppingSessions((prev) => {
            if (!prev.has(sid)) return prev;
            const copy = new Set(prev);
            copy.delete(sid);
            return copy;
          });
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
        const serverSkills = Array.isArray(frame.skills)
          ? (frame.skills as LoadedSkillRef[])
          : null;
        const displayContent =
          typeof frame.displayContent === "string" ? frame.displayContent : null;
        if (!optId || (!serverAtts && !serverSkills && displayContent === null)) return;
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return {
            ...prev,
            [sid]: {
              ...cur,
              messages: cur.messages.map((m) =>
                m.optimisticId === optId
                  ? {
                      ...m,
                      ...(serverAtts ? { attachments: serverAtts } : {}),
                      ...(serverSkills ? { skills: serverSkills } : {}),
                      ...(displayContent !== null ? { content: displayContent } : {}),
                    }
                  : m
              ),
            },
          };
        });
        return;
      }

      if (type === "session_running") {
        const running = Boolean(frame.running);
        const now = Date.now();
        const serverMessages = Array.isArray(frame.messages)
          ? (frame.messages as WebMessage[])
          : null;

        if (running) {
          runningSessionsRef.current.add(sid);
          clearSessionDeltaBuf(sid);
        } else {
          runningSessionsRef.current.delete(sid);
          clearSessionDeltaBuf(sid);
          setStoppingSessions((prev) => {
            if (!prev.has(sid)) return prev;
            const copy = new Set(prev);
            copy.delete(sid);
            return copy;
          });
        }

        setRunningSessions((prev) => {
          const copy = new Set(prev);
          if (running) copy.add(sid);
          else copy.delete(sid);
          return copy;
        });

        setLedger((prev) => {
          const cur = prev[sid] ?? createEmptyEntry(pid, sid);
          const startOptId = String(frame.optimisticId ?? "");
          const startAtts = Array.isArray(frame.attachments)
            ? (frame.attachments as WebAttachment[])
            : null;
          const startSkills = Array.isArray(frame.skills)
            ? (frame.skills as LoadedSkillRef[])
            : null;
          const startDisplayContent =
            typeof frame.displayContent === "string" ? frame.displayContent : null;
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
          if (
            running &&
            startOptId &&
            (startAtts || startSkills || startDisplayContent !== null)
          ) {
            nextEntry.messages = cur.messages.map((m) =>
              m.optimisticId === startOptId
                ? {
                    ...m,
                    ...(startAtts ? { attachments: startAtts } : {}),
                    ...(startSkills ? { skills: startSkills } : {}),
                    ...(startDisplayContent !== null ? { content: startDisplayContent } : {}),
                  }
                : m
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
        clearSessionDeltaBuf(sid);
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
    [
      clearSessionDeltaBuf,
      loadSessionDetail,
      notify,
      queueDelta,
      refreshProjects,
    ]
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
      if (deltaRafRef.current !== null) {
        window.cancelAnimationFrame(deltaRafRef.current);
        deltaRafRef.current = null;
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
      runningSessionsRef.current.delete(sessionId);
      clearSessionDeltaBuf(sessionId);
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
    [clearSessionDeltaBuf, loadSessionDetail, notify, refreshProjects]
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

  const ledgerRef = useRef(ledger);
  ledgerRef.current = ledger;
  const projectsRef = useRef(projects);
  projectsRef.current = projects;

  const handleDismissSlashResult = useCallback(() => {
    const sid = activeSessionRef.current;
    if (!sid) return;
    setSlashResultBySession((prev) => ({ ...prev, [sid]: null }));
  }, []);

  const handleRunSlashCommand = useCallback(
    async (command: string, args: string) => {
      const rawCmd = command.trim().toLowerCase();
      const cmd = rawCmd.startsWith("/") ? rawCmd : `/${rawCmd}`;
      const trimmedArgs = args.trim();
      const pid = activeProjectRef.current;
      const sid = activeSessionRef.current;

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
        const key = trimmedArgs.toLowerCase();
        const modeMap: Record<string, PermissionMode> = {
          default: "default",
          acceptedits: "acceptEdits",
          auto: "auto",
          plan: "plan",
        };
        const norm = modeMap[key];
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
        const available = sid ? ledgerRef.current[sid]?.availableModels ?? [] : [];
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

      if (cmd === "/trust") {
        const proj = projectsRef.current.find((p) => p.id === pid);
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
          setSlashResultBySession((prev) => ({
            ...prev,
            [sid]: {
              command: "/help",
              title: "Slash 指令與 Skills 說明",
              markdown: lines.join("\n"),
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
    },
    [handleChangeMode, handleChangeModel, handleCreateSession, loadSessionDetail, notify]
  );

  const handleRunSlashCommandVoid = useCallback(
    (command: string, args: string) => {
      void handleRunSlashCommand(command, args);
    },
    [handleRunSlashCommand]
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
        const res = await api.sendMessage(pid, sid, {
          text,
          optimisticId,
          attachmentIds: attachmentIds.length > 0 ? attachmentIds : undefined,
          workspacePaths: workspacePaths.length > 0 ? workspacePaths : undefined,
        });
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
    setStoppingSessions((prev) => {
      if (prev.has(sid)) return prev;
      const copy = new Set(prev);
      copy.add(sid);
      return copy;
    });
    wsRef.current?.sendImmediate({
      type: "stop",
      projectId: pid,
      sessionId: sid,
    });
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

  const handleStopVoid = useCallback(() => {
    void handleStop();
  }, [handleStop]);

  const handleChangeModeVoid = useCallback(
    (mode: PermissionMode) => {
      void handleChangeMode(mode);
    },
    [handleChangeMode]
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
            <PluginsPanel
              projectId={activeProjectId}
              onNotify={notify}
              onPluginsChanged={() => setSlashCatalogVersion((v) => v + 1)}
            />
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
