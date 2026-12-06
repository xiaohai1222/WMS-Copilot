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
import concurrent.futures
import datetime as dt
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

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
            for attempt in range(5):
                try:
                    os.replace(tmp_path, path)
                    last_err = None
                    break
                except PermissionError as exc:
                    last_err = exc
                    time.sleep(0.01 * (attempt + 1))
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


def load_active_runs(limit: int = 30) -> dict[str, Any]:
    with _STATE_LOCK:
        if not ACTIVE_RUNS_PATH.exists():
            return {"updated_at": "", "plan_id": None, "runs": []}
        try:
            raw = json.loads(ACTIVE_RUNS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {"updated_at": "", "plan_id": None, "runs": []}

    runs = list(raw.get("runs") or []) if isinstance(raw, dict) else []
    runs.sort(
        key=lambda item: (
            float(item.get("started_ts") or 0.0),
            str(item.get("started_at") or ""),
        ),
        reverse=True,
    )
    eff_limit = max(0, int(limit))
    return {
        "updated_at": str(raw.get("updated_at") or "") if isinstance(raw, dict) else "",
        "plan_id": raw.get("plan_id") if isinstance(raw, dict) else None,
        "runs": runs[:eff_limit],
    }


def _upsert_active_run(
    run_entry: dict[str, Any],
    plan_id: str | None = None,
    max_history: int = 200,
) -> dict[str, Any]:
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    run_id = str(run_entry.get("run_id") or "").strip()
    if not run_id:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        run_entry = dict(run_entry, run_id=run_id)

    with _STATE_LOCK:
        current = {"updated_at": "", "plan_id": None, "runs": []}
        if ACTIVE_RUNS_PATH.exists():
            try:
                loaded = json.loads(ACTIVE_RUNS_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    current = loaded
            except Exception:
                pass

        runs: list[dict[str, Any]] = [r for r in (current.get("runs") or []) if isinstance(r, dict)]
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

        runs.sort(
            key=lambda item: (
                float(item.get("started_ts") or 0.0),
                str(item.get("started_at") or ""),
            ),
            reverse=True,
        )
        new_state = {
            "updated_at": now_str,
            "plan_id": plan_id if plan_id is not None else current.get("plan_id"),
            "runs": runs[:max_history],
        }
        _save_json_atomic(ACTIVE_RUNS_PATH, new_state)
        return new_state


def load_registry() -> dict[str, Any]:
    return _load_json(REGISTRY_PATH, {"agents": {}})


def save_registry(data: dict[str, Any]) -> None:
    _save_json(REGISTRY_PATH, data)


def load_routing() -> dict[str, Any]:
    return _load_json(ROUTING_PATH, {"project": REPO_ROOT.name, "default_timeout_seconds": 600, "roles": {}})


def save_routing(data: dict[str, Any]) -> None:
    _save_json(ROUTING_PATH, data)


def load_local_override() -> dict[str, Any]:
    base = {
        "machine_label": os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "local-pc",
        "default_host": "antigravity",
        "disabled_agents": [],
        "agent_capabilities_overrides": {},
        "agent_concurrency_overrides": {},
        "role_prefer_overrides": {},
        "custom_binaries": {},
        "quota_levels": {},
        "cooldowns": {},
        "quota_thresholds": {},
    }
    raw = _load_json(LOCAL_OVERRIDE_PATH, {})
    base.update(raw)
    return base


def save_local_override(data: dict[str, Any]) -> None:
    _save_json(LOCAL_OVERRIDE_PATH, data)


QUOTA_LEVELS = ("green", "yellow", "red")
_QUOTA_RANK = {"green": 0, "yellow": 1, "red": 2}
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
        if cached_ts is not None and (now - float(cached_ts)) < ttl_seconds:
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
            raw = mod.summarize_usage()
        except Exception:
            return {}
        data = dict(raw) if isinstance(raw, dict) else {}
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
    with _STATE_LOCK:
        ov = load_local_override()
        raw_th = ov.get("quota_thresholds")
        thresholds = dict(raw_th) if isinstance(raw_th, dict) else {}
        thresholds[f"{aid}_5h_tokens"] = n
        ov["quota_thresholds"] = thresholds
        save_local_override(ov)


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


def get_cooldown_until(agent: str, override: dict[str, Any] | None = None) -> float:
    """读取某 Agent 冷却截止 epoch 秒（缺失/非法返回 0.0 表示无冷却）。"""
    ov = override if override is not None else load_local_override()
    try:
        return float((ov.get("cooldowns") or {}).get(agent) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def is_in_cooldown(agent: str, now: float | None = None, override: dict[str, Any] | None = None) -> bool:
    cur = time.time() if now is None else now
    return get_cooldown_until(agent, override) > cur


def set_quota_level(agent: str, level: str) -> None:
    """写入水位，level 必须为 green/yellow/red，否则抛 ValueError。"""
    lv = str(level or "").strip().lower()
    if lv not in QUOTA_LEVELS:
        raise ValueError(f"水位必须为 {'/'.join(QUOTA_LEVELS)}（收到: {level}）")
    with _STATE_LOCK:
        ov = load_local_override()
        levels = dict(ov.get("quota_levels") or {})
        levels[agent] = lv
        ov["quota_levels"] = levels
        save_local_override(ov)


def set_cooldown(agent: str, seconds: float | None = None, until: float | None = None) -> float:
    """让 Agent 进入冷却；until(epoch 秒) 优先，否则 now+seconds（默认 30 分钟）。返回截止 epoch。"""
    deadline = float(until) if until is not None else time.time() + float(
        DEFAULT_COOLDOWN_SECONDS if seconds is None else seconds
    )
    with _STATE_LOCK:
        ov = load_local_override()
        cds = dict(ov.get("cooldowns") or {})
        cds[agent] = deadline
        ov["cooldowns"] = cds
        save_local_override(ov)
    return deadline


def clear_cooldown(agent: str) -> None:
    """清除某 Agent 冷却（置 0，保持与总纲数据契约一致）。"""
    with _STATE_LOCK:
        ov = load_local_override()
        cds = dict(ov.get("cooldowns") or {})
        cds[agent] = 0
        ov["cooldowns"] = cds
        save_local_override(ov)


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

        results[agent_id] = {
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
        }

    return {
        "machine_label": override.get("machine_label", "unknown"),
        "default_host": override.get("default_host", "antigravity"),
        "host": active_host,
        "repo_root": str(REPO_ROOT),
        "agents": results,
    }


def compute_plan(host: str | None = None) -> dict[str, Any]:
    routing = load_routing()
    override = load_local_override()
    active_host = resolve_host(host)
    probe = probe_agents(host=active_host)
    agents = probe["agents"]
    prefer_overrides = override.get("role_prefer_overrides") or {}

    assignments: dict[str, Any] = {}
    for role_id, role_spec in (routing.get("roles") or {}).items():
        prefer_list = prefer_overrides.get(role_id) or role_spec.get("prefer") or ["self"]
        chosen_agent = active_host
        execution_mode = "host_self"
        fallback_trace: list[str] = []

        for candidate in prefer_list:
            if candidate == "self" or candidate == active_host:
                chosen_agent = active_host
                execution_mode = "host_self"
                fallback_trace.append(f"{candidate}: 命中当前总控主体")
                break
            info = agents.get(candidate)
            if not info:
                fallback_trace.append(f"{candidate}: 未在 registry.json 注册，跳过")
                continue
            if info["disabled"]:
                fallback_trace.append(f"{candidate}: 已设为暂不使用，跳过")
                continue
            if role_id not in (info.get("capabilities") or []):
                fallback_trace.append(f"{candidate}: 未分配 [{role_id}] 职责权限，跳过")
                continue
            if info["can_dispatch"] and info.get("in_cooldown"):
                fallback_trace.append(f"{candidate}: 冷却中，跳过")
                continue
            if info["can_dispatch"] and info.get("quota_level") == "red":
                fallback_trace.append(f"{candidate}: 水位 red，降级下一候选")
                continue
            if info["can_dispatch"]:
                chosen_agent = candidate
                execution_mode = "dispatch_cli"
                fallback_trace.append(f"{candidate}: CLI 在线且已授权 [{role_id}]，自动派单")
                break
            fallback_trace.append(f"{candidate}: {info['status']}（{info['reason']}），降级下一候选")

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
        "online_cli_workers": [k for k, v in agents.items() if v["can_dispatch"]],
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
        "- 禁止修改 docs/02_AI执行大纲与阶段任务清单.md（由总控统一回写）",
        "- 请使用简体中文汇报完成内容、修改文件列表及实测结果。",
        "",
        f"[具体任务]\n{raw_prompt.strip()}",
        "",
    ])
    return "\n".join(lines)


def _safe_slug(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", text.strip())
    return cleaned.strip("._")[:48] or "task"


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
    probe = probe_agents(host=active_host)["agents"]
    final_prompt = _build_scoped_prompt(role, role_plan["scope"], prompt, owned_files=owned_files)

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

    use_stdin_prompt = bool(agent_spec.get("stdin_prompt", False))
    prompt_arg = final_prompt
    if not use_stdin_prompt and ("\n" in final_prompt or len(final_prompt) > 1000):
        # Windows .cmd wrapper 会把带换行符的多行参数在首行截断，改为落盘任务文件并传单行绝对路径指令
        prompt_path.write_text(final_prompt, encoding="utf-8")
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

    eff_timeout = timeout or int(routing.get("default_timeout_seconds", 600))

    if dry_run:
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
        "title": title or task_id or role,
        "role": role,
        "capability": role,
        "agent": target_agent,
        "wave": wave,
        "status": "running",
        "log_file": log_path.name,
        "owned_files": list(owned_files or []),
        "depends_on": list(depends_on or []),
        "started_at": started_str,
        "started_ts": started,
        "pid": None,
    }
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
            "pid": None,
        },
    )
    _upsert_active_run(active_entry, plan_id=plan_id)

    output_chunks: list[str] = []
    timed_out = False
    returncode = -1
    duration = 0.0
    spawn_error: str | None = None

    popen_kwargs: dict[str, Any] = {
        "cwd": str(REPO_ROOT),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.PIPE if use_stdin_prompt else subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    try:
        with log_path.open("w", encoding="utf-8") as run_fp:
            run_fp.write(header)
            run_fp.flush()
            _append_live_log(header)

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

            if use_stdin_prompt and proc.stdin is not None:
                prompt_path.write_text(final_prompt, encoding="utf-8")
                try:
                    proc.stdin.write(final_prompt)
                    proc.stdin.close()
                except Exception:
                    pass

            def _pump_output() -> None:
                assert proc.stdout is not None
                tag = f"{task_id}:" if task_id else ""
                prefix = f"[{tag}{role}->{target_agent}] "
                for line in proc.stdout:
                    output_chunks.append(line)
                    run_fp.write(line)
                    run_fp.flush()
                    _append_live_log(prefix + line)

            reader = threading.Thread(target=_pump_output, daemon=True)
            reader.start()

            try:
                returncode = proc.wait(timeout=eff_timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                proc.kill()
                returncode = 124
            finally:
                reader.join(timeout=5)

            duration = round(time.time() - started, 2)
            ended_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            footer = (
                f"\n-------------------- [{ended_str}] "
                f"{'执行超时' if timed_out else ('执行完成' if returncode == 0 else f'执行异常(exit={returncode})')} "
                f"耗时 {duration}s --------------------\n"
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
        final_status = "timeout" if timed_out else ("done" if returncode == 0 else "failed")
        ended_now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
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
            },
        )
        _upsert_active_run(
            {
                "run_id": run_id,
                "status": final_status,
                "ended_at": ended_now,
                "duration_seconds": duration,
                "returncode": returncode,
                **({"error": spawn_error} if spawn_error else {}),
            },
            plan_id=plan_id,
        )

    full_output = "".join(output_chunks)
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
            "log_file": str(log_path),
            "output_tail": full_output.strip()[-2000:],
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
            "log_file": str(log_path),
            "output_tail": full_output.strip()[-2000:],
        }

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
            "log_file": str(log_path),
            "output_tail": tail,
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
        "log_file": str(log_path),
        "output_tail": tail,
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
    complexity: str = "medium",
) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(aid: str) -> None:
        if aid and aid not in seen:
            seen.add(aid)
            candidates.append(aid)

    def _is_eligible_cli(aid: str, require_cap: bool = True) -> bool:
        info = agents.get(aid)
        if not info or info.get("disabled"):
            return False
        if not info.get("can_dispatch"):
            return False
        if require_cap and capability != "general":
            return capability in (info.get("capabilities") or [])
        return True

    # 1. 任务显式 preferred_agent 优先
    if preferred_agent and str(preferred_agent).strip():
        pref = str(preferred_agent).strip()
        if pref == "self" or pref == active_host:
            _add(active_host)
        elif _is_eligible_cli(pref, require_cap=False):
            _add(pref)

    # 2. routing.json 中与 capability 同名角色的 prefer 顺序（支持本机覆盖）
    role_spec = (routing.get("roles") or {}).get(capability) or {}
    prefer_list = prefer_overrides.get(capability) or role_spec.get("prefer") or []
    for cand in prefer_list:
        if cand == "self" or cand == active_host:
            host_info = agents.get(active_host)
            if not host_info or not host_info.get("disabled"):
                _add(active_host)
            continue
        if _is_eligible_cli(cand, require_cap=True):
            _add(cand)

    # 3. 动态补充：所有未禁用且具备该能力的在线外部 CLI，以及当前总控主体兜底
    for aid in agents:
        if aid == active_host:
            continue
        if _is_eligible_cli(aid, require_cap=True):
            _add(aid)

    _add(active_host)
    return _rank_candidates(candidates, complexity, preferred_agent, active_host, agents)


