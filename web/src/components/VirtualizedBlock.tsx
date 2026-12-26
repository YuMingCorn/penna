/** Chunked virtualized code/diff/log block and XSS-safe Markdown renderer. */

import React, { useEffect, useMemo, useRef, useState } from "react";
import { Check, Copy } from "lucide-react";
import {
  type MdBlock,
  type MdInline,
  parseInlineTokens,
  parseMarkdownBlocks,
} from "../markdown/parser";
import { tokenizeCodeLine } from "../markdown/highlight";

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

function renderHighlightedLine(line: string, language: string): React.ReactNode {
  if (!line || !language) return line;
  const spans = tokenizeCodeLine(line, language);
  if (spans.length === 1 && spans[0].kind === "plain") {
    return spans[0].text;
  }
  return spans.map((span, idx) =>
    span.kind === "plain" ? (
      span.text
    ) : (
      <span key={idx} className={`tok-${span.kind}`}>
        {span.text}
      </span>
    )
  );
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
          {isDiff ? shown : renderHighlightedLine(shown, language)}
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

function renderInlineNodes(tokens: MdInline[], keyPrefix: string): React.ReactNode[] {
  return tokens.map((tok, i) => {
    const k = `${keyPrefix}-${i}`;
    switch (tok.kind) {
      case "text":
        return tok.text;
      case "code":
        return <code key={k}>{tok.text}</code>;
      case "bold":
        return <strong key={k}>{renderInlineNodes(tok.children, k)}</strong>;
      case "italic":
        return <em key={k}>{renderInlineNodes(tok.children, k)}</em>;
      case "bold_italic":
        return (
          <strong key={k}>
            <em>{renderInlineNodes(tok.children, k)}</em>
          </strong>
        );
      case "strike":
        return <del key={k}>{renderInlineNodes(tok.children, k)}</del>;
      case "break":
        return <br key={k} />;
      case "link": {
        const isExternal = /^https?:\/\//i.test(tok.href);
        return (
          <a
            key={k}
            href={tok.href}
            target={isExternal ? "_blank" : undefined}
            rel={isExternal ? "noopener noreferrer" : undefined}
          >
            {renderInlineNodes(tok.children, k)}
          </a>
        );
      }
    }
  });
}

function renderInlineText(text: string, streaming: boolean, keyPrefix: string): React.ReactNode[] {
  return renderInlineNodes(parseInlineTokens(text, { streaming }), keyPrefix);
}

function blocksEqual(a: MdBlock, b: MdBlock): boolean {
  if (a === b) return true;
  if (a.kind !== b.kind || a.key !== b.key) return false;
  switch (a.kind) {
    case "hr":
      return true;
    case "heading":
      return b.kind === "heading" && a.level === b.level && a.text === b.text;
    case "paragraph":
      return b.kind === "paragraph" && a.text === b.text;
    case "code":
      return (
        b.kind === "code" &&
        a.lang === b.lang &&
        a.content === b.content &&
        a.closed === b.closed
      );
    case "blockquote":
      return (
        b.kind === "blockquote" &&
        a.blocks.length === b.blocks.length &&
        a.blocks.every((child, i) => blocksEqual(child, b.blocks[i]))
      );
    case "list":
      return (
        b.kind === "list" &&
        a.ordered === b.ordered &&
        a.start === b.start &&
        a.items.length === b.items.length &&
        a.items.every((item, i) => {
          const other = b.items[i];
          return (
            item.text === other.text &&
            item.checked === other.checked &&
            item.children.length === other.children.length &&
            item.children.every((child, ci) => blocksEqual(child, other.children[ci]))
          );
        })
      );
    case "table":
      return (
        b.kind === "table" &&
        a.headers.length === b.headers.length &&
        a.alignments.length === b.alignments.length &&
        a.rows.length === b.rows.length &&
        a.headers.every((h, i) => h === b.headers[i]) &&
        a.alignments.every((al, i) => al === b.alignments[i]) &&
        a.rows.every(
          (row, ri) =>
            row.length === b.rows[ri].length &&
            row.every((cell, ci) => cell === b.rows[ri][ci])
        )
      );
  }
}

interface MarkdownBlockViewProps {
  block: MdBlock;
  streaming: boolean;
}

const MarkdownBlockView: React.FC<MarkdownBlockViewProps> = React.memo(
  ({ block, streaming }) => {
    switch (block.kind) {
      case "heading": {
        const content = renderInlineText(block.text, streaming, block.key);
        switch (block.level) {
          case 1:
            return <h1>{content}</h1>;
          case 2:
            return <h2>{content}</h2>;
          case 3:
            return <h3>{content}</h3>;
          case 4:
            return <h4>{content}</h4>;
          case 5:
            return <h5>{content}</h5>;
          case 6:
            return <h6>{content}</h6>;
        }
      }
      case "paragraph":
        return <p>{renderInlineText(block.text, streaming, block.key)}</p>;
      case "hr":
        return <hr />;
      case "code": {
        const isDiff = block.lang === "diff" || block.lang === "patch";
        return (
          <VirtualizedBlock
            text={block.content}
            language={block.lang || "code"}
            isDiff={isDiff}
            maxHeight={360}
          />
        );
      }
      case "blockquote":
        return (
          <blockquote>
            {block.blocks.map((child, idx) => (
              <MarkdownBlockView
                key={child.key}
                block={child}
                streaming={streaming && idx === block.blocks.length - 1}
              />
            ))}
          </blockquote>
        );
      case "list": {
        const items = block.items.map((item, idx) => {
          const itemKey = `${block.key}-i${idx}`;
          const itemStreaming = streaming && idx === block.items.length - 1;
          const textStreaming = itemStreaming && item.children.length === 0;
          const children = item.children.map((child, cIdx) => (
            <MarkdownBlockView
              key={child.key}
              block={child}
              streaming={itemStreaming && cIdx === item.children.length - 1}
            />
          ));

          if (item.checked !== undefined) {
            return (
              <li key={itemKey} className="md-task-item">
                <span
                  className={`md-task-box${item.checked ? " checked" : ""}`}
                  role="checkbox"
                  aria-checked={item.checked}
                >
                  {item.checked ? <Check size={11} /> : null}
                </span>
                <span className="md-task-content">
                  {renderInlineText(item.text, textStreaming, itemKey)}
                  {children}
                </span>
              </li>
            );
          }

          return (
            <li key={itemKey}>
              {renderInlineText(item.text, textStreaming, itemKey)}
              {children}
            </li>
          );
        });

        if (block.ordered) {
          return <ol start={block.start !== 1 ? block.start : undefined}>{items}</ol>;
        }
        const isTaskList = block.items.some((item) => item.checked !== undefined);
        return <ul className={isTaskList ? "md-task-list" : undefined}>{items}</ul>;
      }
      case "table":
        return (
          <div className="md-table-wrap">
            <table>
              <thead>
                <tr>
                  {block.headers.map((header, ci) => (
                    <th
                      key={ci}
                      style={
                        block.alignments[ci]
                          ? { textAlign: block.alignments[ci] ?? undefined }
                          : undefined
                      }
                    >
                      {renderInlineText(header, false, `${block.key}-h-${ci}`)}
                    </th>
                  ))}
                </tr>
              </thead>
              {block.rows.length > 0 && (
                <tbody>
                  {block.rows.map((row, ri) => {
                    const isLastRow = ri === block.rows.length - 1;
                    return (
                      <tr key={ri}>
                        {block.headers.map((_, ci) => {
                          const isLastCell = ci === block.headers.length - 1;
                          return (
                            <td
                              key={ci}
                              style={
                                block.alignments[ci]
                                  ? { textAlign: block.alignments[ci] ?? undefined }
                                  : undefined
                              }
                            >
                              {renderInlineText(
                                row[ci] ?? "",
                                streaming && isLastRow && isLastCell,
                                `${block.key}-r-${ri}-c-${ci}`
                              )}
                            </td>
                          );
                        })}
                      </tr>
                    );
                  })}
                </tbody>
              )}
            </table>
          </div>
        );
    }
  },
  (prev, next) => prev.streaming === next.streaming && blocksEqual(prev.block, next.block)
);

export const MarkdownContent: React.FC<{ text: string; streaming?: boolean }> = React.memo(
  ({ text, streaming = false }) => {
    const blocks = useMemo(() => parseMarkdownBlocks(text, { streaming }), [text, streaming]);

    return (
      <div className="md-body">
        {blocks.map((block, idx) => (
          <MarkdownBlockView
            key={block.key}
            block={block}
            streaming={streaming && idx === blocks.length - 1}
          />
        ))}
      </div>
    );
  }
);
