"use client";

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { adminGetSettings, adminPatchSettings } from "@/lib/api";
import type { AdminSettings } from "@/lib/types";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

const RETRIEVAL_MODES: AdminSettings["default_retrieval_mode"][] = [
  "vector_only",
  "hybrid",
  "hybrid_rerank",
];

const TEMPERATURE_MIN = 0;
const TEMPERATURE_MAX = 2;
const LLM_TIMEOUT_MIN = 5;
const LLM_TIMEOUT_MAX = 300;
const REQUEST_TIMEOUT_MIN = 10;
const REQUEST_TIMEOUT_MAX = 600;

function parseDecimal(raw: string, fallback: number): number {
  const value = Number.parseFloat(raw);
  return Number.isFinite(value) ? value : fallback;
}

function validateSettings(settings: AdminSettings): string | null {
  if (!settings.llm_model.trim()) return "模型名不能为空";
  if (
    !Number.isFinite(settings.llm_temperature) ||
    settings.llm_temperature < TEMPERATURE_MIN ||
    settings.llm_temperature > TEMPERATURE_MAX
  ) {
    return `温度须在 ${TEMPERATURE_MIN}–${TEMPERATURE_MAX} 之间`;
  }
  if (
    !Number.isFinite(settings.llm_timeout_seconds) ||
    settings.llm_timeout_seconds < LLM_TIMEOUT_MIN ||
    settings.llm_timeout_seconds > LLM_TIMEOUT_MAX
  ) {
    return `LLM 超时须在 ${LLM_TIMEOUT_MIN}–${LLM_TIMEOUT_MAX} 秒之间`;
  }
  if (
    !Number.isFinite(settings.request_timeout_seconds) ||
    settings.request_timeout_seconds < REQUEST_TIMEOUT_MIN ||
    settings.request_timeout_seconds > REQUEST_TIMEOUT_MAX
  ) {
    return `请求超时须在 ${REQUEST_TIMEOUT_MIN}–${REQUEST_TIMEOUT_MAX} 秒之间`;
  }
  return null;
}

