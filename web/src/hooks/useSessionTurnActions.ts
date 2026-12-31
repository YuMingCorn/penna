/** Turn submission, queue management, stop, draft restoration, and crash recovery actions for Web Studio. */

import type React from "react";
import { useCallback, useRef, useState } from "react";
import { api } from "../api/client";
import { BUILTIN_SLASH_COMMANDS, type DraftOverride } from "../components/ChatView";
import {
  createEmptyEntry,
  draftStore,
  giveBackAttachments,
  nextFenceTimestamp,
  recordSessionFence,
  toOptimisticWebAttachment,
  type PendingAttachment,
  type SessionLedgerEntry,
} from "../state/ledger";
import {
  clearEntryRecovery,
  formatRecoveredInboxDraft,
  mergeCancelledTurnsDraft,
  prependDraftText,
  stripCancelledQueuedTurns,
} from "./inboxStreamHelpers";
import type { ViewTab, WebMessage } from "../types";

export interface UseSessionTurnActionsOptions {
  activeProjectRef: React.MutableRefObject<string>;
  activeSessionRef: React.MutableRefObject<string>;
  activeTabRef: React.MutableRefObject<ViewTab>;
  ledgerRef: React.MutableRefObject<Record<string, SessionLedgerEntry>>;
  sessionFencesRef: React.MutableRefObject<Map<string, number>>;
  pendingAttachmentsBySession: Record<string, PendingAttachment[]>;
  setPendingAttachmentsBySession: React.Dispatch<
    React.SetStateAction<Record<string, PendingAttachment[]>>
  >;
  setAttachmentErrorBySession: React.Dispatch<React.SetStateAction<Record<string, string>>>;
  setLedger: React.Dispatch<React.SetStateAction<Record<string, SessionLedgerEntry>>>;
  setStoppingSessions: React.Dispatch<React.SetStateAction<Set<string>>>;
  handleRunSlashCommand: (command: string, args: string) => Promise<void>;
  notify: (text: string, isError?: boolean) => void;
}

