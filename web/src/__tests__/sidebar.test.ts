import React from "react";
import { describe, expect, it, vi } from "vitest";
import { Sidebar } from "../components/Sidebar";
import type { ProjectEntry, ViewTab } from "../types";

type ElementWithProps = React.ReactElement<{
  className?: string;
  children?: React.ReactNode;
  onClick?: () => void;
  onKeyDown?: (event: {
    target: object;
    currentTarget: object;
    key: string;
    preventDefault: () => void;
  }) => void;
  title?: string;
}>;

function isElementWithProps(node: React.ReactNode): node is ElementWithProps {
  return React.isValidElement(node);
}

function findElements(
  node: React.ReactNode,
  predicate: (el: ElementWithProps) => boolean,
  out: ElementWithProps[] = []
): ElementWithProps[] {
  if (Array.isArray(node)) {
    for (const child of node) {
      findElements(child, predicate, out);
    }
    return out;
  }
  if (!isElementWithProps(node)) return out;
  if (predicate(node)) out.push(node);
  if (node.props.children !== undefined) {
    findElements(node.props.children, predicate, out);
  }
  return out;
}

function makeProject(): ProjectEntry {
  const now = Math.floor(Date.now() / 1000);
  return {
    id: "proj-1",
    name: "penna",
    path: "/repo/penna",
    exists: true,
    isGit: true,
    addedAt: now,
    lastOpenedAt: now,
    runningCount: 0,
    pendingCount: 0,
    sessions: [
      {
        id: "sess-a",
        projectId: "proj-1",
        title: "Session A",
        messageCount: 1,
        sizeBytes: 128,
        updatedAt: now,
        running: false,
        pendingCount: 0,
      },
      {
        id: "sess-b",
        projectId: "proj-1",
        title: "Session B",
        messageCount: 2,
        sizeBytes: 256,
        updatedAt: now,
        running: false,
        pendingCount: 0,
      },
    ],
  };
}

function renderSidebar(
  activeTab: ViewTab,
  onSelectSession: (projectId: string, sessionId: string) => void,
  onSelectTab: (tab: ViewTab) => void
): React.ReactNode {
  const SidebarImpl = (
    Sidebar as unknown as { type: (props: React.ComponentProps<typeof Sidebar>) => React.ReactNode }
  ).type;
  return SidebarImpl({
    collapsed: false,
    projects: [makeProject()],
    activeProjectId: "proj-1",
    activeSessionId: "sess-a",
    activeTab,
    runningSessions: new Set<string>(),
    pendingBySession: {},
    totalPending: 0,
    wsStatus: "connected",
    onSelectTab,
    onSelectProject: vi.fn(),
    onSelectSession,
    onCreateSession: vi.fn(),
    onDeleteSession: vi.fn(),
    onOpenFolder: vi.fn(),
    onOpenPalette: vi.fn(),
    onInspectTrust: vi.fn(),
    onRemoveProject: vi.fn(),
  });
}

describe("Sidebar navigation (F3)", () => {
  it.each<ViewTab>(["memory", "subagents", "rewind", "files", "plugins", "models"])(
    "switches to chat tab and loads session when clicking a conversation from %s",
    (tab) => {
      const onSelectSession = vi.fn();
      const onSelectTab = vi.fn();
      const tree = renderSidebar(tab, onSelectSession, onSelectTab);

      const sessionItems = findElements(
        tree,
        (el) => el.type === "div" && typeof el.props.className === "string" && el.props.className.startsWith("session-item")
      );
      expect(sessionItems).toHaveLength(2);

      sessionItems[1].props.onClick?.();

      expect(onSelectSession).toHaveBeenCalledWith("proj-1", "sess-b");
      expect(onSelectTab).toHaveBeenCalledWith("chat");
    }
  );

  it("includes an explicit Chat nav entry in the primary sidebar nav", () => {
    const onSelectSession = vi.fn();
    const onSelectTab = vi.fn();
    const tree = renderSidebar("memory", onSelectSession, onSelectTab);

    const chatButtons = findElements(
      tree,
      (el) => el.type === "button" && typeof el.props.title === "string" && el.props.title.startsWith("對話 (")
    );
    expect(chatButtons).toHaveLength(1);

    chatButtons[0].props.onClick?.();
    expect(onSelectTab).toHaveBeenCalledWith("chat");
  });

  it("switches to chat when activating a conversation via Enter key from subagents", () => {
    const onSelectSession = vi.fn();
    const onSelectTab = vi.fn();
    const tree = renderSidebar("subagents", onSelectSession, onSelectTab);

    const sessionItems = findElements(
      tree,
      (el) => el.type === "div" && typeof el.props.className === "string" && el.props.className.startsWith("session-item")
    );
    const target = {};
    const preventDefault = vi.fn();
    sessionItems[0].props.onKeyDown?.({
      target,
      currentTarget: target,
      key: "Enter",
      preventDefault,
    });

    expect(preventDefault).toHaveBeenCalledTimes(1);
    expect(onSelectSession).toHaveBeenCalledWith("proj-1", "sess-a");
    expect(onSelectTab).toHaveBeenCalledWith("chat");
  });
});
