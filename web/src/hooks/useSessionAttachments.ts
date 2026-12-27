/** Per-session pending attachment upload queue, workspace file references, and error state. */

import type React from "react";
import { useCallback, useState } from "react";
import { api } from "../api/client";
import { isRasterImagePath } from "../api/imagePrep";
import type { PendingAttachment } from "../state/ledger";
import type { ViewTab } from "../types";

export interface UseSessionAttachmentsOptions {
  activeProjectRef: React.MutableRefObject<string>;
  activeSessionRef: React.MutableRefObject<string>;
  setActiveTab: React.Dispatch<React.SetStateAction<ViewTab>>;
  notify: (text: string, isError?: boolean) => void;
}

export function useSessionAttachments({
  activeProjectRef,
  activeSessionRef,
  setActiveTab,
  notify,
}: UseSessionAttachmentsOptions) {
  const [pendingAttachmentsBySession, setPendingAttachmentsBySession] = useState<
    Record<string, PendingAttachment[]>
  >({});
  const [attachmentErrorBySession, setAttachmentErrorBySession] = useState<
    Record<string, string>
  >({});

  const handleAddFiles = useCallback(
    (files: File[]) => {
      const pid = activeProjectRef.current;
      const sid = activeSessionRef.current;
      if (!pid || !sid || files.length === 0) return;
      setAttachmentErrorBySession((prev) => ({ ...prev, [sid]: "" }));

      for (const file of files) {
        const localId = `att-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const isImg = file.type.startsWith("image/") || isRasterImagePath(file.name || "");
        const previewUrl = isImg ? URL.createObjectURL(file) : undefined;
        const placeholder: PendingAttachment = {
          localId,
          kind: isImg ? "image" : "file",
          name: file.name || (isImg ? "clipboard.png" : "upload.bin"),
          mediaType: file.type || "application/octet-stream",
          byteSize: file.size,
          previewUrl,
          uploading: true,
        };
        setPendingAttachmentsBySession((prev) => ({
          ...prev,
          [sid]: [...(prev[sid] ?? []), placeholder],
        }));

        void (async () => {
          try {
            const uploaded = await api.uploadAttachment(pid, sid, file, file.name);
            setPendingAttachmentsBySession((prev) => ({
              ...prev,
              [sid]: (prev[sid] ?? []).map((item) =>
                item.localId === localId
                  ? {
                      ...item,
                      kind: uploaded.kind,
                      name: uploaded.name,
                      mediaType: uploaded.mediaType,
                      byteSize: uploaded.byteSize,
                      width: uploaded.width,
                      height: uploaded.height,
                      url: uploaded.url,
                      attachmentId: uploaded.id,
                      uploading: false,
                    }
                  : item
              ),
            }));
            if (previewUrl) URL.revokeObjectURL(previewUrl);
          } catch (err) {
            const msg = err instanceof Error ? err.message : "附件上傳失敗";
            if (previewUrl) URL.revokeObjectURL(previewUrl);
            setPendingAttachmentsBySession((prev) => ({
              ...prev,
              [sid]: (prev[sid] ?? []).filter((item) => item.localId !== localId),
            }));
            setAttachmentErrorBySession((prev) => ({ ...prev, [sid]: msg }));
            notify(msg, true);
          }
        })();
      }
    },
    [activeProjectRef, activeSessionRef, notify]
  );

  const handleAddWorkspaceFile = useCallback(
    (workspacePath: string, switchToChat = false) => {
      const pid = activeProjectRef.current;
      const sid = activeSessionRef.current;
      if (!pid || !sid || !workspacePath.trim()) return;
      const rel = workspacePath.trim();
      const isImg = isRasterImagePath(rel);
      const name = rel.split("/").pop() || rel;
      setAttachmentErrorBySession((prev) => ({ ...prev, [sid]: "" }));
      setPendingAttachmentsBySession((prev) => {
        const cur = prev[sid] ?? [];
        if (cur.some((a) => a.workspacePath === rel)) return prev;
        return {
          ...prev,
          [sid]: [
            ...cur,
            {
              localId: `ws-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
              kind: isImg ? "image" : "file",
              name,
              mediaType: isImg ? "image/*" : "application/octet-stream",
              byteSize: 0,
              workspacePath: rel,
              previewUrl: isImg ? api.previewUrl(pid, rel) : undefined,
              uploading: false,
            },
          ],
        };
      });
      if (switchToChat) {
        setActiveTab("chat");
        notify(`已附加 ${rel} 至對話`);
      }
    },
    [activeProjectRef, activeSessionRef, notify, setActiveTab]
  );

  const handleRemoveAttachment = useCallback(
    (localId: string) => {
      const sid = activeSessionRef.current;
      if (!sid) return;
      setPendingAttachmentsBySession((prev) => {
        const cur = prev[sid] ?? [];
        const removed = cur.find((a) => a.localId === localId);
        if (removed?.previewUrl && removed.previewUrl.startsWith("blob:")) {
          URL.revokeObjectURL(removed.previewUrl);
        }
        return { ...prev, [sid]: cur.filter((a) => a.localId !== localId) };
      });
    },
    [activeSessionRef]
  );

  const handleClearAttachmentError = useCallback(() => {
    const sid = activeSessionRef.current;
    if (!sid) return;
    setAttachmentErrorBySession((prev) => ({ ...prev, [sid]: "" }));
  }, [activeSessionRef]);

  return {
    pendingAttachmentsBySession,
    setPendingAttachmentsBySession,
    attachmentErrorBySession,
    setAttachmentErrorBySession,
    handleAddFiles,
    handleAddWorkspaceFile,
    handleRemoveAttachment,
    handleClearAttachmentError,
  };
}
