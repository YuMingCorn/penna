/** Bespoke Obsidian Chrome floating popover listboxes for Permission Mode and Model Node selection. */

import React, {
  forwardRef,
  useCallback,
  useEffect,
  useId,
  useImperativeHandle,
  useRef,
  useState,
} from "react";
import {
  Check,
  ChevronDown,
  Compass,
  FileCheck2,
  Settings2,
  Shield,
  Sparkles,
  Zap,
  type LucideIcon,
} from "lucide-react";
import type { PermissionMode } from "../types";

export interface ComposerMenuHandle {
  openMenu: () => void;
}

export type PermissionModeTone = "neutral" | "emerald" | "amber" | "plan";

export interface PermissionModeMeta {
  value: PermissionMode;
  shortLabel: string;
  badge: string;
  description: string;
  icon: LucideIcon;
  color: string;
  tone: PermissionModeTone;
}

export const PERMISSION_MODES: PermissionModeMeta[] = [
  {
    value: "default",
    shortLabel: "Default",
    badge: "逐一詢問",
    description: "寫入、終端與高風險工具執行前逐一請求核准",
    icon: Shield,
    color: "var(--text-secondary)",
    tone: "neutral",
  },
  {
    value: "acceptEdits",
    shortLabel: "Accept Edits",
    badge: "編輯放行",
    description: "自動放行檔案讀寫與編輯，終端與外部操作仍詢問",
    icon: FileCheck2,
    color: "var(--mode-accept)",
    tone: "emerald",
  },
  {
    value: "auto",
    shortLabel: "Auto",
    badge: "分類器",
    description: "安全分類器自動判斷風險，僅在可疑操作時詢問",
    icon: Zap,
    color: "var(--mode-auto)",
    tone: "amber",
  },
  {
    value: "plan",
    shortLabel: "Plan",
    badge: "唯讀規劃",
    description: "唯讀分析與規劃模式，禁止直接修改檔案或執行指令",
    icon: Compass,
    color: "var(--mode-plan)",
    tone: "plan",
  },
];

function isImeEvent(e: React.KeyboardEvent): boolean {
  return Boolean(e.nativeEvent.isComposing || e.keyCode === 229);
}

interface PermissionModeMenuProps {
  mode: PermissionMode;
  onChangeMode: (mode: PermissionMode) => void;
}

