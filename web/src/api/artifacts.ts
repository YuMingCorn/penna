/** Typed REST client helpers for Session Artifacts API endpoints. */

import type {
  ArtifactDeleteResponse,
  ArtifactDetailResponse,
  ArtifactExportResponse,
  ArtifactListResponse,
  ArtifactReviewResponse,
  ArtifactReviewState,
} from "../types";
import { requestJson } from "./client";

function artifactsBaseUrl(projectId: string, sessionId: string): string {
  return `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(
    sessionId
  )}/artifacts`;
}

export function artifactPreviewUrl(
  projectId: string,
  sessionId: string,
  artifactId: string,
  version?: number
): string {
  const base = `${artifactsBaseUrl(projectId, sessionId)}/${encodeURIComponent(
    artifactId
  )}/preview`;
  return typeof version === "number" ? `${base}?version=${encodeURIComponent(String(version))}` : base;
}

export function listArtifacts(
  projectId: string,
  sessionId: string
): Promise<ArtifactListResponse> {
  return requestJson<ArtifactListResponse>(artifactsBaseUrl(projectId, sessionId));
}

export function getArtifact(
  projectId: string,
  sessionId: string,
  artifactId: string,
  version?: number
): Promise<ArtifactDetailResponse> {
  const base = `${artifactsBaseUrl(projectId, sessionId)}/${encodeURIComponent(artifactId)}`;
  const url =
    typeof version === "number" ? `${base}?version=${encodeURIComponent(String(version))}` : base;
  return requestJson<ArtifactDetailResponse>(url);
}

export function reviewArtifact(
  projectId: string,
  sessionId: string,
  artifactId: string,
  payload: { state: ArtifactReviewState; note?: string; enqueueFeedback?: boolean }
): Promise<ArtifactReviewResponse> {
  return requestJson<ArtifactReviewResponse>(
    `${artifactsBaseUrl(projectId, sessionId)}/${encodeURIComponent(artifactId)}/review`,
    {
      method: "POST",
      body: JSON.stringify({
        state: payload.state,
        note: payload.note ?? "",
        enqueueFeedback: Boolean(payload.enqueueFeedback),
      }),
    }
  );
}

export function exportArtifact(
  projectId: string,
  sessionId: string,
  artifactId: string,
  payload: { path: string; overwrite?: boolean }
): Promise<ArtifactExportResponse> {
  return requestJson<ArtifactExportResponse>(
    `${artifactsBaseUrl(projectId, sessionId)}/${encodeURIComponent(artifactId)}/export`,
    {
      method: "POST",
      body: JSON.stringify({
        path: payload.path,
        overwrite: Boolean(payload.overwrite),
      }),
    }
  );
}

export function deleteArtifact(
  projectId: string,
  sessionId: string,
  artifactId: string
): Promise<ArtifactDeleteResponse> {
  return requestJson<ArtifactDeleteResponse>(
    `${artifactsBaseUrl(projectId, sessionId)}/${encodeURIComponent(artifactId)}`,
    { method: "DELETE" }
  );
}
