/** WebSocket stream lifecycle, reconnect snapshot sync, RAF delta pacing, and frame dispatcher. */

import type React from "react";
import { useCallback, useEffect, useRef, useState } from "react";
import { api, PennaWsClient, type WsStatus } from "../api/client";
import {
  collectUnprojectedMemoryEvents,
  createEmptyEntry,
  mergeCompactionMetadata,
  nextFenceTimestamp,
  reconcileRunningSnapshotEntry,
  recordSessionFence,
  type SessionLedgerEntry,
} from "../state/ledger";
import { applyHarnessWsFrame, HARNESS_WS_FRAME_TYPES } from "./harnessWsFrames";
import type {
  LoadedSkillRef,
  PendingApproval,
  PendingQuestion,
  PermissionMode,
  ProjectEntry,
  QueuedTurn,
  RunningSnapshotPayload,
  SessionTaskInfo,
  SlashCatalogPayload,
  SubagentRow,
  WebAttachment,
  WebMessage,
  WorkspaceTrustInfo,
  WsFrame,
} from "../types";

interface PendingDeltas {
  text: Record<string, string>;
  thinking: Record<string, string>;
}

export function findCleanBreak(buf: string, target: number): number {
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

export function splitPacedDelta(buf: string): [string, string] {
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

export interface UseWebSocketStreamOptions {
  wsRef: React.MutableRefObject<PennaWsClient | null>;
  clearSessionDeltaBufRef: React.MutableRefObject<(sid: string) => void>;
  tombstonesRef: React.MutableRefObject<Set<string>>;
  sessionFencesRef: React.MutableRefObject<Map<string, number>>;
  runningSessionsRef: React.MutableRefObject<Set<string>>;
  activeProjectRef: React.MutableRefObject<string>;
  activeSessionRef: React.MutableRefObject<string>;
  setProjects: React.Dispatch<React.SetStateAction<ProjectEntry[]>>;
  setActiveProjectId: (projectId: string) => void;
  setActiveSessionId: (sessionId: string) => void;
  setLedger: React.Dispatch<React.SetStateAction<Record<string, SessionLedgerEntry>>>;
  setRunningSessions: React.Dispatch<React.SetStateAction<Set<string>>>;
  setStoppingSessions: React.Dispatch<React.SetStateAction<Set<string>>>;
  setApprovals: React.Dispatch<React.SetStateAction<PendingApproval[]>>;
  setQuestions: React.Dispatch<React.SetStateAction<PendingQuestion[]>>;
  setSlashCatalogVersion: React.Dispatch<React.SetStateAction<number>>;
  setLiveSlashCatalogs: React.Dispatch<React.SetStateAction<Record<string, SlashCatalogPayload>>>;
  refreshProjects: () => Promise<ProjectEntry[]>;
  loadSessionDetail: (projectId: string, sessionId: string) => Promise<void>;
  maybePromptTrustForProject: (proj: ProjectEntry | undefined) => void;
  notify: (text: string, isError?: boolean) => void;
}

export function useWebSocketStream({
  wsRef,
  clearSessionDeltaBufRef,
  tombstonesRef,
  sessionFencesRef,
  runningSessionsRef,
  activeProjectRef,
  activeSessionRef,
  setProjects,
  setActiveProjectId,
  setActiveSessionId,
  setLedger,
  setRunningSessions,
  setStoppingSessions,
  setApprovals,
  setQuestions,
  setSlashCatalogVersion,
  setLiveSlashCatalogs,
  refreshProjects,
  loadSessionDetail,
  maybePromptTrustForProject,
  notify,
}: UseWebSocketStreamOptions): { wsStatus: WsStatus } {
  const [wsStatus, setWsStatus] = useState<WsStatus>("connecting");
  const deltaBufRef = useRef<PendingDeltas>({ text: {}, thinking: {} });
  const deltaRafRef = useRef<number | null>(null);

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

  clearSessionDeltaBufRef.current = clearSessionDeltaBuf;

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
  }, [hasBufferedDeltas, runningSessionsRef, setLedger]);

  const queueDelta = useCallback(
    (kind: "text" | "thinking", sid: string, chunk: string) => {
      if (!chunk || !runningSessionsRef.current.has(sid)) return;
      deltaBufRef.current[kind][sid] = (deltaBufRef.current[kind][sid] ?? "") + chunk;
      if (deltaRafRef.current === null) {
        deltaRafRef.current = window.requestAnimationFrame(flushDeltas);
      }
    },
    [flushDeltas, runningSessionsRef]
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
        for (const bufSid of Object.keys(deltaBufRef.current.text)) {
          if (!runSet.has(bufSid)) delete deltaBufRef.current.text[bufSid];
        }
        for (const bufSid of Object.keys(deltaBufRef.current.thinking)) {
          if (!runSet.has(bufSid)) delete deltaBufRef.current.thinking[bufSid];
        }
        if (!hasBufferedDeltas() && deltaRafRef.current !== null) {
          window.cancelAnimationFrame(deltaRafRef.current);
          deltaRafRef.current = null;
        }
        setLedger((prev) => {
          const next = { ...prev };
          for (const [sid, rows] of Object.entries(snap.subagentsBySession ?? {})) {
            if (next[sid]) {
              next[sid] = { ...next[sid], subagents: rows };
            }
          }
          for (const [sid, activities] of Object.entries(snap.memoryActivitiesBySession ?? {})) {
            if (next[sid]) {
              next[sid] = { ...next[sid], memoryActivities: activities };
            }
          }
          for (const [sid, queued] of Object.entries(snap.queuedTurnsBySession ?? {})) {
            if (next[sid]) {
              next[sid] = { ...next[sid], queuedTurns: queued };
            }
          }
          for (const sid of Object.keys(next)) {
            next[sid] = reconcileRunningSnapshotEntry(next[sid], runSet.has(sid));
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
          setProjects((prev) => prev.map((p) => (p.id === pid ? { ...p, trust } : p)));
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
            errors: Array.isArray(frame.errors) ? frame.errors.map((e) => String(e)) : [],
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
        const now = nextFenceTimestamp();
        recordSessionFence(sessionFencesRef.current, sid, now);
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
            queuedTurns: Array.isArray(frame.queuedTurns)
              ? (frame.queuedTurns as QueuedTurn[])
              : cur.queuedTurns,
            entryFence: Math.max(cur.entryFence, now),
            lastError: running ? "" : cur.lastError,
            lastNotice: running ? "" : cur.lastNotice,
            streamText: "",
            streamThinking: "",
            streamToolCalls: [],
            streamToolResults: {},
            streamMemoryEvents: [],
            liveCompaction: null,
            sidecarStatus:
              running && cur.sidecarStatus?.status === "ready" ? null : cur.sidecarStatus,
          };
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
            const { messages: enrichedMessages, fallbackMessage } = mergeCompactionMetadata(
              serverMessages,
              cur.liveCompaction,
              sid
            );
            const unprojectedMem = collectUnprojectedMemoryEvents(
              enrichedMessages,
              cur.streamMemoryEvents
            );
            const extraEphemeral: WebMessage[] = [...cur.ephemeralEvents];
            if (fallbackMessage) {
              extraEphemeral.push(fallbackMessage);
            }
            if (unprojectedMem.length > 0) {
              extraEphemeral.push({
                slotId: `${sid}:mem:${now}`,
                role: "system",
                eventKind: "memory",
                content: "",
                memoryEvents: unprojectedMem,
              });
            }
            nextEntry.messages = enrichedMessages;
            nextEntry.ephemeralEvents = extraEphemeral;
          }
          return { ...prev, [sid]: nextEntry };
        });

        if (!running) void refreshProjects();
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
          if (!cur || cur.streamToolCalls.some((t) => t.id === id)) return prev;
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
                  exitCode: typeof frame.exitCode === "number" ? frame.exitCode : null,
                  durationS: typeof frame.durationS === "number" ? frame.durationS : undefined,
                  outputPath: typeof frame.outputPath === "string" ? frame.outputPath : undefined,
                  truncated: Boolean(frame.truncated),
                  fullLength: typeof frame.fullLength === "number" ? frame.fullLength : undefined,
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
        return;
      }

      if (type === "queue_updated") {
        const items = Array.isArray(frame.queuedTurns) ? (frame.queuedTurns as QueuedTurn[]) : [];
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return { ...prev, [sid]: { ...cur, queuedTurns: items } };
        });
        return;
      }

      if (type === "tasks_updated") {
        const items = Array.isArray(frame.tasks) ? (frame.tasks as SessionTaskInfo[]) : [];
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          return { ...prev, [sid]: { ...cur, tasks: items } };
        });
        return;
      }

      if (HARNESS_WS_FRAME_TYPES.has(type)) {
        setLedger((prev) => {
          const cur = prev[sid];
          if (!cur) return prev;
          const updated = applyHarnessWsFrame(cur, sid, frame);
          return updated === cur ? prev : { ...prev, [sid]: updated };
        });
      }
    },
    [
      activeProjectRef,
      activeSessionRef,
      clearSessionDeltaBuf,
      hasBufferedDeltas,
      loadSessionDetail,
      notify,
      queueDelta,
      refreshProjects,
      runningSessionsRef,
      setApprovals,
      setLedger,
      setLiveSlashCatalogs,
      setProjects,
      setQuestions,
      setRunningSessions,
      setSlashCatalogVersion,
      setStoppingSessions,
      sessionFencesRef,
      tombstonesRef,
    ]
  );

  useEffect(() => {
    let cancelled = false;
    const client = new PennaWsClient(handleWsFrame, setWsStatus);
    wsRef.current = client;
    client.connect();

    void (async () => {
      const list = await refreshProjects();
      if (cancelled) return;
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
            if (cancelled) return;
            await refreshProjects();
            if (cancelled) return;
            setActiveSessionId(created.sessionId);
            await loadSessionDetail(firstProj.id, created.sessionId);
          } catch {
          }
        }
      }
    })();

    return () => {
      cancelled = true;
      if (deltaRafRef.current !== null) {
        window.cancelAnimationFrame(deltaRafRef.current);
        deltaRafRef.current = null;
      }
      client.close();
      if (wsRef.current === client) {
        wsRef.current = null;
      }
    };
  }, [
    handleWsFrame,
    loadSessionDetail,
    maybePromptTrustForProject,
    refreshProjects,
    setActiveProjectId,
    setActiveSessionId,
    wsRef,
  ]);

  return { wsStatus };
}
