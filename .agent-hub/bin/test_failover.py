#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 429 限流冷却与 Failover 核心链路测试（纯标准库 unittest，全隔离临时目录）
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import hub  # noqa: E402


BASE_REGISTRY = {
    "agents": {
        "antigravity": {
            "display_name": "Antigravity",
            "kind": "host_or_cli",
            "detect_commands": ["agy"],
            "dispatch_cmd": None,
            "max_concurrency": 3,
            "capabilities": ["backend", "frontend", "reviewer"],
        },
        "codex": {
            "display_name": "Codex CLI",
            "kind": "cli",
            "detect_commands": ["codex"],
            "stdin_prompt": False,
            "dispatch_cmd": ["{bin}", "-c", "print('codex ok')"],
            "max_concurrency": 2,
            "capabilities": ["backend", "reviewer"],
        },
        "claude": {
            "display_name": "Claude CLI",
            "kind": "cli",
            "detect_commands": ["claude"],
            "stdin_prompt": False,
            "dispatch_cmd": ["{bin}", "-c", "print('claude ok')"],
            "max_concurrency": 2,
            "capabilities": ["backend", "frontend", "reviewer"],
        },
        "cursor": {
            "display_name": "Cursor CLI",
            "kind": "cli",
            "detect_commands": ["cursor-agent"],
            "stdin_prompt": False,
            "dispatch_cmd": ["{bin}", "-c", "print('cursor ok')"],
            "max_concurrency": 2,
            "capabilities": ["frontend"],
        },
    }
}

BASE_ROUTING = {
    "project": "WMS-Copilot-Failover-Test",
    "default_timeout_seconds": 30,
    "roles": {
        "backend": {
            "title": "后端开发",
            "prefer": ["antigravity", "claude", "codex", "self"],
            "scope": ["apps/agent/**"],
        },
        "frontend": {
            "title": "前端开发",
            "prefer": ["cursor", "claude", "antigravity", "self"],
            "scope": ["apps/web/**"],
        },
        "reviewer": {
            "title": "独立质检",
            "prefer": ["codex", "claude", "antigravity", "self"],
            "scope": ["evals/**", "docs/review_*.md"],
        },
    },
}


