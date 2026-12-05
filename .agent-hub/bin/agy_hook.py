#!/usr/bin/env python3
"""Antigravity lifecycle hooks for .agent-hub multi-agent orchestration."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import hub  # noqa: E402

CACHE_TTL_SECONDS = 60.0
CACHE_FILE = hub.REPO_ROOT / ".agent-hub" / "runs" / ".hook_plan_cache.json"
AUDIT_LOG_FILE = hub.REPO_ROOT / ".agent-hub" / "runs" / ".hook_audit.log"
WRITE_TOOL_NAMES = {
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "create_file",
}
LOCAL_OVERRIDE_FILE = hub.REPO_ROOT / ".agent-hub" / "local.override.json"
DEFAULT_QUOTA_TOOLS = ("antigravity", "cursor", "codex", "claude")
VALID_QUOTA_LEVELS = {"green", "yellow", "red"}
MODEL_TIER_RULE = (
    "子 Agent 复杂度→模型分档铁律: "
    "low→Model=flash_lite/flash；medium→flash（或按角色路由）；high→inherit/pro。"
)
CONFIG_FILES = (
    hub.REPO_ROOT / ".agent-hub" / "registry.json",
    hub.REPO_ROOT / ".agent-hub" / "routing.json",
    LOCAL_OVERRIDE_FILE,
)


def _config_fingerprint() -> dict[str, int]:
    """Return mtime_ns fingerprint for hub config files."""
    fp: dict[str, int] = {}
    for path in CONFIG_FILES:
        try:
            fp[path.name] = path.stat().st_mtime_ns
        except OSError:
            fp[path.name] = 0
    return fp


def get_cached_plan(host: str = "antigravity", force_refresh: bool = False) -> dict[str, Any]:
    """Load cached compute_plan result when valid, otherwise recompute and cache atomically."""
    fp = _config_fingerprint()
    now = time.time()

    if not force_refresh and CACHE_FILE.exists():
        try:
            cached = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("host") == host
                and cached.get("fingerprint") == fp
                and isinstance(cached.get("cached_at"), (int, float))
                and (now - float(cached["cached_at"])) < CACHE_TTL_SECONDS
                and isinstance(cached.get("plan"), dict)
            ):
                return cached["plan"]
        except Exception:
            pass

    plan = hub.compute_plan(host=host)
    payload = {
        "host": host,
        "cached_at": now,
        "fingerprint": fp,
        "plan": plan,
    }
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hub._save_json_atomic(CACHE_FILE, payload)
    except Exception:
        pass
    return plan


def _format_assignment_summary(plan: dict[str, Any]) -> str:
    """Format compact role routing summary."""
    parts: list[str] = []
    for role_id, info in (plan.get("assignments") or {}).items():
        assigned = info.get("assigned_to", "self")
        mode = "CLI" if info.get("execution_mode") == "dispatch_cli" else "子Agent并发"
        parts.append(f"{role_id}->{assigned}({mode})")
    return ", ".join(parts)


def _read_local_override() -> dict[str, Any]:
    """Read local.override.json safely; return empty dict on missing or invalid file."""
    try:
        if not LOCAL_OVERRIDE_FILE.exists():
            return {}
        data = json.loads(LOCAL_OVERRIDE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _format_quota_summary(now: float | None = None) -> str:
    """Format compact quota level and cooldown summary from local.override.json."""
    current_ts = time.time() if now is None else float(now)
    override = _read_local_override()

    raw_levels = override.get("quota_levels")
    levels = raw_levels if isinstance(raw_levels, dict) else {}

    raw_cooldowns = override.get("cooldowns")
    cooldowns = raw_cooldowns if isinstance(raw_cooldowns, dict) else {}

    tools: list[str] = list(DEFAULT_QUOTA_TOOLS)
    for mapping in (levels, cooldowns):
        for key in mapping:
            if isinstance(key, str) and key and key not in tools:
                tools.append(key)

    parts: list[str] = []
    for tool in tools:
        raw_level = levels.get(tool)
        level = (
            raw_level.strip().lower()
            if isinstance(raw_level, str) and raw_level.strip().lower() in VALID_QUOTA_LEVELS
            else "green"
        )
        cd_val = cooldowns.get(tool)
        cd_suffix = ""
        if not isinstance(cd_val, bool):
            try:
                cd_epoch = float(cd_val)
            except (TypeError, ValueError):
                cd_epoch = 0.0
            if math.isfinite(cd_epoch) and cd_epoch > current_ts:
                rem = max(1, int(cd_epoch - current_ts))
                rem_text = f"{(rem + 59) // 60}m" if rem >= 60 else f"{rem}s"
                cd_suffix = f"(冷却中,剩{rem_text})"
        parts.append(f"{tool}={level}{cd_suffix}")

    return f"各工具当前水位: {', '.join(parts)}"


def handle_session_start(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle SessionStart: refresh routing plan and inject orchestration context."""
    plan = get_cached_plan(host="antigravity", force_refresh=True)
    machine = plan.get("machine_label", "unknown")
    online_cli = plan.get("online_cli_workers") or []
    cli_text = ", ".join(online_cli) if online_cli else "无（全部由总控子Agent兜底）"

    lines = [
        f"[.agent-hub 自动调度已激活 | 机器: {machine} | 主体: antigravity]",
        f"在线外部 CLI Workers: {cli_text}",
        "本机角色分工与目录锁:",
    ]
    for role_id, info in (plan.get("assignments") or {}).items():
        scope = ", ".join(info.get("scope") or [])
        assigned = info.get("assigned_to")
        mode = info.get("execution_mode")
        if mode == "dispatch_cli":
            how = f"必须通过 `hub.py dispatch --role {role_id}` 或 `hub.py run-plan` 派单给 `{assigned}`（主会话严禁直写）"
        else:
            how = f"由 `{assigned}` 并发拉起 `invoke_subagent` 执行（主会话严禁串行单干）"
        lines.append(f"- [{role_id}] ({scope}) -> {how}")

    lines.append(
        "执行铁律: 涉及多模块（如前后端/评测）任务时，必须在同一回合内并发派发外部 CLI 与内置子 Agent。"
    )
    lines.append(
        "产品与视觉铁律: 前端 UI 与业务回复严守「去 AI 味」红线（克制企业级 B 端质感，禁用紫蓝渐变/Emoji 堆砌/AI 套话），派单给 Cursor 时必须附带此约束。"
    )
    lines.append(MODEL_TIER_RULE)
    lines.append(_format_quota_summary())
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "\n".join(lines),
                }
            }
        ]
    }


