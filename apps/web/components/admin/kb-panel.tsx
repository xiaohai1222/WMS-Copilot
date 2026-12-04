"use client";

import { useCallback, useEffect, useState } from "react";
import {
  adminGetKbDoc,
  adminListKbDocs,
  adminPutKbDoc,
  adminReindexKb,
} from "@/lib/api";
import type { KbDocMeta } from "@/lib/types";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { cn } from "@/lib/utils";

export function KbPanel() {
  const [docs, setDocs] = useState<KbDocMeta[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [content, setContent] = useState("");
  const [saving, setSaving] = useState(false);
  const [reindexing, setReindexing] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [newFilename, setNewFilename] = useState("");

  const reload = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setDocs(await adminListKbDocs());
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    queueMicrotask(() => {
      if (!cancelled) void reload();
    });
    return () => {
      cancelled = true;
    };
  }, [reload]);

  async function openDoc(filename: string) {
    setSelected(filename);
    setFeedback(null);
    setError(null);
    try {
      const doc = await adminGetKbDoc(filename);
      setContent(doc.content);
    } catch (err) {
      setError(err instanceof Error ? err.message : "文档拉取失败");
      setContent("");
    }
  }

  async function saveDoc() {
    if (!selected) return;
    setSaving(true);
    setError(null);
    try {
      const result = await adminPutKbDoc(selected, content);
      setFeedback(`已保存 ${result.filename}（${result.size_bytes} 字节）`);
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存失败");
    } finally {
      setSaving(false);
    }
  }

  async function createDoc() {
    const raw = newFilename.trim();
    if (!raw) return;
    const filename = raw.endsWith(".md") ? raw : `${raw}.md`;
    if (filename.includes("/") || filename.includes("\\") || filename.includes("..")) {
      setError("文件名仅允许单层 .md 名称");
      return;
    }
    setError(null);
    try {
      await adminPutKbDoc(filename, `# ${filename.replace(/\.md$/, "")}\n\n`);
      setNewFilename("");
      await reload();
      await openDoc(filename);
      setFeedback(`已新建 ${filename}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : "新建失败");
    }
  }

  async function reindex() {
    setReindexing(true);
    setError(null);
    setFeedback(null);
    try {
      const result = await adminReindexKb();
      setFeedback(`重新入库完成：${result.doc_count} 篇文档 / ${result.chunk_count} 个分块`);
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "重新入库失败");
    } finally {
      setReindexing(false);
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="flex flex-wrap items-center justify-between gap-2 border-b border-line px-5 py-3">
        <div>
          <h2 className="text-sm font-semibold text-ink">知识库管理</h2>
          <p className="mt-0.5 text-xs text-muted">编辑 data/kb_docs 文档并触发重新切片入库</p>
        </div>
        <Button type="button" size="sm" disabled={reindexing} onClick={() => void reindex()}>
          {reindexing ? "入库中…" : "一键重新切片入库"}
        </Button>
      </header>

      <div className="flex min-h-0 flex-1">
        <aside className="thin-scroll w-[280px] shrink-0 overflow-y-auto border-r border-line p-3">
          <div className="mb-3 flex gap-1">
            <Input
              placeholder="新建文件名.md"
              value={newFilename}
              onChange={(e) => setNewFilename(e.target.value)}
            />
            <Button type="button" size="sm" variant="outline" onClick={() => void createDoc()}>
              新建
            </Button>
          </div>
          {loading ? <p className="text-xs text-muted">加载中…</p> : null}
          <div className="space-y-0.5">
            {docs.map((doc) => (
              <button
                key={doc.filename}
                type="button"
                onClick={() => void openDoc(doc.filename)}
                className={cn(
                  "w-full rounded-lg px-2.5 py-2 text-left hover:bg-fill",
                  selected === doc.filename && "bg-fill",
                )}
              >
                <span className="block truncate text-[13px] text-ink">{doc.title || doc.filename}</span>
                <span className="mt-0.5 block truncate text-[11px] text-faint">
                  {doc.filename} · {doc.chunk_count} 块
                </span>
                <span className="block text-[10px] text-muted">
                  {new Date(doc.updated_at).toLocaleString("zh-CN")}
                </span>
              </button>
            ))}
          </div>
        </aside>

        <div className="flex min-h-0 min-w-0 flex-1 flex-col p-4">
          {error ? <p className="mb-2 text-xs text-over">{error}</p> : null}
          {feedback ? <p className="mb-2 text-xs text-ink-2">{feedback}</p> : null}
          {selected ? (
            <>
              <div className="mb-2 flex items-center justify-between gap-2">
                <p className="truncate font-mono text-xs text-muted">{selected}</p>
                <Button type="button" size="sm" disabled={saving} onClick={() => void saveDoc()}>
                  {saving ? "保存中…" : "保存"}
                </Button>
              </div>
              <Textarea
                className="min-h-0 flex-1 font-mono text-[12.5px] leading-relaxed"
                value={content}
                onChange={(e) => setContent(e.target.value)}
              />
            </>
          ) : (
            <div className="flex h-full items-center justify-center text-sm text-muted">
              选择左侧文档开始编辑
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