def _rank_candidates(
    candidates: list[str],
    complexity: str,
    preferred_agent: str | None,
    active_host: str,
    agents: dict[str, Any],
) -> list[str]:
    """按复杂度×水位×冷却重排候选（稳定排序；全 green 且无冷却时顺序不变）。"""
    now_ts = time.time()

    def _info(aid: str) -> dict[str, Any]:
        return agents.get(aid) or {}

    def _cooling(aid: str) -> bool:
        info = _info(aid)
        return bool(info.get("in_cooldown")) or float(info.get("cooldown_until") or 0.0) > now_ts

    def _rank(aid: str) -> int:
        return _QUOTA_RANK.get(str(_info(aid).get("quota_level") or "green"), 0)

    live = [aid for aid in candidates if not _cooling(aid)]
    if not live:
        live = [active_host]
    cx = complexity if complexity in COMPLEXITY_LEVELS else "medium"
    if cx == "high":
        key = lambda aid: 1 if _rank(aid) >= 2 else 0  # noqa: E731  仅 red 降级，yellow 仍保障旗舰
    elif cx == "low":
        key = lambda aid: (_rank(aid), 0 if aid == active_host else 1)  # noqa: E731  低耗池优先
    else:
        key = _rank  # 优先 green，yellow 溢出分流
    ranked = sorted(live, key=key)
    pref = str(preferred_agent or "").strip()
    if pref == "self":
        pref = active_host
    if pref in live and cx == "high":
        ranked.remove(pref)
        ranked.insert(0, pref)
    return ranked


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
                complexity=t["complexity"],
            )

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
                if candidates:
                    chosen_agent = min(
                        candidates,
                        key=lambda aid: (
                            wave_load.get(aid, 0) / max(1, int(agents.get(aid, {}).get("max_concurrency", 2))),
                            candidates.index(aid),
                        ),
                    )
                else:
                    chosen_agent = active_host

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

    pending_host_tasks: list[dict[str, Any]] = []
    boundary_violations: list[dict[str, Any]] = []
    wave_results: list[dict[str, Any]] = []
    all_ok = True

    def _exec_cli_task(task: dict[str, Any], wave_num: int) -> dict[str, Any]:
        raw_prompt = _resolve_task_prompt(task)
        cap = task["capability"]
        role_scope = (routing.get("roles") or {}).get(cap, {}).get("scope") or []
        scoped_prompt = _build_scoped_prompt(cap, role_scope, raw_prompt, owned_files=task.get("owned_files"))

        attempts: list[str] = [task["assigned_to"]]
        if failover_enabled:
            for fb in task.get("fallback_candidates") or []:
                if (
                    fb != active_host
                    and probe_map.get(fb, {}).get("can_dispatch")
                    and not is_in_cooldown(fb)
                    and fb not in attempts
                ):
                    attempts.append(fb)

        failover_history: list[dict[str, Any]] = []
        last_code = 1
        last_res: dict[str, Any] = {}
        final_agent = task["assigned_to"]

        for agent_id in attempts:
            final_agent = agent_id
            code, res = execute_dispatch(
                role=cap,
                prompt=raw_prompt,
                host=active_host,
                forced_agent=agent_id,
                timeout=task.get("timeout"),
                dry_run=False,
                task_id=task["id"],
                plan_id=plan_id,
                title=task["title"],
                owned_files=task.get("owned_files"),
                depends_on=task.get("depends_on"),
                wave=wave_num,
            )
            last_code = code
            last_res = res
            if code == 0 and res.get("ok"):
                return {
                    "id": task["id"],
                    "title": task["title"],
                    "capability": cap,
                    "wave": wave_num,
                    "assigned_to": task["assigned_to"],
                    "final_agent": final_agent,
                    "execution_mode": "dispatch_cli",
                    "status": "done",
                    "ok": True,
                    "returncode": 0,
                    "failover_history": failover_history,
                    "dispatch_result": res,
                }
            failover_history.append({
                "agent": agent_id,
                "returncode": code,
                "error": res.get("error") or res.get("reason") or f"exit={code}",
            })
            if not failover_enabled:
                break

        # 全部外部 CLI 尝试均失败
        final_status = "fallback_to_host" if failover_enabled else ("timeout" if last_code == 124 else "failed")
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

    for wave_obj in scheduled["waves"]:
        wave_num = int(wave_obj["wave"])
        wave_tasks = wave_obj["tasks"]
        before_files = _git_status_files()

        cli_tasks = [t for t in wave_tasks if t["execution_mode"] == "dispatch_cli"]
        host_tasks = [t for t in wave_tasks if t["execution_mode"] == "host_self"]

        task_outcomes_by_id: dict[str, dict[str, Any]] = {}

        # 1. 登记 host_self 任务为 pending_host（交由总控主体使用内部子 Agent 并行执行）
        for t in host_tasks:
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
            task_outcomes_by_id[t["id"]] = host_item

        # 2. 多线程并发执行本波次所有 dispatch_cli 任务
        if cli_tasks:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(cli_tasks)) as pool:
                future_map = {pool.submit(_exec_cli_task, t, wave_num): t["id"] for t in cli_tasks}
                for fut in concurrent.futures.as_completed(future_map):
                    tid = future_map[fut]
                    outcome = fut.result()
                    task_outcomes_by_id[tid] = outcome
                    if not outcome.get("ok"):
                        all_ok = False
                        if outcome.get("status") == "fallback_to_host":
                            pending_host_tasks.append({
                                "id": outcome["id"],
                                "title": outcome["title"],
                                "capability": outcome["capability"],
                                "wave": wave_num,
                                "assigned_to": active_host,
                                "status": "fallback_to_host",
                                "owned_files": next(
                                    (x["owned_files"] for x in cli_tasks if x["id"] == tid), []
                                ),
                                "failover_history": outcome.get("failover_history") or [],
                                "scoped_prompt": outcome.get("scoped_prompt") or "",
                                "message": f"所有外部 CLI 均执行失败，已降级由总控主体 [{active_host}] 兜底。",
                            })

        # 3. 波次后 git 文件边界越界核查
        after_files = _git_status_files()
        new_changed = sorted(
            f for f in (after_files - before_files)
            if not f.startswith(".agent-hub/runs/")
        )
        wave_owned: list[str] = []
        for t in wave_tasks:
            for fpat in t.get("owned_files") or []:
                if fpat and fpat not in wave_owned:
                    wave_owned.append(fpat)

        wave_violations: list[dict[str, Any]] = []
        if wave_owned and new_changed:
            for changed_file in new_changed:
                if not _files_overlap([changed_file], wave_owned):
                    violation = {
                        "wave": wave_num,
                        "file": changed_file,
                        "allowed_owned_files": list(wave_owned),
                        "message": f"Wave {wave_num} 变动文件 {changed_file} 超出本波次声明的 owned_files 范围",
                    }
                    wave_violations.append(violation)
                    boundary_violations.append(violation)

        ordered_outcomes = [task_outcomes_by_id[t["id"]] for t in wave_tasks if t["id"] in task_outcomes_by_id]
        wave_results.append({
            "wave": wave_num,
            "tasks": ordered_outcomes,
            "new_changed_files": new_changed,
            "boundary_violations": wave_violations,
        })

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
        "agent_load_summary": scheduled["agent_load_summary"],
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
    workers = ", ".join(plan["online_cli_workers"]) if plan["online_cli_workers"] else "无（全部由总控主体兜底）"
    print(f"=== {plan['project']} 智能路由计划 | 机器: {plan['machine_label']} | 总控主体: {plan['host']} ===")
    print(f"可自动派单的外部 CLI Workers: {workers}\n")
    for role_id, item in plan["assignments"].items():
        mode_zh = "外部CLI自动派单" if item["execution_mode"] == "dispatch_cli" else "总控主体自身/子Agent执行"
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
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return code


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
    p_disp.add_argument("--prompt", default=None, help="任务描述文本")
    p_disp.add_argument("--prompt-file", default=None, help="从文件读取任务描述")
    p_disp.add_argument("--timeout", type=int, default=None, help="超时时间（秒）")
    p_disp.add_argument("--dry-run", action="store_true", help="仅预演命令与路由")
    p_disp.set_defaults(func=cmd_dispatch)

    p_sched = sub.add_parser("schedule", help="对多子任务 DAG 计划执行动态选将、冲突串行与负载均衡预演")
    p_sched.add_argument("--plan-file", required=True, help="DAG 计划 JSON 文件路径")
    p_sched.add_argument("--host", default=None, help="指定总控主体 ID")
    p_sched.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_sched.set_defaults(func=cmd_schedule)

    p_runp = sub.add_parser("run-plan", help="按波次多线程并发执行 DAG 计划（含 Auto-Failover 与边界核查）")
    p_runp.add_argument("--plan-file", required=True, help="DAG 计划 JSON 文件路径")
    p_runp.add_argument("--host", default=None, help="指定总控主体 ID")
    p_runp.add_argument("--dry-run", action="store_true", help="仅做调度预演不实际拉起子进程")
    p_runp.set_defaults(func=cmd_run_plan)

    p_ho = sub.add_parser("handoff", help="下班/换电脑前写入交接快照")
    p_ho.add_argument("--host", default=None, help="总控主体 ID")
    p_ho.add_argument("--note", required=True, help="交接说明")
    p_ho.set_defaults(func=cmd_handoff)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