def _to_repo_relative_posix(raw_path: str) -> str | None:
    """Convert raw file path to repo-relative POSIX path, or None if outside REPO_ROOT."""
    if not raw_path or not isinstance(raw_path, str):
        return None
    try:
        repo_root = hub.REPO_ROOT.resolve()
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = (repo_root / candidate).resolve()
        else:
            candidate = candidate.resolve()

        repo_str = os.path.normcase(str(repo_root))
        cand_str = os.path.normcase(str(candidate))
        if cand_str == repo_str:
            return "."
        prefix = repo_str.rstrip("\\/") + os.sep
        if not cand_str.startswith(prefix):
            return None
        rel = os.path.relpath(str(candidate), str(repo_root))
        return Path(rel).as_posix()
    except Exception:
        return None


def _append_audit(event: str, detail: dict[str, Any]) -> None:
    """Append compact JSON audit line without ever failing the hook."""
    try:
        AUDIT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": round(time.time(), 3), "event": event, **detail}
        with AUDIT_LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _is_subagent(payload: dict[str, Any]) -> bool:
    """Return True when the current hook invocation belongs to a child subagent."""
    conv_id = str(payload.get("conversationId") or "").strip()
    root_id = str(payload.get("rootConversationId") or "").strip()
    if conv_id and root_id:
        return conv_id != root_id
    return False


