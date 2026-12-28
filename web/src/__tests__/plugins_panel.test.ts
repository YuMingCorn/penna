import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import {
  PluginExecApprovalButton,
  formatPluginRestartNotice,
  formatPluginUpdateToast,
  isPackExecApproved,
} from "../components/PluginsPanel";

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

describe("formatPluginUpdateToast", () => {
  it("formats single updated plugin concisely without redundant English or restart notices", () => {
    const versionBump = formatPluginUpdateToast({
      outcomes: [
        {
          prefix: "foo",
          status: "updated",
          previousVersion: "1.0.0",
          newVersion: "1.1.0",
        },
      ],
      updatedCount: 1,
      errorCount: 0,
    });
    expect(versionBump).toBe("已更新 foo（1.0.0 → 1.1.0）");
    expect(versionBump).not.toMatch(/Start a new session|需要新對話|updated/i);

    const newOnly = formatPluginUpdateToast({
      outcomes: [{ prefix: "bar", status: "updated", newVersion: "2.0.0" }],
      updatedCount: 1,
      errorCount: 0,
    });
    expect(newOnly).toBe("已更新 bar（v2.0.0）");

    const sameVersion = formatPluginUpdateToast({
      outcomes: [
        {
          prefix: "baz",
          status: "updated",
          previousVersion: "1.0.0",
          newVersion: "1.0.0",
          execApprovalRevoked: true,
        },
      ],
      updatedCount: 1,
      errorCount: 0,
    });
    expect(sameVersion).toBe("已更新 baz（v1.0.0），請重新核准 Hooks/MCP");
  });

  it("formats unchanged, skipped, and error single-plugin outcomes concisely", () => {
    expect(
      formatPluginUpdateToast({
        outcomes: [{ prefix: "alpha", status: "unchanged" }],
        updatedCount: 0,
        errorCount: 0,
      })
    ).toBe("alpha 已是最新版本");

    expect(
      formatPluginUpdateToast({
        outcomes: [{ prefix: "local-pack", status: "skipped", message: "no source" }],
        updatedCount: 0,
        errorCount: 0,
      })
    ).toBe("local-pack 無法自動更新：未記錄安裝來源");

    expect(
      formatPluginUpdateToast({
        outcomes: [{ prefix: "broken", status: "error", message: "network timeout" }],
        updatedCount: 0,
        errorCount: 1,
      })
    ).toBe("更新 broken 失敗：network timeout");

    expect(
      formatPluginUpdateToast({
        outcomes: [{ prefix: "broken", status: "error" }],
        updatedCount: 0,
        errorCount: 1,
      })
    ).toBe("更新 broken 失敗：未知錯誤");
  });

  it("summarizes multi-plugin updates with errors and revoked approvals without restart duplication", () => {
    const summary = formatPluginUpdateToast({
      outcomes: [
        { prefix: "alpha", status: "updated", execApprovalRevoked: true },
        { prefix: "beta", status: "updated", execApprovalRevoked: true },
        { prefix: "gamma", status: "error", message: "git failed" },
      ],
      updatedCount: 2,
      errorCount: 1,
    });
    expect(summary).toBe("已更新 2 個套件，1 個失敗，請重新核准 alpha, beta 的 Hooks/MCP");
    expect(summary).not.toMatch(/Start a new session|需要新對話|updated/i);
  });
});

describe("formatPluginRestartNotice", () => {
  it("localizes the default English restart notice and preserves custom server messages", () => {
    expect(formatPluginRestartNotice("Start a new session to apply updated plugins.")).toBe(
      "請開啟新對話以套用更新後的插件。"
    );
    expect(formatPluginRestartNotice("  Start a new session to apply updated plugins.  ")).toBe(
      "請開啟新對話以套用更新後的插件。"
    );
    expect(formatPluginRestartNotice("Custom restart notice from server.")).toBe(
      "Custom restart notice from server."
    );
  });
});
