/** Chunked virtualized code/diff/log block and XSS-safe Markdown renderer. */

import React, { useEffect, useMemo, useRef, useState } from "react";
import { Check, Copy } from "lucide-react";

const MAX_INLINE_LINE_CHARS = 4000;
const LINE_HEIGHT_PX = 20;
const VIRTUALIZE_THRESHOLD = 40;
const OVERSCAN = 15;

interface VirtualizedBlockProps {
  text: string;
  language?: string;
  maxHeight?: number;
  isDiff?: boolean;
  title?: string;
}

export const VirtualizedBlock: React.FC<VirtualizedBlockProps> = React.memo(({
  text,
  language = "",
  maxHeight = 420,
  isDiff = false,
  title,
}) => {
  const lines = useMemo(() => text.split(/\r?\n/), [text]);
  const [scrollTop, setScrollTop] = useState(0);
  const [expandedLines, setExpandedLines] = useState<Set<number>>(() => new Set());
  const [copied, setCopied] = useState(false);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const scrollRafRef = useRef<number | null>(null);
  const pendingScrollTopRef = useRef(0);

  useEffect(() => {
    return () => {
      if (scrollRafRef.current !== null) {
        window.cancelAnimationFrame(scrollRafRef.current);
      }
    };
  }, []);

  const virtualized = lines.length > VIRTUALIZE_THRESHOLD;
  const visibleCount = Math.ceil(maxHeight / LINE_HEIGHT_PX);
  const startIdx = virtualized ? Math.max(0, Math.floor(scrollTop / LINE_HEIGHT_PX) - OVERSCAN) : 0;
  const endIdx = virtualized
    ? Math.min(lines.length, startIdx + visibleCount + OVERSCAN * 2)
    : lines.length;

  const totalHeight = lines.length * LINE_HEIGHT_PX;
  const topPad = startIdx * LINE_HEIGHT_PX;
  const bottomPad = Math.max(0, totalHeight - endIdx * LINE_HEIGHT_PX);

  const handleCopy = () => {
    void navigator.clipboard?.writeText(text).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1400);
    });
  };

  const renderLine = (raw: string, idx: number) => {
    const tooLong = raw.length > MAX_INLINE_LINE_CHARS && !expandedLines.has(idx);
    const shown = tooLong ? `${raw.slice(0, MAX_INLINE_LINE_CHARS)} …` : raw;
    let diffClass = "";
    if (isDiff) {
      if (raw.startsWith("+") && !raw.startsWith("+++")) diffClass = " diff-add";
      else if (raw.startsWith("-") && !raw.startsWith("---")) diffClass = " diff-del";
      else if (raw.startsWith("@@")) diffClass = " diff-hunk";
    }
    return (
      <div
        key={idx}
        className={`vblock-line${diffClass}`}
        style={virtualized ? { height: LINE_HEIGHT_PX } : undefined}
      >
        <span className="vblock-ln">{idx + 1}</span>
        <span>
          {shown}
          {tooLong && (
            <button
              type="button"
              className="btn"
              style={{ marginLeft: 8, padding: "1px 6px", fontSize: 11 }}
              onClick={() =>
                setExpandedLines((prev) => {
                  const next = new Set(prev);
                  next.add(idx);
                  return next;
                })
              }
            >
              展開全行 ({raw.length.toLocaleString()} 字)
            </button>
          )}
        </span>
      </div>
    );
  };

  return (
    <div className="code-block-wrap">
      <div className="code-block-head">
        <span>
          {title || language || (isDiff ? "diff" : "text")} · {lines.length.toLocaleString()} 行
        </span>
        <button type="button" className="btn-icon" onClick={handleCopy} title="複製內容">
          {copied ? <Check size={13} /> : <Copy size={13} />}
        </button>
      </div>
      <div
        ref={containerRef}
        className="vblock-scroll"
        style={{ maxHeight }}
        onScroll={(e) => {
          if (!virtualized) return;
          pendingScrollTopRef.current = e.currentTarget.scrollTop;
          if (scrollRafRef.current === null) {
            scrollRafRef.current = window.requestAnimationFrame(() => {
              scrollRafRef.current = null;
              setScrollTop(pendingScrollTopRef.current);
            });
          }
        }}
      >
        {virtualized && topPad > 0 && <div style={{ height: topPad }} />}
        {lines.slice(startIdx, endIdx).map((ln, offset) => renderLine(ln, startIdx + offset))}
        {virtualized && bottomPad > 0 && <div style={{ height: bottomPad }} />}
      </div>
    </div>
  );
});

