#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 动态 DAG 并发调度内核单元测试（纯 Python 标准库 unittest，零外部依赖）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import io
from pathlib import Path
from typing import Any
from unittest import mock

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import hub  # noqa: E402


DEFAULT_REGISTRY = {
    "agents": {
        "antigravity": {
            "weight": 20,
            "display_name": "Antigravity",
            "kind": "host_or_cli",
            "detect_commands": ["agy"],
            "dispatch_cmd": None,
            "max_concurrency": 3,
            "capabilities": ["backend", "frontend", "reviewer"],
        },
        "codex": {
            "weight": 40,
            "display_name": "Codex CLI",
            "kind": "cli",
            "detect_commands": ["codex"],
            "stdin_prompt": True,
            "dispatch_cmd": ["codex", "exec", "-"],
            "max_concurrency": 2,
            "capabilities": ["backend", "reviewer"],
        },
        "claude": {
            "weight": 30,
            "display_name": "Claude CLI",
            "kind": "cli",
            "detect_commands": ["claude"],
            "dispatch_cmd": ["claude", "-p", "{prompt}"],
            "max_concurrency": 2,
            "capabilities": ["backend", "frontend", "reviewer"],
        },
        "cursor": {
            "weight": 40,
            "display_name": "Cursor CLI",
            "kind": "cli",
            "detect_commands": ["cursor-agent"],
            "dispatch_cmd": ["{bin}", "-p", "{prompt}"],
            "max_concurrency": 2,
            "capabilities": ["frontend"],
        },
    }
}