export const PermissionModeMenu = React.memo(
  forwardRef<ComposerMenuHandle, PermissionModeMenuProps>(({ mode, onChangeMode }, ref) => {
    const [open, setOpen] = useState(false);
    const [activeIdx, setActiveIdx] = useState(() =>
      Math.max(
        0,
        PERMISSION_MODES.findIndex((m) => m.value === mode)
      )
    );
    const anchorRef = useRef<HTMLDivElement | null>(null);
    const triggerRef = useRef<HTMLButtonElement | null>(null);
    const optionRefs = useRef<(HTMLButtonElement | null)[]>([]);
    const listboxId = useId();

    const activeMode = PERMISSION_MODES.find((m) => m.value === mode) ?? PERMISSION_MODES[0];
    const ActiveIcon = activeMode.icon;

    const focusOption = useCallback((idx: number) => {
      window.requestAnimationFrame(() => {
        optionRefs.current[idx]?.focus();
      });
    }, []);

    const openAndFocus = useCallback(() => {
      const curIdx = Math.max(
        0,
        PERMISSION_MODES.findIndex((m) => m.value === mode)
      );
      setActiveIdx(curIdx);
      setOpen(true);
      focusOption(curIdx);
    }, [focusOption, mode]);

    const closeAndRestoreFocus = useCallback(() => {
      setOpen(false);
      window.requestAnimationFrame(() => {
        triggerRef.current?.focus();
      });
    }, []);

    useImperativeHandle(
      ref,
      () => ({
        openMenu: openAndFocus,
      }),
      [openAndFocus]
    );

    useEffect(() => {
      if (!open) return;
      const onPointerDown = (e: PointerEvent) => {
        const target = e.target as Node | null;
        if (anchorRef.current && target && !anchorRef.current.contains(target)) {
          setOpen(false);
        }
      };
      document.addEventListener("pointerdown", onPointerDown);
      return () => document.removeEventListener("pointerdown", onPointerDown);
    }, [open]);

    const handleTriggerKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>) => {
      if (isImeEvent(e)) return;
      if (e.key === "Enter" || e.key === " " || e.key === "ArrowUp" || e.key === "ArrowDown") {
        e.preventDefault();
        e.stopPropagation();
        if (open) {
          closeAndRestoreFocus();
        } else {
          openAndFocus();
        }
      } else if (e.key === "Escape" && open) {
        e.preventDefault();
        e.stopPropagation();
        closeAndRestoreFocus();
      }
    };

    const handleListKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
      if (isImeEvent(e)) return;
      const total = PERMISSION_MODES.length;
      if (e.key === "ArrowDown") {
        e.preventDefault();
        const next = (activeIdx + 1) % total;
        setActiveIdx(next);
        optionRefs.current[next]?.focus();
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        const next = (activeIdx - 1 + total) % total;
        setActiveIdx(next);
        optionRefs.current[next]?.focus();
      } else if (e.key === "Home") {
        e.preventDefault();
        setActiveIdx(0);
        optionRefs.current[0]?.focus();
      } else if (e.key === "End") {
        e.preventDefault();
        setActiveIdx(total - 1);
        optionRefs.current[total - 1]?.focus();
      } else if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        const picked = PERMISSION_MODES[activeIdx];
        if (picked) {
          onChangeMode(picked.value);
        }
        closeAndRestoreFocus();
      } else if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        closeAndRestoreFocus();
      } else if (e.key === "Tab") {
        setOpen(false);
      }
    };

    return (
      <div className="composer-menu-anchor" ref={anchorRef}>
        <button
          ref={triggerRef}
          type="button"
          className={`composer-menu-trigger mode-trigger${open ? " open" : ""}`}
          aria-haspopup="listbox"
          aria-expanded={open}
          aria-controls={listboxId}
          aria-label="切換權限模式"
          title={`切換權限模式（目前：${activeMode.shortLabel} · ${activeMode.badge}）`}
          onClick={() => (open ? setOpen(false) : openAndFocus())}
          onKeyDown={handleTriggerKeyDown}
        >
          <span className="composer-menu-trigger-icon" style={{ color: activeMode.color }}>
            <ActiveIcon size={13} />
          </span>
          <span className="composer-menu-trigger-label">{activeMode.shortLabel}</span>
          <ChevronDown size={12} className={`composer-menu-chevron${open ? " open" : ""}`} />
        </button>

        {open && (
          <div className="composer-menu-popover align-right mode-popover">
            <div className="composer-menu-head">
              <span className="composer-menu-head-title">權限模式</span>
              <span className="composer-menu-head-hint">控制工具審批</span>
            </div>
            <div
              id={listboxId}
              role="listbox"
              aria-label="權限模式清單"
              className="composer-menu-list"
              onKeyDown={handleListKeyDown}
            >
              {PERMISSION_MODES.map((item, idx) => {
                const Icon = item.icon;
                const selected = item.value === mode;
                const focused = idx === activeIdx;
                return (
                  <button
                    key={item.value}
                    ref={(el) => {
                      optionRefs.current[idx] = el;
                    }}
                    type="button"
                    role="option"
                    aria-selected={selected}
                    tabIndex={focused ? 0 : -1}
                    className={`composer-menu-option${selected ? " selected" : ""}${
                      focused ? " focused" : ""
                    }`}
                    onMouseEnter={() => setActiveIdx(idx)}
                    onClick={() => {
                      onChangeMode(item.value);
                      closeAndRestoreFocus();
                    }}
                  >
                    <span className={`composer-menu-icon-badge tone-${item.tone}`}>
                      <Icon size={14} />
                    </span>
                    <span className="composer-menu-option-body">
                      <span className="composer-menu-option-title-row">
                        <span className="composer-menu-option-title">{item.shortLabel}</span>
                        <span className={`composer-menu-option-badge tone-${item.tone}`}>
                          {item.badge}
                        </span>
                      </span>
                      <span className="composer-menu-option-desc">{item.description}</span>
                    </span>
                    <span className="composer-menu-option-check" aria-hidden="true">
                      {selected && <Check size={14} />}
                    </span>
                  </button>
                );
              })}
            </div>
          </div>
        )}
      </div>
    );
  })
);

