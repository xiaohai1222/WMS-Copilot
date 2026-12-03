#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 去中心化多智能体中控 CLI（纯 Python 标准库，零 pip 依赖）

支持能力：
  - probe    : 自动探测本机已安装且可用的 Agent CLI（支持 --host 防套娃）
  - plan     : 计算当前电脑各角色（backend/frontend/reviewer）的实际路由与降级方案
  - config   : 查看或修改本机覆盖配置（local.override.json，自动进 .gitignore）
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


def _load_json(path: Path, default: dict[str, Any] | None = None) -> dict[str, Any]:
    if not path.exists():
        return dict(default or {})
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _load_local_override() -> dict[str, Any]:
    return _load_json(
        LOCAL_OVERRIDE_PATH,
        {
            "machine_label": os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "local-pc",
            "disabled_agents": [],
            "role_prefer_overrides": {},
            "custom_binaries": {},
        },
    )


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
    registry = _load_json(REGISTRY_PATH)
    override = _load_local_override()
    disabled = set(override.get("disabled_agents") or [])
    custom_bins = override.get("custom_binaries") or {}

    results: dict[str, Any] = {}
    for agent_id, spec in (registry.get("agents") or {}).items():
        cli_bin = _find_binary(spec.get("detect_commands") or [], custom_bins.get(agent_id))
        gui_bin = _find_binary(spec.get("gui_fallback_commands") or [])
        is_host = bool(host and agent_id == host)
        is_disabled = agent_id in disabled

        if is_disabled:
            status = "disabled"
            can_dispatch = False
            reason = "已在 local.override.json 中禁用"
        elif is_host:
            status = "active_host"
            can_dispatch = False
            reason = "当前正在担任总控（由本会话或其子 Agent 直接执行，避免套娃）"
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
            "status": status,
            "can_dispatch": can_dispatch,
            "is_host": is_host,
            "binary": cli_bin or gui_bin,
            "capabilities": spec.get("capabilities") or [],
            "reason": reason,
        }

    return {
        "machine_label": override.get("machine_label", "unknown"),
        "host": host or "unspecified",
        "repo_root": str(REPO_ROOT),
        "agents": results,
    }


def compute_plan(host: str) -> dict[str, Any]:
    routing = _load_json(ROUTING_PATH)
    override = _load_local_override()
    probe = probe_agents(host=host)
    agents = probe["agents"]
    prefer_overrides = override.get("role_prefer_overrides") or {}

    assignments: dict[str, Any] = {}
    for role_id, role_spec in (routing.get("roles") or {}).items():
        prefer_list = prefer_overrides.get(role_id) or role_spec.get("prefer") or ["self"]
        chosen_agent = "self"
        execution_mode = "host_self"
        fallback_trace: list[str] = []

        for candidate in prefer_list:
            if candidate == "self" or candidate == host:
                chosen_agent = host
                execution_mode = "host_self"
                fallback_trace.append(f"{candidate}: 命中当前总控自身")
                break
            info = agents.get(candidate)
            if not info:
                fallback_trace.append(f"{candidate}: 未在 registry.json 注册，跳过")
                continue
            if info["can_dispatch"]:
                chosen_agent = candidate
                execution_mode = "dispatch_cli"
                fallback_trace.append(f"{candidate}: CLI 在线，直接派单")
                break
            fallback_trace.append(f"{candidate}: {info['status']}（{info['reason']}），降级尝试下一候选")

        assignments[role_id] = {
            "title": role_spec.get("title", role_id),
            "scope": role_spec.get("scope") or [],
            "prefer": prefer_list,
            "assigned_to": chosen_agent,
            "execution_mode": execution_mode,
            "decision_trace": fallback_trace,
        }

    return {
        "project": routing.get("project", REPO_ROOT.name),
        "machine_label": probe["machine_label"],
        "host": host,
        "online_cli_workers": [k for k, v in agents.items() if v["can_dispatch"]],
        "assignments": assignments,
    }


