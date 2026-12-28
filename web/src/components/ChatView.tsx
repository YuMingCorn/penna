/** AGY-proportioned Chat View with vertically centered calm welcome stage, structured tool-call spine, docked Approval Bar, and floating two-tier composer. */

import React, { useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState } from "react";
import { ArrowDown, FolderOpen, Loader2, Trash2, Upload, X } from "lucide-react";
import type { PendingAttachment, SessionLedgerEntry } from "../state/ledger";
import type {
  PendingApproval,
  PendingQuestion,
  PermissionMode,
  ProjectEntry,
  SlashCatalogPayload,
  SlashResultCardData,
  SubagentRow,
  ViewTab,
  WebAttachment,
} from "../types";
import { ApprovalBar } from "./chat/ApprovalBar";
import { ChatComposer, type ChatComposerHandle } from "./chat/ChatComposer";
import {
  CompactionBoundaryDivider,
  LiveHarnessActivityStrip,
  MemoryEventPill,
} from "./chat/HarnessEventPills";
import { TrustDowngradeBanner } from "./chat/TrustDowngradeBanner";
import {
  AttachmentLightbox,
  ExplorationToolGroup,
  LiveToolStep,
  SlashResultCard,
  ThinkingStep,
  TranscriptHistory,
  groupLiveToolSteps,
} from "./chat/TranscriptSteps";
import { PERMISSION_MODES } from "./ComposerSelectMenu";
import { PixelQuill } from "./PixelQuill";
import { MarkdownContent } from "./VirtualizedBlock";

export interface DraftOverride {
  sessionId: string;
  text: string;
  rev: number;
  prepend?: boolean;
}

export interface ChatViewHandle {
  openModeMenu: () => void;
  openModelMenu: () => void;
}

export const CLIENT_SLASH_COMMANDS = new Set([
  "/new",
  "/clear",
  "/mode",
  "/plan",
  "/model",
  "/files",
  "/rewind",
  "/subagents",
  "/memory",
  "/plugins",
  "/trust",
  "/help",
]);

export const SERVER_SLASH_COMMANDS = new Set(["/compact", "/recap", "/skills"]);

export const BUILTIN_SLASH_COMMANDS = new Set([
  ...CLIENT_SLASH_COMMANDS,
  ...SERVER_SLASH_COMMANDS,
]);

export interface ChatViewProps {
  project: ProjectEntry | undefined;
  entry: SessionLedgerEntry | undefined;
  stopping?: boolean;
  modalOpen?: boolean;
  draftOverride: DraftOverride | null;
  pendingAttachments: PendingAttachment[];
  attachmentError: string;
  approvals: PendingApproval[];
  questions: PendingQuestion[];
  slashCatalogVersion?: number;
  liveSlashCatalog?: SlashCatalogPayload;
  slashResult: SlashResultCardData | null;
  onDismissSlashResult: () => void;
  onRunSlashCommand: (command: string, args: string) => void;
  onSend: (text: string) => void;
  onRemoveQueuedTurn?: (turnId: string) => void;
  onClearQueue?: () => void;
  onStop: () => void;
  onAddFiles: (files: File[]) => void;
  onAddWorkspaceFile: (workspacePath: string) => void;
  onRemoveAttachment: (localId: string) => void;
  onClearAttachmentError: () => void;
  onChangeMode: (mode: PermissionMode) => void;
  onChangeModel: (nodeName: string) => void;
  onOpenFolder: () => void;
  onOpenPalette: () => void;
  onOpenTrustModal?: () => void;
  onSelectTab: (tab: ViewTab) => void;
  onDecideApproval: (
    requestId: string,
    action: "allow_once" | "allow_always" | "deny",
    note?: string
  ) => Promise<void>;
  onAnswerQuestion: (
    requestId: string,
    answers: { selected: string[]; text?: string; skipped?: boolean }[]
  ) => Promise<void>;
}

export function countActiveBackground(subagents: readonly SubagentRow[]): number {
  let count = 0;
  for (const row of subagents) {
    if (
      row.background &&
      row.longLived &&
      (row.status === "running" || row.status === "queued" || row.status === "waiting")
    ) {
      count += 1;
    }
  }
  return count;
}

