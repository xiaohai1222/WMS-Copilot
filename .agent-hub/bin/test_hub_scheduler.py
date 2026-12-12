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
from pathlib import Path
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

        merged = hub.merge_worktree(run_id, repo_root=self.repo_dir)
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

        conflicted = hub.merge_worktree(run_id, repo_root=self.repo_dir)
        self.assertFalse(conflicted["ok"])
        self.assertEqual(conflicted["error_code"], "MERGE_CONFLICT")
        self.assertTrue(conflicted.get("conflicts"))
        self.assertEqual(
            (self.repo_dir / "owned.txt").read_text(encoding="utf-8"),
            "from-main-diverged\n",
        )
        self.assertTrue(wt_path.exists())

        runs = hub.load_active_runs(limit=10)["runs"]
        self.assertEqual(runs[0]["worktree_status"], "conflict")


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
