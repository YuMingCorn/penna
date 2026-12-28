import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import {
  TrustDowngradeBanner,
  formatTrustDowngradeSummary,
} from "../components/chat/TrustDowngradeBanner";
import { createEmptyEntry, reconcileSessionSnapshot } from "../state/ledger";
import type { TrustDowngradeInfo } from "../types";

const SAMPLE_DOWNGRADE: TrustDowngradeInfo = {
  restricted: true,
  downgraded: true,
  strippedProjectRules: 2,
  clampedDefaultMode: "acceptEdits",
  clampedSessionMode: "auto",
  reason: "已忽略 2 條專案 permissions.allow 規則；已將專案預設模式 acceptEdits 降級為 default",
};

describe("TrustDowngradeBanner", () => {
  it("renders nothing when not downgraded or not restricted", () => {
    expect(renderToStaticMarkup(React.createElement(TrustDowngradeBanner, { downgrade: null }))).toBe("");
    expect(
      renderToStaticMarkup(
        React.createElement(TrustDowngradeBanner, {
          downgrade: { ...SAMPLE_DOWNGRADE, downgraded: false },
        })
      )
    ).toBe("");
    expect(
      renderToStaticMarkup(
        React.createElement(TrustDowngradeBanner, {
          downgrade: { ...SAMPLE_DOWNGRADE, restricted: false },
        })
      )
    ).toBe("");
  });

  it("renders the downgrade reason and CTA text when restricted and downgraded", () => {
    const html = renderToStaticMarkup(
      React.createElement(TrustDowngradeBanner, {
        downgrade: SAMPLE_DOWNGRADE,
        onOpenTrustModal: vi.fn(),
      })
    );
    expect(html).toContain("trust-downgrade-banner");
    expect(html).toContain("權限已降級");
    expect(html).toContain("permissions.allow");
    expect(html).toContain("acceptEdits");
    expect(html).toContain("信任工作區並啟用");
  });

  it("invokes onOpenTrustModal when clicked", () => {
    const onOpenTrustModal = vi.fn();
    const element = TrustDowngradeBanner({
      downgrade: SAMPLE_DOWNGRADE,
      onOpenTrustModal,
    });
    expect(element).not.toBeNull();
    const props = (element as React.ReactElement<{ onClick?: () => void }>).props;
    expect(typeof props.onClick).toBe("function");
    props.onClick?.();
    expect(onOpenTrustModal).toHaveBeenCalledTimes(1);
  });

  it("builds fallback summary when reason string is blank", () => {
    const summary = formatTrustDowngradeSummary({
      ...SAMPLE_DOWNGRADE,
      reason: "   ",
    });
    expect(summary).toContain("2 條專案 permissions.allow 規則");
    expect(summary).toContain("acceptEdits");
    expect(summary).toContain("auto");
  });

  it("reconciles trustDowngrade cleanly in ledger snapshots", () => {
    const prev = createEmptyEntry("p1", "s1");
    const updated = reconcileSessionSnapshot(
      prev,
      {
        projectId: "p1",
        sessionId: "s1",
        messages: [],
        running: false,
        mode: "default",
        modelNode: "",
        availableModels: [],
        trustDowngrade: SAMPLE_DOWNGRADE,
        usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
        subagents: [],
      },
      100,
      new Set()
    );
    expect(updated?.trustDowngrade).toEqual(SAMPLE_DOWNGRADE);

    const cleared = reconcileSessionSnapshot(
      updated ?? prev,
      {
        projectId: "p1",
        sessionId: "s1",
        messages: [],
        running: false,
        mode: "acceptEdits",
        modelNode: "",
        availableModels: [],
        trustDowngrade: null,
        usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
        subagents: [],
      },
      200,
      new Set()
    );
    expect(cleared?.trustDowngrade).toBeNull();
  });
});
