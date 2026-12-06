#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 本地用量只读统计模块（纯 Python 标准库，零外部依赖）

功能：
1. 只读流式扫描 Antigravity brain 目录下的 transcript_full.jsonl / transcript.jsonl，
   按模型汇总近 5H / 24H Token 消耗与 cache_read_tokens。
2. 通过 hub.load_active_runs(limit=100000) 汇总外部 CLI 近 5H / 24H 派单数与近 24H 累计耗时。
3. 提供 60 秒内存缓存与 clear_cache()。
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import math
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import hub  # noqa: E402

_SECONDS_5H = 5 * 3600.0
_SECONDS_24H = 24 * 3600.0
_CACHE_TTL_SECONDS = 60.0

_CACHE_LOCK = threading.RLock()
_CACHE: dict[tuple[float | None, str], tuple[float, dict[str, Any]]] = {}


def clear_cache() -> None:
    """清空 summarize_usage 的内存缓存。"""
    with _CACHE_LOCK:
        _CACHE.clear()


def _resolve_brain_dir(brain_dir: Path | str | None) -> Path:
    if brain_dir is not None:
        return Path(brain_dir)
    env_dir = os.environ.get("AGY_BRAIN_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".gemini" / "antigravity" / "brain"


def _make_cache_key(now: float | None, brain_dir: Path | str | None) -> tuple[float | None, str]:
    now_key = None if now is None else float(now)
    if brain_dir is not None:
        brain_key = f"arg:{os.path.abspath(os.fspath(brain_dir))}"
    else:
        env_dir = os.environ.get("AGY_BRAIN_DIR", "").strip()
        if env_dir:
            brain_key = f"env:{os.path.abspath(env_dir)}"
        else:
            brain_key = f"home:{Path.home()}"
    return (now_key, brain_key)


def _parse_iso_utc_ts(value: Any) -> float | None:
    """解析 ISO 时间字符串（优先按 UTC 处理 Z / 无时区值），失败返回 None。"""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    try:
        ts = parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None
    return ts if math.isfinite(ts) else None


def _parse_run_started_ts(item: dict[str, Any]) -> float | None:
    """解析 active_runs 单条记录的启动时间戳（优先 started_ts，回退 started_at）。"""
    started_ts = item.get("started_ts")
    if isinstance(started_ts, (int, float)) and not isinstance(started_ts, bool):
        val = float(started_ts)
        if math.isfinite(val) and val > 0:
            return val

    started_at = item.get("started_at")
    if isinstance(started_at, (int, float)) and not isinstance(started_at, bool):
        val = float(started_at)
        if math.isfinite(val) and val > 0:
            return val

    if not isinstance(started_at, str):
        return None
    raw = started_at.strip()
    if not raw:
        return None

    iso_candidate = raw[:-1] + "+00:00" if (raw.endswith("Z") or raw.endswith("z")) else raw
    try:
        parsed = dt.datetime.fromisoformat(iso_candidate)
        # hub.py 的 started_at 为本地时间字符串（无 tzinfo），与 datetime.timestamp() 默认本地时区语义一致
        ts = parsed.timestamp()
        return ts if math.isfinite(ts) else None
    except (ValueError, TypeError, OverflowError, OSError):
        pass

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            parsed = dt.datetime.strptime(raw, fmt)
            ts = parsed.timestamp()
            return ts if math.isfinite(ts) else None
        except (ValueError, OverflowError, OSError):
            continue
    return None


def _parse_nonneg_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _parse_duration_seconds(item: dict[str, Any]) -> float:
    raw = item.get("duration_seconds")
    if raw is None:
        raw = item.get("duration")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if math.isfinite(val) and val >= 0.0:
            return val
    elif isinstance(raw, str) and raw.strip():
        try:
            val = float(raw.strip())
            if math.isfinite(val) and val >= 0.0:
                return val
        except ValueError:
            pass
    return 0.0


def _iter_transcript_paths(brain_dir: Path) -> list[Path]:
    """发现 brain_dir 下各会话的 transcript 文件（优先 transcript_full.jsonl，回退 transcript.jsonl）。"""
    if not brain_dir.exists() or not brain_dir.is_dir():
        return []
    paths: list[Path] = []
    try:
        entries = list(brain_dir.iterdir())
    except OSError:
        return []

    for conv_dir in entries:
        try:
            if not conv_dir.is_dir():
                continue
            logs_dir = conv_dir / ".system_generated" / "logs"
            if not logs_dir.is_dir():
                continue
            full_path = logs_dir / "transcript_full.jsonl"
            if full_path.is_file():
                paths.append(full_path)
                continue
            compact_path = logs_dir / "transcript.jsonl"
            if compact_path.is_file():
                paths.append(compact_path)
        except OSError:
            continue
    return paths


def _scan_antigravity_transcripts(
    brain_dir: Path,
    now_ts: float,
) -> tuple[dict[str, Any], int]:
    cutoff_5h = now_ts - _SECONDS_5H
    cutoff_24h = now_ts - _SECONDS_24H

    tokens_5h = 0
    tokens_24h = 0
    cache_read_5h = 0
    cache_read_24h = 0
    by_model: dict[str, dict[str, int]] = {}
    transcripts_scanned = 0

    for path in _iter_transcript_paths(brain_dir):
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_mtime < cutoff_24h:
            continue

        try:
            with path.open("r", encoding="utf-8", errors="replace") as fp:
                transcripts_scanned += 1
                for raw_line in fp:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(obj, dict):
                        continue

                    model_raw = obj.get("model")
                    if not isinstance(model_raw, str):
                        continue
                    model = model_raw.strip()
                    if not model:
                        continue

                    in_tok = _parse_nonneg_int(obj.get("input_tokens"))
                    out_tok = _parse_nonneg_int(obj.get("output_tokens"))
                    if in_tok is None or out_tok is None:
                        continue

                    ts = _parse_iso_utc_ts(obj.get("created_at"))
                    if ts is None or ts < cutoff_24h or ts > now_ts:
                        continue

                    cache_tok = _parse_nonneg_int(obj.get("cache_read_tokens"))
                    if cache_tok is None:
                        cache_tok = 0

                    line_tokens = in_tok + out_tok
                    tokens_24h += line_tokens
                    cache_read_24h += cache_tok

                    m_bucket = by_model.get(model)
                    if m_bucket is None:
                        m_bucket = {"tokens_5h": 0, "tokens_24h": 0}
                        by_model[model] = m_bucket
                    m_bucket["tokens_24h"] += line_tokens

                    if ts >= cutoff_5h:
                        tokens_5h += line_tokens
                        cache_read_5h += cache_tok
                        m_bucket["tokens_5h"] += line_tokens
        except OSError:
            continue

    models_list = [
        {
            "model": model_name,
            "tokens_5h": stats["tokens_5h"],
            "tokens_24h": stats["tokens_24h"],
        }
        for model_name, stats in sorted(
            by_model.items(),
            key=lambda kv: (-kv[1]["tokens_24h"], -kv[1]["tokens_5h"], kv[0]),
        )
    ]

    return (
        {
            "tokens_5h": tokens_5h,
            "tokens_24h": tokens_24h,
            "cache_read_5h": cache_read_5h,
            "cache_read_24h": cache_read_24h,
            "models": models_list,
        },
        transcripts_scanned,
    )


def _summarize_external_runs(now_ts: float) -> dict[str, dict[str, Any]]:
    cutoff_5h = now_ts - _SECONDS_5H
    cutoff_24h = now_ts - _SECONDS_24H

    try:
        active_data = hub.load_active_runs(limit=100000)
    except Exception:
        return {}

    if not isinstance(active_data, dict):
        return {}
    runs = active_data.get("runs")
    if not isinstance(runs, list):
        return {}

    summary: dict[str, dict[str, Any]] = {}
    try:
        for item in runs:
            if not isinstance(item, dict):
                continue
            agent_raw = item.get("agent")
            if not isinstance(agent_raw, str):
                continue
            agent = agent_raw.strip()
            if not agent or agent == "antigravity":
                continue

            run_ts = _parse_run_started_ts(item)
            if run_ts is None or run_ts < cutoff_24h or run_ts > now_ts:
                continue

            dur = _parse_duration_seconds(item)
            bucket = summary.get(agent)
            if bucket is None:
                bucket = {
                    "dispatch_5h": 0,
                    "dispatch_24h": 0,
                    "duration_seconds_24h": 0.0,
                }
                summary[agent] = bucket

            bucket["dispatch_24h"] += 1
            bucket["duration_seconds_24h"] += dur
            if run_ts >= cutoff_5h:
                bucket["dispatch_5h"] += 1
    except Exception:
        return {}

    for bucket in summary.values():
        bucket["duration_seconds_24h"] = round(float(bucket["duration_seconds_24h"]), 3)

    return summary


def summarize_usage(now: float | None = None, brain_dir: Path | None = None) -> dict[str, Any]:
    """只读汇总 Antigravity 近 5H/24H Token 消耗与外部 CLI 派单统计（带 60 秒内存缓存）。"""
    cache_key = _make_cache_key(now, brain_dir)
    mono_now = time.monotonic()

    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached is not None:
            cached_at, cached_payload = cached
            if (mono_now - cached_at) < _CACHE_TTL_SECONDS:
                return copy.deepcopy(cached_payload)

    now_ts = float(time.time() if now is None else now)
    resolved_brain_dir = _resolve_brain_dir(brain_dir)

    antigravity_stats, transcripts_scanned = _scan_antigravity_transcripts(
        resolved_brain_dir, now_ts
    )
    external_stats = _summarize_external_runs(now_ts)

    result: dict[str, Any] = {
        "antigravity": antigravity_stats,
        "external": external_stats,
        "transcripts_scanned": transcripts_scanned,
    }

    with _CACHE_LOCK:
        _CACHE[cache_key] = (time.monotonic(), copy.deepcopy(result))

    return result
