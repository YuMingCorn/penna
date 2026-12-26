/** Quill Transcript chat view with authentic CLI welcome banner, box-drawing tool spine, 2px rachis progress line, docked Approval Bar, and compact TUI status bar. */

import React, { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FolderOpen,
  GitBranch,
  HelpCircle,
  Loader2,
  Settings2,
  ShieldAlert,
  ShieldCheck,
  Square,
} from "lucide-react";
import { api, type WsStatus } from "../api/client";
import type { SessionLedgerEntry } from "../state/ledger";
import type {
  PendingApproval,
  PendingQuestion,
  PermissionMode,
  ProjectEntry,
  ViewTab,
  WebMessage,
  WebToolCall,
} from "../types";
import { PennaWordmark, PixelQuill } from "./PixelQuill";
import { MarkdownContent, VirtualizedBlock } from "./VirtualizedBlock";

interface ChatViewProps {
  project: ProjectEntry | undefined;
  entry: SessionLedgerEntry | undefined;
  draft: string;
  approvals: PendingApproval[];
  questions: PendingQuestion[];
  wsStatus: WsStatus;
  onDraftChange: (value: string) => void;
  onSend: (text: string) => void;
  onStop: () => void;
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
  approvals,
  questions,
  wsStatus,
  onDraftChange,
  onSend,
  onStop,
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

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      if (draft.trim() && !entry?.running) {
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
    <div className="main-pane">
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
                  <div className="user-band-text">
                    <span className="user-prompt">❯</span>
                    <span style={{ whiteSpace: "pre-wrap" }}>{msg.content}</span>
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
            <div className="composer-line">
              <span className="composer-prompt">❯</span>
              <textarea
                ref={textareaRef}
                className="composer-input"
                value={draft}
                onChange={(e) => onDraftChange(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder="輸入指令給 Penna…（Enter 送出 · Shift+Enter 換行 · Ctrl+K 指令面板）"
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
                  onClick={() => draft.trim() && onSend(draft)}
                  disabled={!draft.trim()}
                  title="送出 (Enter)"
                >
                  送出 ↵
                </button>
              )}
            </div>

            <div className="composer-meta">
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
    </div>
  );
};