export function useSessionTurnActions({
  activeProjectRef,
  activeSessionRef,
  activeTabRef,
  ledgerRef,
  sessionFencesRef,
  pendingAttachmentsBySession,
  setPendingAttachmentsBySession,
  setAttachmentErrorBySession,
  setLedger,
  setStoppingSessions,
  handleRunSlashCommand,
  notify,
}: UseSessionTurnActionsOptions) {
  const [draftOverride, setDraftOverride] = useState<DraftOverride | null>(null);
  const draftRevRef = useRef(0);
  const stoppingRef = useRef(false);
  const dismissingRecoveryRef = useRef(false);

  const applyRestoredDraft = useCallback(
    (sid: string, text: string, onlyIfActive = false) => {
      draftStore.set(sid, text);
      if (!onlyIfActive || (activeSessionRef.current === sid && activeTabRef.current === "chat")) {
        draftRevRef.current += 1;
        setDraftOverride({ sessionId: sid, text, rev: draftRevRef.current });
      }
    },
    [activeSessionRef, activeTabRef]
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
        if ((res.skills && res.skills.length > 0) || typeof res.displayContent === "string") {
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
            setDraftOverride({ sessionId: sid, text, rev: draftRevRef.current, prepend: true });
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
    [
      activeProjectRef,
      activeSessionRef,
      activeTabRef,
      handleRunSlashCommand,
      notify,
      pendingAttachmentsBySession,
      sessionFencesRef,
      setAttachmentErrorBySession,
      setLedger,
      setPendingAttachmentsBySession,
    ]
  );

  const handleRemoveQueuedTurn = useCallback(
    async (turnId: string) => {
      const pid = activeProjectRef.current;
      const sid = activeSessionRef.current;
      if (!pid || !sid || !turnId) return;
      try {
        const res = await api.removeQueuedTurn(pid, sid, turnId);
        setLedger((prev) =>
          prev[sid] ? { ...prev, [sid]: { ...prev[sid], queuedTurns: res.queuedTurns } } : prev
        );
      } catch (err) {
        notify(err instanceof Error ? err.message : "取消排隊訊息失敗", true);
      }
    },
    [activeProjectRef, activeSessionRef, notify, setLedger]
  );

  const handleClearQueue = useCallback(async () => {
    const pid = activeProjectRef.current;
    const sid = activeSessionRef.current;
    if (!pid || !sid) return;
    try {
      const res = await api.clearQueue(pid, sid);
      setLedger((prev) =>
        prev[sid] ? { ...prev, [sid]: { ...prev[sid], queuedTurns: res.queuedTurns } } : prev
      );
    } catch (err) {
      notify(err instanceof Error ? err.message : "清空排隊佇列失敗", true);
    }
  }, [activeProjectRef, activeSessionRef, notify, setLedger]);

  const handleStop = useCallback(async () => {
    const pid = activeProjectRef.current;
    const sid = activeSessionRef.current;
    if (!pid || !sid || stoppingRef.current) return;
    stoppingRef.current = true;
    setStoppingSessions((prev) => (prev.has(sid) ? prev : new Set(prev).add(sid)));
    try {
      const res = await api.stopSession(pid, sid);
      const cancelled = res.cancelledTurns ?? [];
      if (cancelled.length > 0) {
        setLedger((prev) =>
          prev[sid]
            ? {
                ...prev,
                [sid]: {
                  ...prev[sid],
                  queuedTurns: stripCancelledQueuedTurns(prev[sid].queuedTurns, cancelled),
                },
              }
            : prev
        );
        const existing = draftStore.get(sid);
        const { draft, toastText } = mergeCancelledTurnsDraft(existing, cancelled);
        if (draft !== existing) applyRestoredDraft(sid, draft, true);
        if (toastText) notify(toastText);
      }
    } catch (err) {
      setStoppingSessions((prev) => {
        if (!prev.has(sid)) return prev;
        const copy = new Set(prev);
        copy.delete(sid);
        return copy;
      });
      notify(err instanceof Error ? err.message : "停止執行失敗", true);
    } finally {
      stoppingRef.current = false;
    }
  }, [activeProjectRef, activeSessionRef, applyRestoredDraft, notify, setLedger, setStoppingSessions]);

  const dismissRecoveryInternal = useCallback(
    async (restoreInbox: boolean) => {
      const pid = activeProjectRef.current;
      const sid = activeSessionRef.current;
      if (!pid || !sid || dismissingRecoveryRef.current) return;
      dismissingRecoveryRef.current = true;
      const recoveredText = restoreInbox
        ? formatRecoveredInboxDraft(ledgerRef.current[sid]?.recoveredInbox ?? [])
        : "";
      try {
        await api.dismissRecovery(pid, sid);
        setLedger((prev) =>
          prev[sid] ? { ...prev, [sid]: clearEntryRecovery(prev[sid]) } : prev
        );
        if (recoveredText) applyRestoredDraft(sid, prependDraftText(draftStore.get(sid), recoveredText));
      } catch (err) {
        notify(
          err instanceof Error
            ? err.message
            : restoreInbox
              ? "還原未執行訊息失敗"
              : "略過恢復提示失敗",
          true
        );
      } finally {
        dismissingRecoveryRef.current = false;
      }
    },
    [activeProjectRef, activeSessionRef, applyRestoredDraft, ledgerRef, notify, setLedger]
  );

  const handleDismissRecovery = useCallback(
    () => dismissRecoveryInternal(false),
    [dismissRecoveryInternal]
  );
  const handleRestoreRecoveredInbox = useCallback(
    () => dismissRecoveryInternal(true),
    [dismissRecoveryInternal]
  );

  const restoreRewoundDraft = useCallback(
    (sessionId: string, restoredPrompt: string) => applyRestoredDraft(sessionId, restoredPrompt),
    [applyRestoredDraft]
  );

  return {
    draftOverride,
    handleSend,
    handleRemoveQueuedTurn,
    handleClearQueue,
    handleStop,
    handleDismissRecovery,
    handleRestoreRecoveredInbox,
    restoreRewoundDraft,
  };
}
