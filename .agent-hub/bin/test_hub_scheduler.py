#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 动态 DAG 并发调度内核单元测试（纯 Python 标准库 unittest，零外部依赖）
"""

from __future__ import annotations

import json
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
            "stdin_prompt": True,
            "dispatch_cmd": ["codex", "exec", "-"],
            "max_concurrency": 2,
            "capabilities": ["backend", "reviewer"],
        },
        "claude": {
            "display_name": "Claude CLI",
            "kind": "cli",
            "detect_commands": ["claude"],
            "dispatch_cmd": ["claude", "-p", "{prompt}"],
            "max_concurrency": 2,
            "capabilities": ["backend", "frontend", "reviewer"],
        },
        "cursor": {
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

        # 候选顺序：antigravity (2) -> codex (2) -> cursor (2)，第 7 个三者负载比均为 1.0，回到首选 antigravity
        self.assertEqual(
            assigned_seq,
            ["antigravity", "antigravity", "codex", "codex", "cursor", "cursor", "antigravity"],
        )
        # 检查 execution_mode 与 fallback_candidates
        t5 = tasks[4]
        self.assertEqual(t5["assigned_to"], "cursor")
        self.assertEqual(t5["execution_mode"], "dispatch_cli")
        self.assertIn("codex", t5["fallback_candidates"])
        self.assertIn("antigravity", t5["fallback_candidates"])

        # 检查负载均衡汇总
        summary = res["agent_load_summary"]
        self.assertEqual(summary["antigravity"]["assigned"], 3)
        self.assertEqual(summary["codex"]["assigned"], 2)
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
            time.sleep(0.08)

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

    def test_run_plan_dry_run_mode(self) -> None:
        plan_spec = {
            "plan_id": "plan_dry",
            "tasks": [{"id": "t1", "capability": "backend", "owned_files": ["apps/agent/x.py"]}],
        }
        with self._mock_binaries({"codex": "/bin/codex"}):
            code, res = hub.run_plan(plan_spec, host="antigravity", dry_run=True)
        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "dry_run")


class TestActiveRunsThreadSafety(HubSchedulerTestBase):
    """⑥ active_runs.json 多线程高并发读写安全测试。"""

    def test_concurrent_upsert_and_read_no_corruption(self) -> None:
        errors: list[Exception] = []
        worker_count = 10
        ops_per_worker = 15

        def writer(idx: int) -> None:
            try:
                for step in range(ops_per_worker):
                    run_id = f"plan_mt:t_{idx}_{step}:codex"
                    hub._upsert_active_run(
                        {
                            "run_id": run_id,
                            "plan_id": "plan_mt",
                            "task_id": f"t_{idx}_{step}",
                            "agent": "codex",
                            "status": "running" if step % 2 == 0 else "done",
                            "started_at": "2026-12-04 12:00:00",
                            "started_ts": time.time(),
                        },
                        plan_id="plan_mt",
                    )
                    snap = hub.load_active_runs(limit=50)
                    if not isinstance(snap.get("runs"), list):
                        raise AssertionError("load_active_runs 返回结构损坏")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(worker_count)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        self.assertEqual(errors, [], f"并发读写发生异常: {errors}")

        # 确认落盘 JSON 可完整解析且全部条目不丢失
        raw_text = self.active_runs_path.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
        self.assertEqual(parsed["plan_id"], "plan_mt")
        self.assertEqual(len(parsed["runs"]), worker_count * ops_per_worker)

        limited = hub.load_active_runs(limit=20)
        self.assertEqual(len(limited["runs"]), 20)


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

    def test_backward_compat_defaults(self) -> None:
        self.assertEqual(hub.get_quota_level("codex"), "green")
        self.assertEqual(hub.get_cooldown_until("codex"), 0.0)
        self.assertFalse(hub.is_in_cooldown("codex"))
        # 旧版 override 文件无新字段
        self.override_path.write_text(json.dumps({"default_host": "antigravity"}), encoding="utf-8")
        self.assertEqual(hub.get_quota_level("cursor"), "green")
        self.assertEqual(self._backend_pool(None)[0], "antigravity")

    def test_config_cli_set_quota_and_clear_cooldown(self) -> None:
        parser = hub.build_parser()
        args = parser.parse_args(["config", "set-quota", "--agent", "codex", "--level", "yellow"])
        self.assertEqual(args.func(args), 0)
        self.assertEqual(hub.get_quota_level("codex"), "yellow")
        with self.assertRaises(SystemExit):
            with mock.patch("sys.stderr"):
                parser.parse_args(["config", "set-quota", "--agent", "codex", "--level", "blue"])
        with self.assertRaises(ValueError):
            hub.set_quota_level("codex", "blue")

        deadline = hub.set_cooldown("codex", seconds=100)
        self.assertGreater(deadline, time.time())
        self.assertTrue(hub.is_in_cooldown("codex"))
        args2 = parser.parse_args(["config", "clear-cooldown", "--agent", "codex"])
        self.assertEqual(args2.func(args2), 0)
        self.assertFalse(hub.is_in_cooldown("codex"))
        self.assertEqual(hub.get_quota_level("codex"), "yellow")  # 清冷却不影响水位

    def test_cooldown_agent_skipped(self) -> None:
        hub.set_cooldown("codex", seconds=600)
        for cx in ("low", "medium", "high"):
            self.assertNotIn("codex", self._backend_pool(cx))
        hub.set_cooldown("codex", until=time.time() - 1)  # 已过期自动恢复
        self.assertIn("codex", self._backend_pool("medium"))

    def test_low_prefers_green_then_host(self) -> None:
        self.assertEqual(self._backend_pool("low")[0], "antigravity")
        hub.set_quota_level("antigravity", "yellow")
        self.assertEqual(self._backend_pool("low")[0], "codex")

    def test_medium_overflows_when_first_is_yellow(self) -> None:
        self.assertEqual(self._backend_pool("medium")[0], "antigravity")
        hub.set_quota_level("antigravity", "yellow")
        self.assertEqual(self._backend_pool("medium")[0], "codex")

    def test_high_keeps_flagship_on_yellow_demotes_on_red(self) -> None:
        hub.set_quota_level("antigravity", "yellow")
        self.assertEqual(self._backend_pool("high")[0], "antigravity")
        hub.set_quota_level("antigravity", "red")
        self.assertEqual(self._backend_pool("high")[0], "codex")

    def test_invalid_complexity_rejected(self) -> None:
        with self._mock_binaries(self.BINS):
            res = hub.schedule_plan(
                {"tasks": [{"id": "t1", "capability": "backend", "complexity": "huge"}]}, host="antigravity"
            )
        self.assertFalse(res["ok"])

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

    def test_execute_dispatch_plain_quota_word_no_cooldown(self) -> None:
        reg = json.loads(json.dumps(DEFAULT_REGISTRY))
        reg["agents"]["codex"]["stdin_prompt"] = False
        reg["agents"]["codex"]["dispatch_cmd"] = [
            "{bin}", "-c", "import sys; sys.stderr.write('error: invalid quota setting in payload'); sys.exit(1)",
        ]
        self.registry_path.write_text(json.dumps(reg), encoding="utf-8")
        with self._mock_binaries({"codex": sys.executable}):
            code, res = hub.execute_dispatch(role="reviewer", prompt="x", host="antigravity", forced_agent="codex")
        self.assertNotEqual(code, 0)
        self.assertFalse(res.get("rate_limited"))
        self.assertFalse(hub.is_in_cooldown("codex"))

    def test_execute_dispatch_quota_exceeded_and_insufficient_quota_sets_cooldown(self) -> None:
        for msg in ("API error: quota exceeded", "Error: insufficient_quota for project"):
            with self.subTest(msg=msg):
                hub.clear_cooldown("codex")
                reg = json.loads(json.dumps(DEFAULT_REGISTRY))
                reg["agents"]["codex"]["stdin_prompt"] = False
                reg["agents"]["codex"]["dispatch_cmd"] = [
                    "{bin}", "-c", f"import sys; sys.stderr.write({msg!r}); sys.exit(1)",
                ]
                self.registry_path.write_text(json.dumps(reg), encoding="utf-8")
                with self._mock_binaries({"codex": sys.executable}):
                    code, res = hub.execute_dispatch(
                        role="reviewer", prompt="x", host="antigravity", forced_agent="codex"
                    )
                self.assertNotEqual(code, 0)
                self.assertTrue(res.get("rate_limited"))
                self.assertTrue(hub.is_in_cooldown("codex"))

    def test_count_today_dispatches(self) -> None:
        now = hub.dt.datetime(2026, 12, 5, 12, 0, 0)
        self.assertEqual(
            hub.count_today_dispatches(now=now),
            {"antigravity": 0, "codex": 0, "claude": 0, "cursor": 0},
        )
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        for name in (
            "live.log",
            "20261205_090000_reviewer_codex_a1b2c3.log",
            "20261205_100000_fix_1_backend_codex_d4e5f6.log",
            "20261205_110000_frontend_cursor_123456.log",
            "20261205_113000_backend_claude_code_001122.log",
            "20261204_100000_frontend_cursor_abcdef.log",
            "20261205_misc.log",
            "20261205_090000_reviewer_codex_a1b2c3.prompt.md",
        ):
            (self.runs_dir / name).write_text("x", encoding="utf-8")

        self.assertEqual(
            hub.count_today_dispatches(now=now),
            {"antigravity": 0, "codex": 2, "claude": 0, "cursor": 1},
        )
        self.assertEqual(
            hub.count_today_dispatches(now=now, agent_ids=["claude", "claude_code"]),
            {"claude": 0, "claude_code": 1},
        )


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

    def test_threshold_disabled_when_missing_or_zero(self) -> None:
        fake = self._fake_usage_module({"antigravity": {"tokens_5h": 999999, "tokens_24h": 999999}})
        with mock.patch.object(hub, "usage_stats", fake):
            info = hub.get_auto_degrade_info("antigravity")
            self.assertEqual(info, {"over_threshold": False, "threshold": 0, "tokens_5h": 999999})
            self.assertEqual(hub.get_quota_level("antigravity"), "green")

            hub.set_quota_threshold("antigravity", 0)
            info2 = hub.get_auto_degrade_info("antigravity")
            self.assertEqual(info2, {"over_threshold": False, "threshold": 0, "tokens_5h": 999999})
            self.assertEqual(hub.get_quota_level("antigravity"), "green")

    def test_below_or_equal_threshold_stays_green(self) -> None:
        hub.set_quota_threshold("antigravity", 100000)
        fake = self._fake_usage_module({"antigravity": {"tokens_5h": 100000, "tokens_24h": 150000}})
        with mock.patch.object(hub, "usage_stats", fake), self._mock_binaries(self.BINS):
            info = hub.get_auto_degrade_info("antigravity")
            self.assertEqual(info, {"over_threshold": False, "threshold": 100000, "tokens_5h": 100000})
            self.assertEqual(hub.get_quota_level("antigravity"), "green")
            probe = hub.probe_agents(host="antigravity")
            self.assertEqual(probe["agents"]["antigravity"]["quota_level"], "green")

    def test_over_threshold_auto_degrades_to_yellow_without_mutating_file(self) -> None:
        hub.set_quota_threshold("antigravity", 100000)
        before_raw = self.override_path.read_text(encoding="utf-8")
        fake = self._fake_usage_module({"antigravity": {"tokens_5h": 100001, "tokens_24h": 200000}})
        with mock.patch.object(hub, "usage_stats", fake), self._mock_binaries(self.BINS):
            info = hub.get_auto_degrade_info("antigravity")
            self.assertEqual(info, {"over_threshold": True, "threshold": 100000, "tokens_5h": 100001})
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

    def test_usage_module_missing_or_exception_fallback(self) -> None:
        hub.set_quota_threshold("antigravity", 1000)
        # 1. 模块缺失（None）
        with mock.patch.object(hub, "usage_stats", None), mock.patch.object(hub, "_USAGE_STATS_IMPORTED", True):
            self.assertEqual(hub.get_auto_degrade_info("antigravity"), {"over_threshold": False, "threshold": 1000, "tokens_5h": 0})
            self.assertEqual(hub.get_quota_level("antigravity"), "green")

        # 2. summarize_usage 抛异常
        hub.clear_usage_cache()
        fake_err = self._fake_usage_module(exc=RuntimeError("corrupt transcript"))
        with mock.patch.object(hub, "usage_stats", fake_err), self._mock_binaries(self.BINS):
            self.assertEqual(hub.get_auto_degrade_info("antigravity"), {"over_threshold": False, "threshold": 1000, "tokens_5h": 0})
            self.assertEqual(hub.get_quota_level("antigravity"), "green")
            probe = hub.probe_agents(host="antigravity")
            self.assertEqual(probe["agents"]["antigravity"]["quota_level"], "green")

    def test_usage_cache_ttl_60s_prevents_rescan(self) -> None:
        hub.set_quota_threshold("antigravity", 50000)
        fake = self._fake_usage_module({"antigravity": {"tokens_5h": 60000}})
        with (
            mock.patch.object(hub, "usage_stats", fake),
            mock.patch.object(hub.time, "time", side_effect=[1000.0, 1020.0, 1059.9, 1060.0]),
        ):
            self.assertEqual(hub.get_quota_level("antigravity"), "yellow")
            self.assertEqual(hub.get_quota_level("antigravity"), "yellow")
            self.assertEqual(hub.get_auto_degrade_info("antigravity")["tokens_5h"], 60000)
            self.assertEqual(fake.calls, 1)  # 60 秒内命中缓存
            self.assertEqual(hub.get_auto_degrade_info("antigravity")["tokens_5h"], 60000)
            self.assertEqual(fake.calls, 2)  # 到达 60 秒后刷新

    def test_config_cli_set_threshold(self) -> None:
        parser = hub.build_parser()
        args = parser.parse_args(["config", "set-threshold", "--agent", "antigravity", "--tokens", "120000"])
        self.assertEqual(args.func(args), 0)
        self.assertEqual(hub.get_quota_threshold("antigravity"), 120000)
        ov = hub.load_local_override()
        self.assertEqual(ov["quota_thresholds"]["antigravity_5h_tokens"], 120000)

        # 设为 0 关闭软阈值
        args_zero = parser.parse_args(["config", "set-threshold", "--agent", "antigravity", "--tokens", "0"])
        self.assertEqual(args_zero.func(args_zero), 0)
        self.assertEqual(hub.get_quota_threshold("antigravity"), 0)

        # 负数拦截
        with mock.patch("sys.stderr"):
            bad_args = parser.parse_args(["config", "set-threshold", "--agent", "antigravity", "--tokens", "-5"])
            self.assertNotEqual(bad_args.func(bad_args), 0)

        with self.assertRaises(ValueError):
            hub.set_quota_threshold("antigravity", -1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
