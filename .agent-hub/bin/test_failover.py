#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 429 限流冷却与 Failover 端到端链路测试（纯标准库 unittest，全隔离临时目录）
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
    """端到端验证 run_plan -> execute_dispatch -> 429 冷却写入 -> Failover -> host 兜底。"""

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

        # (2) run_plan 自动 Failover 到下一个可用 agent (claude) 并成功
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

        # (1) 首选 agent (codex) 被写入冷却并落盘到临时 local.override.json
        self.assertTrue(hub.is_in_cooldown("codex"))
        self.assertAlmostEqual(
            hub.get_cooldown_until("codex") - time.time(),
            hub.DEFAULT_COOLDOWN_SECONDS,
            delta=30,
        )
        saved_override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertGreater(float(saved_override["cooldowns"]["codex"]), time.time())
        self.assertFalse(hub.is_in_cooldown("claude"))

        # 冷却期内再次调度时应跳过 codex，直接选 claude
        with self._mock_binaries({"codex": sys.executable, "claude": sys.executable}):
            next_sched = hub.schedule_plan(plan_spec, host="antigravity")
        self.assertTrue(next_sched["ok"])
        next_task = next_sched["waves"][0]["tasks"][0]
        self.assertEqual(next_task["assigned_to"], "claude")
        self.assertNotIn("codex", next_task["candidate_pool"])

    def test_all_candidates_rate_limited_fallbacks_to_host(self) -> None:
        """全部外部 CLI 候选均返回 429 -> 全部进入冷却并降级给总控 host（fallback_to_host / pending_host）。"""
        self._configure_agent_scripts(
            {
                "codex": "import sys; sys.stderr.write('429 Too Many Requests from codex\\n'); sys.exit(1)",
                "claude": "import sys; sys.stderr.write('429 Too Many Requests from claude\\n'); sys.exit(1)",
            }
        )
        plan_spec = {
            "plan_id": "plan_e2e_all_429",
            "name": "全员限流降级总控测试",
            "failover": True,
            "tasks": [
                {
                    "id": "t_all_429",
                    "title": "全限流审查任务",
                    "capability": "reviewer",
                    "owned_files": ["evals/all_429.py"],
                    "prompt": "执行全部限流兜底验证",
                }
            ],
        }

        with self._mock_binaries({"codex": sys.executable, "claude": sys.executable}):
            code, res = hub.run_plan(plan_spec, host="antigravity", dry_run=False)

        # (3) 全部 CLI 限流失败 -> 降级给总控主体 antigravity
        self.assertEqual(code, 1)
        self.assertFalse(res["ok"])
        self.assertTrue(hub.is_in_cooldown("codex"))
        self.assertTrue(hub.is_in_cooldown("claude"))

        task_res = res["waves"][0]["tasks"][0]
        self.assertEqual(task_res["status"], "fallback_to_host")
        self.assertEqual(task_res["final_agent"], "antigravity")
        self.assertEqual([h["agent"] for h in task_res["failover_history"]], ["codex", "claude"])

        pending_by_id = {item["id"]: item for item in res["pending_host_tasks"]}
        self.assertIn("t_all_429", pending_by_id)
        self.assertEqual(pending_by_id["t_all_429"]["status"], "fallback_to_host")
        self.assertEqual(pending_by_id["t_all_429"]["assigned_to"], "antigravity")
        self.assertIn("evals/all_429.py", pending_by_id["t_all_429"]["scoped_prompt"])

        active_runs = hub.load_active_runs(limit=20)["runs"]
        fallback_runs = [r for r in active_runs if r.get("task_id") == "t_all_429"]
        self.assertTrue(any(r.get("status") == "fallback_to_host" and r.get("agent") == "antigravity" for r in fallback_runs))

        # 随后在全部 CLI 均处于冷却期内再次运行 run_plan，应直接调度为 host_self -> pending_host
        with self._mock_binaries({"codex": sys.executable, "claude": sys.executable}):
            code2, res2 = hub.run_plan(plan_spec, host="antigravity", dry_run=False)
        self.assertEqual(code2, 0)
        self.assertTrue(res2["ok"])
        task_res2 = res2["waves"][0]["tasks"][0]
        self.assertEqual(task_res2["execution_mode"], "host_self")
        self.assertEqual(task_res2["status"], "pending_host")
        self.assertEqual(task_res2["assigned_to"], "antigravity")
        self.assertEqual(res2["pending_host_tasks"][0]["status"], "pending_host")

    def test_plain_quota_word_failure_does_not_trigger_cooldown(self) -> None:
        """仅含单词 quota 的普通失败不触发冷却，但 run_plan 仍正常 Failover。"""
        self._configure_agent_scripts(
            {
                "codex": "import sys; sys.stderr.write('error: invalid quota setting in payload\\n'); sys.exit(2)",
                "claude": "import sys; sys.stdout.write('claude fallback ok\\n'); sys.exit(0)",
            }
        )
        plan_spec = {
            "plan_id": "plan_e2e_plain_quota",
            "name": "普通 quota 报错不触发冷却测试",
            "failover": True,
            "tasks": [
                {
                    "id": "t_plain_quota",
                    "title": "验证普通 quota 错误不冷却",
                    "capability": "reviewer",
                    "owned_files": ["evals/plain_quota.py"],
                    "prompt": "测试普通 quota 字样报错",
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
        self.assertEqual(task_res["failover_history"][0]["returncode"], 2)

        # (4) 仅含单词 quota 不得写入冷却
        self.assertFalse(hub.is_in_cooldown("codex"))
        self.assertEqual(hub.get_cooldown_until("codex"), 0.0)
        saved_override = json.loads(self.override_path.read_text(encoding="utf-8"))
        self.assertEqual(float((saved_override.get("cooldowns") or {}).get("codex") or 0.0), 0.0)

        # 下次调度时 codex 依然可用，不会被误剔除
        with self._mock_binaries({"codex": sys.executable, "claude": sys.executable}):
            next_sched = hub.schedule_plan(plan_spec, host="antigravity")
        self.assertEqual(next_sched["waves"][0]["tasks"][0]["assigned_to"], "codex")


class TestCodexWindowsShellGuard(unittest.TestCase):
    """校验 Windows Codex 派单配置与终端受阻假成功识别。"""

    def test_registry_codex_dispatch_cmd_uses_full_access_ephemeral(self) -> None:
        registry_path = Path(__file__).resolve().parents[1] / "registry.json"
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        cmd = registry["agents"]["codex"]["dispatch_cmd"]
        self.assertIn("-s", cmd)
        self.assertIn("danger-full-access", cmd)
        self.assertIn("notify=[]", cmd)
        self.assertIn("--ephemeral", cmd)

    def test_codex_shell_blocked_detects_stalled_terminal_copy(self) -> None:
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
