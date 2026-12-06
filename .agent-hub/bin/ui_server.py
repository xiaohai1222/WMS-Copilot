#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 可视化中控台本地 Web 服务（纯 Python 标准库，零 pip 依赖）
默认仅监听本机 127.0.0.1:8200，保证本地配置与命令行执行安全。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import hub  # noqa: E402

UI_INDEX_PATH = hub.HUB_DIR / "ui" / "index.html"
_OVERRIDE_LOCK = threading.RLock()
_VALID_QUOTA_LEVELS = ("green", "yellow", "red")


def _read_local_override_raw() -> dict[str, Any]:
    path = hub.LOCAL_OVERRIDE_PATH
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_local_override_atomic(data: dict[str, Any]) -> None:
    path = hub.LOCAL_OVERRIDE_PATH
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with _OVERRIDE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(
            f"{path.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp"
        )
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


def _parse_cooldown_until(raw_val: Any) -> float:
    if raw_val is None or isinstance(raw_val, bool):
        return 0.0
    if isinstance(raw_val, (int, float)):
        return float(raw_val) if raw_val > 0 else 0.0
    text = str(raw_val).strip()
    if not text:
        return 0.0
    try:
        val = float(text)
        return val if val > 0 else 0.0
    except ValueError:
        pass
    try:
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        parsed = dt.datetime.fromisoformat(iso_text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
        ts = parsed.timestamp()
        return ts if ts > 0 else 0.0
    except ValueError:
        return 0.0


def _count_today_dispatches(agent_ids: list[str]) -> dict[str, int]:
    raw = hub.count_today_dispatches(agent_ids=agent_ids)
    counts: dict[str, int] = {aid: 0 for aid in agent_ids}
    if isinstance(raw, dict):
        for aid in agent_ids:
            counts[aid] = int(raw.get(aid, 0) or 0)
    return counts


def _safe_nonneg_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    try:
        num = int(val)
        return num if num >= 0 else 0
    except (TypeError, ValueError):
        return 0


def _safe_nonneg_float(val: Any) -> float:
    if val is None or isinstance(val, bool):
        return 0.0
    try:
        num = float(val)
        return num if math.isfinite(num) and num >= 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _get_auto_degrade_info_safe(agent_id: str) -> dict[str, Any]:
    fn = getattr(hub, "get_auto_degrade_info", None)
    if callable(fn):
        try:
            info = fn(agent_id)
            if isinstance(info, dict):
                return {
                    "over_threshold": bool(info.get("over_threshold", False)),
                    "threshold": _safe_nonneg_int(info.get("threshold")),
                    "tokens_5h": _safe_nonneg_int(info.get("tokens_5h")),
                }
        except Exception:
            pass
    return {"over_threshold": False, "threshold": 0, "tokens_5h": 0}


def _read_antigravity_threshold_5h() -> int:
    with _OVERRIDE_LOCK:
        override = _read_local_override_raw()
    thresholds = override.get("quota_thresholds")
    if not isinstance(thresholds, dict):
        return 0
    raw = thresholds.get("antigravity_5h_tokens")
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, float) and not raw.is_integer():
        return 0
    return _safe_nonneg_int(raw)


