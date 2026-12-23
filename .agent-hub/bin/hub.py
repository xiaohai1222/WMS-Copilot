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
import hashlib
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
LEDGER_PATH = RUNS_DIR / "ledger.jsonl"
LEDGER_LOCK_PATH = RUNS_DIR / ".ledger.lock"
CURSOR_MODELS_CACHE_PATH = RUNS_DIR / "cursor_models_cache.json"
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
_VALID_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_MODEL_UNAVAILABLE_HINTS = (
    "model not found",
    "unknown model",
    "invalid model",
    "model is not available",
    "model unavailable",
    "unsupported model",
)
PROGRESS_DIR = RUNS_DIR / "progress"
PROGRESS_STALE_SECONDS = 90
AGY_BRAIN_DIR = Path.home() / ".gemini" / "antigravity" / "brain"
AGY_LIVE_WINDOW_SECONDS = 900  # 只扫描 15 分钟内有活动的会话
AGY_TRANSCRIPT_LIVE_SECONDS = 180  # transcript 近 3 分钟有写入才视为活跃
AGY_TRANSCRIPT_SLICE_BYTES = 32 * 1024  # 严禁全量读大 transcript，只取首尾各 32KB
AGY_SEND_MESSAGE_IDLE_SECONDS = 5  # send_message 后空闲超过该秒数视为已收工
AGY_TASK_LOG_RECENT_SECONDS = 15
AGY_MANUAL_STOP_IDLE_SECONDS = 45  # 无活跃 task 日志且 transcript 超此时长未更新 → 视为已停止
AGY_PROGRESS_TITLE_MAX_CHARS = 16
SUBAGENT_UNBOUND_IDLE_SECONDS = 120
WORKTREES_DIR = HUB_DIR / "worktrees"
_PROGRESS_MISSING = object()
_PROGRESS_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_PROGRESS_STATUSES = frozenset({"running", "done", "failed"})
_AGY_USER_REQUEST_RE = re.compile(
    r"<USER_REQUEST>\s*(.+?)\s*</USER_REQUEST>",
    re.DOTALL | re.IGNORECASE,
)

_AGY_STOP_SIGNAL_RE = re.compile(
    r"(?i)("
    r"\bcancel(?:led|ed)?\b|\binterrupted?\b|\bstopped\b|"
    r"user[_ -]?cancel|stop[_ -]?reason|generation[_ -]?stopped|request[_ -]?cancel(?:led|ed)?|"
    r"手动停止|已取消|用户中断|停止生成|取消生成"
    r")"
)
_AGY_LOW_LEVEL_TOOL_NAMES = frozenset(
    {
        "read_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "send_message",
        "update_steps",
        "update_focus",
        "run_command",
        "run_terminal_command",
        "grep_search",
        "find_by_name",
        "list_dir",
        "view_file",
        "view_file_outline",
        "search_in_file",
        "browser_subagent",
        "invoke_subagent",
        "task_log",
        "antigravity",
        "write_to_notebook",
        "read_terminal",
        "command_status",
    }
)
_HUMAN_TITLE_BOILERPLATE_RE = re.compile(
    r"(?:"
    r"你是\s*\[[^\]]*\]\s*(?:后端|前端)?工程师|"
    r"任务目标\s*[：:]|"
    r"请严格只在你负责的文件范围内改动\s*[：:]?|"
    r"请严格只在以下[^，。\n]{0,40}?owned-files[^，。\n]{0,40}|"
    r"\[Agent Hub 自动派单约束\]|"
    r"分配角色\s*[：:]|"
    r"允许修改的目录边界[^，。\n]{0,40}|"
    r"本次子任务独占修改文件[^，。\n]{0,40}|"
    r"--owned-files\b[^，。\n]{0,80}"
    r")",
    re.IGNORECASE,
)
_HUMAN_TITLE_CODEISH_RE = re.compile(
    r"(?:"
    r"`[^`\n]{1,120}`|"
    r"s\*\(\.\+\?\)\\s\*|"
    r"(?:\\\\)+[A-Za-z()[\]{}.*+?^$|\\]+|"
    r"\\[sSdDwW.()[\]{}+*?^$|]+"
    r")"
)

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


def _estimate_agent_eta_seconds(agent_id: str, passed_eta: int | None) -> int:
    defaults = {"codex": 180, "cursor": 150, "claude": 150, "antigravity_subagent": 45}
    baseline = defaults.get(agent_id, 150)
    durations = []
    for run in load_active_runs(limit=sys.maxsize)["runs"]:
        if run.get("agent") != agent_id or run.get("status") != "done":
            continue
        duration = run.get("duration_seconds")
        if type(duration) in (int, float) and math.isfinite(duration) and duration > 0:
            durations.append(duration)
            if len(durations) == 15:
                break
    if len(durations) >= 3:
        # Nearest-rank P60 over the most recent successful runs.
        durations.sort()
        baseline = math.ceil(durations[math.ceil(len(durations) * 0.6) - 1])
    if type(passed_eta) is int and passed_eta > 0 and passed_eta >= int(baseline * 0.6):
        return passed_eta
    return baseline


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


def sanitize_progress_id(raw_id: str) -> str:
    """校验进度任务 ID，仅允许 [A-Za-z0-9._-] 且长度 1~80，防止路径穿越。"""
    text = str(raw_id or "").strip()
    if not text or not _PROGRESS_ID_RE.fullmatch(text):
        raise ValueError(f"非法进度任务 ID: {raw_id!r}")
    return text


def _progress_file_path(safe_id: str) -> Path:
    return PROGRESS_DIR / f"{safe_id}.json"


