/** Quill Transcript chat view with authentic CLI welcome banner, box-drawing tool spine, 2px rachis progress line, docked Approval Bar, and compact TUI status bar. */

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  AtSign,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FileText,
  FolderOpen,
  GitBranch,
  HelpCircle,
  Image as ImageIcon,
  Loader2,
  Paperclip,
  Settings2,
  ShieldAlert,
  ShieldCheck,
  Square,
  Upload,
  X,
} from "lucide-react";
import { api, type WsStatus } from "../api/client";
import { formatByteSize, isRasterImagePath } from "../api/imagePrep";
import type { PendingAttachment, SessionLedgerEntry } from "../state/ledger";
import type {
  PendingApproval,
  PendingQuestion,
  PermissionMode,
  ProjectEntry,
  ViewTab,
  WebAttachment,
  WebMessage,
  WebToolCall,
} from "../types";
import { PennaWordmark, PixelQuill } from "./PixelQuill";
import { MarkdownContent, VirtualizedBlock } from "./VirtualizedBlock";

interface ChatViewProps {
  project: ProjectEntry | undefined;
  entry: SessionLedgerEntry | undefined;
  draft: string;
  pendingAttachments: PendingAttachment[];
  attachmentError: string;
  approvals: PendingApproval[];
  questions: PendingQuestion[];
  wsStatus: WsStatus;
  onDraftChange: (value: string) => void;
  onSend: (text: string) => void;
  onStop: () => void;
  onAddFiles: (files: File[]) => void;
  onAddWorkspaceFile: (workspacePath: string) => void;
  onRemoveAttachment: (localId: string) => void;
  onClearAttachmentError: () => void;
  onChangeMode: (mode: PermissionMode) => void;
  onChangeModel: (nodeName: string) => void;
  onOpenFolder: () => void;
  onInspectTrust: (project: ProjectEntry) => void;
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

const AttachmentLightbox: React.FC<{
  item: WebAttachment;
  onClose: () => void;
}> = ({ item, onClose }) => {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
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
}> = ({ attachments, onOpenLightbox }) => {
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
};

const MODES: { value: PermissionMode; label: string }[] = [
  { value: "default", label: "DEFAULT · 逐一詢問" },
  { value: "acceptEdits", label: "ACCEPT EDITS · 編輯放行" },
  { value: "auto", label: "AUTO · 分類器" },
  { value: "plan", label: "PLAN · 唯讀" },
];

const STARTER_PROMPTS = [
  "快速導覽這個專案的架構與進入點",
  "檢查目前 Git 變更並幫我做 Code Review",
  "找出測試失敗的原因並提出最小修復方案",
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

function modeTagClass(mode: PermissionMode): string {
  if (mode === "plan") return "tag tag-mode-plan";
  if (mode === "auto") return "tag tag-mode-auto";
  if (mode === "acceptEdits") return "tag tag-mode-accept";
  return "tag";
}

function modeTagLabel(mode: PermissionMode): string {
  if (mode === "plan") return "PLAN · 唯讀";
  if (mode === "auto") return "AUTO · 分類器";
  if (mode === "acceptEdits") return "ACCEPT EDITS";
  return "DEFAULT";
}

const ToolCallStep: React.FC<{ tc: WebToolCall }> = ({ tc }) => {
  const [expanded, setExpanded] = useState(false);
  const safeArgs = tc.args ?? {};
  const { tool, detail } = summarizeToolIntent(tc.name, safeArgs);
  const hasArgs = Object.keys(safeArgs).length > 0;

  return (
    <div className="spine-item">
      <button
        type="button"
        className="spine-btn"
        onClick={() => hasArgs && setExpanded((v) => !v)}
        disabled={!hasArgs}
      >
        <span className="spine-main">
          {hasArgs ? (
            expanded ? (
              <ChevronDown size={12} color="var(--text-muted)" />
            ) : (
              <ChevronRight size={12} color="var(--text-muted)" />
            )
          ) : null}
          <strong className="spine-tool">{tool}</strong>
          {detail && (
            <span className="spine-arg" title={detail}>
              {detail}
            </span>
          )}
        </span>
        <span className="spine-meta">call</span>
      </button>
      {expanded && hasArgs && (
        <div className="spine-detail">
          <VirtualizedBlock
            text={JSON.stringify(safeArgs, null, 2)}
            language="json"
            maxHeight={180}
            title="args"
          />
        </div>
      )}
    </div>
  );
};

const ToolMessageCard: React.FC<{ msg: WebMessage }> = ({ msg }) => {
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
            <ChevronDown size={12} color="var(--text-muted)" />
          ) : (
            <ChevronRight size={12} color="var(--text-muted)" />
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
            <div style={{ padding: "6px 8px" }}>
              <button type="button" className="btn" onClick={loadFull} disabled={loadingFull}>
                {loadingFull ? "載入中..." : "載入完整工具輸出"}
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
};

const LiveToolStep: React.FC<{
  tc: WebToolCall;
  res: SessionLedgerEntry["streamToolResults"][string] | undefined;
}> = ({ tc, res }) => {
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
            <ChevronDown size={12} color="var(--text-muted)" />
          ) : (
            <ChevronRight size={12} color="var(--text-muted)" />
          )}
          {res ? (
            <CheckCircle2 size={12} color={res.isError ? "var(--rose)" : "var(--diff-add)"} />
          ) : (
            <Loader2 size={12} className="spin" color="var(--accent)" />
          )}
          <strong className="spine-tool">{tool}</strong>
          {detail && (
            <span className="spine-arg" title={detail}>
              {detail}
            </span>
          )}
          {tc.progress && !res && <span className="spine-progress">— {tc.progress}</span>}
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
};