def _summarize_usage_safe() -> dict[str, Any]:
    raw_summary: Any = None
    try:
        import usage_stats  # type: ignore

        summarize_fn = getattr(usage_stats, "summarize_usage", None)
        if callable(summarize_fn):
            raw_summary = summarize_fn()
    except Exception:
        raw_summary = None

    if not isinstance(raw_summary, dict):
        raw_summary = {}

    raw_ag = raw_summary.get("antigravity")
    if not isinstance(raw_ag, dict):
        raw_ag = {}

    models_out: list[dict[str, Any]] = []
    raw_models = raw_ag.get("models")
    if isinstance(raw_models, list):
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            model_name = str(item.get("model") or "").strip()
            if not model_name:
                continue
            models_out.append({
                "model": model_name,
                "tokens_5h": _safe_nonneg_int(item.get("tokens_5h")),
                "tokens_24h": _safe_nonneg_int(item.get("tokens_24h")),
            })

    external_out: dict[str, dict[str, Any]] = {}
    raw_ext = raw_summary.get("external")
    if isinstance(raw_ext, dict):
        for agent_id, stats in raw_ext.items():
            aid = str(agent_id or "").strip()
            if not aid or not isinstance(stats, dict):
                continue
            external_out[aid] = {
                "dispatch_5h": _safe_nonneg_int(stats.get("dispatch_5h")),
                "dispatch_24h": _safe_nonneg_int(stats.get("dispatch_24h")),
                "duration_seconds_24h": _safe_nonneg_float(stats.get("duration_seconds_24h")),
            }

    return {
        "antigravity": {
            "tokens_5h": _safe_nonneg_int(raw_ag.get("tokens_5h")),
            "tokens_24h": _safe_nonneg_int(raw_ag.get("tokens_24h")),
            "cache_read_5h": _safe_nonneg_int(raw_ag.get("cache_read_5h")),
            "cache_read_24h": _safe_nonneg_int(raw_ag.get("cache_read_24h")),
            "models": models_out,
        },
        "external": external_out,
        "transcripts_scanned": _safe_nonneg_int(raw_summary.get("transcripts_scanned")),
    }


def _build_usage_state() -> dict[str, Any]:
    summary = _summarize_usage_safe()
    ag = summary["antigravity"]
    threshold_5h = _read_antigravity_threshold_5h()
    over_threshold = bool(threshold_5h > 0 and ag["tokens_5h"] >= threshold_5h)
    return {
        "ok": True,
        "usage": {
            "antigravity": {
                "tokens_5h": ag["tokens_5h"],
                "tokens_24h": ag["tokens_24h"],
                "cache_read_5h": ag["cache_read_5h"],
                "cache_read_24h": ag["cache_read_24h"],
                "threshold_5h": threshold_5h,
                "over_threshold": over_threshold,
                "models": ag["models"],
            },
            "external": summary["external"],
            "transcripts_scanned": summary["transcripts_scanned"],
        },
    }


def _build_quota_state() -> dict[str, Any]:
    registry = hub.load_registry()
    agent_ids = list((registry.get("agents") or {}).keys())
    with _OVERRIDE_LOCK:
        override = _read_local_override_raw()
    quota_levels = override.get("quota_levels")
    if not isinstance(quota_levels, dict):
        quota_levels = {}
    cooldowns = override.get("cooldowns")
    if not isinstance(cooldowns, dict):
        cooldowns = {}
    today_counts = _count_today_dispatches(agent_ids)
    now_ts = time.time()

    agents_quota: dict[str, dict[str, Any]] = {}
    for aid in agent_ids:
        raw_level = str(quota_levels.get(aid) or "green").strip().lower()
        level = raw_level if raw_level in _VALID_QUOTA_LEVELS else "green"
        until_raw = _parse_cooldown_until(cooldowns.get(aid))
        if until_raw > now_ts:
            cooldown_until = int(until_raw)
            remaining_seconds = max(1, int(math.ceil(until_raw - now_ts)))
        else:
            cooldown_until = 0
            remaining_seconds = 0
        agents_quota[aid] = {
            "level": level,
            "cooldown_until": cooldown_until,
            "cooldown_remaining_seconds": remaining_seconds,
            "today_dispatch_count": today_counts.get(aid, 0),
            "auto_degrade": _get_auto_degrade_info_safe(aid),
        }
    return {"ok": True, "agents": agents_quota}


def _get_active_runs(limit: int = 30) -> dict[str, Any]:
    loader = getattr(hub, "load_active_runs", None)
    if callable(loader):
        try:
            data = loader(limit=limit)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"updated_at": "", "plan_id": None, "runs": []}


def _build_full_state(host_override: str | None = None) -> dict[str, Any]:
    active_host = hub.resolve_host(host_override)
    probe = hub.probe_agents(host=active_host)
    plan = hub.compute_plan(host=active_host)
    routing = hub.load_routing()
    override = hub.load_local_override()
    return {
        "ok": True,
        "probe": probe,
        "plan": plan,
        "routing": routing,
        "local_override": override,
        "handoff": hub.read_handoff(),
        "runs": hub.list_recent_runs(limit=25),
        "active_runs": _get_active_runs(limit=30),
    }


