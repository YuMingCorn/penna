/** AGY-proportioned Chat View with vertically centered calm welcome stage, structured tool-call spine, docked Approval Bar, and floating two-tier composer. */

import React, { useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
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
  Shield,
  Sparkles,
  Square,
  Upload,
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
  ViewTab,
  WebAttachment,
  WebMessage,
  WebToolCall,
} from "../types";
import { PixelQuill } from "./PixelQuill";
import { MarkdownContent, VirtualizedBlock } from "./VirtualizedBlock";

export interface DraftOverride {
  sessionId: string;
  text: string;
  rev: number;
  prepend?: boolean;
}

interface ChatViewProps {
  project: ProjectEntry | undefined;
  entry: SessionLedgerEntry | undefined;
  draftOverride: DraftOverride | null;
  pendingAttachments: PendingAttachment[];
  attachmentError: string;
  approvals: PendingApproval[];
  questions: PendingQuestion[];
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

const MODES: { value: PermissionMode; label: string; shortLabel: string; color: string }[] = [
  { value: "default", label: "Default · 逐一詢問", shortLabel: "Default", color: "var(--text-secondary)" },
  { value: "acceptEdits", label: "Accept Edits · 編輯放行", shortLabel: "Accept Edits", color: "var(--mode-accept)" },
  { value: "auto", label: "Auto · 分類器", shortLabel: "Auto", color: "var(--mode-auto)" },
  { value: "plan", label: "Plan · 唯讀規劃", shortLabel: "Plan", color: "var(--mode-plan)" },
];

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

const ToolCallStep: React.FC<{ tc: WebToolCall }> = React.memo(({ tc }) => {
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
              <ChevronDown size={13} color="var(--text-muted)" />
            ) : (
              <ChevronRight size={13} color="var(--text-muted)" />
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
});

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
  onDecideApproval: ChatViewProps["onDecideApproval"];
  onAnswerQuestion: ChatViewProps["onAnswerQuestion"];
}> = React.memo(({ approvals, questions, onDecideApproval, onAnswerQuestion }) => {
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
            style={{ flex: 1, minWidth: 160 }}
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
                  style={{ width: "100%" }}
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
                    onOpenLightbox={onOpenLightbox}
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
                <strong style={{ color: "var(--accent-text)" }}>Penna</strong>
                {modelNode && (
                  <span style={{ color: "var(--text-muted)" }}> · {modelNode}</span>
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
    </>
  );
});

interface ChatComposerHandle {
  setDraftAndFocus: (text: string) => void;
}

interface ChatComposerProps {
  project: ProjectEntry | undefined;
  sessionId: string;
  running: boolean;
  mode: PermissionMode;
  modelNode: string;
  availableModels: string[];
  usage: SessionLedgerEntry["usage"];
  draftOverride: DraftOverride | null;
  pendingAttachments: PendingAttachment[];
  attachmentError: string;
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

const ChatComposer = React.memo(
  React.forwardRef<ChatComposerHandle, ChatComposerProps>(
    (
      {
        project,
        sessionId,
        running,
        mode,
        modelNode,
        availableModels,
        usage,
        draftOverride,
        pendingAttachments,
        attachmentError,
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
        !running && !anyUploading && (localDraft.trim().length > 0 || pendingAttachments.length > 0);
      const totalTokens = usage.promptTokens + usage.completionTokens;
      const activeMode = MODES.find((m) => m.value === mode) ?? MODES[0];

      const submitDraft = () => {
        if (!canSend) return;
        const text = localDraft;
        if (draftPersistTimerRef.current !== null) {
          window.clearTimeout(draftPersistTimerRef.current);
          draftPersistTimerRef.current = null;
        }
        pendingPersistRef.current = null;
        draftStore.clear(sessionId);
        setLocalDraft("");
        setMentionMatch(null);
        setMentionIdx(0);
        onSend(text);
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
        const caret = ta?.selectionStart ?? localDraft.length;
        const prefix = caret > 0 && !/\s/.test(localDraft[caret - 1]) ? " @" : "@";
        const next = `${localDraft.slice(0, caret)}${prefix}${localDraft.slice(caret)}`;
        setLocalDraft(next);
        scheduleDraftPersist(sessionId, next);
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
          submitDraft();
        }
      };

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

              <textarea
                ref={textareaRef}
                className="composer-input"
                value={localDraft}
                onChange={handleComposerChange}
                onBlur={flushDraftPersist}
                onPaste={handlePaste}
                onKeyDown={handleKeyDown}
                placeholder="輸入任何問題或指令…（支援拖放、貼上圖片、@ 引用檔案，Ctrl+K 指令面板）"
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

                  <label className="pill-select-wrap" title="切換模型節點">
                    <span className="pill-select-icon">
                      <Sparkles size={13} color="var(--accent)" />
                    </span>
                    <select
                      className="pill-select"
                      value={modelNode}
                      onChange={(e) => onChangeModel(e.target.value)}
                    >
                      {availableModels.length === 0 ? (
                        <option value="">尚未設定模型</option>
                      ) : (
                        availableModels.map((node) => (
                          <option key={node} value={node}>
                            {node}
                          </option>
                        ))
                      )}
                    </select>
                    <span className="pill-select-chevron">
                      <ChevronDown size={12} />
                    </span>
                  </label>
                </div>

                <div className="composer-toolbar-right">
                  <label
                    className="pill-select-wrap"
                    title={`切換權限模式（目前：${activeMode.label}）`}
                  >
                    <span className="pill-select-icon">
                      <Shield size={13} color={activeMode.color} />
                    </span>
                    <select
                      className="pill-select"
                      value={mode}
                      onChange={(e) => onChangeMode(e.target.value as PermissionMode)}
                    >
                      {MODES.map((m) => (
                        <option key={m.value} value={m.value}>
                          {m.shortLabel}
                        </option>
                      ))}
                    </select>
                    <span className="pill-select-chevron">
                      <ChevronDown size={12} />
                    </span>
                  </label>

                  {running ? (
                    <button
                      type="button"
                      className="composer-send-btn stop"
                      onClick={onStop}
                      title="停止執行"
                      aria-label="停止執行"
                    >
                      <Square size={12} fill="currentColor" />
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

export const ChatView: React.FC<ChatViewProps> = React.memo(({
  project,
  entry,
  draftOverride,
  pendingAttachments,
  attachmentError,
  approvals,
  questions,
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
}) => {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const composerRef = useRef<ChatComposerHandle | null>(null);
  const dragDepthRef = useRef(0);
  const stickToBottomRef = useRef(true);
  const lastScrollTopRef = useRef(0);
  const scrollRafRef = useRef<number | null>(null);
  const [dragActive, setDragActive] = useState(false);
  const [lightboxItem, setLightboxItem] = useState<WebAttachment | null>(null);
  const hasEntry = Boolean(entry);

  useEffect(() => {
    stickToBottomRef.current = true;
    lastScrollTopRef.current = 0;
  }, [entry?.sessionId]);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    lastScrollTopRef.current = el.scrollTop;
    const onScroll = () => {
      const curTop = el.scrollTop;
      const distFromBottom = el.scrollHeight - curTop - el.clientHeight;
      if (distFromBottom < 80) {
        stickToBottomRef.current = true;
      } else if (curTop < lastScrollTopRef.current - 2) {
        stickToBottomRef.current = false;
      }
      lastScrollTopRef.current = curTop;
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      el.removeEventListener("scroll", onScroll);
    };
  }, [hasEntry]);

  useEffect(() => {
    return () => {
      if (scrollRafRef.current !== null) {
        window.cancelAnimationFrame(scrollRafRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (!entry || (entry.messages.length === 0 && !entry.running)) return;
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
    approvals.length,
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

  const isEmpty = entry.messages.length === 0 && !entry.running;
  const activeMode = MODES.find((m) => m.value === entry.mode) ?? MODES[0];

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
                  <span style={{ color: "var(--text-muted)" }}>思考與執行中…</span>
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

      {/* Bottom Floating Two-Tier AGY-Style Composer Dock */}
      <div className="bottom-wrap">
        <div className="bottom-inner">
          <ApprovalBar
            approvals={approvals}
            questions={questions}
            onDecideApproval={onDecideApproval}
            onAnswerQuestion={onAnswerQuestion}
          />

          <ChatComposer
            ref={composerRef}
            project={project}
            sessionId={entry.sessionId}
            running={entry.running}
            mode={entry.mode}
            modelNode={entry.modelNode}
            availableModels={entry.availableModels}
            usage={entry.usage}
            draftOverride={draftOverride}
            pendingAttachments={pendingAttachments}
            attachmentError={attachmentError}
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
});