def _coerce_progress_percent(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("percent 不能为布尔值")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"非法 percent: {value!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"非法 percent: {value!r}")
    return max(0.0, min(100.0, num))


def _coerce_progress_eta(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("eta_seconds 不能为布尔值")
    try:
        num = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"非法 eta_seconds: {value!r}") from exc
    return max(0, num)


def _normalize_progress_log_tail(raw: Any, *, max_lines: int = 10) -> list[str]:
    lines: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            text = str(item if item is not None else "").rstrip("\r\n")
            if text:
                lines.append(text)
    elif raw is None:
        lines = []
    else:
        text = str(raw).replace("\r\n", "\n").replace("\r", "\n")
        lines = [ln for ln in text.split("\n") if ln]
    if max_lines > 0 and len(lines) > max_lines:
        return lines[-max_lines:]
    return lines


def _read_text_tail_lines(path: Path, max_lines: int = 5) -> list[str]:
    if max_lines <= 0 or not path.exists() or not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    # 保留文件末尾空行语义时去掉最终因 split 产生的多余空串
    if lines and lines[-1] == "":
        lines = lines[:-1]
    return lines[-max_lines:] if lines else []


def _load_progress_payload(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(loaded, dict):
        return None
    return loaded


def upsert_progress(
    task_id: str,
    *,
    title: Any = _PROGRESS_MISSING,
    executor: Any = _PROGRESS_MISSING,
    status: Any = _PROGRESS_MISSING,
    percent: Any = _PROGRESS_MISSING,
    stage: Any = _PROGRESS_MISSING,
    detail: Any = _PROGRESS_MISSING,
    eta_seconds: Any = _PROGRESS_MISSING,
    sub_items: Any = _PROGRESS_MISSING,
    log_line: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """写入或更新 runs/progress/<id>.json（原子写）；已存在时保留原 started_at。"""
    safe_id = sanitize_progress_id(task_id)
    ts = float(now) if now is not None else time.time()
    path = _progress_file_path(safe_id)
    existing = _load_progress_payload(path) if path.exists() else None

    if existing:
        started_at = existing.get("started_at")
        try:
            started_at = float(started_at)
        except (TypeError, ValueError):
            started_at = ts
        log_tail = _normalize_progress_log_tail(existing.get("log_tail"), max_lines=10)
        payload: dict[str, Any] = {
            "id": safe_id,
            "title": str(existing.get("title") or safe_id),
            "executor": str(existing.get("executor") or ""),
            "source": "reported",
            "status": str(existing.get("status") or "running"),
            "percent": existing.get("percent", None),
            "stage": str(existing.get("stage") or ""),
            "detail": str(existing.get("detail") or ""),
            "eta_seconds": existing.get("eta_seconds", None),
            "sub_items": list(existing.get("sub_items") or [])
            if isinstance(existing.get("sub_items"), list)
            else [],
            "log_tail": log_tail,
            "started_at": started_at,
            "updated_at": ts,
        }
        try:
            payload["percent"] = _coerce_progress_percent(payload.get("percent"))
        except ValueError:
            payload["percent"] = None
        try:
            payload["eta_seconds"] = _coerce_progress_eta(payload.get("eta_seconds"))
        except ValueError:
            payload["eta_seconds"] = None
        if payload["status"] not in _PROGRESS_STATUSES:
            payload["status"] = "running"
    else:
        payload = {
            "id": safe_id,
            "title": safe_id,
            "executor": "",
            "source": "reported",
            "status": "running",
            "percent": None,
            "stage": "",
            "detail": "",
            "eta_seconds": None,
            "sub_items": [],
            "log_tail": [],
            "started_at": ts,
            "updated_at": ts,
        }

    if title is not _PROGRESS_MISSING:
        payload["title"] = str(title if title is not None else "").strip() or safe_id
    if executor is not _PROGRESS_MISSING:
        payload["executor"] = str(executor if executor is not None else "").strip()
    if status is not _PROGRESS_MISSING:
        status_text = str(status or "").strip().lower()
        if status_text not in _PROGRESS_STATUSES:
            raise ValueError(f"非法 status: {status!r}（仅支持 running/done/failed）")
        payload["status"] = status_text
    if percent is not _PROGRESS_MISSING:
        payload["percent"] = _coerce_progress_percent(percent)
    if stage is not _PROGRESS_MISSING:
        payload["stage"] = str(stage if stage is not None else "").strip()
    if detail is not _PROGRESS_MISSING:
        payload["detail"] = str(detail if detail is not None else "").strip()
    if eta_seconds is not _PROGRESS_MISSING:
        payload["eta_seconds"] = _coerce_progress_eta(eta_seconds)
    if sub_items is not _PROGRESS_MISSING:
        if sub_items is None:
            payload["sub_items"] = []
        elif not isinstance(sub_items, list):
            raise ValueError("sub_items 必须为 list")
        else:
            payload["sub_items"] = list(sub_items)
    if log_line is not None:
        line = str(log_line).rstrip("\r\n")
        if line:
            tail = list(payload.get("log_tail") or [])
            tail.append(line)
            payload["log_tail"] = _normalize_progress_log_tail(tail, max_lines=10)

    payload["source"] = "reported"
    payload["id"] = safe_id
    payload["updated_at"] = ts
    _save_json_atomic(path, payload)
    return dict(payload)


def _remove_active_run_by_id(raw_id: str) -> bool:
    """从 active_runs.json 原子移除 run_id/id 匹配的条目。调用方勿持锁。"""
    target = str(raw_id or "").strip()
    if not target:
        return False
    with _active_runs_file_lock():
        state = _read_active_runs_raw()
        runs = list(state.get("runs") or [])
        kept: list[dict[str, Any]] = []
        found = False
        for run in runs:
            if not isinstance(run, dict):
                continue
            rid = str(run.get("run_id") or "").strip()
            iid = str(run.get("id") or "").strip()
            if rid == target or iid == target:
                found = True
                continue
            kept.append(run)
        if not found:
            return False
        _write_active_runs_state(kept, plan_id=state.get("plan_id"))
        return True


def clear_progress(task_id: str | None = None) -> int:
    """删除指定进度，或清理 status 为 done/failed 的已完成项。返回删除数量。

    指定 task_id 时：先删 progress/<id>.json；若 ID 含冒号或进度文件不存在，
    再尝试从 active_runs.json 按 run_id/id 移除僵尸记录（冒号 ID 不被 sanitize 挡掉）。
    """
    PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
    if task_id is not None and str(task_id).strip():
        raw = str(task_id).strip()
        removed = 0
        progress_missing = True
        if ":" in raw:
            # 含冒号的 run_id（如 subagent:call_xxx）不能走 sanitize，直接查 active_runs
            progress_missing = True
        else:
            safe_id = sanitize_progress_id(raw)
            path = _progress_file_path(safe_id)
            if path.exists():
                try:
                    path.unlink()
                    removed = 1
                    progress_missing = False
                except OSError:
                    progress_missing = True
            else:
                progress_missing = True

        if ":" in raw or progress_missing:
            if _remove_active_run_by_id(raw):
                return 1
            return removed
        return removed

    removed = 0
    for path in sorted(PROGRESS_DIR.glob("*.json")):
        payload = _load_progress_payload(path)
        status = str((payload or {}).get("status") or "").strip().lower()
        if status not in {"done", "failed"}:
            continue
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def _annotate_progress_item(item: dict[str, Any], now: float) -> dict[str, Any]:
    out = dict(item)
    try:
        started_at = float(out.get("started_at"))
    except (TypeError, ValueError):
        started_at = now
        out["started_at"] = started_at
    try:
        updated_at = float(out.get("updated_at"))
    except (TypeError, ValueError):
        updated_at = started_at
        out["updated_at"] = updated_at

    elapsed = max(0.0, now - started_at)
    stale = max(0.0, now - updated_at)
    status = str(out.get("status") or "").strip().lower() or "running"
    out["status"] = status
    out["elapsed_seconds"] = round(elapsed, 3)
    out["stale_seconds"] = round(stale, 3)
    out["is_stale"] = bool(status == "running" and stale >= float(PROGRESS_STALE_SECONDS))
    out["log_tail"] = _normalize_progress_log_tail(out.get("log_tail"), max_lines=10)
    if not isinstance(out.get("sub_items"), list):
        out["sub_items"] = []
    try:
        out["percent"] = _coerce_progress_percent(out.get("percent"))
    except ValueError:
        out["percent"] = None
    try:
        out["eta_seconds"] = _coerce_progress_eta(out.get("eta_seconds"))
    except ValueError:
        out["eta_seconds"] = None
    return out


def _file_mtime(path: Path) -> float | None:
    try:
        return float(path.stat().st_mtime)
    except OSError:
        return None


def _file_ctime_or_mtime(path: Path) -> float | None:
    try:
        st = path.stat()
        # Windows 上 st_ctime 为创建时间；POSIX 为 inode change time，仍可作下限参考
        return float(min(st.st_ctime, st.st_mtime))
    except OSError:
        return None


def _read_bytes_head_tail(path: Path, max_bytes: int = AGY_TRANSCRIPT_SLICE_BYTES) -> tuple[str, str]:
    """轻量读取文件首尾各最多 max_bytes，避免全量加载大 transcript。"""
    try:
        size = path.stat().st_size
    except OSError:
        return "", ""
    if size <= 0:
        return "", ""
    try:
        with path.open("rb") as fp:
            head = fp.read(max_bytes)
            if size <= max_bytes:
                text = head.decode("utf-8", errors="replace")
                return text, text
            fp.seek(max(0, size - max_bytes))
            tail = fp.read(max_bytes)
    except OSError:
        return "", ""
    return head.decode("utf-8", errors="replace"), tail.decode("utf-8", errors="replace")


def _truncate_log_line(text: str, max_chars: int = 240) -> str:
    line = str(text or "").rstrip("\r\n")
    if not line:
        return ""
    if len(line) > max_chars:
        return line[: max_chars - 1] + "…"
    return line


def _normalize_agy_log_tail(raw_lines: list[str], *, max_lines: int = 10) -> list[str]:
    out: list[str] = []
    for item in raw_lines:
        line = _truncate_log_line(item, 240)
        if line:
            out.append(line)
    if max_lines > 0 and len(out) > max_lines:
        return out[-max_lines:]
    return out


def _read_text_tail_lines_capped(path: Path, max_lines: int = 10, max_bytes: int = 64 * 1024) -> list[str]:
    """读取文本末尾若干行（限制尾部字节，避免超大日志拖垮看板）。"""
    if max_lines <= 0 or not path.exists() or not path.is_file():
        return []
    try:
        size = path.stat().st_size
    except OSError:
        return []
    try:
        with path.open("rb") as fp:
            if size > max_bytes:
                fp.seek(max(0, size - max_bytes))
                raw = fp.read()
            else:
                raw = fp.read()
    except OSError:
        return []
    text = raw.decode("utf-8", errors="replace")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    # 若从中间切开，丢弃首行残片
    if size > max_bytes and lines:
        lines = lines[1:]
    return _normalize_agy_log_tail(lines, max_lines=max_lines)


def _clean_agy_title_fragment(text: str) -> str:
    cleaned = str(text or "").replace("\\n", "\n").replace("\\r", "\n").replace("\\t", " ")
    cleaned = cleaned.strip().split("\n", 1)[0].strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \\\"'")
    return cleaned


def _clean_human_title(raw: str, *, max_chars: int = 36) -> str:
    """把 Prompt 套话/代码正则清洗成人话短标题。"""
    text = str(raw or "")
    if not text.strip():
        return ""
    text = (
        text.replace("\\n", "\n")
        .replace("\\r", "\n")
        .replace("\\t", " ")
        .replace("\r", "\n")
    )
    text = _HUMAN_TITLE_BOILERPLATE_RE.sub(" ", text)
    text = _HUMAN_TITLE_CODEISH_RE.sub(" ", text)
    # 连续反斜杠或括号正则残片
    text = re.sub(r"(?:\\{2,}|[()[\]{}]{2,})", " ", text)
    text = re.sub(r"\s+", " ", text.replace("\n", " ")).strip(" \t\"'`，,。.;；:")
    if not text:
        return ""
    # 若整段仍是底层工具名，不直接吐给前端
    low = text.strip().lower().replace("-", "_")
    if low in _AGY_LOW_LEVEL_TOOL_NAMES:
        return ""
    limit = max(1, int(max_chars or 36))
    if len(text) > limit:
        text = text[:limit].rstrip(" \t\"'`，,。.;；:")
    return text


_PROGRESS_ROLE_LABELS = {
    "test fixer": "修复单测",
    "code fixer": "修复代码",
    "diff auditor": "变更复核",
    "unit test runner": "运行单测",
    "codebase researcher": "代码调研",
    "subagent": "子任务",
    "running": "进行中",
    "done": "已完成",
}
_PROGRESS_TASK_PREFIX_RE = re.compile(r"^(?:任务[：:]\s*)+")
_PROGRESS_WAITING_RE = re.compile(r"^waiting\s+for\b[\s:：-]*", re.IGNORECASE)
_PROGRESS_CHINESE_RE = re.compile(r"[\u3400-\u9fff]")


def _strip_progress_task_prefix(raw: str) -> str:
    return _PROGRESS_TASK_PREFIX_RE.sub("", str(raw or "").strip())


def _localize_progress_label(raw: str) -> str:
    text = _strip_progress_task_prefix(raw)
    waiting = _PROGRESS_WAITING_RE.match(text)
    if waiting:
        text = _strip_progress_task_prefix(text[waiting.end():])
        intent = _PROGRESS_CHINESE_RE.search(text)
        if intent:
            return text[intent.start():]
    return _PROGRESS_ROLE_LABELS.get(" ".join(text.lower().split()), text)


def _format_progress_task_title(raw: str) -> str:
    """生成不带任务前缀的短标题。"""
    cleaned = _clean_human_title(
        _localize_progress_label(raw), max_chars=AGY_PROGRESS_TITLE_MAX_CHARS
    )
    return _strip_progress_task_prefix(cleaned) or "进行中"


def _select_progress_task_title(candidates: list[str]) -> str:
    waiting_title = ""
    for raw in candidates:
        title = _format_progress_task_title(raw)
        if title == "进行中":
            continue
        text = _strip_progress_task_prefix(raw)
        if _PROGRESS_WAITING_RE.match(text) and not _PROGRESS_CHINESE_RE.search(text):
            waiting_title = waiting_title or title
            continue
        if waiting_title and not _PROGRESS_CHINESE_RE.search(title):
            continue
        return title
    return waiting_title or "进行中"


def _humanize_progress_stage(raw: str, *, fallback: str = "正在处理中") -> str:
    """阶段文案人话化：过滤工具名与套话。"""
    cleaned = _clean_human_title(_localize_progress_label(raw))
    if not cleaned:
        return fallback
    low = cleaned.strip().lower().replace("-", "_")
    if low in _AGY_LOW_LEVEL_TOOL_NAMES:
        return fallback
    return cleaned


def _unwrap_agy_jsonish(value: Any) -> Any:
    """展开 Antigravity 常见的「字符串套 JSON / 多余引号」参数。"""
    cur: Any = value
    for _ in range(3):
        if isinstance(cur, str):
            s = cur.strip()
            if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
                s = s[1:-1].strip()
            if s.startswith("{") or s.startswith("["):
                try:
                    cur = json.loads(s)
                    continue
                except (json.JSONDecodeError, TypeError, ValueError):
                    return s
            return s
        break
    return cur


def _normalize_agy_step_status(raw: Any) -> str:
    status = str(raw or "").strip().lower().replace("-", "_")
    if status in {"done", "completed", "complete", "success", "finished", "skipped", "skip"}:
        return "done"
    if status in {"in_progress", "inprogress", "running", "active", "working"}:
        return "running"
    return "pending"


def _steps_to_sub_items(steps: list[Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for step in steps:
        if isinstance(step, str):
            title = _clean_human_title(step) or step.strip()[:36]
            if not title:
                continue
            items.append({"name": title, "status": "pending", "percent": 0, "detail": ""})
            continue
        if not isinstance(step, dict):
            continue
        title = _clean_human_title(
            str(step.get("title") or step.get("name") or step.get("label") or "").strip()
        )
        if not title:
            continue
        status = _normalize_agy_step_status(step.get("status"))
        percent: float | None
        if status == "done":
            percent = 100.0
        elif status == "running":
            percent = None
        else:
            percent = 0.0
        items.append({"name": title, "status": status, "percent": percent, "detail": ""})
    return items


def _estimate_progress_from_sub_items(
    sub_items: list[dict[str, Any]],
    *,
    elapsed_seconds: float,
) -> tuple[float | None, int | None]:
    """无显式 percent 时，按子步骤完成数估算 percent / ETA。"""
    total = len(sub_items)
    if total <= 0:
        return None, None
    done_count = sum(1 for item in sub_items if str(item.get("status") or "") == "done")
    percent = round(done_count / total * 100.0, 1)
    eta_seconds: int | None = None
    if done_count > 0 and done_count < total and elapsed_seconds > 5:
        eta_seconds = int(elapsed_seconds / done_count * (total - done_count))
    return percent, eta_seconds


def _iter_agy_transcript_objects(head_text: str, tail_text: str) -> list[dict[str, Any]]:
    """按切片顺序解析 transcript 中的 JSON 对象。"""
    objects: list[dict[str, Any]] = []
    # 小文件的首尾切片相同。保留各片段中内容相同但实际重复发生的事件。
    for blob in (head_text, tail_text if tail_text != head_text else ""):
        if not blob:
            continue
        for raw in blob.replace("\r\n", "\n").split("\n"):
            line = raw.strip()
            if not line:
                continue
            start = line.find("{")
            end = line.rfind("}")
            if start < 0 or end <= start:
                continue
            snippet = line[start : end + 1]
            try:
                obj = json.loads(snippet)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            objects.append(obj)
    return objects


def _agy_transcript_message(obj: dict[str, Any]) -> tuple[set[str], str]:
    kinds = {str(obj.get(key) or "").strip().lower() for key in ("type", "role")}
    for key in ("content", "text"):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return kinds, value.strip()
    return kinds, ""


def _is_agy_user_message(kinds: set[str], message: str) -> bool:
    return bool(kinds & {"user", "user_input"} or "<USER_REQUEST>" in message.upper())


def _parse_agy_transcript_live_signals(head_text: str, tail_text: str) -> dict[str, Any]:
    """从 transcript 切片提取最后一次 update_steps / update_focus 与末次工具名。"""
    last_steps: list[Any] | None = None
    last_focus = ""
    last_tool = ""
    subagent_role = ""
    last_turn_completed = False
    for obj in _iter_agy_transcript_objects(head_text, tail_text):
        kinds, message = _agy_transcript_message(obj)
        if _is_agy_user_message(kinds, message):
            last_steps = None
            last_focus = ""
            last_tool = ""
            subagent_role = ""
            last_turn_completed = False
            continue
        calls = obj.get("tool_calls")
        if calls:
            last_turn_completed = False
        elif message and kinds & {"assistant", "model", "planner_response"}:
            last_turn_completed = True
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict):
                continue
            name = str(call.get("name") or "").strip()
            if not name:
                continue
            last_tool = name
            args = call.get("args") if isinstance(call.get("args"), dict) else {}
            if name == "update_steps":
                steps_val = _unwrap_agy_jsonish(args.get("steps"))
                if isinstance(steps_val, list):
                    last_steps = steps_val
                elif isinstance(steps_val, dict):
                    nested = steps_val.get("steps")
                    if isinstance(nested, list):
                        last_steps = nested
            elif name == "update_focus":
                focus_val = _unwrap_agy_jsonish(args.get("focus"))
                if focus_val is None:
                    focus_val = _unwrap_agy_jsonish(args.get("message") or args.get("text"))
                focus_text = str(focus_val or "").strip()
                if focus_text:
                    last_focus = focus_text
            elif name == "invoke_subagent":
                role_val = (
                    args.get("role")
                    or args.get("Role")
                    or args.get("agent_role")
                    or args.get("subagent_type")
                )
                role_text = str(_unwrap_agy_jsonish(role_val) or "").strip()
                if role_text:
                    subagent_role = role_text
    return {
        "steps": last_steps,
        "focus": last_focus,
        "last_tool": last_tool,
        "has_update_steps": last_steps is not None,
        "subagent_role": subagent_role,
        "turn_completed": last_turn_completed,
    }


def _extract_latest_agy_user_title(head_text: str, tail_text: str) -> str:
    """优先取最新一轮用户提问（先 tail 后 head 的最后一条），严禁固定抓对话开头旧题。"""
    for obj in reversed(_iter_agy_transcript_objects("", tail_text or head_text)):
        kinds, message = _agy_transcript_message(obj)
        if _is_agy_user_message(kinds, message):
            match = _AGY_USER_REQUEST_RE.search(message)
            return _clean_agy_title_fragment(match.group(1) if match else message)
    return ""


def _transcript_indicates_manual_stop(tail_text: str) -> bool:
    """transcript 末尾出现取消/中断/停止记录时，视为用户已手动停止。"""
    if not tail_text:
        return False
    # 只看尾部靠后的若干行，避免历史旧中断误伤
    lines = [ln.strip() for ln in tail_text.replace("\r\n", "\n").split("\n") if ln.strip()]
    recent = lines[-40:] if len(lines) > 40 else lines
    recent_blob = "\n".join(recent)
    for raw in recent:
        try:
            start = raw.find("{")
            end = raw.rfind("}")
            if start < 0 or end <= start:
                if _AGY_STOP_SIGNAL_RE.search(raw):
                    return True
                continue
            obj = json.loads(raw[start : end + 1])
        except (json.JSONDecodeError, TypeError, ValueError):
            if _AGY_STOP_SIGNAL_RE.search(raw):
                return True
            continue
        if not isinstance(obj, dict):
            continue
        for key in ("type", "event", "status", "state", "reason", "stop_reason", "finish_reason"):
            val = str(obj.get(key) or "").strip()
            if val and _AGY_STOP_SIGNAL_RE.search(val):
                return True
        content = str(obj.get("content") or obj.get("message") or "")
        if content and _AGY_STOP_SIGNAL_RE.search(content):
            # 仅当看起来像系统/状态事件时认定，避免普通业务文案误伤
            type_text = str(obj.get("type") or obj.get("event") or "").lower()
            if any(token in type_text for token in ("cancel", "stop", "interrupt", "error", "system")):
                return True
            if obj.get("cancelled") is True or obj.get("canceled") is True or obj.get("interrupted") is True:
                return True
        if obj.get("cancelled") is True or obj.get("canceled") is True or obj.get("interrupted") is True:
            return True
    return bool(_AGY_STOP_SIGNAL_RE.search(recent_blob) and re.search(
        r"(?i)\"(?:type|event|status|stop_reason|finish_reason)\"\s*:",
        recent_blob,
    ))


_GENERIC_SUBAGENT_ROLES = {
    "后端开发", "前端开发", "变更复核", "测试与变更复核", "修复单测", "单测验证",
    "工具维护", "资料调研", "协同任务", "子任务", "子任务执行中", "进行中", "正在执行",
    "执行任务", "执行子任务", "完成任务", "处理任务", "任务执行", "开发", "测试", "复核",
    "协同执行", "请继续", "继续执行", "请按要求执行",
}
_SUBAGENT_ACTION_RE = re.compile(
    r"^(?:新增|添加|补充|补齐|实现|修改|调整|更新|完善|改造|修复|解决|优化|重构|"
    r"移除|删除|合并|去重|过滤|提炼|检查|复核|验证|校验|测试|排查|定位|分析|梳理|"
    r"运行|执行|处理|整理|编写|生成|接入|支持|统一|记录|读取|保留|展示|修正)"
)


def _is_specific_subagent_title(text: str) -> bool:
    title = _strip_progress_task_prefix(text).strip(" 「」")
    return bool(
        _PROGRESS_CHINESE_RE.search(title)
        and title not in _GENERIC_SUBAGENT_ROLES
        and _localize_progress_label(title) not in _GENERIC_SUBAGENT_ROLES
    )


def _summarize_subagent_task(text: str) -> tuple[str, str]:
    for line in text.splitlines():
        line = re.sub(r"^\s*(?:(?:[#>*-]+|\d+[.、)])\s*)*", "", line)
        line = re.sub(r"^(?:\[[^\]]+\]\s*)+", "", line)
        line = re.sub(r"^(?:具体任务|本次任务|任务说明|任务摘要|目标|任务)\s*[：:]\s*", "", line)
        if re.match(r"^(?:修改范围|允许|禁止|只允许|仅允许|执行约束|验收要求|负责文件)\s*[：:]", line):
            continue
        line = re.sub(r"^(?:请你|请|需要|负责)\s*", "", line)
        sentence = re.split(r"[。！？!?；;]", line, maxsplit=1)[0].strip()
        if not _SUBAGENT_ACTION_RE.match(sentence):
            continue
        # 路径和命令保留在原始任务里，卡片只展示可读摘要。
        sentence = re.sub(r"`[^`]*`|\S*[/\\]\S*", " ", sentence)
        sentence = " ".join(sentence.split()).strip(" ，、：:")
        title = re.split(r"[，、,:：]", sentence, maxsplit=1)[0][:14].rstrip()
        if len(title) >= 4 and _is_specific_subagent_title(title):
            return title, sentence[:40].rstrip(" ，、：:")
    return "", ""


def _resolve_agy_live_title(
    *,
    sub_items: list[dict[str, Any]],
    focus_text: str,
    head_text: str,
    tail_text: str,
    conv_id: str,
    signals: dict[str, Any] | None = None,
    task_log: str = "",
) -> str:
    """标题优先级：进行中步骤 / focus → 最新用户提问 → 子 Agent Role。"""
    running_step = next(
        (item for item in sub_items if str(item.get("status") or "") == "running"),
        None,
    )
    candidates: list[str] = []
    if running_step:
        candidates.append(str(running_step.get("name") or ""))
    if focus_text:
        candidates.append(focus_text)
    latest_user = _extract_latest_agy_user_title(head_text, tail_text)
    if latest_user:
        candidates.append(latest_user)
    role = str((signals or {}).get("subagent_role") or "").strip()
    if role:
        candidates.append(role)
    title = _select_progress_task_title([
        candidate for candidate in candidates
        if _localize_progress_label(candidate) not in _GENERIC_SUBAGENT_ROLES
    ])
    if title != "进行中":
        return title
    for obj in _iter_agy_transcript_objects(head_text, tail_text):
        kinds, message = _agy_transcript_message(obj)
        if _is_agy_user_message(kinds, message):
            title, _ = _summarize_subagent_task(message)
            if title:
                return title
    return _summarize_subagent_task(task_log)[0] or "协同任务"


def _extract_agy_stage_detail(
    tail_text: str,
    latest_task_name: str | None,
) -> tuple[str, str]:
    """优先提取最近工具名/命令摘要，否则用最新 task 日志文件名。"""
    tool_name = ""
    detail = ""
    # 从尾部 JSON 行倒序解析 tool_calls
    for line in reversed(tail_text.replace("\r\n", "\n").split("\n")):
        line = line.strip()
        if not line or '"tool_calls"' not in line:
            continue
        try:
            # 可能被 16KB 截断，尽量定位第一个完整 JSON 对象
            start = line.find("{")
            end = line.rfind("}")
            if start < 0 or end <= start:
                continue
            obj = json.loads(line[start : end + 1])
        except (json.JSONDecodeError, TypeError, ValueError):
            # 退化：正则抓 name
            name_match = re.search(r'"name"\s*:\s*"([A-Za-z0-9_.-]{2,64})"', line)
            if name_match:
                tool_name = name_match.group(1)
                cmd_match = re.search(
                    r'"(?:CommandLine|command|cmd)"\s*:\s*"([^"]{0,200})"',
                    line,
                )
                if cmd_match:
                    detail = cmd_match.group(1).replace("\\n", " ").replace('\\"', '"')
                break
            continue
        calls = obj.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            continue
        last = calls[-1] if isinstance(calls[-1], dict) else None
        if not last:
            continue
        tool_name = str(last.get("name") or "").strip()
        args = last.get("args") if isinstance(last.get("args"), dict) else {}
        for key in ("CommandLine", "command", "cmd", "prompt", "query", "path"):
            val = args.get(key)
            if val:
                detail = str(val).strip()
                break
        if not detail:
            summary = last.get("toolSummary") or last.get("summary")
            if summary:
                detail = str(summary).strip()
        break

    if tool_name:
        return tool_name[:80], _truncate_log_line(detail, 240)
    if latest_task_name:
        return "task_log", latest_task_name
    return "antigravity", ""


def _extract_agy_log_tail_from_transcript(tail_text: str, max_lines: int = 10) -> list[str]:
    """从 transcript 尾部提取可读摘要行。"""
    lines_out: list[str] = []
    for raw in tail_text.replace("\r\n", "\n").split("\n"):
        raw = raw.strip()
        if not raw:
            continue
        summary = ""
        try:
            start = raw.find("{")
            end = raw.rfind("}")
            if start >= 0 and end > start:
                obj = json.loads(raw[start : end + 1])
                if isinstance(obj, dict):
                    t = str(obj.get("type") or "").strip()
                    content = str(obj.get("content") or "").strip()
                    thinking = str(obj.get("thinking") or "").strip()
                    calls = obj.get("tool_calls")
                    if isinstance(calls, list) and calls:
                        names = [
                            str(c.get("name") or "").strip()
                            for c in calls
                            if isinstance(c, dict) and c.get("name")
                        ]
                        if names:
                            summary = f"tool: {', '.join(names[:3])}"
                    elif content:
                        first = content.split("\n", 1)[0].strip()
                        summary = f"{t or 'event'}: {first}" if t else first
                    elif thinking:
                        first = thinking.split("\n", 1)[0].strip()
                        summary = f"thinking: {first}"
        except (json.JSONDecodeError, TypeError, ValueError):
            summary = raw
        if summary:
            lines_out.append(summary)
    return _normalize_agy_log_tail(lines_out, max_lines=max_lines)


def _scan_antigravity_live_progress(now: float) -> list[dict[str, Any]]:
    """扫描 Antigravity brain 下近活跃会话，生成看板进度条目（无需子 Agent 主动上报）。"""
    root = AGY_BRAIN_DIR
    if not root.exists() or not root.is_dir():
        return []

    items: list[dict[str, Any]] = []
    try:
        conv_dirs = [p for p in root.iterdir() if p.is_dir()]
    except OSError:
        return []

    for conv_dir in conv_dirs:
        conv_id = conv_dir.name.strip()
        if not conv_id:
            continue
        tasks_dir = conv_dir / ".system_generated" / "tasks"
        transcript_path = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"

        task_logs: list[tuple[Path, float]] = []
        if tasks_dir.is_dir():
            try:
                for log_path in tasks_dir.glob("task-*.log"):
                    if not log_path.is_file():
                        continue
                    mtime = _file_mtime(log_path)
                    if mtime is None:
                        continue
                    if now - mtime <= float(AGY_LIVE_WINDOW_SECONDS):
                        task_logs.append((log_path, mtime))
            except OSError:
                pass

        transcript_mtime = _file_mtime(transcript_path) if transcript_path.is_file() else None
        transcript_live = bool(
            transcript_mtime is not None
            and now - transcript_mtime <= float(AGY_TRANSCRIPT_LIVE_SECONDS)
        )
        if not task_logs and not transcript_live:
            continue

        # 会话整体也需落在 15 分钟活动窗口内
        latest_mtime = max(
            [mt for _, mt in task_logs]
            + ([transcript_mtime] if transcript_mtime is not None else []),
            default=None,
        )
        if latest_mtime is None or now - latest_mtime > float(AGY_LIVE_WINDOW_SECONDS):
            continue

        updated_at = latest_mtime

        head_text, tail_text = ("", "")
        if transcript_path.is_file():
            head_text, tail_text = _read_bytes_head_tail(transcript_path, AGY_TRANSCRIPT_SLICE_BYTES)

        # 同步感知手动停止：末尾取消/中断记录，或 45s 内无 task 写入且 transcript 也停更
        if _transcript_indicates_manual_stop(tail_text):
            continue
        recent_task_logs_45 = [
            (path, mt)
            for path, mt in task_logs
            if now - mt <= float(AGY_MANUAL_STOP_IDLE_SECONDS)
        ]
        transcript_fresh_45 = bool(
            transcript_mtime is not None
            and now - transcript_mtime <= float(AGY_MANUAL_STOP_IDLE_SECONDS)
        )
        if not recent_task_logs_45 and not transcript_fresh_45:
            continue

        signals = _parse_agy_transcript_live_signals(head_text, tail_text)
        raw_steps = signals.get("steps") if isinstance(signals.get("steps"), list) else None
        sub_items = _steps_to_sub_items(raw_steps) if raw_steps is not None else []
        has_update_steps = bool(signals.get("has_update_steps"))
        last_tool = str(signals.get("last_tool") or "").strip().lower()
        focus_text = str(signals.get("focus") or "").strip()

        recent_task_logs = [
            (path, mt)
            for path, mt in task_logs
            if now - mt <= float(AGY_TASK_LOG_RECENT_SECONDS)
        ]
        if signals.get("turn_completed") and not recent_task_logs:
            continue

        # 精准过滤假进行中：已全部收工 / send_message 闲置 / 普通闲聊
        if sub_items and all(str(item.get("status") or "") == "done" for item in sub_items):
            continue
        idle_seconds = max(0.0, now - float(updated_at))
        if last_tool == "send_message" and idle_seconds > float(AGY_SEND_MESSAGE_IDLE_SECONDS):
            continue
        if not has_update_steps and not recent_task_logs:
            continue

        latest_task_path: Path | None = None
        latest_task_mtime: float | None = None
        if task_logs:
            latest_task_path, latest_task_mtime = max(task_logs, key=lambda item: item[1])

        # 本轮耗时：优先最新活跃 task 日志开始时间；否则用最新 update_steps 轮次对应的 transcript mtime
        if latest_task_path is not None:
            started_at = _file_ctime_or_mtime(latest_task_path) or float(latest_task_mtime or updated_at)
        elif has_update_steps and transcript_mtime is not None:
            started_at = float(transcript_mtime)
        else:
            started_at = float(updated_at)

        task_head = ""
        if latest_task_path is not None:
            task_head, _ = _read_bytes_head_tail(latest_task_path, AGY_TRANSCRIPT_SLICE_BYTES)
        title = _resolve_agy_live_title(
            sub_items=sub_items,
            focus_text=focus_text,
            head_text=head_text,
            tail_text=tail_text,
            conv_id=conv_id,
            signals=signals,
            task_log=task_head,
        )

        running_step = next(
            (item for item in sub_items if str(item.get("status") or "") == "running"),
            None,
        )
        stage_candidate = focus_text or (str(running_step.get("name") or "") if running_step else "")
        stage = _humanize_progress_stage(stage_candidate, fallback="正在处理中")

        # detail 只保留人话摘要，绝不回传底层工具名
        detail = ""
        if focus_text and _clean_human_title(focus_text):
            detail = _truncate_log_line(_clean_human_title(focus_text), 240)
        elif running_step:
            detail = _truncate_log_line(str(running_step.get("name") or ""), 240)
        if not detail:
            detail = _summarize_subagent_task(task_head)[1]

        elapsed_seconds = max(0.0, now - float(started_at))
        percent: float | None = None
        eta_seconds: int | None = None
        if sub_items:
            percent, eta_seconds = _estimate_progress_from_sub_items(
                sub_items,
                elapsed_seconds=elapsed_seconds,
            )

        if latest_task_path is not None:
            log_tail = _read_text_tail_lines_capped(latest_task_path, max_lines=10)
        else:
            log_tail = _extract_agy_log_tail_from_transcript(tail_text, max_lines=10)

        items.append(
            {
                "id": f"agy-live:{conv_id[:12]}",
                "_conversation_id": conv_id,
                "title": title,
                "executor": "antigravity_subagent",
                "source": "antigravity_live",
                "status": "running",
                "percent": percent,
                "stage": stage,
                "detail": detail,
                "eta_seconds": eta_seconds,
                "sub_items": sub_items,
                "log_tail": log_tail,
                "started_at": started_at,
                "updated_at": updated_at,
            }
        )

    return items


def _active_run_started_at(run: dict[str, Any], now: float) -> float:
    try:
        return float(run.get("started_ts"))
    except (TypeError, ValueError):
        try:
            return dt.datetime.fromisoformat(str(run.get("started_at") or "")).timestamp()
        except (ValueError, OSError, OverflowError):
            return now


def _active_run_log_path(run: dict[str, Any]) -> Path | None:
    log_name = str(run.get("log_file") or "").strip()
    if log_name and "/" not in log_name and "\\" not in log_name and ".." not in log_name:
        return ACTIVE_RUNS_PATH.parent / log_name
    return None


def _finish_idle_subagent_runs(runs: list[dict[str, Any]], now: float) -> bool:
    running = [
        run for run in runs
        if run.get("status") == "running" and str(run.get("run_id") or "").startswith("subagent:")
    ]
    if not running:
        return False

    state_path = ACTIVE_RUNS_PATH.parent / ".subagent_state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        state = {}
    except (OSError, ValueError):
        return False
    bindings = state.get("bindings", {}) if isinstance(state, dict) else None
    if not isinstance(bindings, dict):
        return False
    conversation_by_run = {
        run_id: conv_id for conv_id, run_id in bindings.items()
        if isinstance(run_id, str) and conv_id not in {"", ".", ".."}
        and not any(char in conv_id for char in "/\\:")
    }

    changed = False
    for run in running:
        conv_id = conversation_by_run.get(run["run_id"])
        started_at = _active_run_started_at(run, now)
        last_activity = started_at
        ended = False
        if conv_id:
            generated = AGY_BRAIN_DIR / conv_id / ".system_generated"
            transcript = generated / "logs" / "transcript.jsonl"
            transcript_mtime = _file_mtime(transcript)
            last_activity = max(last_activity, transcript_mtime or started_at)
            for task_log in (generated / "tasks").glob("task-*.log"):
                if task_log.is_file():
                    last_activity = max(last_activity, _file_mtime(task_log) or started_at)
            idle_limit = AGY_MANUAL_STOP_IDLE_SECONDS
            if transcript_mtime is not None and now - last_activity <= idle_limit:
                head, tail = _read_bytes_head_tail(transcript, AGY_TRANSCRIPT_SLICE_BYTES)
                ended = _transcript_indicates_manual_stop(tail)
                if not ended:
                    steps = _parse_agy_transcript_live_signals(head, tail).get("steps")
                    sub_items = _steps_to_sub_items(steps) if isinstance(steps, list) else []
                    ended = bool(sub_items) and all(item["status"] == "done" for item in sub_items)
        else:
            log_path = _active_run_log_path(run)
            if log_path is not None:
                last_activity = max(last_activity, _file_mtime(log_path) or started_at)
            idle_limit = SUBAGENT_UNBOUND_IDLE_SECONDS

        if ended or now - last_activity > idle_limit:
            run["status"] = "done"
            run["finished_at"] = dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S")
            run["duration_seconds"] = round(max(0.0, now - started_at), 2)
            changed = True
    return changed


def _active_run_to_progress_item(run: dict[str, Any], now: float) -> dict[str, Any] | None:
    run_id = str(run.get("run_id") or "").strip()
    if not run_id:
        return None

    started_at = _active_run_started_at(run, now)
    updated_at = started_at
    # 若日志存在，用 mtime 作为最近心跳近似
    log_path = _active_run_log_path(run)
    log_tail: list[str] = []
    if log_path is not None and log_path.is_file():
        updated_at = max(updated_at, _file_mtime(log_path) or started_at)
        log_tail = _read_text_tail_lines(log_path, max_lines=5)

    title = str(run.get("title") or "").strip() if run.get("title_is_explicit") else ""
    if not title:
        title = _select_progress_task_title(
            [str(run.get(key) or "") for key in ("title", "task_id", "stage", "role")] + [run_id]
        )
    detail = str(run.get("detail") or "").strip()
    if run_id.startswith("subagent:"):
        if not _is_specific_subagent_title(title):
            recovered_title, recovered_detail = _summarize_subagent_task(detail or "\n".join(log_tail))
            title = recovered_title or "协同任务"
            detail = detail or recovered_detail
    else:
        detail = detail or str(run.get("task_id") or "").strip()
    executor = str(run.get("agent") or run.get("executor") or "").strip()
    raw_stage = str(run.get("stage") or run.get("role") or run.get("capability") or "").strip()
    stage = _humanize_progress_stage(raw_stage) if raw_stage else ""
    return {
        "id": run_id,
        "title": title,
        "executor": executor,
        "model": str(
            run.get("model")
            or ((run.get("token_breakdown") or {}).get("model") if isinstance(run.get("token_breakdown"), dict) else "")
            or ""
        ).strip(),
        "source": "active_run",
        "status": "running",
        "percent": None,
        "stage": stage,
        "detail": detail,
        "eta_seconds": run.get("eta_seconds"),
        "sub_items": [],
        "log_tail": log_tail,
        "started_at": started_at,
        "updated_at": updated_at,
    }


def list_progress_items(now: float | None = None) -> dict[str, Any]:
    """汇总主动上报进度 + active_runs 兜底 + Antigravity 实时扫描，附带 stale/elapsed 计算。"""
    ts = float(now) if now is not None else time.time()
    PROGRESS_DIR.mkdir(parents=True, exist_ok=True)

    reported_items: list[dict[str, Any]] = []
    reported_ids: set[str] = set()
    for path in sorted(PROGRESS_DIR.glob("*.json")):
        payload = _load_progress_payload(path)
        if not payload:
            continue
        item_id = str(payload.get("id") or path.stem).strip()
        try:
            item_id = sanitize_progress_id(item_id)
        except ValueError:
            continue
        payload["id"] = item_id
        payload["source"] = "reported"
        annotated = _annotate_progress_item(payload, ts)
        reported_items.append(annotated)
        reported_ids.add(item_id)

    fallback_items: list[dict[str, Any]] = []
    try:
        with _active_runs_file_lock():
            active_raw = _read_active_runs_raw()
            runs = active_raw["runs"]
            if _finish_idle_subagent_runs(runs, ts):
                _write_active_runs_state(runs, plan_id=active_raw["plan_id"], max_history=len(runs))
    except Exception:
        active_raw = {"runs": []}

    state = _load_progress_payload(ACTIVE_RUNS_PATH.parent / ".subagent_state.json") or {}
    bindings = state.get("bindings")
    if not isinstance(bindings, dict):
        bindings = {}

    known_ids = set(reported_ids)
    for run in active_raw.get("runs") or []:
        if not isinstance(run, dict):
            continue
        if str(run.get("status") or "").strip().lower() != "running":
            continue
        converted = _active_run_to_progress_item(run, ts)
        if not converted:
            continue
        if converted["id"] in known_ids:
            continue
        # 若上报 ID 是 run_id 的安全化变体，也视为已覆盖
        slug = re.sub(r"[^A-Za-z0-9._-]+", "_", converted["id"]).strip("._-")[:80]
        if slug and slug in reported_ids:
            continue
        annotated_fallback = _annotate_progress_item(converted, ts)
        fallback_items.append(annotated_fallback)
        known_ids.add(str(annotated_fallback.get("id") or converted["id"]))

    agy_items: list[dict[str, Any]] = []
    try:
        scanned = _scan_antigravity_live_progress(ts)
    except Exception:
        scanned = []
    fallback_by_id = {item["id"]: item for item in fallback_items}
    merged_ids: set[str] = set()
    for raw_item in scanned:
        raw_item = dict(raw_item)
        conv_id = raw_item.pop("_conversation_id", "")
        item_id = str(raw_item.get("id") or "").strip()
        run_id = bindings.get(conv_id)
        bound = fallback_by_id.get(run_id) if isinstance(run_id, str) and run_id.startswith("subagent:") else None
        if bound:
            item_id = run_id
            if item_id in merged_ids:
                continue
            merged_ids.add(item_id)
            raw_item["id"] = item_id
            if _is_specific_subagent_title(bound["title"]):
                raw_item["title"] = bound["title"]
            if bound["detail"]:
                raw_item["detail"] = bound["detail"]
        elif not item_id or item_id in known_ids:
            continue
        annotated_agy = _annotate_progress_item(raw_item, ts)
        agy_items.append(annotated_agy)
        known_ids.add(item_id)

    items = reported_items + [item for item in fallback_items if item["id"] not in merged_ids] + agy_items
    items.sort(
        key=lambda item: (
            0 if str(item.get("status") or "") == "running" else 1,
            -float(item.get("updated_at") or 0.0),
            str(item.get("id") or ""),
        )
    )
    active_count = sum(1 for item in items if str(item.get("status") or "") == "running")
    return {
        "ok": True,
        "now": ts,
        "active_count": active_count,
        "stale_threshold_seconds": PROGRESS_STALE_SECONDS,
        "items": items,
    }


def cmd_progress(args: argparse.Namespace) -> int:
    """CLI：上报/完成/失败/清理实时任务进度。"""
    if getattr(args, "clear", False):
        task_id = getattr(args, "id", None)
        try:
            removed = clear_progress(task_id)
        except ValueError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2
        payload = {"ok": True, "removed": removed, "id": task_id}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            if task_id:
                print(f"已清理进度项: {task_id}（removed={removed}）")
            else:
                print(f"已清理完成/失败进度项: removed={removed}")
        return 0

    task_id = getattr(args, "id", None)
    if not task_id:
        print("错误: 上报进度时必须提供 --id", file=sys.stderr)
        return 2

    kwargs: dict[str, Any] = {}
    if args.title is not None:
        kwargs["title"] = args.title
    if args.executor is not None:
        kwargs["executor"] = args.executor
    if args.stage is not None:
        kwargs["stage"] = args.stage
    if args.detail is not None:
        kwargs["detail"] = args.detail
    if args.percent is not None:
        kwargs["percent"] = args.percent
    if args.eta is not None:
        kwargs["eta_seconds"] = args.eta
    if args.status is not None:
        kwargs["status"] = args.status
    if args.sub_items is not None:
        try:
            parsed = json.loads(args.sub_items)
        except json.JSONDecodeError as exc:
            print(f"错误: --sub-items 不是合法 JSON: {exc}", file=sys.stderr)
            return 2
        if not isinstance(parsed, list):
            print("错误: --sub-items 必须是 JSON 数组", file=sys.stderr)
            return 2
        kwargs["sub_items"] = parsed
    if args.log_line is not None:
        kwargs["log_line"] = args.log_line

    if args.done and args.fail:
        print("错误: --done 与 --fail 不能同时使用", file=sys.stderr)
        return 2
    if args.done:
        kwargs["status"] = "done"
        kwargs["percent"] = 100.0
        kwargs["eta_seconds"] = 0
    elif args.fail:
        kwargs["status"] = "failed"

    try:
        result = upsert_progress(task_id, **kwargs)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        pct = result.get("percent")
        pct_text = "-" if pct is None else f"{pct:g}%"
        print(
            f"进度已更新: id={result.get('id')} status={result.get('status')} "
            f"percent={pct_text} stage={result.get('stage') or '-'}"
        )
    return 0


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
    batch_id: str | None = None,
    plan_item_id: str | None = None,
    attempt_id: str | None = None,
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

    eff_batch = str(batch_id or "").strip() or f"subagent:{clean_run_id}"
    eff_item = str(plan_item_id or "").strip() or clean_role
    eff_attempt = str(attempt_id or "").strip() or "A01"
    entry: dict[str, Any] = {
        "run_id": clean_run_id,
        "batch_id": eff_batch,
        "plan_item_id": eff_item,
        "attempt_id": eff_attempt,
        "task_id": clean_role,
        "title": clean_role,
        "detail": preview_text,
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
    try:
        append_ledger_event(
            {
                "batch_id": eff_batch,
                "plan_item_id": eff_item,
                "attempt_id": eff_attempt,
                "phase": "start",
                "run_id": clean_run_id,
                "executor": "antigravity_subagent",
                "role": clean_role,
                "title": clean_role,
                "model": clean_model,
                "status": "running",
                "started_ts": start_ts,
                "owned_files": dedup_files,
            }
        )
    except Exception as exc:
        _append_live_log(f"[ledger_error] subagent start 记账失败: {exc}\n")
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
    batch_id: str | None = None,
    plan_item_id: str | None = None,
    attempt_id: str | None = None,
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
                    actual_model = str(token_breakdown.get("model") or "").strip()
                    if actual_model:
                        merged["model"] = actual_model
                runs[idx] = merged
                updated_entry = dict(merged)
                break

        if updated_entry is None:
            return None
        _write_active_runs_state(runs, plan_id=current.get("plan_id"))

    duration_seconds = updated_entry["duration_seconds"]
    eff_batch = str(updated_entry.get("batch_id") or batch_id or "").strip() or f"subagent:{clean_run_id}"
    eff_item = str(updated_entry.get("plan_item_id") or plan_item_id or "").strip() or str(updated_entry.get("task_id") or "subagent")
    eff_attempt = str(updated_entry.get("attempt_id") or attempt_id or "").strip() or "A01"
    try:
        append_ledger_event(
            {
                "batch_id": eff_batch,
                "plan_item_id": eff_item,
                "attempt_id": eff_attempt,
                "phase": "finish",
                "run_id": clean_run_id,
                "executor": "antigravity_subagent",
                "role": str(updated_entry.get("task_id") or "subagent"),
                "title": str(updated_entry.get("title") or "subagent"),
                "model": str(updated_entry.get("model") or "inherit"),
                "status": final_status,
                "started_ts": updated_entry.get("started_ts"),
                "ended_ts": end_ts,
                "duration_seconds": duration_seconds,
                "tokens_used": tokens_used,
                "token_source": (
                    str((token_breakdown or {}).get("source") or "transcript")
                    if tokens_used is not None
                    else "none"
                ),
                "token_reason": "" if tokens_used is not None else "transcript_missing",
                "owned_files": list(updated_entry.get("owned_files") or []),
                "changed_files": [],
                "error": clean_error,
            }
        )
    except Exception as exc:
        _append_live_log(f"[ledger_error] subagent stop 记账失败: {exc}\n")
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


def get_manual_quota_level(agent: str, override: dict[str, Any] | None = None) -> str:
    """读取人工设置的额度水位（不做自动降档）。"""
    ov = override if override is not None else load_local_override()
    level = str((ov.get("quota_levels") or {}).get(agent) or "green").strip().lower()
    return level if level in QUOTA_LEVELS else "green"


def _extract_official_remaining_pct(agent: str, usage: dict[str, Any] | None = None) -> float | None:
    """从用量汇总中提取该 Agent 的官方 5H 剩余百分比；不可用时返回 None。"""
    summary = usage if isinstance(usage, dict) else _get_usage_summary_cached()
    quotas = summary.get("quotas") if isinstance(summary, dict) else None
    mod = usage_stats
    if mod is None:
        mod = sys.modules.get("usage_stats")
    extract_fn = getattr(mod, "extract_remaining_pct_5h", None) if mod is not None else None
    if callable(extract_fn):
        try:
            return extract_fn(quotas, agent=agent)
        except Exception:
            return None
    if not isinstance(quotas, dict):
        return None
    snap = quotas.get(agent)
    if not isinstance(snap, dict) or not snap.get("available"):
        return None
    raw = snap.get("remaining_5h")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and 0 <= float(raw) <= 100:
        return round(float(raw), 1)
    pools = snap.get("pools")
    values: list[float] = []
    if isinstance(pools, list):
        for pool in pools:
            if not isinstance(pool, dict):
                continue
            pct = pool.get("remaining_5h")
            if isinstance(pct, (int, float)) and not isinstance(pct, bool) and 0 <= float(pct) <= 100:
                values.append(float(pct))
    return round(min(values), 1) if values else None


def get_auto_degrade_info(agent: str, override: dict[str, Any] | None = None) -> dict[str, Any]:
    """返回自动降档评估信息（优先官方 5H remaining_pct，其次旧 Token 软阈值兜底）。"""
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

    remaining_pct = _extract_official_remaining_pct(agent, usage)
    token_over = threshold > 0 and tokens_5h > threshold
    triggered_level = "green"
    mode = "token_threshold"
    if remaining_pct is not None:
        mode = "official_5h_pct"
        mod = usage_stats or sys.modules.get("usage_stats")
        level_fn = getattr(mod, "triggered_level_from_remaining_pct", None) if mod is not None else None
        if callable(level_fn):
            try:
                triggered_level = str(level_fn(remaining_pct) or "green")
            except Exception:
                triggered_level = "green"
        else:
            if remaining_pct <= 10:
                triggered_level = "red"
            elif remaining_pct <= 25:
                triggered_level = "yellow"
            else:
                triggered_level = "green"
        over_threshold = triggered_level in {"yellow", "red"}
    else:
        over_threshold = token_over
        if token_over:
            triggered_level = "yellow"

    return {
        "over_threshold": over_threshold,
        "threshold": threshold,
        "tokens_5h": tokens_5h,
        "remaining_pct": remaining_pct,
        "mode": mode,
        "triggered_level": triggered_level if triggered_level in QUOTA_LEVELS else "green",
    }


def get_quota_level(agent: str, override: dict[str, Any] | None = None) -> str:
    """读取有效额度水位：人工 yellow/red 保持不变；green 时优先按官方 5H 剩余百分比自动降档。"""
    ov = override if override is not None else load_local_override()
    manual = get_manual_quota_level(agent, ov)
    if manual != "green":
        return manual

    info = get_auto_degrade_info(agent, ov)
    if info.get("mode") == "official_5h_pct":
        level = str(info.get("triggered_level") or "green").strip().lower()
        return level if level in QUOTA_LEVELS else "green"

    # 无官方百分比时，回退旧 Token 软阈值（仅降黄）
    if get_quota_threshold(agent, ov) <= 0:
        return "green"
    if info.get("over_threshold"):
        return "yellow"
    return "green"


def get_quota_level_state(agent: str, override: dict[str, Any] | None = None) -> dict[str, Any]:
    """返回人工水位 / 有效水位 / 是否自动降档。"""
    ov = override if override is not None else load_local_override()
    manual = get_manual_quota_level(agent, ov)
    effective = get_quota_level(agent, ov)
    return {
        "manual_level": manual,
        "effective_level": effective,
        "auto_downgraded": bool(effective != manual),
    }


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
        quota_state = get_quota_level_state(agent_id, override)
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
            "quota_level": quota_state["effective_level"],
            "manual_level": quota_state["manual_level"],
            "effective_level": quota_state["effective_level"],
            "auto_downgraded": quota_state["auto_downgraded"],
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
        "- 局部自测铁律：完工前仅运行本次改动对应的局部单测或语法检查，严禁在 Worker 内反复跑全量测试套件。",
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
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=str(cwd) if cwd is not None else str(REPO_ROOT),
            capture_output=True,
            check=True,
            timeout=5,
        )
        records = iter(result.stdout.decode("utf-8", errors="replace").split("\0"))
        paths = set()
        for record in records:
            if record:
                path = record[3:]
                if path and _normalize_path_pattern(path) != _WORKTREE_PROMPT_FILENAME:
                    paths.add(path)
                if "R" in record[:2] or "C" in record[:2]:
                    renamed_path = next(records, "")
                    if renamed_path and _normalize_path_pattern(renamed_path) != _WORKTREE_PROMPT_FILENAME:
                        paths.add(renamed_path)
        return paths
    except (OSError, subprocess.SubprocessError):
        return set()


def _dispatch_out_of_scope_files(
    changed_files: set[str], run_id: str, role_scope: list[str],
    lock_scope: list[str], blocked_files: list[str], *, isolated: bool,
) -> list[str]:
    concurrent_files = list(blocked_files)
    if not isolated:
        with _active_runs_file_lock():
            runs = _read_active_runs_raw()["runs"]
        for run in runs:
            if (
                run.get("run_id") != run_id
                and run.get("status") == "running"
                and run.get("workspace_mode") != "worktree"
            ):
                concurrent_files.extend(run.get("owned_files") or [])
                concurrent_files.extend(_run_lock_scope(run))
    return sorted(
        path for path in changed_files
        if any(not _files_overlap([path], scope) for scope in (role_scope, lock_scope) if scope)
        and not _files_overlap([path], concurrent_files)
    )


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
            if norm and _normalize_path_pattern(norm) != _WORKTREE_PROMPT_FILENAME and norm not in seen:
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


MERGE_LOCK_PATH = RUNS_DIR / ".merge.lock"
_WORKTREE_PROMPT_FILENAME = ".agent-hub-task.prompt.md"
_PROTECTED_REPO_RELS = (".agents/hooks.json", ".agent-hub/registry.json")
_MERGE_THREAD_LOCK = threading.RLock()


@contextlib.contextmanager
def _merge_file_lock():
    """串行化 merge_worktree 的跨进程文件锁（防并发合并竞态）。"""
    with _MERGE_THREAD_LOCK:
        MERGE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        with MERGE_LOCK_PATH.open("a+b") as lock_fp:
            if os.name == "nt":
                import msvcrt  # type: ignore

                lock_fp.seek(0)
                if lock_fp.tell() == 0 and MERGE_LOCK_PATH.stat().st_size == 0:
                    lock_fp.write(b"\0")
                    lock_fp.flush()
                lock_fp.seek(0)
                msvcrt.locking(lock_fp.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    lock_fp.seek(0)
                    msvcrt.locking(lock_fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl  # type: ignore

                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)


def _compute_file_sha256(path: Path) -> str:
    if not path.exists():
        return "<MISSING>"
    if path.is_dir():
        return "<DIR>"
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _capture_worktree_baseline(root: Path, owned_files: list[str]) -> dict[str, Any]:
    head_res = _git_run(["git", "rev-parse", "HEAD"], cwd=root, timeout=15)
    base_head = (
        head_res.stdout.decode("utf-8", errors="replace").strip()
        if head_res.returncode == 0
        else ""
    )
    hashes: dict[str, str] = {}
    for pat in owned_files:
        clean = _normalize_path_pattern(pat)
        if not clean:
            continue
        if any(ch in clean for ch in "*?["):
            for matched in sorted(root.glob(clean)):
                if matched.is_file():
                    rel = matched.relative_to(root).as_posix()
                    hashes[rel] = _compute_file_sha256(matched)
        else:
            hashes[clean] = _compute_file_sha256(root / clean)
    return {"base_head": base_head, "base_file_hashes": hashes}


def _capture_protected_snapshot(root: Path) -> dict[str, Any]:
    try:
        status_files = set(_git_status_porcelain_files(root))
    except Exception:
        status_files = set()
    hashes = {rel: _compute_file_sha256(root / rel) for rel in _PROTECTED_REPO_RELS}
    return {"status_files": status_files, "protected_hashes": hashes}


def _scan_worktree_untrusted_reparse(wt_path: Path) -> list[str]:
    """在暂存前不跟随重解析点扫描 Worktree，拒绝未经许可的 symlink/junction。"""
    unsafe: list[str] = []
    allowed_junctions = {_normalize_path_pattern(r) for r in _WORKTREE_JUNCTION_RELS}
    for dirpath, dirnames, filenames in os.walk(wt_path, followlinks=False):
        cur = Path(dirpath)
        kept_dirs: list[str] = []
        for d in dirnames:
            if d == ".git":
                continue
            full_d = cur / d
            rel_d = full_d.relative_to(wt_path).as_posix()
            if rel_d in allowed_junctions:
                continue
            if full_d.is_symlink() or _is_reparse_or_junction(full_d):
                unsafe.append(rel_d)
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for f in filenames:
            full_f = cur / f
            rel_f = full_f.relative_to(wt_path).as_posix()
            if full_f.is_symlink() or _is_reparse_or_junction(full_f):
                unsafe.append(rel_f)
    return unsafe


def _assert_safe_repo_relative_path(root: Path, rel_path: str) -> str | None:
    """校验源端或目标端相对路径与每一级父目录均非 symlink/junction 且不越界。"""
    clean = str(rel_path or "").replace("\\", "/").strip()
    if not clean or clean.startswith("/") or ":" in clean or clean == _WORKTREE_PROMPT_FILENAME:
        return f"非法路径: {rel_path}"
    parts = [p for p in clean.split("/") if p]
    if any(p in {".", ".."} for p in parts):
        return f"禁止路径穿越: {rel_path}"
    try:
        resolved_root = root.resolve()
    except OSError as exc:
        return f"无法解析根目录: {exc}"
    cur = root
    for part in parts:
        cur = cur / part
        if cur.exists() and (cur.is_symlink() or _is_reparse_or_junction(cur)):
            return f"检测到重解析点/符号链接: {cur.relative_to(root).as_posix()}"
    try:
        resolved_target = (root / clean).resolve()
        if not resolved_target.is_relative_to(resolved_root):
            return f"路径越界: {rel_path}"
    except OSError as exc:
        return f"无法解析目标路径: {exc}"
    return None


def _parse_and_verify_patch_bytes(patch_bytes: bytes, allowed_files: set[str]) -> str | None:
    """二次校验内存 patch header：拒绝 120000、rename 与越界路径。"""
    text = patch_bytes.decode("utf-8", errors="replace")
    for line in text.splitlines():
        if line.startswith(("new file mode 120000", "old mode 120000", "new mode 120000")):
            return "patch 包含禁止的 symlink mode 120000"
        if line.startswith(("rename from ", "rename to ")):
            return "patch 包含禁止的 rename 指令"
        if line.startswith("diff --git "):
            m = re.match(r"^diff --git a/(.+?) b/(.+)$", line)
            if not m:
                return f"无法解析 diff header: {line}"
            p1, p2 = m.group(1), m.group(2)
            for p in (p1, p2):
                if p not in allowed_files or p.startswith("/") or ".." in p.split("/"):
                    return f"patch header 路径未授权或非法: {p}"
    return None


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
    baseline = _capture_worktree_baseline(root, owned)
    return {
        "ok": True,
        "run_id": run_id,
        "worktree_path": str(wt_path),
        "branch": branch,
        "base_head": baseline["base_head"],
        "base_file_hashes": baseline["base_file_hashes"],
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


def merge_worktree(
    run_id: str,
    repo_root: Path | None = None,
    *,
    require_grant: bool = True,
) -> dict[str, Any]:
    """将 Worktree 改动以加锁防 TOCTOU 的 patch 方式合并回主仓，并清理隔离区。"""
    root = _resolve_repo_root(repo_root)
    with _merge_file_lock():
        with _active_runs_file_lock():
            run = _find_active_run_unlocked(run_id)
        if not run or run.get("workspace_mode") != "worktree":
            return {"ok": False, "error": f"未找到 Worktree 任务 {run_id}", "error_code": "RUN_NOT_FOUND"}
        run_status = str(run.get("status") or "").strip().lower()
        wt_status = str(run.get("worktree_status") or "").strip().lower()
        if wt_status != "merge_cleanup_pending" and not (
            run_status in {"done", "completed", "merged", ""}
            and wt_status in {"ready_to_merge", "clean", ""}
        ):
            return {
                "ok": False,
                "error": f"任务状态不可合并（status={run_status}, worktree_status={wt_status}）",
                "error_code": "INVALID_RUN_STATUS",
            }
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

        base_head = str(run.get("base_head") or "").strip()
        if not base_head:
            return {
                "ok": False,
                "error_code": "BASE_DRIFT_BLOCKED",
                "error": "任务缺少基线 base_head，拒绝合并",
            }
        cur_head_res = _git_run(["git", "rev-parse", "HEAD"], cwd=root, timeout=15)
        cur_head = cur_head_res.stdout.decode("utf-8", errors="replace").strip() if cur_head_res.returncode == 0 else ""
        if cur_head != base_head:
            return {
                "ok": False,
                "error_code": "BASE_DRIFT_BLOCKED",
                "error": f"主仓 HEAD 已漂移（基线 {base_head[:8]} != 当前 {cur_head[:8]}），拒绝合并并保留现场",
            }
        base_hashes = run.get("base_file_hashes") or {}
        for rel_f, expected_hash in base_hashes.items():
            actual_hash = _compute_file_sha256(root / rel_f)
            if actual_hash != expected_hash:
                return {
                    "ok": False,
                    "error_code": "BASE_DRIFT_BLOCKED",
                    "error": f"主仓基线文件 {rel_f} 已在派单后被修改，拒绝合并并保留现场",
                }

        prompt_tmp = wt_path / _WORKTREE_PROMPT_FILENAME
        if prompt_tmp.exists() and not prompt_tmp.is_symlink():
            with contextlib.suppress(OSError):
                prompt_tmp.unlink()

        bad_reparse = _scan_worktree_untrusted_reparse(wt_path)
        if bad_reparse:
            return {
                "ok": False,
                "error_code": "UNSAFE_WORKTREE_PATH",
                "unsafe_paths": bad_reparse,
                "error": f"Worktree 包含未经许可的重解析点/符号链接: {', '.join(bad_reparse)}",
            }

        try:
            excluded = [
                f":(exclude){rel}" for rel in _WORKTREE_JUNCTION_RELS
                if _is_reparse_or_junction(wt_path / rel)
            ]
            excluded.append(f":(exclude){_WORKTREE_PROMPT_FILENAME}")
            _git_run(["git", "-C", str(wt_path), "add", "-A", "--", ".", *excluded], check=True)
            ls_res = _git_run(["git", "-C", str(wt_path), "ls-files", "-s", "-z"], check=True, timeout=30)
            allowed_j = {_normalize_path_pattern(r) for r in _WORKTREE_JUNCTION_RELS}
            for item in ls_res.stdout.decode("utf-8", errors="replace").split("\0"):
                if not item:
                    continue
                meta, _, path_part = item.partition("\t")
                if meta.startswith("120000 ") and _normalize_path_pattern(path_part) not in allowed_j:
                    return {
                        "ok": False,
                        "error_code": "UNSAFE_WORKTREE_PATH",
                        "unsafe_paths": [path_part],
                        "error": f"检测到禁止的 symlink index mode (120000): {path_part}",
                    }
            cached = _git_run(
                ["git", "-C", str(wt_path), "diff", "--cached", "--no-renames", "--name-only", "-z", base_head],
                check=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "error": f"读取 Worktree 改动失败: {exc}"}

        merged_files = [
            path for path in cached.stdout.decode("utf-8", errors="replace").split("\0")
            if path and path != _WORKTREE_PROMPT_FILENAME
        ]
        if not merged_files:
            result = _finish_worktree(run_id, wt_path, branch, root, "merged", changed_files=[], diff_stat="")
            return dict(result, merged_files=[], message="无改动") if result["ok"] else result

        for p in merged_files:
            err_src = _assert_safe_repo_relative_path(wt_path, p)
            if err_src:
                return {"ok": False, "error_code": "UNSAFE_WORKTREE_PATH", "error": err_src}
            err_dst = _assert_safe_repo_relative_path(root, p)
            if err_dst:
                return {"ok": False, "error_code": "UNSAFE_WORKTREE_PATH", "error": err_dst}

        owned_files = list(run.get("owned_files") or [])
        if not owned_files:
            _update_active_run_fields(run_id, worktree_status="out_of_scope_blocked", changed_files=merged_files)
            return {
                "ok": False,
                "error_code": "OUT_OF_SCOPE_BLOCKED",
                "out_of_scope_files": merged_files,
                "error": "Worktree 缺少 owned_files 白名单，拒绝空范围合并",
            }
        out_of_scope = [p for p in merged_files if not _files_overlap([p], owned_files)]
        if out_of_scope:
            _update_active_run_fields(run_id, worktree_status="out_of_scope_blocked", changed_files=merged_files)
            return {
                "ok": False,
                "error_code": "OUT_OF_SCOPE_BLOCKED",
                "out_of_scope_files": out_of_scope,
                "error": f"Worktree 改动越界（超出 owned_files）: {', '.join(out_of_scope)}",
            }

        # 1A 精简合回门禁：永久禁区无条件拒绝，治理路径强制治理开关核验，纯业务文件免票合回。
        try:
            import grant_engine

            norm_merged: list[str] = []
            governance_files: list[str] = []
            for mf in merged_files:
                try:
                    norm_p = grant_engine.normalize_and_validate_repo_path(root, mf)
                except grant_engine.GrantError as exc:
                    return {"ok": False, "error_code": "UNSAFE_WORKTREE_PATH", "error": exc.message}
                low_p = norm_p.lower()
                if grant_engine._is_permanent_forbidden(low_p):
                    return {
                        "ok": False,
                        "error_code": "GRANT_CHECK_FAILED",
                        "grant_code": "PERMANENTLY_FORBIDDEN_PATH",
                        "error": f"永久禁止合并路径: {norm_p}",
                    }
                if grant_engine._is_protected_governance(low_p):
                    governance_files.append(norm_p)
                norm_merged.append(norm_p)

            if governance_files:
                import hook_policy

                if not hook_policy.is_governance_write_enabled(root):
                    return {
                        "ok": False,
                        "error_code": "GRANT_CHECK_FAILED",
                        "grant_code": "GOVERNANCE_LOCKED",
                        "error": "受保护治理路径已冻结（如需合回请在 .agent-hub/local.override.json 中将 governance_write_enabled 设为 true）",
                    }
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "GRANT_CHECK_FAILED",
                "error": f"合回前授权核验异常: {exc}",
            }

        try:
            patch = _git_run(
                ["git", "-C", str(wt_path), "diff", "--cached", "--no-renames", "--binary", base_head],
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "error": f"生成 patch 失败: {exc}"}

        patch_err = _parse_and_verify_patch_bytes(patch.stdout, set(merged_files))
        if patch_err:
            return {"ok": False, "error_code": "UNSAFE_WORKTREE_PATH", "error": patch_err}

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


def _codex_shell_blocked(output_text: str) -> bool:
    """识别 Windows 上 Codex 终端卡死却仍以 exit=0 收口的「任务受阻」假成功。"""
    if not output_text:
        return False
    tail = output_text[-2000:]
    if "任务受阻" not in tail:
        return False
    return any(marker in tail for marker in ("未返回", "未修改任何文件", "PowerShell", "cmd.exe"))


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


def _detect_cli_default_model(agent_id: str) -> str:
    """读取外部 CLI 的默认模型配置（当前支持 Codex config.toml 顶层 model）。"""
    if str(agent_id or "").strip().lower() != "codex":
        return ""
    codex_home = str(os.environ.get("CODEX_HOME") or "").strip()
    cfg_path = (Path(codex_home) if codex_home else (Path.home() / ".codex")) / "config.toml"
    try:
        text = cfg_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("["):
            break
        match = re.match(r'^model\s*=\s*["\']([^"\']+)["\']', stripped)
        if match:
            return match.group(1).strip()
    return ""


def _extract_live_cli_model(agent_id: str, chunks: list[str]) -> str:
    """从运行中的 CLI 输出前段增量提取实际模型名（限制扫描前 16KB）。"""
    if not chunks:
        return ""
    sample_parts: list[str] = []
    total_len = 0
    for chunk in chunks:
        if not chunk:
            continue
        remain = 16384 - total_len
        if remain <= 0:
            break
        part = chunk[:remain]
        sample_parts.append(part)
        total_len += len(part)
    sample = "".join(sample_parts)
    if not sample:
        return ""
    if str(agent_id or "").strip().lower() == "codex":
        match = re.search(r"^model:\s*(\S+)", sample, re.MULTILINE | re.IGNORECASE)
        return match.group(1).strip() if match else ""
    for line in sample.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("model"), str) and obj["model"].strip():
            return obj["model"].strip()
    return ""


def _extract_cli_token_usage(
    agent_id: str, output_text: str, prompt_text: str = ""
) -> tuple[int | None, dict | None]:
    """提取单次 CLI 的 Token 消耗：Codex 精确值 > 输出 usage JSON > 中英混排估算。"""
    output_text = output_text or ""
    prompt_text = prompt_text or ""
    model_fields = {}
    if agent_id == "codex":
        model_match = re.search(r"^model:\s*(\S+)", output_text, re.MULTILINE | re.IGNORECASE)
        if model_match:
            model_fields["model"] = model_match.group(1)
        matches = list(_CODEX_TOKENS_USED_RE.finditer(output_text.replace("\r\n", "\n")))
        if matches:
            try:
                total = int(matches[-1].group(1).replace(",", ""))
            except ValueError:
                total = None
            if total is not None:
                return total, {
                    "total": total, "estimated": False, "source": "codex_stdout", **model_fields,
                }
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
            **model_fields,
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


def _get_agent_model_policy(
    agent_id: str, agent_spec: dict[str, Any], override: dict[str, Any]
) -> dict[str, Any]:
    """合并 registry 默认策略与 local.override.json 单机覆盖策略。"""
    base = agent_spec.get("model_policy")
    merged = dict(base) if isinstance(base, dict) else {}
    ov_map = override.get("agent_model_policies")
    if isinstance(ov_map, dict) and isinstance(ov_map.get(agent_id), dict):
        merged.update(ov_map[agent_id])
    return merged


def _parse_cursor_models_output(raw_text: str) -> list[str]:
    """解析 `cursor-agent --list-models` 输出，提取去重后的模型 ID 列表。"""
    models: list[str] = []
    seen: set[str] = set()
    for raw_line in (raw_text or "").splitlines():
        line = _ANSI_ESCAPE_RE.sub("", raw_line).strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith(("available models", "tip:", "usage:", "loading", "fetching")):
            continue
        model_id = line.split()[0].strip()
        if not model_id or not re.match(r"^[a-z0-9][a-z0-9._-]*$", model_id, re.IGNORECASE):
            continue
        if model_id not in seen:
            seen.add(model_id)
            models.append(model_id)
    return models


def _list_cursor_models(
    binary_path: str, *, force_refresh: bool = False, ttl_seconds: int = 86400
) -> list[str]:
    """获取本机 Cursor 可用模型清单（支持本地 TTL 缓存与强制刷新）。"""
    now = time.time()
    if not force_refresh and CURSOR_MODELS_CACHE_PATH.is_file():
        try:
            cached = json.loads(CURSOR_MODELS_CACHE_PATH.read_text(encoding="utf-8"))
            fetched_at = float(cached.get("fetched_at") or 0)
            models = cached.get("models")
            if isinstance(models, list) and models and (now - fetched_at) < max(0, ttl_seconds):
                return [str(m).strip() for m in models if str(m).strip()]
        except Exception:
            pass

    cmd = _resolve_windows_ps1_command([binary_path, "--list-models"])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    models = _parse_cursor_models_output(proc.stdout or "")
    if models:
        try:
            RUNS_DIR.mkdir(parents=True, exist_ok=True)
            _save_json_atomic(
                CURSOR_MODELS_CACHE_PATH,
                {"fetched_at": now, "models": models},
            )
        except Exception:
            pass
    return models


def _pick_latest_model_by_policy(models: list[str], policy: dict[str, Any]) -> str | None:
    """按语义版本号降序挑选匹配 family/tier/fast 的最新模型 ID。"""
    family = str(policy.get("family") or "grok").strip().lower()
    tier = str(policy.get("tier") or "medium").strip().lower()
    want_fast = bool(policy.get("fast", False))
    pattern = re.compile(
        rf"^(cursor-)?{re.escape(family)}-(\d+(?:\.\d+)*)-([a-z]+)(-fast)?$",
        re.IGNORECASE,
    )
    candidates: list[tuple[tuple[int, ...], int, str]] = []
    for raw_id in models:
        mid = str(raw_id or "").strip()
        if not mid or mid.lower() == "auto":
            continue
        m = pattern.match(mid)
        if not m:
            continue
        has_cursor_prefix = 1 if m.group(1) else 0
        ver_tuple = tuple(int(p) for p in m.group(2).split("."))
        m_tier = m.group(3).lower()
        m_fast = bool(m.group(4))
        if m_tier != tier or m_fast != want_fast:
            continue
        # 优先高版本，其次无 cursor- 前缀，再次字典序
        candidates.append((ver_tuple, 1 - has_cursor_prefix, mid))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return candidates[0][2]


def _validate_model_id(raw_model: Any, *, forbid_auto: bool = True) -> tuple[str | None, str | None]:
    """校验模型 ID：独立拒绝 auto，且严格匹配安全字符白名单（拒绝 - 开头、=、空白等）。"""
    if not isinstance(raw_model, str):
        return None, "模型 ID 不能为空"
    clean = raw_model.strip()
    if not clean:
        return None, "模型 ID 不能为空"
    if forbid_auto and clean.lower() == "auto":
        return None, "禁止使用 auto 模型，请指定明确模型 ID"
    if not _VALID_MODEL_ID_RE.match(clean):
        return None, f"非法模型 ID: {clean}"
    return clean, None


def _resolve_agent_model(
    agent_id: str,
    agent_spec: dict[str, Any],
    binary_path: str,
    override: dict[str, Any],
    *,
    explicit_model: str | None = None,
    force_refresh: bool = False,
) -> tuple[str | None, str | None]:
    """解析最终执行模型；当 forbid_auto=True 时严禁回退或使用 auto。"""
    policy = _get_agent_model_policy(agent_id, agent_spec, override)
    if agent_id != "cursor" and not policy and not explicit_model:
        return None, None
    forbid_auto = bool(policy.get("forbid_auto", False))
    raw_ttl = policy.get("cache_ttl_seconds")
    ttl_seconds = 86400 if raw_ttl is None else int(raw_ttl)

    if explicit_model is not None:
        clean_explicit, err = _validate_model_id(explicit_model, forbid_auto=forbid_auto)
        if err or not clean_explicit:
            return None, err or "禁止使用 auto 模型，请指定明确模型 ID"
        if policy and agent_id == "cursor":
            models = _list_cursor_models(
                binary_path, force_refresh=force_refresh, ttl_seconds=ttl_seconds
            )
            if models and clean_explicit not in models:
                models = _list_cursor_models(
                    binary_path, force_refresh=True, ttl_seconds=ttl_seconds
                )
                if models and clean_explicit not in models:
                    return None, f"显式指定模型不可用: {clean_explicit}"
        return clean_explicit, None

    if not policy:
        return None, None

    models = _list_cursor_models(
        binary_path, force_refresh=force_refresh, ttl_seconds=ttl_seconds
    )
    picked = _pick_latest_model_by_policy(models, policy)
    if picked:
        valid_picked, pick_err = _validate_model_id(picked, forbid_auto=forbid_auto)
        if valid_picked and not pick_err:
            return valid_picked, None

    fallback_raw = policy.get("fallback_model")
    fallback, fb_err = _validate_model_id(fallback_raw, forbid_auto=forbid_auto)
    if fb_err or not fallback:
        return None, "模型策略未解析到可用模型且禁止回退 auto，已阻断派单"
    if models and fallback not in models:
        refreshed = _list_cursor_models(
            binary_path, force_refresh=True, ttl_seconds=ttl_seconds
        )
        picked_after_refresh = _pick_latest_model_by_policy(refreshed, policy)
        if picked_after_refresh:
            valid_refreshed, ref_err = _validate_model_id(picked_after_refresh, forbid_auto=forbid_auto)
            if valid_refreshed and not ref_err:
                return valid_refreshed, None
        if refreshed and fallback not in refreshed:
            family = str(policy.get("family") or "grok")
            return None, f"未发现可用 {family} 模型且兜底模型 {fallback} 不可用，已阻断派单（禁止回退 auto）"
    return fallback, None


def _assert_valid_model_args(cmd: list[str]) -> None:
    """终参防绕过校验：确保命令中恰好存在一个有效 --model 且值合法非 auto（含 --model= 形式）。"""
    found_models: list[str] = []
    idx = 0
    while idx < len(cmd):
        token = cmd[idx]
        if token == "--model":
            if idx + 1 >= len(cmd):
                raise ValueError("最终命令 --model 缺少参数值")
            val = cmd[idx + 1].strip()
            if val.startswith("-"):
                raise ValueError(f"最终命令 --model 参数值非法: {val}")
            found_models.append(val)
            idx += 2
            continue
        if token.startswith("--model="):
            found_models.append(token.split("=", 1)[1].strip())
        idx += 1
    if not found_models:
        raise ValueError("最终命令缺少必需的 --model 参数")
    if len(found_models) > 1:
        raise ValueError("最终命令禁止重复声明 --model 参数")
    _, err = _validate_model_id(found_models[0], forbid_auto=True)
    if err:
        raise ValueError(err)


def _looks_like_model_unavailable_error(
    output_text: str,
    *,
    changed_files: set[str] | list[str] | None = None,
) -> bool:
    """白名单式重试判定：仅在零文件变更、无任何业务/未知事件、无异常截断且命中明确模型不可用错误时允许重试。"""
    if changed_files:
        return False
    text = (output_text or "").strip()
    if not text:
        return False

    allowed_pre_exec_types = {"system", "init", "error"}
    matched_hint = False
    has_json_line = False
    has_plain_line = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(("{", "[")):
            has_json_line = True
            try:
                obj = json.loads(line)
            except Exception:
                return False
            if not isinstance(obj, dict):
                return False
            ev_type = str(obj.get("type") or "").strip().lower()
            if ev_type not in allowed_pre_exec_types:
                return False
            err_parts = [
                str(obj.get(k) or "")
                for k in ("error", "message", "detail", "text")
                if obj.get(k) is not None
            ]
            joined = " ".join(err_parts).lower()
            if any(hint in joined for hint in _MODEL_UNAVAILABLE_HINTS):
                matched_hint = True
        else:
            has_plain_line = True
            if len(text) > 2000:
                return False
            if any(hint in line.lower() for hint in _MODEL_UNAVAILABLE_HINTS):
                matched_hint = True

    if has_json_line and has_plain_line:
        return False
    return matched_hint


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
    worktree: bool | None = None,
    worktree_on_conflict: bool = False,
    allow_dirty_base: bool = False,
    allow_in_place: bool = False,
    allow_non_sandboxed: bool = False,
    eta_seconds: int | None = None,
    model: str | None = None,
    batch_id: str | None = None,
    plan_item_id: str | None = None,
    attempt_id: str | None = None,
    _retry_from: str | None = None,
    _model_retry_done: bool = False,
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

    cmd_template = list(agent_spec["dispatch_cmd"])
    binary_path = agent_info["binary"]
    is_write_role = str(role or "").strip().lower() != "reviewer"
    sandbox_capable = bool(agent_spec.get("sandbox_capable", True))
    non_sandboxed_flag = str(agent_spec.get("non_sandboxed_exec_flag") or "").strip()
    non_sandboxed_warning = ""

    if not is_write_role and target_agent == "codex":
        cmd_template = [
            "read-only" if tok in {"workspace-write", "danger-full-access"} else tok
            for tok in cmd_template
        ]

    if not is_write_role and not dry_run and not sandbox_capable and worktree is not True and not allow_non_sandboxed:
        return 2, {
            "ok": False,
            "mode": "dispatch_cli",
            "role": role,
            "task_id": task_id,
            "plan_id": plan_id,
            "assigned_to": target_agent,
            "error_code": "NON_SANDBOXED_CLI_BLOCKED",
            "error": f"审查角色派给无只读沙箱工具 [{target_agent}] 时必须启用 worktree 隔离",
        }

    if is_write_role and not dry_run:
        if worktree is False and not allow_in_place:
            return 2, {
                "ok": False,
                "mode": "dispatch_cli",
                "role": role,
                "task_id": task_id,
                "plan_id": plan_id,
                "assigned_to": target_agent,
                "error_code": "WORKTREE_REQUIRED",
                "error": "外部 CLI 写任务必须启用 Git Worktree 隔离（或显式传 allow_in_place=True）",
            }
        if not sandbox_capable and not allow_non_sandboxed:
            return 2, {
                "ok": False,
                "mode": "dispatch_cli",
                "role": role,
                "task_id": task_id,
                "plan_id": plan_id,
                "assigned_to": target_agent,
                "error_code": "NON_SANDBOXED_CLI_BLOCKED",
                "error": f"外部工具 [{target_agent}] 不支持系统级沙箱，默认禁止写派单（需显式传 --allow-non-sandboxed）",
            }

    effective_worktree = (
        (not allow_in_place) if (worktree is None and is_write_role) else bool(worktree)
    )
    if is_write_role and not sandbox_capable and allow_non_sandboxed:
        non_sandboxed_warning = f"[{target_agent}] 无系统级沙箱，已在隔离策略下受控放行"

    override = load_local_override()
    model_policy = _get_agent_model_policy(target_agent, agent_spec, override)
    resolved_model, model_error = _resolve_agent_model(
        target_agent,
        agent_spec,
        binary_path,
        override,
        explicit_model=model,
        force_refresh=_model_retry_done,
    )
    if model_error:
        return 2, {
            "ok": False,
            "mode": "dispatch_cli",
            "role": role,
            "task_id": task_id,
            "plan_id": plan_id,
            "assigned_to": target_agent,
            "error_code": "MODEL_RESOLUTION_FAILED",
            "error": model_error,
        }

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    uniq = uuid.uuid4().hex[:6]
    slug = f"_{_safe_slug(task_id)}" if task_id else ""
    log_path = RUNS_DIR / f"{ts}{slug}_{role}_{target_agent}_{uniq}.log"
    prompt_path = RUNS_DIR / f"{ts}{slug}_{role}_{target_agent}_{uniq}.prompt.md"

    def prepare_command(
        final_prompt: str,
        *,
        prompt_file_path: Path | None = None,
        inject_non_sandboxed: bool = False,
    ) -> tuple[bool, list[str]]:
        use_stdin_prompt = bool(agent_spec.get("stdin_prompt", False))
        eff_prompt_path = prompt_file_path or prompt_path
        prompt_arg = final_prompt
        if not use_stdin_prompt and ("\n" in final_prompt or len(final_prompt) > 1000):
            # Windows .cmd wrapper 会把带换行符的多行参数在首行截断，改为落盘任务文件并传单行绝对路径指令
            prompt_arg = (
                f"请完整读取并直接执行任务文件 {eff_prompt_path} 中的全部要求，"
                f"严格遵守文件内的目录边界锁与验收标准，无需反问确认，完成后直接汇报修改文件与实测结果。"
            )

        cmd: list[str] = []
        model_inserted = False
        for part in cmd_template:
            if part == "{bin}":
                cmd.append(binary_path)
            elif part == "{model_args}":
                if resolved_model:
                    cmd.extend(["--model", resolved_model])
                    model_inserted = True
            elif part == "{prompt}":
                if inject_non_sandboxed and non_sandboxed_flag and non_sandboxed_flag not in cmd:
                    cmd.append(non_sandboxed_flag)
                if resolved_model and not model_inserted and "--model" not in cmd:
                    cmd.extend(["--model", resolved_model])
                    model_inserted = True
                cmd.append(prompt_arg)
            else:
                if part == "--model":
                    model_inserted = True
                cmd.append(part)
        if resolved_model and not model_inserted and "--model" not in cmd:
            cmd.extend(["--model", resolved_model])
        if cmd and cmd[0] == target_agent and binary_path:
            cmd[0] = binary_path
        cmd = _resolve_windows_ps1_command(cmd)
        if model_policy.get("forbid_auto"):
            _assert_valid_model_args(cmd)
        return use_stdin_prompt, cmd

    eff_timeout = timeout or int(routing.get("default_timeout_seconds", 600))

    if dry_run:
        try:
            use_stdin_prompt, cmd = prepare_command(final_prompt)
        except ValueError as exc:
            return 2, {
                "ok": False,
                "mode": "dry_run",
                "role": role,
                "task_id": task_id,
                "plan_id": plan_id,
                "assigned_to": target_agent,
                "error_code": "MODEL_RESOLUTION_FAILED",
                "error": str(exc),
            }
        return 0, {
            "ok": True,
            "mode": "dry_run",
            "role": role,
            "task_id": task_id,
            "plan_id": plan_id,
            "assigned_to": target_agent,
            **({"model": resolved_model} if resolved_model else {}),
            "command_preview": [c if len(c) < 160 else c[:160] + "...<truncated>" for c in cmd],
            "stdin_prompt": use_stdin_prompt,
            "timeout_seconds": eff_timeout,
            "scoped_prompt": final_prompt,
        }

    task_id = task_id or uniq
    title = (title or "").strip()
    title_is_explicit = bool(title)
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
    detected_model = resolved_model or _detect_cli_default_model(target_agent)
    eff_batch_id = str(batch_id or "").strip() or (str(plan_id).strip() if plan_id else f"single:{task_id}")
    eff_plan_item_id = str(plan_item_id or "").strip() or str(task_id)
    eff_attempt_id = str(attempt_id or "").strip() or ("A02" if _model_retry_done else "A01")
    active_entry: dict[str, Any] = {
        "run_id": run_id,
        "plan_id": plan_id,
        "batch_id": eff_batch_id,
        "plan_item_id": eff_plan_item_id,
        "attempt_id": eff_attempt_id,
        "task_id": task_id,
        "title": title or role,
        "role": role,
        "capability": role,
        "agent": target_agent,
        **({"model": detected_model} if detected_model else {}),
        "wave": wave,
        "status": "running",
        "log_file": log_path.name,
        "owned_files": list(inferred_files),
        "depends_on": list(depends_on or []),
        "started_at": started_str,
        "started_ts": started,
        "pid": None,
    }
    if title_is_explicit:
        active_entry["title_is_explicit"] = True
    active_entry["eta_seconds"] = _estimate_agent_eta_seconds(target_agent, eta_seconds)
    use_worktree = effective_worktree
    if use_worktree:
        active_entry["workspace_mode"] = "worktree"
    lease = acquire_file_lock(
        run_id, role, target_agent, [] if use_worktree else lock_scope, wait_timeout,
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
    codex_shell_blocked = False
    proc = None
    out_of_scope_files: list[str] = []
    returncode = -1
    duration = 0.0
    spawn_error: str | None = None
    tokens_used: int | None = None
    token_breakdown: dict | None = None
    final_model: str = detected_model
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
        prompt_path = wt_path / _WORKTREE_PROMPT_FILENAME
        use_stdin_prompt, cmd = prepare_command(
            final_prompt,
            prompt_file_path=prompt_path,
            inject_non_sandboxed=bool(non_sandboxed_warning),
        )
        popen_kwargs_cwd = str(wt_path)
        _ = popen_kwargs_cwd
        effective_conv_id = os.environ.get("AGY_CONVERSATION_ID", "").strip() or None
        _upsert_active_run(
            {
                "run_id": run_id,
                "workspace_mode": "worktree",
                "worktree_path": str(wt_path),
                "branch": wt_branch,
                "base_head": wt_res.get("base_head"),
                "base_file_hashes": wt_res.get("base_file_hashes"),
                "worktree_status": "running",
                "status": "running",
                **({"conversation_id": effective_conv_id} if effective_conv_id else {}),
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

    actual_changed: set[str] = set()
    main_repo_tampered = False
    before_main_snap = _capture_protected_snapshot(REPO_ROOT) if wt_path is not None else None
    try:
        before_diff = _dispatch_diff_files(wt_path)
        try:
            append_ledger_event(
                {
                    "batch_id": eff_batch_id,
                    "plan_item_id": eff_plan_item_id,
                    "attempt_id": eff_attempt_id,
                    "phase": "start",
                    "run_id": run_id,
                    "executor": target_agent,
                    "role": role,
                    "title": title or role,
                    "model": detected_model or "",
                    "status": "running",
                    "started_ts": started,
                    "owned_files": list(inferred_files),
                    "retry_from": _retry_from or "",
                }
            )
        except Exception as exc:
            _append_live_log(f"[ledger_error] dispatch start 记账失败: {exc}\n")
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
            live_model_confirmed = False
            while proc.poll() is None:
                now = time.monotonic()
                if now >= next_heartbeat or has_output.is_set():
                    has_output.clear()
                    if not live_model_confirmed and output_chunks:
                        live_model = _extract_live_cli_model(target_agent, list(output_chunks))
                        if live_model:
                            detected_model = live_model
                            live_model_confirmed = True
                    with contextlib.suppress(OSError):
                        _upsert_active_run({
                            "run_id": run_id,
                            "heartbeat_ts": time.time(),
                            "last_output_ts": last_output_ts,
                            **({"model": detected_model} if detected_model else {}),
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
            full_output_so_far = "".join(output_chunks)
            tokens_used, token_breakdown = _extract_cli_token_usage(
                target_agent, full_output_so_far, final_prompt
            )
            final_model = str(
                (token_breakdown or {}).get("model") or detected_model or ""
            ).strip()
            if (
                target_agent == "codex"
                and returncode == 0
                and not timed_out
                and not stalled
                and _codex_shell_blocked(full_output_so_far)
                and not {
                    p for p in (_dispatch_diff_files(wt_path) - before_diff)
                    if _normalize_path_pattern(p) != _WORKTREE_PROMPT_FILENAME
                }
            ):
                returncode = 1
                codex_shell_blocked = True
            if before_main_snap is not None:
                after_main_snap = _capture_protected_snapshot(REPO_ROOT)
                new_main_dirty = after_main_snap["status_files"] - before_main_snap["status_files"]
                hash_changed = any(
                    after_main_snap["protected_hashes"].get(k) != v
                    for k, v in before_main_snap["protected_hashes"].items()
                )
                if new_main_dirty or hash_changed:
                    main_repo_tampered = True
                    returncode = 1
                    _append_live_log(
                        f"[{role}->{target_agent}] 警告：检测到主仓在隔离派单期间被意外修改: {sorted(new_main_dirty)}\n"
                    )
            done_label = "执行完成(自动收口)" if codex_wrapped_up else "执行完成"
            stalled_label = "网络断连卡死" if codex_network_stalled else "无输出卡死"
            if stalled:
                status_label = stalled_label
            elif timed_out:
                status_label = "执行超时"
            elif codex_shell_blocked:
                status_label = "终端受阻退出"
            elif returncode == 0:
                status_label = done_label
            else:
                status_label = f"执行异常(exit={returncode})"
            footer = (
                f"\n-------------------- [{ended_str}] "
                f"{status_label} "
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
            actual_changed = {
                p for p in (_dispatch_diff_files(wt_path) - before_diff)
                if _normalize_path_pattern(p) != _WORKTREE_PROMPT_FILENAME
            }
            out_of_scope_files = _dispatch_out_of_scope_files(
                actual_changed, run_id, role_scope,
                lock_scope, blocked_files, isolated=use_worktree,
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
                **({"model": final_model} if final_model else {}),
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
                **({"model": final_model} if final_model else {}),
                "out_of_scope_files": out_of_scope_files,
                "last_output_ts": last_output_ts,
                **wt_update,
                **({"error": spawn_error} if spawn_error else {}),
            },
            plan_id=plan_id,
        )
        try:
            append_ledger_event(
                {
                    "batch_id": eff_batch_id,
                    "plan_item_id": eff_plan_item_id,
                    "attempt_id": eff_attempt_id,
                    "phase": "finish",
                    "run_id": run_id,
                    "executor": target_agent,
                    "role": role,
                    "title": title or role,
                    "model": final_model or "",
                    "status": final_status,
                    "started_ts": started,
                    "ended_ts": time.time(),
                    "duration_seconds": duration,
                    "tokens_used": tokens_used,
                    "token_source": (
                        str((token_breakdown or {}).get("source") or "cli_output")
                        if tokens_used is not None
                        else "none"
                    ),
                    "token_reason": (
                        ""
                        if tokens_used is not None
                        else (spawn_error or "cli_output_unavailable")
                    ),
                    "owned_files": list(inferred_files),
                    "changed_files": sorted(actual_changed),
                    "out_of_scope_files": list(out_of_scope_files),
                    "error": spawn_error or "",
                    "retry_from": _retry_from or "",
                }
            )
        except Exception as exc:
            _append_live_log(f"[ledger_error] dispatch finish 记账失败: {exc}\n")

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
    if (
        returncode != 0
        and not _model_retry_done
        and not model
        and target_agent == "cursor"
        and _looks_like_model_unavailable_error(full_output, changed_files=actual_changed)
    ):
        refreshed_model, refresh_err = _resolve_agent_model(
            target_agent,
            agent_spec,
            binary_path,
            override,
            explicit_model=None,
            force_refresh=True,
        )
        if not refresh_err and refreshed_model and refreshed_model != resolved_model:
            _append_live_log(
                f"[{role}->{target_agent}] 模型 {resolved_model} 不可用，已刷新切换至 {refreshed_model} 重试\n"
            )
            retry_code, retry_res = execute_dispatch(
                role=role,
                prompt=prompt,
                host=host,
                forced_agent=forced_agent,
                timeout=timeout,
                dry_run=dry_run,
                title=title,
                task_id=f"{task_id}_retry",
                plan_id=plan_id,
                wave=wave,
                depends_on=depends_on,
                owned_files=owned_files,
                wait_timeout=wait_timeout,
                on_conflict=on_conflict,
                idle_timeout=idle_timeout,
                worktree=worktree,
                worktree_on_conflict=worktree_on_conflict,
                allow_in_place=allow_in_place,
                allow_non_sandboxed=allow_non_sandboxed,
                allow_dirty_base=allow_dirty_base,
                eta_seconds=eta_seconds,
                model=refreshed_model,
                batch_id=eff_batch_id,
                plan_item_id=eff_plan_item_id,
                attempt_id="A02",
                _retry_from=eff_attempt_id,
                _model_retry_done=True,
            )
            if isinstance(retry_res, dict):
                retry_res["model_refreshed_from"] = resolved_model
            return retry_code, retry_res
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
    result_payload = {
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
        **({"model": final_model} if final_model else {}),
        "log_file": str(log_path),
        "output_tail": tail,
        "out_of_scope_files": out_of_scope_files,
    }
    if codex_shell_blocked:
        result_payload["codex_shell_blocked"] = True
    return (0 if returncode == 0 else returncode), result_payload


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
        try:
            append_ledger_event(
                {
                    "batch_id": plan_id,
                    "plan_item_id": t["id"],
                    "attempt_id": "A01",
                    "phase": "finish",
                    "run_id": host_run_id,
                    "executor": active_host,
                    "role": cap,
                    "title": t.get("title") or cap,
                    "model": "",
                    "status": "pending_host",
                    "started_ts": time.time(),
                    "ended_ts": time.time(),
                    "duration_seconds": 0.0,
                    "tokens_used": None,
                    "token_source": "none",
                    "token_reason": "host_self_pending",
                    "owned_files": list(t.get("owned_files") or []),
                    "changed_files": [],
                    "out_of_scope_files": [],
                    "error": "",
                    "retry_from": "",
                }
            )
        except Exception as exc:
            _append_live_log(f"[ledger_error] host_self 记账失败: {exc}\n")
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
        try:
            append_ledger_event(
                {
                    "batch_id": plan_id,
                    "plan_item_id": task["id"],
                    "attempt_id": f"A{len(failover_history) + 1:02d}",
                    "phase": "finish",
                    "run_id": fb_run_id,
                    "executor": final_agent,
                    "role": cap,
                    "title": task.get("title") or cap,
                    "model": "",
                    "status": final_status,
                    "started_ts": time.time(),
                    "ended_ts": time.time(),
                    "duration_seconds": float(last_res.get("duration_seconds") or 0.0) if isinstance(last_res, dict) else 0.0,
                    "tokens_used": last_res.get("tokens_used") if isinstance(last_res, dict) else None,
                    "token_source": "none",
                    "token_reason": str(last_res.get("error") or "dispatch_failed") if isinstance(last_res, dict) else "dispatch_failed",
                    "owned_files": list(task.get("owned_files") or []),
                    "changed_files": [],
                    "out_of_scope_files": [],
                    "error": str(last_res.get("error") or "") if isinstance(last_res, dict) else "",
                    "retry_from": str(failover_history[-1].get("agent") or "") if failover_history else "",
                }
            )
        except Exception as exc:
            _append_live_log(f"[ledger_error] failed_task 记账失败: {exc}\n")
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

    def _dispatch_task(task: dict[str, Any], agent: str, attempt_idx: int = 1) -> tuple[int, dict[str, Any]]:
        return execute_dispatch(
            role=task["capability"], prompt=prompts[task["id"]], host=active_host,
            forced_agent=agent, timeout=task["timeout"], task_id=task["id"],
            plan_id=plan_id, title=task["title"], owned_files=task["owned_files"],
            depends_on=task["depends_on"], wave=task["wave"],
            batch_id=plan_id, plan_item_id=task["id"], attempt_id=f"A{attempt_idx:02d}",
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
                running[pool.submit(_dispatch_task, task, agent, len(history) + 1)] = (tid, agent)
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
        eta_seconds=args.eta_seconds,
        task_id=args.task_id,
        owned_files=[path for group in args.owned_files for raw in group.split(",")
                     if (path := raw.strip())],
        wait_timeout=args.wait_timeout,
        on_conflict=args.on_conflict,
        idle_timeout=args.idle_timeout,
        worktree=getattr(args, "worktree", None),
        worktree_on_conflict=bool(getattr(args, "worktree_on_conflict", False)),
        allow_dirty_base=bool(getattr(args, "allow_dirty_base", False)),
        allow_in_place=bool(getattr(args, "allow_in_place", False)),
        allow_non_sandboxed=bool(getattr(args, "allow_non_sandboxed", False)),
        model=getattr(args, "model", None),
        batch_id=getattr(args, "batch_id", None),
        plan_item_id=getattr(args, "plan_item_id", None),
        attempt_id=getattr(args, "attempt_id", None),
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


def _parse_run_event_ts(value: Any) -> float | None:
    """解析 run 起止时间：数值 epoch 或 ISO/本地时间字符串，非法返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if (math.isfinite(num) and num > 0.0) else None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        num = float(raw)
    except ValueError:
        iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            parsed = dt.datetime.fromisoformat(iso)
        except (ValueError, TypeError):
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
                try:
                    parsed = dt.datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    continue
            else:
                return None
        try:
            ts = parsed.timestamp()
        except (OverflowError, OSError, ValueError):
            return None
        return ts if (math.isfinite(ts) and ts > 0.0) else None
    return num if (math.isfinite(num) and num > 0.0) else None


def _run_wall_interval(run: dict[str, Any]) -> tuple[float, float] | None:
    """根据 started_ts/started_at 与 finished_ts/finished_at（或 start+duration）构建 [start, end]。"""
    start = _parse_run_event_ts(run.get("started_ts"))
    if start is None:
        start = _parse_run_event_ts(run.get("started_at"))
    if start is None:
        return None

    end = _parse_run_event_ts(run.get("finished_ts"))
    if end is None:
        end = _parse_run_event_ts(run.get("finished_at"))
    if end is None:
        dur_raw = run.get("duration_seconds")
        if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool):
            end = start + max(0.0, float(dur_raw))
        else:
            return None

    if end < start:
        end = start
    return (start, end)


def _merged_intervals_duration(intervals: list[tuple[float, float]]) -> float:
    """合并重叠区间后返回并集总时长（秒）。"""
    if not intervals:
        return 0.0
    ordered = sorted(intervals, key=lambda item: (item[0], item[1]))
    cur_start, cur_end = ordered[0]
    total = 0.0
    for start, end in ordered[1:]:
        if start <= cur_end:
            if end > cur_end:
                cur_end = end
            continue
        total += cur_end - cur_start
        cur_start, cur_end = start, end
    total += cur_end - cur_start
    return total


def summarize_runs(last: int = 10) -> dict[str, Any]:
    """汇总最近 N 条运行记录的耗时与 Token 消耗。"""
    eff_last = max(0, int(last))
    data = load_active_runs(limit=eff_last)
    items: list[dict[str, Any]] = []
    total_duration = 0.0
    max_duration = 0.0
    intervals: list[tuple[float, float]] = []
    has_unlocated = False
    total_tokens = 0
    exact_tokens = 0
    estimated_tokens = 0
    has_estimated = False
    has_tokens = False

    for run in data.get("runs") or []:
        if not isinstance(run, dict):
            continue
        dur_raw = run.get("duration_seconds")
        dur: float | None = None
        if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool):
            dur = round(float(dur_raw), 2)
            total_duration += dur
            if dur > max_duration:
                max_duration = dur

        interval = _run_wall_interval(run)
        if interval is not None:
            intervals.append(interval)
        else:
            has_unlocated = True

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

    merged_wall = _merged_intervals_duration(intervals)
    if not intervals:
        wall_duration = max_duration
    elif has_unlocated:
        # 缺时间戳无法落点时，取已合并并集与批次最大单条耗时的合理上界
        wall_duration = max(merged_wall, max_duration)
    else:
        wall_duration = merged_wall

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
        "wall_duration_seconds": round(wall_duration, 2),
        "total_tokens": total_tokens if has_tokens else None,
        "exact_tokens": exact_tokens,
        "estimated_tokens": estimated_tokens,
        "has_estimated": has_estimated,
        "total_tokens_display": total_tok_display,
        "runs": items,
    }


def generate_batch_id() -> str:
    """生成批次唯一编号：B-YYYYMMDD-HHMMSS-6hex。"""
    return f"B-{dt.datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"


def append_ledger_event(event: dict[str, Any]) -> dict[str, Any]:
    """向 ledger.jsonl 线程/进程安全地追加一条三级编号记账事件。"""
    batch_id = str(event.get("batch_id") or "").strip() or "unknown"
    plan_item_id = str(event.get("plan_item_id") or "").strip() or "unknown"
    attempt_id = str(event.get("attempt_id") or "").strip() or "A01"
    phase = str(event.get("phase") or "finish").strip().lower() or "finish"
    event_id = str(event.get("event_id") or "").strip() or f"{batch_id}:{plan_item_id}:{attempt_id}:{phase}"

    tokens_raw = event.get("tokens_used")
    tokens_used: int | None = None
    if isinstance(tokens_raw, (int, float)) and not isinstance(tokens_raw, bool) and tokens_raw >= 0:
        tokens_used = int(tokens_raw)

    record = {
        "event_id": event_id,
        "ts": round(float(event.get("ts") or time.time()), 3),
        "batch_id": batch_id,
        "plan_item_id": plan_item_id,
        "attempt_id": attempt_id,
        "phase": phase,
        "run_id": str(event.get("run_id") or "").strip(),
        "executor": str(event.get("executor") or "").strip(),
        "role": str(event.get("role") or "").strip(),
        "title": str(event.get("title") or "").strip(),
        "model": str(event.get("model") or "").strip(),
        "status": str(event.get("status") or "").strip(),
        "started_ts": event.get("started_ts"),
        "ended_ts": event.get("ended_ts"),
        "duration_seconds": event.get("duration_seconds"),
        "tokens_used": tokens_used,
        "token_source": str(event.get("token_source") or ("unknown" if tokens_used is None else "cli")).strip(),
        "token_reason": str(event.get("token_reason") or ("" if tokens_used is not None else "cli_output_unavailable")).strip(),
        "owned_files": [str(f).strip() for f in (event.get("owned_files") or []) if str(f).strip()],
        "changed_files": [str(f).strip() for f in (event.get("changed_files") or []) if str(f).strip()],
        "out_of_scope_files": [str(f).strip() for f in (event.get("out_of_scope_files") or []) if str(f).strip()],
        "error": str(event.get("error") or "").strip(),
        "retry_from": str(event.get("retry_from") or "").strip(),
    }
    with _active_runs_file_lock():
        LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LEDGER_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
    return record


def load_ledger_events(batch_id: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """读取并按 event_id 幂等去重 ledger.jsonl，返回 (deduped_events, anomalies)。"""
    if not LEDGER_PATH.exists():
        return [], []
    target_batch = str(batch_id or "").strip()
    seen_ids: set[str] = set()
    events: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []
    with LEDGER_PATH.open("r", encoding="utf-8", errors="replace") as fh:
        for line_no, raw_line in enumerate(fh, 1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                anomalies.append({
                    "code": "CORRUPTED_LEDGER_LINE",
                    "blocking": True,
                    "line": line_no,
                    "message": f"账本第 {line_no} 行 JSON 损坏",
                })
                continue
            if not isinstance(rec, dict):
                anomalies.append({
                    "code": "CORRUPTED_LEDGER_LINE",
                    "blocking": True,
                    "line": line_no,
                    "message": f"账本第 {line_no} 行非 JSON 对象",
                })
                continue
            if target_batch and str(rec.get("batch_id") or "").strip() != target_batch:
                continue
            eid = str(rec.get("event_id") or "").strip()
            if eid:
                if eid in seen_ids:
                    anomalies.append({
                        "code": "DUPLICATE_EVENT_ID",
                        "blocking": False,
                        "event_id": eid,
                        "message": f"检测到重复事件 {eid}（已幂等去重）",
                    })
                    continue
                seen_ids.add(eid)
            events.append(rec)
    return events, anomalies


_VALID_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WIN_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def _parse_timestamp_arg(value: Any) -> float | None:
    """解析时间戳参数（支持 epoch 秒或 ISO8601 字符串），失败返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        return val if math.isfinite(val) and val >= 0 else None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        num = float(raw)
        if math.isfinite(num) and num >= 0:
            return num
    except ValueError:
        pass
    iso_raw = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = dt.datetime.fromisoformat(iso_raw)
        ts = parsed.timestamp()
        return ts if math.isfinite(ts) and ts >= 0 else None
    except (ValueError, OverflowError, OSError):
        return None


def _resolve_antigravity_transcript_path(
    conv_id: str,
    brain_dir: Path | str | None = None,
) -> tuple[Path | None, str]:
    """安全定位 Antigravity 会话日志（防路径穿越与符号链接越界）。"""
    clean_id = str(conv_id or "").strip()
    if (
        not clean_id
        or clean_id in {".", ".."}
        or ".." in clean_id
        or not _VALID_CONV_ID_RE.match(clean_id)
        or clean_id.lower() in _WIN_RESERVED_NAMES
    ):
        return None, "invalid_conv_id"

    if brain_dir is not None:
        brain_root = Path(brain_dir)
    else:
        env_dir = os.environ.get("AGY_BRAIN_DIR", "").strip()
        brain_root = Path(env_dir) if env_dir else Path.home() / ".gemini" / "antigravity" / "brain"

    try:
        resolved_root = brain_root.resolve()
    except OSError:
        return None, "transcript_not_found"

    logs_dir = brain_root / clean_id / ".system_generated" / "logs"
    for fname in ("transcript_full.jsonl", "transcript.jsonl"):
        candidate = logs_dir / fname
        if not candidate.exists():
            continue
        try:
            resolved_cand = candidate.resolve()
            if not resolved_cand.is_relative_to(resolved_root):
                return None, "invalid_conv_id"
            if candidate.is_symlink():
                return None, "invalid_conv_id"
        except OSError:
            return None, "invalid_conv_id"
        return resolved_cand, ""
    return None, "transcript_not_found"


def _parse_nonneg_int_strict(value: Any) -> tuple[bool, int | None]:
    """严格校验非负整数：(是否存在, 合法非负整数值)。"""
    if value is None:
        return False, None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return True, None
    return True, value


def summarize_antigravity_transcript(
    conv_id: str,
    *,
    since_ts: float | None = None,
    until_ts: float | None = None,
    brain_dir: Path | str | None = None,
) -> dict[str, Any]:
    """只读流式解析 Antigravity 本机日志，返回实测耗时、模型与 Token（残缺绝不静默少计）。"""
    base_res: dict[str, Any] = {
        "ok": False,
        "conv_id": str(conv_id or "").strip(),
        "transcript_path": None,
        "since_ts": since_ts,
        "until_ts": until_ts,
        "wall_duration_seconds": None,
        "duration_reason": "insufficient_timestamps",
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_tokens": None,
        "total_tokens": None,
        "models": [],
        "primary_model": "",
        "step_count": 0,
        "usage_steps": 0,
        "duplicate_steps": 0,
        "corrupted_lines": 0,
        "invalid_timestamp_lines": 0,
        "partial_usage": False,
        "incomplete": False,
        "reason": "",
    }
    if since_ts is not None and until_ts is not None and since_ts >= until_ts:
        base_res["reason"] = "invalid_time_window"
        return base_res

    tpath, err_reason = _resolve_antigravity_transcript_path(conv_id, brain_dir=brain_dir)
    if tpath is None:
        base_res["reason"] = err_reason
        return base_res
    base_res["transcript_path"] = str(tpath)

    seen_steps: set[int] = set()
    timestamps: list[float] = []
    models: list[str] = []
    primary_model = ""
    in_tok = 0
    out_tok = 0
    cache_tok = 0
    step_count = 0
    usage_steps = 0
    duplicate_steps = 0
    corrupted_lines = 0
    invalid_timestamp_lines = 0
    partial_usage = False
    window_enabled = since_ts is not None or until_ts is not None

    try:
        with tpath.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    corrupted_lines += 1
                    continue
                if not isinstance(rec, dict):
                    corrupted_lines += 1
                    continue

                step_idx = rec.get("step_index")
                if isinstance(step_idx, int) and not isinstance(step_idx, bool):
                    if step_idx in seen_steps:
                        duplicate_steps += 1
                        continue
                    seen_steps.add(step_idx)

                raw_ts = rec.get("created_at")
                ts_val: float | None = None
                if raw_ts is not None:
                    ts_val = _parse_timestamp_arg(raw_ts)
                    if ts_val is None:
                        invalid_timestamp_lines += 1
                        continue

                if window_enabled:
                    if ts_val is None:
                        is_usage_rec = rec.get("type") == "PLANNER_RESPONSE" or any(
                            k in rec for k in ("input_tokens", "prompt_tokens", "output_tokens", "completion_tokens", "usage")
                        )
                        if is_usage_rec:
                            invalid_timestamp_lines += 1
                        continue
                    if since_ts is not None and ts_val < since_ts:
                        continue
                    if until_ts is not None and ts_val >= until_ts:
                        continue

                step_count += 1
                if ts_val is not None:
                    timestamps.append(ts_val)

                msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
                model_raw = rec.get("model") or msg.get("model")
                if isinstance(model_raw, str) and model_raw.strip():
                    mname = model_raw.strip()
                    if mname not in models:
                        models.append(mname)
                    primary_model = mname

                usage = (
                    rec.get("usage")
                    if isinstance(rec.get("usage"), dict)
                    else (msg.get("usage") if isinstance(msg.get("usage"), dict) else {})
                )
                in_raw = (
                    usage.get("input_tokens")
                    if usage.get("input_tokens") is not None
                    else (
                        usage.get("prompt_tokens")
                        if usage.get("prompt_tokens") is not None
                        else (
                            rec.get("input_tokens")
                            if rec.get("input_tokens") is not None
                            else rec.get("prompt_tokens")
                        )
                    )
                )
                out_raw = (
                    usage.get("output_tokens")
                    if usage.get("output_tokens") is not None
                    else (
                        usage.get("completion_tokens")
                        if usage.get("completion_tokens") is not None
                        else (
                            rec.get("output_tokens")
                            if rec.get("output_tokens") is not None
                            else rec.get("completion_tokens")
                        )
                    )
                )
                cache_raw = (
                    usage.get("cache_read_tokens")
                    if usage.get("cache_read_tokens") is not None
                    else rec.get("cache_read_tokens")
                )

                has_in, val_in = _parse_nonneg_int_strict(in_raw)
                has_out, val_out = _parse_nonneg_int_strict(out_raw)
                has_cache, val_cache = _parse_nonneg_int_strict(cache_raw)
                is_usage_row = rec.get("type") == "PLANNER_RESPONSE" or has_in or has_out or has_cache

                if is_usage_row:
                    if val_in is not None and val_out is not None:
                        in_tok += val_in
                        out_tok += val_out
                        if val_cache is not None:
                            cache_tok += val_cache
                        usage_steps += 1
                    else:
                        partial_usage = True
    except OSError:
        base_res["reason"] = "parse_error"
        return base_res

    wall_dur: float | None = None
    dur_reason = "insufficient_timestamps"
    if len(timestamps) >= 2:
        wall_dur = round(max(0.0, max(timestamps) - min(timestamps)), 2)
        dur_reason = ""

    incomplete = False
    reason = ""
    total_tokens: int | None = None
    if corrupted_lines > 0:
        incomplete = True
        reason = "corrupted_transcript"
    elif invalid_timestamp_lines > 0:
        incomplete = True
        reason = "invalid_timestamps"
    elif partial_usage:
        incomplete = True
        reason = "partial_token_fields"
    elif usage_steps == 0:
        reason = "no_usage_in_window"
    else:
        total_tokens = in_tok + out_tok

    return {
        "ok": not incomplete and usage_steps > 0,
        "conv_id": base_res["conv_id"],
        "transcript_path": str(tpath),
        "since_ts": since_ts,
        "until_ts": until_ts,
        "wall_duration_seconds": wall_dur,
        "duration_reason": dur_reason,
        "input_tokens": in_tok if usage_steps > 0 and not incomplete else None,
        "output_tokens": out_tok if usage_steps > 0 and not incomplete else None,
        "cache_read_tokens": cache_tok if usage_steps > 0 and not incomplete else None,
        "total_tokens": total_tokens,
        "models": models,
        "primary_model": primary_model,
        "step_count": step_count,
        "usage_steps": usage_steps,
        "duplicate_steps": duplicate_steps,
        "corrupted_lines": corrupted_lines,
        "invalid_timestamp_lines": invalid_timestamp_lines,
        "partial_usage": partial_usage,
        "incomplete": incomplete,
        "reason": reason,
    }


def reconcile_batch(
    batch_id: str,
    *,
    expected_items: list[str] | None = None,
    actual_changed_files: list[str] | None = None,
    host_conv_id: str | None = None,
    subagent_conv_ids: list[str] | None = None,
    since_ts: float | None = None,
    until_ts: float | None = None,
    brain_dir: Path | str | None = None,
) -> dict[str, Any]:
    """按三级编号聚合批次执行记录，检出漏记/悬挂/未入账文件，生成 4 列紧凑结算草稿。"""
    clean_batch = str(batch_id or "").strip()
    events, anomalies = load_ledger_events(batch_id=clean_batch)
    items_map: dict[str, dict[str, dict[str, Any]]] = {}
    recorded_files: set[str] = set()
    recorded_attempts: set[tuple[str, str]] = set()

    for ev in events:
        item_id = str(ev.get("plan_item_id") or "unknown").strip()
        att_id = str(ev.get("attempt_id") or "A01").strip()
        phase = str(ev.get("phase") or "finish").strip().lower()
        recorded_attempts.add((item_id, att_id))
        att_bucket = items_map.setdefault(item_id, {}).setdefault(
            att_id, {"start": None, "finish": None}
        )
        if phase == "start":
            att_bucket["start"] = ev
        else:
            att_bucket["finish"] = ev
        for f in ev.get("changed_files") or []:
            if f:
                recorded_files.add(_normalize_path_pattern(str(f)))
        for f in ev.get("owned_files") or []:
            if f:
                recorded_files.add(_normalize_path_pattern(str(f)))

    for item_id, att_map in items_map.items():
        for att_id, pair in att_map.items():
            if pair["start"] is not None and pair["finish"] is None:
                anomalies.append({
                    "code": "DANGLING_ATTEMPT",
                    "blocking": True,
                    "plan_item_id": item_id,
                    "attempt_id": att_id,
                    "message": f"计划项 {item_id} 的尝试 {att_id} 只有 start 无 finish（悬挂漏记）",
                })

    for run in _read_active_runs_raw().get("runs") or []:
        if str(run.get("batch_id") or "").strip() != clean_batch:
            continue
        r_item = str(run.get("plan_item_id") or run.get("task_id") or "").strip()
        r_att = str(run.get("attempt_id") or "A01").strip()
        if r_item and (r_item, r_att) not in recorded_attempts:
            anomalies.append({
                "code": "UNRECORDED_ACTIVE_RUN",
                "blocking": True,
                "plan_item_id": r_item,
                "attempt_id": r_att,
                "message": f"active_runs 存在 {r_item}/{r_att} 但账本缺失记录",
            })

    for exp in expected_items or []:
        clean_exp = str(exp).strip()
        if clean_exp and clean_exp not in items_map:
            anomalies.append({
                "code": "MISSING_PLAN_ITEM",
                "blocking": True,
                "plan_item_id": clean_exp,
                "message": f"计划项 {clean_exp} 在账本中无任何执行记录",
            })

    for chg in actual_changed_files or []:
        norm_chg = _normalize_path_pattern(str(chg))
        if norm_chg and norm_chg not in recorded_files:
            anomalies.append({
                "code": "UNACCOUNTED_CHANGED_FILE",
                "blocking": True,
                "file": norm_chg,
                "message": f"实际改动文件 {norm_chg} 未在账本任何尝试中入账",
            })

    rows: list[dict[str, Any]] = []
    intervals: list[tuple[float, float]] = []
    serial_duration = 0.0
    total_tokens = 0
    has_missing_tokens = False

    for item_id, att_map in items_map.items():
        attempts_sorted = sorted(att_map.keys())
        last_att = att_map[attempts_sorted[-1]]
        fin = last_att["finish"] or last_att["start"] or {}
        title = str(fin.get("title") or item_id)
        executor = str(fin.get("executor") or "-")
        model = str(fin.get("model") or "-")
        status = str(fin.get("status") or "unknown")
        item_dur = 0.0
        has_item_dur = False
        item_tokens = 0
        has_item_tokens = False
        item_missing_tokens = False
        missing_token_reason = ""
        for att_id in attempts_sorted:
            att_pair = att_map[att_id]
            att_ev = att_pair["finish"] or att_pair["start"] or {}
            att_dur = att_ev.get("duration_seconds")
            if isinstance(att_dur, (int, float)) and not isinstance(att_dur, bool):
                item_dur += float(att_dur)
                has_item_dur = True
                serial_duration += float(att_dur)
            iv = _run_wall_interval(att_ev)
            if iv is not None:
                intervals.append(iv)
            att_tok = att_ev.get("tokens_used")
            if isinstance(att_tok, int) and not isinstance(att_tok, bool):
                item_tokens += att_tok
                has_item_tokens = True
                total_tokens += att_tok
            else:
                item_missing_tokens = True
                has_missing_tokens = True
                if not missing_token_reason:
                    missing_token_reason = str(att_ev.get("token_reason") or "未暴露")
        dur_str = f"{item_dur:.2f}s" if has_item_dur else "未知（未记录）"
        if not item_missing_tokens and has_item_tokens:
            tok_str = f"{item_tokens:,}"
        elif has_item_tokens:
            tok_str = f"{item_tokens:,}（部分未知：{missing_token_reason or '未暴露'}）"
        else:
            tok_str = f"未知（{missing_token_reason or '未暴露'}）"
        result_str = f"{status}（共 {len(attempts_sorted)} 次尝试）" if len(attempts_sorted) > 1 else status
        rows.append({
            "plan_item_id": item_id,
            "conversation_id": str(fin.get("conversation_id") or "").strip(),
            "title": title,
            "executor": executor,
            "model": model,
            "attempts": len(attempts_sorted),
            "duration_display": dur_str,
            "tokens_display": tok_str,
            "status": result_str,
        })

    # 自动读取 Antigravity 主控与子任务本机日志并补齐结算表
    clean_host_id = str(host_conv_id or "").strip()
    seen_conv_ids: set[str] = set()
    transcript_targets: list[tuple[str, str, str]] = []
    if clean_host_id:
        seen_conv_ids.add(clean_host_id)
        transcript_targets.append((clean_host_id, "antigravity_host", "主控执行（本机日志）"))
    for raw_sub_id in subagent_conv_ids or []:
        sub_id = str(raw_sub_id or "").strip()
        if not sub_id:
            continue
        if sub_id in seen_conv_ids:
            anomalies.append({
                "code": "DUPLICATE_CONV_ID",
                "blocking": False,
                "conversation_id": sub_id,
                "message": f"会话 {sub_id} 重复传入对账列表，已自动去重",
            })
            continue
        seen_conv_ids.add(sub_id)
        transcript_targets.append((sub_id, "antigravity_subagent", f"内部子任务（{sub_id[:8]}）"))

    has_valid_transcript = False
    for cid, exec_name, default_title in transcript_targets:
        stats = summarize_antigravity_transcript(
            cid, since_ts=since_ts, until_ts=until_ts, brain_dir=brain_dir
        )
        if stats.get("ok"):
            has_valid_transcript = True
        t_dur = stats.get("wall_duration_seconds")
        t_dur_str = (
            f"{float(t_dur):.2f}s"
            if isinstance(t_dur, (int, float)) and not isinstance(t_dur, bool)
            else f"未知（{stats.get('duration_reason') or stats.get('reason') or 'insufficient_timestamps'}）"
        )
        t_tok = stats.get("total_tokens")
        if isinstance(t_tok, int) and not isinstance(t_tok, bool):
            t_in = int(stats.get("input_tokens") or 0)
            t_out = int(stats.get("output_tokens") or 0)
            t_cache = int(stats.get("cache_read_tokens") or 0)
            t_tok_str = f"{t_tok:,}（入 {t_in:,} / 出 {t_out:,} / 缓存 {t_cache:,}）"
        else:
            has_missing_tokens = True
            t_tok_str = f"未知（{stats.get('reason') or 'transcript_unavailable'}）"
        t_model = str(stats.get("primary_model") or "-")
        matched = next((r for r in rows if r.get("conversation_id") == cid), None)
        if matched is not None:
            if str(matched.get("tokens_display") or "").startswith("未知") and isinstance(t_tok, int):
                matched["tokens_display"] = t_tok_str
                total_tokens += t_tok
            if matched.get("model") in {"-", "inherit", "flash"} and t_model != "-":
                matched["model"] = t_model
            if str(matched.get("duration_display") or "").startswith("未知") and isinstance(t_dur, (int, float)):
                matched["duration_display"] = t_dur_str
        else:
            if isinstance(t_tok, int) and not isinstance(t_tok, bool):
                total_tokens += t_tok
            if isinstance(t_dur, (int, float)) and not isinstance(t_dur, bool):
                serial_duration += float(t_dur)
            rows.append({
                "plan_item_id": f"transcript:{cid[:8]}",
                "conversation_id": cid,
                "title": default_title,
                "executor": exec_name,
                "model": t_model,
                "models": stats.get("models") or [],
                "attempts": 1,
                "duration_display": t_dur_str,
                "tokens_display": t_tok_str,
                "status": "done" if stats.get("ok") else f"incomplete（{stats.get('reason') or 'unavailable'}）",
            })

    if not items_map and not has_valid_transcript:
        anomalies.append({
            "code": "EMPTY_BATCH",
            "blocking": True,
            "batch_id": clean_batch,
            "message": f"批次 {clean_batch or '-'} 在账本中无任何执行记录且无有效会话日志",
        })

    def _md_cell(val: Any) -> str:
        text = str(val if val is not None else "")
        return text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("|", "\\|").strip()

    md_lines = [
        "| 做了什么 | 执行者与模型 | 耗时 · Token | 结果 |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for r in rows:
        title_cell = _md_cell(r["title"])
        exec_cell = _md_cell(f"{r['executor']} ({r['model']})")
        metric_cell = _md_cell(f"{r['duration_display']} / {r['tokens_display']}")
        status_cell = _md_cell(r["status"])
        md_lines.append(
            f"| {title_cell} | {exec_cell} | {metric_cell} | {status_cell} |"
        )
    blocking = [a for a in anomalies if a.get("blocking")]
    wall_duration = round(_merged_intervals_duration(intervals), 2)
    return {
        "ok": len(blocking) == 0,
        "batch_id": clean_batch,
        "item_count": len(rows),
        "wall_duration_seconds": wall_duration,
        "serial_duration_seconds": round(serial_duration, 2),
        "total_tokens": total_tokens if not has_missing_tokens and rows else None,
        "has_missing_tokens": has_missing_tokens,
        "items": rows,
        "anomalies": anomalies,
        "blocking_count": len(blocking),
        "settlement_markdown": "\n".join(md_lines),
    }


def cmd_reconcile(args: argparse.Namespace) -> int:
    expected = [x.strip() for x in (args.expected_items or "").split(",") if x.strip()]
    actual_files: list[str] | None = None
    if getattr(args, "check_git", False):
        actual_files = _git_status_porcelain_files(REPO_ROOT)
    res = reconcile_batch(
        args.batch,
        expected_items=expected or None,
        actual_changed_files=actual_files,
        host_conv_id=getattr(args, "host_conv_id", None),
        subagent_conv_ids=getattr(args, "subagent_conv_id", None) or None,
        since_ts=_parse_timestamp_arg(getattr(args, "since", None)),
        until_ts=_parse_timestamp_arg(getattr(args, "until", None)),
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1
    print(f"=== 批次对账报告: {res['batch_id']} | 状态: {'通过' if res['ok'] else '存在异常'} ===")
    print(f"真实墙钟耗时: {res['wall_duration_seconds']}s | 计划项: {res['item_count']} 个 | 阻塞异常: {res['blocking_count']} 个")
    if res["anomalies"]:
        print("\n[异常与去重明细]")
        for a in res["anomalies"]:
            print(f"  - [{a['code']}] {a['message']}")
    print("\n[4 列实测结算表草稿]")
    print(res["settlement_markdown"])
    return 0 if res["ok"] else 1


def cmd_agy_stats(args: argparse.Namespace) -> int:
    since_ts = _parse_timestamp_arg(getattr(args, "since", None))
    until_ts = _parse_timestamp_arg(getattr(args, "until", None))
    results = [
        summarize_antigravity_transcript(cid, since_ts=since_ts, until_ts=until_ts)
        for cid in (args.conv_id or [])
    ]
    payload: Any = results[0] if len(results) == 1 else {"items": results}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if all(r.get("ok") for r in results) else 1
    for r in results:
        dur = f"{r['wall_duration_seconds']}s" if r["wall_duration_seconds"] is not None else f"未知（{r['duration_reason']}）"
        tok = (
            f"{r['total_tokens']:,} (入 {r['input_tokens']:,} / 出 {r['output_tokens']:,} / 缓存 {r['cache_read_tokens']:,})"
            if r["total_tokens"] is not None
            else f"未知（{r['reason']}）"
        )
        print(f"会话 {r['conv_id']} | 模型: {r['primary_model'] or '-'} | 耗时: {dur} | Token: {tok}")
    return 0 if all(r.get("ok") for r in results) else 1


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
        f"合计: {res['count']} 条 | 真实耗时 {res['wall_duration_seconds']:.2f}s | "
        f"总 Token {res['total_tokens_display']}"
        + (f"（精确 {res['exact_tokens']:,} + 估算 ~{res['estimated_tokens']:,}）" if res["has_estimated"] else "")
    )
    return 0


def cmd_handoff(args: argparse.Namespace) -> int:
    res = write_handoff(note=args.note, host=args.host)
    print(f"已写入交接快照: {res['path']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    # 关闭长参数缩写（allow_abbrev=False），防止通过 --no-w 等缩写绕过门禁参数校验。
    parser = argparse.ArgumentParser(description=".agent-hub 去中心化多智能体中控 CLI", allow_abbrev=False)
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

    p_disp = sub.add_parser("dispatch", help="按路由自动调用外部 Agent CLI 执行任务", allow_abbrev=False)
    p_disp.add_argument("--role", required=True, help="目标角色")
    p_disp.add_argument("--host", default=None, help="指定总控主体 ID")
    p_disp.add_argument("--agent", default=None, help="可选：强制指定某个外部 Agent")
    p_disp.add_argument("--model", default=None, help="可选：显式指定模型 ID（覆盖默认策略）")
    p_disp.add_argument("--title", help="任务卡片标题")
    p_disp.add_argument("--eta-seconds", type=int, default=None, help="预计耗时（秒）")
    p_disp.add_argument("--task-id", help="任务 ID")
    p_disp.add_argument("--prompt", default=None, help="任务描述文本")
    p_disp.add_argument("--prompt-file", default=None, help="从文件读取任务描述")
    p_disp.add_argument("--timeout", type=int, default=None, help="超时时间（秒）")
    p_disp.add_argument(
        "--owned-files", action="extend", nargs="+", default=[],
        help="独占文件路径，支持空格、逗号分隔或重复传入",
    )
    p_disp.add_argument("--wait-timeout", type=float, default=60.0, help="等锁超时（秒）")
    p_disp.add_argument("--on-conflict", choices=("wait", "fail"), default="wait")
    p_disp.add_argument("--idle-timeout", type=float, default=180.0, help="无输出超时（秒）")
    p_disp.add_argument(
        "--worktree",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="启用/禁用 Git Worktree 物理隔离工作区（外部写任务默认自动启用）",
    )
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
    p_disp.add_argument(
        "--allow-in-place",
        action="store_true",
        help="显式允许外部 CLI 在主仓原地执行（跳过 Worktree 强制隔离）",
    )
    p_disp.add_argument(
        "--allow-non-sandboxed",
        action="store_true",
        help="显式允许无系统级沙箱的外部 CLI 执行写任务",
    )
    p_disp.add_argument("--dry-run", action="store_true", help="仅预演命令与路由")
    p_disp.add_argument("--batch-id", default=None, help="可选：三级编号批次 ID")
    p_disp.add_argument("--plan-item-id", default=None, help="可选：三级编号计划项 ID")
    p_disp.add_argument("--attempt-id", default=None, help="可选：三级编号尝试 ID")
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

    p_rec = sub.add_parser("reconcile", help="按 batch_id 自动对账并生成 4 列紧凑结算草稿")
    p_rec.add_argument("--batch", required=True, help="批次 ID")
    p_rec.add_argument("--expected-items", default=None, help="预期计划项 ID（逗号分隔）")
    p_rec.add_argument("--check-git", action="store_true", help="核对当前 git 改动是否全部入账")
    p_rec.add_argument("--host-conv-id", default=None, help="可选：Antigravity 主控会话 ID")
    p_rec.add_argument("--subagent-conv-id", action="append", default=[], help="可选：Antigravity 子任务会话 ID（可重复传入）")
    p_rec.add_argument("--since", default=None, help="可选：日志起始时间（ISO8601 或 epoch 秒）")
    p_rec.add_argument("--until", default=None, help="可选：日志结束时间（ISO8601 或 epoch 秒）")
    p_rec.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_rec.set_defaults(func=cmd_reconcile)

    p_agy = sub.add_parser("agy-stats", help="只读统计 Antigravity 本机会话日志的耗时、模型与 Token")
    p_agy.add_argument("--conv-id", action="append", required=True, help="会话 ID（可重复传入）")
    p_agy.add_argument("--since", default=None, help="起始时间（ISO8601 或 epoch 秒）")
    p_agy.add_argument("--until", default=None, help="结束时间（ISO8601 或 epoch 秒）")
    p_agy.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_agy.set_defaults(func=cmd_agy_stats)

    p_prog = sub.add_parser("progress", help="上报/更新/清理实时任务进度（供 8200 看板展示）")
    p_prog.add_argument("--id", default=None, help="进度任务 ID（上报时必填；清理时可指定）")
    p_prog.add_argument("--title", default=None, help="任务标题")
    p_prog.add_argument("--executor", default=None, help="执行体名称")
    p_prog.add_argument(
        "--status",
        default=None,
        choices=("running", "done", "failed"),
        help="任务状态",
    )
    p_prog.add_argument("--percent", type=float, default=None, help="进度百分比 0~100")
    p_prog.add_argument("--stage", default=None, help="当前阶段")
    p_prog.add_argument("--detail", default=None, help="详情说明")
    p_prog.add_argument("--eta", type=int, default=None, help="预计剩余秒数")
    p_prog.add_argument("--sub-items", default=None, help="子项 JSON 数组字符串")
    p_prog.add_argument("--log-line", default=None, help="追加一行到 log_tail")
    p_prog.add_argument("--done", action="store_true", help="快捷设为完成（status=done, percent=100）")
    p_prog.add_argument("--fail", action="store_true", help="快捷设为失败（status=failed）")
    p_prog.add_argument(
        "--clear",
        action="store_true",
        help="清理进度：无 --id 时清理已完成/失败项，有 --id 时清理指定项",
    )
    p_prog.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_prog.set_defaults(func=cmd_progress)

    p_grant = sub.add_parser("grant", help="管理受控授权票据（request/approve/revoke/check/status）")
    p_grant.add_argument(
        "grant_action",
        choices=("request", "approve", "revoke", "check", "status", "reset-state"),
        help="授权操作",
    )
    p_grant.add_argument("--scope", default=None, help="授权范围")
    p_grant.add_argument("--paths", default=None, help="逗号分隔的仓库相对路径")
    p_grant.add_argument("--commands", default=None, help="逗号分隔的允许命令类别")
    p_grant.add_argument("--ttl", type=int, default=1800, help="有效期秒数（默认 1800，上限 7200）")
    p_grant.add_argument("--conversation-id", default=None, help="绑定的会话 ID")
    p_grant.add_argument("--maintenance-required", action="store_true", help="声明需要双条件维护态")
    p_grant.add_argument("--reason", default=None, help="申请或吊销原因")
    p_grant.add_argument("--grant-id", default=None, help="授权单 ID")
    p_grant.add_argument("--request-hash", default=None, help="请求指纹哈希")
    p_grant.add_argument("--all", action="store_true", help="吊销全部待批/有效票据")
    p_grant.add_argument("--action-type", default="write", help="check 动作类型（write/run_command）")
    p_grant.add_argument("--command-category", default=None, help="check 命令类别")
    p_grant.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_grant.set_defaults(func=cmd_grant)

    p_maint = sub.add_parser("maintenance", help="管理双条件维护态（enable/disable/status）")
    p_maint.add_argument("maint_action", choices=("enable", "disable", "status"), help="维护态操作")
    p_maint.add_argument("--reason", default=None, help="开启/关闭原因")
    p_maint.add_argument("--ttl", type=int, default=900, help="有效期秒数（默认 900，上限 1800）")
    p_maint.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_maint.set_defaults(func=cmd_maintenance)

    return parser


def cmd_grant(args: argparse.Namespace) -> int:
    import grant_engine

    engine = grant_engine.GrantEngine(REPO_ROOT)
    try:
        if args.grant_action == "request":
            paths = [p.strip() for p in (args.paths or "").split(",") if p.strip()]
            cmds = [c.strip() for c in (args.commands or "").split(",") if c.strip()]
            res = engine.request_grant(
                scope=args.scope or "default",
                paths=paths,
                commands=cmds,
                ttl=args.ttl,
                conversation_id=args.conversation_id,
                maintenance_required=args.maintenance_required,
                reason=args.reason or "",
            )
        elif args.grant_action == "approve":
            if not args.grant_id or not args.request_hash:
                raise grant_engine.GrantError("INVALID_ARGS", "approve 需要 --grant-id 与 --request-hash")
            res = engine.approve_grant(grant_id=args.grant_id, request_hash=args.request_hash)
        elif args.grant_action == "revoke":
            res = engine.revoke_grant(grant_id=args.grant_id, revoke_all=args.all, reason=args.reason or "")
        elif args.grant_action == "check":
            paths = [p.strip() for p in (args.paths or "").split(",") if p.strip()]
            res = engine.check_access(
                action=args.action_type or "write",
                paths=paths,
                command_category=args.command_category,
                scope=args.scope,
                conversation_id=args.conversation_id,
            )
        elif args.grant_action == "status":
            res = engine.get_status()
        elif args.grant_action == "reset-state":
            res = engine.reset_state(reason=args.reason or "manual-reset")
        else:
            raise grant_engine.GrantError("INVALID_ARGS", f"未知动作: {args.grant_action}")
    except grant_engine.GrantError as exc:
        if args.json:
            print(json.dumps({"ok": False, "code": exc.code, "message": exc.message}, ensure_ascii=False))
        else:
            print(f"[{exc.code}] {exc.message}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(res, ensure_ascii=False))
    if args.grant_action == "check" and not res.get("allowed"):
        return 1
    return 0


def cmd_maintenance(args: argparse.Namespace) -> int:
    import grant_engine

    engine = grant_engine.GrantEngine(REPO_ROOT)
    try:
        if args.maint_action == "enable":
            res = engine.enable_maintenance(reason=args.reason or "manual-maintenance", ttl=args.ttl)
        elif args.maint_action == "disable":
            res = engine.disable_maintenance(reason=args.reason or "")
        elif args.maint_action == "status":
            res = engine.maintenance_status()
        else:
            raise grant_engine.GrantError("INVALID_ARGS", f"未知动作: {args.maint_action}")
    except grant_engine.GrantError as exc:
        if args.json:
            print(json.dumps({"ok": False, "code": exc.code, "message": exc.message}, ensure_ascii=False))
        else:
            print(f"[{exc.code}] {exc.message}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(res, ensure_ascii=False))
    return 0


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
