import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ArtifactCard, formatReviewBadge } from "../components/chat/ArtifactCard";
import {
  ArtifactDrawer,
  artifactRenderMode,
  buildExportDefaultPath,
  countPendingArtifactReviews,
} from "../components/chat/ArtifactDrawer";
import { TranscriptHistory } from "../components/chat/TranscriptSteps";
import {
  deleteArtifact,
  exportArtifact,
  getArtifact,
  listArtifacts,
  reviewArtifact,
} from "../api/artifacts";
import { applyHarnessWsFrame, HARNESS_WS_FRAME_TYPES } from "../hooks/harnessWsFrames";
import {
  createEmptyEntry,
  nextFenceTimestamp,
  reconcileSessionSnapshot,
  removeLedgerArtifact,
  upsertLedgerArtifact,
} from "../state/ledger";
import type { ArtifactDetailResponse, ArtifactSummary, WebMessage } from "../types";

function makeArtifact(overrides: Partial<ArtifactSummary> = {}): ArtifactSummary {
  return {
    id: "report-1",
    title: "Architecture Report",
    kind: "report",
    format: "markdown",
    ext: ".md",
    filename: "report-1.md",
    summary: "Summary of system modules.",
    version: 2,
    sha256: "abc123",
    sizeBytes: 2048,
    reviewState: "pending_review",
    reviewNote: "",
    createdAt: "2026-12-29T01:00:00Z",
    updatedAt: "2026-12-29T02:00:00Z",
    historyVersions: [1, 2],
    ...overrides,
  };
}

function makeDetail(
  artifact: ArtifactSummary,
  overrides: Partial<ArtifactDetailResponse> = {}
): ArtifactDetailResponse {
  return {
    artifact,
    version: artifact.version,
    content: "# Report\n\nHello **Penna**",
    isBinary: false,
    previewUrl: `/api/projects/p1/sessions/s1/artifacts/${artifact.id}/preview?version=${artifact.version}`,
    readOnly: false,
    ...overrides,
  };
}