def handle_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle PreToolUse: enforce dynamic role scope locks and commander-only supervision."""
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "").strip().lower()
    if tool_name and tool_name not in WRITE_TOOL_NAMES:
        return {"decision": "allow"}

    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        return {"decision": "allow"}

    raw_path = (
        args.get("Path")
        or args.get("path")
        or args.get("TargetFile")
        or args.get("target_file")
    )
    if not raw_path:
        return {"decision": "allow"}

    rel_path = _to_repo_relative_posix(str(raw_path))
    if not rel_path or rel_path == ".":
        return {"decision": "allow"}

    is_subagent = _is_subagent(payload)
    plan = get_cached_plan(host="antigravity", force_refresh=False)
    for role_id, info in (plan.get("assignments") or {}).items():
        scope = info.get("scope") or []
        if not any(hub._patterns_overlap(rel_path, pat) for pat in scope):
            continue

        execution_mode = info.get("execution_mode")
        assigned_to = info.get("assigned_to", "external-cli")
        scope_str = ", ".join(scope)

        if execution_mode == "dispatch_cli":
            _append_audit(
                "PreToolUse",
                {
                    "tool": tool_name or "unknown",
                    "path": rel_path,
                    "role": role_id,
                    "assigned_to": assigned_to,
                    "is_subagent": is_subagent,
                    "decision": "deny",
                },
            )
            return {
                "decision": "deny",
                "reason": (
                    f"[.agent-hub 目录锁硬门禁] 文件 `{rel_path}` 属于 [{role_id}] 目录锁（{scope_str}），"
                    f"当前已路由给在线外部 Worker `{assigned_to}`。严禁直接编辑！"
                    f"请通过 `python .agent-hub/bin/hub.py dispatch --role {role_id} --host antigravity --prompt-file <file>` "
                    f"或 `python .agent-hub/bin/hub.py run-plan --plan-file <plan.json> --host antigravity` 派发执行；"
                    f"如确需本机接管，请先在 8200 看板或 `hub.py config` 禁用 `{assigned_to}` 后重试。"
                ),
            }

        if execution_mode == "host_self" and not is_subagent:
            _append_audit(
                "PreToolUse",
                {
                    "tool": tool_name or "unknown",
                    "path": rel_path,
                    "role": role_id,
                    "assigned_to": assigned_to,
                    "is_subagent": False,
                    "decision": "deny",
                },
            )
            return {
                "decision": "deny",
                "reason": (
                    f"[.agent-hub 纯指挥官硬门禁] 文件 `{rel_path}` 属于 [{role_id}] 目录锁（当前动态分配给总控主体 `{assigned_to}`）。"
                    f"主会话只负责监督与验收，严禁直接编辑业务代码！请调用 `invoke_subagent` 派发独立子 Agent 执行"
                    f"（多模块任务请同回合并发）。"
                ),
            }

    _append_audit(
        "PreToolUse",
        {
            "tool": tool_name or "unknown",
            "path": rel_path,
            "is_subagent": is_subagent,
            "decision": "allow",
        },
    )
    return {"decision": "allow"}


def handle_pre_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle PreInvocation: inject short anti-drift heartbeat on long conversations."""
    try:
        invocation_num = int(payload.get("invocationNum") or 0)
    except (TypeError, ValueError):
        invocation_num = 0
    try:
        initial_steps = int(payload.get("initialNumSteps") or 0)
    except (TypeError, ValueError):
        initial_steps = 0

    should_nudge = (invocation_num == 1 and initial_steps >= 12) or (
        invocation_num > 0 and invocation_num % 12 == 0
    )
    if not should_nudge:
        return {}

    plan = get_cached_plan(host="antigravity", force_refresh=False)
    summary = _format_assignment_summary(plan)
    lines = [
        f"[.agent-hub 防漂移心跳] 严守纯指挥官模式：多模块任务必须同回合并发派发子 Agent 与外部 CLI（{summary}），严禁串行单干。",
        MODEL_TIER_RULE,
        _format_quota_summary(),
    ]
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "\n".join(lines),
                }
            }
        ]
    }


def dispatch_event(event_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Route hook event to handler."""
    if event_name == "SessionStart":
        return handle_session_start(payload)
    if event_name == "PreToolUse":
        return handle_pre_tool_use(payload)
    if event_name == "PreInvocation":
        return handle_pre_invocation(payload)
    return {}


def main() -> int:
    parser = argparse.ArgumentParser(description="Antigravity .agent-hub lifecycle hook")
    parser.add_argument("--event", default="", help="Fallback hook event name")
    args, _ = parser.parse_known_args()

    event_name = args.event
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        raw_stdin = sys.stdin.read() if sys.stdin else ""
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        event_name = str(payload.get("hookEventName") or args.event or "")
        result = dispatch_event(event_name, payload)
    except Exception:
        result = {"decision": "allow"} if event_name == "PreToolUse" else {}

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