def cmd_probe(args: argparse.Namespace) -> int:
    data = probe_agents(host=args.host)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(f"=== Agent Hub 本机环境探测 | 机器: {data['machine_label']} | 当前总控: {data['host']} ===")
    for aid, info in data["agents"].items():
        flag = "[可派单]" if info["can_dispatch"] else ("[当前总控]" if info["is_host"] else f"[{info['status']}]")
        print(f"  - {aid:12s} {flag:12s} {info['display_name']} :: {info['reason']}")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    plan = compute_plan(host=args.host)
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    workers = ", ".join(plan["online_cli_workers"]) if plan["online_cli_workers"] else "无（全部由当前总控兜底）"
    print(f"=== {plan['project']} 智能路由计划 | 机器: {plan['machine_label']} | 总控: {plan['host']} ===")
    print(f"可自动派单的外部 CLI Workers: {workers}\n")
    for role_id, item in plan["assignments"].items():
        mode_zh = "外部CLI自动派单" if item["execution_mode"] == "dispatch_cli" else "当前总控自身/子Agent执行"
        print(f"[{role_id}] {item['title']}")
        print(f"  -> 分配给: {item['assigned_to']} ({mode_zh})")
        print(f"  -> 目录锁: {', '.join(item['scope'])}")
        print(f"  -> 路由轨迹: {' | '.join(item['decision_trace'])}\n")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    override = _load_local_override()
    action = args.config_action

    if action == "show":
        print(json.dumps(
            {
                "local_override_path": str(LOCAL_OVERRIDE_PATH),
                "exists": LOCAL_OVERRIDE_PATH.exists(),
                "local_override": override,
            },
            ensure_ascii=False,
            indent=2,
        ))
        return 0

    if action == "set-machine":
        override["machine_label"] = args.label
        _save_json(LOCAL_OVERRIDE_PATH, override)
        print(f"已更新本机标识为: {args.label} ({LOCAL_OVERRIDE_PATH})")
        return 0

    if action == "disable":
        disabled = set(override.get("disabled_agents") or [])
        disabled.add(args.agent)
        override["disabled_agents"] = sorted(disabled)
        _save_json(LOCAL_OVERRIDE_PATH, override)
        print(f"已在本机禁用智能体: {args.agent}")
        return 0

    if action == "enable":
        disabled = set(override.get("disabled_agents") or [])
        disabled.discard(args.agent)
        override["disabled_agents"] = sorted(disabled)
        _save_json(LOCAL_OVERRIDE_PATH, override)
        print(f"已在本机恢复启用智能体: {args.agent}")
        return 0

    if action == "set-prefer":
        prefers = [x.strip() for x in args.agents.split(",") if x.strip()]
        if not prefers:
            print("错误: 候选列表不能为空", file=sys.stderr)
            return 2
        overrides = dict(override.get("role_prefer_overrides") or {})
        overrides[args.role] = prefers
        override["role_prefer_overrides"] = overrides
        _save_json(LOCAL_OVERRIDE_PATH, override)
        print(f"已在本机覆盖角色 [{args.role}] 的优先级为: {prefers}")
        return 0

    if action == "reset-prefer":
        overrides = dict(override.get("role_prefer_overrides") or {})
        overrides.pop(args.role, None)
        override["role_prefer_overrides"] = overrides
        _save_json(LOCAL_OVERRIDE_PATH, override)
        print(f"已重置角色 [{args.role}] 为仓库公共 routing.json 优先级")
        return 0

    return 1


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


def cmd_dispatch(args: argparse.Namespace) -> int:
    registry = _load_json(REGISTRY_PATH)
    routing = _load_json(ROUTING_PATH)
    plan = compute_plan(host=args.host)

    role_plan = plan["assignments"].get(args.role)
    if not role_plan:
        print(json.dumps({"ok": False, "error": f"未知角色: {args.role}"}, ensure_ascii=False))
        return 2

    target_agent = args.agent or role_plan["assigned_to"]
    probe = probe_agents(host=args.host)["agents"]

    if args.prompt_file:
        raw_prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    elif args.prompt:
        raw_prompt = args.prompt
    else:
        print(json.dumps({"ok": False, "error": "必须提供 --prompt 或 --prompt-file"}, ensure_ascii=False))
        return 2

    final_prompt = _build_scoped_prompt(args.role, role_plan["scope"], raw_prompt)

    if target_agent == args.host or target_agent == "self":
        print(json.dumps({
            "ok": True,
            "mode": "host_self",
            "role": args.role,
            "assigned_to": args.host,
            "message": "该角色已路由至当前总控自身，请由总控直接执行或委派内部子 Agent，避免外部 CLI 套娃。",
            "scoped_prompt": final_prompt,
        }, ensure_ascii=False, indent=2))
        return 0

    agent_info = probe.get(target_agent)
    agent_spec = (registry.get("agents") or {}).get(target_agent)
    if not agent_info or not agent_spec or not agent_info["can_dispatch"]:
        print(json.dumps({
            "ok": False,
            "mode": "fallback_to_host",
            "role": args.role,
            "requested_agent": target_agent,
            "reason": agent_info["reason"] if agent_info else "未注册该智能体",
            "message": "目标 CLI 当前不可用，请由总控自身降级兜底执行。",
        }, ensure_ascii=False, indent=2))
        return 0

    cmd_template = agent_spec["dispatch_cmd"]
    binary_path = agent_info["binary"]
    cmd = [
        binary_path if part == "{bin}" else (final_prompt if part == "{prompt}" else part)
        for part in cmd_template
    ]
    if cmd[0] == target_agent and binary_path:
        cmd[0] = binary_path

    timeout = args.timeout or int(routing.get("default_timeout_seconds", 600))

    if args.dry_run:
        print(json.dumps({
            "ok": True,
            "mode": "dry_run",
            "role": args.role,
            "assigned_to": target_agent,
            "command_preview": [c if len(c) < 120 else c[:120] + "...<truncated>" for c in cmd],
            "timeout_seconds": timeout,
        }, ensure_ascii=False, indent=2))
        return 0

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = RUNS_DIR / f"{ts}_{args.role}_{target_agent}.log"

    started = time.time()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        duration = round(time.time() - started, 2)
        combined = f"=== STDOUT ===\n{proc.stdout}\n=== STDERR ===\n{proc.stderr}\n"
        log_path.write_text(combined, encoding="utf-8")
        tail = proc.stdout.strip()[-2000:] if proc.stdout else proc.stderr.strip()[-1000:]
        print(json.dumps({
            "ok": proc.returncode == 0,
            "mode": "dispatch_cli",
            "role": args.role,
            "assigned_to": target_agent,
            "returncode": proc.returncode,
            "duration_seconds": duration,
            "log_file": str(log_path),
            "output_tail": tail,
        }, ensure_ascii=False, indent=2))
        return 0 if proc.returncode == 0 else proc.returncode
    except subprocess.TimeoutExpired:
        duration = round(time.time() - started, 2)
        log_path.write_text(f"TIMEOUT after {timeout}s\n", encoding="utf-8")
        print(json.dumps({
            "ok": False,
            "mode": "dispatch_cli",
            "role": args.role,
            "assigned_to": target_agent,
            "error": f"执行超时（超过 {timeout} 秒）",
            "duration_seconds": duration,
            "log_file": str(log_path),
        }, ensure_ascii=False, indent=2))
        return 124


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


