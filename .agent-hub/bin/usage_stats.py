#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 本地用量只读统计模块（纯 Python 标准库，零外部依赖）

功能：
1. 只读流式扫描 Antigravity brain 目录下的 transcript_full.jsonl / transcript.jsonl，
   按模型汇总近 5H / 24H Token 消耗与 cache_read_tokens。
2. 从活跃泳道和运行日志汇总外部 CLI 近 5H / 24H 派单数与近 24H 累计耗时。
3. 提供 60 秒内存缓存与 clear_cache()。
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import math
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Iterator

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import hub  # noqa: E402

_SECONDS_5H = 5 * 3600.0
_SECONDS_24H = 24 * 3600.0
_CACHE_TTL_SECONDS = 60.0
QUOTA_WARN_THRESHOLD_PCT = 25.0
QUOTA_CRITICAL_THRESHOLD_PCT = 10.0
QUOTA_GUARD_MODE = "official_5h_pct"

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


def _parse_remaining_pct(value: Any) -> float | None:
    """解析官方剩余百分比（0~100），非法值返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        raw = value.strip().rstrip("%")
        if not raw:
            return None
        try:
            num = float(raw)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(num) or num < 0 or num > 100:
        return None
    return round(num, 1)


def extract_remaining_pct_5h(quotas: Any, agent: str | None = None) -> float | None:
    """
    从 summarize_usage()['quotas'] 提取官方 5H 剩余百分比。
    - antigravity：取各可用 pool 的 remaining_5h 最小值（最紧配额）
    - codex：取顶层 remaining_5h
    - 未指定 agent 时优先 antigravity，其次 codex
    """
    if not isinstance(quotas, dict):
        return None
    order: list[str]
    if agent:
        order = [str(agent).strip().lower()]
    else:
        order = ["antigravity", "codex"]

    for aid in order:
        snap = quotas.get(aid)
        if not isinstance(snap, dict) or not snap.get("available"):
            continue
        if aid == "antigravity":
            pools = snap.get("pools")
            values: list[float] = []
            if isinstance(pools, list):
                for pool in pools:
                    if not isinstance(pool, dict):
                        continue
                    pct = _parse_remaining_pct(pool.get("remaining_5h"))
                    if pct is not None:
                        values.append(pct)
            top = _parse_remaining_pct(snap.get("remaining_5h"))
            if top is not None:
                values.append(top)
            if values:
                return min(values)
            continue
        pct = _parse_remaining_pct(snap.get("remaining_5h"))
        if pct is not None:
            return pct
    return None


def triggered_level_from_remaining_pct(remaining_pct: float | None) -> str:
    """按官方 5H 剩余百分比映射自动降档水位。"""
    if remaining_pct is None:
        return "green"
    if remaining_pct <= QUOTA_CRITICAL_THRESHOLD_PCT:
        return "red"
    if remaining_pct <= QUOTA_WARN_THRESHOLD_PCT:
        return "yellow"
    return "green"


def build_quota_guard(
    quotas: Any = None,
    *,
    remaining_pct: float | None = None,
    agent: str | None = None,
) -> dict[str, Any]:
    """构造 /api/usage 使用的官方 5H 百分比护栏信息。"""
    pct = remaining_pct
    if pct is None:
        pct = extract_remaining_pct_5h(quotas, agent=agent)
    level = triggered_level_from_remaining_pct(pct)
    return {
        "mode": QUOTA_GUARD_MODE,
        "remaining_pct": pct,
        "warn_threshold_pct": int(QUOTA_WARN_THRESHOLD_PCT),
        "critical_threshold_pct": int(QUOTA_CRITICAL_THRESHOLD_PCT),
        "triggered_level": level,
    }


def _read_antigravity_quota_snapshot(
    accounts_path: Path | str | None = None,
) -> dict[str, Any]:
    unavailable = {
        "available": False, "source": "context_meter",
        "plan_tier": "", "updated_at": None, "pools": [],
    }
    if accounts_path is None:
        override = os.environ.get("AGY_ACCOUNTS_FILE", "").strip()
        accounts_path = (
            Path(override) if override else
            Path(os.environ.get("LOCALAPPDATA", "")) / "AntigravityContextMeter" / "accounts_v1.json"
        )
    try:
        store = json.loads(Path(accounts_path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return unavailable
    if not isinstance(store, dict):
        return unavailable

    active_key = store.get("activeAccountEmail")
    accounts = store.get("accounts")
    if not isinstance(active_key, str) or not active_key or not isinstance(accounts, dict):
        return unavailable
    account = accounts.get(active_key)
    snapshot = account.get("quotaSnapshot") if isinstance(account, dict) else None
    raw_pools = snapshot.get("pools") if isinstance(snapshot, dict) else None
    if not isinstance(raw_pools, list):
        return unavailable

    labels = {"shared_gemini_main": "Gemini", "shared_3p_pool": "Claude / GPT"}
    pools = []
    for pool in raw_pools:
        pool_key = pool.get("poolKey") if isinstance(pool, dict) else None
        if not isinstance(pool_key, str) or pool_key not in labels or pool.get("noPermission"):
            continue
        buckets = pool.get("buckets")
        if not isinstance(buckets, list):
            continue
        entry = {
            "pool_key": pool_key, "label": labels[pool_key],
            "remaining_5h": None, "remaining_7d": None,
            "resets_at_5h": None, "resets_at_7d": None,
        }
        for bucket in buckets:
            window = bucket.get("windowShort") if isinstance(bucket, dict) else None
            if window not in ("5h", "7d"):
                continue
            fraction = bucket.get("remainingFraction")
            if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
                continue
            reset_ms = _parse_nonneg_int(bucket.get("resetAtMs"))
            entry[f"remaining_{window}"] = round(fraction * 100, 1)
            entry[f"resets_at_{window}"] = reset_ms // 1000 if reset_ms is not None else None
        if entry["remaining_5h"] is not None or entry["remaining_7d"] is not None:
            pools.append(entry)
    if not pools:
        return unavailable

    plan_status = snapshot.get("planStatus")
    snapshot_tier = plan_status.get("tierName") if isinstance(plan_status, dict) else None
    plan_tier = account.get("tierName") or account.get("tierId") or snapshot_tier
    updated_ms = _parse_nonneg_int(snapshot.get("fetchedAtMs"))
    return {
        "available": True, "source": "context_meter",
        "plan_tier": plan_tier if isinstance(plan_tier, str) else "",
        "updated_at": updated_ms // 1000 if updated_ms is not None else None,
        "pools": pools,
    }


def _reverse_jsonl_lines(file: BinaryIO) -> Iterator[bytes]:
    """从文件末尾分块读取，避免每次刷新都载入完整会话。"""
    position = file.seek(0, os.SEEK_END)
    first_line = b""
    while position:
        size = min(position, 64 * 1024)
        position -= size
        file.seek(position)
        first_line, *lines = (file.read(size) + first_line).split(b"\n")
        yield from reversed(lines)
    if first_line:
        yield first_line


def _read_codex_quota_snapshot(
    sessions_dir: Path | str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    now_ts = time.time() if now is None else float(now)
    unavailable = {
        "available": False, "source": "codex_sessions", "plan_tier": "", "updated_at": None,
        "remaining_5h": None, "remaining_7d": None,
        "resets_at_5h": None, "resets_at_7d": None,
    }
    if sessions_dir is None:
        override = os.environ.get("CODEX_SESSIONS_DIR", "").strip()
        sessions_dir = Path(override) if override else Path.home() / ".codex" / "sessions"

    rollouts = []
    try:
        for path in Path(sessions_dir).rglob("rollout-*.jsonl"):
            try:
                if path.is_file():
                    rollouts.append((path.stat().st_mtime_ns, path))
            except OSError:
                continue
    except OSError:
        pass
    rollouts.sort(reverse=True)

    latest = unavailable
    latest_ts = None
    for _, path in rollouts[:5]:
        try:
            with path.open("rb") as file:
                for line in _reverse_jsonl_lines(file):
                    try:
                        event = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    payload = event.get("payload") if isinstance(event, dict) else None
                    if not isinstance(payload, dict) or payload.get("type") != "token_count":
                        continue
                    limits = payload.get("rate_limits")
                    event_ts = _parse_iso_utc_ts(event.get("timestamp"))
                    if not isinstance(limits, dict) or event_ts is None:
                        continue
                    if latest_ts is not None and event_ts <= latest_ts:
                        break

                    quota = unavailable.copy()
                    for window, key in (("5h", "primary"), ("7d", "secondary")):
                        limit = limits.get(key)
                        if not isinstance(limit, dict):
                            continue
                        used = limit.get("used_percent")
                        if type(used) not in (int, float) or used < 0:
                            continue
                        if isinstance(used, float) and not math.isfinite(used):
                            continue
                        resets_at = _parse_nonneg_int(limit.get("resets_at"))
                        quota[f"remaining_{window}"] = (
                            100.0
                            if resets_at is not None and resets_at <= now_ts
                            else round(100.0 - min(used, 100.0), 1)
                        )
                        quota[f"resets_at_{window}"] = resets_at
                    if quota["remaining_5h"] is None and quota["remaining_7d"] is None:
                        continue
                    plan_type = limits.get("plan_type")
                    quota.update(
                        available=True,
                        plan_tier=plan_type if isinstance(plan_type, str) else "",
                        updated_at=int(event_ts),
                    )
                    latest, latest_ts = quota, event_ts
                    break
        except OSError:
            continue
    return latest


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


_RUN_LOG_RE = re.compile(r"^(\d{8}_\d{6})_([^_]+)_([^_]+)_([^.]+)\.log$")
# DAG 日志在角色前带任务 ID，内置子 Agent 则使用固定日志前缀。
_DAG_RUN_LOG_RE = re.compile(r"^(\d{8}_\d{6})_.+_([^_]+)_([^_]+)_([^_.]+)\.log$")


def _summarize_external_runs(now_ts: float) -> dict[str, dict[str, Any]]:
    cutoff_5h = now_ts - _SECONDS_5H
    cutoff_24h = now_ts - _SECONDS_24H
    summary: dict[str, dict[str, Any]] = {}
    seen_logs: set[str] = set()

    def add_run(
        agent: str, start_ts: float, duration: float,
        tokens: int | None = None, estimated: bool = False,
    ) -> None:
        if not agent or agent == "antigravity" or not cutoff_24h <= start_ts <= now_ts:
            return
        bucket = summary.setdefault(agent, {
            "dispatch_5h": 0,
            "dispatch_24h": 0,
            "duration_seconds_24h": 0.0,
            "tokens_5h": 0,
            "tokens_24h": 0,
            "tokens_estimated": False,
        })
        bucket["dispatch_24h"] += 1
        bucket["duration_seconds_24h"] += duration
        if tokens is not None:
            bucket["tokens_24h"] += tokens
            bucket["tokens_estimated"] |= estimated
        if start_ts >= cutoff_5h:
            bucket["dispatch_5h"] += 1
            bucket["tokens_5h"] += tokens or 0

    try:
        active_data = hub.load_active_runs(limit=100000)
    except Exception:
        active_data = {}
    runs = active_data.get("runs") if isinstance(active_data, dict) else None
    for item in runs if isinstance(runs, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("agent"), str):
            continue
        start_ts = _parse_run_started_ts(item)
        if start_ts is None:
            continue
        log_file = item.get("log_file")
        if isinstance(log_file, str) and log_file:
            name = Path(log_file).name
            if name in seen_logs:
                continue
            seen_logs.add(name)
        breakdown = item.get("token_breakdown")
        add_run(
            item["agent"].strip(), start_ts, _parse_duration_seconds(item),
            _parse_nonneg_int(item.get("tokens_used")),
            isinstance(breakdown, dict) and breakdown.get("estimated") is True,
        )

    for path in hub.RUNS_DIR.glob("*.log"):
        if path.name == "live.log" or path.name in seen_logs:
            continue
        match = _DAG_RUN_LOG_RE.fullmatch(path.name) or _RUN_LOG_RE.fullmatch(path.name)
        if not match:
            continue
        timestamp, role, agent, _ = match.groups()
        if role == "subagent" and agent == "antigravity":
            agent = "antigravity_subagent"
        try:
            start_ts = dt.datetime.strptime(timestamp, "%Y%m%d_%H%M%S").timestamp()
            if not cutoff_24h <= start_ts <= now_ts or not path.is_file():
                continue
            duration = max(0.0, min(3600.0, path.stat().st_mtime - start_ts))
        except (ValueError, OverflowError, OSError):
            continue
        add_run(agent, start_ts, duration)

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
        "quotas": {
            "antigravity": _read_antigravity_quota_snapshot(),
            "codex": _read_codex_quota_snapshot(now=now_ts),
            "cursor": {
                "available": False,
                "source": "token_ledger",
                "note": "官方 CLI 未暴露剩余百分比，按精确 Token 计量",
            },
        },
        "transcripts_scanned": transcripts_scanned,
    }

    with _CACHE_LOCK:
        _CACHE[cache_key] = (time.monotonic(), copy.deepcopy(result))

    return result
