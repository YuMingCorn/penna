/** Slash and `@` mention popover menus, caret/scoring/IME helpers, workspace file crawler, and pending attachment tray. */

import React from "react";
import { FileText, Image as ImageIcon, Loader2, RefreshCw, Terminal, Wand2, X } from "lucide-react";
import { api } from "../../api/client";
import { formatByteSize, isRasterImagePath } from "../../api/imagePrep";
import type { PendingAttachment } from "../../state/ledger";
import type { SlashCatalogPayload, SlashCommandItem, SlashSkillItem } from "../../types";

const SENSITIVE_NAME_SET = new Set([".git", ".ssh", ".gnupg", ".aws", ".penna", ".env"]);

export function isSensitiveRelPath(relPath: string): boolean {
  const segs = relPath.split("/");
  for (const seg of segs) {
    const low = seg.toLowerCase();
    if (
      SENSITIVE_NAME_SET.has(low) ||
      low.startsWith(".env.") ||
      low.endsWith(".pem") ||
      low.endsWith(".key")
    ) {
      return true;
    }
  }
  return false;
}

export interface MentionMatch {
  start: number;
  end: number;
  query: string;
}

export function findMentionAtCaret(text: string, caret: number): MentionMatch | null {
  const before = text.slice(0, caret);
  const atIdx = before.lastIndexOf("@");
  if (atIdx < 0) return null;
  if (atIdx > 0 && !/\s/.test(before[atIdx - 1])) return null;
  const query = before.slice(atIdx + 1);
  if (/\s/.test(query)) return null;
  return { start: atIdx, end: caret, query };
}

export interface SlashMatch {
  start: number;
  end: number;
  query: string;
  leading: boolean;
}

export function findSlashAtCaret(text: string, caret: number): SlashMatch | null {
  let start = caret;
  while (start > 0 && !/\s/.test(text[start - 1])) {
    start -= 1;
  }
  const tokenBeforeCaret = text.slice(start, caret);
  if (!/^\/[^\s]*$/.test(tokenBeforeCaret)) return null;
  let end = caret;
  while (end < text.length && !/\s/.test(text[end])) {
    end += 1;
  }
  return {
    start,
    end,
    query: tokenBeforeCaret.slice(1),
    leading: start === 0,
  };
}