export function SettingsPanel() {
  const [settings, setSettings] = useState<AdminSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<string | null>(null);

  const reload = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setSettings(await adminGetSettings());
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

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (!settings) return;
    const localError = validateSettings(settings);
    if (localError) {
      setError(localError);
      setFeedback(null);
      return;
    }
    setSaving(true);
    setError(null);
    setFeedback(null);
    try {
      const next = await adminPatchSettings({
        llm_model: settings.llm_model.trim(),
        llm_temperature: settings.llm_temperature,
        llm_enable_thinking: settings.llm_enable_thinking,
        default_retrieval_mode: settings.default_retrieval_mode,
        llm_timeout_seconds: settings.llm_timeout_seconds,
        request_timeout_seconds: settings.request_timeout_seconds,
      });
      setSettings(next);
      setFeedback("配置已热更新并持久化");
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存失败");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="border-b border-line px-5 py-3">
        <h2 className="text-sm font-semibold text-ink">模型与策略配置</h2>
        <p className="mt-0.5 text-xs text-muted">热修改模型参数；API Key 仅展示配置状态</p>
      </header>

      <div className="thin-scroll min-h-0 flex-1 overflow-y-auto p-5">
        {error ? <p className="mb-3 text-xs text-over">{error}</p> : null}
        {feedback ? <p className="mb-3 text-xs text-ink-2">{feedback}</p> : null}
        {loading || !settings ? (
          <p className="text-sm text-muted">加载中…</p>
        ) : (
          <form onSubmit={onSubmit} className="max-w-xl space-y-4">
            <label className="block">
              <span className="mb-1 block text-xs text-muted">模型名（llm_model）</span>
              <Input
                value={settings.llm_model}
                onChange={(e) => setSettings({ ...settings, llm_model: e.target.value })}
                required
              />
            </label>

            <label className="block">
              <span className="mb-1 block text-xs text-muted">
                温度（llm_temperature，{TEMPERATURE_MIN}–{TEMPERATURE_MAX}）
              </span>
              <Input
                type="number"
                step="0.1"
                min={TEMPERATURE_MIN}
                max={TEMPERATURE_MAX}
                value={settings.llm_temperature}
                onChange={(e) =>
                  setSettings({
                    ...settings,
                    llm_temperature: parseDecimal(e.target.value, settings.llm_temperature),
                  })
                }
              />
            </label>

            <label className="flex items-center gap-2 text-sm text-ink-2">
              <input
                type="checkbox"
                checked={settings.llm_enable_thinking}
                onChange={(e) => setSettings({ ...settings, llm_enable_thinking: e.target.checked })}
              />
              启用思考（llm_enable_thinking）
            </label>

            <label className="block">
              <span className="mb-1 block text-xs text-muted">默认 RAG 检索模式</span>
              <select
                className="h-9 w-full rounded-md border border-border bg-card px-3 text-sm"
                value={settings.default_retrieval_mode}
                onChange={(e) =>
                  setSettings({
                    ...settings,
                    default_retrieval_mode: e.target.value as AdminSettings["default_retrieval_mode"],
                  })
                }
              >
                {RETRIEVAL_MODES.map((mode) => (
                  <option key={mode} value={mode}>
                    {mode}
                  </option>
                ))}
              </select>
            </label>

            <div className="grid grid-cols-2 gap-3">
              <label className="block">
                <span className="mb-1 block text-xs text-muted">
                  LLM 超时（秒，{LLM_TIMEOUT_MIN}–{LLM_TIMEOUT_MAX}）
                </span>
                <Input
                  type="number"
                  step="any"
                  min={LLM_TIMEOUT_MIN}
                  max={LLM_TIMEOUT_MAX}
                  value={settings.llm_timeout_seconds}
                  onChange={(e) =>
                    setSettings({
                      ...settings,
                      llm_timeout_seconds: parseDecimal(
                        e.target.value,
                        settings.llm_timeout_seconds,
                      ),
                    })
                  }
                />
              </label>
              <label className="block">
                <span className="mb-1 block text-xs text-muted">
                  请求超时（秒，{REQUEST_TIMEOUT_MIN}–{REQUEST_TIMEOUT_MAX}）
                </span>
                <Input
                  type="number"
                  step="any"
                  min={REQUEST_TIMEOUT_MIN}
                  max={REQUEST_TIMEOUT_MAX}
                  value={settings.request_timeout_seconds}
                  onChange={(e) =>
                    setSettings({
                      ...settings,
                      request_timeout_seconds: parseDecimal(
                        e.target.value,
                        settings.request_timeout_seconds,
                      ),
                    })
                  }
                />
              </label>
            </div>

            <div className="rounded-xl border border-line bg-surface p-3 text-xs text-ink-2">
              <p>
                Base URL：<span className="font-mono">{settings.llm_base_url || "—"}</span>
              </p>
              <p className="mt-1">
                Embedding：<span className="font-mono">{settings.embedding_model || "—"}</span>
              </p>
              <p className="mt-1">
                Rerank：<span className="font-mono">{settings.rerank_model || "—"}</span>
              </p>
              <p className="mt-2 flex items-center gap-2">
                API Key：
                <span
                  className={
                    settings.api_key_configured
                      ? "rounded-md bg-fill px-1.5 py-0.5 text-[11px] text-ink"
                      : "rounded-md bg-fill px-1.5 py-0.5 text-[11px] text-over"
                  }
                >
                  {settings.api_key_configured ? "已配置" : "未配置"}
                </span>
              </p>
            </div>

            <Button type="submit" disabled={saving}>
              {saving ? "保存中…" : "保存并热更新"}
            </Button>
          </form>
        )}
      </div>
    </div>
  );
}