PermissionModeMenu.displayName = "PermissionModeMenu";

interface ModelNodeMenuProps {
  modelNode: string;
  availableModels: string[];
  onChangeModel: (nodeName: string) => void;
  onManageModels: () => void;
}

export const ModelNodeMenu = React.memo(
  forwardRef<ComposerMenuHandle, ModelNodeMenuProps>(
    ({ modelNode, availableModels, onChangeModel, onManageModels }, ref) => {
      const [open, setOpen] = useState(false);
      const [activeIdx, setActiveIdx] = useState(() =>
        Math.max(0, availableModels.indexOf(modelNode))
      );
      const anchorRef = useRef<HTMLDivElement | null>(null);
      const triggerRef = useRef<HTMLButtonElement | null>(null);
      const optionRefs = useRef<(HTMLButtonElement | null)[]>([]);
      const footerBtnRef = useRef<HTMLButtonElement | null>(null);
      const listboxId = useId();

      const focusTarget = useCallback((idx: number) => {
        window.requestAnimationFrame(() => {
          if (availableModels.length > 0 && optionRefs.current[idx]) {
            optionRefs.current[idx]?.focus();
          } else {
            footerBtnRef.current?.focus();
          }
        });
      }, [availableModels.length]);

      const openAndFocus = useCallback(() => {
        const curIdx = Math.max(0, availableModels.indexOf(modelNode));
        setActiveIdx(curIdx);
        setOpen(true);
        focusTarget(curIdx);
      }, [availableModels, focusTarget, modelNode]);

      const closeAndRestoreFocus = useCallback(() => {
        setOpen(false);
        window.requestAnimationFrame(() => {
          triggerRef.current?.focus();
        });
      }, []);

      useImperativeHandle(
        ref,
        () => ({
          openMenu: openAndFocus,
        }),
        [openAndFocus]
      );

      useEffect(() => {
        if (!open) return;
        const onPointerDown = (e: PointerEvent) => {
          const target = e.target as Node | null;
          if (anchorRef.current && target && !anchorRef.current.contains(target)) {
            setOpen(false);
          }
        };
        document.addEventListener("pointerdown", onPointerDown);
        return () => document.removeEventListener("pointerdown", onPointerDown);
      }, [open]);

      const handleTriggerKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>) => {
        if (isImeEvent(e)) return;
        if (e.key === "Enter" || e.key === " " || e.key === "ArrowUp" || e.key === "ArrowDown") {
          e.preventDefault();
          e.stopPropagation();
          if (open) {
            closeAndRestoreFocus();
          } else {
            openAndFocus();
          }
        } else if (e.key === "Escape" && open) {
          e.preventDefault();
          e.stopPropagation();
          closeAndRestoreFocus();
        }
      };

      const handleListKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
        if (isImeEvent(e)) return;
        const total = availableModels.length;
        if (total === 0) {
          if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation();
            closeAndRestoreFocus();
          } else if (e.key === "Tab") {
            setOpen(false);
          }
          return;
        }
        if (e.key === "ArrowDown") {
          e.preventDefault();
          const next = (activeIdx + 1) % total;
          setActiveIdx(next);
          optionRefs.current[next]?.focus();
        } else if (e.key === "ArrowUp") {
          e.preventDefault();
          const next = (activeIdx - 1 + total) % total;
          setActiveIdx(next);
          optionRefs.current[next]?.focus();
        } else if (e.key === "Home") {
          e.preventDefault();
          setActiveIdx(0);
          optionRefs.current[0]?.focus();
        } else if (e.key === "End") {
          e.preventDefault();
          setActiveIdx(total - 1);
          optionRefs.current[total - 1]?.focus();
        } else if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          const picked = availableModels[activeIdx];
          if (picked) {
            onChangeModel(picked);
          }
          closeAndRestoreFocus();
        } else if (e.key === "Escape") {
          e.preventDefault();
          e.stopPropagation();
          closeAndRestoreFocus();
        } else if (e.key === "Tab") {
          setOpen(false);
        }
      };

      const handleFooterKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>) => {
        if (isImeEvent(e)) return;
        if (e.key === "Escape") {
          e.preventDefault();
          e.stopPropagation();
          closeAndRestoreFocus();
        } else if (e.key === "Tab") {
          setOpen(false);
        }
      };

      const safeIdx =
        availableModels.length > 0 ? Math.min(activeIdx, availableModels.length - 1) : 0;

      return (
        <div className="composer-menu-anchor" ref={anchorRef}>
          <button
            ref={triggerRef}
            type="button"
            className={`composer-menu-trigger model-trigger${open ? " open" : ""}`}
            aria-haspopup="listbox"
            aria-expanded={open}
            aria-controls={listboxId}
            aria-label="切換模型節點"
            title={modelNode ? `切換模型節點（目前：${modelNode}）` : "尚未設定模型"}
            onClick={() => (open ? setOpen(false) : openAndFocus())}
            onKeyDown={handleTriggerKeyDown}
          >
            <span className="composer-menu-trigger-icon" style={{ color: "var(--accent)" }}>
              <Sparkles size={13} />
            </span>
            <span className="composer-menu-trigger-label">
              {modelNode || "尚未設定模型"}
            </span>
            <ChevronDown size={12} className={`composer-menu-chevron${open ? " open" : ""}`} />
          </button>

          {open && (
            <div className="composer-menu-popover align-left model-popover">
              <div className="composer-menu-head">
                <span className="composer-menu-head-title">模型節點</span>
                <span className="composer-menu-count">{availableModels.length}</span>
              </div>

              <div
                id={listboxId}
                role="listbox"
                aria-label="模型節點清單"
                className="composer-menu-list"
                onKeyDown={handleListKeyDown}
              >
                {availableModels.length === 0 ? (
                  <div className="composer-menu-empty">尚未設定任何可用模型節點</div>
                ) : (
                  availableModels.map((node, idx) => {
                    const selected = node === modelNode;
                    const focused = idx === safeIdx;
                    return (
                      <button
                        key={node}
                        ref={(el) => {
                          optionRefs.current[idx] = el;
                        }}
                        type="button"
                        role="option"
                        aria-selected={selected}
                        tabIndex={focused ? 0 : -1}
                        className={`composer-menu-option model-option${
                          selected ? " selected" : ""
                        }${focused ? " focused" : ""}`}
                        onMouseEnter={() => setActiveIdx(idx)}
                        onClick={() => {
                          onChangeModel(node);
                          closeAndRestoreFocus();
                        }}
                        title={node}
                      >
                        <span className="composer-menu-icon-badge tone-accent compact">
                          <Sparkles size={12} />
                        </span>
                        <span className="composer-menu-option-body">
                          <span className="composer-menu-option-title truncate">{node}</span>
                        </span>
                        <span className="composer-menu-option-check" aria-hidden="true">
                          {selected && <Check size={14} />}
                        </span>
                      </button>
                    );
                  })
                )}
              </div>

              <div className="composer-menu-footer">
                <button
                  ref={footerBtnRef}
                  type="button"
                  className="composer-menu-footer-btn"
                  onKeyDown={handleFooterKeyDown}
                  onClick={() => {
                    setOpen(false);
                    onManageModels();
                  }}
                >
                  <Settings2 size={13} />
                  <span>管理模型節點與路由…</span>
                </button>
              </div>
            </div>
          )}
        </div>
      );
    }
  )
);

ModelNodeMenu.displayName = "ModelNodeMenu";
