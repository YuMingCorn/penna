import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { PluginExecApprovalButton, isPackExecApproved } from "../components/PluginsPanel";

function renderButton(
  pack: {
    prefix: string;
    hasHooks: boolean;
    hasMcp: boolean;
    hooksApproved: boolean;
    mcpApproved: boolean;
  },
  onToggle: (prefix: string, approved: boolean) => void
) {
  const element = PluginExecApprovalButton({ pack, onToggle });
  const html = element ? renderToStaticMarkup(element) : "";
  return { element, html };
}

function clickElement(element: React.ReactElement | null): void {
  expect(element).not.toBeNull();
  const props = (element as React.ReactElement<{ onClick?: () => void }>).props;
  expect(typeof props.onClick).toBe("function");
  props.onClick?.();
}

describe("PluginExecApprovalButton", () => {
  it("renders nothing when pack has neither hooks nor mcp", () => {
    const onToggle = vi.fn();
    const { element, html } = renderButton(
      {
        prefix: "plain",
        hasHooks: false,
        hasMcp: false,
        hooksApproved: false,
        mcpApproved: false,
      },
      onToggle
    );
    expect(element).toBeNull();
    expect(html).toBe("");
    expect(
      isPackExecApproved({
        hasHooks: false,
        hasMcp: false,
        hooksApproved: false,
        mcpApproved: false,
      })
    ).toBe(false);
  });

  it("approves and revokes hooks-only pack", () => {
    const onToggle = vi.fn();
    const unapproved = renderButton(
      {
        prefix: "hooks-only",
        hasHooks: true,
        hasMcp: false,
        hooksApproved: false,
        mcpApproved: false,
      },
      onToggle
    );
    expect(unapproved.html).not.toContain("btn-ok");
    expect(unapproved.html).toContain("核准 Hooks/MCP");
    clickElement(unapproved.element);
    expect(onToggle).toHaveBeenLastCalledWith("hooks-only", true);

    const approved = renderButton(
      {
        prefix: "hooks-only",
        hasHooks: true,
        hasMcp: false,
        hooksApproved: true,
        mcpApproved: false,
      },
      onToggle
    );
    expect(approved.html).toContain("btn-ok");
    expect(approved.html).toContain("已核准執行");
    clickElement(approved.element);
    expect(onToggle).toHaveBeenLastCalledWith("hooks-only", false);
  });

  it("approves and revokes mcp-only pack", () => {
    const onToggle = vi.fn();
    const unapproved = renderButton(
      {
        prefix: "mcp-only",
        hasHooks: false,
        hasMcp: true,
        hooksApproved: false,
        mcpApproved: false,
      },
      onToggle
    );
    expect(unapproved.html).not.toContain("btn-ok");
    expect(unapproved.html).toContain("核准 Hooks/MCP");
    clickElement(unapproved.element);
    expect(onToggle).toHaveBeenLastCalledWith("mcp-only", true);

    const approved = renderButton(
      {
        prefix: "mcp-only",
        hasHooks: false,
        hasMcp: true,
        hooksApproved: false,
        mcpApproved: true,
      },
      onToggle
    );
    expect(approved.html).toContain("btn-ok");
    expect(approved.html).toContain("已核准執行");
    clickElement(approved.element);
    expect(onToggle).toHaveBeenLastCalledWith("mcp-only", false);
  });

  it("requires both hooks and mcp approval when both exist", () => {
    const onToggle = vi.fn();
    const neither = renderButton(
      {
        prefix: "both",
        hasHooks: true,
        hasMcp: true,
        hooksApproved: false,
        mcpApproved: false,
      },
      onToggle
    );
    expect(neither.html).not.toContain("btn-ok");
    expect(neither.html).toContain("核准 Hooks/MCP");
    clickElement(neither.element);
    expect(onToggle).toHaveBeenLastCalledWith("both", true);

    const partial = renderButton(
      {
        prefix: "both",
        hasHooks: true,
        hasMcp: true,
        hooksApproved: true,
        mcpApproved: false,
      },
      onToggle
    );
    expect(partial.html).not.toContain("btn-ok");
    expect(partial.html).toContain("核准 Hooks/MCP");
    clickElement(partial.element);
    expect(onToggle).toHaveBeenLastCalledWith("both", true);

    const approved = renderButton(
      {
        prefix: "both",
        hasHooks: true,
        hasMcp: true,
        hooksApproved: true,
        mcpApproved: true,
      },
      onToggle
    );
    expect(approved.html).toContain("btn-ok");
    expect(approved.html).toContain("已核准執行");
    clickElement(approved.element);
    expect(onToggle).toHaveBeenLastCalledWith("both", false);
  });
});