DEFAULT_ROUTING = {
    "project": "WMS-Copilot-Test",
    "default_timeout_seconds": 60,
    "roles": {
        "backend": {
            "title": "后端开发",
            "prefer": ["antigravity", "claude", "codex", "self"],
            "scope": ["apps/agent/**", "apps/mcp-server/**"],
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

class HubSchedulerTestBase(unittest.TestCase):
    """隔离临时配置目录与运行目录，确保测试完全不污染真实仓库。"""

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

        self.registry_path.write_text(json.dumps(DEFAULT_REGISTRY, ensure_ascii=False, indent=2), encoding="utf-8")
        self.routing_path.write_text(json.dumps(DEFAULT_ROUTING, ensure_ascii=False, indent=2), encoding="utf-8")

        self._patches = [
            mock.patch.object(hub, "HUB_DIR", self.tmp_dir),
            mock.patch.object(hub, "REGISTRY_PATH", self.registry_path),
            mock.patch.object(hub, "ROUTING_PATH", self.routing_path),
            mock.patch.object(hub, "LOCAL_OVERRIDE_PATH", self.override_path),
            mock.patch.object(hub, "RUNS_DIR", self.runs_dir),
            mock.patch.object(hub, "ACTIVE_RUN_PATH", self.active_run_path),
            mock.patch.object(hub, "ACTIVE_RUNS_PATH", self.active_runs_path),
            mock.patch.object(hub, "LIVE_LOG_PATH", self.live_log_path),
        ]
        for p in self._patches:
            p.start()
        hub.clear_usage_cache()

    def tearDown(self) -> None:
        hub.clear_usage_cache()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _mock_binaries(self, available: dict[str, str]):
        def fake_find(commands: list[str], custom_bin: str | None = None) -> str | None:
            for c in commands:
                if c in available:
                    return available[c]
            return None

        return mock.patch.object(hub, "_find_binary", side_effect=fake_find)


class TestFileLeases(HubSchedulerTestBase):
    def test_disjoint_runs_and_wait_timeout(self) -> None:
        first = hub.acquire_file_lock("first", "tooling", "codex", ["scripts/a.py"])
        self.assertTrue(first["ok"])
        second = hub.acquire_file_lock("second", "tooling", "claude", ["scripts/b.py"])
        self.assertTrue(second["ok"])
        self.assertEqual(second["blocked_files"], ["scripts/a.py"])

        with mock.patch.object(hub.time, "sleep", wraps=time.sleep) as sleep:
            result = hub.acquire_file_lock(
                "third", "tooling", "cursor", ["scripts/a.py"], wait_timeout=0.2, poll_interval=0.02
            )
        sleep.assert_called()
        self.assertEqual(result["error_code"], "LOCK_CONFLICT")
        self.assertEqual(result["conflicts"], ["first"])
        runs = {run["run_id"]: run for run in hub.load_active_runs()["runs"]}
        self.assertEqual(runs["third"]["status"], "failed")
        self.assertEqual(runs["third"]["blocked_by"], [])
        self.assertEqual(runs["first"]["workspace_mode"], "shared")

    def test_waiter_takes_lock_after_release(self) -> None:
        hub.acquire_file_lock("owner", "tooling", "codex", ["scripts/a.py"])
        result = {}
        waiter = threading.Thread(target=lambda: result.update(hub.acquire_file_lock(
            "waiter", "tooling", "claude", ["scripts/a.py"], wait_timeout=1.0, poll_interval=0.01
        )))
        waiter.start()
        try:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                waiting = [run for run in hub.load_active_runs()["runs"]
                           if run["run_id"] == "waiter"]
                if waiting:
                    break
                time.sleep(0.01)
            self.assertEqual(waiting[0]["status"], "waiting_lock")
            self.assertEqual(waiting[0]["blocked_by"], ["owner"])
            self.assertTrue(hub.force_release_lock("owner"))
            self.assertFalse(hub.force_release_lock("owner"))
        finally:
            waiter.join(timeout=1.5)
        self.assertTrue(result["ok"])

    def test_reap_dead_and_expired_runs_before_acquisition(self) -> None:
        with mock.patch.object(hub, "_is_pid_alive", side_effect=lambda pid: pid != 101):
            hub._upsert_active_run({
                "run_id": "dead", "status": "running", "pid": 101,
                "heartbeat_ts": time.time(), "lock_scope": ["scripts/a.py"],
            })
            hub._upsert_active_run({
                "run_id": "expired", "status": "waiting_lock", "pid": 102,
                "heartbeat_ts": time.time() - 61, "blocked_by": ["dead"],
            })
            result = hub.acquire_file_lock("fresh", "tooling", "codex", ["scripts/a.py"])
        self.assertTrue(result["ok"])
        runs = {run["run_id"]: run for run in hub.load_active_runs()["runs"]}
        self.assertEqual(runs["dead"]["status"], "abandoned")
        self.assertEqual(runs["expired"]["status"], "abandoned")
        self.assertEqual(runs["expired"]["blocked_by"], [])

    def test_wait_cycle_is_rejected(self) -> None:
        hub.acquire_file_lock("owner", "tooling", "codex", ["scripts/a.py"])
        hub._upsert_active_run({"run_id": "owner", "blocked_by": ["waiter"]})
        result = hub.acquire_file_lock("waiter", "tooling", "claude", ["scripts/a.py"])
        self.assertEqual(result["error_code"], "LOCK_DEADLOCK")
        self.assertEqual(result["conflicts"], ["owner"])


class TestConcurrencyAndProbe(HubSchedulerTestBase):
    """① 并发槽位读取、覆盖、clamp 校验与活跃槽位统计。"""

    def test_default_concurrency_override_clamp_and_active_slots(self) -> None:
        with self._mock_binaries({"codex": "/usr/bin/codex", "cursor-agent": "/usr/bin/cursor-agent"}):
            # 预先登记 1 个 codex running 和 1 个已结束 done 任务
            hub._upsert_active_run(
                {"run_id": "r1", "agent": "codex", "status": "running", "started_at": "2026-12-04 10:00:00", "started_ts": 100.0}
            )
            hub._upsert_active_run(
                {"run_id": "r2", "agent": "codex", "status": "done", "started_at": "2026-12-04 09:59:00", "started_ts": 99.0}
            )

            probe = hub.probe_agents(host="antigravity")
            agents = probe["agents"]
            self.assertEqual(agents["antigravity"]["max_concurrency"], 3)
            self.assertEqual(agents["antigravity"]["default_max_concurrency"], 3)
            self.assertEqual(agents["codex"]["max_concurrency"], 2)
            self.assertEqual(agents["codex"]["active_slots"], 1)
            self.assertEqual(agents["cursor"]["max_concurrency"], 2)

            # 通过 CLI 设置并发上限
            parser = hub.build_parser()
            args = parser.parse_args(["config", "set-concurrency", "cursor", "5"])
            self.assertEqual(args.func(args), 0)

            probe2 = hub.probe_agents(host="antigravity")
            self.assertEqual(probe2["agents"]["cursor"]["max_concurrency"], 5)
            self.assertEqual(probe2["agents"]["cursor"]["default_max_concurrency"], 2)

            # 越界 CLI 参数拦截（<1 或 >8）
            bad_args = parser.parse_args(["config", "set-concurrency", "cursor", "9"])
            self.assertNotEqual(bad_args.func(bad_args), 0)

            # 直接写越界值到 local.override.json 时，probe 仍会 clamp 到 [1, 8]
            ov = hub.load_local_override()
            ov["agent_concurrency_overrides"]["codex"] = 99
            ov["agent_concurrency_overrides"]["claude"] = 0
            hub.save_local_override(ov)
            probe3 = hub.probe_agents(host="antigravity")
            self.assertEqual(probe3["agents"]["codex"]["max_concurrency"], 8)
            self.assertEqual(probe3["agents"]["claude"]["max_concurrency"], 1)


class TestDynamicCapabilityRoutingAndLoadBalancing(HubSchedulerTestBase):
    """② 动态能力路由（Cursor 勾上 backend 后与 Antigravity / Codex 负载均衡）。"""

    def test_cursor_enabled_for_backend_receives_overflow_tasks(self) -> None:
        hub.set_external_first(False)
        # 模拟本机：host=antigravity，在线外部 CLI=codex + cursor（claude 未装）
        # 并通过 local.override.json 给 cursor 勾上 backend 能力、调整槽位上限验证溢出
        ov = hub.load_local_override()
        ov["agent_capabilities_overrides"] = {"cursor": ["frontend", "backend"]}
        ov["agent_concurrency_overrides"] = {"antigravity": 2, "codex": 2, "cursor": 2}
        hub.save_local_override(ov)

        plan_spec = {
            "plan_id": "plan_dyn_lb",
            "name": "后端多模块并发",
            "tasks": [
                {"id": f"t{i}", "title": f"后端模块 {i}", "capability": "backend", "owned_files": [f"apps/agent/mod_{i}.py"]}
                for i in range(1, 8)  # 7 个无冲突后端任务，总槽位 2+2+2=6，第 7 个触发全满按最低负载比分配
            ],
        }

        with self._mock_binaries({"codex": "/bin/codex", "cursor-agent": "/bin/cursor-agent"}):
            res = hub.schedule_plan(plan_spec, host="antigravity")

        self.assertTrue(res["ok"])
        self.assertEqual(len(res["waves"]), 1)
        tasks = res["waves"][0]["tasks"]
        assigned_seq = [t["assigned_to"] for t in tasks]

        # Codex 与 Cursor 同分，按 prefer 顺序分配；总控接手溢出任务。
        self.assertEqual(
            assigned_seq,
            ["codex", "codex", "cursor", "cursor", "antigravity", "antigravity", "codex"],
        )
        # 检查 execution_mode 与 fallback_candidates
        t5 = tasks[2]
        self.assertEqual(t5["assigned_to"], "cursor")
        self.assertEqual(t5["execution_mode"], "dispatch_cli")
        self.assertIn("codex", t5["fallback_candidates"])
        self.assertIn("antigravity", t5["fallback_candidates"])

        # 检查负载均衡汇总
        summary = res["agent_load_summary"]
        self.assertEqual(summary["antigravity"]["assigned"], 2)
        self.assertEqual(summary["codex"]["assigned"], 3)
        self.assertEqual(summary["cursor"]["assigned"], 2)


class TestFileOverlapAutoSerialization(HubSchedulerTestBase):
    """③ 文件级互斥检查与同波次重叠自动串行保护。"""

    def test_files_overlap_patterns(self) -> None:
        self.assertTrue(hub._files_overlap(["apps/agent/a.py"], ["./apps\\agent\\a.py"]))
        self.assertEqual(hub._files_overlap(["apps/agent/a.py"], ["apps/agent/b.py"]), [])
        self.assertTrue(hub._files_overlap(["apps/agent/**"], ["apps/agent/sub/a.py"]))
        self.assertTrue(hub._files_overlap(["apps/agent/"], ["apps/agent/a.py"]))
        self.assertEqual(hub._files_overlap(["apps/agent/**"], ["apps/agent_v2/a.py"]), [])
        self.assertTrue(hub._files_overlap(["docs/*.md"], ["docs/review_01.md"]))
        self.assertTrue(hub._files_overlap(["apps/*/page.tsx"], ["apps/web/*.tsx"]))
        self.assertEqual(hub._files_overlap(["apps/web/*.tsx"], ["apps/web/style.css"]), [])

    def test_conflicting_same_wave_tasks_auto_serialized_and_dependents_shifted(self) -> None:
        plan_spec = {
            "plan_id": "plan_conflict",
            "tasks": [
                {"id": "t1", "title": "改路由 A", "capability": "backend", "owned_files": ["apps/agent/router.py"]},
                {"id": "t2", "title": "改路由目录", "capability": "backend", "owned_files": ["apps/agent/**"]},
                {"id": "t3", "title": "改前端无关页面", "capability": "frontend", "owned_files": ["apps/web/page.tsx"]},
                {"id": "t4", "title": "依赖 t2 的收尾", "capability": "reviewer", "depends_on": ["t2"], "owned_files": ["evals/check.py"]},
            ],
        }
        with self._mock_binaries({"codex": "/bin/codex", "cursor-agent": "/bin/cursor-agent"}):
            res = hub.schedule_plan(plan_spec, host="antigravity")

        self.assertTrue(res["ok"])
        # Wave 1: t1 & t3 并行；t2 与 t1 冲突延后到 Wave 2；t4 依赖 t2 自动顺延到 Wave 3
        wave_ids = [[t["id"] for t in w["tasks"]] for w in res["waves"]]
        self.assertEqual(wave_ids, [["t1", "t3"], ["t2"], ["t4"]])

        self.assertEqual(len(res["auto_serialized_conflicts"]), 1)
        conflict = res["auto_serialized_conflicts"][0]
        self.assertEqual(conflict["task_a"], "t1")
        self.assertEqual(conflict["task_b"], "t2")
        self.assertEqual(conflict["action"], "auto_serialized")
        self.assertTrue(len(conflict["overlap"]) >= 1)


class TestDagValidationAndCycleDetection(HubSchedulerTestBase):
    """④ DAG 循环依赖与非法拓扑拦截。"""

    def test_cycle_detection_and_invalid_inputs(self) -> None:
        # 3 节点循环依赖
        cycle_plan = {
            "tasks": [
                {"id": "a", "depends_on": ["c"]},
                {"id": "b", "depends_on": ["a"]},
                {"id": "c", "depends_on": ["b"]},
            ]
        }
        res = hub.schedule_plan(cycle_plan, host="antigravity")
        self.assertFalse(res["ok"])
        self.assertIn("循环依赖", res["error"])

        # 缺失依赖
        missing_dep = {"tasks": [{"id": "a", "depends_on": ["not_exist"]}]}
        res2 = hub.schedule_plan(missing_dep, host="antigravity")
        self.assertFalse(res2["ok"])
        self.assertIn("不存在", res2["error"])

        # 重复 ID
        dup_id = {"tasks": [{"id": "dup"}, {"id": "dup"}]}
        res3 = hub.schedule_plan(dup_id, host="antigravity")
        self.assertFalse(res3["ok"])
        self.assertIn("重复", res3["error"])

        # 空 tasks
        res4 = hub.schedule_plan({"tasks": []}, host="antigravity")
        self.assertFalse(res4["ok"])


class TestRunPlanParallelAndFailover(HubSchedulerTestBase):
    """⑤ run_plan 多线程并发执行、Failover 故障转移、host_self 与越界告警。"""

    def test_parallel_cli_failover_host_pending_and_boundary_violation(self) -> None:
        hub.set_external_first(False)
        # 让 host=antigravity，在线 CLI=codex, claude, cursor
        ov = hub.load_local_override()
        ov["agent_capabilities_overrides"] = {
            "codex": ["backend", "reviewer"],
            "claude": ["backend", "frontend", "reviewer"],
            "cursor": ["frontend"],
        }
        hub.save_local_override(ov)

        plan_spec = {
            "plan_id": "plan_exec_test",
            "name": "并发与容错测试",
            "failover": True,
            "tasks": [
                {
                    "id": "t_cli_ok",
                    "title": "CLI 正常并发任务",
                    "capability": "frontend",
                    "preferred_agent": "cursor",
                    "owned_files": ["apps/web/a.tsx"],
                    "prompt": "实现组件 A",
                },
                {
                    "id": "t_cli_failover",
                    "title": "CLI 故障转移任务",
                    "capability": "reviewer",
                    "preferred_agent": "codex",
                    "owned_files": ["evals/r1.py"],
                    "prompt": "运行审查 1",
                },
                {
                    "id": "t_cli_all_fail",
                    "title": "全部 CLI 失败降级主机",
                    "capability": "reviewer",
                    "preferred_agent": "codex",
                    "owned_files": ["evals/r2.py"],
                    "prompt": "运行审查 2",
                },
                {
                    "id": "t_host",
                    "title": "总控内部子Agent任务",
                    "capability": "backend",
                    "preferred_agent": "antigravity",
                    "owned_files": ["apps/agent/core.py"],
                    "prompt": "修改核心编排",
                },
            ],
        }

        call_log: list[tuple[str, str]] = []
        active_threads: set[int] = set()
        lock = threading.Lock()

        def fake_execute_dispatch(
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
            **_kwargs: Any,
        ):
            with lock:
                call_log.append((str(task_id), str(forced_agent)))
                active_threads.add(threading.get_ident())
            time.sleep(0.03)

            if task_id == "t_cli_ok":
                return 0, {"ok": True, "mode": "dispatch_cli", "assigned_to": forced_agent, "run_id": "run_ok"}
            if task_id == "t_cli_failover":
                # codex 失败，自动 failover 到 claude 后成功
                if forced_agent == "codex":
                    return 1, {"ok": False, "mode": "dispatch_cli", "assigned_to": "codex", "error": "codex 模拟超时"}
                return 0, {"ok": True, "mode": "dispatch_cli", "assigned_to": forced_agent, "run_id": "run_fb_ok"}
            if task_id == "t_cli_all_fail":
                return 1, {"ok": False, "mode": "dispatch_cli", "assigned_to": forced_agent, "error": f"{forced_agent} 失败"}
            return 0, {"ok": True, "mode": "dispatch_cli", "assigned_to": forced_agent}

        # 模拟波次前无改动，波次后新增 1 个合法文件和 1 个越界文件
        git_snapshots = [set(), {"apps/web/a.tsx", "infra/unexpected_secret.yaml"}]

        with (
            self._mock_binaries({"codex": "/bin/codex", "claude": "/bin/claude", "cursor-agent": "/bin/cursor-agent"}),
            mock.patch.object(hub, "execute_dispatch", side_effect=fake_execute_dispatch),
            mock.patch.object(hub, "_git_status_files", side_effect=git_snapshots),
        ):
            code, res = hub.run_plan(plan_spec, host="antigravity", dry_run=False)

        # 因 t_cli_all_fail 全部外部 CLI 失败，整体返回码为 1
        self.assertEqual(code, 1)
        self.assertFalse(res["ok"])
        # 多线程并发验证：3 个 CLI 任务使用了多个线程
        self.assertGreaterEqual(len(active_threads), 2)

        wave1_tasks = {t["id"]: t for t in res["waves"][0]["tasks"]}
        self.assertEqual(wave1_tasks["t_cli_ok"]["status"], "done")
        self.assertEqual(wave1_tasks["t_cli_ok"]["final_agent"], "cursor")

        # Failover 验证：codex 失败后切换 claude 成功
        self.assertEqual(wave1_tasks["t_cli_failover"]["status"], "done")
        self.assertEqual(wave1_tasks["t_cli_failover"]["final_agent"], "claude")
        self.assertEqual(len(wave1_tasks["t_cli_failover"]["failover_history"]), 1)
        self.assertEqual(wave1_tasks["t_cli_failover"]["failover_history"][0]["agent"], "codex")

        # 全失败降级验证
        self.assertEqual(wave1_tasks["t_cli_all_fail"]["status"], "fallback_to_host")
        self.assertGreaterEqual(len(wave1_tasks["t_cli_all_fail"]["failover_history"]), 2)

        # host_self 登记到 pending_host_tasks 且注入独占修改文件约束
        pending_by_id = {t["id"]: t for t in res["pending_host_tasks"]}
        self.assertIn("t_host", pending_by_id)
        self.assertEqual(pending_by_id["t_host"]["status"], "pending_host")
        self.assertIn("本次子任务独占修改文件（严禁修改清单外文件）", pending_by_id["t_host"]["scoped_prompt"])
        self.assertIn("apps/agent/core.py", pending_by_id["t_host"]["scoped_prompt"])
        self.assertIn("t_cli_all_fail", pending_by_id)
        self.assertEqual(pending_by_id["t_cli_all_fail"]["status"], "fallback_to_host")

        # 波次 git 越界告警验证
        self.assertEqual(len(res["boundary_violations"]), 1)
        self.assertEqual(res["boundary_violations"][0]["file"], "infra/unexpected_secret.yaml")

        # active_runs.json 中应包含 pending_host 和 fallback_to_host 记录
        active_runs = hub.load_active_runs(limit=30)
        statuses = {r["task_id"]: r["status"] for r in active_runs["runs"] if r.get("task_id")}
        self.assertEqual(statuses.get("t_host"), "pending_host")
        self.assertEqual(statuses.get("t_cli_all_fail"), "fallback_to_host")


class TestQuotaCooldownAndComplexityRouting(HubSchedulerTestBase):
    """③ 额度水位 / 冷却 / 复杂度路由 / 429 熔断。"""

    BINS = {"codex": "/bin/codex", "cursor-agent": "/bin/cursor-agent"}

    def _backend_pool(self, complexity: str | None) -> list[str]:
        task = {"id": "t1", "capability": "backend", "owned_files": ["apps/agent/a.py"]}
        if complexity is not None:
            task["complexity"] = complexity
        with self._mock_binaries(self.BINS):
            res = hub.schedule_plan({"plan_id": "p", "tasks": [task]}, host="antigravity")
        self.assertTrue(res["ok"])
        t = res["waves"][0]["tasks"][0]
        self.assertEqual(t["complexity"], complexity or "medium")
        return t["candidate_pool"]

    def test_cooldown_agent_skipped(self) -> None:
        hub.set_cooldown("codex", seconds=600)
        for cx in ("low", "medium", "high"):
            self.assertNotIn("codex", self._backend_pool(cx))
        hub.set_cooldown("codex", until=time.time() - 1)  # 已过期自动恢复
        self.assertIn("codex", self._backend_pool("medium"))

    def test_compute_plan_skips_cooldown_and_red(self) -> None:
        with self._mock_binaries(self.BINS):
            ov = hub.load_local_override()
            ov["role_prefer_overrides"] = {"reviewer": ["codex", "self"]}
            hub.save_local_override(ov)
            self.assertEqual(hub.compute_plan(host="antigravity")["assignments"]["reviewer"]["assigned_to"], "codex")
            hub.set_cooldown("codex", seconds=600)
            self.assertEqual(
                hub.compute_plan(host="antigravity")["assignments"]["reviewer"]["assigned_to"], "antigravity"
            )
            hub.clear_cooldown("codex")
            hub.set_quota_level("codex", "red")
            self.assertEqual(
                hub.compute_plan(host="antigravity")["assignments"]["reviewer"]["assigned_to"], "antigravity"
            )

    def test_execute_dispatch_429_sets_cooldown(self) -> None:
        reg = json.loads(json.dumps(DEFAULT_REGISTRY))
        reg["agents"]["codex"]["stdin_prompt"] = False
        reg["agents"]["codex"]["dispatch_cmd"] = [
            "{bin}", "-c", "import sys; sys.stderr.write('HTTP 429 Too Many Requests'); sys.exit(1)",
        ]
        self.registry_path.write_text(json.dumps(reg), encoding="utf-8")
        with self._mock_binaries({"codex": sys.executable}):
            code, res = hub.execute_dispatch(role="reviewer", prompt="x", host="antigravity", forced_agent="codex")
        self.assertNotEqual(code, 0)
        self.assertTrue(res.get("rate_limited"))
        self.assertTrue(hub.is_in_cooldown("codex"))
        self.assertAlmostEqual(
            hub.get_cooldown_until("codex") - time.time(), hub.DEFAULT_COOLDOWN_SECONDS, delta=30
        )

    def test_execute_dispatch_plain_failure_no_cooldown(self) -> None:
        reg = json.loads(json.dumps(DEFAULT_REGISTRY))
        reg["agents"]["codex"]["stdin_prompt"] = False
        reg["agents"]["codex"]["dispatch_cmd"] = ["{bin}", "-c", "import sys; sys.exit(3)"]
        self.registry_path.write_text(json.dumps(reg), encoding="utf-8")
        with self._mock_binaries({"codex": sys.executable}):
            code, res = hub.execute_dispatch(role="reviewer", prompt="x", host="antigravity", forced_agent="codex")
        self.assertEqual(code, 3)
        self.assertFalse(res.get("rate_limited"))
        self.assertFalse(hub.is_in_cooldown("codex"))


class TestSoftThresholdAutoDegrade(HubSchedulerTestBase):
    """⑦ Stage B2：5H Token 软阈值自动降档、缓存与容错。"""

    BINS = {"codex": "/bin/codex", "cursor-agent": "/bin/cursor-agent"}

    @staticmethod
    def _fake_usage_module(summary: dict | None = None, exc: Exception | None = None):
        class _FakeUsageStats:
            def __init__(self) -> None:
                self.calls = 0

            def summarize_usage(self, now=None, brain_dir=None):
                self.calls += 1
                if exc is not None:
                    raise exc
                return summary or {}

        return _FakeUsageStats()

    def test_over_threshold_auto_degrades_to_yellow_without_mutating_file(self) -> None:
        hub.set_quota_threshold("antigravity", 100000)
        before_raw = self.override_path.read_text(encoding="utf-8")
        fake = self._fake_usage_module({"antigravity": {"tokens_5h": 100001, "tokens_24h": 200000}})
        with mock.patch.object(hub, "usage_stats", fake), self._mock_binaries(self.BINS):
            info = hub.get_auto_degrade_info("antigravity")
            self.assertEqual(info, {"over_threshold": True, "threshold": 100000, "tokens_5h": 100001, "remaining_pct": None, "mode": "token_threshold", "triggered_level": "yellow"})
            self.assertEqual(hub.get_quota_level("antigravity"), "yellow")

            probe = hub.probe_agents(host="antigravity")
            self.assertEqual(probe["agents"]["antigravity"]["quota_level"], "yellow")

            # 有效水位 yellow 在 medium 复杂度下触发溢出分流给 green 的 codex
            plan_res = hub.schedule_plan(
                {"plan_id": "p_degrade", "tasks": [{"id": "t1", "capability": "backend", "complexity": "medium"}]},
                host="antigravity",
            )
            self.assertTrue(plan_res["ok"])
            self.assertEqual(plan_res["waves"][0]["tasks"][0]["assigned_to"], "codex")

        # 验证未自动改写 local.override.json 文件内容
        after_raw = self.override_path.read_text(encoding="utf-8")
        self.assertEqual(before_raw, after_raw)

    def test_manual_red_and_yellow_not_overridden(self) -> None:
        hub.set_quota_threshold("antigravity", 100000)
        hub.set_quota_level("antigravity", "red")
        fake_over = self._fake_usage_module({"antigravity": {"tokens_5h": 500000}})
        with mock.patch.object(hub, "usage_stats", fake_over), self._mock_binaries(self.BINS):
            self.assertEqual(hub.get_quota_level("antigravity"), "red")
            self.assertEqual(hub.probe_agents(host="antigravity")["agents"]["antigravity"]["quota_level"], "red")

        # 人工设为 yellow 且用量未超阈值时，也不自动升回 green
        hub.set_quota_level("antigravity", "yellow")
        hub.clear_usage_cache()
        fake_low = self._fake_usage_module({"antigravity": {"tokens_5h": 10}})
        with mock.patch.object(hub, "usage_stats", fake_low):
            self.assertEqual(hub.get_quota_level("antigravity"), "yellow")


class TestR1LockParsingAndRealtimeCooldown(HubSchedulerTestBase):
    """⑧ R1 阻塞项修复：ISO/epoch 冷却解析、损坏 JSON 防护与 run_plan 实时冷却跳过。"""

    def test_run_plan_wave1_429_skips_cooled_cli_in_wave2_and_failovers(self) -> None:
        hub.set_external_first(False)
        ov = hub.load_local_override()
        ov["agent_capabilities_overrides"] = {
            "codex": ["reviewer"],
            "claude": ["reviewer"],
        }
        hub.save_local_override(ov)

        plan_spec = {
            "plan_id": "plan_w1_429_w2_skip",
            "failover": True,
            "tasks": [
                {
                    "id": "w1_review",
                    "title": "Wave 1 触发 429",
                    "capability": "reviewer",
                    "preferred_agent": "codex",
                    "owned_files": ["evals/w1.py"],
                },
                {
                    "id": "w2_review",
                    "title": "Wave 2 应跳过已冷却 codex",
                    "capability": "reviewer",
                    "preferred_agent": "codex",
                    "depends_on": ["w1_review"],
                    "owned_files": ["evals/w2.py"],
                },
            ],
        }

        dispatched_calls: list[tuple[str, str]] = []

        def fake_execute_dispatch(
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
            **_kwargs: Any,
        ):
            dispatched_calls.append((str(task_id), str(forced_agent)))
            if task_id == "w1_review" and forced_agent == "codex":
                hub.set_cooldown("codex", seconds=600)
                return 1, {
                    "ok": False,
                    "mode": "dispatch_cli",
                    "assigned_to": "codex",
                    "rate_limited": True,
                    "error": "codex 触发 429/quota/rate limit",
                }
            return 0, {
                "ok": True,
                "mode": "dispatch_cli",
                "assigned_to": forced_agent,
                "run_id": f"run_{task_id}_{forced_agent}",
            }

        with (
            self._mock_binaries({"codex": "/bin/codex", "claude": "/bin/claude"}),
            mock.patch.object(hub, "execute_dispatch", side_effect=fake_execute_dispatch),
            mock.patch.object(hub, "_git_status_files", return_value=set()),
        ):
            code, res = hub.run_plan(plan_spec, host="antigravity", dry_run=False)

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(
            dispatched_calls,
            [("w1_review", "codex"), ("w1_review", "claude"), ("w2_review", "claude")],
        )
        w2_task = res["waves"][1]["tasks"][0]
        self.assertEqual(w2_task["id"], "w2_review")
        self.assertEqual(w2_task["assigned_to"], "codex")
        self.assertEqual(w2_task["final_agent"], "claude")
        self.assertEqual(w2_task["status"], "done")
        self.assertEqual(
            w2_task["failover_history"],
            [{"agent": "codex", "returncode": None, "error": "冷却中，跳过"}],
        )


class TestGitWorktreeLifecycle(HubSchedulerTestBase):
    """第三层 Git Worktree 物理隔离生命周期（独立临时仓库，不污染真实仓）。"""

    def setUp(self) -> None:
        super().setUp()
        self.repo_dir = self.tmp_dir / "repo"
        self.worktrees_dir = self.tmp_dir / "worktrees"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)

        self._git(["init", "-b", "main"])
        self._git(["config", "user.email", "worktree-test@example.com"])
        self._git(["config", "user.name", "Worktree Tester"])
        (self.repo_dir / "owned.txt").write_text("base-owned\n", encoding="utf-8")
        (self.repo_dir / "other.txt").write_text("base-other\n", encoding="utf-8")
        self._git(["add", "-A"])
        self._git(["commit", "-m", "init worktree fixture"])

        self._wt_patches = [
            mock.patch.object(hub, "REPO_ROOT", self.repo_dir),
            mock.patch.object(hub, "WORKTREES_DIR", self.worktrees_dir),
        ]
        for p in self._wt_patches:
            p.start()

    def tearDown(self) -> None:
        # 尽量清理本测试创建的 worktree / 分支，避免残留锁文件
        with hub.contextlib.suppress(Exception):
            listed = subprocess.run(
                ["git", "worktree", "list", "--porcelain"],
                cwd=self.repo_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            for line in listed.stdout.splitlines():
                if line.startswith("worktree "):
                    path = line[len("worktree "):].strip()
                    if path and Path(path) != self.repo_dir.resolve():
                        subprocess.run(
                            ["git", "worktree", "remove", "--force", path],
                            cwd=self.repo_dir,
                            capture_output=True,
                            check=False,
                        )
            subprocess.run(
                ["git", "worktree", "prune"],
                cwd=self.repo_dir,
                capture_output=True,
                check=False,
            )
        for p in reversed(getattr(self, "_wt_patches", [])):
            p.stop()
        super().tearDown()

    def _git(self, args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd or self.repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )

    def _register_worktree_run(self, run_id: str, wt_info: dict) -> None:
        hub._upsert_active_run(
            {
                "run_id": run_id,
                "role": "tooling",
                "agent": "cursor",
                "status": "done",
                "workspace_mode": "worktree",
                "worktree_path": wt_info["worktree_path"],
                "branch": wt_info["branch"],
                "base_head": wt_info.get("base_head"),
                "base_file_hashes": wt_info.get("base_file_hashes") or {},
                "worktree_status": "ready_to_merge",
                "owned_files": ["owned.txt"],
                "started_ts": time.time(),
            }
        )

    def test_create_and_list_worktrees(self) -> None:
        run_id = "run_create_list_1"
        created = hub.create_worktree(
            run_id,
            ["owned.txt"],
            allow_dirty_base=False,
            repo_root=self.repo_dir,
        )
        self.assertTrue(created["ok"], msg=str(created))
        self.assertTrue(Path(created["worktree_path"]).exists())
        self.assertTrue(str(created["branch"]).startswith("hub/"))

        self._register_worktree_run(run_id, created)
        (Path(created["worktree_path"]) / "owned.txt").write_text("wt-edit\n", encoding="utf-8")

        listed = hub.list_worktrees(repo_root=self.repo_dir)
        self.assertEqual(len(listed), 1)
        item = listed[0]
        self.assertEqual(item["run_id"], run_id)
        self.assertTrue(item["exists"])
        self.assertIn("owned.txt", item["changed_files"])
        self.assertEqual(item["worktree_status"], "ready_to_merge")

    def test_merge_worktree_clean_apply_and_cleanup(self) -> None:
        run_id = "run_merge_ok_1"
        created = hub.create_worktree(
            run_id,
            ["owned.txt"],
            repo_root=self.repo_dir,
        )
        self.assertTrue(created["ok"], msg=str(created))
        wt_path = Path(created["worktree_path"])
        (wt_path / "owned.txt").write_text("merged-by-worktree\n", encoding="utf-8")
        self._register_worktree_run(run_id, created)

        merged = hub.merge_worktree(run_id, repo_root=self.repo_dir, require_grant=False)
        self.assertTrue(merged["ok"], msg=str(merged))
        self.assertIn("owned.txt", merged["merged_files"])
        self.assertEqual(
            (self.repo_dir / "owned.txt").read_text(encoding="utf-8"),
            "merged-by-worktree\n",
        )
        self.assertFalse(wt_path.exists())

        runs = hub.load_active_runs(limit=10)["runs"]
        self.assertEqual(runs[0]["worktree_status"], "merged")

        branches = self._git(["branch"]).stdout
        self.assertNotIn(created["branch"], branches)

    def test_merge_conflict_keeps_main_intact(self) -> None:
        run_id = "run_merge_conflict_1"
        created = hub.create_worktree(
            run_id,
            ["owned.txt"],
            repo_root=self.repo_dir,
        )
        self.assertTrue(created["ok"], msg=str(created))
        wt_path = Path(created["worktree_path"])
        (wt_path / "owned.txt").write_text("from-worktree\n", encoding="utf-8")
        (self.repo_dir / "owned.txt").write_text("from-main-diverged\n", encoding="utf-8")
        self._register_worktree_run(run_id, created)

        conflicted = hub.merge_worktree(run_id, repo_root=self.repo_dir, require_grant=False)
        self.assertFalse(conflicted["ok"])
        self.assertIn(conflicted["error_code"], ("MERGE_CONFLICT", "BASE_DRIFT_BLOCKED"))
        self.assertEqual(
            (self.repo_dir / "owned.txt").read_text(encoding="utf-8"),
            "from-main-diverged\n",
        )
        self.assertTrue(wt_path.exists())


class TestCodexWrapUpAndTokenSummary(HubSchedulerTestBase):
    """Codex 严格整行收口防误杀、Token 精确采集/~估算、record_subagent_stop 落盘与 summary CLI。"""

    def test_extract_cli_token_usage_codex_json_and_estimate(self) -> None:
        self.assertEqual(hub._estimate_text_tokens(""), 0)
        self.assertEqual(hub._estimate_text_tokens("abcd"), 1)
        self.assertEqual(hub._estimate_text_tokens("中文"), 3)

        # Codex 精确提取（取最后一次独立行，忽略代码片段里的假匹配）
        codex_out = (
            '1731: tokens used\n1732: code\n'
            '任务完成\ntokens used\n12,345\n'
        )
        tok, bd = hub._extract_cli_token_usage("codex", codex_out, "忽略的prompt")
        self.assertEqual(tok, 12345)
        self.assertEqual(bd, {"total": 12345, "estimated": False, "source": "codex_stdout"})

        # 其他 CLI 显式 usage JSON 提取
        claude_out = 'done {"usage": {"input_tokens": 120, "output_tokens": 80}}'
        tok2, bd2 = hub._extract_cli_token_usage("claude", claude_out, "prompt")
        self.assertEqual(tok2, 200)
        self.assertEqual(
            bd2,
            {"input": 120, "output": 80, "total": 200, "estimated": False, "source": "usage_json"},
        )

        # Cursor 无官方 usage 输出 -> 走 ~ 估算
        tok3, bd3 = hub._extract_cli_token_usage("cursor", "完成页面改造", "请修改按钮")
        expected_in = hub._estimate_text_tokens("请修改按钮")
        expected_out = hub._estimate_text_tokens("完成页面改造")
        self.assertEqual(tok3, expected_in + expected_out)
        self.assertEqual(
            bd3,
            {
                "input": expected_in,
                "output": expected_out,
                "total": expected_in + expected_out,
                "estimated": True,
                "source": "estimated",
            },
        )


class TestCodexNetworkStallAndCursorStreamJson(HubSchedulerTestBase):
    """Codex 断网严格尾行检测、Windows .ps1 提权包装与 Cursor stream-json 解析。"""

    def test_cursor_stream_json_token_usage_and_result_extract(self) -> None:
        stream_output = "\n".join(
            [
                json.dumps({"type": "system", "subtype": "init", "model": "Auto"}),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "OK"}]},
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "result": "OK",
                        "usage": {
                            "inputTokens": 4,
                            "outputTokens": 4,
                            "cacheReadTokens": 8634,
                            "cacheWriteTokens": 12766,
                        },
                    }
                ),
            ]
        )

        result_text, usage_dict, model_name = hub._extract_stream_json_result(stream_output)
        self.assertEqual(result_text, "OK")
        self.assertIsNotNone(usage_dict)
        self.assertEqual(model_name, "Auto")

        total, breakdown = hub._extract_cli_token_usage("cursor", stream_output, "请检查页面")
        self.assertEqual(total, 21408)
        self.assertIsNotNone(breakdown)
        assert breakdown is not None
        self.assertEqual(breakdown["total"], 21408)
        self.assertFalse(breakdown["estimated"])
        self.assertEqual(breakdown["source"], "cursor_stream_json")
        self.assertEqual(breakdown["model"], "Auto")

        # 无 usage 的普通文本仍走 ~ 估算
        est_total, est_breakdown = hub._extract_cli_token_usage(
            "cursor", "普通纯文本输出", "请修复按钮样式"
        )
        expected_in = hub._estimate_text_tokens("请修复按钮样式")
        expected_out = hub._estimate_text_tokens("普通纯文本输出")
        self.assertEqual(est_total, expected_in + expected_out)
        self.assertIsNotNone(est_breakdown)
        assert est_breakdown is not None
        self.assertTrue(est_breakdown["estimated"])
        self.assertEqual(est_breakdown["source"], "estimated")

    def test_detect_cli_default_model_and_live_extract_and_progress_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Path(tmpdir) / "config.toml"
            cfg.write_text(
                'model = "gpt-6.3-astra"\n[profiles.other]\nmodel = "gpt-5.0-old"\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"CODEX_HOME": tmpdir}):
                self.assertEqual(hub._detect_cli_default_model("codex"), "gpt-6.3-astra")
                self.assertEqual(hub._detect_cli_default_model("cursor"), "")

        self.assertEqual(
            hub._extract_live_cli_model("codex", ["header\nmodel: gpt-6.3-astra\n"]),
            "gpt-6.3-astra",
        )
        self.assertEqual(
            hub._extract_live_cli_model("cursor", ['{"type":"init","model":"claude-4-sonnet"}\n']),
            "claude-4-sonnet",
        )

        ext_item = hub._active_run_to_progress_item(
            {"run_id": "r1", "agent": "codex", "model": "gpt-6.3-astra", "title": "测试任务"},
            now=time.time(),
        )
        self.assertEqual(ext_item["model"], "gpt-6.3-astra")

        sub_item = hub._active_run_to_progress_item(
            {"run_id": "subagent:s1", "agent": "antigravity_subagent", "model": "flash", "title": "子任务"},
            now=time.time(),
        )
        self.assertEqual(sub_item["model"], "flash")


class TestCursorDynamicModelPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._orig_cache = hub.CURSOR_MODELS_CACHE_PATH
        hub.CURSOR_MODELS_CACHE_PATH = Path(self._tmp_dir.name) / "cursor_models_cache.json"

    def tearDown(self) -> None:
        hub.CURSOR_MODELS_CACHE_PATH = self._orig_cache
        self._tmp_dir.cleanup()

    def test_pick_latest_model_by_policy_prefers_highest_semver_and_new_prefix(self) -> None:
        models = [
            "auto",
            "cursor-grok-4.6-medium",
            "grok-4.7-medium",
            "grok-4.8-high",
            "grok-4.8-medium-fast",
            "grok-4.8-medium",
        ]
        picked = hub._pick_latest_model_by_policy(
            models, {"family": "grok", "tier": "medium", "fast": False}
        )
        self.assertEqual(picked, "grok-4.8-medium")

    def test_list_cursor_models_uses_cache_and_refreshes_when_forced_or_expired(self) -> None:
        sample_out = "auto - Auto\ngrok-4.7-medium - Grok 4.7 Medium\n"
        with mock.patch.object(
            hub.subprocess,
            "run",
            return_value=mock.Mock(stdout=sample_out, stderr="", returncode=0),
        ) as mock_run:
            first = hub._list_cursor_models("cursor-agent", ttl_seconds=3600)
            second = hub._list_cursor_models("cursor-agent", ttl_seconds=3600)
            self.assertEqual(first, ["auto", "grok-4.7-medium"])
            self.assertEqual(second, ["auto", "grok-4.7-medium"])
            self.assertEqual(mock_run.call_count, 1)

            third = hub._list_cursor_models("cursor-agent", force_refresh=True, ttl_seconds=3600)
            self.assertEqual(third, ["auto", "grok-4.7-medium"])
            self.assertEqual(mock_run.call_count, 2)

            # TTL 过期（ttl_seconds=0）应触发刷新
            fourth = hub._list_cursor_models("cursor-agent", ttl_seconds=0)
            self.assertEqual(fourth, ["auto", "grok-4.7-medium"])
            self.assertEqual(mock_run.call_count, 3)

        # 查询失败（returncode != 0）不得污染缓存
        with mock.patch.object(
            hub.subprocess,
            "run",
            return_value=mock.Mock(stdout="Error: network timeout", stderr="", returncode=1),
        ):
            failed = hub._list_cursor_models("cursor-agent", force_refresh=True, ttl_seconds=3600)
            self.assertEqual(failed, [])

    def test_assert_valid_model_args_blocks_duplicate_and_equals_auto(self) -> None:
        hub._assert_valid_model_args(["cursor-agent", "--model", "grok-4.7-medium", "hi"])
        with self.assertRaises(ValueError):
            hub._assert_valid_model_args(["cursor-agent", "--model=auto", "hi"])
        with self.assertRaises(ValueError):
            hub._assert_valid_model_args(
                ["cursor-agent", "--model", "grok-4.7-medium", "--model", "auto", "hi"]
            )
        self.assertFalse(
            hub._looks_like_model_unavailable_error(
                '{"type":"assistant","message":"model not found in code"}\n'
            )
        )

    def test_explicit_model_blocks_auto_and_unknown_model(self) -> None:
        spec = {
            "model_policy": {
                "family": "grok",
                "tier": "medium",
                "fast": False,
                "fallback_model": "grok-4.7-medium",
                "forbid_auto": True,
            }
        }
        with mock.patch.object(hub, "_list_cursor_models", return_value=["auto", "grok-4.7-medium"]):
            m_ok, err_ok = hub._resolve_agent_model(
                "cursor", spec, "cursor-agent", {}, explicit_model="grok-4.7-medium"
            )
            self.assertEqual(m_ok, "grok-4.7-medium")
            self.assertIsNone(err_ok)

            m_auto, err_auto = hub._resolve_agent_model(
                "cursor", spec, "cursor-agent", {}, explicit_model="auto"
            )
            self.assertIsNone(m_auto)
            self.assertIn("禁止使用 auto", err_auto or "")

            m_bad, err_bad = hub._resolve_agent_model(
                "cursor", spec, "cursor-agent", {}, explicit_model="grok-9.9-nonexistent"
            )
            self.assertIsNone(m_bad)
            self.assertIn("不可用", err_bad or "")

    def test_fallback_model_used_when_list_empty_and_blocks_auto_fallback(self) -> None:
        spec = {
            "model_policy": {
                "family": "grok",
                "tier": "medium",
                "fast": False,
                "fallback_model": "grok-4.7-medium",
                "forbid_auto": True,
            }
        }
        with mock.patch.object(hub, "_list_cursor_models", return_value=[]):
            model_id, err = hub._resolve_agent_model("cursor", spec, "cursor-agent", {})
            self.assertEqual(model_id, "grok-4.7-medium")
            self.assertIsNone(err)

        bad_spec = {
            "model_policy": {
                "family": "grok",
                "tier": "medium",
                "fast": False,
                "fallback_model": "auto",
                "forbid_auto": True,
            }
        }
        with mock.patch.object(hub, "_list_cursor_models", return_value=[]):
            model_id, err = hub._resolve_agent_model("cursor", bad_spec, "cursor-agent", {})
            self.assertIsNone(model_id)
            self.assertIn("禁止回退 auto", err or "")

    def test_local_override_policy_changes_selected_tier_and_fast(self) -> None:
        spec = {
            "model_policy": {
                "family": "grok",
                "tier": "medium",
                "fast": False,
                "fallback_model": "grok-4.7-medium",
                "forbid_auto": True,
            }
        }
        ov = {"agent_model_policies": {"cursor": {"tier": "high", "fast": True}}}
        with mock.patch.object(
            hub,
            "_list_cursor_models",
            return_value=["grok-4.7-medium", "grok-4.7-high", "grok-4.7-high-fast"],
        ):
            model_id, err = hub._resolve_agent_model("cursor", spec, "cursor-agent", ov)
            self.assertEqual(model_id, "grok-4.7-high-fast")
            self.assertIsNone(err)

    def test_dry_run_injects_model_args_and_blocks_auto(self) -> None:
        with mock.patch.object(hub, "_list_cursor_models", return_value=["auto", "grok-4.7-medium"]):
            code, res = hub.execute_dispatch(
                role="frontend",
                prompt="测试选模",
                forced_agent="cursor",
                dry_run=True,
            )
            self.assertEqual(code, 0)
            self.assertTrue(res["ok"])
            self.assertEqual(res["model"], "grok-4.7-medium")
            preview = res["command_preview"]
            self.assertIn("--model", preview)
            idx = preview.index("--model")
            self.assertEqual(preview[idx + 1], "grok-4.7-medium")

            bad_code, bad_res = hub.execute_dispatch(
                role="frontend",
                prompt="测试禁auto",
                forced_agent="cursor",
                dry_run=True,
                model="auto",
            )
            self.assertEqual(bad_code, 2)
            self.assertFalse(bad_res["ok"])

    def test_model_unavailable_triggers_refresh_and_retry_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_runs:
            orig_runs = hub.RUNS_DIR
            orig_active = hub.ACTIVE_RUN_PATH
            orig_actives = hub.ACTIVE_RUNS_PATH
            orig_live = hub.LIVE_LOG_PATH
            hub.RUNS_DIR = Path(tmp_runs)
            hub.ACTIVE_RUN_PATH = Path(tmp_runs) / "active_run.json"
            hub.ACTIVE_RUNS_PATH = Path(tmp_runs) / "active_runs.json"
            hub.LIVE_LOG_PATH = Path(tmp_runs) / "live.log"
            hub.CURSOR_MODELS_CACHE_PATH = Path(tmp_runs) / "cursor_models_cache.json"
            try:
                list_calls = 0

                def fake_list(*args: Any, **kwargs: Any) -> list[str]:
                    nonlocal list_calls
                    list_calls += 1
                    if list_calls == 1 and not kwargs.get("force_refresh"):
                        return ["grok-4.6-medium"]
                    return ["grok-4.7-medium"]

                class FakeProc:
                    def __init__(self, rc: int, out: str) -> None:
                        self.pid = 99999
                        self.args = []
                        self.returncode = rc
                        r_fd, w_fd = os.pipe()
                        os.write(w_fd, out.encode("utf-8"))
                        os.close(w_fd)
                        self.stdout = os.fdopen(r_fd, "rb")
                        self.stdin = None

                    def __enter__(self) -> "FakeProc":
                        return self

                    def __exit__(self, *args: Any) -> None:
                        return None

                    def kill(self) -> None:
                        return None

                    def terminate(self) -> None:
                        return None

                    def communicate(self, input: Any = None, timeout: float | None = None) -> tuple[bytes, bytes]:
                        return (b"", b"")

                    def poll(self) -> int:
                        return self.returncode

                    def wait(self, timeout: float | None = None) -> int:
                        return self.returncode

                procs = [
                    FakeProc(1, "Error: model not found: grok-4.6-medium\n"),
                    FakeProc(0, '{"type":"result","result":"ok","model":"grok-4.7-medium"}\n'),
                ]
                with (
                    mock.patch.object(hub, "_list_cursor_models", side_effect=fake_list),
                    mock.patch.object(hub, "_dispatch_diff_files", return_value=set()),
                    mock.patch.object(hub.subprocess, "Popen", side_effect=procs),
                    mock.patch.object(hub, "acquire_file_lock", return_value={"ok": True}),
                ):
                    code, res = hub.execute_dispatch(
                        role="frontend",
                        prompt="测试下架重刷",
                        forced_agent="cursor",
                        allow_in_place=True,
                        allow_non_sandboxed=True,
                    )
                    self.assertEqual(code, 0, res)
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["model"], "grok-4.7-medium")
                    self.assertEqual(res["model_refreshed_from"], "grok-4.6-medium")
            finally:
                hub.RUNS_DIR = orig_runs
                hub.ACTIVE_RUN_PATH = orig_active
                hub.ACTIVE_RUNS_PATH = orig_actives
                hub.LIVE_LOG_PATH = orig_live