export function shouldAutoScrollSlashResult(
  prev: SlashResultCardData | null,
  next: SlashResultCardData | null
): boolean {
  if (!next) return false;
  if (!prev) return true;
  return (
    prev !== next ||
    prev.command !== next.command ||
    prev.loading !== next.loading ||
    prev.title !== next.title ||
    prev.markdown !== next.markdown
  );
}

const STARTER_PROMPTS = [
  "快速導覽這個專案的架構與進入點",
  "檢查目前 Git 變更並做 Code Review",
  "找出測試失敗原因並提出最小修復方案",
];

export const ChatView = React.memo(
  React.forwardRef<ChatViewHandle, ChatViewProps>(
    (
      {
        project,
        entry,
        stopping = false,
        modalOpen = false,
        draftOverride,
        pendingAttachments,
        attachmentError,
        approvals,
        questions,
        slashCatalogVersion = 0,
        liveSlashCatalog,
        slashResult,
        onDismissSlashResult,
        onRunSlashCommand,
        onSend,
        onRemoveQueuedTurn,
        onClearQueue,
        onStop,
        onAddFiles,
        onAddWorkspaceFile,
        onRemoveAttachment,
        onClearAttachmentError,
        onChangeMode,
        onChangeModel,
        onOpenFolder,
        onOpenPalette,
        onOpenTrustModal,
        onSelectTab,
        onDecideApproval,
        onAnswerQuestion,
      },
      ref
    ) => {
      const scrollRef = useRef<HTMLDivElement | null>(null);
      const slashCardRef = useRef<HTMLDivElement | null>(null);
      const prevSlashRef = useRef<SlashResultCardData | null>(null);
      const composerRef = useRef<ChatComposerHandle | null>(null);

      useImperativeHandle(
        ref,
        () => ({
          openModeMenu() {
            composerRef.current?.openModeMenu();
          },
          openModelMenu() {
            composerRef.current?.openModelMenu();
          },
        }),
        []
      );

      const dragDepthRef = useRef(0);
      const stickToBottomRef = useRef(true);
      const lastScrollTopRef = useRef(0);
      const scrollRafRef = useRef<number | null>(null);
      const showJumpRef = useRef(false);
      const [showJumpToLatest, setShowJumpToLatest] = useState(false);
      const [thinkingStartMs, setThinkingStartMs] = useState<number | null>(null);
      const [dragActive, setDragActive] = useState(false);
      const [lightboxItem, setLightboxItem] = useState<WebAttachment | null>(null);
      const [dismissedSidecarAt, setDismissedSidecarAt] = useState<number | null>(null);
      const transcriptMessages = useMemo(() => {
        if (!entry) return [];
        return entry.ephemeralEvents.length > 0
          ? [...entry.messages, ...entry.ephemeralEvents]
          : entry.messages;
      }, [entry]);
      const hasEntry = Boolean(entry);
      const hasStreamThinking = Boolean(entry?.streamThinking);
      const streamToolResultsCount = entry ? Object.keys(entry.streamToolResults).length : 0;
      const pendingApprovalToolCallIds = useMemo(() => {
        const ids = new Set<string>();
        for (const a of approvals) {
          if (a.toolCallId) ids.add(a.toolCallId);
        }
        return ids;
      }, [approvals]);

      const setJumpVisible = useCallback((next: boolean) => {
        if (showJumpRef.current !== next) {
          showJumpRef.current = next;
          setShowJumpToLatest(next);
        }
      }, []);

      useEffect(() => {
        if (entry?.running && hasStreamThinking) {
          setThinkingStartMs((prev) => prev ?? Date.now());
        } else {
          setThinkingStartMs(null);
        }
      }, [entry?.sessionId, entry?.running, hasStreamThinking]);

      useEffect(() => {
        stickToBottomRef.current = true;
        lastScrollTopRef.current = 0;
        prevSlashRef.current = null;
        setDismissedSidecarAt(null);
        setJumpVisible(false);
      }, [entry?.sessionId, setJumpVisible]);

      useEffect(() => {
        const prev = prevSlashRef.current;
        prevSlashRef.current = slashResult;
        if (!shouldAutoScrollSlashResult(prev, slashResult)) return;
        stickToBottomRef.current = true;
        setJumpVisible(false);
        const rafId = window.requestAnimationFrame(() => {
          const el = scrollRef.current;
          if (el) {
            el.scrollTop = el.scrollHeight;
            lastScrollTopRef.current = el.scrollTop;
          }
          const cardEl = slashCardRef.current;
          if (cardEl && typeof cardEl.scrollIntoView === "function") {
            const prefersReduced =
              typeof window.matchMedia === "function" &&
              window.matchMedia("(prefers-reduced-motion: reduce)").matches;
            cardEl.scrollIntoView({
              block: "nearest",
              behavior: prefersReduced ? "auto" : "smooth",
            });
          }
        });
        return () => window.cancelAnimationFrame(rafId);
      }, [slashResult, setJumpVisible]);

      useEffect(() => {
        const el = scrollRef.current;
        if (!el) return;
        lastScrollTopRef.current = el.scrollTop;
        let touchStartY = 0;
        const onScroll = () => {
          const curTop = el.scrollTop;
          const distFromBottom = el.scrollHeight - curTop - el.clientHeight;
          if (distFromBottom < 80) {
            if (curTop >= lastScrollTopRef.current) {
              stickToBottomRef.current = true;
              setJumpVisible(false);
            }
          } else {
            if (curTop < lastScrollTopRef.current - 2) {
              stickToBottomRef.current = false;
            }
            if (!stickToBottomRef.current) {
              setJumpVisible(true);
            }
          }
          lastScrollTopRef.current = curTop;
        };
        const onWheel = (e: WheelEvent) => {
          if (e.deltaY < 0 && el.scrollHeight > el.clientHeight + 4) {
            stickToBottomRef.current = false;
            const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
            if (distFromBottom >= 40) {
              setJumpVisible(true);
            }
          }
        };
        const onTouchStart = (e: TouchEvent) => {
          touchStartY = e.touches[0]?.clientY ?? 0;
        };
        const onTouchMove = (e: TouchEvent) => {
          const y = e.touches[0]?.clientY ?? touchStartY;
          if (y > touchStartY + 8 && el.scrollHeight > el.clientHeight + 4) {
            stickToBottomRef.current = false;
            const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
            if (distFromBottom >= 40) {
              setJumpVisible(true);
            }
          }
        };
        el.addEventListener("scroll", onScroll, { passive: true });
        el.addEventListener("wheel", onWheel, { passive: true });
        el.addEventListener("touchstart", onTouchStart, { passive: true });
        el.addEventListener("touchmove", onTouchMove, { passive: true });
        return () => {
          el.removeEventListener("scroll", onScroll);
          el.removeEventListener("wheel", onWheel);
          el.removeEventListener("touchstart", onTouchStart);
          el.removeEventListener("touchmove", onTouchMove);
        };
      }, [hasEntry, setJumpVisible]);

      const handleJumpToLatest = useCallback(() => {
        const el = scrollRef.current;
        stickToBottomRef.current = true;
        setJumpVisible(false);
        if (!el) return;
        const prefersReduced =
          typeof window.matchMedia === "function" &&
          window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        el.scrollTo({
          top: el.scrollHeight,
          behavior: prefersReduced ? "auto" : "smooth",
        });
        lastScrollTopRef.current = el.scrollHeight;
      }, [setJumpVisible]);

      useEffect(() => {
        return () => {
          if (scrollRafRef.current !== null) {
            window.cancelAnimationFrame(scrollRafRef.current);
          }
        };
      }, []);

      useEffect(() => {
        if (
          !entry ||
          (entry.messages.length === 0 &&
            entry.ephemeralEvents.length === 0 &&
            !entry.running &&
            !entry.liveCompaction &&
            !slashResult)
        ) {
          return;
        }
        if (!stickToBottomRef.current || scrollRafRef.current !== null) return;
        scrollRafRef.current = window.requestAnimationFrame(() => {
          scrollRafRef.current = null;
          const el = scrollRef.current;
          if (el && stickToBottomRef.current) {
            el.scrollTop = el.scrollHeight;
            lastScrollTopRef.current = el.scrollTop;
            if (el.scrollHeight - el.scrollTop - el.clientHeight > 4) {
              el.scrollTop = el.scrollHeight;
              lastScrollTopRef.current = el.scrollTop;
            }
          }
        });
      }, [
        entry?.sessionId,
        entry?.messages.length,
        entry?.ephemeralEvents.length,
        entry?.running,
        entry?.streamText,
        entry?.streamThinking,
        entry?.streamToolCalls.length,
        entry?.streamMemoryEvents.length,
        entry?.liveCompaction,
        streamToolResultsCount,
        entry?.streamToolResults,
        approvals.length,
        questions.length,
        slashResult,
      ]);

      const hasDraggedFiles = (dt: DataTransfer | null): boolean =>
        Boolean(dt && Array.from(dt.types).includes("Files"));

      const handleDragEnter = (e: React.DragEvent<HTMLDivElement>) => {
        if (!hasDraggedFiles(e.dataTransfer)) return;
        e.preventDefault();
        dragDepthRef.current += 1;
        setDragActive(true);
      };

      const handleDragOver = (e: React.DragEvent<HTMLDivElement>) => {
        if (!hasDraggedFiles(e.dataTransfer)) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = "copy";
      };

      const handleDragLeave = (e: React.DragEvent<HTMLDivElement>) => {
        if (!hasDraggedFiles(e.dataTransfer)) return;
        e.preventDefault();
        dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
        if (dragDepthRef.current === 0) {
          setDragActive(false);
        }
      };

      const handleDrop = (e: React.DragEvent<HTMLDivElement>) => {
        if (!hasDraggedFiles(e.dataTransfer)) return;
        e.preventDefault();
        dragDepthRef.current = 0;
        setDragActive(false);
        const files = Array.from(e.dataTransfer.files);
        if (files.length > 0) {
          onAddFiles(files);
        }
      };

      if (!entry) {
        return (
          <div className="main-pane">
            <div className="chat-scroll">
              <div className="chat-col">
                <section className="welcome-stage">
                  <div className="welcome-emblem">
                    <PixelQuill size={56} />
                  </div>
                  <h1 className="welcome-hero">開始新的工作階段</h1>
                  <div className="welcome-meta">
                    <span>開啟本機專案資料夾，或在左側選擇現有對話。</span>
                  </div>
                  <div style={{ marginTop: 6 }}>
                    <button type="button" className="btn-primary btn" onClick={onOpenFolder}>
                      <FolderOpen size={14} /> 開啟專案資料夾…
                    </button>
                  </div>
                </section>
              </div>
            </div>
          </div>
        );
      }

      const isEmpty =
        entry.messages.length === 0 &&
        entry.ephemeralEvents.length === 0 &&
        !entry.running &&
        !entry.liveCompaction &&
        !slashResult;
      const activeMode = PERMISSION_MODES.find((m) => m.value === entry.mode) ?? PERMISSION_MODES[0];
      const visibleSidecarStatus =
        entry.sidecarStatus &&
        (dismissedSidecarAt === null || entry.sidecarStatus.updatedAt !== dismissedSidecarAt)
          ? entry.sidecarStatus
          : null;

      return (
        <div
          className="main-pane chat-drop-root"
          onDragEnter={handleDragEnter}
          onDragOver={handleDragOver}
          onDragLeave={handleDragLeave}
          onDrop={handleDrop}
        >
          {dragActive && (
            <div className="drop-overlay">
              <div className="drop-overlay-box">
                <Upload size={26} color="var(--accent)" />
                <strong>放開以上傳圖片或檔案</strong>
                <span>自動最佳化過大圖片 · 安全儲存於本機 Session</span>
              </div>
            </div>
          )}

          <TrustDowngradeBanner
            downgrade={entry.trustDowngrade ?? project?.trust?.trustDowngrade ?? null}
            onOpenTrustModal={onOpenTrustModal}
          />

          {/* Main Transcript or Vertically Centered AGY Welcome Stage */}
          <div className="chat-scroll-host">
            <div className="chat-scroll" ref={scrollRef}>
              <div className="chat-col">
                {isEmpty && (
                  <section className="welcome-stage">
                    <div className="welcome-emblem">
                      <PixelQuill size={56} />
                    </div>
                    <h1 className="welcome-hero">準備好繼續了，接下來要做什麼？</h1>
                    <div className="welcome-meta">
                      <span>{project?.name ?? "No Project"}</span>
                      <span className="welcome-meta-sep">·</span>
                      <span>{entry.modelNode || "尚未設定模型"}</span>
                      <span className="welcome-meta-sep">·</span>
                      <span style={{ color: activeMode.color }}>{activeMode.shortLabel}</span>
                    </div>

                    <div className="starter-chips">
                      {STARTER_PROMPTS.map((prompt) => (
                        <button
                          key={prompt}
                          type="button"
                          className="starter-chip"
                          onClick={() => composerRef.current?.setDraftAndFocus(prompt)}
                        >
                          <span>{prompt}</span>
                        </button>
                      ))}
                    </div>
                  </section>
                )}

                <TranscriptHistory
                  messages={transcriptMessages}
                  modelNode={entry.modelNode}
                  pendingApprovalToolCallIds={pendingApprovalToolCallIds}
                  onOpenLightbox={setLightboxItem}
                />

                {entry.liveCompaction && (
                  <CompactionBoundaryDivider data={entry.liveCompaction} />
                )}

                {entry.streamMemoryEvents.length > 0 && (
                  <div className="harness-memory-row is-live">
                    {entry.streamMemoryEvents.map((evItem, idx) => (
                      <MemoryEventPill
                        key={evItem.id ?? `${entry.sessionId}:live-mem:${idx}`}
                        event={evItem}
                      />
                    ))}
                  </div>
                )}

                {entry.running && (
                  <article className="assistant-turn">
                    <div className="turn-head">
                      <span style={{ display: "inline-flex", alignItems: "center", gap: 7 }}>
                        <Loader2 size={13} className="spin" color="var(--accent)" />
                        <strong style={{ color: "var(--accent-text)" }}>Penna</strong>
                        <span style={{ color: "var(--text-muted)" }}>
                          {stopping ? "正在停止…" : "思考與執行中…"}
                        </span>
                      </span>
                    </div>

                    {(entry.streamThinking || entry.streamToolCalls.length > 0) && (
                      <div className="spine">
                        {entry.streamThinking && (
                          <ThinkingStep
                            key={`${entry.sessionId}:live-thinking`}
                            text={entry.streamThinking}
                            live
                            hasProse={Boolean(entry.streamText)}
                            startTimeMs={thinkingStartMs}
                          />
                        )}
                        {groupLiveToolSteps(
                          entry.streamToolCalls,
                          entry.streamToolResults,
                          pendingApprovalToolCallIds
                        ).map((node) => {
                          if (node.kind === "single") {
                            return (
                              <LiveToolStep
                                key={node.key}
                                tc={node.item}
                                res={entry.streamToolResults[node.item.id]}
                              />
                            );
                          }
                          const runningCount = node.items.filter(
                            (tc) => !entry.streamToolResults[tc.id]
                          ).length;
                          return (
                            <ExplorationToolGroup
                              key={node.key}
                              groupKind={node.groupKind}
                              count={node.items.length}
                              hasError={node.hasError}
                              hasPendingApproval={node.hasPendingApproval}
                              autoExpand={node.autoExpand}
                              runningCount={runningCount}
                            >
                              {node.items.map((tc) => (
                                <LiveToolStep
                                  key={tc.id}
                                  tc={tc}
                                  res={entry.streamToolResults[tc.id]}
                                />
                              ))}
                            </ExplorationToolGroup>
                          );
                        })}
                      </div>
                    )}

                    {entry.streamText && (
                      <div className="turn-prose">
                        <MarkdownContent text={entry.streamText} streaming />
                      </div>
                    )}
                  </article>
                )}

                {slashResult && (
                  <div ref={slashCardRef}>
                    <SlashResultCard data={slashResult} onDismiss={onDismissSlashResult} />
                  </div>
                )}

                {entry.lastNotice && (
                  <div className="transcript-alert notice">
                    <span>{entry.lastNotice}</span>
                  </div>
                )}

                {entry.lastError && (
                  <div className="transcript-alert error">
                    <span>{entry.lastError}</span>
                  </div>
                )}
              </div>
            </div>

            {showJumpToLatest && (
              <div className="jump-to-latest-anchor">
                <button
                  type="button"
                  className="jump-to-latest-btn"
                  onClick={handleJumpToLatest}
                  aria-label="回到底部"
                >
                  <ArrowDown size={13} />
                  <span>回到底部</span>
                </button>
              </div>
            )}
          </div>

          {/* Bottom Floating Two-Tier AGY-Style Composer Dock */}
          <div className="bottom-wrap">
            <div className="bottom-inner">
              <LiveHarnessActivityStrip
                memoryActivities={entry.memoryActivities}
                sidecarStatus={visibleSidecarStatus}
                onDismissSidecar={() =>
                  setDismissedSidecarAt(entry.sidecarStatus?.updatedAt ?? Date.now())
                }
              />

              <ApprovalBar
                approvals={approvals}
                questions={questions}
                modalOpen={modalOpen}
                onDecideApproval={onDecideApproval}
                onAnswerQuestion={onAnswerQuestion}
              />

              {entry.queuedTurns.length > 0 && (
                <div
                  className="queue-strip"
                  style={{
                    display: "flex",
                    flexDirection: "column",
                    gap: 4,
                    marginBottom: 8,
                    padding: "6px 10px",
                    borderRadius: 10,
                    border: "1px solid var(--border)",
                    background: "var(--bg-elevated, var(--surface))",
                    fontSize: 12,
                  }}
                >
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      color: "var(--text-muted)",
                    }}
                  >
                    <span>已排隊 {entry.queuedTurns.length} 則訊息（回合結束後依序送出）</span>
                    {onClearQueue && entry.queuedTurns.length > 1 && (
                      <button
                        type="button"
                        className="btn"
                        style={{ padding: "1px 6px", fontSize: 11 }}
                        onClick={onClearQueue}
                      >
                        <Trash2 size={11} /> 清空
                      </button>
                    )}
                  </div>
                  {entry.queuedTurns.map((q) => (
                    <div
                      key={q.id}
                      style={{
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "space-between",
                        gap: 8,
                        padding: "3px 6px",
                        borderRadius: 6,
                        background: "var(--bg-subtle, rgba(128,128,128,0.08))",
                      }}
                    >
                      <span
                        style={{
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                        }}
                      >
                        {q.prompt || `(${q.attachments.length} 個附件)`}
                      </span>
                      {onRemoveQueuedTurn && (
                        <button
                          type="button"
                          className="btn"
                          style={{ padding: "1px 4px", minWidth: 0 }}
                          title="取消排隊"
                          aria-label="取消排隊"
                          onClick={() => onRemoveQueuedTurn(q.id)}
                        >
                          <X size={11} />
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              )}

              <ChatComposer
                ref={composerRef}
                project={project}
                sessionId={entry.sessionId}
                running={entry.running}
                backgroundActiveCount={countActiveBackground(entry.subagents)}
                stopping={stopping}
                modalOpen={modalOpen}
                lightboxOpen={Boolean(lightboxItem)}
                mode={entry.mode}
                modelNode={entry.modelNode}
                availableModels={entry.availableModels}
                usage={entry.usage}
                draftOverride={draftOverride}
                pendingAttachments={pendingAttachments}
                attachmentError={attachmentError}
                slashCatalogVersion={slashCatalogVersion}
                liveSlashCatalog={liveSlashCatalog}
                onRunSlashCommand={onRunSlashCommand}
                onSend={onSend}
                onStop={onStop}
                onAddFiles={onAddFiles}
                onAddWorkspaceFile={onAddWorkspaceFile}
                onRemoveAttachment={onRemoveAttachment}
                onClearAttachmentError={onClearAttachmentError}
                onChangeMode={onChangeMode}
                onChangeModel={onChangeModel}
                onOpenFolder={onOpenFolder}
                onOpenPalette={onOpenPalette}
                onSelectTab={onSelectTab}
              />
            </div>
          </div>

          {lightboxItem && (
            <AttachmentLightbox item={lightboxItem} onClose={() => setLightboxItem(null)} />
          )}
        </div>
      );
    }
  )
);

ChatView.displayName = "ChatView";

export default ChatView;