export function scoreSlashSkill(item: SlashSkillItem, q: string): number {
  if (!q) return 0;
  const nameLow = item.name.toLowerCase();
  const skillLow = item.skillName.toLowerCase();
  const bareName = nameLow.replace(/^\//, "");
  if (bareName === q || skillLow === q || nameLow === `/${q}`) return 0;
  if (skillLow.startsWith(q) || bareName.startsWith(q)) return 1;
  if (skillLow.includes(q) || bareName.includes(q)) return 3;
  if (item.description.toLowerCase().includes(q) || item.source.toLowerCase().includes(q)) {
    return 4;
  }
  return -1;
}

export function scoreSlashCommand(item: SlashCommandItem, q: string): number {
  if (!q) return 0;
  const nameLow = item.name.toLowerCase();
  const bareName = nameLow.replace(/^\//, "");
  const aliasLows = item.aliases.map((a) => a.toLowerCase().replace(/^\//, ""));
  if (bareName === q || nameLow === `/${q}` || aliasLows.includes(q)) return 0;
  if (bareName.startsWith(q)) return 1;
  if (aliasLows.some((a) => a.startsWith(q))) return 2;
  if (bareName.includes(q) || aliasLows.some((a) => a.includes(q))) return 3;
  if (item.description.toLowerCase().includes(q) || item.group.toLowerCase().includes(q)) {
    return 4;
  }
  return -1;
}

export function isImeComposing(e: React.KeyboardEvent): boolean {
  return Boolean(e.nativeEvent.isComposing || e.keyCode === 229);
}

export type FlatSlashItem =
  | { kind: "skill"; item: SlashSkillItem }
  | { kind: "command"; item: SlashCommandItem };

export function getSlashTokenText(entryItem: FlatSlashItem): string {
  if (entryItem.kind === "skill") {
    return entryItem.item.name.startsWith("/")
      ? entryItem.item.name
      : `/${entryItem.item.skillName}`;
  }
  return entryItem.item.name;
}

export function extractClipboardFiles(dt: DataTransfer | null): File[] {
  if (!dt) return [];
  const pastedFiles: File[] = [];
  for (let i = 0; i < dt.items.length; i += 1) {
    const item = dt.items[i];
    if (item.kind === "file") {
      const f = item.getAsFile();
      if (f) pastedFiles.push(f);
    }
  }
  if (pastedFiles.length === 0 && dt.files.length > 0) {
    for (let i = 0; i < dt.files.length; i += 1) pastedFiles.push(dt.files[i]);
  }
  return pastedFiles;
}

export function computeSlashItems(
  slashMatch: SlashMatch | null,
  activeSlashCatalog: SlashCatalogPayload | undefined
): {
  visibleSkills: SlashSkillItem[];
  visibleCommands: SlashCommandItem[];
  flatSlashItems: FlatSlashItem[];
} {
  if (!slashMatch) {
    return {
      visibleSkills: [],
      visibleCommands: [],
      flatSlashItems: [],
    };
  }
  const q = slashMatch.query.toLowerCase();
  const rawSkills = activeSlashCatalog?.skills ?? [];
  const rawCommands = slashMatch.leading ? activeSlashCatalog?.commands ?? [] : [];

  const visibleSkills = rawSkills
    .map((item) => ({ item, score: scoreSlashSkill(item, q) }))
    .filter((x) => x.score >= 0)
    .sort((a, b) => a.score - b.score || a.item.skillName.localeCompare(b.item.skillName))
    .map((x) => x.item);

  const visibleCommands = rawCommands
    .map((item) => ({ item, score: scoreSlashCommand(item, q) }))
    .filter((x) => x.score >= 0)
    .sort((a, b) => a.score - b.score || a.item.name.localeCompare(b.item.name))
    .map((x) => x.item);

  const flatSlashItems: FlatSlashItem[] = [
    ...visibleSkills.map((item) => ({ kind: "skill" as const, item })),
    ...visibleCommands.map((item) => ({ kind: "command" as const, item })),
  ];

  return { visibleSkills, visibleCommands, flatSlashItems };
}

export function filterMentions(
  mentionMatch: MentionMatch | null,
  files: string[]
): string[] {
  if (!mentionMatch) return [];
  const q = mentionMatch.query.toLowerCase();
  if (!q) return files.slice(0, 10);
  return files.filter((p) => p.toLowerCase().includes(q)).slice(0, 10);
}

export async function fetchWorkspaceFilePaths(projectId: string): Promise<string[]> {
  const collected: string[] = [];
  const queue: { path: string; depth: number }[] = [{ path: "", depth: 0 }];
  while (queue.length > 0 && collected.length < 300) {
    const batch = queue.splice(0, 4);
    const results = await Promise.all(
      batch.map((item) => api.listFiles(projectId, item.path).catch(() => null))
    );
    for (let i = 0; i < batch.length; i += 1) {
      const res = results[i];
      const depth = batch[i].depth;
      if (!res) continue;
      for (const ent of res.entries) {
        if (isSensitiveRelPath(ent.path)) continue;
        if (ent.kind === "dir") {
          if (depth < 3 && queue.length < 40) {
            queue.push({ path: ent.path, depth: depth + 1 });
          }
        } else if (ent.kind === "file") {
          collected.push(ent.path);
          if (collected.length >= 300) break;
        }
      }
    }
  }
  collected.sort((a, b) => a.localeCompare(b));
  return collected;
}

export const PendingAttachmentTray: React.FC<{
  pendingAttachments: PendingAttachment[];
  onRemoveAttachment: (localId: string) => void;
}> = React.memo(({ pendingAttachments, onRemoveAttachment }) => {
  if (pendingAttachments.length === 0) return null;
  return (
    <div className="pending-att-tray">
      {pendingAttachments.map((att) => {
        const thumbSrc = att.url ?? att.previewUrl;
        return (
          <div
            key={att.localId}
            className={`pending-att-item${att.kind === "image" ? " is-image" : ""}${
              att.uploading ? " is-uploading" : ""
            }`}
            title={att.workspacePath || att.name}
          >
            {att.kind === "image" && thumbSrc ? (
              <div className="pending-att-thumb-wrap">
                <img src={thumbSrc} alt={att.name} className="pending-att-thumb" />
                {att.uploading && (
                  <div className="pending-att-spinner">
                    <Loader2 size={14} className="spin" color="var(--accent)" />
                  </div>
                )}
              </div>
            ) : (
              <span className="pending-att-icon">
                {att.uploading ? (
                  <Loader2 size={13} className="spin" color="var(--accent)" />
                ) : att.kind === "image" ? (
                  <ImageIcon size={13} color="var(--accent)" />
                ) : (
                  <FileText size={13} color="var(--accent)" />
                )}
              </span>
            )}
            <div className="pending-att-info">
              <span className="pending-att-name">
                {att.workspacePath ? `@${att.workspacePath}` : att.name}
              </span>
              <span className="pending-att-meta">
                {att.uploading
                  ? "上傳中…"
                  : att.width && att.height
                    ? `${att.width}×${att.height} · ${formatByteSize(att.byteSize)}`
                    : att.workspacePath && !isRasterImagePath(att.workspacePath)
                      ? "workspace ref"
                      : formatByteSize(att.byteSize)}
              </span>
            </div>
            <button
              type="button"
              className="pending-att-remove"
              onClick={() => onRemoveAttachment(att.localId)}
              title="移除附件"
            >
              <X size={11} />
            </button>
          </div>
        );
      })}
    </div>
  );
});

export interface SlashPopoverProps {
  listboxId: string;
  leading: boolean;
  skillCount: number;
  projectId: string | undefined;
  activeSlashCatalog: SlashCatalogPayload | undefined;
  loadingSlashCatalog: boolean;
  slashFetchError: string;
  visibleSkills: SlashSkillItem[];
  visibleCommands: SlashCommandItem[];
  flatSlashItemsCount: number;
  safeSlashIdx: number;
  optionRefs: React.MutableRefObject<(HTMLButtonElement | null)[]>;
  onRefresh: () => void;
  onHighlight: (idx: number) => void;
  onSelect: (item: FlatSlashItem) => void;
  onOpenTrust: () => void;
}

export const SlashPopover: React.FC<SlashPopoverProps> = ({
  listboxId,
  leading,
  skillCount,
  projectId,
  activeSlashCatalog,
  loadingSlashCatalog,
  slashFetchError,
  visibleSkills,
  visibleCommands,
  flatSlashItemsCount,
  safeSlashIdx,
  optionRefs,
  onRefresh,
  onHighlight,
  onSelect,
  onOpenTrust,
}) => (
  <div className="slash-popover">
    <div className="slash-head">
      <div className="slash-head-left">
        <span>{leading ? "Slash 指令與 Skills" : "載入 Skill（行內 /skill）"}</span>
        <span className="slash-count-pill">{skillCount} skills</span>
        {activeSlashCatalog && !activeSlashCatalog.trusted && (
          <span
            className="slash-warn-pill"
            title="受限模式下專案 Skills 停用，請管理 Workspace Trust"
          >
            受限模式
          </span>
        )}
      </div>
      <div className="slash-head-actions">
        <button
          type="button"
          className="slash-refresh-btn"
          disabled={loadingSlashCatalog || !projectId}
          onMouseDown={(e) => {
            e.preventDefault();
            onRefresh();
          }}
          title="重新掃描 Slash 指令與 Skills"
          aria-label="重新掃描 Slash 指令與 Skills"
        >
          <RefreshCw size={12} className={loadingSlashCatalog ? "spin" : undefined} />
        </button>
      </div>
    </div>
    {(slashFetchError ||
      (activeSlashCatalog?.errors && activeSlashCatalog.errors.length > 0)) && (
      <div className="slash-errors-banner" role="status">
        {slashFetchError && <div className="slash-error-line is-error">{slashFetchError}</div>}
        {activeSlashCatalog?.errors?.slice(0, 3).map((err, idx) => (
          <div key={idx} className="slash-error-line">
            {err}
          </div>
        ))}
        {activeSlashCatalog && !activeSlashCatalog.trusted && (
          <button
            type="button"
            className="slash-trust-inline-btn"
            onMouseDown={(e) => {
              e.preventDefault();
              onOpenTrust();
            }}
          >
            開啟 /trust 管理信任
          </button>
        )}
      </div>
    )}
    <div
      id={listboxId}
      role="listbox"
      aria-label="Slash 指令與 Skills 清單"
      className="slash-list"
    >
      {loadingSlashCatalog && !activeSlashCatalog ? (
        <div className="mention-empty">載入指令與 Skills 清單中…</div>
      ) : flatSlashItemsCount === 0 ? (
        <div className="mention-empty">找不到符合的指令或 Skill</div>
      ) : (
        <>
          {visibleSkills.length > 0 && (
            <>
              <div className="slash-section-label">Skills</div>
              {visibleSkills.map((skill, sIdx) => {
                const idx = sIdx;
                const active = idx === safeSlashIdx;
                const displayName = skill.name.startsWith("/")
                  ? skill.name
                  : `/${skill.skillName}`;
                return (
                  <button
                    key={`skill:${skill.source}:${skill.skillName}`}
                    id={`chat-slash-opt-${idx}`}
                    ref={(el) => {
                      optionRefs.current[idx] = el;
                    }}
                    type="button"
                    role="option"
                    aria-selected={active}
                    className={`slash-item${active ? " active" : ""}`}
                    onMouseEnter={() => onHighlight(idx)}
                    onMouseDown={(e) => {
                      e.preventDefault();
                      onSelect({ kind: "skill", item: skill });
                    }}
                  >
                    <span className="slash-item-icon is-skill">
                      <Wand2 size={13} />
                    </span>
                    <span className="slash-item-main">
                      <span className="slash-item-top">
                        <span className="slash-item-name">{displayName}</span>
                        <span className="slash-source-badge">{skill.source}</span>
                        {skill.unmet.length > 0 && (
                          <span
                            className="slash-unmet-badge"
                            title={`缺少依賴：${skill.unmet.join(", ")}`}
                          >
                            缺少依賴
                          </span>
                        )}
                      </span>
                      {skill.description && (
                        <span className="slash-item-desc">{skill.description}</span>
                      )}
                    </span>
                  </button>
                );
              })}
            </>
          )}
          {visibleCommands.length > 0 && (
            <>
              <div className="slash-section-label">指令 (Commands)</div>
              {visibleCommands.map((cmd, cIdx) => {
                const idx = visibleSkills.length + cIdx;
                const active = idx === safeSlashIdx;
                return (
                  <button
                    key={`cmd:${cmd.name}`}
                    id={`chat-slash-opt-${idx}`}
                    ref={(el) => {
                      optionRefs.current[idx] = el;
                    }}
                    type="button"
                    role="option"
                    aria-selected={active}
                    className={`slash-item${active ? " active" : ""}`}
                    onMouseEnter={() => onHighlight(idx)}
                    onMouseDown={(e) => {
                      e.preventDefault();
                      onSelect({ kind: "command", item: cmd });
                    }}
                  >
                    <span className="slash-item-icon">
                      <Terminal size={13} />
                    </span>
                    <span className="slash-item-main">
                      <span className="slash-item-top">
                        <span className="slash-item-name">{cmd.name}</span>
                        {cmd.args && <span className="slash-item-args">{cmd.args}</span>}
                        {cmd.group && <span className="slash-group-badge">{cmd.group}</span>}
                      </span>
                      {cmd.description && (
                        <span className="slash-item-desc">{cmd.description}</span>
                      )}
                    </span>
                  </button>
                );
              })}
            </>
          )}
        </>
      )}
    </div>
    <div className="slash-footer-hint">Tab 補全 · Enter 選擇 · Esc 關閉</div>
  </div>
);

export const MentionPopover: React.FC<{
  listboxId: string;
  loadingWorkspaceFiles: boolean;
  filteredMentions: string[];
  safeMentionIdx: number;
  optionRefs: React.MutableRefObject<(HTMLButtonElement | null)[]>;
  onSelect: (relPath: string) => void;
}> = ({
  listboxId,
  loadingWorkspaceFiles,
  filteredMentions,
  safeMentionIdx,
  optionRefs,
  onSelect,
}) => (
  <div className="mention-popover">
    <div className="mention-head">
      <span>工作區檔案（@ 引用）</span>
      {loadingWorkspaceFiles && <Loader2 size={11} className="spin" />}
    </div>
    <div id={listboxId} role="listbox" aria-label="工作區檔案提及清單">
      {filteredMentions.length === 0 ? (
        <div className="mention-empty">
          {loadingWorkspaceFiles ? "掃描工作區檔案中…" : "找不到符合的工作區檔案"}
        </div>
      ) : (
        filteredMentions.map((relPath, idx) => (
          <button
            key={relPath}
            id={`chat-mention-opt-${idx}`}
            ref={(el) => {
              optionRefs.current[idx] = el;
            }}
            type="button"
            role="option"
            aria-selected={idx === safeMentionIdx}
            className={`mention-item${idx === safeMentionIdx ? " active" : ""}`}
            onMouseDown={(e) => {
              e.preventDefault();
              onSelect(relPath);
            }}
          >
            {isRasterImagePath(relPath) ? (
              <ImageIcon size={12} color="var(--accent)" />
            ) : (
              <FileText size={12} color="var(--text-muted)" />
            )}
            <span>{relPath}</span>
          </button>
        ))
      )}
    </div>
  </div>
);
