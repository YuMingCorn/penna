/** Two-tier floating chat composer with debounced draft persistence, paste/file attachments, slash/mention autocomplete, and double-Esc stop. */

import React, { useCallback, useEffect, useImperativeHandle, useRef, useState } from "react";
import {
  ArrowUp,
  AtSign,
  ChevronDown,
  FolderGit2,
  Loader2,
  Paperclip,
  Plus,
  Square,
  Terminal,
  X,
} from "lucide-react";
import { draftStore, type PendingAttachment, type SessionLedgerEntry } from "../../state/ledger";
import { formatTokensExact, formatTokensSI } from "../../utils/format";
import type {
  PermissionMode,
  ProjectEntry,
  SlashCatalogPayload,
  ViewTab,
} from "../../types";
import type { DraftOverride } from "../ChatView";
import {
  ModelNodeMenu,
  PermissionModeMenu,
  type ComposerMenuHandle,
} from "../ComposerSelectMenu";
import {
  MentionPopover,
  PendingAttachmentTray,
  SlashPopover,
  extractClipboardFiles,
  findMentionAtCaret,
  findSlashAtCaret,
  getSlashTokenText,
  isImeComposing,
  type FlatSlashItem,
  type MentionMatch,
  type SlashMatch,
} from "./ComposerMenus";
import { useComposerCatalogs } from "./useComposerCatalogs";

export interface ChatComposerHandle {
  setDraftAndFocus: (text: string) => void;
  openModeMenu: () => void;
  openModelMenu: () => void;
}

export function getComposerPlaceholder(
  running: boolean,
  backgroundActiveCount = 0
): string {
  if (running) {
    return "主回合執行中，輸入後按 Enter 加入排隊佇列（回合結束後送出）";
  }
  if (backgroundActiveCount > 0) {
    return `背景工作執行中（${backgroundActiveCount}），主對話可直接輸入並按 Enter 送出`;
  }
  return "輸入問題，或用 / 執行指令與載入 Skill、@ 引用檔案（Ctrl+K 指令面板）";
}

export interface ChatComposerProps {
  project: ProjectEntry | undefined;
  sessionId: string;
  running: boolean;
  backgroundActiveCount?: number;
  stopping: boolean;
  modalOpen: boolean;
  lightboxOpen: boolean;
  mode: PermissionMode;
  modelNode: string;
  availableModels: string[];
  usage: SessionLedgerEntry["usage"];
  draftOverride: DraftOverride | null;
  pendingAttachments: PendingAttachment[];
  attachmentError: string;
  slashCatalogVersion: number;
  liveSlashCatalog?: SlashCatalogPayload;
  onRunSlashCommand: (command: string, args: string) => void;
  onSend: (text: string) => void;
  onStop: () => void;
  onAddFiles: (files: File[]) => void;
  onAddWorkspaceFile: (workspacePath: string) => void;
  onRemoveAttachment: (localId: string) => void;
  onClearAttachmentError: () => void;
  onChangeMode: (mode: PermissionMode) => void;
  onChangeModel: (nodeName: string) => void;
  onOpenFolder: () => void;
  onOpenPalette: () => void;
  onSelectTab: (tab: ViewTab) => void;
}