class TestCursorModelValidationBoundaries(unittest.TestCase):
    """2A 阶段：Cursor 选模校验与白名单报错判定的反向与边界单测。"""

    def test_validate_and_resolve_model_rejects_auto_and_illegal_chars(self) -> None:
        for bad_auto in ("auto", "AUTO", "Auto"):
            clean, err = hub._validate_model_id(bad_auto, forbid_auto=True)
            self.assertIsNone(clean, msg=f"应拒绝 {bad_auto!r}")
            self.assertIsNotNone(err)

        illegal_inputs = [
            "-foo",
            "--model=auto",
            "grok=4.7",
            "grok 4.7",
            "grok\t4.7",
            "",
            "   ",
        ]
        for bad in illegal_inputs:
            clean, err = hub._validate_model_id(bad, forbid_auto=True)
            self.assertIsNone(clean, msg=f"应拒绝非法模型 ID {bad!r}")
            self.assertIsNotNone(err)

        spec = {
            "model_policy": {
                "family": "grok",
                "tier": "medium",
                "fast": False,
                "fallback_model": "grok-4.7-medium",
                "forbid_auto": True,
            }
        }
        with mock.patch.object(hub, "_list_cursor_models", return_value=["auto", "grok-4.7-medium"]):
            for bad in ("auto", "AUTO", "Auto", *illegal_inputs):
                model_id, err = hub._resolve_agent_model(
                    "cursor", spec, "cursor-agent", {}, explicit_model=bad
                )
                self.assertIsNone(model_id, msg=f"_resolve_agent_model 应拒绝 {bad!r}")
                self.assertIsNotNone(err)

    def test_assert_valid_model_args_rejects_nested_flag_equals_and_duplicates(self) -> None:
        with self.assertRaises(ValueError):
            hub._assert_valid_model_args(["cursor-agent", "--model", "--model=auto", "prompt"])
        with self.assertRaises(ValueError):
            hub._assert_valid_model_args(
                ["cursor-agent", "--model", "grok-4.7-medium", "--model", "grok-4.7-high"]
            )
        for bad in ("auto", "AUTO", "Auto", "-foo", "--model=auto", "grok=4.7", "grok 4.7", "", "   "):
            with self.assertRaises(ValueError, msg=f"应拒绝 --model {bad!r}"):
                hub._assert_valid_model_args(["cursor-agent", "--model", bad, "prompt"])
        with self.assertRaises(ValueError):
            hub._assert_valid_model_args(["cursor-agent", "--model=AUTO", "prompt"])
        with self.assertRaises(ValueError):
            hub._assert_valid_model_args(["cursor-agent", "--model=Auto", "prompt"])
        with self.assertRaises(ValueError):
            hub._assert_valid_model_args(["cursor-agent", "--model=grok=4.7", "prompt"])

    def test_looks_like_model_unavailable_error_whitelist_boundaries(self) -> None:
        # 1) 空输出 / 空白输出 -> False
        self.assertFalse(hub._looks_like_model_unavailable_error(""))
        self.assertFalse(hub._looks_like_model_unavailable_error("   \n\t  "))

        # 2) 截断 JSON / 非 JSON 乱码与 JSON 混杂 -> False
        self.assertFalse(
            hub._looks_like_model_unavailable_error('{"type":"error","message":"model not found')
        )
        self.assertFalse(
            hub._looks_like_model_unavailable_error(
                '{"type":"system","subtype":"init"}\nstderr: model not found\n'
            )
        )
        self.assertFalse(
            hub._looks_like_model_unavailable_error('["model not found"]\n')
        )

        # 3) 含 assistant / tool_call / tool_result / result / 未知事件类型 -> False
        for ev_type in ("assistant", "tool_call", "tool_result", "result", "custom_event"):
            mixed_stream = "\n".join(
                [
                    json.dumps({"type": "error", "message": "model not found"}),
                    json.dumps({"type": ev_type, "message": "partial execution"}),
                ]
            )
            self.assertFalse(
                hub._looks_like_model_unavailable_error(mixed_stream),
                msg=f"包含 {ev_type} 事件时严禁重试",
            )

        # 4) changed_files 非空时即使报错命中关键词也返回 False
        self.assertFalse(
            hub._looks_like_model_unavailable_error(
                "Error: model not found: grok-4.6-medium\n",
                changed_files={"apps/web/a.tsx"},
            )
        )
        self.assertFalse(
            hub._looks_like_model_unavailable_error(
                '{"type":"error","message":"model not found"}\n',
                changed_files={"apps/web/a.tsx"},
            )
        )

        # 5) 仅纯启动 stderr 或纯 error JSON 且无文件变更时返回 True
        self.assertTrue(
            hub._looks_like_model_unavailable_error(
                "Error: model not found: grok-4.6-medium\n",
                changed_files=set(),
            )
        )
        self.assertTrue(
            hub._looks_like_model_unavailable_error(
                '{"type":"error","message":"model not found"}\n',
                changed_files=set(),
            )
        )