function mockFetchJson(payload: unknown): ReturnType<typeof vi.fn> {
  const fn = vi.fn().mockResolvedValue({
    ok: true,
    status: 200,
    text: async () => JSON.stringify(payload),
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Artifact ledger reconciliation & WebSocket frames", () => {
  it("registers artifact_written and artifact_updated in HARNESS_WS_FRAME_TYPES", () => {
    expect(HARNESS_WS_FRAME_TYPES.has("artifact_written")).toBe(true);
    expect(HARNESS_WS_FRAME_TYPES.has("artifact_updated")).toBe(true);
  });

  it("upserts, updates review state, and deletes artifacts via WS frames and pure helpers", () => {
    const base = createEmptyEntry("p1", "s1");
    const artV1 = makeArtifact({ version: 1, historyVersions: [1] });

    const afterWrite = applyHarnessWsFrame(base, "s1", {
      type: "artifact_written",
      projectId: "p1",
      sessionId: "s1",
      artifact: artV1,
      created: true,
      pendingReviewCount: 1,
    });
    expect(afterWrite.artifacts).toHaveLength(1);
    expect(afterWrite.artifacts[0].version).toBe(1);
    expect(afterWrite.ephemeralEvents).toHaveLength(1);
    expect(afterWrite.ephemeralEvents[0].artifactEvent?.created).toBe(true);

    // Duplicate delivery for same artifact id + version is idempotent
    const afterDup = applyHarnessWsFrame(afterWrite, "s1", {
      type: "artifact_written",
      projectId: "p1",
      sessionId: "s1",
      artifact: artV1,
      created: true,
      pendingReviewCount: 1,
    });
    expect(afterDup.artifacts).toHaveLength(1);
    expect(afterDup.ephemeralEvents).toHaveLength(1);

    // Review state update updates both ledger list and inline ephemeral event
    const artApproved = makeArtifact({
      version: 1,
      historyVersions: [1],
      reviewState: "approved",
      reviewNote: "Looks good",
    });
    const afterReview = applyHarnessWsFrame(afterDup, "s1", {
      type: "artifact_updated",
      projectId: "p1",
      sessionId: "s1",
      artifactId: "report-1",
      action: "review_changed",
      artifact: artApproved,
      reviewState: "approved",
      reviewNote: "Looks good",
      exportPath: "",
      pendingReviewCount: 0,
    });
    expect(afterReview.artifacts[0].reviewState).toBe("approved");
    expect(afterReview.ephemeralEvents[0].artifactEvent?.artifact.reviewState).toBe("approved");

    // Partial review update without artifact object still updates reviewState
    const afterPartial = applyHarnessWsFrame(afterReview, "s1", {
      type: "artifact_updated",
      projectId: "p1",
      sessionId: "s1",
      artifactId: "report-1",
      action: "review_changed",
      artifact: null,
      reviewState: "changes_requested",
      reviewNote: "Fix heading",
      exportPath: "",
      pendingReviewCount: 1,
    });
    expect(afterPartial.artifacts[0].reviewState).toBe("changes_requested");
    expect(afterPartial.artifacts[0].reviewNote).toBe("Fix heading");

    // Deletion removes from both artifacts and ephemeralEvents
    const afterDelete = applyHarnessWsFrame(afterPartial, "s1", {
      type: "artifact_updated",
      projectId: "p1",
      sessionId: "s1",
      artifactId: "report-1",
      action: "deleted",
      artifact: null,
      reviewState: "none",
      reviewNote: "",
      exportPath: "",
      pendingReviewCount: 0,
    });
    expect(afterDelete.artifacts).toHaveLength(0);
    expect(afterDelete.ephemeralEvents).toHaveLength(0);

    // Pure helpers
    const upserted = upsertLedgerArtifact(base, artV1);
    expect(upserted.artifacts).toEqual([artV1]);
    expect(removeLedgerArtifact(upserted, "missing")).toBe(upserted);
    expect(removeLedgerArtifact(upserted, artV1.id).artifacts).toEqual([]);
  });

  it("preserves live artifact updates when a stale session snapshot arrives (entryFence)", () => {
    const staleRequestedAt = nextFenceTimestamp();
    const base = createEmptyEntry("p1", "s1");
    const liveArt = makeArtifact({ id: "live-1", title: "Live Artifact" });

    // WS frame arrives after snapshot request started, advancing entryFence.
    const withLive = applyHarnessWsFrame(base, "s1", {
      type: "artifact_written",
      projectId: "p1",
      sessionId: "s1",
      artifact: liveArt,
      created: true,
      pendingReviewCount: 1,
    });
    expect(withLive.entryFence).toBeGreaterThan(staleRequestedAt);

    // Stale REST snapshot with empty artifacts must NOT clobber liveArt.
    const afterStale = reconcileSessionSnapshot(
      withLive,
      {
        projectId: "p1",
        sessionId: "s1",
        messages: [],
        running: false,
        mode: "default",
        modelNode: "lead",
        availableModels: ["lead"],
        usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
        subagents: [],
        artifacts: [],
      },
      staleRequestedAt,
      new Set()
    );
    expect(afterStale?.artifacts).toEqual([liveArt]);

    // Fresh snapshot replaces artifacts normally.
    const freshArt = makeArtifact({ id: "fresh-1", title: "Fresh Artifact" });
    const afterFresh = reconcileSessionSnapshot(
      withLive,
      {
        projectId: "p1",
        sessionId: "s1",
        messages: [],
        running: false,
        mode: "default",
        modelNode: "lead",
        availableModels: ["lead"],
        usage: { promptTokens: 0, completionTokens: 0, cachedTokens: 0 },
        subagents: [],
        artifacts: [freshArt],
      },
      nextFenceTimestamp(),
      new Set()
    );
    expect(afterFresh?.artifacts).toEqual([freshArt]);
  });
});

describe("ArtifactCard", () => {
  it("renders title, version, kind/format, summary, and review badges", () => {
    expect(formatReviewBadge("none")).toBeNull();
    expect(formatReviewBadge("pending_review")?.label).toBe("待審閱");
    expect(formatReviewBadge("approved")?.label).toBe("已核准");
    expect(formatReviewBadge("changes_requested")?.label).toBe("需修改");

    const art = makeArtifact({ reviewState: "pending_review" });
    const html = renderToStaticMarkup(
      React.createElement(ArtifactCard, {
        artifact: art,
        created: true,
        onOpenArtifact: vi.fn(),
      })
    );
    expect(html).toContain("Architecture Report");
    expect(html).toContain("report-1");
    expect(html).toContain("v2");
    expect(html).toContain("report / markdown");
    expect(html).toContain("待審閱");
    expect(html).toContain("已建立");
    expect(html).toContain("Summary of system modules.");
  });

  it("invokes onOpenArtifact with artifact id when rendered inside TranscriptHistory", () => {
    const onOpenArtifact = vi.fn();
    const art = makeArtifact({ id: "chart-9", title: "Latency Chart", reviewState: "approved" });
    const messages: WebMessage[] = [
      {
        slotId: "s1:artifact:chart-9:v2",
        role: "system",
        eventKind: "artifact",
        content: "",
        artifactEvent: { artifact: art, created: false },
      },
    ];
    const html = renderToStaticMarkup(
      React.createElement(TranscriptHistory, {
        messages,
        modelNode: "lead",
        onOpenLightbox: vi.fn(),
        onOpenArtifact,
      })
    );
    expect(html).toContain("Latency Chart");
    expect(html).toContain("已核准");
    expect(html).toContain("已更新");

    // Direct callback invocation check on ArtifactCard memo component
    const CardRender = (ArtifactCard as unknown as { type: (p: unknown) => React.ReactElement }).type;
    const el = CardRender({ artifact: art, onOpenArtifact }) as React.ReactElement<{
      onClick: () => void;
    }>;
    el.props.onClick();
    expect(onOpenArtifact).toHaveBeenCalledWith("chart-9");
  });
});

describe("ArtifactDrawer rendering & safety invariants", () => {
  it("maps formats to safe render modes and builds default export paths", () => {
    expect(artifactRenderMode("markdown", false)).toBe("markdown");
    expect(artifactRenderMode("html", false)).toBe("sandbox_frame");
    expect(artifactRenderMode("svg", false)).toBe("sandbox_frame");
    expect(artifactRenderMode("png", true)).toBe("image");
    expect(artifactRenderMode("webp", true)).toBe("image");
    expect(artifactRenderMode("jpg", true)).toBe("image");
    expect(artifactRenderMode("json", false)).toBe("code");
    expect(artifactRenderMode("bin", true)).toBe("binary");

    expect(buildExportDefaultPath(makeArtifact({ id: "doc", ext: ".md" }))).toBe("doc.md");
    expect(buildExportDefaultPath(makeArtifact({ id: "doc", ext: "html" }))).toBe("doc.html");
    expect(
      countPendingArtifactReviews([
        makeArtifact({ id: "a", reviewState: "pending_review" }),
        makeArtifact({ id: "b", reviewState: "approved" }),
        makeArtifact({ id: "c", reviewState: "pending_review" }),
      ])
    ).toBe(2);
  });

  it("renders nothing when closed", () => {
    const html = renderToStaticMarkup(
      React.createElement(ArtifactDrawer, {
        open: false,
        projectId: "p1",
        sessionId: "s1",
        artifacts: [makeArtifact()],
        selectedId: "report-1",
        onSelectArtifact: vi.fn(),
        onClose: vi.fn(),
      })
    );
    expect(html).toBe("");
  });

  it("renders Markdown content with version dropdown", () => {
    const art = makeArtifact({ format: "markdown", historyVersions: [1, 2, 3], version: 3 });
    const html = renderToStaticMarkup(
      React.createElement(ArtifactDrawer, {
        open: true,
        projectId: "p1",
        sessionId: "s1",
        artifacts: [art],
        selectedId: art.id,
        initialDetail: makeDetail(art, { content: "# Heading\n\nBody **bold**" }),
        onSelectArtifact: vi.fn(),
        onClose: vi.fn(),
      })
    );
    expect(html).toContain("<h1>Heading</h1>");
    expect(html).toContain("<strong>bold</strong>");
    expect(html).toContain("<option value=\"3\" selected=\"\">v3</option>");
    expect(html).toContain("<option value=\"2\">v2</option>");
    expect(html).toContain("<option value=\"1\">v1</option>");
  });

  it("renders HTML and SVG strictly inside sandbox='allow-scripts' iframe without allow-same-origin", () => {
    for (const fmt of ["html", "svg"] as const) {
      const ext = fmt === "html" ? ".html" : ".svg";
      const art = makeArtifact({
        id: `preview-${fmt}`,
        title: `Preview ${fmt.toUpperCase()}`,
        format: fmt,
        ext,
        filename: `preview-${fmt}${ext}`,
      });
      const detail = makeDetail(art, { content: `<${fmt}>ok</${fmt}>` });
      const html = renderToStaticMarkup(
        React.createElement(ArtifactDrawer, {
          open: true,
          projectId: "p1",
          sessionId: "s1",
          artifacts: [art],
          selectedId: art.id,
          initialDetail: detail,
          onSelectArtifact: vi.fn(),
          onClose: vi.fn(),
        })
      );
      expect(html).toContain("<iframe");
      expect(html).toContain('sandbox="allow-scripts"');
      expect(html).toContain('referrerPolicy="no-referrer"');
      expect(html).not.toContain("allow-same-origin");
      expect(html).toContain(detail.previewUrl);
      expect(html).toContain("原始碼");
    }
  });

  it("renders raster images via img tag and code via pre/code block", () => {
    const imgArt = makeArtifact({
      id: "img-1",
      title: "Diagram PNG",
      format: "png",
      ext: ".png",
      filename: "diagram.png",
    });
    const imgDetail = makeDetail(imgArt, { content: null, isBinary: true });
    const imgHtml = renderToStaticMarkup(
      React.createElement(ArtifactDrawer, {
        open: true,
        projectId: "p1",
        sessionId: "s1",
        artifacts: [imgArt],
        selectedId: imgArt.id,
        initialDetail: imgDetail,
        onSelectArtifact: vi.fn(),
        onClose: vi.fn(),
      })
    );
    expect(imgHtml).toContain("<img");
    expect(imgHtml).toContain(`src="${imgDetail.previewUrl}"`);
    expect(imgHtml).toContain('alt="Diagram PNG"');

    const jsonArt = makeArtifact({
      id: "cfg-1",
      title: "Config JSON",
      format: "json",
      ext: ".json",
      filename: "cfg.json",
    });
    const jsonHtml = renderToStaticMarkup(
      React.createElement(ArtifactDrawer, {
        open: true,
        projectId: "p1",
        sessionId: "s1",
        artifacts: [jsonArt],
        selectedId: jsonArt.id,
        initialDetail: makeDetail(jsonArt, { content: '{"ok":true}' }),
        onSelectArtifact: vi.fn(),
        onClose: vi.fn(),
      })
    );
    expect(jsonHtml).toContain("artifact-code-wrap");
    expect(jsonHtml).toContain("ok");
  });

  it("disables Approve, Feedback, Export, and Delete buttons when readOnly is true", () => {
    const art = makeArtifact();
    const html = renderToStaticMarkup(
      React.createElement(ArtifactDrawer, {
        open: true,
        projectId: "p1",
        sessionId: "s1",
        artifacts: [art],
        selectedId: art.id,
        initialDetail: makeDetail(art, { readOnly: true }),
        readOnly: true,
        onSelectArtifact: vi.fn(),
        onClose: vi.fn(),
      })
    );
    expect(html).toContain("唯讀模式");
    expect(html).toContain("Session 控制鎖");
    for (const label of ["核准", "回饋", "匯出", "刪除"]) {
      const idx = html.indexOf(`>${label}</span>`);
      expect(idx).toBeGreaterThan(-1);
      const btnStart = html.lastIndexOf("<button", idx);
      const btnTag = html.slice(btnStart, idx);
      expect(btnTag).toContain("disabled");
    }
  });
});

describe("Artifact REST API client", () => {
  it("calls list, get, review, export, and delete endpoints with expected contracts", async () => {
    const art = makeArtifact();

    const listFetch = mockFetchJson({ artifacts: [art], pendingReviewCount: 1, readOnly: false });
    const listRes = await listArtifacts("proj/a", "sess 1");
    expect(listRes.artifacts).toHaveLength(1);
    expect(listFetch).toHaveBeenCalledWith(
      "/api/projects/proj%2Fa/sessions/sess%201/artifacts",
      expect.any(Object)
    );

    const getFetch = mockFetchJson(makeDetail(art, { version: 1 }));
    const getRes = await getArtifact("p1", "s1", "report-1", 1);
    expect(getRes.version).toBe(1);
    expect(getFetch).toHaveBeenCalledWith(
      "/api/projects/p1/sessions/s1/artifacts/report-1?version=1",
      expect.any(Object)
    );

    const revFetch = mockFetchJson({
      artifact: { ...art, reviewState: "changes_requested", reviewNote: "Revise" },
      pendingReviewCount: 1,
      feedbackQueued: true,
    });
    const revRes = await reviewArtifact("p1", "s1", "report-1", {
      state: "changes_requested",
      note: "Revise",
      enqueueFeedback: true,
    });
    expect(revRes.feedbackQueued).toBe(true);
    const revCall = revFetch.mock.calls[0];
    expect(revCall[0]).toBe("/api/projects/p1/sessions/s1/artifacts/report-1/review");
    expect(JSON.parse(String(revCall[1]?.body))).toEqual({
      state: "changes_requested",
      note: "Revise",
      enqueueFeedback: true,
    });

    const expFetch = mockFetchJson({ artifact: art, exportPath: "docs/report.md" });
    const expRes = await exportArtifact("p1", "s1", "report-1", {
      path: "docs/report.md",
      overwrite: true,
    });
    expect(expRes.exportPath).toBe("docs/report.md");
    const expCall = expFetch.mock.calls[0];
    expect(expCall[0]).toBe("/api/projects/p1/sessions/s1/artifacts/report-1/export");
    expect(JSON.parse(String(expCall[1]?.body))).toEqual({
      path: "docs/report.md",
      overwrite: true,
    });

    const delFetch = mockFetchJson({ deletedId: "report-1", pendingReviewCount: 0 });
    const delRes = await deleteArtifact("p1", "s1", "report-1");
    expect(delRes.deletedId).toBe("report-1");
    expect(delFetch.mock.calls[0][0]).toBe("/api/projects/p1/sessions/s1/artifacts/report-1");
    expect(delFetch.mock.calls[0][1]?.method).toBe("DELETE");
  });
});