/** Safe inline markdown formatter (inline code, bold, links) without innerHTML. */
function renderInline(text: string): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  const regex = /(`[^`]+`|\*\*[^*]+\*\*|\[[^\]]+\]\(https?:\/\/[^)]+\))/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let key = 0;
  while ((match = regex.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    const token = match[0];
    if (token.startsWith("`")) {
      nodes.push(<code key={key++}>{token.slice(1, -1)}</code>);
    } else if (token.startsWith("**")) {
      nodes.push(<strong key={key++}>{token.slice(2, -2)}</strong>);
    } else if (token.startsWith("[")) {
      const m = /^\[([^\]]+)\]\((https?:\/\/[^)]+)\)$/.exec(token);
      if (m) {
        nodes.push(
          <a
            key={key++}
            href={m[2]}
            target="_blank"
            rel="noopener noreferrer"
          >
            {m[1]}
          </a>
        );
      } else {
        nodes.push(token);
      }
    }
    lastIndex = regex.lastIndex;
  }
  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes;
}

export const MarkdownContent: React.FC<{ text: string }> = React.memo(({ text }) => {
  const renderedBlocks = useMemo(() => {
    const out: ({ kind: "code"; lang: string; content: string } | { kind: "text"; content: string })[] = [];
    const fenceRe = /```([^\n`]*)\n([\s\S]*?)```/g;
    let last = 0;
    let m: RegExpExecArray | null;
    while ((m = fenceRe.exec(text)) !== null) {
      if (m.index > last) {
        out.push({ kind: "text", content: text.slice(last, m.index) });
      }
      out.push({ kind: "code", lang: (m[1] || "").trim(), content: m[2].replace(/\n$/, "") });
      last = fenceRe.lastIndex;
    }
    if (last < text.length) {
      out.push({ kind: "text", content: text.slice(last) });
    }
    return out.map((block, idx) => {
      if (block.kind === "code") {
        const isDiff = block.lang === "diff" || block.lang === "patch";
        return (
          <VirtualizedBlock
            key={idx}
            text={block.content}
            language={block.lang || "code"}
            isDiff={isDiff}
            maxHeight={360}
          />
        );
      }
      const paragraphs = block.content.split(/\n{2,}/);
      return (
        <React.Fragment key={idx}>
          {paragraphs.map((para, pIdx) => {
            const trimmed = para.trim();
            if (!trimmed) return null;
            if (trimmed.startsWith("### ")) {
              return <h3 key={pIdx}>{renderInline(trimmed.slice(4))}</h3>;
            }
            if (trimmed.startsWith("## ")) {
              return <h2 key={pIdx}>{renderInline(trimmed.slice(3))}</h2>;
            }
            if (trimmed.startsWith("# ")) {
              return <h1 key={pIdx}>{renderInline(trimmed.slice(2))}</h1>;
            }
            const lines = trimmed.split("\n");
            if (lines.every((ln) => /^[-*]\s+/.test(ln.trim()))) {
              return (
                <ul key={pIdx}>
                  {lines.map((ln, lIdx) => (
                    <li key={lIdx}>{renderInline(ln.trim().replace(/^[-*]\s+/, ""))}</li>
                  ))}
                </ul>
              );
            }
            return (
              <p key={pIdx} style={{ whiteSpace: "pre-wrap" }}>
                {renderInline(trimmed)}
              </p>
            );
          })}
        </React.Fragment>
      );
    });
  }, [text]);

  return <div className="md-body">{renderedBlocks}</div>;
});