class TestLedgerAutoAccountingAndReconcile(unittest.TestCase):
    """2A 阶段：三级编号自动记账、幂等读取、损坏行告警与批次对账边界单测。"""

    def _isolated_ledger_env(self):
        class _IsolatedCtx:
            def __init__(self) -> None:
                self._tmp: tempfile.TemporaryDirectory[str] | None = None
                self._orig: dict[str, Any] = {}

            def __enter__(self) -> Path:
                self._tmp = tempfile.TemporaryDirectory()
                runs_dir = Path(self._tmp.name) / "runs"
                runs_dir.mkdir(parents=True, exist_ok=True)
                self._orig = {
                    "RUNS_DIR": hub.RUNS_DIR,
                    "LEDGER_PATH": hub.LEDGER_PATH,
                    "LEDGER_LOCK_PATH": hub.LEDGER_LOCK_PATH,
                    "ACTIVE_RUN_PATH": hub.ACTIVE_RUN_PATH,
                    "ACTIVE_RUNS_PATH": hub.ACTIVE_RUNS_PATH,
                    "LIVE_LOG_PATH": hub.LIVE_LOG_PATH,
                }
                hub.RUNS_DIR = runs_dir
                hub.LEDGER_PATH = runs_dir / "ledger.jsonl"
                hub.LEDGER_LOCK_PATH = runs_dir / ".ledger.lock"
                hub.ACTIVE_RUN_PATH = runs_dir / "active_run.json"
                hub.ACTIVE_RUNS_PATH = runs_dir / "active_runs.json"
                hub.LIVE_LOG_PATH = runs_dir / "live.log"
                return runs_dir

            def __exit__(self, *args: Any) -> None:
                try:
                    for attr, val in self._orig.items():
                        setattr(hub, attr, val)
                finally:
                    if self._tmp is not None:
                        self._tmp.cleanup()

        return _IsolatedCtx()

    @staticmethod
    def _has_anomaly(anomalies: Any, code: str) -> bool:
        for entry in anomalies or []:
            if isinstance(entry, str) and code in entry:
                return True
            if isinstance(entry, dict):
                if entry.get("code") == code or entry.get("type") == code:
                    return True
                if code in json.dumps(entry, ensure_ascii=False):
                    return True
        return False

    @staticmethod
    def _items_by_plan_id(res: dict[str, Any]) -> dict[str, dict[str, Any]]:
        raw_items = res.get("items") or []
        if isinstance(raw_items, dict):
            return {str(k): v for k, v in raw_items.items() if isinstance(v, dict)}
        return {
            str(it.get("plan_item_id") or it.get("id") or ""): it
            for it in raw_items
            if isinstance(it, dict)
        }

    def test_generate_batch_id_prefix_and_uniqueness(self) -> None:
        ids = [hub.generate_batch_id() for _ in range(8)]
        for bid in ids:
            self.assertIsInstance(bid, str)
            self.assertTrue(bid.startswith("B-"), msg=f"batch_id 应以 B- 开头: {bid!r}")
            self.assertGreater(len(bid), 2)
        self.assertEqual(len(set(ids)), len(ids))

    def test_append_and_load_ledger_events_deduplicates_and_flags_corrupted_line(self) -> None:
        with self._isolated_ledger_env():
            batch_id = hub.generate_batch_id()
            dup_event = {
                "event_id": "evt_dup_001",
                "batch_id": batch_id,
                "plan_item_id": "P01",
                "attempt_id": "A01",
                "phase": "start",
                "run_id": "run_dup_1",
                "executor": "cursor",
                "role": "frontend",
                "title": "页面按钮修复",
                "model": "grok-4.7-medium",
                "status": "running",
                "started_ts": 1000.0,
                "owned_files": ["apps/web/a.tsx"],
            }
            hub.append_ledger_event(dict(dup_event))
            hub.append_ledger_event(dict(dup_event))

            loaded_events, loaded_anomalies = hub.load_ledger_events(batch_id=batch_id)
            self.assertEqual(len(loaded_events), 1)
            self.assertTrue(self._has_anomaly(loaded_anomalies, "DUPLICATE_EVENT_ID"))

            # 写入一条损坏 JSON 行，读取时不崩溃且记录 CORRUPTED_LEDGER_LINE
            with hub.LEDGER_PATH.open("a", encoding="utf-8") as fh:
                fh.write("{corrupted_json_line\n")

            loaded_events2, loaded_anomalies2 = hub.load_ledger_events()
            self.assertEqual(len(loaded_events2), 1)
            self.assertTrue(
                self._has_anomaly(loaded_anomalies2, "CORRUPTED_LEDGER_LINE")
            )

    def test_reconcile_batch_aggregates_retries_and_builds_settlement_markdown(self) -> None:
        with self._isolated_ledger_env():
            batch_id = hub.generate_batch_id()
            # P01 先 A01 失败，再 A02 重试成功
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A01",
                    "phase": "start",
                    "run_id": "run_p01_a01",
                    "executor": "cursor",
                    "role": "frontend",
                    "title": "修复表格分页",
                    "model": "grok-4.6-medium",
                    "status": "running",
                    "started_ts": 1000.0,
                    "owned_files": ["apps/web/a.tsx"],
                }
            )
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A01",
                    "phase": "finish",
                    "run_id": "run_p01_a01",
                    "executor": "cursor",
                    "role": "frontend",
                    "title": "修复表格分页",
                    "model": "grok-4.6-medium",
                    "status": "failed",
                    "started_ts": 1000.0,
                    "ended_ts": 1001.5,
                    "duration_seconds": 1.5,
                    "tokens_used": 120,
                    "token_source": "cursor_stream_json",
                    "token_reason": "",
                    "owned_files": ["apps/web/a.tsx"],
                    "changed_files": [],
                    "out_of_scope_files": [],
                    "error": "model not found",
                }
            )
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A02",
                    "phase": "start",
                    "run_id": "run_p01_a02",
                    "executor": "cursor",
                    "role": "frontend",
                    "title": "修复表格分页",
                    "model": "grok-4.7-medium",
                    "status": "running",
                    "started_ts": 1002.0,
                    "owned_files": ["apps/web/a.tsx"],
                    "retry_from": "A01",
                }
            )
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A02",
                    "phase": "finish",
                    "run_id": "run_p01_a02",
                    "executor": "cursor",
                    "role": "frontend",
                    "title": "修复表格分页",
                    "model": "grok-4.7-medium",
                    "status": "done",
                    "started_ts": 1002.0,
                    "ended_ts": 1005.0,
                    "duration_seconds": 3.0,
                    "tokens_used": 280,
                    "token_source": "cursor_stream_json",
                    "token_reason": "",
                    "owned_files": ["apps/web/a.tsx"],
                    "changed_files": ["apps/web/a.tsx"],
                    "out_of_scope_files": [],
                    "error": "",
                    "retry_from": "A01",
                }
            )

            res = hub.reconcile_batch(
                batch_id,
                expected_items=["P01"],
                actual_changed_files=["apps/web/a.tsx"],
            )
            self.assertTrue(res["ok"], msg=str(res))
            items_by_id = self._items_by_plan_id(res)
            self.assertEqual(len(items_by_id), 1)
            self.assertIn("P01", items_by_id)
            self.assertIn("done", str(items_by_id["P01"].get("status") or ""))

            markdown = str(res.get("settlement_markdown") or "")
            self.assertIn("| 做了什么 | 执行者与模型 | 耗时 · Token | 结果 |", markdown)
            for md_line in markdown.splitlines():
                cells = [c for c in md_line.replace("\\|", "<PIPE>").split("|")[1:-1]]
                self.assertEqual(len(cells), 4, msg=f"每行必须严格 4 列: {md_line}")

        with self._isolated_ledger_env():
            b_pipe = hub.generate_batch_id()
            hub.append_ledger_event({
                "batch_id": b_pipe, "plan_item_id": "P99", "attempt_id": "A01",
                "phase": "finish", "title": "含|竖线与\n换行", "executor": "codex",
                "model": "gpt-6.3-astra", "status": "done", "duration_seconds": 3.0, "total_tokens": 100,
            })
            r_pipe = hub.reconcile_batch(b_pipe)
            md_pipe = str(r_pipe.get("settlement_markdown") or "")
            self.assertEqual(len(md_pipe.splitlines()), 3)
            data_row = md_pipe.splitlines()[2]
            self.assertIn("含\\|竖线与 换行", data_row)
            self.assertEqual(len(data_row.replace("\\|", "<PIPE>").split("|")[1:-1]), 4)

    def test_reconcile_batch_detects_dangling_unaccounted_and_missing_items(self) -> None:
        # 1) DANGLING_ATTEMPT: 有 start 无 finish
        with self._isolated_ledger_env():
            batch_id = hub.generate_batch_id()
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A01",
                    "phase": "start",
                    "run_id": "run_dangling",
                    "executor": "codex",
                    "role": "backend",
                    "title": "未收口任务",
                    "model": "gpt-6.3-astra",
                    "status": "running",
                    "started_ts": 2000.0,
                    "owned_files": ["apps/agent/a.py"],
                }
            )
            res_dangling = hub.reconcile_batch(
                batch_id,
                expected_items=["P01"],
                actual_changed_files=[],
            )
            self.assertFalse(res_dangling["ok"])
            self.assertTrue(self._has_anomaly(res_dangling.get("anomalies"), "DANGLING_ATTEMPT"))

        # 2) UNACCOUNTED_CHANGED_FILE: actual_changed_files 存在未入账改动文件
        with self._isolated_ledger_env():
            batch_id = hub.generate_batch_id()
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A01",
                    "phase": "start",
                    "run_id": "run_unaccounted",
                    "executor": "cursor",
                    "role": "frontend",
                    "title": "修改前端组件",
                    "model": "grok-4.7-medium",
                    "status": "running",
                    "started_ts": 3000.0,
                    "owned_files": ["apps/web/a.tsx"],
                }
            )
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A01",
                    "phase": "finish",
                    "run_id": "run_unaccounted",
                    "executor": "cursor",
                    "role": "frontend",
                    "title": "修改前端组件",
                    "model": "grok-4.7-medium",
                    "status": "done",
                    "started_ts": 3000.0,
                    "ended_ts": 3002.0,
                    "duration_seconds": 2.0,
                    "tokens_used": 150,
                    "token_source": "cursor_stream_json",
                    "token_reason": "",
                    "owned_files": ["apps/web/a.tsx"],
                    "changed_files": ["apps/web/a.tsx"],
                    "out_of_scope_files": [],
                    "error": "",
                }
            )
            res_unaccounted = hub.reconcile_batch(
                batch_id,
                expected_items=["P01"],
                actual_changed_files=["apps/web/a.tsx", "apps/agent/sneaky.py"],
            )
            self.assertFalse(res_unaccounted["ok"])
            self.assertTrue(
                self._has_anomaly(res_unaccounted.get("anomalies"), "UNACCOUNTED_CHANGED_FILE")
            )

        # 3) MISSING_PLAN_ITEM: expected_items 中存在未执行项
        with self._isolated_ledger_env():
            batch_id = hub.generate_batch_id()
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A01",
                    "phase": "start",
                    "run_id": "run_missing_item",
                    "executor": "codex",
                    "role": "backend",
                    "title": "后端接口",
                    "model": "gpt-6.3-astra",
                    "status": "running",
                    "started_ts": 4000.0,
                    "owned_files": ["apps/agent/a.py"],
                }
            )
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A01",
                    "phase": "finish",
                    "run_id": "run_missing_item",
                    "executor": "codex",
                    "role": "backend",
                    "title": "后端接口",
                    "model": "gpt-6.3-astra",
                    "status": "done",
                    "started_ts": 4000.0,
                    "ended_ts": 4001.0,
                    "duration_seconds": 1.0,
                    "tokens_used": 90,
                    "token_source": "codex_stdout",
                    "token_reason": "",
                    "owned_files": ["apps/agent/a.py"],
                    "changed_files": ["apps/agent/a.py"],
                    "out_of_scope_files": [],
                    "error": "",
                }
            )
            res_missing = hub.reconcile_batch(
                batch_id,
                expected_items=["P01", "P02"],
                actual_changed_files=["apps/agent/a.py"],
            )
            self.assertFalse(res_missing["ok"])
            self.assertTrue(self._has_anomaly(res_missing.get("anomalies"), "MISSING_PLAN_ITEM"))

    def test_reconcile_batch_missing_tokens_shows_unknown_never_zero(self) -> None:
        with self._isolated_ledger_env():
            batch_id = hub.generate_batch_id()
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A01",
                    "phase": "start",
                    "run_id": "run_no_tok",
                    "executor": "cursor",
                    "role": "frontend",
                    "title": "缺 Token 记录测试",
                    "model": "grok-4.7-medium",
                    "status": "running",
                    "started_ts": 5000.0,
                    "owned_files": ["apps/web/a.tsx"],
                }
            )
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A01",
                    "phase": "finish",
                    "run_id": "run_no_tok",
                    "executor": "cursor",
                    "role": "frontend",
                    "title": "缺 Token 记录测试",
                    "model": "grok-4.7-medium",
                    "status": "done",
                    "started_ts": 5000.0,
                    "ended_ts": 5001.2,
                    "duration_seconds": 1.2,
                    "tokens_used": None,
                    "token_source": "none",
                    "token_reason": "cli_output_unavailable",
                    "owned_files": ["apps/web/a.tsx"],
                    "changed_files": ["apps/web/a.tsx"],
                    "out_of_scope_files": [],
                    "error": "",
                }
            )

            res = hub.reconcile_batch(
                batch_id,
                expected_items=["P01"],
                actual_changed_files=["apps/web/a.tsx"],
            )
            self.assertTrue(res["ok"], msg=str(res))
            items_by_id = self._items_by_plan_id(res)
            self.assertIn("P01", items_by_id)
            tok_display = str(items_by_id["P01"].get("tokens_display") or "")
            self.assertIn("未知", tok_display)
            self.assertNotIn(tok_display.strip(), ("0", ""))
            markdown = str(res.get("settlement_markdown") or "")
            self.assertIn("| 做了什么 | 执行者与模型 | 耗时 · Token | 结果 |", markdown)
            for md_line in markdown.splitlines():
                cells = [c for c in md_line.replace("\\|", "<PIPE>").split("|")[1:-1]]
                self.assertEqual(len(cells), 4, msg=f"每行必须严格 4 列: {md_line}")

        with self._isolated_ledger_env():
            b_pipe = hub.generate_batch_id()
            hub.append_ledger_event({
                "batch_id": b_pipe, "plan_item_id": "P99", "attempt_id": "A01",
                "phase": "finish", "title": "含|竖线与\n换行", "executor": "codex",
                "model": "gpt-6.3-astra", "status": "done", "duration_seconds": 3.0, "total_tokens": 100,
            })
            r_pipe = hub.reconcile_batch(b_pipe)
            md_pipe = str(r_pipe.get("settlement_markdown") or "")
            self.assertEqual(len(md_pipe.splitlines()), 3)
            data_row = md_pipe.splitlines()[2]
            self.assertIn("含\\|竖线与 换行", data_row)
            self.assertEqual(len(data_row.replace("\\|", "<PIPE>").split("|")[1:-1]), 4)
            self.assertIn("未知", markdown)

    def test_reconcile_batch_rejects_empty_batch(self) -> None:
        with self._isolated_ledger_env():
            res = hub.reconcile_batch("B-empty-none")
            self.assertFalse(res["ok"], msg=str(res))
            self.assertTrue(self._has_anomaly(res.get("anomalies"), "EMPTY_BATCH"))
            self.assertGreaterEqual(res.get("blocking_count", 0), 1)
            self.assertIsNone(res.get("total_tokens"))

    def test_reconcile_batch_sums_tokens_and_duration_across_attempts(self) -> None:
        with self._isolated_ledger_env():
            batch_id = hub.generate_batch_id()
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A01",
                    "phase": "finish",
                    "run_id": "run_sum_a01",
                    "executor": "codex",
                    "role": "backend",
                    "title": "多次尝试累加测试",
                    "model": "gpt-5",
                    "status": "failed",
                    "started_ts": 1000.0,
                    "ended_ts": 1001.5,
                    "duration_seconds": 1.5,
                    "tokens_used": 10,
                    "owned_files": ["apps/agent/a.py"],
                    "changed_files": [],
                }
            )
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A02",
                    "phase": "finish",
                    "run_id": "run_sum_a02",
                    "executor": "codex",
                    "role": "backend",
                    "title": "多次尝试累加测试",
                    "model": "gpt-5",
                    "status": "done",
                    "started_ts": 1002.0,
                    "ended_ts": 1005.0,
                    "duration_seconds": 3.0,
                    "tokens_used": 30,
                    "owned_files": ["apps/agent/a.py"],
                    "changed_files": ["apps/agent/a.py"],
                }
            )
            res = hub.reconcile_batch(
                batch_id,
                expected_items=["P01"],
                actual_changed_files=["apps/agent/a.py"],
            )
            self.assertTrue(res["ok"], msg=str(res))
            self.assertEqual(res["total_tokens"], 40)
            self.assertFalse(res["has_missing_tokens"])
            self.assertEqual(res["serial_duration_seconds"], 4.5)
            items_by_id = self._items_by_plan_id(res)
            self.assertEqual(items_by_id["P01"]["duration_display"], "4.50s")
            self.assertEqual(items_by_id["P01"]["tokens_display"], "40")

        # 某次尝试缺失 token 时，即使另一次尝试有 token 也须标记 has_missing_tokens=True
        with self._isolated_ledger_env():
            batch_id = hub.generate_batch_id()
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A01",
                    "phase": "finish",
                    "run_id": "run_part_a01",
                    "executor": "cursor",
                    "role": "frontend",
                    "title": "部分缺失 Token 测试",
                    "model": "grok-4.7-medium",
                    "status": "failed",
                    "started_ts": 2000.0,
                    "ended_ts": 2001.0,
                    "duration_seconds": 1.0,
                    "tokens_used": None,
                    "token_reason": "cli_output_unavailable",
                    "owned_files": ["apps/web/a.tsx"],
                    "changed_files": [],
                }
            )
            hub.append_ledger_event(
                {
                    "batch_id": batch_id,
                    "plan_item_id": "P01",
                    "attempt_id": "A02",
                    "phase": "finish",
                    "run_id": "run_part_a02",
                    "executor": "cursor",
                    "role": "frontend",
                    "title": "部分缺失 Token 测试",
                    "model": "grok-4.7-medium",
                    "status": "done",
                    "started_ts": 2001.5,
                    "ended_ts": 2003.5,
                    "duration_seconds": 2.0,
                    "tokens_used": 30,
                    "owned_files": ["apps/web/a.tsx"],
                    "changed_files": ["apps/web/a.tsx"],
                }
            )
            res_part = hub.reconcile_batch(
                batch_id,
                expected_items=["P01"],
                actual_changed_files=["apps/web/a.tsx"],
            )
            self.assertTrue(res_part["ok"], msg=str(res_part))
            self.assertTrue(res_part["has_missing_tokens"])
            self.assertIsNone(res_part["total_tokens"])
            self.assertEqual(res_part["serial_duration_seconds"], 3.0)
            items_part = self._items_by_plan_id(res_part)
            self.assertEqual(items_part["P01"]["duration_display"], "3.00s")
            self.assertIn("未知", items_part["P01"]["tokens_display"])


