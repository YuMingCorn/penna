/** AGY-proportioned Chat View with vertically centered calm welcome stage, structured tool-call spine, docked Approval Bar, and floating two-tier composer. */

import React, { useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  AtSign,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FileText,
  FolderGit2,
  FolderOpen,
  HelpCircle,
  Image as ImageIcon,
  Loader2,
  Paperclip,
  Plus,
  RefreshCw,
  Square,
  Terminal,
  Upload,
  Wand2,
  X,
} from "lucide-react";
import { api } from "../api/client";
import { formatByteSize, isRasterImagePath } from "../api/imagePrep";
import { draftStore, type PendingAttachment, type SessionLedgerEntry } from "../state/ledger";
import type {
  PendingApproval,
  PendingQuestion,
  PermissionMode,
  ProjectEntry,
  SlashCatalogPayload,
  SlashCommandItem,
  SlashResultCardData,
  SlashSkillItem,
  ViewTab,
  WebAttachment,
  WebMessage,
  WebToolCall,
} from "../types";
import {
  ModelNodeMenu,
  PERMISSION_MODES,
  PermissionModeMenu,
  type ComposerMenuHandle,
} from "./ComposerSelectMenu";
import { PixelQuill } from "./PixelQuill";
import { MarkdownContent, VirtualizedBlock } from "./VirtualizedBlock";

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

