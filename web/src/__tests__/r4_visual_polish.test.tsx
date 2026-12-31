import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { observeStickyScrollResize } from "../hooks/stickyScroll";
import { FilesView } from "../components/FilesView";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("R4 P2 visual polish", () => {
  it("wraps 沙盒預覽 in a .nowrap-phrase span inside FilesView empty-state hint", () => {
    const html = renderToStaticMarkup(
      React.createElement(FilesView, {
        projectId: "proj-1",
        projectName: "demo",
        onNotify: () => {},
      })
    );
    expect(html).toContain('<span class="nowrap-phrase">沙盒預覽</span>');
  });

  it("pins scrollTop to scrollHeight on ResizeObserver events when sticky", () => {
    const callbacks: Array<() => void> = [];
    const observe = vi.fn();
    const disconnect = vi.fn();

    class MockResizeObserver {
      constructor(cb: () => void) {
        callbacks.push(cb);
      }
      observe = observe;
      disconnect = disconnect;
    }

    vi.stubGlobal("ResizeObserver", MockResizeObserver);

    const scrollState = { scrollTop: 120, scrollHeight: 960 };
    const el = scrollState as unknown as HTMLElement;
    let shouldStick = true;
    const onPinned = vi.fn();

    const cleanup = observeStickyScrollResize(el, () => shouldStick, onPinned);
    expect(observe).toHaveBeenCalledWith(el);
    expect(callbacks).toHaveLength(1);

    callbacks[0]();
    expect(scrollState.scrollTop).toBe(960);
    expect(onPinned).toHaveBeenCalledWith(960);

    scrollState.scrollTop = 200;
    scrollState.scrollHeight = 1400;
    shouldStick = false;
    callbacks[0]();
    expect(scrollState.scrollTop).toBe(200);
    expect(onPinned).toHaveBeenCalledTimes(1);

    cleanup();
    expect(disconnect).toHaveBeenCalledTimes(1);
  });

  it("gracefully skips ResizeObserver setup when ResizeObserver is unavailable or element is null", () => {
    vi.stubGlobal("ResizeObserver", undefined);

    const el = { scrollTop: 40, scrollHeight: 500 } as unknown as HTMLElement;
    const onPinned = vi.fn();

    const cleanupMissingApi = observeStickyScrollResize(el, () => true, onPinned);
    expect(typeof cleanupMissingApi).toBe("function");
    expect(() => cleanupMissingApi()).not.toThrow();
    expect(el.scrollTop).toBe(40);
    expect(onPinned).not.toHaveBeenCalled();

    const cleanupNullEl = observeStickyScrollResize(null, () => true, onPinned);
    expect(typeof cleanupNullEl).toBe("function");
    expect(() => cleanupNullEl()).not.toThrow();
  });
});
