/** Pure sticky-scroll helpers for the ChatView transcript container. */

import type { SlashResultCardData } from "../types";

export function shouldAutoScrollSlashResult(
  prev: SlashResultCardData | null,
  next: SlashResultCardData | null
): boolean {
  if (!next) return false;
  if (!prev) return true;
  return (
    prev !== next ||
    prev.command !== next.command ||
    prev.loading !== next.loading ||
    prev.title !== next.title ||
    prev.markdown !== next.markdown
  );
}

export function observeStickyScrollResize(
  el: HTMLElement | null,
  shouldStick: () => boolean,
  onPinned?: (scrollTop: number) => void
): () => void {
  if (!el || typeof ResizeObserver === "undefined") {
    return () => {};
  }
  const observer = new ResizeObserver(() => {
    if (!shouldStick()) return;
    el.scrollTop = el.scrollHeight;
    onPinned?.(el.scrollTop);
  });
  observer.observe(el);
  return () => {
    observer.disconnect();
  };
}
