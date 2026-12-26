/** Studio Chat view with Welcome Canvas, progressive-disclosure Tool Steps, Approval Bar, and Floating Composer. */

import React, { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowUp,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Cpu,
  FilePenLine,
  FileText,
  FolderOpen,
  GitBranch,
  Globe,
  HelpCircle,
  Loader2,
  Search,
  Settings2,
  ShieldAlert,
  ShieldCheck,
  Square,
  Terminal,
  Wrench,
} from "lucide-react";
import { api } from "../api/client";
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
import { MarkdownContent, VirtualizedBlock } from "./VirtualizedBlock";

interface ChatViewProps {
  project: ProjectEntry | undefined;
  entry: SessionLedgerEntry | undefined;
  draft: string;
  approvals: PendingApproval[];
  questions: PendingQuestion[];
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
  { value: "default", label: "Default · 逐一詢問" },
  { value: "acceptEdits", label: "Accept Edits · 編輯自動放行" },
  { value: "auto", label: "Auto · 分類器審查" },
  { value: "plan", label: "Plan · 唯讀規劃" },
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

function summarizeToolIntent(name: string, args: Record<string, unknown>): string {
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
    return cmdVal ? `Bash: ${cmdVal}` : name;
  }
  if (lower.includes("read") || lower.includes("view")) {
    return pathVal ? `Read ${pathVal}` : name;
  }
  if (lower.includes("edit") || lower.includes("write") || lower.includes("patch")) {
    return pathVal ? `${name} ${pathVal}` : name;
  }
  if (lower.includes("grep") || lower.includes("search") || lower.includes("glob")) {
    if (patternVal && pathVal) return `${name} "${patternVal}" in ${pathVal}`;
    if (patternVal) return `${name} "${patternVal}"`;
    return name;
  }
  if (lower.includes("web") || lower.includes("fetch")) {
    return urlVal ? `${name} ${urlVal}` : name;
  }
  if (pathVal) return `${name} ${pathVal}`;
  const firstKey = Object.keys(args)[0];
  if (firstKey) {
    const snippet = shortStr(String(args[firstKey] ?? ""), 54);
    if (snippet) return `${name} (${firstKey}: ${snippet})`;
  }
  return name;
}

function pickToolIcon(name: string, color?: string): React.ReactNode {
  const lower = name.toLowerCase();
  const c = color ?? "var(--accent)";
  if (lower.includes("bash") || lower.includes("shell") || lower.includes("exec")) {
    return <Terminal size={13} color={c} />;
  }
  if (lower.includes("read") || lower.includes("view")) {
    return <FileText size={13} color={c} />;
  }
  if (lower.includes("edit") || lower.includes("write") || lower.includes("patch")) {
    return <FilePenLine size={13} color={c} />;
  }
  if (lower.includes("grep") || lower.includes("search") || lower.includes("glob")) {
    return <Search size={13} color={c} />;
  }
  if (lower.includes("web") || lower.includes("fetch")) {
    return <Globe size={13} color={c} />;
  }
  return <Wrench size={13} color={c} />;
}

