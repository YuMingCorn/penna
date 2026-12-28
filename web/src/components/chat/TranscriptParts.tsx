/** Attachment preview/lightbox and slash result card components extracted from TranscriptSteps. */

import React, { useEffect } from "react";
import { FileText, Image as ImageIcon, Loader2, X } from "lucide-react";
import { formatByteSize } from "../../api/imagePrep";
import type { SlashResultCardData, WebAttachment } from "../../types";
import { MarkdownContent } from "../VirtualizedBlock";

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
