/** Slash command/skill catalog hot-reload cache and `@` mention workspace file index for ChatComposer. */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../../api/client";
import type { SlashCatalogPayload } from "../../types";
import {
  computeSlashItems,
  fetchWorkspaceFilePaths,
  filterMentions,
  type MentionMatch,
  type SlashMatch,
} from "./ComposerMenus";

export interface UseComposerCatalogsOptions {
  projectId: string | undefined;
  sessionId: string;
  running: boolean;
  slashCatalogVersion: number;
  liveSlashCatalog: SlashCatalogPayload | undefined;
  slashMatch: SlashMatch | null;
  mentionMatch: MentionMatch | null;
}

export function useComposerCatalogs({
  projectId,
  sessionId,
  running,
  slashCatalogVersion,
  liveSlashCatalog,
  slashMatch,
  mentionMatch,
}: UseComposerCatalogsOptions) {
  const [workspaceFilesCache, setWorkspaceFilesCache] = useState<Record<string, string[]>>({});
  const [loadingWorkspaceFiles, setLoadingWorkspaceFiles] = useState(false);
  const [mentionIdx, setMentionIdx] = useState(0);
  const mentionOptionRefs = useRef<(HTMLButtonElement | null)[]>([]);

  const [slashCatalogCache, setSlashCatalogCache] = useState<Record<string, SlashCatalogPayload>>(
    {}
  );
  const slashCatalogCacheRef = useRef(slashCatalogCache);
  slashCatalogCacheRef.current = slashCatalogCache;
  const slashVersionByProjectRef = useRef<Record<string, number>>({});
  const slashLastFetchedAtRef = useRef<Record<string, number>>({});
  const prevSlashOpenRef = useRef(false);
  const prevRunningRef = useRef(running);
  const slashReqSeqRef = useRef(0);
  const [loadingSlashCatalog, setLoadingSlashCatalog] = useState(false);
  const [slashFetchError, setSlashFetchError] = useState("");
  const [slashIdx, setSlashIdx] = useState(0);
  const slashOptionRefs = useRef<(HTMLButtonElement | null)[]>([]);

  const loadSlashCatalog = useCallback(
    async (pid: string, force = false, minIntervalMs = 0) => {
      if (!pid) return;
      const cached = slashCatalogCacheRef.current[pid];
      const cachedVer = slashVersionByProjectRef.current[pid];
      const lastAt = slashLastFetchedAtRef.current[pid] ?? 0;
      const now = Date.now();
      if (!force && cached && cachedVer === slashCatalogVersion) return;
      if (force && minIntervalMs > 0 && cached && now - lastAt < minIntervalMs) return;
      const reqId = slashReqSeqRef.current + 1;
      slashReqSeqRef.current = reqId;
      slashLastFetchedAtRef.current[pid] = now;
      if (!cached || minIntervalMs === 0) setLoadingSlashCatalog(true);
      try {
        const payload = await api.getSlashCatalog(pid, sessionId || undefined);
        if (reqId !== slashReqSeqRef.current) return;
        slashVersionByProjectRef.current[pid] = slashCatalogVersion;
        slashLastFetchedAtRef.current[pid] = Date.now();
        setSlashFetchError("");
        setSlashCatalogCache((prev) => ({ ...prev, [pid]: payload }));
      } catch (err) {
        if (reqId === slashReqSeqRef.current) {
          setSlashFetchError(
            err instanceof Error ? err.message : "無法載入 Slash 指令與 Skills 清單"
          );
        }
      } finally {
        if (reqId === slashReqSeqRef.current) setLoadingSlashCatalog(false);
      }
    },
    [sessionId, slashCatalogVersion]
  );

  useEffect(() => {
    if (!liveSlashCatalog || !liveSlashCatalog.projectId) return;
    const pid = liveSlashCatalog.projectId;
    slashVersionByProjectRef.current[pid] = slashCatalogVersion;
    slashLastFetchedAtRef.current[pid] = Date.now();
    setSlashFetchError("");
    setSlashCatalogCache((prev) => ({ ...prev, [pid]: liveSlashCatalog }));
  }, [liveSlashCatalog, slashCatalogVersion]);

  useEffect(() => {
    if (!projectId) return;
    void loadSlashCatalog(projectId, false);
  }, [projectId, slashCatalogVersion, loadSlashCatalog]);

  // Automatic Skills hot-reload: revalidate whenever `/` opens, a turn completes,
  // or the browser tab regains focus after external edits.
  useEffect(() => {
    const isOpen = Boolean(slashMatch);
    const wasOpen = prevSlashOpenRef.current;
    prevSlashOpenRef.current = isOpen;
    if (isOpen && !wasOpen && projectId) void loadSlashCatalog(projectId, true, 0);
  }, [slashMatch, projectId, loadSlashCatalog]);

  useEffect(() => {
    const wasRunning = prevRunningRef.current;
    prevRunningRef.current = running;
    if (wasRunning && !running && projectId) void loadSlashCatalog(projectId, true, 0);
  }, [running, projectId, loadSlashCatalog]);

  useEffect(() => {
    if (!projectId) return;
    const onFocus = () => void loadSlashCatalog(projectId, true, 800);
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [projectId, loadSlashCatalog]);

  const loadWorkspaceFiles = useCallback(
    async (pid: string) => {
      if (!pid || workspaceFilesCache[pid] || loadingWorkspaceFiles) return;
      setLoadingWorkspaceFiles(true);
      try {
        const collected = await fetchWorkspaceFilePaths(pid);
        setWorkspaceFilesCache((prev) => ({ ...prev, [pid]: collected }));
      } finally {
        setLoadingWorkspaceFiles(false);
      }
    },
    [loadingWorkspaceFiles, workspaceFilesCache]
  );

  const hasCachedSlashCatalog = useCallback(
    (pid: string) => Boolean(slashCatalogCacheRef.current[pid]),
    []
  );

  const activeSlashCatalog = projectId ? slashCatalogCache[projectId] : undefined;

  const { visibleSkills, visibleCommands, flatSlashItems } = useMemo(
    () => computeSlashItems(slashMatch, activeSlashCatalog),
    [slashMatch, activeSlashCatalog]
  );

  const safeSlashIdx =
    flatSlashItems.length > 0 ? Math.min(slashIdx, flatSlashItems.length - 1) : 0;
  const activeSlashOptionId =
    slashMatch && flatSlashItems.length > 0 ? `chat-slash-opt-${safeSlashIdx}` : undefined;

  useEffect(() => {
    if (flatSlashItems.length === 0) {
      if (slashIdx !== 0) setSlashIdx(0);
    } else if (slashIdx >= flatSlashItems.length) {
      setSlashIdx(flatSlashItems.length - 1);
    }
  }, [flatSlashItems.length, slashIdx]);

  useEffect(() => {
    if (!slashMatch || flatSlashItems.length === 0) return;
    slashOptionRefs.current[safeSlashIdx]?.scrollIntoView({ block: "nearest" });
  }, [slashMatch, safeSlashIdx, flatSlashItems.length]);

  const filteredMentions = useMemo(
    () => filterMentions(mentionMatch, projectId ? workspaceFilesCache[projectId] ?? [] : []),
    [mentionMatch, projectId, workspaceFilesCache]
  );

  const safeMentionIdx =
    filteredMentions.length > 0 ? Math.min(mentionIdx, filteredMentions.length - 1) : 0;
  const activeMentionOptionId =
    mentionMatch && filteredMentions.length > 0
      ? `chat-mention-opt-${safeMentionIdx}`
      : undefined;

  useEffect(() => {
    if (filteredMentions.length === 0) {
      if (mentionIdx !== 0) setMentionIdx(0);
    } else if (mentionIdx >= filteredMentions.length) {
      setMentionIdx(filteredMentions.length - 1);
    }
  }, [filteredMentions.length, mentionIdx]);

  useEffect(() => {
    if (!mentionMatch || filteredMentions.length === 0) return;
    mentionOptionRefs.current[safeMentionIdx]?.scrollIntoView({ block: "nearest" });
  }, [mentionMatch, safeMentionIdx, filteredMentions.length]);

  return {
    loadingWorkspaceFiles,
    mentionIdx,
    setMentionIdx,
    mentionOptionRefs,
    filteredMentions,
    safeMentionIdx,
    activeMentionOptionId,
    activeSlashCatalog,
    loadingSlashCatalog,
    slashFetchError,
    slashIdx,
    setSlashIdx,
    slashOptionRefs,
    visibleSkills,
    visibleCommands,
    flatSlashItems,
    safeSlashIdx,
    activeSlashOptionId,
    loadSlashCatalog,
    loadWorkspaceFiles,
    hasCachedSlashCatalog,
  };
}