const ToolCallStep: React.FC<{ tc: WebToolCall }> = ({ tc }) => {
  const [expanded, setExpanded] = useState(false);
  const safeArgs = tc.args ?? {};
  const intent = summarizeToolIntent(tc.name, safeArgs);
  const hasArgs = Object.keys(safeArgs).length > 0;

  return (
    <div className="tool-step">
      <div className="tool-step-head" onClick={() => setExpanded((v) => !v)}>
        <div className="tool-step-left">
          {expanded ? (
            <ChevronDown size={13} color="var(--text-muted)" />
          ) : (
            <ChevronRight size={13} color="var(--text-muted)" />
          )}
          {pickToolIcon(tc.name)}
          <span className="tool-step-intent" title={intent}>
            {intent}
          </span>
        </div>
        <div className="tool-step-meta">
          <span>{tc.name}</span>
        </div>
      </div>
      {expanded && hasArgs && (
        <div className="tool-step-body">
          <VirtualizedBlock
            text={JSON.stringify(safeArgs, null, 2)}
            language="json"
            maxHeight={180}
            title="呼叫參數"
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

  return (
    <div className="tool-step">
      <div className="tool-step-head" onClick={() => setExpanded((v) => !v)}>
        <div className="tool-step-left">
          {expanded ? (
            <ChevronDown size={13} color="var(--text-muted)" />
          ) : (
            <ChevronRight size={13} color="var(--text-muted)" />
          )}
          {pickToolIcon(
            msg.toolName || "tool",
            msg.isError ? "var(--rose)" : "var(--emerald)"
          )}
          <span className="tool-step-intent">
            {msg.toolName || "Tool Result"}
            {msg.isError ? " · 執行失敗" : " · 完成"}
          </span>
          {msg.isError && <span className="badge badge-danger">錯誤</span>}
          {typeof msg.exitCode === "number" && msg.exitCode !== 0 && (
            <span className="badge badge-danger">exit {msg.exitCode}</span>
          )}
        </div>
        <div className="tool-step-meta">
          {typeof msg.durationS === "number" && <span>{msg.durationS.toFixed(2)}s</span>}
          <span>{lineCount} 行</span>
        </div>
      </div>
      {expanded && (
        <div className="tool-step-body">
          <VirtualizedBlock
            text={display || "(無輸出)"}
            language={msg.toolName || "output"}
            maxHeight={320}
          />
          {(msg.truncated || msg.outputPath) && !fullContent && msg.outputPath && (
            <div style={{ marginTop: 6 }}>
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
  const intent = summarizeToolIntent(tc.name, safeArgs);

  useEffect(() => {
    if (res?.isError) setExpanded(true);
  }, [res?.isError]);

  return (
    <div className="tool-step">
      <div className="tool-step-head" onClick={() => setExpanded((v) => !v)}>
        <div className="tool-step-left">
          {expanded ? (
            <ChevronDown size={13} color="var(--text-muted)" />
          ) : (
            <ChevronRight size={13} color="var(--text-muted)" />
          )}
          {res ? (
            <CheckCircle2
              size={13}
              color={res.isError ? "var(--rose)" : "var(--emerald)"}
            />
          ) : (
            <Loader2 size={13} className="spin" color="var(--accent)" />
          )}
          <span className="tool-step-intent" title={intent}>
            {intent}
          </span>
          {tc.progress && !res && (
            <span style={{ color: "var(--text-muted)", fontSize: 12 }}>— {tc.progress}</span>
          )}
        </div>
        <div className="tool-step-meta">
          {res?.durationS !== undefined ? (
            <span>{res.durationS.toFixed(2)}s</span>
          ) : (
            <span>執行中</span>
          )}
        </div>
      </div>
      {expanded && (
        <div className="tool-step-body">
          {Object.keys(safeArgs).length > 0 && (
            <VirtualizedBlock
              text={JSON.stringify(safeArgs, null, 2)}
              language="json"
              maxHeight={140}
              title="參數"
            />
          )}
          {res && (
            <VirtualizedBlock
              text={res.content || "(無輸出)"}
              language="output"
              maxHeight={220}
              title={res.isError ? "錯誤輸出" : "結果"}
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
      <div className={`approval-bar${activeApproval.destructive ? " destructive" : ""}`}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            {activeApproval.destructive ? (
              <AlertTriangle size={16} color="var(--rose)" />
            ) : (
              <ShieldAlert size={16} color="var(--amber)" />
            )}
            <strong>
              需要核准工具：<code>{activeApproval.tool}</code>
            </strong>
            {activeApproval.agentName && activeApproval.agentName !== "lead" && (
              <span className="badge badge-info">{activeApproval.agentName}</span>
            )}
            {activeApproval.destructive && (
              <span className="badge badge-danger">破壞性指令（不允許永遠放行）</span>
            )}
          </div>
          {approvals.length > 1 && (
            <span className="badge badge-warn">尚有 {approvals.length} 筆待核准</span>
          )}
        </div>
        {activeApproval.reason && (
          <div style={{ fontSize: 12.5, color: "var(--text-secondary)", marginTop: 4 }}>
            {activeApproval.reason}
          </div>
        )}
        <VirtualizedBlock text={argsJson} language="json" maxHeight={160} title="參數" />
        <div className="approval-actions">
          <button
            type="button"
            className="btn btn-ok"
            disabled={busy}
            onClick={() => void decide("allow_once")}
          >
            <CheckCircle2 size={14} /> 允許這次
          </button>
          {activeApproval.allowAlwaysEligible && !activeApproval.destructive && (
            <button
              type="button"
              className="btn btn-primary"
              disabled={busy}
              onClick={() => void decide("allow_always")}
            >
              永遠允許此規則
            </button>
          )}
          <button
            type="button"
            className="btn btn-danger"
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
            placeholder="選填拒絕理由或補充說明..."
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
      <div className="approval-bar">
        <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 8 }}>
          <HelpCircle size={16} color="var(--accent)" />
          <strong>Agent 詢問需要你的決定</strong>
        </div>
        <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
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
              <div key={qIdx} className="card" style={{ marginBottom: 0, padding: "10px 12px" }}>
                <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 6 }}>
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
                          className={`btn${active ? " btn-primary" : ""}`}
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
                  placeholder="可自行補充或輸入文字回答..."
                />
              </div>
            );
          })}
        </div>
        <div className="approval-actions">
          <button
            type="button"
            className="btn btn-primary"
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
};

export const ChatView: React.FC<ChatViewProps> = ({
  project,
  entry,
  draft,
  approvals,
  questions,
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
      ta.style.height = `${Math.min(200, Math.max(40, ta.scrollHeight))}px`;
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

  const projectName = project?.name ?? "Penna";
  const trust = project?.trust;

  if (!entry) {
    return (
      <div className="main-pane">
        <div className="chat-scroll">
          <div className="chat-welcome">
            <div>
              <h1 className="welcome-title">Penna Studio</h1>
              <p className="welcome-sub">
                開啟本機專案資料夾，或在左側選擇現有對話開始協作。
              </p>
            </div>
            <div className="welcome-actions">
              <button type="button" className="welcome-tile" onClick={onOpenFolder}>
                <span className="welcome-tile-title">
                  <FolderOpen size={15} color="var(--accent)" /> 開啟專案資料夾
                </span>
                <span className="welcome-tile-desc">支援原生資料夾選擇器與 Workspace Trust 檢查</span>
              </button>
            </div>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="main-pane">
      {/* Ultra-clean Studio Topbar */}
      <div className="topbar">
        <div className="topbar-left">
          <span className="topbar-title">{projectName}</span>
          <span className="topbar-sep">/</span>
          <span
            style={{
              fontFamily: "var(--font-mono)",
              fontSize: 12,
              color: "var(--text-muted)",
            }}
          >
            {entry.sessionId.slice(0, 12)}
          </span>
          {entry.running && (
            <span className="badge badge-info">
              <Loader2 size={12} className="spin" /> 執行中
            </span>
          )}
        </div>

        <div className="topbar-right">
          {project && trust && (
            <button
              type="button"
              className={`badge ${trust.restricted ? "badge-warn" : "badge-ok"}`}
              style={{ border: "none", cursor: "pointer" }}
              onClick={() => onInspectTrust(project)}
              title="點擊檢視或修改 Workspace Trust 設定"
            >
              {trust.restricted ? <ShieldAlert size={12} /> : <ShieldCheck size={12} />}
              {trust.restricted ? "受限模式" : trust.status === "trusted" ? "已信任工作區" : "信任正常"}
            </button>
          )}
          <button
            type="button"
            className="btn btn-ghost"
            style={{ padding: "4px 9px", fontSize: 12.5 }}
            onClick={() => onSelectTab("files")}
            title="檢視專案檔案與 Git Diff (Alt+2)"
          >
            <GitBranch size={13} /> 檔案 / Diff
          </button>
        </div>
      </div>

      {/* Chat Stream */}
      <div className="chat-scroll" ref={scrollRef}>
        {entry.messages.length === 0 && !entry.running && (
          <div className="chat-welcome">
            <div>
              <h1 className="welcome-title">{projectName}</h1>
              <p className="welcome-sub">
                本地工作區已就緒，與 Penna TUI 共用同一份 Session WAL、工具權限、Workspace Trust 與
                Git Checkpoints。
              </p>
            </div>

            <div className="welcome-actions">
              <button type="button" className="welcome-tile" onClick={onOpenFolder}>
                <span className="welcome-tile-title">
                  <FolderOpen size={15} color="var(--accent)" /> 開啟資料夾
                </span>
                <span className="welcome-tile-desc">切換或加入本機專案並驗證 Trust</span>
              </button>
              <button type="button" className="welcome-tile" onClick={() => onSelectTab("files")}>
                <span className="welcome-tile-title">
                  <GitBranch size={15} color="var(--emerald)" /> 檔案與 Git Diff
                </span>
                <span className="welcome-tile-desc">直接瀏覽程式碼、編輯與即時 HTML 預覽</span>
              </button>
              <button type="button" className="welcome-tile" onClick={() => onSelectTab("models")}>
                <span className="welcome-tile-title">
                  <Settings2 size={15} color="var(--amber)" /> 模型節點與設定
                </span>
                <span className="welcome-tile-desc">設定 Provider、角色路由與即時 Probe 探測</span>
              </button>
            </div>

            <div className="starter-prompts">
              {STARTER_PROMPTS.map((prompt) => (
                <button
                  key={prompt}
                  type="button"
                  className="starter-chip"
                  onClick={() => {
                    onDraftChange(prompt);
                    textareaRef.current?.focus();
                  }}
                >
                  {prompt}
                </button>
              ))}
            </div>
          </div>
        )}

        {entry.messages.map((msg) => (
          <div key={msg.slotId} className="msg-row">
            {msg.role === "tool" ? (
              <ToolMessageCard msg={msg} />
            ) : msg.role === "user" ? (
              <div className="msg-user-bubble">
                <div style={{ whiteSpace: "pre-wrap" }}>{msg.content}</div>
                {msg.pending && (
                  <div style={{ fontSize: 11.5, color: "var(--text-secondary)", marginTop: 4 }}>
                    送出中…
                  </div>
                )}
              </div>
            ) : (
              <div className="msg-assistant">
                <div className="msg-role-head">
                  <span>Penna</span>
                </div>
                {msg.thinking && (
                  <details className="thinking-box">
                    <summary>思考過程（{msg.thinking.length.toLocaleString()} 字）</summary>
                    <div style={{ whiteSpace: "pre-wrap", marginTop: 6 }}>{msg.thinking}</div>
                  </details>
                )}
                {msg.content && <MarkdownContent text={msg.content} />}
                {msg.toolCalls && msg.toolCalls.length > 0 && (
                  <div style={{ marginTop: 6 }}>
                    {msg.toolCalls.map((tc) => (
                      <ToolCallStep key={tc.id} tc={tc} />
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>
        ))}

        {entry.running && (
          <div className="msg-row">
            <div className="msg-assistant">
              <div className="msg-role-head">
                <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
                  <Loader2 size={13} className="spin" color="var(--accent)" />
                  Penna 正在回應…
                </span>
              </div>
              {entry.streamThinking && (
                <details className="thinking-box" open>
                  <summary>思考中…</summary>
                  <div style={{ whiteSpace: "pre-wrap", marginTop: 6 }}>{entry.streamThinking}</div>
                </details>
              )}
              {entry.streamText && <MarkdownContent text={entry.streamText} />}
              {entry.streamToolCalls.length > 0 && (
                <div style={{ marginTop: 6 }}>
                  {entry.streamToolCalls.map((tc) => (
                    <LiveToolStep
                      key={tc.id}
                      tc={tc}
                      res={entry.streamToolResults[tc.id]}
                    />
                  ))}
                </div>
              )}
            </div>
          </div>
        )}

        {entry.lastNotice && (
          <div className="msg-row">
            <div className="badge badge-info" style={{ alignSelf: "flex-start" }}>
              {entry.lastNotice}
            </div>
          </div>
        )}
        {entry.lastError && (
          <div className="msg-row">
            <div
              className="card"
              style={{
                borderColor: "rgba(251, 113, 133, 0.45)",
                color: "#fda4af",
                marginBottom: 0,
              }}
            >
              {entry.lastError}
            </div>
          </div>
        )}
      </div>

      <ApprovalBar
        approvals={approvals}
        questions={questions}
        onDecideApproval={onDecideApproval}
        onAnswerQuestion={onAnswerQuestion}
      />

      {/* Elevated Floating Studio Composer */}
      <div className="composer-dock">
        <div className="composer-card">
          <textarea
            ref={textareaRef}
            className="composer-input"
            value={draft}
            onChange={(e) => onDraftChange(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder="輸入指令給 Penna…（Enter 送出 · Shift+Enter 換行 · Ctrl+K 指令面板）"
            rows={1}
          />
          <div className="composer-footer">
            <div className="composer-controls">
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

              <div style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
                <Cpu size={13} color="var(--text-muted)" />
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

            <div>
              {entry.running ? (
                <button
                  type="button"
                  className="btn btn-danger"
                  onClick={onStop}
                  style={{ padding: "5px 12px" }}
                >
                  <Square size={13} /> 停止
                </button>
              ) : (
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={() => draft.trim() && onSend(draft)}
                  disabled={!draft.trim()}
                  style={{ padding: "5px 12px" }}
                  title="送出 (Enter)"
                >
                  <ArrowUp size={15} /> 送出
                </button>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};
