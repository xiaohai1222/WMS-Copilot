#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 去中心化多智能体中控核心 & CLI（纯 Python 标准库，零 pip 依赖）

支持能力：
  - probe    : 自动探测本机已安装且可用的 Agent CLI（支持默认主体与禁用开关）
  - plan     : 计算当前电脑各角色（backend/frontend/reviewer 等）的实际路由与降级方案
  - config   : 查看或修改本机覆盖配置（默认主体、开关禁用、各 Agent 能干啥、角色优先级）
  - dispatch : 按角色路由调用外部 Agent CLI 执行任务，落盘日志并返回结构化 JSON
  - handoff  : 生成跨电脑交接摘要（.agent-hub/HANDOFF.md），配合 Git 实现公司/家里无缝衔接
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any


HUB_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = HUB_DIR.parent
REGISTRY_PATH = HUB_DIR / "registry.json"
ROUTING_PATH = HUB_DIR / "routing.json"
LOCAL_OVERRIDE_PATH = HUB_DIR / "local.override.json"
HANDOFF_PATH = HUB_DIR / "HANDOFF.md"
RUNS_DIR = HUB_DIR / "runs"
LIVE_LOG_PATH = RUNS_DIR / "live.log"
ACTIVE_RUN_PATH = RUNS_DIR / "active_run.json"


def _load_json(path: Path, default: dict[str, Any] | None = None) -> dict[str, Any]:
    if not path.exists():
        return dict(default or {})
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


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
        "role_prefer_overrides": {},
        "custom_binaries": {},
    }
    raw = _load_json(LOCAL_OVERRIDE_PATH, {})
    base.update(raw)
    return base


def save_local_override(data: dict[str, Any]) -> None:
    _save_json(LOCAL_OVERRIDE_PATH, data)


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

    results: dict[str, Any] = {}
    for agent_id, spec in (registry.get("agents") or {}).items():
        cli_bin = _find_binary(spec.get("detect_commands") or [], custom_bins.get(agent_id))
        gui_bin = _find_binary(spec.get("gui_fallback_commands") or [])
        is_host = agent_id == active_host
        is_disabled = agent_id in disabled
        eff_caps = list(cap_overrides.get(agent_id, spec.get("capabilities") or []))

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


def _build_scoped_prompt(role_id: str, scope: list[str], raw_prompt: str) -> str:
    scope_text = ", ".join(scope) if scope else "遵循项目约定"
    return (
        f"[Agent Hub 自动派单约束]\n"
        f"- 分配角色: {role_id}\n"
        f"- 允许修改的目录边界（严禁越界）: {scope_text}\n"
        f"- 禁止修改 docs/02_AI执行大纲与阶段任务清单.md（由总控统一回写）\n"
        f"- 请使用简体中文汇报完成内容、修改文件列表及实测结果。\n\n"
        f"[具体任务]\n{raw_prompt.strip()}\n"
    )


def execute_dispatch(
    role: str,
    prompt: str,
    host: str | None = None,
    forced_agent: str | None = None,
    timeout: int | None = None,
    dry_run: bool = False,
) -> tuple[int, dict[str, Any]]:
    registry = load_registry()
    routing = load_routing()
    active_host = resolve_host(host)
    plan = compute_plan(host=active_host)

    role_plan = plan["assignments"].get(role)
    if not role_plan:
        return 2, {"ok": False, "error": f"未知角色: {role}"}

    target_agent = forced_agent or role_plan["assigned_to"]
    probe = probe_agents(host=active_host)["agents"]
    final_prompt = _build_scoped_prompt(role, role_plan["scope"], prompt)

    if target_agent == active_host or target_agent == "self":
        return 0, {
            "ok": True,
            "mode": "host_self",
            "role": role,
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
            "requested_agent": target_agent,
            "reason": agent_info["reason"] if agent_info else "未注册该智能体",
            "message": f"目标智能体 [{target_agent}] 当前不可自动派单，已降级由总控主体 [{active_host}] 兜底。",
            "scoped_prompt": final_prompt,
        }

    cmd_template = agent_spec["dispatch_cmd"]
    binary_path = agent_info["binary"]
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = RUNS_DIR / f"{ts}_{role}_{target_agent}.log"
    prompt_path = RUNS_DIR / f"{ts}_{role}_{target_agent}.prompt.md"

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
            "assigned_to": target_agent,
            "command_preview": [c if len(c) < 160 else c[:160] + "...<truncated>" for c in cmd],
            "stdin_prompt": use_stdin_prompt,
            "timeout_seconds": eff_timeout,
            "scoped_prompt": final_prompt,
        }

    started = time.time()
    started_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    header = (
        f"\n==================== [{started_str}] 开始派单 ====================\n"
        f"角色: {role} | 执行 Agent: {target_agent} | 日志: {log_path.name}\n"
        f"================================================================\n"
    )
    _save_json(
        ACTIVE_RUN_PATH,
        {
            "status": "running",
            "role": role,
            "agent": target_agent,
            "log_file": log_path.name,
            "started_at": started_str,
            "pid": None,
        },
    )

    output_chunks: list[str] = []
    timed_out = False
    returncode = -1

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
        with log_path.open("w", encoding="utf-8") as run_fp, LIVE_LOG_PATH.open("a", encoding="utf-8") as live_fp:
            run_fp.write(header)
            run_fp.flush()
            live_fp.write(header)
            live_fp.flush()

            proc = subprocess.Popen(cmd, **popen_kwargs)
            _save_json(
                ACTIVE_RUN_PATH,
                {
                    "status": "running",
                    "role": role,
                    "agent": target_agent,
                    "log_file": log_path.name,
                    "started_at": started_str,
                    "pid": proc.pid,
                },
            )

            if use_stdin_prompt and proc.stdin is not None:
                prompt_path.write_text(final_prompt, encoding="utf-8")
                try:
                    proc.stdin.write(final_prompt)
                    proc.stdin.close()
                except Exception:
                    pass

            def _pump_output() -> None:
                assert proc.stdout is not None
                prefix = f"[{role}->{target_agent}] "
                for line in proc.stdout:
                    output_chunks.append(line)
                    run_fp.write(line)
                    run_fp.flush()
                    live_fp.write(prefix + line)
                    live_fp.flush()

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
            live_fp.write(footer)
            live_fp.flush()
    finally:
        _save_json(
            ACTIVE_RUN_PATH,
            {
                "status": "timeout" if timed_out else ("done" if returncode == 0 else "failed"),
                "role": role,
                "agent": target_agent,
                "log_file": log_path.name,
                "started_at": started_str,
                "ended_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "returncode": returncode,
            },
        )

    full_output = "".join(output_chunks)
    if timed_out:
        return 124, {
            "ok": False,
            "mode": "dispatch_cli",
            "role": role,
            "assigned_to": target_agent,
            "error": f"执行超时（超过 {eff_timeout} 秒）",
            "duration_seconds": duration,
            "log_file": str(log_path),
            "output_tail": full_output.strip()[-2000:],
        }

    tail = full_output.strip()[-2500:]
    return (0 if returncode == 0 else returncode), {
        "ok": returncode == 0,
        "mode": "dispatch_cli",
        "role": role,
        "assigned_to": target_agent,
        "returncode": returncode,
        "duration_seconds": duration,
        "log_file": str(log_path),
        "output_tail": tail,
    }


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
        print(f"  - {aid:12s} {flag:12s} 职责:[{caps}] :: {info['reason']}")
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