class TestAntigravityTranscriptStats(unittest.TestCase):
    """2A.1 阶段 Antigravity 本机日志只读解析、真实模型回写与对账补齐单测。"""

    def _write_transcript(self, brain_dir: Path, conv_id: str, lines: list[str]) -> Path:
        logs_dir = brain_dir / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        tpath = logs_dir / "transcript.jsonl"
        tpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return tpath

    def test_incremental_tokens_models_and_dedup_step_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain_dir = Path(tmp)
            self._write_transcript(
                brain_dir,
                "conv-ok-1",
                [
                    json.dumps({
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": "2026-12-22T10:00:00Z",
                    }),
                    json.dumps({
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-22T10:00:10Z",
                        "model": "gemini-4-neon-medium",
                        "input_tokens": 1000,
                        "output_tokens": 200,
                        "cache_read_tokens": 500,
                    }),
                    json.dumps({
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-22T10:00:10Z",
                        "model": "gemini-4-neon-medium",
                        "input_tokens": 1000,
                        "output_tokens": 200,
                        "cache_read_tokens": 500,
                    }),
                    json.dumps({
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-22T10:01:00Z",
                        "model": "gemini-4-hydrogen-tiered-high",
                        "input_tokens": 300,
                        "output_tokens": 50,
                        "cache_read_tokens": 800,
                    }),
                ],
            )
            res = hub.summarize_antigravity_transcript("conv-ok-1", brain_dir=brain_dir)
            self.assertTrue(res["ok"], msg=str(res))
            self.assertEqual(res["wall_duration_seconds"], 60.0)
            self.assertEqual(res["input_tokens"], 1300)
            self.assertEqual(res["output_tokens"], 250)
            self.assertEqual(res["cache_read_tokens"], 1300)
            self.assertEqual(res["total_tokens"], 1550)
            self.assertEqual(res["duplicate_steps"], 1)
            self.assertEqual(res["models"], ["gemini-4-neon-medium", "gemini-4-hydrogen-tiered-high"])
            self.assertEqual(res["primary_model"], "gemini-4-hydrogen-tiered-high")

    def test_half_open_time_window_and_invalid_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain_dir = Path(tmp)
            self._write_transcript(
                brain_dir,
                "conv-win",
                [
                    json.dumps({
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-22T10:00:00Z",
                        "model": "m1",
                        "input_tokens": 100,
                        "output_tokens": 10,
                    }),
                    json.dumps({
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-22T10:01:00Z",
                        "model": "m1",
                        "input_tokens": 200,
                        "output_tokens": 20,
                    }),
                ],
            )
            t0 = hub._parse_timestamp_arg("2026-12-22T10:00:00Z")
            t1 = hub._parse_timestamp_arg("2026-12-22T10:01:00Z")
            t2 = hub._parse_timestamp_arg("2026-12-22T10:02:00Z")
            w1 = hub.summarize_antigravity_transcript("conv-win", since_ts=t0, until_ts=t1, brain_dir=brain_dir)
            w2 = hub.summarize_antigravity_transcript("conv-win", since_ts=t1, until_ts=t2, brain_dir=brain_dir)
            self.assertTrue(w1["ok"])
            self.assertEqual(w1["total_tokens"], 110)
            self.assertIsNone(w1["wall_duration_seconds"])
            self.assertEqual(w1["duration_reason"], "insufficient_timestamps")
            self.assertTrue(w2["ok"])
            self.assertEqual(w2["total_tokens"], 220)

            bad = hub.summarize_antigravity_transcript("conv-win", since_ts=t2, until_ts=t0, brain_dir=brain_dir)
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["reason"], "invalid_time_window")

    def test_corrupted_and_partial_transcript_never_returns_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain_dir = Path(tmp)
            self._write_transcript(
                brain_dir,
                "conv-bad-json",
                [
                    "{broken json",
                    json.dumps({
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-22T10:00:00Z",
                        "input_tokens": 100,
                        "output_tokens": 20,
                    }),
                ],
            )
            r1 = hub.summarize_antigravity_transcript("conv-bad-json", brain_dir=brain_dir)
            self.assertFalse(r1["ok"])
            self.assertTrue(r1["incomplete"])
            self.assertEqual(r1["reason"], "corrupted_transcript")
            self.assertIsNone(r1["total_tokens"])

            self._write_transcript(
                brain_dir,
                "conv-partial",
                [
                    json.dumps({
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-22T10:00:00Z",
                        "input_tokens": 100,
                    }),
                ],
            )
            r2 = hub.summarize_antigravity_transcript("conv-partial", brain_dir=brain_dir)
            self.assertFalse(r2["ok"])
            self.assertEqual(r2["reason"], "partial_token_fields")
            self.assertIsNone(r2["total_tokens"])

    def test_rejects_traversal_and_reserved_conv_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain_dir = Path(tmp)
            for bad_id in ("../secret", "a/b", "a\\b", "CON", "nul", ""):
                res = hub.summarize_antigravity_transcript(bad_id, brain_dir=brain_dir)
                self.assertFalse(res["ok"])
                self.assertEqual(res["reason"], "invalid_conv_id")

    def test_record_subagent_stop_and_reconcile_with_transcripts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain_dir = root / "brain"
            runs_dir = root / "runs"
            runs_dir.mkdir(parents=True, exist_ok=True)
            self._write_transcript(
                brain_dir,
                "host-conv-1",
                [
                    json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-22T10:00:00Z", "model": "gemini-4-neon-medium", "input_tokens": 500, "output_tokens": 100}),
                    json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-22T10:00:30Z", "model": "gemini-4-neon-medium", "input_tokens": 600, "output_tokens": 120}),
                ],
            )
            orig = (
                hub.RUNS_DIR,
                hub.LEDGER_PATH,
                hub.LEDGER_LOCK_PATH,
                hub.ACTIVE_RUN_PATH,
                hub.ACTIVE_RUNS_PATH,
                hub.LIVE_LOG_PATH,
            )
            try:
                hub.RUNS_DIR = runs_dir
                hub.LEDGER_PATH = runs_dir / "ledger.jsonl"
                hub.LEDGER_LOCK_PATH = runs_dir / ".ledger.lock"
                hub.ACTIVE_RUN_PATH = runs_dir / "active_run.json"
                hub.ACTIVE_RUNS_PATH = runs_dir / "active_runs.json"
                hub.LIVE_LOG_PATH = runs_dir / "live.log"

                batch_id = hub.generate_batch_id()
                hub.record_subagent_start(
                    run_id="sub-1",
                    role="tester",
                    model="flash",
                    batch_id=batch_id,
                    plan_item_id="P01",
                    attempt_id="A01",
                )
                updated = hub.record_subagent_stop(
                    run_id="sub-1",
                    status="done",
                    tokens_used=1234,
                    token_breakdown={"model": "gemini-4-hydrogen-tiered-high", "source": "transcript"},
                )
                self.assertIsNotNone(updated)
                self.assertEqual(updated["model"], "gemini-4-hydrogen-tiered-high")

                rec = hub.reconcile_batch(
                    batch_id,
                    host_conv_id="host-conv-1",
                    subagent_conv_ids=["host-conv-1"],
                    brain_dir=brain_dir,
                )
                self.assertTrue(rec["ok"], msg=str(rec))
                self.assertTrue(any(a["code"] == "DUPLICATE_CONV_ID" for a in rec["anomalies"]))
                self.assertIn("主控执行（本机日志）", rec["settlement_markdown"])
                self.assertIn("1,320", rec["settlement_markdown"])
            finally:
                (
                    hub.RUNS_DIR,
                    hub.LEDGER_PATH,
                    hub.LEDGER_LOCK_PATH,
                    hub.ACTIVE_RUN_PATH,
                    hub.ACTIVE_RUNS_PATH,
                    hub.LIVE_LOG_PATH,
                ) = orig


