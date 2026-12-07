#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 去中心化多智能体中控核心 & CLI（纯 Python 标准库，零 pip 依赖）

支持能力：
  - probe    : 自动探测本机已安装且可用的 Agent CLI（支持默认主体与禁用开关）
  - plan     : 计算当前电脑各角色（backend/frontend/reviewer 等）的实际路由与降级方案
  - config   : 查看或修改本机覆盖配置（默认主体、开关禁用、各 Agent 能干啥、角色优先级）
  - dispatch : 按角色路由调用外部 Agent CLI 执行任务，落盘日志并返回结构化 JSON
  - schedule : 对多子任务 DAG 计划做动态能力选将、文件级互斥防冲突与负载均衡预演
  - run-plan : 按波次并发执行 DAG 计划，支持 Auto-Failover 与 git 文件边界越界核查
  - handoff  : 生成跨电脑交接摘要（.agent-hub/HANDOFF.md），配合 Git 实现公司/家里无缝衔接
"""

from __future__ import annotations

import argparse
import codecs
import collections
import concurrent.futures
import contextlib
import datetime as dt
import fnmatch
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

try:
    import usage_stats  # type: ignore
except Exception:
    usage_stats = None  # type: ignore

_USAGE_STATS_IMPORTED = usage_stats is not None


HUB_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = HUB_DIR.parent
REGISTRY_PATH = HUB_DIR / "registry.json"
ROUTING_PATH = HUB_DIR / "routing.json"
LOCAL_OVERRIDE_PATH = HUB_DIR / "local.override.json"
HANDOFF_PATH = HUB_DIR / "HANDOFF.md"
RUNS_DIR = HUB_DIR / "runs"
LIVE_LOG_PATH = RUNS_DIR / "live.log"
ACTIVE_RUN_PATH = RUNS_DIR / "active_run.json"
ACTIVE_RUNS_PATH = RUNS_DIR / "active_runs.json"
WORKTREES_DIR = HUB_DIR / "worktrees"

_WORKTREE_JUNCTION_RELS = (
    "apps/web/node_modules",
    "apps/agent/.venv",
    "apps/mcp-server/.venv",
)

_STATE_LOCK = threading.RLock()
_USAGE_CACHE_LOCK = threading.Lock()
_USAGE_CACHE_TTL_SECONDS = 60.0
_USAGE_CACHE: dict[str, Any] = {"ts": None, "data": {}}
_CONCURRENCY_MIN = 1
_CONCURRENCY_MAX = 8


def _clamp_concurrency(value: Any, default: int = 2) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(_CONCURRENCY_MIN, min(_CONCURRENCY_MAX, parsed))


def _load_json(path: Path, default: dict[str, Any] | None = None) -> dict[str, Any]:
    if not path.exists():
        return dict(default or {})
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _save_json_atomic(path: Path, data: dict[str, Any]) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with _STATE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp")
        try:
            tmp_path.write_text(payload, encoding="utf-8")
            last_err: Exception | None = None
            for attempt in range(12):
                try:
                    os.replace(tmp_path, path)
                    last_err = None
                    break
                except OSError as exc:
                    if not isinstance(exc, PermissionError) and getattr(exc, "winerror", None) not in (5, 32):
                        raise
                    last_err = exc
                    time.sleep(min(0.25, 0.02 * (attempt + 1)))
            if last_err is not None:
                raise last_err
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass


def _append_live_log(text: str) -> None:
    with _STATE_LOCK:
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        with LIVE_LOG_PATH.open("a", encoding="utf-8") as fp:
            fp.write(text)
            fp.flush()


@contextlib.contextmanager
def _cross_process_file_lock(target_path: Path):
    """在 _STATE_LOCK 外加跨进程文件锁保护目标文件的读-改-写。"""
    lock_path = target_path.with_name(target_path.name + ".lock")
    with _STATE_LOCK:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as fp:
            if os.name == "nt":
                import msvcrt

                fp.seek(0, os.SEEK_END)
                if fp.tell() == 0:
                    fp.write(b"\0")
                    fp.flush()
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    fp.seek(0)
                    msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def _active_runs_file_lock():
    """在 _STATE_LOCK 外加跨进程文件锁保护 active_runs.json 读写。"""
    with _cross_process_file_lock(ACTIVE_RUNS_PATH):
        yield


def _read_active_runs_raw() -> dict[str, Any]:
    """读取 active_runs.json 原始内容，缺失或损坏时返回默认空结构（调用方须已持有锁）。"""
    default: dict[str, Any] = {"updated_at": "", "plan_id": None, "runs": []}
    if not ACTIVE_RUNS_PATH.exists():
        return default
    try:
        loaded = json.loads(ACTIVE_RUNS_PATH.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            return {
                "updated_at": str(loaded.get("updated_at") or ""),
                "plan_id": loaded.get("plan_id"),
                "runs": [r for r in (loaded.get("runs") or []) if isinstance(r, dict)],
            }
    except Exception:
        pass
    return default


def _write_active_runs_state(
    runs: list[dict[str, Any]],
    plan_id: str | None = None,
    max_history: int = 200,
) -> dict[str, Any]:
    """按启动时间倒序排列、截断并原子写回 active_runs.json（调用方须已持有锁）。"""
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    sorted_runs = sorted(
        runs,
        key=lambda item: (
            float(item.get("started_ts") or 0.0),
            str(item.get("started_at") or ""),
        ),
        reverse=True,
    )
    # Active leases must survive history pruning, including older lock holders.
    live_statuses = {"running", "waiting_lock"}
    history_slots = max(0, max_history - sum(run.get("status") in live_statuses for run in sorted_runs))
    runs_to_keep = []
    for run in sorted_runs:
        if run.get("status") in live_statuses:
            runs_to_keep.append(run)
        elif history_slots:
            runs_to_keep.append(run)
            history_slots -= 1
    new_state = {
        "updated_at": now_str,
        "plan_id": plan_id,
        "runs": runs_to_keep,
    }
    _save_json_atomic(ACTIVE_RUNS_PATH, new_state)
    return new_state


def _append_subagent_log(log_file: str, text: str) -> None:
    """线程安全地向指定 runs/*.log 追加记录。"""
    clean_name = str(log_file or "").strip()
    if not clean_name:
        return
    log_path = RUNS_DIR / clean_name
    with _STATE_LOCK:
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fp:
            fp.write(text)
            fp.flush()


def load_active_runs(limit: int = 30) -> dict[str, Any]:
    with _active_runs_file_lock():
        raw = _read_active_runs_raw()

    runs = list(raw["runs"])
    runs.sort(
        key=lambda item: (
            float(item.get("started_ts") or 0.0),
            str(item.get("started_at") or ""),
        ),
        reverse=True,
    )
    eff_limit = max(0, int(limit))
    return {
        "updated_at": raw["updated_at"],
        "plan_id": raw["plan_id"],
        "runs": runs[:eff_limit],
    }


def _remove_inactive_runs(predicate: Callable[[dict[str, Any]], bool]) -> list[str]:
    with _active_runs_file_lock():
        state = _read_active_runs_raw()
        kept = []
        removed = []
        for run in state["runs"]:
            if run.get("status") not in {"running", "waiting_lock"} and predicate(run):
                removed.append(run.get("run_id", ""))
            else:
                kept.append(run)
        if removed:
            _write_active_runs_state(kept, plan_id=state["plan_id"], max_history=len(kept))
        return removed


def delete_run(run_id: str) -> dict:
    removed = _remove_inactive_runs(lambda run: bool(run_id) and run.get("run_id") == run_id)
    return {"ok": bool(removed), "run_id": run_id, "deleted": bool(removed)}


def prune_runs(mode: str = "stale") -> dict:
    if mode not in {"stale", "completed"}:
        return {"ok": False, "error": f"未知的清理模式: {mode}"}
    prefixes = ("test_lock_ui_release_", "http_lock_release_probe_")
    if mode == "completed":
        # 清理一切非活跃状态（running / waiting_lock 由 _remove_inactive_runs 保护）
        removed = _remove_inactive_runs(lambda _run: True)
    else:
        statuses = {"abandoned", "lock_timeout", "stalled"}
        removed = _remove_inactive_runs(
            lambda run: run.get("status") in statuses
            or str(run.get("run_id") or "").startswith(prefixes)
        )
    return {"ok": True, "mode": mode, "deleted": len(removed), "deleted_run_ids": removed}


def _upsert_active_run(
    run_entry: dict[str, Any],
    plan_id: str | None = None,
    max_history: int = 200,
) -> dict[str, Any]:
    run_id = str(run_entry.get("run_id") or "").strip()
    if not run_id:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        run_entry = dict(run_entry, run_id=run_id)

    with _active_runs_file_lock():
        current = _read_active_runs_raw()
        runs = list(current["runs"])
        updated = False
        for idx, existing in enumerate(runs):
            if existing.get("run_id") == run_id:
                merged = dict(existing)
                merged.update(run_entry)
                runs[idx] = merged
                updated = True
                break
        if not updated:
            runs.append(dict(run_entry))

        eff_plan_id = plan_id if plan_id is not None else current.get("plan_id")
        return _write_active_runs_state(runs, plan_id=eff_plan_id, max_history=max_history)


def record_subagent_start(
    run_id: str,
    role: str,
    model: str = "inherit",
    owned_files: list[str] | None = None,
    prompt_preview: str = "",
    started_ts: float | None = None,
) -> dict[str, Any]:
    """记录 Antigravity 内置子 Agent 启动实况，生成独立日志并写入 active_runs.json。"""
    clean_run_id = str(run_id or "").strip() or f"subagent_{uuid.uuid4().hex[:12]}"
    clean_role = str(role or "").strip() or "subagent"
    clean_model = str(model or "").strip() or "inherit"
    dedup_files: list[str] = []
    for raw_f in owned_files or []:
        f_str = str(raw_f or "").strip()
        if f_str and f_str not in dedup_files:
            dedup_files.append(f_str)

    start_ts = float(started_ts) if started_ts is not None else time.time()
    start_dt = dt.datetime.fromtimestamp(start_ts)
    ts_prefix = start_dt.strftime("%Y%m%d_%H%M%S")
    started_at = start_dt.strftime("%Y-%m-%d %H:%M:%S")

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    uniq6 = uuid.uuid4().hex[:6]
    log_path = RUNS_DIR / f"{ts_prefix}_subagent_antigravity_{uniq6}.log"

    files_text = ", ".join(dedup_files) if dedup_files else "-"
    preview_text = str(prompt_preview or "").strip().replace("\r\n", "\n")
    if len(preview_text) > 500:
        preview_text = preview_text[:500] + "...<truncated>"

    header = (
        f"\n==================== [{started_at}] 启动 Antigravity 子 Agent ====================\n"
        f"run_id: {clean_run_id} | 角色: {clean_role} | 模型档位: {clean_model} | 日志: {log_path.name}\n"
        f"负责文件: {files_text}\n"
        f"任务摘要: {preview_text or '-'}\n"
        f"================================================================\n"
    )
    with _STATE_LOCK:
        log_path.write_text(header, encoding="utf-8")

    _append_live_log(
        f"[{started_at}] [subagent:start] run_id={clean_run_id} role={clean_role} "
        f"model={clean_model} files={files_text} log={log_path.name}\n"
    )

    entry: dict[str, Any] = {
        "run_id": clean_run_id,
        "task_id": clean_role,
        "title": clean_role,
        "agent": "antigravity_subagent",
        "model": clean_model,
        "capability": "subagent",
        "execution_mode": "invoke_subagent",
        "status": "running",
        "owned_files": dedup_files,
        "started_at": started_at,
        "started_ts": start_ts,
        "duration_seconds": None,
        "log_file": log_path.name,
    }
    _upsert_active_run(entry)
    return dict(entry)


def record_subagent_file(run_id: str, rel_path: str) -> None:
    """向 active_runs.json 中对应 run_id 的 owned_files 去重追加文件，并在其 .log 追加 [edit] 记录。"""
    clean_run_id = str(run_id or "").strip()
    clean_rel = str(rel_path or "").strip()
    if not clean_run_id or not clean_rel:
        return

    log_file = ""
    with _active_runs_file_lock():
        current = _read_active_runs_raw()
        runs = list(current["runs"])
        found = False
        changed = False
        for idx, existing in enumerate(runs):
            if existing.get("run_id") == clean_run_id:
                found = True
                log_file = str(existing.get("log_file") or "").strip()
                owned = [str(f) for f in (existing.get("owned_files") or []) if str(f).strip()]
                if clean_rel not in owned:
                    owned.append(clean_rel)
                    updated = dict(existing)
                    updated["owned_files"] = owned
                    runs[idx] = updated
                    changed = True
                break
        if not found:
            return
        if changed:
            _write_active_runs_state(runs, plan_id=current.get("plan_id"))

    if log_file:
        _append_subagent_log(log_file, f"[edit] {clean_rel}\n")


def record_subagent_stop(
    run_id: str,
    status: str = "done",
    error: str = "",
    finished_ts: float | None = None,
    tokens_used: int | None = None,
    token_breakdown: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """更新子 Agent 结束状态、耗时、Token 消耗与错误信息，并在 .log 与 live.log 追加收口行。"""
    clean_run_id = str(run_id or "").strip()
    if not clean_run_id:
        return None

    end_ts = float(finished_ts) if finished_ts is not None else time.time()
    finished_at = dt.datetime.fromtimestamp(end_ts).strftime("%Y-%m-%d %H:%M:%S")
    raw_status = str(status or "done").strip().lower()
    clean_error = str(error or "").strip()
    if raw_status in ("done", "failed"):
        final_status = raw_status
    else:
        final_status = "failed" if clean_error else "done"

    updated_entry: dict[str, Any] | None = None
    with _active_runs_file_lock():
        current = _read_active_runs_raw()
        runs = list(current["runs"])
        for idx, existing in enumerate(runs):
            if existing.get("run_id") == clean_run_id:
                try:
                    start_ts = float(
                        existing.get("started_ts")
                        if existing.get("started_ts") is not None
                        else end_ts
                    )
                except (TypeError, ValueError):
                    start_ts = end_ts
                duration_seconds = round(max(0.0, end_ts - start_ts), 2)

                merged = dict(existing)
                merged["status"] = final_status
                merged["duration_seconds"] = duration_seconds
                merged["finished_at"] = finished_at
                if clean_error:
                    merged["error"] = clean_error
                if tokens_used is not None:
                    merged["tokens_used"] = tokens_used
                if token_breakdown is not None:
                    merged["token_breakdown"] = dict(token_breakdown)
                runs[idx] = merged
                updated_entry = dict(merged)
                break

        if updated_entry is None:
            return None
        _write_active_runs_state(runs, plan_id=current.get("plan_id"))

    duration_seconds = updated_entry["duration_seconds"]
    tok_suffix = _format_tokens_suffix(tokens_used, token_breakdown)
    err_suffix = f" | error={clean_error}" if clean_error else ""
    log_file = str(updated_entry.get("log_file") or "").strip()
    if log_file:
        footer = (
            f"\n-------------------- [{finished_at}] "
            f"{'子 Agent 执行完成' if final_status == 'done' else '子 Agent 执行失败'} "
            f"耗时 {duration_seconds}s{tok_suffix}{err_suffix} --------------------\n"
        )
        _append_subagent_log(log_file, footer)

    role_label = str(updated_entry.get("task_id") or updated_entry.get("title") or "subagent")
    _append_live_log(
        f"[{finished_at}] [subagent:stop] run_id={clean_run_id} role={role_label} "
        f"status={final_status} duration={duration_seconds}s{tok_suffix}{err_suffix}\n"
    )
    return updated_entry


def load_registry() -> dict[str, Any]:
    return _load_json(REGISTRY_PATH, {"agents": {}})


def save_registry(data: dict[str, Any]) -> None:
    _save_json(REGISTRY_PATH, data)


def load_routing() -> dict[str, Any]:
    return _load_json(ROUTING_PATH, {"project": REPO_ROOT.name, "default_timeout_seconds": 600, "roles": {}})


def save_routing(data: dict[str, Any]) -> None:
    _save_json(ROUTING_PATH, data)


def _default_local_override() -> dict[str, Any]:
    return {
        "machine_label": os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "local-pc",
        "default_host": "antigravity",
        "external_first": True,
        "disabled_agents": [],
        "agent_capabilities_overrides": {},
        "agent_concurrency_overrides": {},
        "agent_weights": {},
        "role_prefer_overrides": {},
        "custom_binaries": {},
        "quota_levels": {},
        "cooldowns": {},
        "quota_thresholds": {},
    }


@contextlib.contextmanager
def _local_override_file_lock():
    """在 _STATE_LOCK 外加跨进程文件锁保护 local.override.json 读-改-写。"""
    with _cross_process_file_lock(LOCAL_OVERRIDE_PATH):
        yield


def load_local_override() -> dict[str, Any]:
    base = _default_local_override()
    raw = _load_json(LOCAL_OVERRIDE_PATH, {})
    base.update(raw)
    return base


def save_local_override(data: dict[str, Any]) -> None:
    _save_json_atomic(LOCAL_OVERRIDE_PATH, data)


def update_local_override(mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """在跨进程锁内读取最新 local.override.json、执行 mutator 并原子写回。"""
    with _local_override_file_lock():
        ov = _default_local_override()
        if LOCAL_OVERRIDE_PATH.exists():
            text = LOCAL_OVERRIDE_PATH.read_text(encoding="utf-8")
            if text.strip():
                try:
                    raw = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"local.override.json 已损坏，拒绝覆盖: {exc}") from exc
                if not isinstance(raw, dict):
                    raise ValueError("local.override.json 根节点必须为 JSON 对象，拒绝覆盖")
                ov.update(raw)
        mutator(ov)
        save_local_override(ov)
        return ov


QUOTA_LEVELS = ("green", "yellow", "red")
_QUOTA_WEIGHT_FACTOR = {"green": 1.0, "yellow": 0.4, "red": 0.0}
COMPLEXITY_LEVELS = ("low", "medium", "high")
DEFAULT_COOLDOWN_SECONDS = 30 * 60
_RATE_LIMIT_RE = re.compile(
    r"\b429\b|rate[\s_-]*limit|quota[\s_-]*exceeded|insufficient[\s_-]*quota|out of quota|too many requests|resource[\s_-]*exhausted",
    re.IGNORECASE,
)


def clear_usage_cache() -> None:
    """清空 5H/24H 用量汇总缓存。"""
    with _USAGE_CACHE_LOCK:
        _USAGE_CACHE["ts"] = None
        _USAGE_CACHE["data"] = {}


def _get_usage_summary_cached(ttl_seconds: float = _USAGE_CACHE_TTL_SECONDS) -> dict[str, Any]:
    """带 60 秒 TTL 缓存调用 usage_stats.summarize_usage()，模块缺失或异常时返回空字典。"""
    now = time.time()
    with _USAGE_CACHE_LOCK:
        cached_ts = _USAGE_CACHE.get("ts")
        same_source = _USAGE_CACHE.get("runs_path") == ACTIVE_RUNS_PATH
        if same_source and cached_ts is not None and (now - float(cached_ts)) < ttl_seconds:
            return dict(_USAGE_CACHE.get("data") or {})

        mod = usage_stats
        if mod is None and not _USAGE_STATS_IMPORTED:
            mod = sys.modules.get("usage_stats")
            if mod is None and "usage_stats" not in sys.modules:
                try:
                    import usage_stats as mod  # type: ignore
                except Exception:
                    mod = None
        if mod is None:
            return {}
        try:
            if not same_source and callable(getattr(mod, "clear_cache", None)):
                mod.clear_cache()
            raw = mod.summarize_usage()
        except Exception:
            return {}
        data = dict(raw) if isinstance(raw, dict) else {}
        _USAGE_CACHE["runs_path"] = ACTIVE_RUNS_PATH
        _USAGE_CACHE["ts"] = now
        _USAGE_CACHE["data"] = data
        return dict(data)


def _parse_threshold_value(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    try:
        val = int(raw or 0)
    except (TypeError, ValueError):
        return 0
    return val if val > 0 else 0


def get_quota_threshold(agent: str, override: dict[str, Any] | None = None) -> int:
    """读取某 Agent 的 5H Token 软阈值（0 或缺失表示不启用）。"""
    ov = override if override is not None else load_local_override()
    thresholds = ov.get("quota_thresholds")
    if not isinstance(thresholds, dict):
        return 0
    return _parse_threshold_value(thresholds.get(f"{agent}_5h_tokens", 0))


def set_quota_threshold(agent: str, tokens: int) -> None:
    """设置某 Agent 的 5H Token 软阈值（N>=0 整数，0 表示不启用），否则抛 ValueError。"""
    if isinstance(tokens, bool):
        raise ValueError(f"阈值必须为 >=0 的整数（收到: {tokens}）")
    try:
        n = int(tokens)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"阈值必须为 >=0 的整数（收到: {tokens}）") from exc
    if n < 0:
        raise ValueError(f"阈值必须为 >=0 的整数（收到: {n}）")
    aid = str(agent or "").strip()
    if not aid:
        raise ValueError("agent 不能为空")
    def _mutate(ov: dict[str, Any]) -> None:
        raw_th = ov.get("quota_thresholds")
        thresholds = dict(raw_th) if isinstance(raw_th, dict) else {}
        thresholds[f"{aid}_5h_tokens"] = n
        ov["quota_thresholds"] = thresholds

    update_local_override(_mutate)


def get_auto_degrade_info(agent: str, override: dict[str, Any] | None = None) -> dict[str, Any]:
    """返回软阈值自动降档评估信息：{"over_threshold": bool, "threshold": int, "tokens_5h": int}。"""
    threshold = get_quota_threshold(agent, override)
    usage = _get_usage_summary_cached()
    agent_usage = usage.get(agent) if isinstance(usage, dict) else None
    tokens_5h = 0
    if isinstance(agent_usage, dict):
        raw_tok = agent_usage.get("tokens_5h", 0)
        if not isinstance(raw_tok, bool):
            try:
                tokens_5h = max(0, int(raw_tok or 0))
            except (TypeError, ValueError):
                tokens_5h = 0
    over_threshold = threshold > 0 and tokens_5h > threshold
    return {
        "over_threshold": over_threshold,
        "threshold": threshold,
        "tokens_5h": tokens_5h,
    }


def get_quota_level(agent: str, override: dict[str, Any] | None = None) -> str:
    """读取某 Agent 的有效额度水位（人工 yellow/red 保持不变；green 且超 5H 软阈值时自动降为 yellow）。"""
    ov = override if override is not None else load_local_override()
    level = str((ov.get("quota_levels") or {}).get(agent) or "green").strip().lower()
    manual = level if level in QUOTA_LEVELS else "green"
    if manual != "green":
        return manual
    if get_quota_threshold(agent, ov) <= 0:
        return "green"
    if get_auto_degrade_info(agent, ov)["over_threshold"]:
        return "yellow"
    return "green"


def parse_cooldown_until(value: Any) -> float:
    """解析冷却截止时间，兼容有限数值与 ISO-8601 字符串（含 Z 及带/不带时区），非法值返回 0.0。"""
    if value is None or isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        num = float(value)
        return num if (math.isfinite(num) and num >= 0.0) else 0.0
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return 0.0
        try:
            num = float(raw)
        except ValueError:
            iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
            try:
                parsed = dt.datetime.fromisoformat(iso)
            except (ValueError, TypeError):
                return 0.0
            if not isinstance(parsed, dt.datetime):
                return 0.0
            try:
                ts = parsed.timestamp()
            except (OverflowError, OSError, ValueError):
                return 0.0
            return ts if (math.isfinite(ts) and ts >= 0.0) else 0.0
        return num if (math.isfinite(num) and num >= 0.0) else 0.0
    return 0.0


def get_cooldown_until(agent: str, override: dict[str, Any] | None = None) -> float:
    """读取某 Agent 冷却截止 epoch 秒（缺失/非法返回 0.0 表示无冷却）。"""
    ov = override if override is not None else load_local_override()
    cds = ov.get("cooldowns")
    if not isinstance(cds, dict):
        return 0.0
    return parse_cooldown_until(cds.get(agent))


def is_in_cooldown(agent: str, now: float | None = None, override: dict[str, Any] | None = None) -> bool:
    cur = time.time() if now is None else now
    return get_cooldown_until(agent, override) > cur


def set_quota_level(agent: str, level: str) -> None:
    """写入水位，level 必须为 green/yellow/red，否则抛 ValueError。"""
    lv = str(level or "").strip().lower()
    if lv not in QUOTA_LEVELS:
        raise ValueError(f"水位必须为 {'/'.join(QUOTA_LEVELS)}（收到: {level}）")

    def _mutate(ov: dict[str, Any]) -> None:
        raw_levels = ov.get("quota_levels")
        levels = dict(raw_levels) if isinstance(raw_levels, dict) else {}
        levels[agent] = lv
        ov["quota_levels"] = levels

    update_local_override(_mutate)


def set_cooldown(agent: str, seconds: float | None = None, until: float | None = None) -> float:
    """让 Agent 进入冷却；until(epoch 秒) 优先，否则 now+seconds（默认 30 分钟）。返回截止 epoch。"""
    deadline = float(until) if until is not None else time.time() + float(
        DEFAULT_COOLDOWN_SECONDS if seconds is None else seconds
    )

    def _mutate(ov: dict[str, Any]) -> None:
        raw_cds = ov.get("cooldowns")
        cds = dict(raw_cds) if isinstance(raw_cds, dict) else {}
        cds[agent] = deadline
        ov["cooldowns"] = cds

    update_local_override(_mutate)
    return deadline


def clear_cooldown(agent: str) -> None:
    """清除某 Agent 冷却（置 0，保持与总纲数据契约一致）。"""

    def _mutate(ov: dict[str, Any]) -> None:
        raw_cds = ov.get("cooldowns")
        cds = dict(raw_cds) if isinstance(raw_cds, dict) else {}
        cds[agent] = 0
        ov["cooldowns"] = cds

    update_local_override(_mutate)


_DISPATCH_LOG_STEM_RE = re.compile(r"^(\d{8})_\d{6}_(.+)_[0-9a-f]{6}$")


def count_today_dispatches(now: dt.datetime | None = None, agent_ids: list[str] | None = None) -> dict[str, int]:
    """扫描 runs/ 下当日（本地日期 YYYYMMDD）派单日志文件，按 Agent 统计今日派单数。"""
    ids = list(agent_ids) if agent_ids is not None else list((load_registry().get("agents") or {}).keys())
    counts: dict[str, int] = {aid: 0 for aid in ids}
    if not RUNS_DIR.exists():
        return counts
    today = (now or dt.datetime.now()).strftime("%Y%m%d")
    ordered_ids = [aid for aid in sorted(ids, key=len, reverse=True) if aid]
    for p in RUNS_DIR.glob("*.log"):
        if p.name == "live.log" or not p.is_file():
            continue
        m = _DISPATCH_LOG_STEM_RE.match(p.stem)
        if not m or m.group(1) != today:
            continue
        body = m.group(2)
        for aid in ordered_ids:
            if body == aid or body.endswith(f"_{aid}"):
                counts[aid] += 1
                break
    return counts


def is_rate_limit_error(text: str) -> bool:
    return bool(_RATE_LIMIT_RE.search(text or ""))


def resolve_host(host: str | None) -> str:
    if host and host.strip():
        return host.strip()
    return str(load_local_override().get("default_host") or "antigravity")


def _find_binary(commands: list[str], custom_bin: str | None = None) -> str | None:
    if custom_bin:
        p = Path(custom_bin)
        if p.exists():
            return str(p)
        resolved = shutil.which(custom_bin)
        if resolved:
            return resolved
    for cmd in commands:
        resolved = shutil.which(cmd)
        if resolved:
            return resolved
    return None


def get_agent_weight(agent_id: str, registry: dict[str, Any], override: dict[str, Any]) -> int:
    default = (registry.get("agents") or {}).get(agent_id, {}).get("weight", 30)
    if type(default) is not int or not 0 <= default <= 100:
        default = 30
    weight = (override.get("agent_weights") or {}).get(agent_id, default)
    return weight if type(weight) is int and 0 <= weight <= 100 else default


def set_agent_weight(agent_id: str, weight: int, save_scope: str) -> None:
    if type(weight) is not int or not 0 <= weight <= 100:
        raise ValueError("weight 必须为 0~100 的整数")
    if save_scope not in ("local", "repo"):
        raise ValueError("save_scope 必须为 local 或 repo")

    def apply(override: dict[str, Any]) -> None:
        if save_scope == "repo":
            with _cross_process_file_lock(REGISTRY_PATH):
                registry = load_registry()
                if agent_id not in (registry.get("agents") or {}):
                    raise KeyError(agent_id)
                registry["agents"][agent_id]["weight"] = weight
                _save_json_atomic(REGISTRY_PATH, registry)
        elif agent_id not in (load_registry().get("agents") or {}):
            raise KeyError(agent_id)
        weights = override.setdefault("agent_weights", {})
        if save_scope == "repo":
            weights.pop(agent_id, None)
        else:
            weights[agent_id] = weight

    update_local_override(apply)


def _is_routable(info: dict[str, Any]) -> bool:
    return (
        not info.get("disabled")
        and not info.get("in_cooldown")
        and info.get("quota_level") != "red"
        and bool(info.get("can_dispatch") or info.get("is_host"))
    )


def probe_agents(host: str | None = None) -> dict[str, Any]:
    registry = load_registry()
    override = load_local_override()
    active_host = resolve_host(host)
    disabled = set(override.get("disabled_agents") or [])
    custom_bins = override.get("custom_binaries") or {}
    cap_overrides = override.get("agent_capabilities_overrides") or {}
    conc_overrides = override.get("agent_concurrency_overrides") or {}
    now_ts = time.time()
    active_runs_data = load_active_runs(limit=200)
    running_slots: dict[str, int] = {}
    for run_item in active_runs_data.get("runs") or []:
        if run_item.get("status") == "running" and run_item.get("agent"):
            aid = str(run_item["agent"])
            running_slots[aid] = running_slots.get(aid, 0) + 1

    external_usage = _get_usage_summary_cached().get("external") or {}
    today_count = count_today_dispatches(agent_ids=[active_host])[active_host]
    host_dispatches = today_count
    if active_host == "antigravity":
        host_dispatches = max(today_count, external_usage.get("antigravity_subagent", {}).get("dispatch_5h", 0))
    external_first = get_external_first(override)

    results: dict[str, Any] = {}
    for agent_id, spec in (registry.get("agents") or {}).items():
        cli_bin = _find_binary(spec.get("detect_commands") or [], custom_bins.get(agent_id))
        gui_bin = _find_binary(spec.get("gui_fallback_commands") or [])
        is_host = agent_id == active_host
        is_disabled = agent_id in disabled
        eff_caps = list(cap_overrides.get(agent_id, spec.get("capabilities") or []))
        default_conc = _clamp_concurrency(spec.get("max_concurrency", 2), default=2)
        if agent_id in conc_overrides and conc_overrides[agent_id] is not None:
            eff_conc = _clamp_concurrency(conc_overrides[agent_id], default=default_conc)
        else:
            eff_conc = default_conc
        active_slots = running_slots.get(agent_id, 0)

        if is_host:
            status = "active_host"
            can_dispatch = False
            reason = "当前总控主体（默认兜底执行或委派内部子 Agent，避免外部套娃）"
        elif is_disabled:
            status = "disabled"
            can_dispatch = False
            reason = "已在本机设为「暂不使用」（即使检测到也会跳过）"
        elif cli_bin and spec.get("dispatch_cmd"):
            status = "available_cli"
            can_dispatch = True
            reason = f"CLI 就绪，可自动派单 ({cli_bin})"
        elif gui_bin:
            status = "gui_only"
            can_dispatch = False
            reason = f"仅检测到桌面 GUI ({gui_bin})，未安装可编程 CLI，不能自动遥控"
        elif cli_bin:
            status = "cli_no_dispatch"
            can_dispatch = False
            reason = f"检测到命令 ({cli_bin})，但未配置 dispatch_cmd"
        else:
            status = "unavailable"
            can_dispatch = False
            reason = "本机未安装"

        default_weight = get_agent_weight(agent_id, registry, {})
        weight = get_agent_weight(agent_id, registry, override)
        info = {
            "display_name": spec.get("display_name", agent_id),
            "description": spec.get("description", ""),
            "kind": spec.get("kind", "cli"),
            "status": status,
            "detected_on_machine": bool(cli_bin or gui_bin or is_host),
            "disabled": is_disabled,
            "can_dispatch": can_dispatch,
            "is_host": is_host,
            "binary": cli_bin or gui_bin,
            "detect_commands": spec.get("detect_commands") or [],
            "dispatch_cmd": spec.get("dispatch_cmd"),
            "capabilities": eff_caps,
            "default_capabilities": list(spec.get("capabilities") or []),
            "max_concurrency": eff_conc,
            "default_max_concurrency": default_conc,
            "active_slots": active_slots,
            "quota_level": get_quota_level(agent_id, override),
            "cooldown_until": get_cooldown_until(agent_id, override),
            "in_cooldown": is_in_cooldown(agent_id, now_ts, override),
            "reason": reason,
            "default_weight": default_weight,
            "weight": weight,
            "effective_weight": 0.0,
            "effective_share_pct": 0.0,
        }
        if _is_routable(info):
            level_factor = _QUOTA_WEIGHT_FACTOR[info["quota_level"]]
            free_slot_ratio = max(0.1, (eff_conc - active_slots) / max(1, eff_conc))
            host_factor = 0.75 if external_first and is_host else 1.0
            recent_dispatches = (
                host_dispatches if is_host else external_usage.get(agent_id, {}).get("dispatch_5h", 0)
            )
            info["effective_weight"] = (
                weight * level_factor * free_slot_ratio * host_factor / (1.0 + 0.15 * recent_dispatches)
            )
        results[agent_id] = info

    total_weight = sum(info["effective_weight"] for info in results.values())
    if total_weight:
        for info in results.values():
            info["effective_share_pct"] = round(100 * info["effective_weight"] / total_weight, 1)

    return {
        "machine_label": override.get("machine_label", "unknown"),
        "default_host": override.get("default_host", "antigravity"),
        "host": active_host,
        "repo_root": str(REPO_ROOT),
        "agents": results,
    }


def get_external_first(override: dict[str, Any] | None = None) -> bool:
    if override is None:
        override = load_local_override()
    return bool(override.get("external_first", True))


def set_external_first(enabled: bool) -> None:
    def apply(override: dict[str, Any]) -> None:
        override["external_first"] = enabled

    update_local_override(apply)


def compute_plan(host: str | None = None) -> dict[str, Any]:
    routing = load_routing()
    override = load_local_override()
    active_host = resolve_host(host)
    probe = probe_agents(host=active_host)
    agents = probe["agents"]
    prefer_overrides = override.get("role_prefer_overrides") or {}

    external_first = get_external_first(override)
    online_cli_workers = [
        aid for aid, info in agents.items()
        if aid != active_host and _is_routable(info)
    ]
    concurrency_pool: dict[str, int] = {}
    for aid, info in agents.items():
        if info.get("disabled"):
            continue
        if aid == active_host or _is_routable(info):
            concurrency_pool[aid] = max(1, int(info.get("max_concurrency", 2)))

    assignments: dict[str, Any] = {}
    for role_id, role_spec in (routing.get("roles") or {}).items():
        prefer_list = prefer_overrides.get(role_id) or role_spec.get("prefer") or ["self"]
        candidates = _build_candidate_pool(role_id, None, active_host, agents, routing, prefer_overrides)
        chosen_agent = candidates[0] if candidates else None
        execution_mode = "unavailable"
        if chosen_agent is not None:
            execution_mode = "host_self" if chosen_agent == active_host else "dispatch_cli"
        fallback_trace = [f"{aid}: 动态权重 {agents[aid]['effective_weight']:.2f}" for aid in candidates]
        if not candidates:
            fallback_trace.append(f"[{role_id}] 当前无可用候选")

        assignments[role_id] = {
            "title": role_spec.get("title", role_id),
            "scope": role_spec.get("scope") or [],
            "prefer": prefer_list,
            "default_prefer": role_spec.get("prefer") or ["self"],
            "assigned_to": chosen_agent,
            "execution_mode": execution_mode,
            "decision_trace": fallback_trace,
        }

    return {
        "project": routing.get("project", REPO_ROOT.name),
        "machine_label": probe["machine_label"],
        "default_host": probe["default_host"],
        "host": active_host,
        "online_cli_workers": online_cli_workers,
        "concurrency_pool": concurrency_pool,
        "external_first": external_first,
        "assignments": assignments,
    }


def _build_scoped_prompt(
    role_id: str,
    scope: list[str],
    raw_prompt: str,
    owned_files: list[str] | None = None,
) -> str:
    scope_text = ", ".join(scope) if scope else "遵循项目约定"
    lines = [
        "[Agent Hub 自动派单约束]",
        f"- 分配角色: {role_id}",
        f"- 允许修改的目录边界（严禁越界）: {scope_text}",
    ]
    clean_owned = [str(f).strip() for f in (owned_files or []) if str(f).strip()]
    if clean_owned:
        lines.append(f"- 本次子任务独占修改文件（严禁修改清单外文件）: {', '.join(clean_owned)}")
    lines.extend([
        "- 禁止修改 docs/04_V2_AI执行大纲与阶段任务清单.md 与 docs/05_AgentHub_智能额度调度总纲.md（由总控统一回写）",
        "- 你是按单执行的 Worker，任务说明已给出完整范围，严禁再去读取 docs/ 大纲与 HANDOFF.md，直接操作目标文件并跑测。",
        "- 后端自测零污染铁律：若需跑接口冒烟或写库测试，必须在结束前清理/回滚所有临时测试数据（会话/案例/日志），严禁在本地开发库留存任何测试脏数据。",
        "- 请使用简体中文汇报完成内容、修改文件列表及实测结果。",
        "",
        f"[具体任务]\n{raw_prompt.strip()}",
        "",
    ])
    return "\n".join(lines)


_KNOWN_DOTFILES = frozenset({
    ".env",
    ".env.example",
    ".env.local",
    ".env.development",
    ".env.production",
    ".env.test",
    ".gitignore",
    ".gitattributes",
    ".dockerignore",
    ".editorconfig",
    ".npmrc",
    ".nvmrc",
    ".prettierrc",
    ".prettierignore",
    ".eslintrc",
    ".eslintrc.js",
    ".eslintrc.cjs",
    ".eslintrc.json",
    ".babelrc",
    ".cursorignore",
    ".agents",
})
_KNOWN_DOTFILES_CF = frozenset(d.casefold() for d in _KNOWN_DOTFILES)
_KNOWN_FILE_EXTS = frozenset({
    "py", "pyw", "pyi", "js", "jsx", "mjs", "cjs", "ts", "tsx", "mts", "cts",
    "html", "htm", "css", "scss", "sass", "less", "json", "jsonc", "jsonl",
    "yaml", "yml", "toml", "ini", "cfg", "conf", "env", "md", "mdx", "txt",
    "csv", "tsv", "sql", "sh", "bash", "zsh", "ps1", "psm1", "bat", "cmd",
    "xml", "svg", "png", "jpg", "jpeg", "gif", "webp", "ico", "pdf", "lock",
    "log", "go", "rs", "java", "kt", "c", "h", "cpp", "hpp", "cs", "rb", "php",
    "vue", "svelte", "astro", "prisma", "graphql", "proto", "tf", "dockerfile",
    "example", "sample", "bak", "tmp",
})


def _strip_forbidden_clauses(prompt: str) -> str:
    action = r"(?:再去读取|读取|修改|改动|编辑|触碰|动)"
    parenthetical_intent = rf"(?:严禁|禁止|不要|不可|切勿|勿){action}"
    prompt = re.sub(rf"（[^（）\n]*{parenthetical_intent}[^（）\n]*）", " ", prompt)
    prompt = re.sub(rf"\([^()\n]*{parenthetical_intent}[^()\n]*\)", " ", prompt)
    prompt = re.sub(rf"(?:严禁|禁止|不要|不可|切勿){action}[^。；！\n]*", " ", prompt)
    return re.sub(r"do not (?:modify|edit|touch)[^.;!\n]*", " ", prompt, flags=re.IGNORECASE)


def _extract_prompt_paths(prompt: str, limit: int = 12) -> list[str]:
    """Extract concrete repository-relative paths in mention order."""
    sanitized = _strip_forbidden_clauses(prompt)
    # 扩展名必须以字母开头，避免把 13px/1.45 这类比值误提为路径
    pattern = r"(?<![\w./\\:\-])(?:\w:)?(?:[\w.\-]+[/\\])*[\w.\-]*\.[a-zA-Z][\w\-]*(?![\w./\\*?])"
    found: dict[str, str] = {}
    for match in re.finditer(pattern, sanitized):
        path = _normalize_path_pattern(match.group())
        if ":" in path or ".." in path.split("/") or not path:
            continue
        if match.start() and sanitized[match.start() - 1] in "*?":
            continue
        if "/" not in path:
            if path.startswith("."):
                if path.casefold() not in _KNOWN_DOTFILES_CF:
                    continue
            else:
                ext = path.rsplit(".", 1)[-1].casefold()
                if ext not in _KNOWN_FILE_EXTS:
                    continue
        found.setdefault(path.casefold(), path)
    return list(found.values())[:max(0, limit)]


def _resolve_lock_scope(
    role_scope: list[str], owned_files: list[str] | None, prompt: str
) -> list[str]:
    return (
        [path for raw in owned_files or [] if (path := _normalize_path_pattern(raw))]
        or _extract_prompt_paths(prompt)
        or list(role_scope)
    )


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return kernel.GetLastError() == 5  # Access denied is not proof of exit.
        try:
            exit_code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _lease_is_live(run: dict[str, Any], now: float, lease_ttl: float = 60.0) -> bool:
    heartbeat = run.get("heartbeat_ts")
    pid = run.get("pid")
    return (heartbeat is None or now - heartbeat <= lease_ttl) and (
        pid is None or _is_pid_alive(pid)
    )


def _run_lock_scope(run: dict[str, Any]) -> list[str]:
    if run.get("workspace_mode") == "worktree":
        return []
    return run.get("lock_scope") or run.get("owned_files") or []


def reap_stale_locks(lease_ttl: float = 60.0) -> list[str]:
    with _active_runs_file_lock():
        state = _read_active_runs_raw()
        now = time.time()
        released = []
        for run in state["runs"]:
            if run.get("status") in ("running", "waiting_lock") and not _lease_is_live(run, now, lease_ttl):
                run.update(status="abandoned", blocked_by=[])
                released.append(run["run_id"])
        if released:
            _write_active_runs_state(state["runs"], plan_id=state["plan_id"])
        return released


def force_release_lock(run_id: str) -> bool:
    with _active_runs_file_lock():
        state = _read_active_runs_raw()
        for run in state["runs"]:
            if run.get("run_id") == run_id and run.get("status") in ("running", "waiting_lock"):
                run.update(status="abandoned", blocked_by=[])
                _write_active_runs_state(state["runs"], plan_id=state["plan_id"])
                return True
    return False


def acquire_file_lock(
    run_id: str, role: str, agent: str, lock_scope: list[str],
    wait_timeout: float = 60.0, on_conflict: str = "wait", poll_interval: float = 3.0,
    *, run_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    deadline = time.monotonic() + wait_timeout
    started = time.time()
    entry = {
        "started_ts": started, "lock_scope": lock_scope, "workspace_mode": "shared",
        "worktree_path": None, "branch": None, **(run_entry or {}),
        "run_id": run_id, "role": role, "agent": agent, "pid": os.getpid(),
    }
    while True:
        reap_stale_locks()
        with _active_runs_file_lock():
            state = _read_active_runs_raw()
            runs = {run["run_id"]: run for run in state["runs"] if run.get("run_id")}
            previous = runs.get(run_id, {})
            if previous.get("status") == "abandoned":
                return {"ok": False, "error_code": "LOCK_CONFLICT",
                        "conflicts": [], "error": "文件租约已释放"}
            running = [
                run for other_id, run in runs.items()
                if other_id != run_id and run.get("status") == "running"
            ]
            conflicts = [
                run["run_id"] for run in running
                if _files_overlap(lock_scope, _run_lock_scope(run))
            ]
            pending = list(conflicts)
            seen = set()
            while pending:
                blocker = pending.pop()
                if blocker == run_id:
                    break
                if blocker not in seen:
                    seen.add(blocker)
                    blocked_run = runs.get(blocker, {})
                    if blocked_run.get("status") in ("running", "waiting_lock"):
                        pending.extend(blocked_run.get("blocked_by") or [])
            else:
                blocker = None

            now = time.time()
            entry.update(heartbeat_ts=now, blocked_by=conflicts, last_output_ts=None)
            remaining = deadline - time.monotonic()
            wait_expired = previous.get("status") == "waiting_lock" and remaining <= 0
            if not conflicts and not wait_expired:
                entry.update(status="running")
                result = {
                    "ok": True,
                    "blocked_files": list(dict.fromkeys(
                        path for run in running for path in _run_lock_scope(run)
                    )),
                }
            elif blocker == run_id or on_conflict != "wait" or remaining <= 0:
                conflicts = conflicts or previous.get("blocked_by", [])
                entry.update(status="failed", blocked_by=[])
                result = {
                    "ok": False,
                    "error_code": "LOCK_DEADLOCK" if blocker == run_id else "LOCK_CONFLICT",
                    "conflicts": conflicts,
                    "error": f"文件租约冲突，占用任务：{', '.join(conflicts)}",
                }
            else:
                entry.update(status="waiting_lock")
                result = None
            runs[run_id] = dict(previous, **entry)
            _write_active_runs_state(
                list(runs.values()), plan_id=entry.get("plan_id") or state["plan_id"]
            )
        if result is not None:
            return result
        time.sleep(min(max(0.001, poll_interval), remaining, 10.0))


def _dispatch_diff_files(cwd: Path | None = None) -> set[str]:
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", "-z"],
            cwd=str(cwd) if cwd is not None else str(REPO_ROOT),
            capture_output=True,
            check=True,
            timeout=5,
        )
        return set(result.stdout.decode("utf-8", errors="replace").split("\0")) - {""}
    except (OSError, subprocess.SubprocessError):
        return set()


def _safe_slug(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", text.strip())
    return cleaned.strip("._")[:48] or "task"


def _worktree_safe_id(run_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", str(run_id or "").strip())
    return cleaned.strip("_")[:96] or "run"


def _resolve_repo_root(repo_root: Path | None = None) -> Path:
    return Path(repo_root) if repo_root is not None else REPO_ROOT


def _worktrees_root() -> Path:
    return WORKTREES_DIR


def _git_run(
    args: list[str],
    *,
    cwd: Path | str | None = None,
    check: bool = False,
    input_bytes: bytes | None = None,
    timeout: float | None = 60.0,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd is not None else None,
        input=input_bytes,
        capture_output=True,
        check=check,
        timeout=timeout,
    )


def _git_status_porcelain_files(repo_root: Path) -> list[str]:
    result = _git_run(
        ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
        cwd=repo_root, check=True, timeout=15,
    )
    entries = iter(result.stdout.split(b"\0"))
    files: list[str] = []
    for entry in entries:
        if not entry:
            continue
        paths = [entry[3:]]
        if any(code in entry[:2] for code in (b"R", b"C")):
            paths.append(next(entries, b""))
        files.extend(path.decode("utf-8", errors="replace") for path in paths if path)
    return list(dict.fromkeys(files))


def _is_reparse_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        pass
    if os.name == "nt":
        isjunction = getattr(os.path, "isjunction", None)
        try:
            if callable(isjunction) and isjunction(str(path)):
                return True
        except OSError:
            pass
        try:
            st = os.lstat(path)
            if getattr(st, "st_reparse_tag", 0):
                return True
        except OSError:
            pass
    return False


def _link_worktree_junctions(wt_path: Path, repo_root: Path) -> list[str]:
    """Windows 下为依赖目录建立零拷贝 Junction；失败仅记警告。"""
    warnings: list[str] = []
    if os.name != "nt":
        return warnings
    for rel in _WORKTREE_JUNCTION_RELS:
        src = repo_root / rel
        dst = wt_path / rel
        if not src.exists() or dst.exists() or _is_reparse_or_junction(dst):
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            completed = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(dst), str(src)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=30,
            )
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout or "").strip()
                warnings.append(f"junction 失败 {rel}: {detail or completed.returncode}")
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.append(f"junction 失败 {rel}: {exc}")
    return warnings


def _remove_worktree_junctions(wt_path: Path) -> None:
    """仅解除已知依赖联接，绝不递归删除联接目标内容。"""
    for rel in _WORKTREE_JUNCTION_RELS:
        target = wt_path / rel
        if any(_is_reparse_or_junction(parent) for parent in
               (target.parent, target.parent.parent, wt_path)):
            continue
        if not _is_reparse_or_junction(target):
            continue
        if os.name == "nt" and not target.is_symlink():
            subprocess.run(
                ["cmd", "/c", "rmdir", str(target)],
                capture_output=True,
                check=True,
                timeout=30,
            )
        else:
            target.unlink(missing_ok=True)


def _worktree_changed_files(wt_path: Path) -> list[str]:
    files: list[str] = []
    seen: set[str] = set()
    for args in (
        ["git", "-C", str(wt_path), "diff", "--name-only", "-z", "HEAD"],
        ["git", "-C", str(wt_path), "ls-files", "-z", "--others", "--exclude-standard"],
    ):
        try:
            result = _git_run(args, timeout=15)
        except (OSError, subprocess.SubprocessError):
            continue
        for line in result.stdout.decode("utf-8", errors="replace").split("\0"):
            norm = line
            if norm and norm not in seen:
                seen.add(norm)
                files.append(norm)
    return files


def _worktree_diff_stat(wt_path: Path) -> str:
    try:
        result = _git_run(["git", "-C", str(wt_path), "diff", "--stat", "HEAD"], timeout=15)
        text = result.stdout.decode("utf-8", errors="replace").strip()
        untracked = _git_run(
            ["git", "-C", str(wt_path), "ls-files", "--others", "--exclude-standard"],
            timeout=15,
        )
        extras = [
            _normalize_path_pattern(line)
            for line in untracked.stdout.decode("utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        if extras:
            extra_line = f"{len(extras)} untracked file(s)"
            text = f"{text}\n{extra_line}".strip() if text else extra_line
        return text
    except (OSError, subprocess.SubprocessError):
        return ""


def _find_active_run_unlocked(run_id: str) -> dict[str, Any] | None:
    state = _read_active_runs_raw()
    for run in state.get("runs") or []:
        if run.get("run_id") == run_id:
            return dict(run)
    return None


def _update_active_run_fields(run_id: str, **fields: Any) -> dict[str, Any] | None:
    with _active_runs_file_lock():
        state = _read_active_runs_raw()
        updated: dict[str, Any] | None = None
        for idx, run in enumerate(state.get("runs") or []):
            if run.get("run_id") == run_id:
                merged = dict(run)
                merged.update(fields)
                state["runs"][idx] = merged
                updated = merged
                break
        if updated is None:
            return None
        _write_active_runs_state(state["runs"], plan_id=state.get("plan_id"))
        return updated


def _cleanup_worktree_checkout(wt_path: Path, branch: str, repo_root: Path) -> None:
    if wt_path.exists():
        if wt_path.resolve().parent != _worktrees_root().resolve() or _is_reparse_or_junction(wt_path):
            raise ValueError(f"Worktree 路径不在隔离目录内: {wt_path}")
        _remove_worktree_junctions(wt_path)
        _git_run(
            ["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo_root, check=True,
        )
    if branch:
        _git_run(["git", "branch", "-D", "--", branch], cwd=repo_root, check=True, timeout=30)


def create_worktree(
    run_id: str,
    owned_files: list[str],
    *,
    allow_dirty_base: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """为派单任务创建 Git Worktree 物理隔离工作区。"""
    root = _resolve_repo_root(repo_root)
    owned = [_normalize_path_pattern(f) for f in (owned_files or []) if str(f).strip()]
    try:
        dirty_files = _git_status_porcelain_files(root)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error_code": "WORKTREE_CREATE_FAILED", "error": str(exc)}
    dirty_owned = [
        path for path in dirty_files
        if owned and _files_overlap([path], owned)
    ]
    if dirty_owned and not allow_dirty_base:
        return {
            "ok": False,
            "error_code": "DIRTY_WORKTREE_BASE",
            "dirty_files": dirty_owned,
            "error": f"主仓存在未提交改动，拒绝创建 Worktree: {', '.join(dirty_owned)}",
        }

    safe_id = _worktree_safe_id(run_id)
    branch = f"hub/{safe_id}"
    wt_root = _worktrees_root()
    wt_path = wt_root / safe_id
    try:
        wt_root.mkdir(parents=True, exist_ok=True)
        added = _git_run(
            ["git", "worktree", "add", "-b", branch, str(wt_path), "HEAD"],
            cwd=root,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"创建 Worktree 失败: {exc}", "error_code": "WORKTREE_CREATE_FAILED"}
    if added.returncode != 0:
        detail = (added.stderr or added.stdout).decode("utf-8", errors="replace").strip()
        return {
            "ok": False,
            "error_code": "WORKTREE_CREATE_FAILED",
            "error": detail or "git worktree add 失败",
        }

    warnings = _link_worktree_junctions(wt_path, root)
    return {
        "ok": True,
        "run_id": run_id,
        "worktree_path": str(wt_path),
        "branch": branch,
        "warnings": warnings,
    }


def list_worktrees(repo_root: Path | None = None) -> list[dict[str, Any]]:
    """列出 active_runs 中 workspace_mode=worktree 的记录并补充实时状态。"""
    _ = repo_root  # 保留参数以兼容 CLI / 测试注入
    items: list[dict[str, Any]] = []
    for run in _read_active_runs_raw().get("runs") or []:
        if run.get("workspace_mode") != "worktree":
            continue
        wt_raw = run.get("worktree_path")
        wt_path = Path(str(wt_raw)) if wt_raw else None
        exists = bool(wt_path and wt_path.exists())
        changed_files = list(run.get("changed_files") or [])
        diff_stat = str(run.get("diff_stat") or "")
        if exists and wt_path is not None:
            changed_files = _worktree_changed_files(wt_path)
            diff_stat = _worktree_diff_stat(wt_path)
        items.append(
            {
                "run_id": run.get("run_id"),
                "role": run.get("role"),
                "agent": run.get("agent"),
                "status": run.get("status"),
                "workspace_mode": "worktree",
                "worktree_path": str(wt_path) if wt_path else None,
                "branch": run.get("branch"),
                "exists": exists,
                "worktree_status": run.get("worktree_status"),
                "changed_files": changed_files,
                "diff_stat": diff_stat,
                "owned_files": list(run.get("owned_files") or []),
            }
        )
    return items


def merge_worktree(run_id: str, repo_root: Path | None = None) -> dict[str, Any]:
    """将 Worktree 改动以 patch 方式合并回主仓，并清理隔离区。"""
    root = _resolve_repo_root(repo_root)
    with _active_runs_file_lock():
        run = _find_active_run_unlocked(run_id)
    if not run or run.get("workspace_mode") != "worktree":
        return {"ok": False, "error": f"未找到 Worktree 任务 {run_id}", "error_code": "RUN_NOT_FOUND"}
    wt_raw = run.get("worktree_path")
    branch = str(run.get("branch") or "")
    if not wt_raw:
        return {"ok": False, "error": "记录缺少 worktree_path", "error_code": "WORKTREE_MISSING"}
    wt_path = Path(str(wt_raw))
    if run.get("worktree_status") == "merge_cleanup_pending":
        result = _finish_worktree(run_id, wt_path, branch, root, "merged")
        return dict(result, merged_files=list(run.get("changed_files") or []))
    if not wt_path.is_dir() or wt_path.resolve().parent != _worktrees_root().resolve() or _is_reparse_or_junction(wt_path):
        return {"ok": False, "error": f"Worktree 目录不存在: {wt_path}", "error_code": "WORKTREE_MISSING"}

    try:
        excluded = [
            f":(exclude){rel}" for rel in _WORKTREE_JUNCTION_RELS
            if _is_reparse_or_junction(wt_path / rel)
        ]
        _git_run(["git", "-C", str(wt_path), "add", "-A", "--", ".", *excluded], check=True)
        cached = _git_run(
            ["git", "-C", str(wt_path), "diff", "--cached", "--name-only", "-z", "HEAD"],
            check=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"读取 Worktree 改动失败: {exc}"}

    merged_files = [
        path for path in cached.stdout.decode("utf-8", errors="replace").split("\0") if path
    ]
    if not merged_files:
        result = _finish_worktree(run_id, wt_path, branch, root, "merged", changed_files=[], diff_stat="")
        return dict(result, merged_files=[], message="无改动") if result["ok"] else result

    try:
        patch = _git_run(
            ["git", "-C", str(wt_path), "diff", "--cached", "--binary", "HEAD"],
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"生成 patch 失败: {exc}"}

    try:
        check = _git_run(["git", "apply", "--check"], cwd=root, input_bytes=patch.stdout, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"patch 预检异常: {exc}"}
    if check.returncode != 0:
        err_text = (check.stderr or check.stdout).decode("utf-8", errors="replace").strip()
        conflicts = [
            line.strip() for line in err_text.splitlines() if line.strip()
        ] or list(merged_files)
        _update_active_run_fields(run_id, worktree_status="conflict", changed_files=merged_files)
        return {
            "ok": False,
            "error_code": "MERGE_CONFLICT",
            "conflicts": conflicts,
            "error": err_text or "主仓 patch 预检失败，存在冲突",
        }

    try:
        applied = _git_run(["git", "apply"], cwd=root, input_bytes=patch.stdout, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"应用 patch 失败: {exc}"}
    if applied.returncode != 0:
        err_text = (applied.stderr or applied.stdout).decode("utf-8", errors="replace").strip()
        _update_active_run_fields(run_id, worktree_status="conflict", changed_files=merged_files)
        return {
            "ok": False,
            "error_code": "MERGE_CONFLICT",
            "conflicts": [err_text] if err_text else list(merged_files),
            "error": err_text or "主仓应用 patch 失败",
        }

    diff_stat = _worktree_diff_stat(wt_path)
    _update_active_run_fields(
        run_id, worktree_status="merge_cleanup_pending", changed_files=merged_files, diff_stat=diff_stat,
    )
    result = _finish_worktree(run_id, wt_path, branch, root, "merged")
    return dict(result, merged_files=merged_files)


def _finish_worktree(
    run_id: str, wt_path: Path, branch: str, root: Path, status: str, **fields: Any,
) -> dict[str, Any]:
    try:
        _cleanup_worktree_checkout(wt_path, branch, root)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error_code": "WORKTREE_CLEANUP_FAILED", "error": str(exc)}
    _update_active_run_fields(run_id, worktree_status=status, **fields)
    return {"ok": True, "run_id": run_id, "worktree_status": status}


def discard_worktree(run_id: str, repo_root: Path | None = None) -> dict[str, Any]:
    """丢弃 Worktree 改动并清理隔离区。"""
    with _active_runs_file_lock():
        run = _find_active_run_unlocked(run_id)
    if not run or run.get("workspace_mode") != "worktree":
        return {"ok": False, "error": f"未找到 Worktree 任务 {run_id}", "error_code": "RUN_NOT_FOUND"}
    if not run.get("worktree_path"):
        return {"ok": False, "error": "记录缺少 worktree_path", "error_code": "WORKTREE_MISSING"}
    return _finish_worktree(
        run_id, Path(run["worktree_path"]), str(run.get("branch") or ""),
        _resolve_repo_root(repo_root), "discarded",
    )


def prune_worktrees(repo_root: Path | None = None) -> dict[str, Any]:
    """执行 git worktree prune，并清理未被引用的残留目录。"""
    root = _resolve_repo_root(repo_root)
    try:
        _git_run(["git", "worktree", "prune"], cwd=root, check=True)
        listed = _git_run(["git", "worktree", "list", "--porcelain", "-z"], cwd=root, check=True)
        known_paths = {
            Path(entry.removeprefix("worktree ")).resolve()
            for entry in listed.stdout.decode("utf-8", errors="replace").split("\0")
            if entry.startswith("worktree ")
        }
        known_paths.update(
            Path(run["worktree_path"]).resolve()
            for run in _read_active_runs_raw().get("runs") or []
            if run.get("workspace_mode") == "worktree" and run.get("worktree_path")
        )
        removed: list[str] = []
        wt_root = _worktrees_root()
        if wt_root.is_dir():
            for child in wt_root.iterdir():
                if not child.is_dir() or _is_reparse_or_junction(child):
                    continue
                resolved = child.resolve()
                if resolved.parent != wt_root.resolve() or resolved in known_paths or (child / ".git").exists():
                    continue
                _remove_worktree_junctions(child)
                shutil.rmtree(child)
                removed.append(str(child))
        return {"ok": True, "removed": removed, "removed_count": len(removed)}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}


def _terminate_process_tree(proc: subprocess.Popen | None) -> None:
    """终止子进程及其整棵进程树；Windows 优先 taskkill /T，失败再兜底 kill。"""
    if proc is None or proc.poll() is not None:
        return
    pid = getattr(proc, "pid", None)
    if os.name == "nt" and pid:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        if proc.poll() is None:
            proc.kill()
    except (OSError, ProcessLookupError):
        pass


# 严格整行匹配：仅「独立一行 tokens used」且下一行为纯数字（可带千分位）才算结束态，
# 避免源码行号（如 1732:）、引号、代码片段误触发。
_CODEX_TOKENS_USED_RE = re.compile(
    r"(?m)^[ \t]*tokens used[ \t]*\r?\n[ \t]*([\d,]+)[ \t]*$"
)
_CODEX_WRAP_UP_IDLE_SECONDS = 15.0
_CODEX_NETWORK_FAIL_IDLE_SECONDS = 15.0
_CODEX_NETWORK_STALL_RE = re.compile(
    r"(?m)^[ \t]*ERROR:\s*Reconnecting\.\.\.(?:\s*waiting for network|\s*5/5(?:\b[^\n]*)?)[ \t]*$"
)


def _codex_tokens_used_seen(chunks: list[str]) -> bool:
    """仅检查尾部最近输出是否处于 Codex 结束态（独立行 tokens used + 数值）。"""
    if not chunks:
        return False
    tail = "".join(chunks[-16:])[-512:].replace("\r\n", "\n")
    return bool(_CODEX_TOKENS_USED_RE.search(tail))


def _extract_stream_json_result(
    output_text: str,
) -> tuple[str | None, dict | None, str | None]:
    """从 stream-json 输出逐行提取 model、最终 result 文本与 usage 字典。"""
    if not output_text:
        return None, None, None
    result_text: str | None = None
    usage_dict: dict | None = None
    model_name: str | None = None
    for raw_line in output_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "system" and obj.get("subtype") == "init":
            model = obj.get("model")
            if isinstance(model, str):
                model_name = model
        elif obj.get("type") == "result":
            res = obj.get("result")
            result_text = res if isinstance(res, str) else None
            usage = obj.get("usage")
            usage_dict = usage if isinstance(usage, dict) else None
    return result_text, usage_dict, model_name


_USAGE_TOTAL_RE = re.compile(r'"total_tokens"\s*:\s*(\d+)')
_USAGE_INPUT_RE = re.compile(r'"input_tokens"\s*:\s*(\d+)')
_USAGE_OUTPUT_RE = re.compile(r'"output_tokens"\s*:\s*(\d+)')


def _estimate_text_tokens(text: str) -> int:
    """中英混排估算：非 ASCII 字符按 1.5 token/字，ASCII 按 0.25 token/字符；非空至少 1。"""
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_count = len(text) - non_ascii
    return max(1, int(math.ceil(non_ascii * 1.5 + ascii_count * 0.25)))


def _extract_cli_token_usage(
    agent_id: str, output_text: str, prompt_text: str = ""
) -> tuple[int | None, dict | None]:
    """提取单次 CLI 的 Token 消耗：Codex 精确值 > 输出 usage JSON > 中英混排估算。"""
    output_text = output_text or ""
    prompt_text = prompt_text or ""
    if agent_id == "codex":
        matches = list(_CODEX_TOKENS_USED_RE.finditer(output_text.replace("\r\n", "\n")))
        if matches:
            try:
                total = int(matches[-1].group(1).replace(",", ""))
            except ValueError:
                total = None
            if total is not None:
                return total, {"total": total, "estimated": False, "source": "codex_stdout"}
    else:
        _, usage_dict, model_name = _extract_stream_json_result(output_text)
        if isinstance(usage_dict, dict):
            try:
                inp = int(usage_dict.get("inputTokens") or usage_dict.get("input_tokens") or 0)
                out = int(usage_dict.get("outputTokens") or usage_dict.get("output_tokens") or 0)
                cache_read = int(
                    usage_dict.get("cacheReadTokens") or usage_dict.get("cache_read_tokens") or 0
                )
                cache_write = int(
                    usage_dict.get("cacheWriteTokens") or usage_dict.get("cache_write_tokens") or 0
                )
            except (TypeError, ValueError):
                inp = out = cache_read = cache_write = 0
            total = inp + out + cache_read + cache_write
            if total > 0:
                return total, {
                    "input": inp,
                    "output": out,
                    "cache_read": cache_read,
                    "cache_write": cache_write,
                    "total": total,
                    "estimated": False,
                    "source": "cursor_stream_json",
                    **({"model": model_name} if model_name else {}),
                }
        totals = _USAGE_TOTAL_RE.findall(output_text)
        if totals:
            total = int(totals[-1])
            return total, {"total": total, "estimated": False, "source": "usage_json"}
        ins = _USAGE_INPUT_RE.findall(output_text)
        outs = _USAGE_OUTPUT_RE.findall(output_text)
        if ins and outs:
            inp, out = int(ins[-1]), int(outs[-1])
            return inp + out, {
                "input": inp,
                "output": out,
                "total": inp + out,
                "estimated": False,
                "source": "usage_json",
            }
    if prompt_text or output_text:
        inp = _estimate_text_tokens(prompt_text)
        out = _estimate_text_tokens(output_text)
        return inp + out, {
            "input": inp,
            "output": out,
            "total": inp + out,
            "estimated": True,
            "source": "estimated",
        }
    return None, None


def _format_tokens_suffix(tokens_used: int | None, token_breakdown: dict | None) -> str:
    """生成日志 footer 的 ' | tokens=6,401' 片段（估算值带 ~ 前缀）。"""
    if tokens_used is None:
        return ""
    prefix = "~" if (token_breakdown or {}).get("estimated") else ""
    return f" | tokens={prefix}{int(tokens_used):,}"


def _codex_network_stalled(chunks: list[str]) -> bool:
    if not chunks:
        return False
    tail = "".join(chunks[-16:])[-512:].replace("\r\n", "\n")
    return bool(_CODEX_NETWORK_STALL_RE.search(tail))


def _resolve_windows_ps1_command(
    cmd: list[str], *, is_windows: bool | None = None
) -> list[str]:
    """Windows 下将 cursor-agent.CMD 转为直调同目录 cursor-agent.ps1。"""
    win = (os.name == "nt") if is_windows is None else is_windows
    if win and cmd:
        first = Path(cmd[0])
        if first.name.lower() == "cursor-agent.cmd":
            ps1_path = first.with_name("cursor-agent.ps1")
            if ps1_path.is_file():
                return [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(ps1_path),
                    *cmd[1:],
                ]
    return cmd


def execute_dispatch(
    role: str,
    prompt: str,
    host: str | None = None,
    forced_agent: str | None = None,
    timeout: int | None = None,
    dry_run: bool = False,
    task_id: str | None = None,
    plan_id: str | None = None,
    title: str | None = None,
    owned_files: list[str] | None = None,
    depends_on: list[str] | None = None,
    wave: int | None = None,
    wait_timeout: float = 60.0,
    on_conflict: str = "wait",
    idle_timeout: float = 180.0,
    worktree: bool = False,
    worktree_on_conflict: bool = False,
    allow_dirty_base: bool = False,
) -> tuple[int, dict[str, Any]]:
    registry = load_registry()
    routing = load_routing()
    active_host = resolve_host(host)
    plan = compute_plan(host=active_host)

    role_plan = plan["assignments"].get(role)
    if not role_plan:
        if forced_agent or role == "general":
            role_plan = {
                "title": role,
                "scope": list(owned_files or []),
                "assigned_to": forced_agent or active_host,
            }
        else:
            return 2, {"ok": False, "error": f"未知角色: {role}"}

    target_agent = forced_agent or role_plan["assigned_to"]
    if target_agent is None:
        return 2, {"ok": False, "error": f"[{role}] 当前无可用候选"}
    probe = probe_agents(host=active_host)["agents"]
    role_scope = role_plan["scope"]
    lock_scope = _resolve_lock_scope(role_scope, owned_files, prompt)
    inferred_files = owned_files or _extract_prompt_paths(prompt)
    final_prompt = _build_scoped_prompt(role, role_scope, prompt, owned_files=inferred_files)

    if target_agent == active_host or target_agent == "self":
        return 0, {
            "ok": True,
            "mode": "host_self",
            "role": role,
            "task_id": task_id,
            "plan_id": plan_id,
            "assigned_to": active_host,
            "message": f"该角色当前路由给总控主体 [{active_host}] 自行执行或委派内部子 Agent，避免外部 CLI 套娃。",
            "scoped_prompt": final_prompt,
        }

    agent_info = probe.get(target_agent)
    agent_spec = (registry.get("agents") or {}).get(target_agent)
    if not agent_info or not agent_spec or not agent_info["can_dispatch"]:
        return 0, {
            "ok": False,
            "mode": "fallback_to_host",
            "role": role,
            "task_id": task_id,
            "plan_id": plan_id,
            "requested_agent": target_agent,
            "reason": agent_info["reason"] if agent_info else "未注册该智能体",
            "message": f"目标智能体 [{target_agent}] 当前不可自动派单，已降级由总控主体 [{active_host}] 兜底。",
            "scoped_prompt": final_prompt,
        }

    cmd_template = agent_spec["dispatch_cmd"]
    binary_path = agent_info["binary"]
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    uniq = uuid.uuid4().hex[:6]
    slug = f"_{_safe_slug(task_id)}" if task_id else ""
    log_path = RUNS_DIR / f"{ts}{slug}_{role}_{target_agent}_{uniq}.log"
    prompt_path = RUNS_DIR / f"{ts}{slug}_{role}_{target_agent}_{uniq}.prompt.md"

    def prepare_command(final_prompt: str) -> tuple[bool, list[str]]:
        use_stdin_prompt = bool(agent_spec.get("stdin_prompt", False))
        prompt_arg = final_prompt
        if not use_stdin_prompt and ("\n" in final_prompt or len(final_prompt) > 1000):
            # Windows .cmd wrapper 会把带换行符的多行参数在首行截断，改为落盘任务文件并传单行绝对路径指令
            prompt_arg = (
                f"请完整读取并直接执行任务文件 {prompt_path} 中的全部要求，"
                f"严格遵守文件内的目录边界锁与验收标准，无需反问确认，完成后直接汇报修改文件与实测结果。"
            )

        cmd = [
            binary_path if part == "{bin}" else (prompt_arg if part == "{prompt}" else part)
            for part in cmd_template
        ]
        if cmd and cmd[0] == target_agent and binary_path:
            cmd[0] = binary_path
        cmd = _resolve_windows_ps1_command(cmd)
        return use_stdin_prompt, cmd

    eff_timeout = timeout or int(routing.get("default_timeout_seconds", 600))

    if dry_run:
        use_stdin_prompt, cmd = prepare_command(final_prompt)
        return 0, {
            "ok": True,
            "mode": "dry_run",
            "role": role,
            "task_id": task_id,
            "plan_id": plan_id,
            "assigned_to": target_agent,
            "command_preview": [c if len(c) < 160 else c[:160] + "...<truncated>" for c in cmd],
            "stdin_prompt": use_stdin_prompt,
            "timeout_seconds": eff_timeout,
            "scoped_prompt": final_prompt,
        }

    task_id = task_id or uniq
    if not title:
        for line in prompt.splitlines():
            summary = line.strip().lstrip("#- ").strip()
            if summary and not (summary.startswith("[") and summary.endswith("]")):
                title = summary[:36]
                break
    started = time.time()
    started_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    run_id = f"{plan_id or 'single'}:{task_id or log_path.stem}:{target_agent}:{uniq}"
    header = (
        f"\n==================== [{started_str}] 开始派单 ====================\n"
        f"角色: {role} | 执行 Agent: {target_agent} | 任务: {task_id or '-'} | 日志: {log_path.name}\n"
        f"================================================================\n"
    )
    active_entry: dict[str, Any] = {
        "run_id": run_id,
        "plan_id": plan_id,
        "task_id": task_id,
        "title": title or role,
        "role": role,
        "capability": role,
        "agent": target_agent,
        "wave": wave,
        "status": "running",
        "log_file": log_path.name,
        "owned_files": list(inferred_files),
        "depends_on": list(depends_on or []),
        "started_at": started_str,
        "started_ts": started,
        "pid": None,
    }
    use_worktree = worktree
    if worktree:
        active_entry["workspace_mode"] = "worktree"
    lease = acquire_file_lock(
        run_id, role, target_agent, [] if worktree else lock_scope, wait_timeout,
        "fail" if worktree_on_conflict else on_conflict, run_entry=active_entry,
    )
    if not lease["ok"]:
        if worktree_on_conflict and lease.get("error_code") in ("LOCK_CONFLICT", "LOCK_DEADLOCK"):
            use_worktree = True
            _upsert_active_run(
                {
                    "run_id": run_id,
                    "status": "running",
                    "blocked_by": [],
                    "workspace_mode": "worktree",
                    "error_code": None,
                    "error": None,
                },
                plan_id=plan_id,
            )
        else:
            return 1, dict(lease, run_id=run_id, task_id=task_id, plan_id=plan_id)

    blocked_files = [] if use_worktree else list(lease.get("blocked_files") or [])
    final_prompt += "\n[当前被其他并发任务锁定的禁碰文件清单]\n"
    final_prompt += "\n".join(f"- {path}" for path in blocked_files) or "（无）"
    use_stdin_prompt, cmd = prepare_command(final_prompt)
    started = time.time()

    output_chunks: list[str] = []
    timed_out = False
    stalled = False
    codex_network_stalled = False
    codex_wrapped_up = False
    proc = None
    out_of_scope_files: list[str] = []
    returncode = -1
    duration = 0.0
    spawn_error: str | None = None
    tokens_used: int | None = None
    token_breakdown: dict | None = None
    last_output_ts = None
    wt_path: Path | None = None
    wt_branch: str | None = None

    if use_worktree:
        wt_res = create_worktree(
            run_id,
            list(inferred_files),
            allow_dirty_base=allow_dirty_base,
        )
        if not wt_res.get("ok"):
            _upsert_active_run(
                {
                    "run_id": run_id,
                    "status": "failed",
                    "error": wt_res.get("error"),
                    "error_code": wt_res.get("error_code"),
                },
                plan_id=plan_id,
            )
            return 1, dict(wt_res, run_id=run_id, task_id=task_id, plan_id=plan_id)
        wt_path = Path(str(wt_res["worktree_path"]))
        wt_branch = str(wt_res.get("branch") or "")
        _upsert_active_run(
            {
                "run_id": run_id,
                "workspace_mode": "worktree",
                "worktree_path": str(wt_path),
                "branch": wt_branch,
                "worktree_status": "running",
                "status": "running",
            },
            plan_id=plan_id,
        )

    popen_kwargs: dict[str, Any] = {
        "cwd": str(wt_path) if wt_path is not None else str(REPO_ROOT),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if not use_stdin_prompt:
        popen_kwargs["stdin"] = subprocess.DEVNULL
    else:
        popen_kwargs["stdin"] = subprocess.PIPE
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    try:
        before_diff = _dispatch_diff_files(wt_path)
        prompt_path.write_text(final_prompt, encoding="utf-8")
        with log_path.open("w", encoding="utf-8") as run_fp:
            run_fp.write(header)
            run_fp.flush()
            _append_live_log(header)
            if wt_path is not None:
                for warning in wt_res["warnings"]:
                    log_warning = f"[Worktree] {warning}\n"
                    run_fp.write(log_warning)
                    _append_live_log(log_warning)

            proc = subprocess.Popen(cmd, **popen_kwargs)
            _save_json_atomic(
                ACTIVE_RUN_PATH,
                {
                    "status": "running",
                    "role": role,
                    "agent": target_agent,
                    "task_id": task_id,
                    "plan_id": plan_id,
                    "log_file": log_path.name,
                    "started_at": started_str,
                    "pid": proc.pid,
                },
            )
            _upsert_active_run({"run_id": run_id, "pid": proc.pid}, plan_id=plan_id)

            def send_prompt() -> None:
                if proc.stdin is not None:
                    try:
                        with proc.stdin:
                            proc.stdin.write(final_prompt)
                    except (OSError, ValueError):
                        pass

            execution_start = time.monotonic()
            last_output = execution_start
            next_heartbeat = execution_start
            has_output = threading.Event()

            def _pump_output() -> None:
                nonlocal last_output, last_output_ts
                assert proc.stdout is not None
                tag = f"{task_id}:" if task_id else ""
                prefix = f"[{tag}{role}->{target_agent}] "
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                with proc.stdout:
                    while chunk := os.read(proc.stdout.fileno(), 8192):
                        last_output = time.monotonic()
                        last_output_ts = time.time()
                        has_output.set()
                        text = decoder.decode(chunk)
                        output_chunks.append(text)
                        run_fp.write(text)
                        run_fp.flush()
                        _append_live_log(prefix + text)
                    text = decoder.decode(b"", final=True)
                    output_chunks.append(text)
                    run_fp.write(text)

            reader = threading.Thread(target=_pump_output, daemon=True)
            reader.start()
            if use_stdin_prompt:
                threading.Thread(target=send_prompt, daemon=True).start()

            codex_seen_tokens = False
            while proc.poll() is None:
                now = time.monotonic()
                if now >= next_heartbeat or has_output.is_set():
                    has_output.clear()
                    with contextlib.suppress(OSError):
                        _upsert_active_run({
                            "run_id": run_id,
                            "heartbeat_ts": time.time(),
                            "last_output_ts": last_output_ts,
                        }, plan_id=plan_id)
                    next_heartbeat = now + 10
                elapsed = now - execution_start
                idle = now - last_output
                if target_agent == "codex":
                    # 每轮动态检测尾部结束态：后续出现新输出则自然不再匹配，不永久锁死
                    codex_seen_tokens = _codex_tokens_used_seen(output_chunks)
                codex_network_stall = (
                    target_agent == "codex" and _codex_network_stalled(output_chunks)
                )
                if (
                    target_agent == "codex"
                    and codex_seen_tokens
                    and idle >= _CODEX_WRAP_UP_IDLE_SECONDS
                ):
                    # Codex 已输出 tokens used 后闲置，按正常完成收口，避免白等超时报 124
                    timed_out = False
                    stalled = False
                    codex_wrapped_up = True
                    _terminate_process_tree(proc)
                    with contextlib.suppress(Exception):
                        proc.wait(timeout=5)
                    break
                if (
                    codex_network_stall
                    and idle >= _CODEX_NETWORK_FAIL_IDLE_SECONDS
                ):
                    # 网络断连重连卡死：快速失败触发 Failover，无需干等 180s
                    timed_out = False
                    stalled = True
                    codex_network_stalled = True
                    _terminate_process_tree(proc)
                    with contextlib.suppress(Exception):
                        proc.wait(timeout=5)
                    break
                if elapsed >= eff_timeout or idle >= idle_timeout:
                    timed_out = elapsed >= eff_timeout
                    stalled = not timed_out
                    _terminate_process_tree(proc)
                    with contextlib.suppress(Exception):
                        proc.wait(timeout=5)
                    break
                wait_budget = min(0.25, eff_timeout - elapsed, idle_timeout - idle)
                if target_agent == "codex" and codex_seen_tokens:
                    wait_budget = min(wait_budget, max(0.05, _CODEX_WRAP_UP_IDLE_SECONDS - idle))
                if codex_network_stall:
                    wait_budget = min(
                        wait_budget, max(0.05, _CODEX_NETWORK_FAIL_IDLE_SECONDS - idle)
                    )
                try:
                    proc.wait(timeout=max(0.05, wait_budget))
                except subprocess.TimeoutExpired:
                    pass
            reader.join(timeout=5)
            if codex_wrapped_up:
                returncode = 0
            else:
                returncode = 124 if timed_out else 1 if stalled else proc.returncode

            duration = round(time.time() - started, 2)
            ended_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            tokens_used, token_breakdown = _extract_cli_token_usage(
                target_agent, "".join(output_chunks), final_prompt
            )
            done_label = "执行完成(自动收口)" if codex_wrapped_up else "执行完成"
            stalled_label = "网络断连卡死" if codex_network_stalled else "无输出卡死"
            footer = (
                f"\n-------------------- [{ended_str}] "
                f"{stalled_label if stalled else '执行超时' if timed_out else (done_label if returncode == 0 else f'执行异常(exit={returncode})')} "
                f"耗时 {duration}s{_format_tokens_suffix(tokens_used, token_breakdown)} --------------------\n"
            )
            run_fp.write(footer)
            run_fp.flush()
            _append_live_log(footer)
    except Exception as exc:
        spawn_error = str(exc)
        duration = round(time.time() - started, 2)
        returncode = -1
        _append_live_log(f"[{role}->{target_agent}] 启动进程异常: {spawn_error}\n")
    finally:
        if proc is not None and proc.poll() is None:
            _terminate_process_tree(proc)
            with contextlib.suppress(Exception):
                proc.wait(timeout=5)
        if proc is not None:
            out_of_scope_files = sorted(
                path for path in _dispatch_diff_files(wt_path) - before_diff
                if any(not _files_overlap([path], scope) for scope in (role_scope, lock_scope) if scope)
            )
        final_status = "stalled" if stalled else "timeout" if timed_out else (
            "done" if returncode == 0 else "failed"
        )
        ended_now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        full_output = "".join(output_chunks)
        if tokens_used is None and full_output:
            tokens_used, token_breakdown = _extract_cli_token_usage(
                target_agent, full_output, final_prompt
            )
        wt_update: dict[str, Any] = {}
        if use_worktree and wt_path is not None and returncode == 0:
            changed_files = _worktree_changed_files(wt_path)
            diff_stat = _worktree_diff_stat(wt_path)
            wt_update = {
                "changed_files": changed_files,
                "diff_stat": diff_stat,
                "worktree_status": "ready_to_merge" if changed_files else "clean",
                "workspace_mode": "worktree",
                "worktree_path": str(wt_path),
                "branch": wt_branch,
            }
        elif use_worktree and wt_path is not None:
            wt_update = {
                "workspace_mode": "worktree",
                "worktree_path": str(wt_path),
                "branch": wt_branch,
                "worktree_status": "failed" if final_status != "done" else "running",
            }
        _save_json_atomic(
            ACTIVE_RUN_PATH,
            {
                "status": final_status,
                "role": role,
                "agent": target_agent,
                "task_id": task_id,
                "plan_id": plan_id,
                "log_file": log_path.name,
                "started_at": started_str,
                "ended_at": ended_now,
                "duration_seconds": duration,
                "returncode": returncode,
                "tokens_used": tokens_used,
                "token_breakdown": token_breakdown,
            },
        )
        _upsert_active_run(
            {
                "run_id": run_id,
                "status": final_status,
                "ended_at": ended_now,
                "duration_seconds": duration,
                "returncode": returncode,
                "tokens_used": tokens_used,
                "token_breakdown": token_breakdown,
                "out_of_scope_files": out_of_scope_files,
                "last_output_ts": last_output_ts,
                **wt_update,
                **({"error": spawn_error} if spawn_error else {}),
            },
            plan_id=plan_id,
        )

    if spawn_error:
        return 1, {
            "ok": False,
            "mode": "dispatch_cli",
            "run_id": run_id,
            "role": role,
            "task_id": task_id,
            "plan_id": plan_id,
            "assigned_to": target_agent,
            "returncode": returncode,
            "error": f"进程启动失败: {spawn_error}",
            "duration_seconds": duration,
            "tokens_used": tokens_used,
            "token_breakdown": token_breakdown,
            "log_file": str(log_path),
            "output_tail": full_output.strip()[-2000:],
            "out_of_scope_files": out_of_scope_files,
        }

    if stalled:
        with log_path.open(encoding="utf-8", errors="replace") as log:
            tail_lines = collections.deque(log, maxlen=20)
        return returncode, {
            "ok": False, "mode": "dispatch_cli", "run_id": run_id,
            "role": role, "task_id": task_id, "plan_id": plan_id,
            "assigned_to": target_agent, "returncode": returncode,
            "error_code": "CODEX_NETWORK_STALL" if codex_network_stalled else "STALLED_NO_OUTPUT",
            "error": "Codex 网络断连重连卡死" if codex_network_stalled else f"连续 {idle_timeout:g} 秒无输出",
            "duration_seconds": duration,
            "tokens_used": tokens_used,
            "token_breakdown": token_breakdown,
            "log_file": str(log_path),
            "output_tail": "".join(tail_lines).rstrip(),
            "out_of_scope_files": out_of_scope_files,
        }

    if timed_out:
        return 124, {
            "ok": False,
            "mode": "dispatch_cli",
            "run_id": run_id,
            "role": role,
            "task_id": task_id,
            "plan_id": plan_id,
            "assigned_to": target_agent,
            "returncode": returncode,
            "error": f"执行超时（超过 {eff_timeout} 秒）",
            "duration_seconds": duration,
            "tokens_used": tokens_used,
            "token_breakdown": token_breakdown,
            "log_file": str(log_path),
            "output_tail": full_output.strip()[-2000:],
            "out_of_scope_files": out_of_scope_files,
        }

    result_text, _, _ = _extract_stream_json_result(full_output)
    if result_text and result_text.strip():
        tail = result_text.strip()[-2500:]
    else:
        tail = full_output.strip()[-2500:]
    if returncode != 0 and is_rate_limit_error(full_output[-4000:]):
        cooldown_until = set_cooldown(target_agent)
        _append_live_log(f"[{role}->{target_agent}] 命中限流/额度错误，进入冷却至 {dt.datetime.fromtimestamp(cooldown_until):%H:%M:%S}\n")
        return returncode, {
            "ok": False,
            "mode": "dispatch_cli",
            "run_id": run_id,
            "role": role,
            "task_id": task_id,
            "plan_id": plan_id,
            "assigned_to": target_agent,
            "returncode": returncode,
            "rate_limited": True,
            "cooldown_until": cooldown_until,
            "error": f"{target_agent} 触发 429/quota/rate limit，已冷却 {DEFAULT_COOLDOWN_SECONDS // 60} 分钟",
            "duration_seconds": duration,
            "tokens_used": tokens_used,
            "token_breakdown": token_breakdown,
            "log_file": str(log_path),
            "output_tail": tail,
            "out_of_scope_files": out_of_scope_files,
        }
    return (0 if returncode == 0 else returncode), {
        "ok": returncode == 0,
        "mode": "dispatch_cli",
        "run_id": run_id,
        "role": role,
        "task_id": task_id,
        "plan_id": plan_id,
        "assigned_to": target_agent,
        "returncode": returncode,
        "duration_seconds": duration,
        "tokens_used": tokens_used,
        "token_breakdown": token_breakdown,
        "log_file": str(log_path),
        "output_tail": tail,
        "out_of_scope_files": out_of_scope_files,
    }


# ---------------- Dynamic DAG Parallel Scheduler ----------------

def _normalize_path_pattern(raw: str) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = re.sub(r"/+", "/", s)
    return s


def _extract_dir_prefix(norm_lower: str) -> str | None:
    if norm_lower in ("*", "**", "./", "/"):
        return ""
    if norm_lower.endswith("/**"):
        base = norm_lower[:-3].rstrip("/")
        return (base + "/") if base else ""
    if norm_lower.endswith("/"):
        return norm_lower
    return None


def _segment_overlap(seg_a: str, seg_b: str) -> bool:
    if seg_a == seg_b or seg_a in ("*", "**") or seg_b in ("*", "**"):
        return True
    if fnmatch.fnmatchcase(seg_a, seg_b) or fnmatch.fnmatchcase(seg_b, seg_a):
        return True
    has_wild_a = any(ch in seg_a for ch in "*?[")
    has_wild_b = any(ch in seg_b for ch in "*?[")
    if has_wild_a and has_wild_b:
        # 比较通配符前的静态前缀与末尾静态后缀是否互斥
        pre_a = re.split(r"[*?[]", seg_a, maxsplit=1)[0]
        pre_b = re.split(r"[*?[]", seg_b, maxsplit=1)[0]
        if pre_a and pre_b and not (pre_a.startswith(pre_b) or pre_b.startswith(pre_a)):
            return False
        suf_a = re.split(r"[*?\]]", seg_a)[-1]
        suf_b = re.split(r"[*?\]]", seg_b)[-1]
        if suf_a and suf_b and not (suf_a.endswith(suf_b) or suf_b.endswith(suf_a)):
            return False
        return True
    return False


def _patterns_overlap(raw_a: str, raw_b: str) -> bool:
    norm_a = _normalize_path_pattern(raw_a)
    norm_b = _normalize_path_pattern(raw_b)
    if not norm_a or not norm_b:
        return False

    a = norm_a.lower()
    b = norm_b.lower()
    if a == b:
        return True

    # 1. 目录前缀（dir/ 或 dir/**）包含检查
    pref_a = _extract_dir_prefix(a)
    pref_b = _extract_dir_prefix(b)
    if pref_a is not None:
        if pref_a == "":
            return True
        if b == pref_a.rstrip("/") or b.startswith(pref_a):
            return True
        if pref_b is not None and (pref_b == "" or pref_a.startswith(pref_b) or pref_b.startswith(pref_a)):
            return True
    if pref_b is not None:
        if pref_b == "":
            return True
        if a == pref_b.rstrip("/") or a.startswith(pref_b):
            return True

    # 2. 直接 fnmatch 互相匹配（把 /** 映射为 /* 兼容嵌套路径）
    a_glob = a[:-3] + "/*" if a.endswith("/**") else a
    b_glob = b[:-3] + "/*" if b.endswith("/**") else b
    if fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a):
        return True
    if fnmatch.fnmatchcase(a, b_glob) or fnmatch.fnmatchcase(b, a_glob):
        return True

    # 3. 含通配符的分段相交判定（例如 apps/*/page.tsx vs apps/web/*.tsx）
    has_wild_a = any(ch in a for ch in "*?[")
    has_wild_b = any(ch in b for ch in "*?[")
    if has_wild_a and has_wild_b:
        parts_a = [p for p in a.strip("/").split("/") if p]
        parts_b = [p for p in b.strip("/").split("/") if p]
        if "**" not in parts_a and "**" not in parts_b:
            if len(parts_a) == len(parts_b):
                return all(_segment_overlap(sa, sb) for sa, sb in zip(parts_a, parts_b))
            return False
        # 含 ** 时比对静态祖先前缀
        static_a: list[str] = []
        for p in parts_a:
            if any(ch in p for ch in "*?["):
                break
            static_a.append(p)
        static_b: list[str] = []
        for p in parts_b:
            if any(ch in p for ch in "*?["):
                break
            static_b.append(p)
        min_len = min(len(static_a), len(static_b))
        return static_a[:min_len] == static_b[:min_len]

    return False


def _files_overlap(files_a: list[str], files_b: list[str]) -> list[str]:
    conflicts: list[str] = []
    seen: set[str] = set()
    for raw_a in files_a or []:
        na = _normalize_path_pattern(raw_a)
        if not na:
            continue
        for raw_b in files_b or []:
            nb = _normalize_path_pattern(raw_b)
            if not nb:
                continue
            if _patterns_overlap(na, nb):
                desc = na if na.lower() == nb.lower() else f"{na} <-> {nb}"
                if desc not in seen:
                    seen.add(desc)
                    conflicts.append(desc)
    return conflicts


def _build_candidate_pool(
    capability: str,
    preferred_agent: str | None,
    active_host: str,
    agents: dict[str, Any],
    routing: dict[str, Any],
    prefer_overrides: dict[str, Any],
) -> list[str]:
    role_spec = (routing.get("roles") or {}).get(capability) or {}
    prefer_list = prefer_overrides.get(capability) or role_spec.get("prefer") or ["self"]
    ordered = dict.fromkeys(
        active_host if aid == "self" else aid
        for aid in [preferred_agent, *prefer_list, *agents]
    )
    candidates = [
        aid for aid in ordered
        if aid in agents
        and (capability == "general" or capability in (agents[aid].get("capabilities") or []))
    ]
    ranked = _rank_candidates(candidates, agents)
    preferred = active_host if preferred_agent == "self" else preferred_agent
    if preferred in ranked:
        ranked.remove(preferred)
        ranked.insert(0, preferred)
    return ranked


def _rank_candidates(candidates: list[str], agents: dict[str, Any]) -> list[str]:
    """按动态权重降序排列，同分保留候选原始顺序。"""
    return sorted(
        (aid for aid in candidates if _is_routable(agents[aid])),
        key=lambda aid: agents[aid]["effective_weight"],
        reverse=True,
    )


def schedule_plan(plan_spec: dict[str, Any], host: str | None = None) -> dict[str, Any]:
    if not isinstance(plan_spec, dict):
        return {"ok": False, "error": "plan_spec 必须为 JSON 对象"}

    raw_tasks = plan_spec.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        return {"ok": False, "error": "plan_spec.tasks 不能为空列表"}

    # 校验 task id 唯一性与规范化任务结构
    task_map: dict[str, dict[str, Any]] = {}
    task_order: list[str] = []
    for idx, item in enumerate(raw_tasks):
        if not isinstance(item, dict):
            return {"ok": False, "error": f"第 {idx + 1} 个任务必须为 JSON 对象"}
        tid = str(item.get("id") or "").strip()
        if not tid:
            return {"ok": False, "error": f"第 {idx + 1} 个任务缺少有效的 id"}
        if tid in task_map:
            return {"ok": False, "error": f"存在重复的任务 id: {tid}"}
        deps_raw = item.get("depends_on") or []
        if not isinstance(deps_raw, list):
            return {"ok": False, "error": f"任务 {tid} 的 depends_on 必须为数组"}
        deps = [str(d).strip() for d in deps_raw if str(d).strip()]
        owned_raw = item.get("owned_files") or []
        if not isinstance(owned_raw, list):
            return {"ok": False, "error": f"任务 {tid} 的 owned_files 必须为数组"}
        owned = [_normalize_path_pattern(f) for f in owned_raw if _normalize_path_pattern(f)]
        complexity = str(item.get("complexity") or "medium").strip().lower()
        if complexity not in COMPLEXITY_LEVELS:
            return {"ok": False, "error": f"任务 {tid} 的 complexity 必须为 {'/'.join(COMPLEXITY_LEVELS)}"}

        task_map[tid] = {
            "id": tid,
            "title": str(item.get("title") or tid).strip(),
            "capability": str(item.get("capability") or "general").strip() or "general",
            "complexity": complexity,
            "depends_on": deps,
            "owned_files": owned,
            "prompt": item.get("prompt"),
            "prompt_file": item.get("prompt_file"),
            "preferred_agent": str(item.get("preferred_agent") or "").strip() or None,
            "timeout": item.get("timeout"),
        }
        task_order.append(tid)

    # 校验 depends_on 引用存在且无自依赖
    for tid in task_order:
        for dep in task_map[tid]["depends_on"]:
            if dep == tid:
                return {"ok": False, "error": f"任务 {tid} 不能依赖自身"}
            if dep not in task_map:
                return {"ok": False, "error": f"任务 {tid} 依赖了不存在的任务 id: {dep}"}

    # 拓扑排序检测循环依赖（Kahn 算法）
    in_degree: dict[str, int] = {tid: len(set(task_map[tid]["depends_on"])) for tid in task_order}
    dependents: dict[str, list[str]] = {tid: [] for tid in task_order}
    for tid in task_order:
        for dep in set(task_map[tid]["depends_on"]):
            dependents[dep].append(tid)

    queue = [tid for tid in task_order if in_degree[tid] == 0]
    visited_count = 0
    while queue:
        cur = queue.pop(0)
        visited_count += 1
        for nxt in dependents[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if visited_count < len(task_order):
        cycle_nodes = [tid for tid in task_order if in_degree[tid] > 0]
        return {"ok": False, "error": f"检测到循环依赖，涉及任务: {', '.join(cycle_nodes)}"}

    # 按依赖与文件级互斥动态划分波次
    effective_deps: dict[str, set[str]] = {tid: set(task_map[tid]["depends_on"]) for tid in task_order}
    implicit_deps: dict[str, list[str]] = {tid: [] for tid in task_order}
    completed_ids: set[str] = set()
    remaining_ids: list[str] = list(task_order)
    auto_serialized_conflicts: list[dict[str, Any]] = []
    raw_waves: list[list[str]] = []

    while remaining_ids:
        ready = [tid for tid in remaining_ids if effective_deps[tid].issubset(completed_ids)]
        if not ready:
            return {"ok": False, "error": "波次调度发生意外死锁，请检查依赖定义"}

        kept: list[str] = []
        for tid in ready:
            cand_owned = task_map[tid]["owned_files"]
            conflicted = False
            for kept_id in kept:
                overlap = _files_overlap(task_map[kept_id]["owned_files"], cand_owned)
                if overlap:
                    auto_serialized_conflicts.append({
                        "task_a": kept_id,
                        "task_b": tid,
                        "overlap": overlap,
                        "action": "auto_serialized",
                    })
                    effective_deps[tid].add(kept_id)
                    if kept_id not in implicit_deps[tid]:
                        implicit_deps[tid].append(kept_id)
                    conflicted = True
                    break
            if not conflicted:
                kept.append(tid)

        raw_waves.append(kept)
        completed_ids.update(kept)
        kept_set = set(kept)
        remaining_ids = [tid for tid in remaining_ids if tid not in kept_set]

    # 动态选将与并发负载均衡
    active_host = resolve_host(host)
    probe = probe_agents(host=active_host)
    agents = probe["agents"]
    routing = load_routing()
    override = load_local_override()
    prefer_overrides = override.get("role_prefer_overrides") or {}

    plan_id = str(plan_spec.get("plan_id") or "").strip() or f"plan_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}"
    plan_name = str(plan_spec.get("name") or "").strip() or plan_id
    failover_enabled = bool(plan_spec.get("failover", True))

    total_assigned: dict[str, int] = {aid: 0 for aid in agents}
    scheduled_waves: list[dict[str, Any]] = []

    for wave_idx, wave_tids in enumerate(raw_waves, start=1):
        wave_load: dict[str, int] = {
            aid: int(info.get("active_slots", 0)) for aid, info in agents.items()
        }
        wave_tasks: list[dict[str, Any]] = []

        for tid in wave_tids:
            t = task_map[tid]
            cap = t["capability"]
            candidates = _build_candidate_pool(
                capability=cap,
                preferred_agent=t["preferred_agent"],
                active_host=active_host,
                agents=agents,
                routing=routing,
                prefer_overrides=prefer_overrides,
            )

            if not candidates:
                return {"ok": False, "error": f"任务 {tid} 的 [{cap}] 当前无可用候选"}

            chosen_agent: str | None = None
            overflowed = False
            for idx_cand, aid in enumerate(candidates):
                max_conc = max(1, int(agents.get(aid, {}).get("max_concurrency", 2)))
                if wave_load.get(aid, 0) < max_conc:
                    chosen_agent = aid
                    overflowed = idx_cand > 0
                    break

            all_full = False
            if chosen_agent is None:
                all_full = True
                chosen_agent = min(
                    candidates,
                    key=lambda aid: wave_load[aid] / agents[aid]["max_concurrency"],
                )

            wave_load[chosen_agent] = wave_load.get(chosen_agent, 0) + 1
            total_assigned[chosen_agent] = total_assigned.get(chosen_agent, 0) + 1
            chosen_max = max(1, int(agents.get(chosen_agent, {}).get("max_concurrency", 2)))
            cur_used = wave_load[chosen_agent]

            execution_mode = "host_self" if chosen_agent == active_host else "dispatch_cli"
            fallback_candidates = [c for c in candidates if c != chosen_agent]

            if all_full:
                reason = f"所有候选槽位已满，按最低负载比分配给 {chosen_agent}（槽位 {cur_used}/{chosen_max}）"
            elif overflowed:
                reason = f"高优先级候选槽位已满，动态负载均衡溢出至 {chosen_agent}（槽位 {cur_used}/{chosen_max}）"
            else:
                reason = f"按 [{cap}] 能力路由分配给 {chosen_agent}（槽位 {cur_used}/{chosen_max}）"

            wave_tasks.append({
                "id": tid,
                "title": t["title"],
                "capability": cap,
                "complexity": t["complexity"],
                "depends_on": list(t["depends_on"]),
                "implicit_depends_on": list(implicit_deps[tid]),
                "owned_files": list(t["owned_files"]),
                "prompt": t["prompt"],
                "prompt_file": t["prompt_file"],
                "preferred_agent": t["preferred_agent"],
                "timeout": t["timeout"],
                "wave": wave_idx,
                "assigned_to": chosen_agent,
                "execution_mode": execution_mode,
                "candidate_pool": candidates,
                "fallback_candidates": fallback_candidates,
                "slot_usage": f"{cur_used}/{chosen_max}",
                "decision_reason": reason,
                "decision_trace": [f"{aid}: 动态权重 {agents[aid]['effective_weight']:.2f}" for aid in candidates],
            })

        scheduled_waves.append({
            "wave": wave_idx,
            "tasks": wave_tasks,
        })

    agent_load_summary = {
        aid: {
            "assigned": total_assigned.get(aid, 0),
            "max_concurrency": int(info.get("max_concurrency", 2)),
            "active_slots": int(info.get("active_slots", 0)),
        }
        for aid, info in agents.items()
    }
    if active_host not in agent_load_summary:
        agent_load_summary[active_host] = {
            "assigned": total_assigned.get(active_host, 0),
            "max_concurrency": 3,
            "active_slots": 0,
        }

    return {
        "ok": True,
        "plan_id": plan_id,
        "name": plan_name,
        "host": active_host,
        "failover": failover_enabled,
        "waves": scheduled_waves,
        "auto_serialized_conflicts": auto_serialized_conflicts,
        "agent_load_summary": agent_load_summary,
    }


def _git_status_files() -> set[str]:
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if proc.returncode != 0:
            return set()
    except Exception:
        return set()

    files: set[str] = set()
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        path_part = line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        if path_part.startswith('"') and path_part.endswith('"') and len(path_part) >= 2:
            path_part = path_part[1:-1]
        norm = _normalize_path_pattern(path_part)
        if norm:
            files.add(norm)
    return files


def _resolve_task_prompt(task: dict[str, Any]) -> str:
    prompt_text = task.get("prompt")
    if prompt_text is not None and str(prompt_text).strip():
        return str(prompt_text)
    prompt_file = task.get("prompt_file")
    if prompt_file and str(prompt_file).strip():
        p = Path(str(prompt_file).strip())
        if not p.is_absolute():
            p = REPO_ROOT / p
        if p.exists():
            return p.read_text(encoding="utf-8")
    return f"执行子任务 {task.get('id')}: {task.get('title') or ''}"


def run_plan(
    plan_spec: dict[str, Any],
    host: str | None = None,
    dry_run: bool = False,
) -> tuple[int, dict[str, Any]]:
    scheduled = schedule_plan(plan_spec, host=host)
    if not scheduled.get("ok"):
        return 2, scheduled

    if dry_run:
        return 0, {"ok": True, "mode": "dry_run", **scheduled}

    active_host = scheduled["host"]
    plan_id = scheduled["plan_id"]
    failover_enabled = bool(plan_spec.get("failover", True))
    probe_map = probe_agents(host=active_host)["agents"]
    routing = load_routing()

    override = load_local_override()
    prefer_overrides = override.get("role_prefer_overrides") or {}
    load_summary = scheduled["agent_load_summary"]
    for info in load_summary.values():
        info["assigned"] = 0

    pending_host_tasks: list[dict[str, Any]] = []
    boundary_violations: list[dict[str, Any]] = []
    wave_results: list[dict[str, Any]] = []
    tasks = {t["id"]: t for wave in scheduled["waves"] for t in wave["tasks"]}
    pending = dict(tasks)
    outcomes: dict[str, dict[str, Any]] = {}
    attempts: dict[str, list[dict[str, Any]]] = {tid: [] for tid in tasks}
    last_results: dict[str, tuple[int, dict[str, Any]]] = {}
    prompts = {tid: _resolve_task_prompt(task) for tid, task in tasks.items()}
    scopes = {
        tid: _resolve_lock_scope(
            (routing.get("roles") or {}).get(task["capability"], {}).get("scope") or [],
            task["owned_files"], prompts[tid],
        )
        for tid, task in tasks.items()
    }

    def _record_host_task(t: dict[str, Any]) -> dict[str, Any]:
        wave_num = t["wave"]
        raw_prompt = _resolve_task_prompt(t)
        cap = t["capability"]
        role_scope = (routing.get("roles") or {}).get(cap, {}).get("scope") or []
        scoped_prompt = _build_scoped_prompt(cap, role_scope, raw_prompt, owned_files=t.get("owned_files"))
        now_ts = time.time()
        now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        host_run_id = f"{plan_id}:{t['id']}:{active_host}"
        _upsert_active_run(
            {
                "run_id": host_run_id,
                "plan_id": plan_id,
                "task_id": t["id"],
                "title": t["title"],
                "role": cap,
                "capability": cap,
                "agent": active_host,
                "wave": wave_num,
                "status": "pending_host",
                "owned_files": list(t.get("owned_files") or []),
                "depends_on": list(t.get("depends_on") or []),
                "started_at": now_str,
                "started_ts": now_ts,
            },
            plan_id=plan_id,
        )
        host_item = {
            "id": t["id"],
            "title": t["title"],
            "capability": cap,
            "wave": wave_num,
            "assigned_to": active_host,
            "final_agent": active_host,
            "execution_mode": "host_self",
            "status": "pending_host",
            "ok": True,
            "owned_files": list(t.get("owned_files") or []),
            "depends_on": list(t.get("depends_on") or []),
            "scoped_prompt": scoped_prompt,
            "message": f"请总控主体 [{active_host}] 使用内部子 Agent 并发执行该子任务。",
        }
        pending_host_tasks.append(host_item)
        return host_item

    def _finish_failed_task(
        task: dict[str, Any], failover_history: list[dict[str, Any]],
        last_code: int, last_res: dict[str, Any],
    ) -> dict[str, Any]:
        cap = task["capability"]
        wave_num = task["wave"]
        final_agent = failover_history[-1]["agent"] if failover_history else task["assigned_to"]
        role_scope = (routing.get("roles") or {}).get(cap, {}).get("scope") or []
        scoped_prompt = _build_scoped_prompt(cap, role_scope, prompts[task["id"]], owned_files=task["owned_files"])
        # 全部外部 CLI 尝试均失败
        host_available = active_host in task["candidate_pool"] and not is_in_cooldown(active_host)
        if failover_enabled and host_available:
            final_status = "fallback_to_host"
        else:
            final_status = "timeout" if last_code == 124 else "failed"
        now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        fb_run_id = str(last_res.get("run_id") or f"{plan_id}:{task['id']}:fallback")
        _upsert_active_run(
            {
                "run_id": fb_run_id,
                "plan_id": plan_id,
                "task_id": task["id"],
                "title": task["title"],
                "role": cap,
                "capability": cap,
                "agent": active_host if final_status == "fallback_to_host" else final_agent,
                "wave": wave_num,
                "status": final_status,
                "owned_files": list(task.get("owned_files") or []),
                "depends_on": list(task.get("depends_on") or []),
                "ended_at": now_str,
                "returncode": last_code,
                "failover_history": failover_history,
            },
            plan_id=plan_id,
        )
        return {
            "id": task["id"],
            "title": task["title"],
            "capability": cap,
            "wave": wave_num,
            "assigned_to": task["assigned_to"],
            "final_agent": active_host if final_status == "fallback_to_host" else final_agent,
            "execution_mode": "dispatch_cli",
            "status": final_status,
            "ok": False,
            "returncode": last_code,
            "failover_history": failover_history,
            "dispatch_result": last_res,
            "scoped_prompt": scoped_prompt,
        }

    def _dispatch_task(task: dict[str, Any], agent: str) -> tuple[int, dict[str, Any]]:
        return execute_dispatch(
            role=task["capability"], prompt=prompts[task["id"]], host=active_host,
            forced_agent=agent, timeout=task["timeout"], task_id=task["id"],
            plan_id=plan_id, title=task["title"], owned_files=task["owned_files"],
            depends_on=task["depends_on"], wave=task["wave"],
        )

    def _result(task: dict[str, Any], agent: str, code: int, res: dict[str, Any]) -> dict[str, Any]:
        ok = code == 0 and bool(res.get("ok"))
        return {
            "id": task["id"], "title": task["title"], "capability": task["capability"],
            "wave": task["wave"], "assigned_to": task["assigned_to"],
            "final_agent": agent, "execution_mode": "dispatch_cli",
            "status": "done" if ok else "failed", "ok": ok, "returncode": code,
            "failover_history": attempts[task["id"]], "dispatch_result": res,
        }

    before_files = _git_status_files()
    running: dict[concurrent.futures.Future, tuple[str, str]] = {}
    max_workers = sum(info["max_concurrency"] for aid, info in load_summary.items()
                      if probe_map.get(aid, {}).get("can_dispatch"))
    wait_deadline = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        while pending or running:
            completed_count = len(outcomes)
            live_runs = [
                run for run in load_active_runs(limit=200)["runs"]
                if run.get("status") == "running" and run.get("plan_id") != plan_id
                and _lease_is_live(run, time.time())
            ]
            slots = collections.Counter(run.get("agent") for run in live_runs)
            slots.update(agent for _, agent in running.values())
            locked_scopes = [_run_lock_scope(run) for run in live_runs]
            locked_scopes.extend(scopes[tid] for tid, _ in running.values())

            for tid, task in list(pending.items()):
                if any(dep not in outcomes for dep in task["depends_on"]):
                    continue
                if any(_files_overlap(scopes[tid], scope) for scope in locked_scopes):
                    continue

                preferred = task["preferred_agent"]
                candidates = _build_candidate_pool(
                    task["capability"], preferred, active_host, probe_map, routing,
                    prefer_overrides,
                )
                candidates = [aid for aid in candidates if not is_in_cooldown(aid)]
                external = [aid for aid in candidates if aid != active_host]
                history = attempts[tid]
                attempted = {entry["agent"] for entry in history}
                unfinished = [dep for dep in task["depends_on"] if outcomes[dep]["status"] != "done"]

                # Keep a record when a candidate from the preview has since cooled down.
                for aid in task["candidate_pool"]:
                    if aid != active_host and aid not in attempted and aid not in external and is_in_cooldown(aid):
                        history.append({"agent": aid, "returncode": None, "error": "冷却中，跳过"})
                        attempted.add(aid)

                if not unfinished and not history and candidates and candidates[0] == active_host:
                    outcomes[tid] = _record_host_task(task)
                    load_summary[active_host]["assigned"] += 1
                    del pending[tid]
                    continue

                available = []
                for aid in external:
                    if aid in attempted:
                        continue
                    if is_in_cooldown(aid):
                        history.append({"agent": aid, "returncode": None, "error": "冷却中，跳过"})
                    else:
                        available.append(aid)
                if unfinished and (available or not history):
                    outcomes[tid] = {
                        **_result(task, task["assigned_to"], 1, {
                            "error_code": "DEPENDENCY_BLOCKED",
                            "error": f"前置任务尚未成功完成：{', '.join(unfinished)}",
                        }),
                        "status": "blocked_dependency",
                    }
                    del pending[tid]
                    continue
                if not available or (history and not failover_enabled):
                    last_code, last_res = last_results.get(tid, (1, {}))
                    outcome = _finish_failed_task(task, history, last_code, last_res)
                    outcomes[tid] = outcome
                    if outcome["status"] == "fallback_to_host":
                        pending_host_tasks.append({
                            **outcome, "assigned_to": active_host,
                            "owned_files": task["owned_files"],
                            "depends_on": task["depends_on"],
                            "message": f"所有外部 CLI 均执行失败，已降级由总控主体 [{active_host}] 兜底。",
                        })
                    del pending[tid]
                    continue

                agent = next((aid for aid in available
                              if slots[aid] < load_summary[aid]["max_concurrency"]), None)
                if agent is None:
                    continue
                if not history:
                    task["assigned_to"] = agent
                slots[agent] += 1
                load_summary[agent]["assigned"] += 1
                locked_scopes.append(scopes[tid])
                running[pool.submit(_dispatch_task, task, agent)] = (tid, agent)
                del pending[tid]

            if running:
                wait_deadline = None
                done, _ = concurrent.futures.wait(
                    running, timeout=0.25 if pending and live_runs else None,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                for future in done:
                    tid, agent = running.pop(future)
                    task = tasks[tid]
                    code, res = future.result()
                    if (code == 0 and res.get("ok")) or res.get("error_code") in {"LOCK_CONFLICT", "LOCK_DEADLOCK"}:
                        outcomes[tid] = _result(task, agent, code, res)
                        continue
                    attempts[tid].append({
                        "agent": agent, "returncode": code,
                        "error": res.get("error") or res.get("reason") or f"exit={code}",
                    })
                    last_results[tid] = (code, res)
                    pending[tid] = task
            elif pending and len(outcomes) == completed_count:
                # External runs can release slots or leases while the local queue is idle.
                if wait_deadline is None:
                    wait_deadline = time.monotonic() + 60
                elif time.monotonic() >= wait_deadline:
                    for tid, task in pending.items():
                        outcomes[tid] = _result(task, task["assigned_to"], 1, {
                            "error_code": "LOCK_CONFLICT", "error": "等待空闲槽位或文件租约超时",
                        })
                    pending.clear()
                else:
                    time.sleep(0.1)

    new_changed = sorted(
        f for f in _git_status_files() - before_files if not f.startswith(".agent-hub/runs/")
    )
    owned = list(dict.fromkeys(path for task in tasks.values() for path in task["owned_files"]))
    for wave_obj in scheduled["waves"]:
        wave_num = wave_obj["wave"]
        wave_outcomes = [outcomes[t["id"]] for t in wave_obj["tasks"]]
        wave_changed = [f for f in new_changed if any(
            _files_overlap([f], t["owned_files"]) for t in wave_obj["tasks"]
        )]
        violations = []
        if wave_num == 1 and owned:
            for path in new_changed:
                if not _files_overlap([path], owned):
                    wave_changed.append(path)
                    violations.append({
                        "wave": wave_num, "file": path, "allowed_owned_files": owned,
                        "message": f"变动文件 {path} 超出计划声明的 owned_files 范围",
                    })
        boundary_violations.extend(violations)
        wave_results.append({
            "wave": wave_num, "tasks": wave_outcomes,
            "new_changed_files": wave_changed, "boundary_violations": violations,
        })
    all_ok = all(outcome["ok"] for outcome in outcomes.values())
    result = {
        "ok": all_ok,
        "mode": "run_plan",
        "plan_id": plan_id,
        "name": scheduled["name"],
        "host": active_host,
        "failover": failover_enabled,
        "waves": wave_results,
        "pending_host_tasks": pending_host_tasks,
        "auto_serialized_conflicts": scheduled["auto_serialized_conflicts"],
        "boundary_violations": boundary_violations,
        "agent_load_summary": load_summary,
    }
    return (0 if all_ok else 1), result


def _git_output(git_args: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["git", *git_args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def write_handoff(note: str, host: str | None = None) -> dict[str, Any]:
    override = load_local_override()
    active_host = resolve_host(host)
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    branch = _git_output(["branch", "--show-current"]) or "unknown"
    last_commit = _git_output(["log", "-1", "--oneline"]) or "no commits"
    status_short = _git_output(["status", "--short"]) or "(工作区干净)"

    content = (
        f"# 跨电脑无缝交接快照（HANDOFF）\n\n"
        f"- **交接时间**：{now}\n"
        f"- **来源机器**：{override.get('machine_label', 'unknown')}\n"
        f"- **上一任总控主体**：{active_host}\n"
        f"- **Git 分支 / 最近提交**：`{branch}` / `{last_commit}`\n\n"
        f"## 交接说明（下一台电脑的任意总控直接从这里接班）\n\n"
        f"{note.strip()}\n\n"
        f"## 交接时工作区状态参考\n\n"
        f"```text\n{status_short}\n```\n"
    )
    HANDOFF_PATH.write_text(content, encoding="utf-8")
    return {"ok": True, "path": str(HANDOFF_PATH), "updated_at": now, "content": content}


def read_handoff() -> str:
    if not HANDOFF_PATH.exists():
        return ""
    return HANDOFF_PATH.read_text(encoding="utf-8")


def list_recent_runs(limit: int = 20) -> list[dict[str, Any]]:
    if not RUNS_DIR.exists():
        return []
    files = sorted(
        (p for p in RUNS_DIR.glob("*.log") if p.name != "live.log"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )[:limit]
    items: list[dict[str, Any]] = []
    for f in files:
        stat = f.stat()
        items.append({
            "name": f.name,
            "size": stat.st_size,
            "mtime": dt.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        })
    return items


# ---------------- CLI Commands ----------------

def cmd_probe(args: argparse.Namespace) -> int:
    data = probe_agents(host=args.host)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(f"=== Agent Hub 本机环境探测 | 机器: {data['machine_label']} | 总控主体: {data['host']} ===")
    for aid, info in data["agents"].items():
        flag = "[可派单]" if info["can_dispatch"] else ("[总控主体]" if info["is_host"] else f"[{info['status']}]")
        caps = ",".join(info["capabilities"]) or "无"
        slots = f"{info.get('active_slots', 0)}/{info.get('max_concurrency', 2)}"
        print(f"  - {aid:12s} {flag:12s} 槽位:[{slots}] 职责:[{caps}] :: {info['reason']}")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    plan = compute_plan(host=args.host)
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    workers = ", ".join(plan["online_cli_workers"]) if plan["online_cli_workers"] else "无"
    print(f"=== {plan['project']} 智能路由计划 | 机器: {plan['machine_label']} | 总控主体: {plan['host']} ===")
    print(f"可自动派单的外部 CLI Workers: {workers}\n")
    for role_id, item in plan["assignments"].items():
        mode_zh = {
            "dispatch_cli": "外部CLI自动派单",
            "host_self": "总控主体自身/子Agent执行",
            "unavailable": "无可用候选",
        }[item["execution_mode"]]
        print(f"[{role_id}] {item['title']}")
        print(f"  -> 分配给: {item['assigned_to']} ({mode_zh})")
        print(f"  -> 目录锁: {', '.join(item['scope'])}")
        print(f"  -> 路由轨迹: {' | '.join(item['decision_trace'])}\n")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    override = load_local_override()
    action = args.config_action

    if action == "show":
        print(json.dumps({
            "local_override_path": str(LOCAL_OVERRIDE_PATH),
            "exists": LOCAL_OVERRIDE_PATH.exists(),
            "local_override": override,
        }, ensure_ascii=False, indent=2))
        return 0

    if action == "set-machine":
        override["machine_label"] = args.label
        save_local_override(override)
        print(f"已更新本机标识为: {args.label}")
        return 0

    if action == "set-host":
        override["default_host"] = args.host_id
        save_local_override(override)
        print(f"已将本机默认总控主体切换为: {args.host_id}")
        return 0

    if action == "disable":
        disabled = set(override.get("disabled_agents") or [])
        disabled.add(args.agent)
        override["disabled_agents"] = sorted(disabled)
        save_local_override(override)
        print(f"已将智能体 [{args.agent}] 设为本机暂不使用")
        return 0

    if action == "enable":
        disabled = set(override.get("disabled_agents") or [])
        disabled.discard(args.agent)
        override["disabled_agents"] = sorted(disabled)
        save_local_override(override)
        print(f"已在本机恢复启用智能体 [{args.agent}]")
        return 0

    if action == "set-caps":
        caps = [x.strip() for x in args.caps.split(",") if x.strip()]
        cap_map = dict(override.get("agent_capabilities_overrides") or {})
        cap_map[args.agent] = caps
        override["agent_capabilities_overrides"] = cap_map
        save_local_override(override)
        print(f"已更新 [{args.agent}] 可承接职责为: {caps}")
        return 0

    if action == "set-concurrency":
        try:
            n = int(args.concurrency)
        except ValueError:
            print(f"并发上限必须为 {_CONCURRENCY_MIN}~{_CONCURRENCY_MAX} 的整数", file=sys.stderr)
            return 2
        if n < _CONCURRENCY_MIN or n > _CONCURRENCY_MAX:
            print(f"并发上限超出范围，必须为 {_CONCURRENCY_MIN}~{_CONCURRENCY_MAX} 的整数（收到: {n}）", file=sys.stderr)
            return 2
        conc_map = dict(override.get("agent_concurrency_overrides") or {})
        conc_map[args.agent] = n
        override["agent_concurrency_overrides"] = conc_map
        save_local_override(override)
        print(f"已更新 [{args.agent}] 最大并发槽位为: {n}")
        return 0

    if action == "set-external-first":
        try:
            set_external_first(args.enabled == "true")
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"external_first={args.enabled}")
        return 0

    if action == "set-quota":
        try:
            set_quota_level(args.agent, args.level)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"已将 [{args.agent}] 额度水位设为: {args.level}")
        return 0

    if action == "set-threshold":
        try:
            set_quota_threshold(args.agent, args.tokens)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        n = int(args.tokens)
        status_msg = "不启用" if n == 0 else f"{n} tokens"
        print(f"已将 [{args.agent}] 5H 软阈值设为: {status_msg}")
        return 0

    if action == "clear-cooldown":
        clear_cooldown(args.agent)
        print(f"已清除 [{args.agent}] 的冷却状态")
        return 0

    if action == "set-prefer":
        prefers = [x.strip() for x in args.agents.split(",") if x.strip()]
        overrides = dict(override.get("role_prefer_overrides") or {})
        overrides[args.role] = prefers
        override["role_prefer_overrides"] = overrides
        save_local_override(override)
        print(f"已在本机覆盖角色 [{args.role}] 的优先级为: {prefers}")
        return 0

    if action == "reset-prefer":
        overrides = dict(override.get("role_prefer_overrides") or {})
        overrides.pop(args.role, None)
        override["role_prefer_overrides"] = overrides
        save_local_override(override)
        print(f"已重置角色 [{args.role}] 使用公共优先级")
        return 0

    return 1


def cmd_dispatch(args: argparse.Namespace) -> int:
    if args.prompt_file:
        raw_prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    elif args.prompt:
        raw_prompt = args.prompt
    else:
        print(json.dumps({"ok": False, "error": "必须提供 --prompt 或 --prompt-file"}, ensure_ascii=False))
        return 2

    code, res = execute_dispatch(
        role=args.role,
        prompt=raw_prompt,
        host=args.host,
        forced_agent=args.agent,
        timeout=args.timeout,
        dry_run=args.dry_run,
        title=args.title,
        task_id=args.task_id,
        owned_files=[path for group in args.owned_files for raw in group.split(",")
                     if (path := raw.strip())],
        wait_timeout=args.wait_timeout,
        on_conflict=args.on_conflict,
        idle_timeout=args.idle_timeout,
        worktree=bool(getattr(args, "worktree", False)),
        worktree_on_conflict=bool(getattr(args, "worktree_on_conflict", False)),
        allow_dirty_base=bool(getattr(args, "allow_dirty_base", False)),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return code


def cmd_worktree(args: argparse.Namespace) -> int:
    action = args.worktree_action
    if action == "list":
        items = list_worktrees()
        if args.json:
            print(json.dumps({"ok": True, "worktrees": items}, ensure_ascii=False, indent=2))
        else:
            if not items:
                print("（无 Worktree 记录）")
            for item in items:
                print(
                    f"- {item.get('run_id')} | status={item.get('worktree_status')} | "
                    f"exists={item.get('exists')} | branch={item.get('branch')} | "
                    f"changed={len(item.get('changed_files') or [])}"
                )
        return 0

    if action == "prune":
        res = prune_worktrees()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    run_id = args.run_id
    if not run_id:
        print(json.dumps({"ok": False, "error": "merge/discard 需要 run_id"}, ensure_ascii=False))
        return 2

    if action == "merge":
        res = merge_worktree(run_id)
    elif action == "discard":
        res = discard_worktree(run_id)
    else:
        res = {"ok": False, "error": f"未知 worktree 动作: {action}"}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def _load_plan_file(plan_file: str) -> tuple[dict[str, Any] | None, str | None]:
    p = Path(plan_file)
    if not p.exists():
        return None, f"计划文件不存在: {plan_file}"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        return None, f"计划文件 JSON 解析失败: {exc}"
    if not isinstance(data, dict):
        return None, "计划文件内容必须为 JSON 对象"
    return data, None


def cmd_schedule(args: argparse.Namespace) -> int:
    plan_spec, err = _load_plan_file(args.plan_file)
    if err or plan_spec is None:
        print(json.dumps({"ok": False, "error": err or "无法加载计划文件"}, ensure_ascii=False))
        return 2

    res = schedule_plan(plan_spec, host=args.host)
    if args.json or not res.get("ok"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 2

    print(f"=== 动态 DAG 并发调度预演 | 计划: {res['name']} ({res['plan_id']}) | 总控主体: {res['host']} ===")
    for wave_obj in res["waves"]:
        print(f"\n[Wave {wave_obj['wave']}] ({len(wave_obj['tasks'])} 个并发子任务)")
        for t in wave_obj["tasks"]:
            mode_zh = "外部CLI并发" if t["execution_mode"] == "dispatch_cli" else "总控内部子Agent"
            owned = ", ".join(t["owned_files"]) if t["owned_files"] else "未声明"
            print(
                f"  - {t['id']} ({t['title']}) [{t['capability']}] -> {t['assigned_to']} "
                f"({mode_zh}, 槽位 {t['slot_usage']})"
            )
            print(f"    独占文件: {owned} | 原因: {t['decision_reason']}")
    if res["auto_serialized_conflicts"]:
        print("\n[文件冲突自动串行保护]")
        for item in res["auto_serialized_conflicts"]:
            print(f"  - {item['task_a']} 与 {item['task_b']} 重叠 ({', '.join(item['overlap'])}) -> 已延后串行")
    print("\n[Agent 负载均衡汇总]")
    for aid, info in res["agent_load_summary"].items():
        print(
            f"  - {aid:12s} 已分配: {info['assigned']} | 槽位上限: {info['max_concurrency']} | 当前活跃: {info['active_slots']}"
        )
    return 0


def cmd_run_plan(args: argparse.Namespace) -> int:
    plan_spec, err = _load_plan_file(args.plan_file)
    if err or plan_spec is None:
        print(json.dumps({"ok": False, "error": err or "无法加载计划文件"}, ensure_ascii=False))
        return 2

    code, res = run_plan(plan_spec, host=args.host, dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return code


def summarize_runs(last: int = 10) -> dict[str, Any]:
    """汇总最近 N 条运行记录的耗时与 Token 消耗。"""
    eff_last = max(0, int(last))
    data = load_active_runs(limit=eff_last)
    items: list[dict[str, Any]] = []
    total_duration = 0.0
    total_tokens = 0
    exact_tokens = 0
    estimated_tokens = 0
    has_estimated = False
    has_tokens = False

    for run in data.get("runs") or []:
        dur_raw = run.get("duration_seconds")
        dur: float | None = None
        if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool):
            dur = round(float(dur_raw), 2)
            total_duration += dur

        tok_raw = run.get("tokens_used")
        breakdown = run.get("token_breakdown") if isinstance(run.get("token_breakdown"), dict) else None
        tok: int | None = None
        is_est = bool(breakdown and breakdown.get("estimated"))
        if isinstance(tok_raw, (int, float)) and not isinstance(tok_raw, bool):
            tok = int(tok_raw)
            has_tokens = True
            total_tokens += tok
            if is_est:
                estimated_tokens += tok
                has_estimated = True
            else:
                exact_tokens += tok

        model_val = str(
            run.get("model")
            or (breakdown.get("model") if breakdown else "")
            or "-"
        ).strip() or "-"
        tok_display = (
            f"{'~' if is_est else ''}{tok:,}"
            if tok is not None
            else "-"
        )
        items.append(
            {
                "run_id": run.get("run_id"),
                "task_id": run.get("task_id"),
                "title": run.get("title"),
                "role": run.get("role") or run.get("capability"),
                "agent": run.get("agent"),
                "model": model_val,
                "status": run.get("status"),
                "started_at": run.get("started_at"),
                "duration_seconds": dur,
                "tokens_used": tok,
                "token_breakdown": breakdown,
                "estimated": is_est,
                "tokens_display": tok_display,
            }
        )

    total_tok_display = (
        f"{'~' if has_estimated else ''}{total_tokens:,}"
        if has_tokens
        else "-"
    )
    return {
        "ok": True,
        "limit": eff_last,
        "count": len(items),
        "total_duration_seconds": round(total_duration, 2),
        "total_tokens": total_tokens if has_tokens else None,
        "exact_tokens": exact_tokens,
        "estimated_tokens": estimated_tokens,
        "has_estimated": has_estimated,
        "total_tokens_display": total_tok_display,
        "runs": items,
    }


def cmd_summary(args: argparse.Namespace) -> int:
    res = summarize_runs(last=args.last)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    runs = res["runs"]
    if not runs:
        print("（暂无执行记录）")
        return 0

    print(f"=== 最近 {len(runs)} 条执行耗时与 Token 消耗汇总 ===")
    for idx, item in enumerate(runs, 1):
        label = item.get("task_id") or item.get("title") or item.get("run_id") or "-"
        dur_str = f"{item['duration_seconds']:.2f}s" if item["duration_seconds"] is not None else "-"
        print(
            f"  #{idx} | {item.get('agent') or '-'} | {item.get('model') or '-'} | "
            f"{label} | status={item.get('status') or '-'} | 耗时 {dur_str} | tokens={item['tokens_display']}"
        )
    print(
        f"合计: {res['count']} 条 | 总耗时 {res['total_duration_seconds']:.2f}s | "
        f"总 Token {res['total_tokens_display']}"
        + (f"（精确 {res['exact_tokens']:,} + 估算 ~{res['estimated_tokens']:,}）" if res["has_estimated"] else "")
    )
    return 0


def cmd_handoff(args: argparse.Namespace) -> int:
    res = write_handoff(note=args.note, host=args.host)
    print(f"已写入交接快照: {res['path']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=".agent-hub 去中心化多智能体中控 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser("probe", help="探测本机所有注册的 Agent CLI 状态")
    p_probe.add_argument("--host", default=None, help="指定总控主体 ID（省略则读本机默认主体）")
    p_probe.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_probe.set_defaults(func=cmd_probe)

    p_plan = sub.add_parser("plan", help="计算当前电脑各角色的路由与自动降级方案")
    p_plan.add_argument("--host", default=None, help="指定总控主体 ID（省略则读本机默认主体）")
    p_plan.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_plan.set_defaults(func=cmd_plan)

    p_cfg = sub.add_parser("config", help="查看或修改本机个性化配置（写入 local.override.json）")
    cfg_sub = p_cfg.add_subparsers(dest="config_action", required=True)
    cfg_sub.add_parser("show", help="查看当前本机覆盖配置")
    p_sm = cfg_sub.add_parser("set-machine", help="设置本机标签")
    p_sm.add_argument("label")
    p_sh = cfg_sub.add_parser("set-host", help="设置本机默认总控主体（如 antigravity/codex/claude/cursor）")
    p_sh.add_argument("host_id")
    p_dis = cfg_sub.add_parser("disable", help="设为本机暂不使用")
    p_dis.add_argument("agent")
    p_en = cfg_sub.add_parser("enable", help="恢复启用")
    p_en.add_argument("agent")
    p_sc = cfg_sub.add_parser("set-caps", help="配置某个 Agent 可以承接哪些职责（逗号分隔，如 backend,reviewer）")
    p_sc.add_argument("agent")
    p_sc.add_argument("caps")
    p_scon = cfg_sub.add_parser("set-concurrency", help="配置某个 Agent 的最大并发槽位（1~8）")
    p_scon.add_argument("agent")
    p_scon.add_argument("concurrency", type=int)
    p_ef = cfg_sub.add_parser("set-external-first", help="设置是否优先使用外部 CLI")
    p_ef.add_argument("--enabled", required=True, choices=("true", "false"))
    p_sq = cfg_sub.add_parser("set-quota", help="设置某个 Agent 的额度水位（green/yellow/red）")
    p_sq.add_argument("--agent", required=True)
    p_sq.add_argument("--level", required=True, choices=list(QUOTA_LEVELS))
    p_st = cfg_sub.add_parser("set-threshold", help="设置某个 Agent 的 5H Token 软阈值（0 表示不启用）")
    p_st.add_argument("--agent", required=True)
    p_st.add_argument("--tokens", required=True, type=int)
    p_cc = cfg_sub.add_parser("clear-cooldown", help="清除某个 Agent 的 429 冷却状态")
    p_cc.add_argument("--agent", required=True)
    p_sp = cfg_sub.add_parser("set-prefer", help="覆盖本机某角色的路由优先级")
    p_sp.add_argument("role")
    p_sp.add_argument("agents")
    p_rp = cfg_sub.add_parser("reset-prefer", help="恢复某角色公共优先级")
    p_rp.add_argument("role")
    p_cfg.set_defaults(func=cmd_config)

    p_disp = sub.add_parser("dispatch", help="按路由自动调用外部 Agent CLI 执行任务")
    p_disp.add_argument("--role", required=True, help="目标角色")
    p_disp.add_argument("--host", default=None, help="指定总控主体 ID")
    p_disp.add_argument("--agent", default=None, help="可选：强制指定某个外部 Agent")
    p_disp.add_argument("--title", help="任务卡片标题")
    p_disp.add_argument("--task-id", help="任务 ID")
    p_disp.add_argument("--prompt", default=None, help="任务描述文本")
    p_disp.add_argument("--prompt-file", default=None, help="从文件读取任务描述")
    p_disp.add_argument("--timeout", type=int, default=None, help="超时时间（秒）")
    p_disp.add_argument("--owned-files", action="append", default=[], help="独占文件路径，支持逗号分隔或重复传入")
    p_disp.add_argument("--wait-timeout", type=float, default=60.0, help="等锁超时（秒）")
    p_disp.add_argument("--on-conflict", choices=("wait", "fail"), default="wait")
    p_disp.add_argument("--idle-timeout", type=float, default=180.0, help="无输出超时（秒）")
    p_disp.add_argument("--worktree", action="store_true", help="启用 Git Worktree 物理隔离工作区")
    p_disp.add_argument(
        "--worktree-on-conflict",
        action="store_true",
        help="文件锁冲突时自动降级到 Worktree 隔离执行",
    )
    p_disp.add_argument(
        "--allow-dirty-base",
        action="store_true",
        help="允许在主仓脏工作区上创建 Worktree",
    )
    p_disp.add_argument("--dry-run", action="store_true", help="仅预演命令与路由")
    p_disp.set_defaults(func=cmd_dispatch)

    p_wt = sub.add_parser("worktree", help="管理 Git Worktree 物理隔离工作区")
    p_wt.add_argument(
        "worktree_action",
        choices=("list", "merge", "discard", "prune"),
        help="list|merge|discard|prune",
    )
    p_wt.add_argument("run_id", nargs="?", default=None, help="merge/discard 所需的 run_id")
    p_wt.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_wt.set_defaults(func=cmd_worktree)

    p_sched = sub.add_parser("schedule", help="对多子任务 DAG 计划执行动态选将、冲突串行与负载均衡预演")
    p_sched.add_argument("--plan-file", required=True, help="DAG 计划 JSON 文件路径")
    p_sched.add_argument("--host", default=None, help="指定总控主体 ID")
    p_sched.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_sched.set_defaults(func=cmd_schedule)

    p_runp = sub.add_parser("run-plan", help="按依赖与空闲槽位动态执行 DAG 计划（含故障转移与边界核查）")
    p_runp.add_argument("--plan-file", required=True, help="DAG 计划 JSON 文件路径")
    p_runp.add_argument("--host", default=None, help="指定总控主体 ID")
    p_runp.add_argument("--dry-run", action="store_true", help="仅做调度预演不实际拉起子进程")
    p_runp.set_defaults(func=cmd_run_plan)

    p_ho = sub.add_parser("handoff", help="下班/换电脑前写入交接快照")
    p_ho.add_argument("--host", default=None, help="总控主体 ID")
    p_ho.add_argument("--note", required=True, help="交接说明")
    p_ho.set_defaults(func=cmd_handoff)

    p_sum = sub.add_parser("summary", help="汇总最近任务耗时与 Token 消耗")
    p_sum.add_argument("--last", type=int, default=10, help="显示最近 N 条记录（默认 10）")
    p_sum.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_sum.set_defaults(func=cmd_summary)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
