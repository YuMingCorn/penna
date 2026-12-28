/** Transcript message turns, collapsible thinking/tool spine cards, attachment thumbnails, lightbox, and slash result cards. */

import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FileText,
  Image as ImageIcon,
  Loader2,
  Wand2,
  X,
  XCircle,
} from "lucide-react";
import { api } from "../../api/client";
import { formatByteSize } from "../../api/imagePrep";
import type { SessionLedgerEntry } from "../../state/ledger";
import type {
  SlashResultCardData,
  WebAttachment,
  WebMessage,
  WebToolCall,
} from "../../types";
import { MarkdownContent, VirtualizedBlock } from "../VirtualizedBlock";
import {
  ExplorationToolGroup,
  groupTranscriptSteps,
  type SpineEntry,
} from "./ExplorationGroup";

export {
  classifyExplorationTool,
  ExplorationToolGroup,
  formatExplorationGroupLabel,
  groupConsecutiveExploration,
  groupLiveToolSteps,
  groupTranscriptSteps,
  type ExplorationGroupKind,
  type GroupedSequenceItem,
  type SpineEntry,
} from "./ExplorationGroup";

export const AttachmentLightbox: React.FC<{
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

export const MessageAttachments: React.FC<{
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

function shortStr(val: unknown, maxLen = 72): string {
  if (typeof val !== "string") return "";
  const oneLine = val.replace(/\s+/g, " ").trim();
  return oneLine.length > maxLen ? `${oneLine.slice(0, maxLen)}…` : oneLine;
}

function summarizeToolIntent(
  name: string,
  args: Record<string, unknown>
): {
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

export function buildTurnSpineItems(messages: WebMessage[]): SpineEntry[] {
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

export const ThinkingStep: React.FC<{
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

export const PairedToolStep: React.FC<{ tc: WebToolCall; result?: WebMessage }> = React.memo(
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
              result.isError ? (
                <XCircle size={13} color="var(--rose)" />
              ) : (
                <CheckCircle2 size={13} color="var(--emerald)" />
              )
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

export const ToolMessageCard: React.FC<{ msg: WebMessage }> = React.memo(({ msg }) => {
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

export const LiveToolStep: React.FC<{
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
            res.isError ? (
              <XCircle size={13} color="var(--rose)" />
            ) : (
              <CheckCircle2 size={13} color="var(--emerald)" />
            )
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

const STATUS_NOTICE_LABELS: Record<
  NonNullable<WebMessage["statusNotice"]>,
  string
> = {
  interrupted: "已中斷生成",
  error: "生成因錯誤而中止",
  crashed: "前次回應意外中斷",
};

export const TranscriptHistory: React.FC<{
  messages: WebMessage[];
  modelNode: string;
  pendingApprovalToolCallIds?: ReadonlySet<string>;
  onOpenLightbox: (att: WebAttachment) => void;
}> = React.memo(({ messages, modelNode, pendingApprovalToolCallIds, onOpenLightbox }) => {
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
        const groupedEntries = groupTranscriptSteps(spineEntries, pendingApprovalToolCallIds);
        const proseMessages = block.messages.filter(
          (m) => m.role !== "tool" && (Boolean(m.content) || Boolean(m.statusNotice))
        );

        const renderSpineEntry = (item: SpineEntry) => {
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
        };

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

            {groupedEntries.length > 0 && (
              <div className="spine">
                {groupedEntries.map((node) => {
                  if (node.kind === "single") {
                    return renderSpineEntry(node.item);
                  }
                  return (
                    <ExplorationToolGroup
                      key={node.key}
                      groupKind={node.groupKind}
                      count={node.items.length}
                      hasError={node.hasError}
                      hasPendingApproval={node.hasPendingApproval}
                      autoExpand={node.autoExpand}
                    >
                      {node.items.map(renderSpineEntry)}
                    </ExplorationToolGroup>
                  );
                })}
              </div>
            )}

            {proseMessages.map((m) => (
              <div key={m.slotId} className="turn-prose">
                {m.content && <MarkdownContent text={m.content} />}
                {m.statusNotice && (
                  <div className={`turn-status-notice ${m.statusNotice}`} role="status">
                    <span className="turn-status-dot" aria-hidden="true" />
                    <span>{STATUS_NOTICE_LABELS[m.statusNotice]}</span>
                  </div>
                )}
              </div>
            ))}
          </article>
        );
      })}
    </>
  );
});

export const SlashResultCard: React.FC<{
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