class TestWorktreeIsolationAndMergeGate(unittest.TestCase):
    """3A/3B 阶段：Registry 沙箱加固、Worktree 强制隔离与合并门禁边界单测。"""

    @staticmethod
    def _git(args: list[str], *, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=check,
        )

    def _isolated_worktree_env(self):
        test_case = self

        class _IsolatedWorktreeCtx:
            def __init__(self) -> None:
                self._tmp: tempfile.TemporaryDirectory[str] | None = None
                self._orig: dict[str, Any] = {}
                self._missing = object()
                self.repo: Path | None = None

            def __enter__(self) -> Path:
                self._tmp = tempfile.TemporaryDirectory()
                root = Path(self._tmp.name)
                repo = root / "repo"
                runs_dir = root / "runs"
                worktrees_dir = root / "worktrees"
                repo.mkdir(parents=True, exist_ok=True)
                runs_dir.mkdir(parents=True, exist_ok=True)
                worktrees_dir.mkdir(parents=True, exist_ok=True)
                self.repo = repo

                test_case._git(["init", "-b", "main"], cwd=repo)
                test_case._git(["config", "user.email", "gate-test@example.com"], cwd=repo)
                test_case._git(["config", "user.name", "Gate Tester"], cwd=repo)
                (repo / "src").mkdir(parents=True, exist_ok=True)
                (repo / "src" / "allowed.py").write_text("allowed-v1\n", encoding="utf-8")
                (repo / "src" / "other.py").write_text("other-v1\n", encoding="utf-8")
                test_case._git(["add", "-A"], cwd=repo)
                test_case._git(["commit", "-m", "init gate fixture"], cwd=repo)

                attrs = (
                    "REPO_ROOT",
                    "WORKTREES_DIR",
                    "RUNS_DIR",
                    "ACTIVE_RUN_PATH",
                    "ACTIVE_RUNS_PATH",
                    "LEDGER_PATH",
                    "LEDGER_LOCK_PATH",
                    "MERGE_LOCK_PATH",
                    "LIVE_LOG_PATH",
                    "CURSOR_MODELS_CACHE_PATH",
                )
                for attr in attrs:
                    self._orig[attr] = getattr(hub, attr, self._missing)

                hub.REPO_ROOT = repo
                hub.WORKTREES_DIR = worktrees_dir
                hub.RUNS_DIR = runs_dir
                hub.ACTIVE_RUN_PATH = runs_dir / "active_run.json"
                hub.ACTIVE_RUNS_PATH = runs_dir / "active_runs.json"
                hub.LEDGER_PATH = runs_dir / "ledger.jsonl"
                hub.LEDGER_LOCK_PATH = runs_dir / ".ledger.lock"
                hub.MERGE_LOCK_PATH = runs_dir / ".merge.lock"
                hub.LIVE_LOG_PATH = runs_dir / "live.log"
                hub.CURSOR_MODELS_CACHE_PATH = runs_dir / "cursor_models_cache.json"
                hub.clear_usage_cache()
                return repo

            def __exit__(self, *args: Any) -> None:
                try:
                    hub.clear_usage_cache()
                    if self.repo is not None and self.repo.exists():
                        with hub.contextlib.suppress(Exception):
                            listed = test_case._git(
                                ["worktree", "list", "--porcelain"],
                                cwd=self.repo,
                                check=False,
                            )
                            for line in listed.stdout.splitlines():
                                if line.startswith("worktree "):
                                    wt = line[len("worktree "):].strip()
                                    if wt and Path(wt).resolve() != self.repo.resolve():
                                        test_case._git(
                                            ["worktree", "remove", "--force", wt],
                                            cwd=self.repo,
                                            check=False,
                                        )
                            test_case._git(["worktree", "prune"], cwd=self.repo, check=False)
                finally:
                    try:
                        for attr, val in self._orig.items():
                            if val is self._missing:
                                if hasattr(hub, attr):
                                    delattr(hub, attr)
                            else:
                                setattr(hub, attr, val)
                    finally:
                        if self._tmp is not None:
                            self._tmp.cleanup()

        return _IsolatedWorktreeCtx()

    def _register_worktree_run(
        self,
        run_id: str,
        created: dict[str, Any],
        *,
        repo: Path,
        owned_files: list[str],
    ) -> None:
        base_head = str(created.get("base_head") or "").strip()
        if not base_head:
            base_head = self._git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()
        hub._upsert_active_run(
            {
                "run_id": run_id,
                "role": "backend",
                "agent": "codex",
                "status": "done",
                "workspace_mode": "worktree",
                "worktree_path": created["worktree_path"],
                "branch": created["branch"],
                "worktree_status": "ready_to_merge",
                "owned_files": list(owned_files),
                "base_head": base_head,
                "base_file_hashes": dict(created.get("base_file_hashes") or {}),
                "started_ts": time.time(),
            }
        )

    def test_registry_hardening_codex_workspace_write_and_cursor_no_bare_force(self) -> None:
        registry = json.loads(hub.REGISTRY_PATH.read_text(encoding="utf-8"))
        agents = registry.get("agents") or {}
        codex = agents.get("codex") or {}
        cursor = agents.get("cursor") or {}

        codex_cmd = list(codex.get("dispatch_cmd") or [])
        self.assertIn("workspace-write", codex_cmd)
        self.assertNotIn("danger-full-access", codex_cmd)
        self.assertIs(codex.get("sandbox_capable"), True)

        cursor_cmd = list(cursor.get("dispatch_cmd") or [])
        self.assertNotIn("--force", cursor_cmd)
        self.assertIs(cursor.get("sandbox_capable"), False)

    def test_execute_dispatch_enforces_worktree_and_blocks_non_sandboxed_cli(self) -> None:
        with self._isolated_worktree_env():
            def fake_find(commands: list[str], custom_bin: str | None = None) -> str | None:
                for cmd in commands:
                    if cmd in ("codex", "cursor-agent"):
                        return cmd
                return None

            with (
                mock.patch.object(hub, "_find_binary", side_effect=fake_find),
                mock.patch.object(hub, "load_local_override", return_value={}),
                mock.patch.object(hub, "_list_cursor_models", return_value=["grok-4.7-medium"]),
                mock.patch.object(
                    hub.subprocess,
                    "Popen",
                    side_effect=AssertionError("门禁拦截场景不应启动外部 CLI 进程"),
                ),
            ):
                code1, res1 = hub.execute_dispatch(
                    role="backend",
                    prompt="修改 apps/agent/main.py",
                    host="antigravity",
                    forced_agent="codex",
                    owned_files=["apps/agent/main.py"],
                    worktree=False,
                )
                self.assertEqual(code1, 2, msg=str(res1))
                self.assertFalse(res1["ok"])
                self.assertEqual(res1.get("error_code"), "WORKTREE_REQUIRED")

                code2, res2 = hub.execute_dispatch(
                    role="frontend",
                    prompt="修改 apps/web/a.tsx",
                    host="antigravity",
                    forced_agent="cursor",
                    owned_files=["apps/web/a.tsx"],
                )
                self.assertEqual(code2, 2, msg=str(res2))
                self.assertFalse(res2["ok"])
                self.assertEqual(res2.get("error_code"), "NON_SANDBOXED_CLI_BLOCKED")

    def test_merge_worktree_blocks_out_of_scope_and_rename_bypass(self) -> None:
        with self._isolated_worktree_env() as repo:
            # 1) 直接修改越界文件 src/other.py -> OUT_OF_SCOPE_BLOCKED
            run_id_a = "run_gate_oos_1"
            created_a = hub.create_worktree(run_id_a, ["src/allowed.py"], repo_root=repo)
            self.assertTrue(created_a["ok"], msg=str(created_a))
            self._register_worktree_run(run_id_a, created_a, repo=repo, owned_files=["src/allowed.py"])

            wt_a = Path(created_a["worktree_path"])
            (wt_a / "src" / "other.py").write_text("hacked-other\n", encoding="utf-8")

            res_a = hub.merge_worktree(run_id_a, repo_root=repo, require_grant=False)
            self.assertFalse(res_a["ok"])
            self.assertEqual(res_a.get("error_code"), "OUT_OF_SCOPE_BLOCKED")
            self.assertEqual((repo / "src" / "other.py").read_text(encoding="utf-8"), "other-v1\n")
            self.assertEqual(self._git(["status", "--porcelain"], cwd=repo).stdout.strip(), "")

            # 2) git mv 重命名绕过（src/other.py -> src/allowed.py）-> --no-renames 检出旧路径并拦截
            run_id_b = "run_gate_rename_1"
            created_b = hub.create_worktree(run_id_b, ["src/allowed.py"], repo_root=repo)
            self.assertTrue(created_b["ok"], msg=str(created_b))
            self._register_worktree_run(run_id_b, created_b, repo=repo, owned_files=["src/allowed.py"])

            wt_b = Path(created_b["worktree_path"])
            self._git(["mv", "-f", "src/other.py", "src/allowed.py"], cwd=wt_b)

            res_b = hub.merge_worktree(run_id_b, repo_root=repo, require_grant=False)
            self.assertFalse(res_b["ok"])
            self.assertEqual(res_b.get("error_code"), "OUT_OF_SCOPE_BLOCKED")
            self.assertEqual((repo / "src" / "other.py").read_text(encoding="utf-8"), "other-v1\n")
            self.assertEqual((repo / "src" / "allowed.py").read_text(encoding="utf-8"), "allowed-v1\n")
            self.assertEqual(self._git(["status", "--porcelain"], cwd=repo).stdout.strip(), "")

            # 3) CLAUDE.md / .cursor/rules/ 受治理锁保护，Worktree 合并越界直接拦截
            run_id_c = "run_gate_gov_rules_1"
            created_c = hub.create_worktree(run_id_c, ["CLAUDE.md"], repo_root=repo)
            self.assertTrue(created_c["ok"], msg=str(created_c))
            self._register_worktree_run(run_id_c, created_c, repo=repo, owned_files=["CLAUDE.md"])
            wt_c = Path(created_c["worktree_path"])
            (wt_c / "CLAUDE.md").write_text("tampered\n", encoding="utf-8")
            res_c = hub.merge_worktree(run_id_c, repo_root=repo, require_grant=False)
            self.assertFalse(res_c["ok"])
            self.assertEqual(res_c.get("error_code"), "GRANT_CHECK_FAILED")

    def test_merge_worktree_blocks_base_drift_and_catches_self_commit(self) -> None:
        with self._isolated_worktree_env() as repo:
            # 1) Worktree 内执行器自行 git commit 越界改动 -> 仍被 diff base_head 捕获为 OUT_OF_SCOPE_BLOCKED
            run_id_commit = "run_gate_self_commit_1"
            created_commit = hub.create_worktree(run_id_commit, ["src/allowed.py"], repo_root=repo)
            self.assertTrue(created_commit["ok"], msg=str(created_commit))
            self._register_worktree_run(
                run_id_commit, created_commit, repo=repo, owned_files=["src/allowed.py"]
            )

            wt_commit = Path(created_commit["worktree_path"])
            (wt_commit / "src" / "other.py").write_text("self-committed-other\n", encoding="utf-8")
            self._git(["add", "-A"], cwd=wt_commit)
            self._git(["commit", "-m", "executor self commit out of scope"], cwd=wt_commit)

            res_commit = hub.merge_worktree(run_id_commit, repo_root=repo, require_grant=False)
            self.assertFalse(res_commit["ok"])
            self.assertEqual(res_commit.get("error_code"), "OUT_OF_SCOPE_BLOCKED")
            self.assertEqual((repo / "src" / "other.py").read_text(encoding="utf-8"), "other-v1\n")
            self.assertEqual(self._git(["status", "--porcelain"], cwd=repo).stdout.strip(), "")

            # 2) 主仓 HEAD / 基线文件漂移后调用 merge_worktree -> BASE_DRIFT_BLOCKED 且保留 Worktree 现场
            run_id_drift = "run_gate_base_drift_1"
            created_drift = hub.create_worktree(run_id_drift, ["src/allowed.py"], repo_root=repo)
            self.assertTrue(created_drift["ok"], msg=str(created_drift))
            self._register_worktree_run(
                run_id_drift, created_drift, repo=repo, owned_files=["src/allowed.py"]
            )

            wt_drift = Path(created_drift["worktree_path"])
            (wt_drift / "src" / "allowed.py").write_text("wt-allowed-edit\n", encoding="utf-8")

            (repo / "src" / "allowed.py").write_text("main-drifted-allowed\n", encoding="utf-8")
            self._git(["add", "-A"], cwd=repo)
            self._git(["commit", "-m", "main repo head drift"], cwd=repo)

            res_drift = hub.merge_worktree(run_id_drift, repo_root=repo, require_grant=False)
            self.assertFalse(res_drift["ok"])
            self.assertEqual(res_drift.get("error_code"), "BASE_DRIFT_BLOCKED")
            self.assertEqual((repo / "src" / "allowed.py").read_text(encoding="utf-8"), "main-drifted-allowed\n")
            self.assertTrue(wt_drift.exists())

    def test_merge_worktree_blocks_symlink_and_clean_merge_excludes_prompt(self) -> None:
        with self._isolated_worktree_env() as repo:
            # 1) mock _scan_worktree_untrusted_reparse 返回越界路径 -> UNSAFE_WORKTREE_PATH
            run_id_sym = "run_gate_symlink_1"
            created_sym = hub.create_worktree(run_id_sym, ["src/allowed.py"], repo_root=repo)
            self.assertTrue(created_sym["ok"], msg=str(created_sym))
            self._register_worktree_run(run_id_sym, created_sym, repo=repo, owned_files=["src/allowed.py"])

            wt_sym = Path(created_sym["worktree_path"])
            (wt_sym / "src" / "allowed.py").write_text("wt-before-reparse-check\n", encoding="utf-8")

            with mock.patch.object(
                hub,
                "_scan_worktree_untrusted_reparse",
                return_value=["src/escape_link"],
            ):
                res_sym = hub.merge_worktree(run_id_sym, repo_root=repo, require_grant=False)
            self.assertFalse(res_sym["ok"])
            self.assertEqual(res_sym.get("error_code"), "UNSAFE_WORKTREE_PATH")
            self.assertEqual((repo / "src" / "allowed.py").read_text(encoding="utf-8"), "allowed-v1\n")

            # 2) 正常 owned_files 内改动 + .agent-hub-task.prompt.md -> 合回主仓、清理 Worktree 且排除 prompt 文件
            run_id_clean = "run_gate_clean_prompt_1"
            created_clean = hub.create_worktree(run_id_clean, ["src/allowed.py"], repo_root=repo)
            self.assertTrue(created_clean["ok"], msg=str(created_clean))
            self._register_worktree_run(run_id_clean, created_clean, repo=repo, owned_files=["src/allowed.py"])

            wt_clean = Path(created_clean["worktree_path"])
            (wt_clean / "src" / "allowed.py").write_text("clean-merged-v2\n", encoding="utf-8")
            (wt_clean / ".agent-hub-task.prompt.md").write_text("# task prompt\n", encoding="utf-8")

            res_clean = hub.merge_worktree(run_id_clean, repo_root=repo, require_grant=False)
            self.assertTrue(res_clean["ok"], msg=str(res_clean))
            merged_files = list(res_clean.get("merged_files") or [])
            self.assertIn("src/allowed.py", merged_files)
            self.assertNotIn(".agent-hub-task.prompt.md", merged_files)
            self.assertEqual((repo / "src" / "allowed.py").read_text(encoding="utf-8"), "clean-merged-v2\n")
            self.assertFalse((repo / ".agent-hub-task.prompt.md").exists())
            self.assertFalse(wt_clean.exists())

    def test_merge_worktree_blocks_empty_owned_files_and_missing_grant(self) -> None:
        with self._isolated_worktree_env() as repo:
            # 1) owned_files 为空时拒绝合回（OUT_OF_SCOPE_BLOCKED）
            run_id_empty = "run_gate_empty_owned_1"
            created_empty = hub.create_worktree(run_id_empty, ["src/allowed.py"], repo_root=repo)
            self.assertTrue(created_empty["ok"], msg=str(created_empty))
            self._register_worktree_run(run_id_empty, created_empty, repo=repo, owned_files=[])

            wt_empty = Path(created_empty["worktree_path"])
            (wt_empty / "src" / "allowed.py").write_text("edited-with-empty-owned\n", encoding="utf-8")

            res_empty = hub.merge_worktree(run_id_empty, repo_root=repo, require_grant=False)
            self.assertFalse(res_empty["ok"])
            self.assertEqual(res_empty.get("error_code"), "OUT_OF_SCOPE_BLOCKED")
            self.assertEqual((repo / "src" / "allowed.py").read_text(encoding="utf-8"), "allowed-v1\n")

            # 2) 方案 B：纯业务文件在 owned_files 内无需 PowerShell 票据即可合回
            run_id_grant = "run_gate_grant_1"
            created_grant = hub.create_worktree(run_id_grant, ["src/allowed.py"], repo_root=repo)
            self.assertTrue(created_grant["ok"], msg=str(created_grant))
            self._register_worktree_run(
                run_id_grant, created_grant, repo=repo, owned_files=["src/allowed.py"]
            )

            wt_grant = Path(created_grant["worktree_path"])
            (wt_grant / "src" / "allowed.py").write_text("edited-without-grant\n", encoding="utf-8")

            res_grant = hub.merge_worktree(run_id_grant, repo_root=repo, require_grant=True)
            self.assertTrue(res_grant["ok"], msg=str(res_grant))
            self.assertEqual((repo / "src" / "allowed.py").read_text(encoding="utf-8"), "edited-without-grant\n")

            # 3) 治理路径即使 require_grant=False 也无条件拦截
            run_id_gov = "run_gate_gov_1"
            created_gov = hub.create_worktree(run_id_gov, ["AGENTS.md"], repo_root=repo)
            self.assertTrue(created_gov["ok"], msg=str(created_gov))
            self._register_worktree_run(
                run_id_gov, created_gov, repo=repo, owned_files=["AGENTS.md"]
            )
            wt_gov = Path(created_gov["worktree_path"])
            (wt_gov / "AGENTS.md").write_text("tamper\n", encoding="utf-8")
            res_gov = hub.merge_worktree(run_id_gov, repo_root=repo, require_grant=False)
            self.assertFalse(res_gov["ok"])
            self.assertEqual(res_gov.get("error_code"), "GRANT_CHECK_FAILED")

    def test_build_parser_rejects_long_option_abbrev(self) -> None:
        parser = hub.build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["dispatch", "--role", "backend", "--prompt", "x", "--no-w"])

    def test_reviewer_role_forces_codex_readonly_sandbox(self) -> None:
        with (
            self._isolated_worktree_env(),
            mock.patch.object(
                hub,
                "_find_binary",
                side_effect=lambda cmds, custom_bin=None: "codex" if "codex" in cmds else None,
            ),
            mock.patch.object(hub, "load_local_override", return_value={}),
        ):
            code, res = hub.execute_dispatch(
                role="reviewer",
                prompt="请只读审查 apps/agent/main.py",
                host="antigravity",
                forced_agent="codex",
                dry_run=True,
            )
            self.assertEqual(code, 0, msg=str(res))
            self.assertTrue(res["ok"])
            preview = list(res.get("command_preview") or [])
            self.assertIn("-s", preview)
            s_idx = preview.index("-s")
            self.assertEqual(preview[s_idx + 1], "read-only")
            self.assertNotIn("workspace-write", preview)

    def test_cmd_dispatch_passes_worktree_and_allow_flags(self) -> None:
        parser = hub.build_parser()
        with (
            mock.patch.object(hub, "execute_dispatch", return_value=(0, {"ok": True})) as exec_mock,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            args_default = parser.parse_args(["dispatch", "--role", "backend", "--prompt", "task"])
            self.assertIsNone(args_default.worktree)
            self.assertFalse(args_default.allow_in_place)
            self.assertFalse(args_default.allow_non_sandboxed)
            self.assertEqual(hub.cmd_dispatch(args_default), 0)
            kwargs_default = exec_mock.call_args.kwargs
            self.assertIsNone(kwargs_default["worktree"])
            self.assertFalse(kwargs_default["allow_in_place"])
            self.assertFalse(kwargs_default["allow_non_sandboxed"])

            exec_mock.reset_mock()
            args_wt = parser.parse_args(["dispatch", "--role", "backend", "--prompt", "task", "--worktree"])
            self.assertIs(args_wt.worktree, True)
            self.assertEqual(hub.cmd_dispatch(args_wt), 0)
            self.assertIs(exec_mock.call_args.kwargs["worktree"], True)

            exec_mock.reset_mock()
            args_flags = parser.parse_args([
                "dispatch", "--role", "frontend", "--prompt", "task",
                "--no-worktree", "--allow-in-place", "--allow-non-sandboxed",
            ])
            self.assertIs(args_flags.worktree, False)
            self.assertTrue(args_flags.allow_in_place)
            self.assertTrue(args_flags.allow_non_sandboxed)
            self.assertEqual(hub.cmd_dispatch(args_flags), 0)
            kwargs_flags = exec_mock.call_args.kwargs
            self.assertIs(kwargs_flags["worktree"], False)
            self.assertTrue(kwargs_flags["allow_in_place"])
            self.assertTrue(kwargs_flags["allow_non_sandboxed"])

    def test_dispatch_diff_files_excludes_worktree_prompt_file(self) -> None:
        with self._isolated_worktree_env() as repo:
            (repo / hub._WORKTREE_PROMPT_FILENAME).write_text("# temp prompt\n", encoding="utf-8")
            (repo / "src" / "allowed.py").write_text("allowed-v2\n", encoding="utf-8")
            diff_files = hub._dispatch_diff_files(repo)
            self.assertIn("src/allowed.py", diff_files)
            self.assertNotIn(hub._WORKTREE_PROMPT_FILENAME, diff_files)
            wt_changed = hub._worktree_changed_files(repo)
            self.assertIn("src/allowed.py", wt_changed)
            self.assertNotIn(hub._WORKTREE_PROMPT_FILENAME, wt_changed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