export const ChatComposer = React.memo(
  React.forwardRef<ChatComposerHandle, ChatComposerProps>(
    (
      {
        project,
        sessionId,
        running,
        backgroundActiveCount = 0,
        stopping,
        modalOpen,
        lightboxOpen,
        mode,
        modelNode,
        availableModels,
        usage,
        draftOverride,
        pendingAttachments,
        attachmentError,
        slashCatalogVersion,
        liveSlashCatalog,
        onRunSlashCommand,
        onSend,
        onStop,
        onAddFiles,
        onAddWorkspaceFile,
        onRemoveAttachment,
        onClearAttachmentError,
        onChangeMode,
        onChangeModel,
        onOpenFolder,
        onOpenPalette,
        onSelectTab,
      },
      ref
    ) => {
      const [localDraft, setLocalDraft] = useState(() => draftStore.get(sessionId));
      const textareaRef = useRef<HTMLTextAreaElement | null>(null);
      const fileInputRef = useRef<HTMLInputElement | null>(null);
      const modeMenuRef = useRef<ComposerMenuHandle | null>(null);
      const modelMenuRef = useRef<ComposerMenuHandle | null>(null);
      const draftPersistTimerRef = useRef<number | null>(null);
      const pendingPersistRef = useRef<{ sessionId: string; value: string } | null>(null);
      const lastOverrideRevRef = useRef<number>(draftOverride?.rev ?? -1);
      const prevSessionIdRef = useRef(sessionId);
      const localDraftRef = useRef(localDraft);
      localDraftRef.current = localDraft;

      const [mentionMatch, setMentionMatch] = useState<MentionMatch | null>(null);
      const [slashMatch, setSlashMatch] = useState<SlashMatch | null>(null);

      const {
        loadingWorkspaceFiles,
        setMentionIdx,
        mentionOptionRefs,
        filteredMentions,
        safeMentionIdx,
        activeMentionOptionId,
        activeSlashCatalog,
        loadingSlashCatalog,
        slashFetchError,
        setSlashIdx,
        slashOptionRefs,
        visibleSkills,
        visibleCommands,
        flatSlashItems,
        safeSlashIdx,
        activeSlashOptionId,
        loadSlashCatalog,
        loadWorkspaceFiles,
        hasCachedSlashCatalog,
      } = useComposerCatalogs({
        projectId: project?.id,
        sessionId,
        running,
        slashCatalogVersion,
        liveSlashCatalog,
        slashMatch,
        mentionMatch,
      });

      const [stopArmed, setStopArmed] = useState(false);
      const stopArmTimerRef = useRef<number | null>(null);
      const mentionListboxId = "chat-mention-listbox";
      const slashListboxId = "chat-slash-listbox";

      const clearDraftPersistTimer = useCallback(() => {
        if (draftPersistTimerRef.current !== null) {
          window.clearTimeout(draftPersistTimerRef.current);
          draftPersistTimerRef.current = null;
        }
      }, []);

      const flushDraftPersist = useCallback(() => {
        clearDraftPersistTimer();
        const pending = pendingPersistRef.current;
        if (pending) {
          pendingPersistRef.current = null;
          draftStore.set(pending.sessionId, pending.value);
        }
      }, [clearDraftPersistTimer]);

      const scheduleDraftPersist = useCallback(
        (sid: string, value: string) => {
          if (!sid) return;
          pendingPersistRef.current = { sessionId: sid, value };
          clearDraftPersistTimer();
          draftPersistTimerRef.current = window.setTimeout(() => {
            draftPersistTimerRef.current = null;
            const pending = pendingPersistRef.current;
            if (pending) {
              pendingPersistRef.current = null;
              draftStore.set(pending.sessionId, pending.value);
            }
          }, 250);
        },
        [clearDraftPersistTimer]
      );

      useEffect(() => () => flushDraftPersist(), [flushDraftPersist]);

      useEffect(() => {
        if (prevSessionIdRef.current !== sessionId) {
          flushDraftPersist();
          prevSessionIdRef.current = sessionId;
          setLocalDraft(draftStore.get(sessionId));
          setMentionMatch(null);
          setMentionIdx(0);
          setSlashMatch(null);
          setSlashIdx(0);
        }
      }, [sessionId, flushDraftPersist]);

      useEffect(() => {
        if (!draftOverride || draftOverride.sessionId !== sessionId) return;
        if (draftOverride.rev === lastOverrideRevRef.current) return;
        lastOverrideRevRef.current = draftOverride.rev;
        clearDraftPersistTimer();
        pendingPersistRef.current = null;
        const next = draftOverride.prepend
          ? localDraftRef.current
            ? `${draftOverride.text}\n${localDraftRef.current}`
            : draftOverride.text
          : draftOverride.text;
        setLocalDraft(next);
        draftStore.set(sessionId, next);
      }, [draftOverride, sessionId, clearDraftPersistTimer]);

      useImperativeHandle(
        ref,
        () => ({
          setDraftAndFocus(text: string) {
            setLocalDraft(text);
            scheduleDraftPersist(sessionId, text);
            textareaRef.current?.focus();
          },
          openModeMenu() {
            modeMenuRef.current?.openMenu();
          },
          openModelMenu() {
            modelMenuRef.current?.openMenu();
          },
        }),
        [sessionId, scheduleDraftPersist]
      );

      useEffect(() => {
        const ta = textareaRef.current;
        if (!ta) return;
        if (!localDraft) {
          if (ta.style.height !== "28px") ta.style.height = "28px";
          return;
        }
        ta.style.height = "auto";
        const nextHeight = `${Math.min(180, Math.max(28, ta.scrollHeight))}px`;
        if (ta.style.height !== nextHeight) ta.style.height = nextHeight;
      }, [localDraft]);

      const clearStopArmTimer = useCallback(() => {
        if (stopArmTimerRef.current !== null) {
          window.clearTimeout(stopArmTimerRef.current);
          stopArmTimerRef.current = null;
        }
      }, []);

      useEffect(() => {
        if (!running || stopping || modalOpen || lightboxOpen) {
          clearStopArmTimer();
          setStopArmed(false);
          return;
        }
        const onKeyDown = (e: KeyboardEvent) => {
          if (e.key !== "Escape") return;
          if (e.defaultPrevented || e.isComposing || e.keyCode === 229) return;
          if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
          if (mentionMatch || slashMatch) return;
          if (stopArmed) {
            e.preventDefault();
            clearStopArmTimer();
            setStopArmed(false);
            onStop();
          } else {
            setStopArmed(true);
            clearStopArmTimer();
            stopArmTimerRef.current = window.setTimeout(() => {
              stopArmTimerRef.current = null;
              setStopArmed(false);
            }, 1800);
          }
        };
        window.addEventListener("keydown", onKeyDown);
        return () => window.removeEventListener("keydown", onKeyDown);
      }, [
        running,
        stopping,
        modalOpen,
        lightboxOpen,
        mentionMatch,
        slashMatch,
        stopArmed,
        onStop,
        clearStopArmTimer,
      ]);

      useEffect(() => clearStopArmTimer, [clearStopArmTimer]);

      const anyUploading = pendingAttachments.some((a) => a.uploading);
      const hasDraftContent = localDraft.trim().length > 0 || pendingAttachments.length > 0;
      const canSend = !anyUploading && hasDraftContent;
      const totalTokens = usage.promptTokens + usage.completionTokens;

      const clearDraftState = () => {
        clearDraftPersistTimer();
        pendingPersistRef.current = null;
        draftStore.clear(sessionId);
        setLocalDraft("");
        setMentionMatch(null);
        setMentionIdx(0);
        setSlashMatch(null);
        setSlashIdx(0);
      };

      const submitDraft = () => {
        if (!canSend) return;
        const text = localDraft;
        clearDraftState();
        onSend(text);
      };

      const insertSlashToken = (entryItem: FlatSlashItem) => {
        if (!slashMatch) return;
        const token = getSlashTokenText(entryItem);
        const before = localDraft.slice(0, slashMatch.start);
        const after = localDraft.slice(slashMatch.end);
        const spacer = after.startsWith(" ") ? "" : " ";
        const next = `${before}${token}${spacer}${after}`;
        const nextCaret = before.length + token.length + spacer.length;
        setLocalDraft(next);
        scheduleDraftPersist(sessionId, next);
        setSlashMatch(null);
        setSlashIdx(0);
        window.requestAnimationFrame(() => {
          const ta = textareaRef.current;
          ta?.focus();
          ta?.setSelectionRange(nextCaret, nextCaret);
        });
      };

      const selectSlashItem = (entryItem: FlatSlashItem) => {
        if (!slashMatch) return;
        if (entryItem.kind === "skill") {
          insertSlashToken(entryItem);
          return;
        }
        const cmd = entryItem.item;
        const remainder = `${localDraft.slice(0, slashMatch.start)}${localDraft.slice(
          slashMatch.end
        )}`.trim();
        if (slashMatch.leading && remainder === "") {
          clearDraftState();
          const low = cmd.name.toLowerCase();
          if (low === "/mode") {
            window.requestAnimationFrame(() => modeMenuRef.current?.openMenu());
            return;
          }
          if (low === "/model") {
            window.requestAnimationFrame(() => modelMenuRef.current?.openMenu());
            return;
          }
          onRunSlashCommand(cmd.name, "");
          return;
        }
        insertSlashToken(entryItem);
      };

      const selectMention = (relPath: string) => {
        if (mentionMatch) {
          const nextDraft = `${localDraft.slice(0, mentionMatch.start)}${localDraft.slice(
            mentionMatch.end
          )}`.replace(/\s{2,}/g, " ");
          setLocalDraft(nextDraft);
          scheduleDraftPersist(sessionId, nextDraft);
        }
        setMentionMatch(null);
        setMentionIdx(0);
        onAddWorkspaceFile(relPath);
        textareaRef.current?.focus();
      };

      const handleComposerChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
        const val = e.target.value;
        const caret = e.target.selectionStart ?? val.length;
        setLocalDraft(val);
        scheduleDraftPersist(sessionId, val);
        const sMatch = findSlashAtCaret(val, caret);
        if (sMatch) {
          setSlashMatch(sMatch);
          setSlashIdx(0);
          setMentionMatch(null);
          if (project?.id && !hasCachedSlashCatalog(project.id)) {
            void loadSlashCatalog(project.id, false);
          }
          return;
        }
        setSlashMatch(null);
        const mMatch = findMentionAtCaret(val, caret);
        setMentionMatch(mMatch);
        setMentionIdx(0);
        if (mMatch && project?.id) void loadWorkspaceFiles(project.id);
      };

      const handleOpenSlashPicker = () => {
        const ta = textareaRef.current;
        const caret = ta?.selectionStart ?? localDraft.length;
        const needsLeadingSpace = caret > 0 && !/\s/.test(localDraft[caret - 1]);
        const prefix = needsLeadingSpace ? " /" : "/";
        const slashStart = caret + (needsLeadingSpace ? 1 : 0);
        const next = `${localDraft.slice(0, caret)}${prefix}${localDraft.slice(caret)}`;
        setLocalDraft(next);
        scheduleDraftPersist(sessionId, next);
        const nextCaret = caret + prefix.length;
        setMentionMatch(null);
        setSlashMatch({
          start: slashStart,
          end: nextCaret,
          query: "",
          leading: slashStart === 0,
        });
        setSlashIdx(0);
        if (project?.id) void loadSlashCatalog(project.id, false);
        window.requestAnimationFrame(() => {
          ta?.focus();
          ta?.setSelectionRange(nextCaret, nextCaret);
        });
      };

      const handleOpenMentionPicker = () => {
        if (!project?.id) return;
        const ta = textareaRef.current;
        const caret = ta?.selectionStart ?? localDraft.length;
        const prefix = caret > 0 && !/\s/.test(localDraft[caret - 1]) ? " @" : "@";
        const next = `${localDraft.slice(0, caret)}${prefix}${localDraft.slice(caret)}`;
        setLocalDraft(next);
        scheduleDraftPersist(sessionId, next);
        const nextCaret = caret + prefix.length;
        setSlashMatch(null);
        setMentionMatch({ start: nextCaret - 1, end: nextCaret, query: "" });
        setMentionIdx(0);
        void loadWorkspaceFiles(project.id);
        window.requestAnimationFrame(() => {
          ta?.focus();
          ta?.setSelectionRange(nextCaret, nextCaret);
        });
      };

      const handlePaste = (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
        const pastedFiles = extractClipboardFiles(e.clipboardData);
        if (pastedFiles.length > 0) {
          if (!e.clipboardData?.getData("text/plain")) e.preventDefault();
          onAddFiles(pastedFiles);
        }
      };

      const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
        if (isImeComposing(e)) return;
        if (slashMatch) {
          if (flatSlashItems.length > 0) {
            if (e.key === "ArrowDown") {
              e.preventDefault();
              setSlashIdx((i) => (i + 1) % flatSlashItems.length);
              return;
            }
            if (e.key === "ArrowUp") {
              e.preventDefault();
              setSlashIdx((i) => (i - 1 + flatSlashItems.length) % flatSlashItems.length);
              return;
            }
            if (e.key === "Tab") {
              e.preventDefault();
              insertSlashToken(flatSlashItems[safeSlashIdx] ?? flatSlashItems[0]);
              return;
            }
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              selectSlashItem(flatSlashItems[safeSlashIdx] ?? flatSlashItems[0]);
              return;
            }
          }
          if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation();
            setSlashMatch(null);
            return;
          }
        }
        if (mentionMatch && filteredMentions.length > 0) {
          if (e.key === "ArrowDown") {
            e.preventDefault();
            setMentionIdx((i) => (i + 1) % filteredMentions.length);
            return;
          }
          if (e.key === "ArrowUp") {
            e.preventDefault();
            setMentionIdx((i) => (i - 1 + filteredMentions.length) % filteredMentions.length);
            return;
          }
          if (e.key === "Enter" || e.key === "Tab") {
            e.preventDefault();
            selectMention(filteredMentions[safeMentionIdx] ?? filteredMentions[0]);
            return;
          }
          if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation();
            setMentionMatch(null);
            return;
          }
        }
        if (e.key === "Escape" && mentionMatch) {
          e.preventDefault();
          e.stopPropagation();
          setMentionMatch(null);
          return;
        }
        if (e.key === "Enter" && !e.shiftKey) {
          e.preventDefault();
          submitDraft();
        }
      };

      const activeControlsId = slashMatch
        ? slashListboxId
        : mentionMatch
          ? mentionListboxId
          : undefined;
      const activeDescendantId = slashMatch ? activeSlashOptionId : activeMentionOptionId;
      const skillCount = activeSlashCatalog?.skills.length ?? 0;

      return (
        <div className="composer-shell">
          <input
            ref={fileInputRef}
            type="file"
            multiple
            style={{ display: "none" }}
            onChange={(e) => {
              const picked = Array.from(e.target.files ?? []);
              e.target.value = "";
              if (picked.length > 0) onAddFiles(picked);
            }}
          />

          <div className="composer-context-bar">
            <div className="composer-context-left">
              <button
                type="button"
                className="composer-project-btn"
                onClick={onOpenFolder}
                title={project?.path ?? "開啟資料夾"}
              >
                <FolderGit2 size={13} color="var(--text-muted)" />
                <span>{project?.name ?? "No Project"}</span>
                <ChevronDown size={12} color="var(--text-muted)" />
              </button>
            </div>

            <div className="composer-context-right">
              {totalTokens > 0 && (
                <span
                  className="composer-usage"
                  title={`Prompt ${formatTokensExact(usage.promptTokens)} / Completion ${formatTokensExact(usage.completionTokens)} tokens`}
                >
                  ↑{formatTokensSI(usage.promptTokens)} ↓{formatTokensSI(usage.completionTokens)}
                </span>
              )}
              <button
                type="button"
                className="composer-project-btn"
                onClick={() => onSelectTab("models")}
                title="管理模型節點與系統設定 (Alt+5)"
              >
                <span>設定模型</span>
              </button>
            </div>
          </div>

          <div className="composer-card">
            <div className={`rachis-line${running ? " streaming" : ""}`} />
            <div className="composer-body">
              {attachmentError && (
                <div className="att-error-bar">
                  <span>{attachmentError}</span>
                  <button
                    type="button"
                    className="btn-icon"
                    onClick={onClearAttachmentError}
                    title="關閉提示"
                  >
                    <X size={12} />
                  </button>
                </div>
              )}

              <PendingAttachmentTray
                pendingAttachments={pendingAttachments}
                onRemoveAttachment={onRemoveAttachment}
              />

              {slashMatch && (
                <SlashPopover
                  listboxId={slashListboxId}
                  leading={slashMatch.leading}
                  skillCount={skillCount}
                  projectId={project?.id}
                  activeSlashCatalog={activeSlashCatalog}
                  loadingSlashCatalog={loadingSlashCatalog}
                  slashFetchError={slashFetchError}
                  visibleSkills={visibleSkills}
                  visibleCommands={visibleCommands}
                  flatSlashItemsCount={flatSlashItems.length}
                  safeSlashIdx={safeSlashIdx}
                  optionRefs={slashOptionRefs}
                  onRefresh={() => {
                    if (project?.id) void loadSlashCatalog(project.id, true);
                  }}
                  onHighlight={setSlashIdx}
                  onSelect={selectSlashItem}
                  onOpenTrust={() => {
                    setSlashMatch(null);
                    onRunSlashCommand("/trust", "");
                  }}
                />
              )}

              {mentionMatch && (
                <MentionPopover
                  listboxId={mentionListboxId}
                  loadingWorkspaceFiles={loadingWorkspaceFiles}
                  filteredMentions={filteredMentions}
                  safeMentionIdx={safeMentionIdx}
                  optionRefs={mentionOptionRefs}
                  onSelect={selectMention}
                />
              )}

              <textarea
                ref={textareaRef}
                className="composer-input"
                role="combobox"
                aria-autocomplete="list"
                aria-expanded={Boolean(slashMatch || mentionMatch)}
                aria-controls={activeControlsId}
                aria-activedescendant={activeDescendantId}
                value={localDraft}
                onChange={handleComposerChange}
                onBlur={flushDraftPersist}
                onPaste={handlePaste}
                onKeyDown={handleKeyDown}
                placeholder={getComposerPlaceholder(running, backgroundActiveCount)}
                rows={1}
              />

              <div className="composer-toolbar">
                <div className="composer-toolbar-left">
                  <button
                    type="button"
                    className="composer-plus-btn"
                    onClick={onOpenPalette}
                    title="開啟指令面板 (Ctrl+K)"
                    aria-label="開啟指令面板"
                  >
                    <Plus size={16} />
                  </button>

                  <button
                    type="button"
                    className="composer-plus-btn"
                    onClick={() => fileInputRef.current?.click()}
                    title="附加圖片或檔案"
                    aria-label="附加圖片或檔案"
                  >
                    <Paperclip size={15} />
                  </button>

                  <button
                    type="button"
                    className="composer-plus-btn"
                    onClick={handleOpenMentionPicker}
                    title="引用工作區檔案 (@)"
                    aria-label="引用工作區檔案"
                  >
                    <AtSign size={15} />
                  </button>

                  <button
                    type="button"
                    className="composer-plus-btn"
                    onClick={handleOpenSlashPicker}
                    title="Slash 指令與 Skills (/)"
                    aria-label="開啟 Slash 指令與 Skills 選單"
                  >
                    <Terminal size={15} />
                  </button>

                  <ModelNodeMenu
                    ref={modelMenuRef}
                    modelNode={modelNode}
                    availableModels={availableModels}
                    onChangeModel={onChangeModel}
                    onManageModels={() => onSelectTab("models")}
                  />
                </div>

                <div className="composer-toolbar-right">
                  <PermissionModeMenu
                    ref={modeMenuRef}
                    mode={mode}
                    onChangeMode={onChangeMode}
                  />

                  {running && stopping && (
                    <span className="stop-confirm-hint" aria-live="polite">
                      正在停止…
                    </span>
                  )}
                  {running && !stopping && stopArmed && (
                    <span className="stop-confirm-hint" aria-live="polite">
                      再按一次 Esc 中斷執行
                    </span>
                  )}

                  {running ? (
                    <>
                      {hasDraftContent && (
                        <button
                          type="button"
                          className="composer-send-btn"
                          onClick={submitDraft}
                          disabled={!canSend}
                          title={anyUploading ? "附件上傳中…" : "加入佇列（目前回合完成後自動送出）"}
                          aria-label="加入排隊佇列"
                        >
                          <ArrowUp size={16} strokeWidth={2.25} />
                        </button>
                      )}
                      <button
                        type="button"
                        className="composer-send-btn stop"
                        onClick={onStop}
                        disabled={stopping}
                        title={stopping ? "正在停止…" : "停止執行（或連按兩次 Esc）"}
                        aria-label={stopping ? "正在停止" : "停止執行"}
                      >
                        {stopping ? (
                          <Loader2 size={13} className="spin" />
                        ) : (
                          <Square size={12} fill="currentColor" />
                        )}
                      </button>
                    </>
                  ) : (
                    <button
                      type="button"
                      className="composer-send-btn"
                      onClick={submitDraft}
                      disabled={!canSend}
                      title={anyUploading ? "附件上傳中…" : "送出 (Enter)"}
                      aria-label="送出"
                    >
                      <ArrowUp size={16} strokeWidth={2.25} />
                    </button>
                  )}
                </div>
              </div>
            </div>
          </div>
        </div>
      );
    }
  )
);