const ApprovalBar: React.FC<{
  approvals: PendingApproval[];
  questions: PendingQuestion[];
  onDecideApproval: ChatViewProps["onDecideApproval"];
  onAnswerQuestion: ChatViewProps["onAnswerQuestion"];
}> = ({ approvals, questions, onDecideApproval, onAnswerQuestion }) => {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [questionSelections, setQuestionSelections] = useState<Record<number, string[]>>({});
  const [questionTexts, setQuestionTexts] = useState<Record<number, string>>({});

  const activeApproval = approvals[0];
  const activeQuestion = !activeApproval ? questions[0] : undefined;

  useEffect(() => {
    setNote("");
    setQuestionSelections({});
    setQuestionTexts({});
  }, [activeApproval?.requestId, activeQuestion?.requestId]);

  if (!activeApproval && !activeQuestion) return null;

  if (activeApproval) {
    const argsJson = JSON.stringify(activeApproval.args, null, 2);
    const decide = async (action: "allow_once" | "allow_always" | "deny") => {
      setBusy(true);
      try {
        await onDecideApproval(activeApproval.requestId, action, note);
      } finally {
        setBusy(false);
      }
    };
    return (
      <div className={`approval-dock${activeApproval.destructive ? " destructive" : ""}`}>
        <div className="approval-head">
          <div className="approval-head-left">
            {activeApproval.destructive ? (
              <span className="tag tag-danger">
                <AlertTriangle size={11} /> DESTRUCTIVE
              </span>
            ) : (
              <span className="tag tag-warn">! APPROVAL REQUIRED</span>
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
          </button>
          {activeApproval.allowAlwaysEligible && !activeApproval.destructive && (
            <button
              type="button"
              className="btn-term"
              disabled={busy}
              onClick={() => void decide("allow_always")}
            >
              永遠允許此規則
            </button>
          )}
          <button
            type="button"
            className="btn-term danger"
            disabled={busy}
            onClick={() => void decide("deny")}
          >
            拒絕
          </button>
          <input
            className="input"
            style={{ flex: 1, minWidth: 160, padding: "4px 8px", fontSize: 12 }}
            value={note}
            onChange={(e) => setNote(e.target.value)}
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
                  style={{ width: "100%", padding: "4px 8px", fontSize: 12 }}
                  value={questionTexts[qIdx] ?? ""}
                  onChange={(e) =>
                    setQuestionTexts((prev) => ({ ...prev, [qIdx]: e.target.value }))
                  }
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
            送出回答 ↵
          </button>
        </div>
      </div>
    );
  }

  return null;
};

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

export const ChatView: React.FC<ChatViewProps> = ({
  project,
  entry,
  draft,
  pendingAttachments,
  attachmentError,
  approvals,
  questions,
  wsStatus,
  onDraftChange,
  onSend,
  onStop,
  onAddFiles,
  onAddWorkspaceFile,
  onRemoveAttachment,
  onClearAttachmentError,
  onChangeMode,
  onChangeModel,
  onOpenFolder,
  onInspectTrust,
  onSelectTab,
  onDecideApproval,
  onAnswerQuestion,
}) => {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const dragDepthRef = useRef(0);
  const [dragActive, setDragActive] = useState(false);
  const [lightboxItem, setLightboxItem] = useState<WebAttachment | null>(null);

  const [workspaceFilesCache, setWorkspaceFilesCache] = useState<Record<string, string[]>>({});
  const [loadingWorkspaceFiles, setLoadingWorkspaceFiles] = useState(false);
  const [mentionMatch, setMentionMatch] = useState<MentionMatch | null>(null);
  const [mentionIdx, setMentionIdx] = useState(0);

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

  const filteredMentions = useMemo(() => {
    if (!mentionMatch || !project?.id) return [];
    const list = workspaceFilesCache[project.id] ?? [];
    const q = mentionMatch.query.toLowerCase();
    if (!q) return list.slice(0, 10);
    return list.filter((p) => p.toLowerCase().includes(q)).slice(0, 10);
  }, [mentionMatch, project?.id, workspaceFilesCache]);

  const anyUploading = pendingAttachments.some((a) => a.uploading);
  const canSend =
    !entry?.running && !anyUploading && (draft.trim().length > 0 || pendingAttachments.length > 0);

  useEffect(() => {
    const el = scrollRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [entry?.messages.length, entry?.streamText, entry?.streamToolCalls.length, approvals.length]);

  useEffect(() => {
    const ta = textareaRef.current;
    if (ta) {
      ta.style.height = "auto";
      ta.style.height = `${Math.min(160, Math.max(24, ta.scrollHeight))}px`;
    }
  }, [draft]);

  useEffect(() => {
    setMentionMatch(null);
    setMentionIdx(0);
  }, [entry?.sessionId]);

  const selectMention = (relPath: string) => {
    if (mentionMatch) {
      const nextDraft = `${draft.slice(0, mentionMatch.start)}${draft.slice(mentionMatch.end)}`.replace(
        /\s{2,}/g,
        " "
      );
      onDraftChange(nextDraft);
    }
    setMentionMatch(null);
    setMentionIdx(0);
    onAddWorkspaceFile(relPath);
    textareaRef.current?.focus();
  };

  const handleComposerChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    const val = e.target.value;
    const caret = e.target.selectionStart ?? val.length;
    onDraftChange(val);
    const match = findMentionAtCaret(val, caret);
    setMentionMatch(match);
    setMentionIdx(0);
    if (match && project?.id) {
      void loadWorkspaceFiles(project.id);
    }
  };

  const handleOpenMentionPicker = () => {
    if (!project?.id) return;
    const ta = textareaRef.current;
    const caret = ta?.selectionStart ?? draft.length;
    const prefix = caret > 0 && !/\s/.test(draft[caret - 1]) ? " @" : "@";
    const next = `${draft.slice(0, caret)}${prefix}${draft.slice(caret)}`;
    onDraftChange(next);
    const nextCaret = caret + prefix.length;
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

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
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
        selectMention(filteredMentions[mentionIdx] ?? filteredMentions[0]);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        setMentionMatch(null);
        return;
      }
    }
    if (e.key === "Escape" && mentionMatch) {
      setMentionMatch(null);
      return;
    }
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      if (canSend) {
        onSend(draft);
      }
    }
  };

  const projectName = project?.name ?? "penna";
  const trust = project?.trust;
  const totalTokens = entry
    ? entry.usage.promptTokens + entry.usage.completionTokens
    : 0;
  const wsLabel =
    wsStatus === "connected"
      ? "ws:ok"
      : wsStatus === "reconnecting"
        ? "ws:retry"
        : "ws:connecting";

  if (!entry) {
    return (
      <div className="main-pane">
        <div className="chat-scroll">
          <div className="chat-col">
            <section className="welcome-header">
              <PixelQuill size={54} />
              <div className="welcome-body">
                <div className="welcome-title">
                  <span style={{ color: "var(--hi-fg)" }}>✻</span> Welcome to <PennaWordmark />
                </div>
                <p className="welcome-sub">
                  開啟本機專案資料夾，或在左側選擇現有對話開始協作。
                </p>
                <div className="welcome-cmds">
                  <button type="button" className="btn-term primary" onClick={onOpenFolder}>
                    <FolderOpen size={13} /> 開啟專案資料夾…
                  </button>
                </div>
              </div>
            </section>
          </div>
        </div>
      </div>
    );
  }

  const blocks = groupMessages(entry.messages);
  const trustText = trust
    ? trust.restricted
      ? "restricted（受限模式）"
      : trust.status === "trusted"
        ? "trusted（已永久信任）"
        : trust.status === "session"
          ? "session（本次信任）"
          : "open（正常）"
    : "—";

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

      {/* Ultra-slim transcript topbar */}
      <div className="topbar">
        <div className="topbar-left">
          <span className="topbar-title">{projectName}</span>
          <span className="topbar-sep">/</span>
          <span className="topbar-sid">{entry.sessionId.slice(0, 12)}</span>
          {entry.running && (
            <span className="tag tag-accent">
              <Loader2 size={11} className="spin" /> running
            </span>
          )}
        </div>

        <div className="topbar-right">
          {project && trust && (
            <button
              type="button"
              className={`tag ${trust.restricted ? "tag-warn" : "tag-ok"}`}
              style={{ cursor: "pointer" }}
              onClick={() => onInspectTrust(project)}
              title="點擊檢視或修改 Workspace Trust 設定"
            >
              {trust.restricted ? <ShieldAlert size={11} /> : <ShieldCheck size={11} />}
              {trust.restricted ? "restricted" : trust.status === "trusted" ? "trusted" : "open"}
            </button>
          )}
          <button
            type="button"
            className="btn-term"
            onClick={() => onSelectTab("files")}
            title="檢視專案檔案與 Git Diff (Alt+2)"
          >
            <GitBranch size={12} /> files / diff
          </button>
        </div>
      </div>

      {/* Centered 780px Quill Transcript Stream */}
      <div className="chat-scroll" ref={scrollRef}>
        <div className="chat-col">
          {entry.messages.length === 0 && !entry.running && (
            <section className="welcome-wrap">
              <div className="welcome-header">
                <PixelQuill size={54} />
                <div className="welcome-body">
                  <div className="welcome-title">
                    <span style={{ color: "var(--hi-fg)" }}>✻</span> Welcome to <PennaWordmark />{" "}
                    <span className="welcome-ver">local web</span>
                  </div>
                  <dl className="kv-table">
                    <dt>工作目錄</dt>
                    <dd style={{ color: "var(--accent-text)" }}>{project?.path ?? "—"}</dd>
                    <dt>模型</dt>
                    <dd style={{ color: "var(--text-primary)", fontWeight: 600 }}>
                      {entry.modelNode || "尚未設定模型"}
                    </dd>
                    <dt>權限模式</dt>
                    <dd>
                      <span className={modeTagClass(entry.mode)}>{modeTagLabel(entry.mode)}</span>
                    </dd>
                    <dt>信任狀態</dt>
                    <dd style={{ color: trust?.restricted ? "var(--amber)" : "var(--diff-add)" }}>
                      {trustText}
                    </dd>
                  </dl>
                </div>
              </div>

              <div className="welcome-section">
                <div className="sidebar-sec-label" style={{ marginTop: 0 }}>
                  QUICK ACTIONS
                </div>
                <div className="welcome-cmds">
                  <button type="button" className="btn-term" onClick={onOpenFolder}>
                    <FolderOpen size={12} /> 開啟資料夾
                  </button>
                  <button type="button" className="btn-term" onClick={() => onSelectTab("files")}>
                    <GitBranch size={12} /> 檔案與 Git Diff
                  </button>
                  <button type="button" className="btn-term" onClick={() => onSelectTab("models")}>
                    <Settings2 size={12} /> 模型節點與設定
                  </button>
                </div>
              </div>

              <div className="welcome-section">
                <div className="sidebar-sec-label">STARTER PROMPTS</div>
                <div className="starter-list">
                  {STARTER_PROMPTS.map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      className="starter-row"
                      onClick={() => {
                        onDraftChange(prompt);
                        textareaRef.current?.focus();
                      }}
                    >
                      <span className="starter-glyph">❯</span>
                      <span>{prompt}</span>
                    </button>
                  ))}
                </div>
              </div>
            </section>
          )}

          {blocks.map((block) => {
            if (block.kind === "user") {
              const msg = block.msg;
              return (
                <div key={msg.slotId} className="user-band">
                  <div className="user-band-main">
                    {msg.content && (
                      <div className="user-band-text">
                        <span className="user-prompt">❯</span>
                        <span style={{ whiteSpace: "pre-wrap" }}>{msg.content}</span>
                      </div>
                    )}
                    {!msg.content && msg.attachments && msg.attachments.length > 0 && (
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
                        onOpenLightbox={setLightboxItem}
                      />
                    )}
                  </div>
                  {msg.pending && <span className="user-band-meta">sending…</span>}
                </div>
              );
            }

            const hasSpineItems = block.messages.some(
              (m) =>
                m.role === "tool" ||
                Boolean(m.thinking) ||
                (m.toolCalls && m.toolCalls.length > 0)
            );
            const proseMessages = block.messages.filter(
              (m) => m.role !== "tool" && Boolean(m.content)
            );

            return (
              <article key={block.slotId} className="assistant-turn">
                <div className="turn-head">
                  <span>
                    <strong style={{ color: "var(--thinking)" }}>✻ penna</strong>
                    {entry.modelNode && (
                      <span style={{ color: "var(--text-muted)" }}> · {entry.modelNode}</span>
                    )}
                  </span>
                </div>

                {hasSpineItems && (
                  <div className="spine">
                    {block.messages.map((m) => {
                      if (m.role === "tool") {
                        return <ToolMessageCard key={m.slotId} msg={m} />;
                      }
                      return (
                        <React.Fragment key={m.slotId}>
                          {m.thinking && (
                            <div className="spine-item">
                              <details className="thinking-line">
                                <summary>
                                  thought · {m.thinking.length.toLocaleString()} chars
                                </summary>
                                <div className="thinking-content">{m.thinking}</div>
                              </details>
                            </div>
                          )}
                          {m.toolCalls?.map((tc) => (
                            <ToolCallStep key={tc.id} tc={tc} />
                          ))}
                        </React.Fragment>
                      );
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

          {entry.running && (
            <article className="assistant-turn">
              <div className="turn-head">
                <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                  <Loader2 size={12} className="spin" color="var(--accent)" />
                  <strong style={{ color: "var(--thinking)" }}>penna</strong>
                  <span style={{ color: "var(--text-muted)" }}>streaming…</span>
                </span>
              </div>

              {(entry.streamThinking || entry.streamToolCalls.length > 0) && (
                <div className="spine">
                  {entry.streamThinking && (
                    <div className="spine-item">
                      <details className="thinking-line" open>
                        <summary>thought · live</summary>
                        <div className="thinking-content">{entry.streamThinking}</div>
                      </details>
                    </div>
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
                  <MarkdownContent text={entry.streamText} />
                </div>
              )}
            </article>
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

      {/* Bottom Anchored Area: 2px Rachis Line -> Docked Approval Bar -> Composer -> TUI Status Footer */}
      <div className="bottom-wrap">
        <div className={`rachis-line${entry.running ? " streaming" : ""}`} />
        <div className="bottom-inner">
          <ApprovalBar
            approvals={approvals}
            questions={questions}
            onDecideApproval={onDecideApproval}
            onAnswerQuestion={onAnswerQuestion}
          />

          <div className="composer-strip">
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

            {mentionMatch && (
              <div className="mention-popover">
                <div className="mention-head">
                  <span>工作區檔案（@ 引用）</span>
                  {loadingWorkspaceFiles && <Loader2 size={11} className="spin" />}
                </div>
                {filteredMentions.length === 0 ? (
                  <div className="mention-empty">
                    {loadingWorkspaceFiles ? "掃描工作區檔案中…" : "找不到符合的工作區檔案"}
                  </div>
                ) : (
                  filteredMentions.map((relPath, idx) => (
                    <button
                      key={relPath}
                      type="button"
                      className={`mention-item${idx === mentionIdx ? " active" : ""}`}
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
            )}

            <div className="composer-line">
              <span className="composer-prompt">❯</span>
              <textarea
                ref={textareaRef}
                className="composer-input"
                value={draft}
                onChange={handleComposerChange}
                onPaste={handlePaste}
                onKeyDown={handleKeyDown}
                placeholder="輸入指令…（支援拖放、貼上圖片、@ 引用檔案）"
                rows={1}
              />
              {entry.running ? (
                <button type="button" className="btn-term danger" onClick={onStop}>
                  <Square size={11} /> 停止
                </button>
              ) : (
                <button
                  type="button"
                  className="btn-term primary"
                  onClick={() => canSend && onSend(draft)}
                  disabled={!canSend}
                  title={anyUploading ? "附件上傳中…" : "送出 (Enter)"}
                >
                  {anyUploading ? "上傳中…" : "送出 ↵"}
                </button>
              )}
            </div>

            <div className="composer-meta">
              <button
                type="button"
                className="composer-tool-btn"
                onClick={() => fileInputRef.current?.click()}
                title="附加圖片或檔案"
              >
                <Paperclip size={12} /> 附件
              </button>

              <button
                type="button"
                className="composer-tool-btn"
                onClick={handleOpenMentionPicker}
                title="引用工作區檔案 (@)"
              >
                <AtSign size={12} /> 檔案
              </button>

              <select
                className="composer-select"
                value={entry.mode}
                onChange={(e) => onChangeMode(e.target.value as PermissionMode)}
                title="權限模式"
              >
                {MODES.map((m) => (
                  <option key={m.value} value={m.value}>
                    {m.label}
                  </option>
                ))}
              </select>

              <select
                className="composer-select"
                value={entry.modelNode}
                onChange={(e) => onChangeModel(e.target.value)}
                title="模型節點"
              >
                {entry.availableModels.length === 0 ? (
                  <option value="">尚未設定模型</option>
                ) : (
                  entry.availableModels.map((node) => (
                    <option key={node} value={node}>
                      {node}
                    </option>
                  ))
                )}
              </select>
            </div>
          </div>
        </div>

        <footer className="tui-statusbar">
          <span className="tui-statusbar-left">
            <span>model: {entry.modelNode || "unset"}</span>
            <span>·</span>
            <span>{entry.mode}</span>
            {totalTokens > 0 && (
              <>
                <span>·</span>
                <span title="累計 Prompt / Completion tokens">
                  ↑{entry.usage.promptTokens.toLocaleString()} ↓
                  {entry.usage.completionTokens.toLocaleString()}
                </span>
              </>
            )}
          </span>
          <span className="tui-statusbar-right">
            <span>Alt+1..7 · Ctrl+K · Ctrl+O</span>
            <span>·</span>
            <span className={`ws-state ${wsStatus}`}>
              <span className={`ws-dot ${wsStatus}`} />
              {wsLabel}
            </span>
          </span>
        </footer>
      </div>

      {lightboxItem && (
        <AttachmentLightbox item={lightboxItem} onClose={() => setLightboxItem(null)} />
      )}
    </div>
  );
};