class FailoverTestBase(unittest.TestCase):
    """隔离临时 registry / routing / local.override.json / runs 目录，严禁污染真实配置。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.runs_dir = self.tmp_dir / "runs"
        self.registry_path = self.tmp_dir / "registry.json"
        self.routing_path = self.tmp_dir / "routing.json"
        self.override_path = self.tmp_dir / "local.override.json"
        self.active_run_path = self.runs_dir / "active_run.json"
        self.active_runs_path = self.runs_dir / "active_runs.json"
        self.live_log_path = self.runs_dir / "live.log"

        self.registry_path.write_text(json.dumps(BASE_REGISTRY, ensure_ascii=False, indent=2), encoding="utf-8")
        self.routing_path.write_text(json.dumps(BASE_ROUTING, ensure_ascii=False, indent=2), encoding="utf-8")
        self.override_path.write_text(
            json.dumps(
                {
                    "machine_label": "TEST-ISOLATED",
                    "default_host": "antigravity",
                    "disabled_agents": [],
                    "quota_levels": {},
                    "cooldowns": {},
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        self._patches = [
            mock.patch.object(hub, "HUB_DIR", self.tmp_dir),
            mock.patch.object(hub, "REGISTRY_PATH", self.registry_path),
            mock.patch.object(hub, "ROUTING_PATH", self.routing_path),
            mock.patch.object(hub, "LOCAL_OVERRIDE_PATH", self.override_path),
            mock.patch.object(hub, "RUNS_DIR", self.runs_dir),
            mock.patch.object(hub, "ACTIVE_RUN_PATH", self.active_run_path),
            mock.patch.object(hub, "ACTIVE_RUNS_PATH", self.active_runs_path),
            mock.patch.object(hub, "LIVE_LOG_PATH", self.live_log_path),
            mock.patch.object(hub, "_git_status_files", return_value=set()),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _mock_binaries(self, commands: dict[str, str]):
        def fake_find(cmd_list: list[str], custom_bin: str | None = None) -> str | None:
            for c in cmd_list:
                if c in commands:
                    return commands[c]
            return None

        return mock.patch.object(hub, "_find_binary", side_effect=fake_find)

    def _configure_agent_scripts(self, scripts: dict[str, str]) -> None:
        reg = json.loads(self.registry_path.read_text(encoding="utf-8"))
        for agent_id, py_code in scripts.items():
            reg["agents"][agent_id]["stdin_prompt"] = False
            reg["agents"][agent_id]["dispatch_cmd"] = ["{bin}", "-c", py_code]
        self.registry_path.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")


class TestRateLimitFailoverE2E(FailoverTestBase):
    """端到端验证 429 限流冷却与 Failover 切换。"""

    def test_429_triggers_cooldown_and_failover_to_next_agent(self) -> None:
        """首选 CLI 返回 429 Too Many Requests -> 写入冷却并自动 Failover 到下一可用 CLI 成功。"""
        self._configure_agent_scripts(
            {
                "codex": "import sys; sys.stderr.write('HTTP 429 Too Many Requests\\n'); sys.exit(1)",
                "claude": "import sys; sys.stdout.write('claude review passed\\n'); sys.exit(0)",
            }
        )
        plan_spec = {
            "plan_id": "plan_e2e_429_failover",
            "name": "429 自动故障转移测试",
            "failover": True,
            "tasks": [
                {
                    "id": "t_review",
                    "title": "运行端到端审查",
                    "capability": "reviewer",
                    "owned_files": ["evals/check_failover.py"],
                    "prompt": "检查评测脚本",
                }
            ],
        }

        with self._mock_binaries({"codex": sys.executable, "claude": sys.executable}):
            code, res = hub.run_plan(plan_spec, host="antigravity", dry_run=False)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        task_res = res["waves"][0]["tasks"][0]
        self.assertEqual(task_res["assigned_to"], "codex")
        self.assertEqual(task_res["final_agent"], "claude")
        self.assertEqual(task_res["status"], "done")
        self.assertEqual(len(task_res["failover_history"]), 1)
        self.assertEqual(task_res["failover_history"][0]["agent"], "codex")
        self.assertEqual(task_res["failover_history"][0]["returncode"], 1)
        self.assertIn("429", task_res["failover_history"][0]["error"])

        self.assertTrue(hub.is_in_cooldown("codex"))
        self.assertAlmostEqual(
            hub.get_cooldown_until("codex") - time.time(),
            hub.DEFAULT_COOLDOWN_SECONDS,
            delta=30,
        )
        saved_override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertGreater(float(saved_override["cooldowns"]["codex"]), time.time())
        self.assertFalse(hub.is_in_cooldown("claude"))

        with self._mock_binaries({"codex": sys.executable, "claude": sys.executable}):
            next_sched = hub.schedule_plan(plan_spec, host="antigravity")
        self.assertTrue(next_sched["ok"])
        next_task = next_sched["waves"][0]["tasks"][0]
        self.assertEqual(next_task["assigned_to"], "claude")
        self.assertNotIn("codex", next_task["candidate_pool"])


class TestCodexWindowsShellGuard(unittest.TestCase):
    """校验 Windows Codex 派单配置与终端受阻假成功识别。"""

    def test_codex_windows_shell_fallback_guard(self) -> None:
        registry_path = Path(__file__).resolve().parents[1] / "registry.json"
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        cmd = registry["agents"]["codex"]["dispatch_cmd"]
        self.assertIn("-s", cmd)
        self.assertIn("workspace-write", cmd)
        self.assertNotIn("danger-full-access", cmd)
        self.assertIn("notify=[]", cmd)
        self.assertIn("--ephemeral", cmd)

        blocked = (
            "任务受阻，未修改任何文件。PowerShell 和 cmd.exe 的最小探测与源码读取均未返回，"
            "无法核对现有原子写入和 HTTP 处理方式。"
        )
        self.assertTrue(hub._codex_shell_blocked(blocked))
        self.assertFalse(
            hub._codex_shell_blocked("codex\n我会按 Worker 派单范围检查现有 CLI 和 HTTP 实现。\ntokens used\n123")
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
