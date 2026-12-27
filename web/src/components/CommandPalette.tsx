/** Keyboard-first Command Palette (Ctrl+K / Cmd+K) for instant IDE navigation and workspace actions. */

import React, { useEffect, useMemo, useRef, useState } from "react";
import { Search } from "lucide-react";

export interface PaletteCommand {
  id: string;
  label: string;
  section: string;
  shortcut?: string;
  icon?: React.ReactNode;
  run: () => void;
}

interface CommandPaletteProps {
  open: boolean;
  commands: PaletteCommand[];
  onClose: () => void;
}

export const CommandPalette: React.FC<CommandPaletteProps> = ({
  open,
  commands,
  onClose,
}) => {
  const [query, setQuery] = useState("");
  const [selectedIdx, setSelectedIdx] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const itemRefs = useRef<(HTMLButtonElement | null)[]>([]);
  const listboxId = "command-palette-listbox";

  useEffect(() => {
    if (!open) return;
    setQuery("");
    setSelectedIdx(0);
    window.setTimeout(() => inputRef.current?.focus(), 0);
  }, [open]);

  const { grouped, flatList } = useMemo(() => {
    const q = query.trim().toLowerCase();
    const matched = !q
      ? commands
      : commands.filter(
          (cmd) =>
            cmd.label.toLowerCase().includes(q) ||
            cmd.section.toLowerCase().includes(q)
        );
    const bySection = new Map<string, PaletteCommand[]>();
    for (const cmd of matched) {
      const bucket = bySection.get(cmd.section);
      if (bucket) bucket.push(cmd);
      else bySection.set(cmd.section, [cmd]);
    }
    const orderedFlat: PaletteCommand[] = [];
    const sections: { section: string; items: { cmd: PaletteCommand; flatIdx: number }[] }[] = [];
    for (const [section, list] of bySection.entries()) {
      const items = list.map((cmd) => {
        const flatIdx = orderedFlat.length;
        orderedFlat.push(cmd);
        return { cmd, flatIdx };
      });
      sections.push({ section, items });
    }
    return { grouped: sections, flatList: orderedFlat };
  }, [commands, query]);

  useEffect(() => {
    setSelectedIdx(0);
  }, [query]);

  useEffect(() => {
    setSelectedIdx((i) =>
      flatList.length === 0 ? 0 : Math.min(i, flatList.length - 1)
    );
    itemRefs.current.length = flatList.length;
  }, [flatList.length]);

  useEffect(() => {
    if (!open || flatList.length === 0) return;
    const clamped = Math.min(selectedIdx, flatList.length - 1);
    itemRefs.current[clamped]?.scrollIntoView({ block: "nearest" });
  }, [open, selectedIdx, flatList.length]);

  if (!open) return null;

  const activeIdx = flatList.length > 0 ? Math.min(selectedIdx, flatList.length - 1) : -1;

  const execute = (cmd: PaletteCommand | undefined) => {
    if (!cmd) return;
    onClose();
    cmd.run();
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    if (e.key === "Escape") {
      e.preventDefault();
      onClose();
      return;
    }
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setSelectedIdx((i) => (flatList.length > 0 ? (i + 1) % flatList.length : 0));
      return;
    }
    if (e.key === "ArrowUp") {
      e.preventDefault();
      setSelectedIdx((i) =>
        flatList.length > 0 ? (i - 1 + flatList.length) % flatList.length : 0
      );
      return;
    }
    if (e.key === "Enter") {
      e.preventDefault();
      if (activeIdx >= 0) execute(flatList[activeIdx]);
    }
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div
        className="palette-card"
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label="指令面板"
      >
        <div className="palette-input-wrap">
          <Search size={16} color="var(--text-muted)" />
          <input
            ref={inputRef}
            className="palette-input"
            role="combobox"
            aria-autocomplete="list"
            aria-expanded="true"
            aria-controls={listboxId}
            aria-activedescendant={
              flatList.length > 0 ? `palette-option-${activeIdx}` : undefined
            }
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder="輸入指令、切換分頁、開啟資料夾或調整工作區信任…"
          />
          <span className="kbd">Esc</span>
        </div>

        <div id={listboxId} className="palette-list" role="listbox" aria-label="可用指令">
          {flatList.length === 0 ? (
            <div style={{ padding: "18px 14px", color: "var(--text-muted)", fontSize: 13 }}>
              找不到符合「{query}」的指令
            </div>
          ) : (
            grouped.map((group) => (
              <div key={group.section}>
                <div className="palette-section-title">{group.section}</div>
                {group.items.map(({ cmd, flatIdx }) => (
                  <button
                    key={cmd.id}
                    id={`palette-option-${flatIdx}`}
                    ref={(el) => {
                      itemRefs.current[flatIdx] = el;
                    }}
                    type="button"
                    role="option"
                    aria-selected={flatIdx === activeIdx}
                    tabIndex={-1}
                    className={`palette-item${flatIdx === activeIdx ? " selected" : ""}`}
                    onMouseEnter={() => setSelectedIdx(flatIdx)}
                    onClick={() => execute(cmd)}
                  >
                    <span style={{ display: "flex", alignItems: "center", gap: 9, minWidth: 0 }}>
                      {cmd.icon}
                      <span
                        style={{
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                        }}
                      >
                        {cmd.label}
                      </span>
                    </span>
                    {cmd.shortcut && <span className="kbd">{cmd.shortcut}</span>}
                  </button>
                ))}
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
};
