import { AGENT_API_URL } from "@/lib/constants";

export interface ChunkDetail {
  chunk_uid: string;
  doc_title: string;
  section_title: string | null;
  parent_content: string | null;
  child_content: string;
  char_start: number;
  char_end: number;
  raw_content: string;
  highlight_verified: boolean;
}

export async function fetchChunkDetail(chunkId: string, signal?: AbortSignal): Promise<ChunkDetail | null> {
  const response = await fetch(`${AGENT_API_URL}/api/kb/chunks/${encodeURIComponent(chunkId)}`, {
    method: "GET",
    headers: { Accept: "application/json" },
    signal,
  });
  if (response.status === 404) return null;
  if (!response.ok) {
    throw new Error(`原文拉取失败 HTTP ${response.status}`);
  }
  return (await response.json()) as ChunkDetail;
}

export async function fetchRecentThreads(limit = 30, signal?: AbortSignal): Promise<unknown[]> {
  const response = await fetch(`${AGENT_API_URL}/api/threads?limit=${limit}`, {
    method: "GET",
    headers: { Accept: "application/json" },
    signal,
  });
  if (!response.ok) {
    throw new Error(`会话列表拉取失败 HTTP ${response.status}`);
  }
  const body = (await response.json()) as { threads?: unknown[] };
  return body.threads ?? [];
}