def cmd_handoff(args: argparse.Namespace) -> int:
    override = _load_local_override()
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    branch = _git_output(["branch", "--show-current"]) or "unknown"
    last_commit = _git_output(["log", "-1", "--oneline"]) or "no commits"
    status_short = _git_output(["status", "--short"]) or "(工作区干净)"

    content = (
        f"# 跨电脑无缝交接快照（HANDOFF）\n\n"
        f"- **交接时间**：{now}\n"
        f"- **来源机器**：{override.get('machine_label', 'unknown')}\n"
        f"- **上一任总控**：{args.host}\n"
        f"- **Git 分支 / 最近提交**：`{branch}` / `{last_commit}`\n\n"
        f"## 交接说明（下一台电脑的任意总控直接从这里接班）\n\n"
        f"{args.note.strip()}\n\n"
        f"## 交接时工作区状态参考\n\n"
        f"```text\n{status_short}\n```\n"
    )
    HANDOFF_PATH.write_text(content, encoding="utf-8")
    print(f"已写入交接快照: {HANDOFF_PATH}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=".agent-hub 去中心化多智能体中控 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser("probe", help="探测本机所有注册的 Agent CLI 状态")
    p_probe.add_argument("--host", default=None, help="当前担任总控的工具 ID（如 antigravity/codex/claude/cursor）")
    p_probe.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_probe.set_defaults(func=cmd_probe)

    p_plan = sub.add_parser("plan", help="计算当前电脑各角色的路由与自动降级方案")
    p_plan.add_argument("--host", required=True, help="当前担任总控的工具 ID")
    p_plan.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_plan.set_defaults(func=cmd_plan)

    p_cfg = sub.add_parser("config", help="查看或修改本机个性化配置（写入 local.override.json，不进 Git）")
    cfg_sub = p_cfg.add_subparsers(dest="config_action", required=True)
    cfg_sub.add_parser("show", help="查看当前本机覆盖配置")
    p_sm = cfg_sub.add_parser("set-machine", help="设置本机标签（如 office-laptop / home-pc）")
    p_sm.add_argument("label")
    p_dis = cfg_sub.add_parser("disable", help="在本机临时禁用某个 Agent")
    p_dis.add_argument("agent")
    p_en = cfg_sub.add_parser("enable", help="在本机恢复启用某个 Agent")
    p_en.add_argument("agent")
    p_sp = cfg_sub.add_parser("set-prefer", help="覆盖本机某角色的路由优先级（逗号分隔）")
    p_sp.add_argument("role")
    p_sp.add_argument("agents")
    p_rp = cfg_sub.add_parser("reset-prefer", help="恢复某角色使用公共 routing.json 优先级")
    p_rp.add_argument("role")
    p_cfg.set_defaults(func=cmd_config)

    p_disp = sub.add_parser("dispatch", help="按路由自动调用外部 Agent CLI 执行任务")
    p_disp.add_argument("--role", required=True, help="目标角色（backend/frontend/reviewer）")
    p_disp.add_argument("--host", required=True, help="当前总控 ID")
    p_disp.add_argument("--agent", default=None, help="可选：手动强制指定某个外部 Agent")
    p_disp.add_argument("--prompt", default=None, help="任务描述文本")
    p_disp.add_argument("--prompt-file", default=None, help="从文件读取任务描述")
    p_disp.add_argument("--timeout", type=int, default=None, help="超时时间（秒）")
    p_disp.add_argument("--dry-run", action="store_true", help="仅预演命令与路由，不实际执行")
    p_disp.set_defaults(func=cmd_dispatch)

    p_ho = sub.add_parser("handoff", help="下班/换电脑前写入交接快照到 .agent-hub/HANDOFF.md")
    p_ho.add_argument("--host", default="antigravity", help="当前总控 ID")
    p_ho.add_argument("--note", required=True, help="留给下一台电脑接班总控的简短说明")
    p_ho.set_defaults(func=cmd_handoff)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