class HubUIHandler(BaseHTTPRequestHandler):
    server_version = "AgentHubUI/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # 精简终端日志
        sys.stdout.write(f"[agent-hub-ui] {self.address_string()} - {fmt % args}\n")

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, html_text: str) -> None:
        raw = html_text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            if not UI_INDEX_PATH.exists():
                self._send_json(500, {"ok": False, "error": f"UI 文件缺失: {UI_INDEX_PATH}"})
                return
            self._send_html(UI_INDEX_PATH.read_text(encoding="utf-8"))
            return

        if path == "/api/health":
            self._send_json(200, {"ok": True, "service": "agent-hub-ui"})
            return

        if path == "/api/state":
            host_param = (qs.get("host") or [None])[0]
            self._send_json(200, _build_full_state(host_param))
            return

        if path == "/api/quota":
            self._send_json(200, _build_quota_state())
            return

        if path == "/api/usage":
            self._send_json(200, _build_usage_state())
            return

        if path.startswith("/api/runs/"):
            name = urllib.parse.unquote(path[len("/api/runs/"):]).strip()
            if not name or "/" in name or "\\" in name or ".." in name:
                self._send_json(400, {"ok": False, "error": "非法日志文件名"})
                return
            log_file = hub.RUNS_DIR / name
            if not log_file.exists():
                self._send_json(404, {"ok": False, "error": "日志文件不存在"})
                return
            self._send_json(200, {
                "ok": True,
                "name": name,
                "content": log_file.read_text(encoding="utf-8", errors="replace"),
            })
            return

        self._send_json(404, {"ok": False, "error": f"未找到路由: {path}"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"JSON 解析失败: {exc}"})
            return

        try:
            if path == "/api/config/host":
                override = hub.load_local_override()
                if body.get("default_host"):
                    override["default_host"] = str(body["default_host"]).strip()
                if body.get("machine_label"):
                    override["machine_label"] = str(body["machine_label"]).strip()
                hub.save_local_override(override)
                self._send_json(200, _build_full_state(override["default_host"]))
                return

            if path == "/api/config/agent-toggle":
                agent_id = str(body.get("agent_id") or "").strip()
                disabled_flag = bool(body.get("disabled"))
                if not agent_id:
                    self._send_json(400, {"ok": False, "error": "缺少 agent_id"})
                    return
                override = hub.load_local_override()
                disabled = set(override.get("disabled_agents") or [])
                if disabled_flag:
                    disabled.add(agent_id)
                else:
                    disabled.discard(agent_id)
                override["disabled_agents"] = sorted(disabled)
                hub.save_local_override(override)
                self._send_json(200, _build_full_state(body.get("host")))
                return

            if path == "/api/config/agent-capabilities":
                agent_id = str(body.get("agent_id") or "").strip()
                caps = [str(c).strip() for c in (body.get("capabilities") or []) if str(c).strip()]
                scope_mode = str(body.get("save_scope") or "local")  # local | repo
                if not agent_id:
                    self._send_json(400, {"ok": False, "error": "缺少 agent_id"})
                    return
                if scope_mode == "repo":
                    registry = hub.load_registry()
                    if agent_id not in (registry.get("agents") or {}):
                        self._send_json(404, {"ok": False, "error": f"未找到智能体: {agent_id}"})
                        return
                    registry["agents"][agent_id]["capabilities"] = caps
                    hub.save_registry(registry)
                    # 同时清除本机针对它的覆盖，确保仓库配置生效
                    override = hub.load_local_override()
                    cap_map = dict(override.get("agent_capabilities_overrides") or {})
                    cap_map.pop(agent_id, None)
                    override["agent_capabilities_overrides"] = cap_map
                    hub.save_local_override(override)
                else:
                    override = hub.load_local_override()
                    cap_map = dict(override.get("agent_capabilities_overrides") or {})
                    cap_map[agent_id] = caps
                    override["agent_capabilities_overrides"] = cap_map
                    hub.save_local_override(override)
                self._send_json(200, _build_full_state(body.get("host")))
                return

            if path == "/api/config/agent-concurrency":
                agent_id = str(body.get("agent_id") or "").strip()
                raw_mc = body.get("max_concurrency")
                scope_mode = str(body.get("save_scope") or "local").strip()  # local | repo
                if not agent_id:
                    self._send_json(400, {"ok": False, "error": "缺少 agent_id"})
                    return
                if isinstance(raw_mc, bool):
                    self._send_json(400, {"ok": False, "error": "max_concurrency 必须为 1~8 的整数"})
                    return
                try:
                    max_concurrency = int(raw_mc)
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "max_concurrency 必须为 1~8 的整数"})
                    return
                if max_concurrency < 1 or max_concurrency > 8:
                    self._send_json(400, {"ok": False, "error": "max_concurrency 必须在 1~8 之间"})
                    return
                if scope_mode == "repo":
                    registry = hub.load_registry()
                    if agent_id not in (registry.get("agents") or {}):
                        self._send_json(404, {"ok": False, "error": f"未找到智能体: {agent_id}"})
                        return
                    registry["agents"][agent_id]["max_concurrency"] = max_concurrency
                    hub.save_registry(registry)
                    override = hub.load_local_override()
                    conc_map = dict(override.get("agent_concurrency_overrides") or {})
                    conc_map.pop(agent_id, None)
                    override["agent_concurrency_overrides"] = conc_map
                    hub.save_local_override(override)
                else:
                    override = hub.load_local_override()
                    conc_map = dict(override.get("agent_concurrency_overrides") or {})
                    conc_map[agent_id] = max_concurrency
                    override["agent_concurrency_overrides"] = conc_map
                    hub.save_local_override(override)
                self._send_json(200, _build_full_state(body.get("host")))
                return

            if path == "/api/plan/schedule":
                plan_spec = body.get("plan")
                if not isinstance(plan_spec, dict) or not plan_spec:
                    self._send_json(200, {"ok": False, "error": "plan 必须为非空 JSON 对象"})
                    return
                schedule_fn = getattr(hub, "schedule_plan", None)
                if not callable(schedule_fn):
                    self._send_json(200, {"ok": False, "error": "调度内核 schedule_plan 暂未就绪，请稍后重试"})
                    return
                try:
                    scheduled = schedule_fn(plan_spec, host=body.get("host"))
                except Exception as exc:
                    self._send_json(200, {"ok": False, "error": f"DAG 调度预演失败: {exc}"})
                    return
                if isinstance(scheduled, dict):
                    payload = dict(scheduled)
                    payload.setdefault("ok", True)
                    self._send_json(200, payload)
                else:
                    self._send_json(200, {"ok": False, "error": "schedule_plan 返回格式异常"})
                return

            if path == "/api/plan/run":
                plan_spec = body.get("plan")
                host_val = body.get("host")
                dry_run = bool(body.get("dry_run", False))
                if not isinstance(plan_spec, dict) or not plan_spec:
                    self._send_json(200, {"ok": False, "error": "plan 必须为非空 JSON 对象"})
                    return
                schedule_fn = getattr(hub, "schedule_plan", None)
                run_plan_fn = getattr(hub, "run_plan", None)
                if not callable(run_plan_fn) or not callable(schedule_fn):
                    self._send_json(200, {"ok": False, "error": "调度内核 run_plan / schedule_plan 暂未就绪，请稍后重试"})
                    return
                if dry_run:
                    try:
                        exit_code, res = run_plan_fn(plan_spec, host=host_val, dry_run=True)
                    except Exception as exc:
                        self._send_json(200, {"ok": False, "error": f"预演执行失败: {exc}"})
                        return
                    self._send_json(200, {"ok": True, "exit_code": exit_code, "result": res})
                    return

                try:
                    scheduled = schedule_fn(plan_spec, host=host_val)
                except Exception as exc:
                    self._send_json(200, {"ok": False, "error": f"DAG 校验失败: {exc}"})
                    return
                if not isinstance(scheduled, dict) or not scheduled.get("ok", True):
                    err = scheduled.get("error") if isinstance(scheduled, dict) else "DAG 调度校验失败"
                    self._send_json(200, {"ok": False, "error": err or "DAG 调度校验失败", "schedule": scheduled})
                    return

                plan_id = scheduled.get("plan_id")

                def _bg_run_plan() -> None:
                    try:
                        run_plan_fn(plan_spec, host=host_val, dry_run=False)
                    except Exception as bg_exc:
                        sys.stderr.write(f"[agent-hub-ui] background run_plan error ({plan_id}): {bg_exc}\n")

                worker = threading.Thread(
                    target=_bg_run_plan,
                    name=f"agent-hub-plan-{plan_id or 'bg'}",
                    daemon=True,
                )
                worker.start()
                self._send_json(200, {
                    "ok": True,
                    "started": True,
                    "plan_id": plan_id,
                    "schedule": scheduled,
                })
                return

            if path == "/api/agents/add":
                agent_id = str(body.get("agent_id") or "").strip().lower()
                display_name = str(body.get("display_name") or "").strip()
                detect_cmd = str(body.get("detect_command") or "").strip()
                dispatch_cmd_raw = str(body.get("dispatch_cmd") or "").strip()
                caps = [str(c).strip() for c in (body.get("capabilities") or []) if str(c).strip()]
                description = str(body.get("description") or "").strip()

                if not agent_id or not display_name:
                    self._send_json(400, {"ok": False, "error": "agent_id 和显示名称不能为空"})
                    return
                registry = hub.load_registry()
                agents = registry.setdefault("agents", {})
                dispatch_list = [p for p in dispatch_cmd_raw.split(" ") if p] if dispatch_cmd_raw else None
                agents[agent_id] = {
                    "display_name": display_name,
                    "kind": "cli" if dispatch_list else "host_or_cli",
                    "description": description or "自定义接入智能体",
                    "detect_commands": [detect_cmd] if detect_cmd else [],
                    "dispatch_cmd": dispatch_list,
                    "capabilities": caps or ["backend"],
                }
                hub.save_registry(registry)
                self._send_json(200, _build_full_state(body.get("host")))
                return

            if path == "/api/roles/save":
                role_id = str(body.get("role_id") or "").strip().lower()
                title = str(body.get("title") or "").strip()
                scope = [s.strip() for s in (body.get("scope") or []) if str(s).strip()]
                prefer = [p.strip() for p in (body.get("prefer") or []) if str(p).strip()]
                save_scope = str(body.get("save_scope") or "repo")  # repo | local
                if not role_id or not prefer:
                    self._send_json(400, {"ok": False, "error": "role_id 和路由优先级不能为空"})
                    return
                if save_scope == "local":
                    override = hub.load_local_override()
                    overrides = dict(override.get("role_prefer_overrides") or {})
                    overrides[role_id] = prefer
                    override["role_prefer_overrides"] = overrides
                    hub.save_local_override(override)
                else:
                    routing = hub.load_routing()
                    roles = routing.setdefault("roles", {})
                    existing = roles.get(role_id) or {}
                    roles[role_id] = {
                        "title": title or existing.get("title") or role_id,
                        "prefer": prefer,
                        "scope": scope if scope else existing.get("scope", []),
                        "readonly_only": bool(existing.get("readonly_only", False)),
                    }
                    hub.save_routing(routing)
                    # 清掉该角色旧的本机覆盖，使公共配置立刻生效
                    override = hub.load_local_override()
                    overrides = dict(override.get("role_prefer_overrides") or {})
                    overrides.pop(role_id, None)
                    override["role_prefer_overrides"] = overrides
                    hub.save_local_override(override)
                self._send_json(200, _build_full_state(body.get("host")))
                return

            if path == "/api/dispatch":
                role = str(body.get("role") or "").strip()
                prompt = str(body.get("prompt") or "").strip()
                host_val = body.get("host")
                forced_agent = str(body.get("forced_agent") or "").strip() or None
                dry_run = bool(body.get("dry_run", True))
                if not role or not prompt:
                    self._send_json(400, {"ok": False, "error": "角色和任务说明不能为空"})
                    return
                _, result = hub.execute_dispatch(
                    role=role,
                    prompt=prompt,
                    host=host_val,
                    forced_agent=forced_agent,
                    dry_run=dry_run,
                )
                self._send_json(200, {"ok": True, "dispatch_result": result, "runs": hub.list_recent_runs(25)})
                return

            if path == "/api/handoff":
                note = str(body.get("note") or "").strip()
                if not note:
                    self._send_json(400, {"ok": False, "error": "交接说明不能为空"})
                    return
                res = hub.write_handoff(note=note, host=body.get("host"))
                self._send_json(200, {"ok": True, "handoff_result": res})
                return

            if path == "/api/quota/level":
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                    return
                agent_id = str(body.get("agent") or "").strip()
                level = str(body.get("level") or "").strip().lower()
                registry = hub.load_registry()
                known_agents = registry.get("agents") or {}
                if not agent_id or agent_id not in known_agents:
                    self._send_json(400, {"ok": False, "error": f"未知 agent: {agent_id or '(空)'}"})
                    return
                if level not in _VALID_QUOTA_LEVELS:
                    self._send_json(
                        400,
                        {"ok": False, "error": f"非法 level: {level or '(空)'}，仅支持 green/yellow/red"},
                    )
                    return
                with _OVERRIDE_LOCK:
                    override = _read_local_override_raw()
                    levels_map = override.get("quota_levels")
                    if not isinstance(levels_map, dict):
                        levels_map = {}
                    else:
                        levels_map = dict(levels_map)
                    levels_map[agent_id] = level
                    override["quota_levels"] = levels_map
                    _write_local_override_atomic(override)
                self._send_json(200, _build_quota_state())
                return

            if path == "/api/quota/clear-cooldown":
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                    return
                agent_id = str(body.get("agent") or "").strip()
                registry = hub.load_registry()
                known_agents = registry.get("agents") or {}
                if not agent_id or agent_id not in known_agents:
                    self._send_json(400, {"ok": False, "error": f"未知 agent: {agent_id or '(空)'}"})
                    return
                with _OVERRIDE_LOCK:
                    override = _read_local_override_raw()
                    cooldowns_map = override.get("cooldowns")
                    if not isinstance(cooldowns_map, dict):
                        cooldowns_map = {}
                    else:
                        cooldowns_map = dict(cooldowns_map)
                    cooldowns_map[agent_id] = 0
                    override["cooldowns"] = cooldowns_map
                    _write_local_override_atomic(override)
                self._send_json(200, _build_quota_state())
                return

            if path == "/api/usage/threshold":
                if not isinstance(body, dict):
                    self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                    return
                if "antigravity_5h_tokens" not in body or body.get("antigravity_5h_tokens") is None:
                    self._send_json(400, {"ok": False, "error": "缺少 antigravity_5h_tokens 字段"})
                    return
                raw_threshold = body.get("antigravity_5h_tokens")
                if not isinstance(raw_threshold, int) or isinstance(raw_threshold, bool):
                    self._send_json(400, {"ok": False, "error": "antigravity_5h_tokens 必须为非负整数"})
                    return
                if raw_threshold < 0:
                    self._send_json(400, {"ok": False, "error": "antigravity_5h_tokens 不能为负数"})
                    return
                with _OVERRIDE_LOCK:
                    override = _read_local_override_raw()
                    thresholds_map = override.get("quota_thresholds")
                    if not isinstance(thresholds_map, dict):
                        thresholds_map = {}
                    else:
                        thresholds_map = dict(thresholds_map)
                    thresholds_map["antigravity_5h_tokens"] = raw_threshold
                    override["quota_thresholds"] = thresholds_map
                    _write_local_override_atomic(override)
                self._send_json(200, _build_usage_state())
                return

            self._send_json(404, {"ok": False, "error": f"未知接口: {path}"})
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})


def main() -> int:
    parser = argparse.ArgumentParser(description=".agent-hub 本地可视化中控服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8200, help="监听端口（默认 8200）")
    args = parser.parse_args()

    httpd = ThreadingHTTPServer((args.host, args.port), HubUIHandler)
    print(f"Agent Hub 中控面板已启动: http://{args.host}:{args.port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nAgent Hub 中控面板已停止。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