interface ChatViewProps {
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

const SENSITIVE_NAME_SET = new Set([".git", ".ssh", ".gnupg", ".aws", ".penna", ".env"]);

function isSensitiveRelPath(relPath: string): boolean {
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

interface MentionMatch {
  start: number;
  end: number;
  query: string;
}

function findMentionAtCaret(text: string, caret: number): MentionMatch | null {
  const before = text.slice(0, caret);
  const atIdx = before.lastIndexOf("@");
  if (atIdx < 0) return null;
  if (atIdx > 0 && !/\s/.test(before[atIdx - 1])) return null;
  const query = before.slice(atIdx + 1);
  if (/\s/.test(query)) return null;
  return { start: atIdx, end: caret, query };
}

interface SlashMatch {
  start: number;
  end: number;
  query: string;
  leading: boolean;
}

function findSlashAtCaret(text: string, caret: number): SlashMatch | null {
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

function scoreSlashSkill(item: SlashSkillItem, q: string): number {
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

function scoreSlashCommand(item: SlashCommandItem, q: string): number {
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

function isImeComposing(e: React.KeyboardEvent): boolean {
  return Boolean(e.nativeEvent.isComposing || e.keyCode === 229);
}

const AttachmentLightbox: React.FC<{
  item: WebAttachment;
  onClose: () => void;
}> = ({ item, onClose }) => {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="lightbox-backdrop" onClick={onClose} role="dialog" aria-modal="true">
      <div className="lightbox-card" onClick={(e) => e.stopPropagation()}>
        <div className="lightbox-head">
          <div className="lightbox-meta">
            <strong>{item.name}</strong>
            <span className="mono" style={{ color: "var(--text-muted)", fontSize: 11.5 }}>
              {item.width && item.height ? `${item.width}×${item.height} · ` : ""}
              {formatByteSize(item.byteSize)}
            </span>
          </div>
          <button type="button" className="btn-icon" onClick={onClose} title="關閉 (Esc)">
            <X size={16} />
          </button>
        </div>
        <div className="lightbox-body">
          <img src={item.url} alt={item.name} className="lightbox-img" />
        </div>
      </div>
    </div>
  );
};

const MessageAttachments: React.FC<{
  attachments: WebAttachment[];
  onOpenLightbox: (att: WebAttachment) => void;
}> = React.memo(({ attachments, onOpenLightbox }) => {
  const images = attachments.filter((a) => a.kind === "image");
  const files = attachments.filter((a) => a.kind === "file");

  return (
    <div className="msg-attachments">
      {images.length > 0 && (
        <div className="msg-image-grid">
          {images.map((img) =>
            img.url ? (
              <button
                key={img.id}
                type="button"
                className="msg-image-thumb"
                onClick={() => onOpenLightbox(img)}
                title={`${img.name}${img.width && img.height ? ` (${img.width}×${img.height})` : ""}`}
              >
                <img src={img.url} alt={img.name} loading="lazy" />
                <span className="msg-image-cap">{img.name}</span>
              </button>
            ) : (
              <div key={img.id} className="att-chip">
                <ImageIcon size={12} color="var(--accent)" />
                <span className="att-chip-name">{img.name}</span>
                {img.byteSize > 0 && (
                  <span className="att-chip-size">{formatByteSize(img.byteSize)}</span>
                )}
              </div>
            )
          )}
        </div>
      )}
      {files.length > 0 && (
        <div className="msg-file-chips">
          {files.map((f) => (
            <div key={f.id} className="att-chip" title={f.workspacePath || f.path || f.name}>
              <FileText size={12} color="var(--accent)" />
              <span className="att-chip-name">{f.workspacePath || f.name}</span>
              {f.byteSize > 0 && (
                <span className="att-chip-size">{formatByteSize(f.byteSize)}</span>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
});

const STARTER_PROMPTS = [
  "快速導覽這個專案的架構與進入點",
  "檢查目前 Git 變更並做 Code Review",
  "找出測試失敗原因並提出最小修復方案",
];

function shortStr(val: unknown, maxLen = 72): string {
  if (typeof val !== "string") return "";
  const oneLine = val.replace(/\s+/g, " ").trim();
  return oneLine.length > maxLen ? `${oneLine.slice(0, maxLen)}…` : oneLine;
}

function summarizeToolIntent(name: string, args: Record<string, unknown>): {
  tool: string;
  detail: string;
} {
  const lower = name.toLowerCase();
  const pathVal =
    shortStr(args.path) ||
    shortStr(args.file_path) ||
    shortStr(args.target) ||
    shortStr(args.directory);
  const cmdVal = shortStr(args.command) || shortStr(args.cmd);
  const patternVal = shortStr(args.pattern) || shortStr(args.query) || shortStr(args.glob);
  const urlVal = shortStr(args.url);

  if (lower.includes("bash") || lower.includes("shell") || lower.includes("exec")) {
    return { tool: name, detail: cmdVal };
  }
  if (lower.includes("read") || lower.includes("view")) {
    return { tool: name, detail: pathVal };
  }
  if (lower.includes("edit") || lower.includes("write") || lower.includes("patch")) {
    return { tool: name, detail: pathVal };
  }
  if (lower.includes("grep") || lower.includes("search") || lower.includes("glob")) {
    if (patternVal && pathVal) return { tool: name, detail: `"${patternVal}" in ${pathVal}` };
    return { tool: name, detail: patternVal ? `"${patternVal}"` : "" };
  }
  if (lower.includes("web") || lower.includes("fetch")) {
    return { tool: name, detail: urlVal };
  }
  if (pathVal) return { tool: name, detail: pathVal };
  const firstKey = Object.keys(args)[0];
  if (firstKey) {
    const snippet = shortStr(String(args[firstKey] ?? ""), 54);
    if (snippet) return { tool: name, detail: `${firstKey}: ${snippet}` };
  }
  return { tool: name, detail: "" };
}

type SpineEntry =
  | { kind: "thinking"; key: string; text: string; durationS?: number }
  | { kind: "paired_tool"; key: string; tc: WebToolCall; result?: WebMessage }
  | { kind: "orphan_tool"; key: string; msg: WebMessage };

function buildTurnSpineItems(messages: WebMessage[]): SpineEntry[] {
  const resultByCallId = new Map<string, WebMessage>();
  for (const m of messages) {
    if (m.role === "tool" && m.toolCallId && !resultByCallId.has(m.toolCallId)) {
      resultByCallId.set(m.toolCallId, m);
    }
  }

  const consumedToolSlotIds = new Set<string>();
  for (const m of messages) {
    if (m.role === "tool" || !m.toolCalls) continue;
    for (const tc of m.toolCalls) {
      const matched = tc.id ? resultByCallId.get(tc.id) : undefined;
      if (matched) {
        consumedToolSlotIds.add(matched.slotId);
      }
    }
  }

  const entries: SpineEntry[] = [];
  for (const m of messages) {
    if (m.role === "tool") {
      if (!consumedToolSlotIds.has(m.slotId)) {
        entries.push({ kind: "orphan_tool", key: m.slotId, msg: m });
      }
      continue;
    }
    if (m.thinking) {
      entries.push({
        kind: "thinking",
        key: `${m.slotId}:thinking`,
        text: m.thinking,
        durationS: m.durationS,
      });
    }
    if (m.toolCalls) {
      for (const tc of m.toolCalls) {
        const matched = tc.id ? resultByCallId.get(tc.id) : undefined;
        entries.push({
          kind: "paired_tool",
          key: `${m.slotId}:tc:${tc.id}`,
          tc,
          result: matched,
        });
      }
    }
  }
  return entries;
}

const ThinkingStep: React.FC<{
  text: string;
  live?: boolean;
  hasProse?: boolean;
  durationS?: number;
  startTimeMs?: number | null;
}> = React.memo(({ text, live = false, hasProse = false, durationS, startTimeMs }) => {
  const [isOpen, setIsOpen] = useState(false);
  const [elapsedMs, setElapsedMs] = useState(0);
  const frozenElapsedRef = useRef<number | null>(null);

  useEffect(() => {
    if (!live || !startTimeMs) {
      return;
    }
    if (hasProse) {
      if (frozenElapsedRef.current === null) {
        const finalMs = Math.max(0, Date.now() - startTimeMs);
        frozenElapsedRef.current = finalMs;
        setElapsedMs(finalMs);
      }
      return;
    }
    frozenElapsedRef.current = null;
    const update = () => {
      setElapsedMs(Math.max(0, Date.now() - startTimeMs));
    };
    update();
    const timer = window.setInterval(update, 500);
    return () => window.clearInterval(timer);
  }, [live, hasProse, startTimeMs]);

  const handleToggle = (e: React.MouseEvent<HTMLElement>) => {
    e.preventDefault();
    setIsOpen((v) => !v);
  };

  let summaryText: string;
  if (live) {
    const secs = startTimeMs ? (elapsedMs / 1000).toFixed(1) : null;
    if (!hasProse) {
      summaryText = secs !== null ? `thought · ${secs}s · live` : "thought · live";
    } else {
      summaryText = secs !== null ? `thought · ${secs}s` : "thought";
    }
  } else {
    const charsPart = `${text.length.toLocaleString()} chars`;
    summaryText =
      typeof durationS === "number"
        ? `thought · ${durationS.toFixed(1)}s · ${charsPart}`
        : `thought · ${charsPart}`;
  }

  return (
    <div className="spine-item">
      <details className="thinking-line" open={isOpen}>
        <summary onClick={handleToggle}>{summaryText}</summary>
        <div className="thinking-content">
          <MarkdownContent text={text} streaming={live} />
        </div>
      </details>
    </div>
  );
});

const PairedToolStep: React.FC<{ tc: WebToolCall; result?: WebMessage }> = React.memo(
  ({ tc, result }) => {
    const [expanded, setExpanded] = useState(Boolean(result?.isError));
    const [fullContent, setFullContent] = useState<string | null>(null);
    const [loadingFull, setLoadingFull] = useState(false);

    useEffect(() => {
      if (result?.isError) setExpanded(true);
    }, [result?.isError]);

    const safeArgs = tc.args ?? {};
    const hasArgs = Object.keys(safeArgs).length > 0;
    const canExpand = hasArgs || Boolean(result);
    const { tool, detail } = summarizeToolIntent(tc.name, safeArgs);

    const loadFull = async () => {
      if (!result?.outputPath || loadingFull) return;
      setLoadingFull(true);
      try {
        let offset = 0;
        let combined = "";
        for (let i = 0; i < 8; i++) {
          const res = await api.readToolOutput(result.outputPath, offset);
          combined += res.content;
          if (res.eof) break;
          offset = res.nextOffset;
        }
        setFullContent(combined);
        setExpanded(true);
      } finally {
        setLoadingFull(false);
      }
    };

    const display = fullContent ?? result?.content ?? "";
    let statusText = "call";
    let statusClass = "";
    if (result) {
      const base = result.isError
        ? typeof result.exitCode === "number"
          ? `err · exit ${result.exitCode}`
          : "err"
        : typeof result.exitCode === "number" && result.exitCode !== 0
          ? `exit ${result.exitCode}`
          : "ok";
      statusText =
        typeof result.durationS === "number"
          ? `${base} · ${result.durationS.toFixed(2)}s`
          : base;
      statusClass = result.isError ? " is-error" : " is-ok";
    }

    return (
      <div className="spine-item">
        <button
          type="button"
          className="spine-btn"
          onClick={() => canExpand && setExpanded((v) => !v)}
          disabled={!canExpand}
        >
          <span className="spine-main">
            {canExpand ? (
              expanded ? (
                <ChevronDown size={13} color="var(--text-muted)" />
              ) : (
                <ChevronRight size={13} color="var(--text-muted)" />
              )
            ) : null}
            {result ? (
              <CheckCircle2
                size={13}
                color={result.isError ? "var(--rose)" : "var(--emerald)"}
              />
            ) : (
              <span
                aria-hidden="true"
                style={{
                  width: 6,
                  height: 6,
                  borderRadius: "50%",
                  background: "var(--text-muted)",
                  opacity: 0.7,
                  flexShrink: 0,
                  marginLeft: 3,
                  marginRight: 3,
                }}
              />
            )}
            <strong className={`spine-tool${result?.isError ? " is-error" : ""}`}>
              {tool}
            </strong>
            {detail && (
              <span className="spine-arg" title={detail}>
                {detail}
              </span>
            )}
          </span>
          <span className={`spine-meta${statusClass}`}>[{statusText}]</span>
        </button>
        {expanded && canExpand && (
          <div className="spine-detail">
            {hasArgs && (
              <VirtualizedBlock
                text={JSON.stringify(safeArgs, null, 2)}
                language="json"
                maxHeight={160}
                title="args"
              />
            )}
            {result && (
              <>
                <VirtualizedBlock
                  text={display || "(無輸出)"}
                  language={result.toolName || tc.name || "output"}
                  maxHeight={280}
                  title={result.isError ? "stderr" : "stdout"}
                />
                {result.outputPath && (result.truncated || result.outputPath) && !fullContent && (
                  <div style={{ padding: "8px 10px" }}>
                    <button type="button" className="btn" onClick={loadFull} disabled={loadingFull}>
                      {loadingFull ? "載入中..." : "載入完整工具輸出"}
                    </button>
                  </div>
                )}
              </>
            )}
          </div>
        )}
      </div>
    );
  }
);

const ToolMessageCard: React.FC<{ msg: WebMessage }> = React.memo(({ msg }) => {
  const [expanded, setExpanded] = useState(Boolean(msg.isError));
  const [fullContent, setFullContent] = useState<string | null>(null);
  const [loadingFull, setLoadingFull] = useState(false);

  const loadFull = async () => {
    if (!msg.outputPath || loadingFull) return;
    setLoadingFull(true);
    try {
      let offset = 0;
      let combined = "";
      for (let i = 0; i < 8; i++) {
        const res = await api.readToolOutput(msg.outputPath, offset);
        combined += res.content;
        if (res.eof) break;
        offset = res.nextOffset;
      }
      setFullContent(combined);
      setExpanded(true);
    } finally {
      setLoadingFull(false);
    }
  };

  const display = fullContent ?? msg.content;
  const lineCount = display ? display.split(/\r?\n/).length : 0;
  const statusText = msg.isError
    ? typeof msg.exitCode === "number"
      ? `err · exit ${msg.exitCode}`
      : "error"
    : typeof msg.exitCode === "number"
      ? `exit ${msg.exitCode}`
      : "ok";

  return (
    <div className="spine-item">
      <button type="button" className="spine-btn" onClick={() => setExpanded((v) => !v)}>
        <span className="spine-main">
          {expanded ? (
            <ChevronDown size={13} color="var(--text-muted)" />
          ) : (
            <ChevronRight size={13} color="var(--text-muted)" />
          )}
          <strong className={`spine-tool${msg.isError ? " is-error" : ""}`}>
            {msg.toolName || "tool"}
          </strong>
          <span className="spine-arg">{lineCount} lines</span>
        </span>
        <span className={`spine-meta${msg.isError ? " is-error" : " is-ok"}`}>
          [{statusText}
          {typeof msg.durationS === "number" ? ` · ${msg.durationS.toFixed(2)}s` : ""}]
        </span>
      </button>
      {expanded && (
        <div className="spine-detail">
          <VirtualizedBlock
            text={display || "(無輸出)"}
            language={msg.toolName || "output"}
            maxHeight={320}
          />
          {(msg.truncated || msg.outputPath) && !fullContent && msg.outputPath && (
            <div style={{ padding: "8px 10px" }}>
              <button type="button" className="btn" onClick={loadFull} disabled={loadingFull}>
                {loadingFull ? "載入中..." : "載入完整工具輸出"}
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
});

const LiveToolStep: React.FC<{
  tc: WebToolCall;
  res: SessionLedgerEntry["streamToolResults"][string] | undefined;
}> = React.memo(({ tc, res }) => {
  const [expanded, setExpanded] = useState(Boolean(res?.isError));
  const safeArgs = tc.args ?? {};
  const { tool, detail } = summarizeToolIntent(tc.name, safeArgs);

  useEffect(() => {
    if (res?.isError) setExpanded(true);
  }, [res?.isError]);

  const statusText = res
    ? res.isError
      ? "error"
      : res.durationS !== undefined
        ? `ok · ${res.durationS.toFixed(2)}s`
        : "ok"
    : "running";

  return (
    <div className="spine-item">
      <button type="button" className="spine-btn" onClick={() => setExpanded((v) => !v)}>
        <span className="spine-main">
          {expanded ? (
            <ChevronDown size={13} color="var(--text-muted)" />
          ) : (
            <ChevronRight size={13} color="var(--text-muted)" />
          )}
          {res ? (
            <CheckCircle2 size={13} color={res.isError ? "var(--rose)" : "var(--emerald)"} />
          ) : (
            <Loader2 size={13} className="spin" color="var(--accent)" />
          )}
          <strong className="spine-tool">{tool}</strong>
          {detail && (
            <span className="spine-arg" title={detail}>
              {detail}
            </span>
          )}
          {tc.progress && !res && <span className="spine-progress">· {tc.progress}</span>}
        </span>
        <span
          className={`spine-meta${
            res ? (res.isError ? " is-error" : " is-ok") : " is-running"
          }`}
        >
          [{statusText}]
        </span>
      </button>
      {expanded && (
        <div className="spine-detail">
          {Object.keys(safeArgs).length > 0 && (
            <VirtualizedBlock
              text={JSON.stringify(safeArgs, null, 2)}
              language="json"
              maxHeight={140}
              title="args"
            />
          )}
          {res && (
            <VirtualizedBlock
              text={res.content || "(無輸出)"}
              language="output"
              maxHeight={220}
              title={res.isError ? "stderr" : "stdout"}
            />
          )}
        </div>
      )}
    </div>
  );
});

const ApprovalBar: React.FC<{
  approvals: PendingApproval[];
  questions: PendingQuestion[];
  modalOpen: boolean;
  onDecideApproval: ChatViewProps["onDecideApproval"];
  onAnswerQuestion: ChatViewProps["onAnswerQuestion"];
}> = React.memo(({ approvals, questions, modalOpen, onDecideApproval, onAnswerQuestion }) => {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [questionSelections, setQuestionSelections] = useState<Record<number, string[]>>({});
  const [questionTexts, setQuestionTexts] = useState<Record<number, string>>({});

  const activeApproval = approvals[0];
  const activeQuestion = !activeApproval ? questions[0] : undefined;

  const decideRef = useRef<(action: "allow_once" | "allow_always" | "deny") => Promise<void>>(
    async () => {}
  );

  decideRef.current = async (action: "allow_once" | "allow_always" | "deny") => {
    if (!activeApproval) return;
    setBusy(true);
    try {
      await onDecideApproval(activeApproval.requestId, action, note);
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    setNote("");
    setQuestionSelections({});
    setQuestionTexts({});
  }, [activeApproval?.requestId, activeQuestion?.requestId]);

  useEffect(() => {
    if (!activeApproval || modalOpen || busy) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const target = document.activeElement;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          (target instanceof HTMLElement && target.isContentEditable))
      ) {
        return;
      }
      const key = e.key.toLowerCase();
      if (key === "n") {
        e.preventDefault();
        void decideRef.current("deny");
      } else if (key === "y" && !activeApproval.destructive) {
        e.preventDefault();
        void decideRef.current("allow_once");
      } else if (
        key === "a" &&
        activeApproval.allowAlwaysEligible &&
        !activeApproval.destructive
      ) {
        e.preventDefault();
        void decideRef.current("allow_always");
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [activeApproval, modalOpen, busy]);

  if (!activeApproval && !activeQuestion) return null;

  if (activeApproval) {
    const argsJson = JSON.stringify(activeApproval.args, null, 2);
    const decide = (action: "allow_once" | "allow_always" | "deny") => decideRef.current(action);
    return (
      <div className={`approval-dock${activeApproval.destructive ? " destructive" : ""}`}>
        <div className="approval-head">
          <div className="approval-head-left">
            {activeApproval.destructive ? (
              <span className="tag tag-danger">
                <AlertTriangle size={11} /> DESTRUCTIVE
              </span>
            ) : (
              <span className="tag tag-warn">APPROVAL REQUIRED</span>
            )}
            <span className="approval-tool">
              <code>{activeApproval.tool}</code>
            </span>
            {activeApproval.agentName && activeApproval.agentName !== "lead" && (
              <span className="tag">{activeApproval.agentName}</span>
            )}
          </div>
          {approvals.length > 1 && <span className="tag tag-warn">+{approvals.length - 1}</span>}
        </div>
        {activeApproval.reason && <div className="approval-reason">{activeApproval.reason}</div>}
        <VirtualizedBlock text={argsJson} language="json" maxHeight={140} title="args" />
        <div className="approval-actions">
          <button
            type="button"
            className="btn-term primary"
            disabled={busy}
            onClick={() => void decide("allow_once")}
          >
            允許這次
            {!activeApproval.destructive && <span className="kbd">Y</span>}
          </button>
          {activeApproval.allowAlwaysEligible && !activeApproval.destructive && (
            <button
              type="button"
              className="btn-term"
              disabled={busy}
              onClick={() => void decide("allow_always")}
            >
              永遠允許此規則
              <span className="kbd">A</span>
            </button>
          )}
          <button
            type="button"
            className="btn-term danger"
            disabled={busy}
            onClick={() => void decide("deny")}
          >
            拒絕
            <span className="kbd">N</span>
          </button>
          <input
            className="input"
            style={{ flex: 1, minWidth: 160 }}
            value={note}
            onChange={(e) => setNote(e.target.value)}
            onKeyDown={(e) => {
              if (isImeComposing(e) || busy) return;
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                if (activeApproval.destructive) {
                  if (note.trim()) void decide("deny");
                  return;
                }
                void decide("allow_once");
              }
            }}
            placeholder="選填拒絕理由或補充說明…"
          />
        </div>
      </div>
    );
  }

  if (activeQuestion) {
    const submitAnswers = async () => {
      setBusy(true);
      try {
        const answers = activeQuestion.questions.map((_q, idx) => ({
          selected: questionSelections[idx] ?? [],
          text: questionTexts[idx] ?? "",
          skipped: false,
        }));
        await onAnswerQuestion(activeQuestion.requestId, answers);
      } finally {
        setBusy(false);
      }
    };

    return (
      <div className="approval-dock">
        <div className="approval-head">
          <div className="approval-head-left">
            <span className="tag tag-accent">
              <HelpCircle size={11} /> QUESTION
            </span>
            <span className="approval-tool">Agent 詢問需要你的決定</span>
          </div>
          {questions.length > 1 && <span className="tag tag-accent">+{questions.length - 1}</span>}
        </div>
        <div className="question-stack">
          {activeQuestion.questions.map((q, qIdx) => {
            const selected = questionSelections[qIdx] ?? [];
            const toggleOpt = (label: string) => {
              setQuestionSelections((prev) => {
                const cur = prev[qIdx] ?? [];
                if (q.multiSelect) {
                  return {
                    ...prev,
                    [qIdx]: cur.includes(label) ? cur.filter((x) => x !== label) : [...cur, label],
                  };
                }
                return { ...prev, [qIdx]: [label] };
              });
            };
            return (
              <div key={qIdx} className="question-card">
                <div className="question-title">
                  [{q.header}] {q.question}
                </div>
                {q.options.length > 0 && (
                  <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 }}>
                    {q.options.map((opt) => {
                      const active = selected.includes(opt.label);
                      return (
                        <button
                          key={opt.label}
                          type="button"
                          className={`btn-term${active ? " primary" : ""}`}
                          onClick={() => toggleOpt(opt.label)}
                          title={opt.description}
                        >
                          {opt.label}
                        </button>
                      );
                    })}
                  </div>
                )}
                <input
                  className="input"
                  style={{ width: "100%" }}
                  value={questionTexts[qIdx] ?? ""}
                  onChange={(e) =>
                    setQuestionTexts((prev) => ({ ...prev, [qIdx]: e.target.value }))
                  }
                  onKeyDown={(e) => {
                    if (isImeComposing(e) || busy) return;
                    if (e.key === "Enter" && !e.shiftKey) {
                      e.preventDefault();
                      void submitAnswers();
                    }
                  }}
                  placeholder="可自行補充或輸入文字回答…"
                />
              </div>
            );
          })}
        </div>
        <div className="approval-actions">
          <button
            type="button"
            className="btn-term primary"
            disabled={busy}
            onClick={() => void submitAnswers()}
          >
            送出回答
          </button>
        </div>
      </div>
    );
  }

  return null;
});

type TranscriptBlock =
  | { kind: "user"; msg: WebMessage }
  | { kind: "assistant_turn"; slotId: string; messages: WebMessage[] };

function groupMessages(messages: WebMessage[]): TranscriptBlock[] {
  const blocks: TranscriptBlock[] = [];
  for (const msg of messages) {
    if (msg.role === "user") {
      blocks.push({ kind: "user", msg });
    } else {
      const last = blocks[blocks.length - 1];
      if (last && last.kind === "assistant_turn") {
        last.messages.push(msg);
      } else {
        blocks.push({ kind: "assistant_turn", slotId: msg.slotId, messages: [msg] });
      }
    }
  }
  return blocks;
}

const TranscriptHistory: React.FC<{
  messages: WebMessage[];
  modelNode: string;
  onOpenLightbox: (att: WebAttachment) => void;
}> = React.memo(({ messages, modelNode, onOpenLightbox }) => {
  const blocks = useMemo(() => groupMessages(messages), [messages]);
  return (
    <>
      {blocks.map((block) => {
        if (block.kind === "user") {
          const msg = block.msg;
          const hasSkills = Boolean(msg.skills && msg.skills.length > 0);
          return (
            <div key={msg.slotId} className="user-band">
              <div className="user-band-main">
                {msg.content && (
                  <div className="user-band-text">
                    <span className="user-prompt">❯</span>
                    <span style={{ whiteSpace: "pre-wrap" }}>{msg.content}</span>
                  </div>
                )}
                {hasSkills && (
                  <div className="msg-skill-chips">
                    {!msg.content && <span className="user-prompt">❯</span>}
                    {msg.skills!.map((s, idx) => {
                      const label = s.name.startsWith("/") ? s.name : `/${s.name}`;
                      return (
                        <span
                          key={`${s.command || label}-${idx}`}
                          className="skill-chip"
                          title={s.source ? `已載入 Skill（來源：${s.source}）` : "已載入 Skill"}
                        >
                          <Wand2 size={11} />
                          <span>{label}</span>
                        </span>
                      );
                    })}
                  </div>
                )}
                {!msg.content && !hasSkills && msg.attachments && msg.attachments.length > 0 && (
                  <div className="user-band-text">
                    <span className="user-prompt">❯</span>
                    <span style={{ color: "var(--text-muted)", fontSize: 12 }}>
                      已附加 {msg.attachments.length} 個項目
                    </span>
                  </div>
                )}
                {msg.attachments && msg.attachments.length > 0 && (
                  <MessageAttachments
                    attachments={msg.attachments}
                    onOpenLightbox={onOpenLightbox}
                  />
                )}
              </div>
              {msg.pending && <span className="user-band-meta">sending…</span>}
            </div>
          );
        }

        const spineEntries = buildTurnSpineItems(block.messages);
        const proseMessages = block.messages.filter(
          (m) => m.role !== "tool" && Boolean(m.content)
        );

        return (
          <article key={block.slotId} className="assistant-turn">
            <div className="turn-head">
              <span>
                <strong style={{ color: "var(--accent-text)" }}>Penna</strong>
                {modelNode && (
                  <span style={{ color: "var(--text-muted)" }}> · {modelNode}</span>
                )}
              </span>
            </div>

            {spineEntries.length > 0 && (
              <div className="spine">
                {spineEntries.map((item) => {
                  if (item.kind === "thinking") {
                    return (
                      <ThinkingStep
                        key={item.key}
                        text={item.text}
                        durationS={item.durationS}
                      />
                    );
                  }
                  if (item.kind === "paired_tool") {
                    return (
                      <PairedToolStep
                        key={item.key}
                        tc={item.tc}
                        result={item.result}
                      />
                    );
                  }
                  return <ToolMessageCard key={item.key} msg={item.msg} />;
                })}
              </div>
            )}

            {proseMessages.map((m) => (
              <div key={m.slotId} className="turn-prose">
                <MarkdownContent text={m.content} />
              </div>
            ))}
          </article>
        );
      })}
    </>
  );
});

const SlashResultCard: React.FC<{
  data: SlashResultCardData;
  onDismiss: () => void;
}> = React.memo(({ data, onDismiss }) => {
  return (
    <section className="slash-result-card" aria-label={`${data.command} 執行結果`}>
      <div className="slash-result-head">
        <div className="slash-result-head-left">
          <span className="tag tag-accent">{data.command}</span>
          <span className="slash-result-title">{data.title}</span>
        </div>
        <button
          type="button"
          className="btn-icon"
          onClick={onDismiss}
          title="關閉結果卡片"
          aria-label="關閉結果卡片"
        >
          <X size={14} />
        </button>
      </div>
      {(data.fallbackReason || data.notice) && (
        <div className="slash-result-notice">
          {data.fallbackReason && <span>{data.fallbackReason}</span>}
          {data.notice && <span>{data.notice}</span>}
        </div>
      )}
      <div className="slash-result-body">
        {data.loading ? (
          <div className="slash-result-loading">
            <Loader2 size={14} className="spin" color="var(--accent)" />
            <span>執行中…</span>
          </div>
        ) : (
          <MarkdownContent text={data.markdown} />
        )}
      </div>
    </section>
  );
});

interface ChatComposerHandle {
  setDraftAndFocus: (text: string) => void;
  openModeMenu: () => void;
  openModelMenu: () => void;
}

interface ChatComposerProps {
  project: ProjectEntry | undefined;
  sessionId: string;
  running: boolean;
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

type FlatSlashItem =
  | { kind: "skill"; item: SlashSkillItem }
  | { kind: "command"; item: SlashCommandItem };

const ChatComposer = React.memo(
  React.forwardRef<ChatComposerHandle, ChatComposerProps>(
    (
      {
        project,
        sessionId,
        running,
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

      const [workspaceFilesCache, setWorkspaceFilesCache] = useState<Record<string, string[]>>({});
      const [loadingWorkspaceFiles, setLoadingWorkspaceFiles] = useState(false);
      const [mentionMatch, setMentionMatch] = useState<MentionMatch | null>(null);
      const [mentionIdx, setMentionIdx] = useState(0);
      const mentionOptionRefs = useRef<(HTMLButtonElement | null)[]>([]);

      const [slashCatalogCache, setSlashCatalogCache] = useState<Record<string, SlashCatalogPayload>>({});
      const slashCatalogCacheRef = useRef(slashCatalogCache);
      slashCatalogCacheRef.current = slashCatalogCache;
      const slashVersionByProjectRef = useRef<Record<string, number>>({});
      const slashLastFetchedAtRef = useRef<Record<string, number>>({});
      const prevSlashOpenRef = useRef(false);
      const prevRunningRef = useRef(running);
      const slashReqSeqRef = useRef(0);
      const [loadingSlashCatalog, setLoadingSlashCatalog] = useState(false);
      const [slashFetchError, setSlashFetchError] = useState("");
      const [slashMatch, setSlashMatch] = useState<SlashMatch | null>(null);
      const [slashIdx, setSlashIdx] = useState(0);
      const slashOptionRefs = useRef<(HTMLButtonElement | null)[]>([]);

      const [stopArmed, setStopArmed] = useState(false);
      const stopArmTimerRef = useRef<number | null>(null);
      const mentionListboxId = "chat-mention-listbox";
      const slashListboxId = "chat-slash-listbox";

      const flushDraftPersist = useCallback(() => {
        if (draftPersistTimerRef.current !== null) {
          window.clearTimeout(draftPersistTimerRef.current);
          draftPersistTimerRef.current = null;
        }
        const pending = pendingPersistRef.current;
        if (pending) {
          pendingPersistRef.current = null;
          draftStore.set(pending.sessionId, pending.value);
        }
      }, []);

      const scheduleDraftPersist = useCallback((sid: string, value: string) => {
        if (!sid) return;
        pendingPersistRef.current = { sessionId: sid, value };
        if (draftPersistTimerRef.current !== null) {
          window.clearTimeout(draftPersistTimerRef.current);
        }
        draftPersistTimerRef.current = window.setTimeout(() => {
          draftPersistTimerRef.current = null;
          const pending = pendingPersistRef.current;
          if (pending) {
            pendingPersistRef.current = null;
            draftStore.set(pending.sessionId, pending.value);
          }
        }, 250);
      }, []);

      useEffect(() => {
        return () => flushDraftPersist();
      }, [flushDraftPersist]);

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
        if (draftPersistTimerRef.current !== null) {
          window.clearTimeout(draftPersistTimerRef.current);
          draftPersistTimerRef.current = null;
        }
        pendingPersistRef.current = null;
        const next = draftOverride.prepend
          ? localDraftRef.current
            ? `${draftOverride.text}\n${localDraftRef.current}`
            : draftOverride.text
          : draftOverride.text;
        setLocalDraft(next);
        draftStore.set(sessionId, next);
      }, [draftOverride, sessionId]);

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

      const loadSlashCatalog = useCallback(
        async (projectId: string, force = false, minIntervalMs = 0) => {
          if (!projectId) return;
          const cached = slashCatalogCacheRef.current[projectId];
          const cachedVer = slashVersionByProjectRef.current[projectId];
          const lastAt = slashLastFetchedAtRef.current[projectId] ?? 0;
          const now = Date.now();
          if (!force && cached && cachedVer === slashCatalogVersion) return;
          if (force && minIntervalMs > 0 && cached && now - lastAt < minIntervalMs) return;
          const reqId = slashReqSeqRef.current + 1;
          slashReqSeqRef.current = reqId;
          slashLastFetchedAtRef.current[projectId] = now;
          if (!cached || minIntervalMs === 0) {
            setLoadingSlashCatalog(true);
          }
          try {
            const payload = await api.getSlashCatalog(projectId, sessionId || undefined);
            if (reqId !== slashReqSeqRef.current) return;
            slashVersionByProjectRef.current[projectId] = slashCatalogVersion;
            slashLastFetchedAtRef.current[projectId] = Date.now();
            setSlashFetchError("");
            setSlashCatalogCache((prev) => ({ ...prev, [projectId]: payload }));
          } catch (err) {
            if (reqId === slashReqSeqRef.current) {
              setSlashFetchError(
                err instanceof Error ? err.message : "無法載入 Slash 指令與 Skills 清單"
              );
            }
          } finally {
            if (reqId === slashReqSeqRef.current) {
              setLoadingSlashCatalog(false);
            }
          }
        },
        [sessionId, slashCatalogVersion]
      );

      useEffect(() => {
        if (!liveSlashCatalog || !liveSlashCatalog.projectId) return;
        const pid = liveSlashCatalog.projectId;
        slashVersionByProjectRef.current[pid] = slashCatalogVersion;
        slashLastFetchedAtRef.current[pid] = Date.now();
        setSlashFetchError("");
        setSlashCatalogCache((prev) => ({ ...prev, [pid]: liveSlashCatalog }));
      }, [liveSlashCatalog, slashCatalogVersion]);

      useEffect(() => {
        if (!project?.id) return;
        void loadSlashCatalog(project.id, false);
      }, [project?.id, slashCatalogVersion, loadSlashCatalog]);

      // Automatic Skills hot-reload: always revalidate (stale-while-revalidate) whenever `/` opens,
      // when an agent turn completes (e.g. agent created/edited SKILL.md),
      // or when the browser tab regains focus after external edits.
      useEffect(() => {
        const isOpen = Boolean(slashMatch);
        const wasOpen = prevSlashOpenRef.current;
        prevSlashOpenRef.current = isOpen;
        if (isOpen && !wasOpen && project?.id) {
          void loadSlashCatalog(project.id, true, 0);
        }
      }, [slashMatch, project?.id, loadSlashCatalog]);

      useEffect(() => {
        const wasRunning = prevRunningRef.current;
        prevRunningRef.current = running;
        if (wasRunning && !running && project?.id) {
          void loadSlashCatalog(project.id, true, 0);
        }
      }, [running, project?.id, loadSlashCatalog]);

      useEffect(() => {
        if (!project?.id) return;
        const pid = project.id;
        const onFocus = () => {
          void loadSlashCatalog(pid, true, 800);
        };
        window.addEventListener("focus", onFocus);
        return () => window.removeEventListener("focus", onFocus);
      }, [project?.id, loadSlashCatalog]);

      const loadWorkspaceFiles = useCallback(
        async (projectId: string) => {
          if (!projectId || workspaceFilesCache[projectId] || loadingWorkspaceFiles) return;
          setLoadingWorkspaceFiles(true);
          try {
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
            setWorkspaceFilesCache((prev) => ({ ...prev, [projectId]: collected }));
          } finally {
            setLoadingWorkspaceFiles(false);
          }
        },
        [loadingWorkspaceFiles, workspaceFilesCache]
      );

      const activeSlashCatalog = project?.id ? slashCatalogCache[project.id] : undefined;

      const { visibleSkills, visibleCommands, flatSlashItems } = useMemo(() => {
        if (!slashMatch) {
          return {
            visibleSkills: [] as SlashSkillItem[],
            visibleCommands: [] as SlashCommandItem[],
            flatSlashItems: [] as FlatSlashItem[],
          };
        }
        const q = slashMatch.query.toLowerCase();
        const rawSkills = activeSlashCatalog?.skills ?? [];
        const rawCommands = slashMatch.leading ? activeSlashCatalog?.commands ?? [] : [];

        const scoredSkills = rawSkills
          .map((item) => ({ item, score: scoreSlashSkill(item, q) }))
          .filter((x) => x.score >= 0)
          .sort((a, b) => a.score - b.score || a.item.skillName.localeCompare(b.item.skillName))
          .map((x) => x.item);

        const scoredCommands = rawCommands
          .map((item) => ({ item, score: scoreSlashCommand(item, q) }))
          .filter((x) => x.score >= 0)
          .sort((a, b) => a.score - b.score || a.item.name.localeCompare(b.item.name))
          .map((x) => x.item);

        const flat: FlatSlashItem[] = [
          ...scoredSkills.map((item) => ({ kind: "skill" as const, item })),
          ...scoredCommands.map((item) => ({ kind: "command" as const, item })),
        ];

        return {
          visibleSkills: scoredSkills,
          visibleCommands: scoredCommands,
          flatSlashItems: flat,
        };
      }, [slashMatch, activeSlashCatalog]);

      const safeSlashIdx =
        flatSlashItems.length > 0 ? Math.min(slashIdx, flatSlashItems.length - 1) : 0;

      const activeSlashOptionId =
        slashMatch && flatSlashItems.length > 0 ? `chat-slash-opt-${safeSlashIdx}` : undefined;

      useEffect(() => {
        if (flatSlashItems.length === 0) {
          if (slashIdx !== 0) setSlashIdx(0);
        } else if (slashIdx >= flatSlashItems.length) {
          setSlashIdx(flatSlashItems.length - 1);
        }
      }, [flatSlashItems.length, slashIdx]);

      useEffect(() => {
        if (!slashMatch || flatSlashItems.length === 0) return;
        const el = slashOptionRefs.current[safeSlashIdx];
        el?.scrollIntoView({ block: "nearest" });
      }, [slashMatch, safeSlashIdx, flatSlashItems.length]);

      const filteredMentions = useMemo(() => {
        if (!mentionMatch || !project?.id) return [];
        const list = workspaceFilesCache[project.id] ?? [];
        const q = mentionMatch.query.toLowerCase();
        if (!q) return list.slice(0, 10);
        return list.filter((p) => p.toLowerCase().includes(q)).slice(0, 10);
      }, [mentionMatch, project?.id, workspaceFilesCache]);

      const safeMentionIdx =
        filteredMentions.length > 0 ? Math.min(mentionIdx, filteredMentions.length - 1) : 0;

      const activeMentionOptionId =
        mentionMatch && filteredMentions.length > 0
          ? `chat-mention-opt-${safeMentionIdx}`
          : undefined;

      useEffect(() => {
        if (filteredMentions.length === 0) {
          if (mentionIdx !== 0) setMentionIdx(0);
        } else if (mentionIdx >= filteredMentions.length) {
          setMentionIdx(filteredMentions.length - 1);
        }
      }, [filteredMentions.length, mentionIdx]);

      useEffect(() => {
        if (!mentionMatch || filteredMentions.length === 0) return;
        const el = mentionOptionRefs.current[safeMentionIdx];
        el?.scrollIntoView({ block: "nearest" });
      }, [mentionMatch, safeMentionIdx, filteredMentions.length]);

      useEffect(() => {
        if (!running || stopping || modalOpen || lightboxOpen) {
          if (stopArmTimerRef.current !== null) {
            window.clearTimeout(stopArmTimerRef.current);
            stopArmTimerRef.current = null;
          }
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
            if (stopArmTimerRef.current !== null) {
              window.clearTimeout(stopArmTimerRef.current);
              stopArmTimerRef.current = null;
            }
            setStopArmed(false);
            onStop();
          } else {
            setStopArmed(true);
            if (stopArmTimerRef.current !== null) {
              window.clearTimeout(stopArmTimerRef.current);
            }
            stopArmTimerRef.current = window.setTimeout(() => {
              stopArmTimerRef.current = null;
              setStopArmed(false);
            }, 1800);
          }
        };
        window.addEventListener("keydown", onKeyDown);
        return () => window.removeEventListener("keydown", onKeyDown);
      }, [running, stopping, modalOpen, lightboxOpen, mentionMatch, slashMatch, stopArmed, onStop]);

      useEffect(() => {
        return () => {
          if (stopArmTimerRef.current !== null) {
            window.clearTimeout(stopArmTimerRef.current);
            stopArmTimerRef.current = null;
          }
        };
      }, []);

      const anyUploading = pendingAttachments.some((a) => a.uploading);
      const canSend =
        !running && !anyUploading && (localDraft.trim().length > 0 || pendingAttachments.length > 0);
      const totalTokens = usage.promptTokens + usage.completionTokens;

      const clearDraftState = () => {
        if (draftPersistTimerRef.current !== null) {
          window.clearTimeout(draftPersistTimerRef.current);
          draftPersistTimerRef.current = null;
        }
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
        const token =
          entryItem.kind === "skill"
            ? entryItem.item.name.startsWith("/")
              ? entryItem.item.name
              : `/${entryItem.item.skillName}`
            : entryItem.item.name;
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
          if (project?.id && !slashCatalogCacheRef.current[project.id]) {
            void loadSlashCatalog(project.id, false);
          }
          return;
        }
        setSlashMatch(null);
        const mMatch = findMentionAtCaret(val, caret);
        setMentionMatch(mMatch);
        setMentionIdx(0);
        if (mMatch && project?.id) {
          void loadWorkspaceFiles(project.id);
        }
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
        if (project?.id) {
          void loadSlashCatalog(project.id, false);
        }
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
        const dt = e.clipboardData;
        if (!dt) return;
        const pastedFiles: File[] = [];
        for (let i = 0; i < dt.items.length; i += 1) {
          const item = dt.items[i];
          if (item.kind === "file") {
            const f = item.getAsFile();
            if (f) pastedFiles.push(f);
          }
        }
        if (pastedFiles.length === 0 && dt.files.length > 0) {
          for (let i = 0; i < dt.files.length; i += 1) {
            pastedFiles.push(dt.files[i]);
          }
        }
        if (pastedFiles.length > 0) {
          const hasPlainText = Boolean(dt.getData("text/plain"));
          if (!hasPlainText) {
            e.preventDefault();
          }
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
                <span className="composer-usage" title="累計 Prompt / Completion tokens">
                  ↑{usage.promptTokens.toLocaleString()} ↓
                  {usage.completionTokens.toLocaleString()}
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

              {pendingAttachments.length > 0 && (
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
              )}

              {slashMatch && (
                <div className="slash-popover">
                  <div className="slash-head">
                    <div className="slash-head-left">
                      <span>
                        {slashMatch.leading
                          ? "Slash 指令與 Skills"
                          : "載入 Skill（行內 /skill）"}
                      </span>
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
                        disabled={loadingSlashCatalog || !project?.id}
                        onMouseDown={(e) => {
                          e.preventDefault();
                          if (project?.id) void loadSlashCatalog(project.id, true);
                        }}
                        title="重新掃描 Slash 指令與 Skills"
                        aria-label="重新掃描 Slash 指令與 Skills"
                      >
                        <RefreshCw size={12} className={loadingSlashCatalog ? "spin" : undefined} />
                      </button>
                    </div>
                  </div>
                  {(slashFetchError || (activeSlashCatalog?.errors && activeSlashCatalog.errors.length > 0)) && (
                    <div className="slash-errors-banner" role="status">
                      {slashFetchError && (
                        <div className="slash-error-line is-error">{slashFetchError}</div>
                      )}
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
                            setSlashMatch(null);
                            onRunSlashCommand("/trust", "");
                          }}
                        >
                          開啟 /trust 管理信任
                        </button>
                      )}
                    </div>
                  )}
                  <div
                    id={slashListboxId}
                    role="listbox"
                    aria-label="Slash 指令與 Skills 清單"
                    className="slash-list"
                  >
                    {loadingSlashCatalog && !activeSlashCatalog ? (
                      <div className="mention-empty">載入指令與 Skills 清單中…</div>
                    ) : flatSlashItems.length === 0 ? (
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
                                    slashOptionRefs.current[idx] = el;
                                  }}
                                  type="button"
                                  role="option"
                                  aria-selected={active}
                                  className={`slash-item${active ? " active" : ""}`}
                                  onMouseEnter={() => setSlashIdx(idx)}
                                  onMouseDown={(e) => {
                                    e.preventDefault();
                                    selectSlashItem({ kind: "skill", item: skill });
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
                                    slashOptionRefs.current[idx] = el;
                                  }}
                                  type="button"
                                  role="option"
                                  aria-selected={active}
                                  className={`slash-item${active ? " active" : ""}`}
                                  onMouseEnter={() => setSlashIdx(idx)}
                                  onMouseDown={(e) => {
                                    e.preventDefault();
                                    selectSlashItem({ kind: "command", item: cmd });
                                  }}
                                >
                                  <span className="slash-item-icon">
                                    <Terminal size={13} />
                                  </span>
                                  <span className="slash-item-main">
                                    <span className="slash-item-top">
                                      <span className="slash-item-name">{cmd.name}</span>
                                      {cmd.args && (
                                        <span className="slash-item-args">{cmd.args}</span>
                                      )}
                                      {cmd.group && (
                                        <span className="slash-group-badge">{cmd.group}</span>
                                      )}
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
                  <div className="slash-footer-hint">
                    Tab 補全 · Enter 選擇 · Esc 關閉
                  </div>
                </div>
              )}

              {mentionMatch && (
                <div className="mention-popover">
                  <div className="mention-head">
                    <span>工作區檔案（@ 引用）</span>
                    {loadingWorkspaceFiles && <Loader2 size={11} className="spin" />}
                  </div>
                  <div
                    id={mentionListboxId}
                    role="listbox"
                    aria-label="工作區檔案提及清單"
                  >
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
                            mentionOptionRefs.current[idx] = el;
                          }}
                          type="button"
                          role="option"
                          aria-selected={idx === safeMentionIdx}
                          className={`mention-item${idx === safeMentionIdx ? " active" : ""}`}
                          onMouseDown={(e) => {
                            e.preventDefault();
                            selectMention(relPath);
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
                placeholder="輸入問題，或用 / 執行指令與載入 Skill、@ 引用檔案（Ctrl+K 指令面板）"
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
        onDecideApproval,
        onAnswerQuestion,
      },
      ref
    ) => {
  const scrollRef = useRef<HTMLDivElement | null>(null);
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
  const hasEntry = Boolean(entry);
  const hasStreamThinking = Boolean(entry?.streamThinking);
  const streamToolResultsCount = entry ? Object.keys(entry.streamToolResults).length : 0;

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
    setJumpVisible(false);
  }, [entry?.sessionId, setJumpVisible]);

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
    if (!entry || (entry.messages.length === 0 && !entry.running && !slashResult)) return;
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
    entry?.running,
    entry?.streamText,
    entry?.streamThinking,
    entry?.streamToolCalls.length,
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

  const isEmpty = entry.messages.length === 0 && !entry.running && !slashResult;
  const activeMode = PERMISSION_MODES.find((m) => m.value === entry.mode) ?? PERMISSION_MODES[0];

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
              messages={entry.messages}
              modelNode={entry.modelNode}
              onOpenLightbox={setLightboxItem}
            />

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
                    {entry.streamToolCalls.map((tc) => (
                      <LiveToolStep
                        key={tc.id}
                        tc={tc}
                        res={entry.streamToolResults[tc.id]}
                      />
                    ))}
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
              <SlashResultCard data={slashResult} onDismiss={onDismissSlashResult} />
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
          <ApprovalBar
            approvals={approvals}
            questions={questions}
            modalOpen={modalOpen}
            onDecideApproval={onDecideApproval}
            onAnswerQuestion={onAnswerQuestion}
          />

          <ChatComposer
            ref={composerRef}
            project={project}
            sessionId={entry.sessionId}
            running={entry.running}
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
