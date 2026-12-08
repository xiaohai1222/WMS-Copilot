#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 动态 DAG 并发调度内核单元测试（纯 Python 标准库 unittest，零外部依赖）
"""

from __future__ import annotations

import contextlib
import io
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
    def test_infer_concrete_paths_and_scope_priority(self) -> None:
        prompt = "修改 `.agent-hub/bin/hub.py`、scripts\\check.ps1 和 .agent-hub/bin/hub.py。"
        paths = [".agent-hub/bin/hub.py", "scripts/check.ps1"]
        self.assertEqual(hub._extract_prompt_paths(prompt), paths)
        self.assertEqual(hub._extract_prompt_paths(prompt, limit=1), paths[:1])
        self.assertEqual(hub._extract_prompt_paths(prompt, limit=0), [])
        self.assertEqual(hub._resolve_lock_scope(["scripts/**"], [], prompt), paths)
        self.assertEqual(hub._resolve_lock_scope([], ["scripts/own.py"], prompt), ["scripts/own.py"])
        self.assertEqual(hub._resolve_lock_scope(["scripts/**"], [], "运行测试"), ["scripts/**"])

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

    def test_prune_runs_completed_clears_timeout_keeps_active(self) -> None:
        hub._upsert_active_run({
            "run_id": "keep_running", "status": "running", "pid": 201,
            "heartbeat_ts": time.time(), "lock_scope": ["scripts/a.py"],
        })
        hub._upsert_active_run({
            "run_id": "keep_waiting", "status": "waiting_lock", "pid": 202,
            "heartbeat_ts": time.time(), "blocked_by": ["keep_running"],
        })
        hub._upsert_active_run({
            "run_id": "drop_timeout", "status": "timeout", "pid": 203,
            "ended_at": "2026-12-06 15:00:00", "returncode": 124,
        })
        hub._upsert_active_run({
            "run_id": "drop_error", "status": "error", "pid": 204,
            "ended_at": "2026-12-06 15:01:00",
        })
        result = hub.prune_runs("completed")
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "completed")
        self.assertEqual(result["deleted"], 2)
        self.assertCountEqual(result["deleted_run_ids"], ["drop_timeout", "drop_error"])
        remaining = {run["run_id"]: run for run in hub.load_active_runs()["runs"]}
        self.assertIn("keep_running", remaining)
        self.assertIn("keep_waiting", remaining)
        self.assertNotIn("drop_timeout", remaining)
        self.assertNotIn("drop_error", remaining)
        hub._upsert_active_run({
            "run_id": "drop_abandoned", "status": "abandoned", "pid": 205,
        })
        hub._upsert_active_run({
            "run_id": "stay_failed", "status": "failed", "pid": 206,
        })
        hub._upsert_active_run({
            "run_id": "drop_lock_timeout", "status": "lock_timeout",
        })
        hub._upsert_active_run({
            "run_id": "drop_stalled", "status": "stalled",
        })
        stale = hub.prune_runs("stale")
        self.assertTrue(stale["ok"])
        self.assertEqual(stale["deleted"], 3)
        self.assertCountEqual(
            stale["deleted_run_ids"], ["drop_abandoned", "drop_lock_timeout", "drop_stalled"]
        )
        after_stale = {run["run_id"] for run in hub.load_active_runs()["runs"]}
        self.assertEqual(after_stale, {"stay_failed", "keep_running", "keep_waiting"})

    def test_lock_alert_age_filters_display_and_preserves_history(self) -> None:
        import ui_server

        now_ts = 1_800_000_000.0
        old_finished_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts - 5 * 3600))
        runs = [
            {"run_id": "recent_stalled", "status": "stalled", "ended_ts": now_ts - 60},
            {"run_id": "recent_timeout", "status": "lock_timeout", "finished_ts": now_ts - 120},
            {"run_id": "boundary", "status": "stalled", "started_ts": now_ts - 1800},
            {"run_id": "unknown_end", "status": "lock_timeout"},
            {"run_id": "old_stalled", "status": "stalled", "ended_ts": now_ts - 31 * 60},
            {"run_id": "old_timeout", "status": "lock_timeout", "finished_at": old_finished_at},
        ]
        for run in runs:
            hub._upsert_active_run(run)
        history_before = hub.load_active_runs()

        with mock.patch.object(ui_server.time, "time", return_value=now_ts):
            alerts = ui_server._build_locks_payload()["alerts"]
            all_alerts = ui_server._build_locks_payload(alert_max_age_seconds=0)["alerts"]

        self.assertEqual(
            {alert["run_id"]: alert["status"] for alert in alerts},
            {
                "recent_stalled": "stalled",
                "recent_timeout": "lock_timeout",
                "boundary": "stalled",
                "unknown_end": "lock_timeout",
            },
        )
        self.assertCountEqual([alert["run_id"] for alert in all_alerts], [run["run_id"] for run in runs])
        self.assertEqual(hub.load_active_runs(), history_before)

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

    def test_partial_output_refreshes_idle_timer_and_audits_diff(self) -> None:
        registry = json.loads(self.registry_path.read_text(encoding="utf-8"))
        registry["agents"]["codex"]["dispatch_cmd"] = [
            "{bin}", "-u", "-c",
            "import time,sys; exec(\"for i in range(10): print('x', end='', flush=True); time.sleep(0.03)\\nsys.exit(0)\")",
        ]
        self.registry_path.write_text(json.dumps(registry), encoding="utf-8")
        with (
            self._mock_binaries({"codex": sys.executable}),
            mock.patch.object(hub, "_dispatch_diff_files", side_effect=[
                {"apps/preexisting.py"}, {"apps/preexisting.py", "apps/extra.py", "evals/current.py"},
            ]),
        ):
            code, result = hub.execute_dispatch(
                "reviewer", "检查 evals/current.py", host="antigravity", forced_agent="codex",
                timeout=5, idle_timeout=1.0,
            )
        self.assertEqual(code, 0, result)
        self.assertEqual(result["output_tail"], "x" * 10)
        self.assertEqual(result["out_of_scope_files"], ["apps/extra.py"])
        run = next(run for run in hub.load_active_runs()["runs"] if run["run_id"] == result["run_id"])
        self.assertGreater(run["last_output_ts"], run["started_ts"])
        self.assertEqual(run["out_of_scope_files"], ["apps/extra.py"])

    def test_silent_process_stalls_and_releases_lease(self) -> None:
        args = hub.build_parser().parse_args(["dispatch", "--role", "reviewer"])
        self.assertEqual(args.idle_timeout, 180)
        self.assertEqual(args.wait_timeout, 60)
        registry = json.loads(self.registry_path.read_text(encoding="utf-8"))
        registry["agents"]["codex"]["dispatch_cmd"] = [
            "{bin}", "-c", "import time; time.sleep(8)",
        ]
        self.registry_path.write_text(json.dumps(registry), encoding="utf-8")
        hub.acquire_file_lock("parallel", "reviewer", "claude", ["evals/other.py"])
        with self._mock_binaries({"codex": sys.executable}):
            code, result = hub.execute_dispatch(
                "reviewer", "检查 evals/current.py", host="antigravity", forced_agent="codex",
                timeout=3, idle_timeout=0.25,
            )
        self.assertNotEqual(code, 0)
        self.assertEqual(result["error_code"], "STALLED_NO_OUTPUT")
        self.assertIn("无输出卡死", result["output_tail"])
        run = next(run for run in hub.load_active_runs()["runs"] if run["run_id"] == result["run_id"])
        self.assertEqual(run["status"], "stalled")
        self.assertFalse(hub._is_pid_alive(run["pid"]))
        prompt = next(self.runs_dir.glob("*.prompt.md")).read_text(encoding="utf-8")
        self.assertIn("[当前被其他并发任务锁定的禁碰文件清单]\n- evals/other.py", prompt)
        self.assertTrue(hub.acquire_file_lock(
            "next", "reviewer", "codex", ["evals/current.py"], on_conflict="fail"
        )["ok"])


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


class TestAgentWeightsAndUsage(HubSchedulerTestBase):
    def test_probe_weight_components_and_excluded_agents(self) -> None:
        hub.set_agent_weight("codex", 80, "local")
        hub.set_quota_level("codex", "yellow")
        usage = {"external": {"codex": {"dispatch_5h": 2}, "antigravity_subagent": {"dispatch_5h": 1}}}
        running = {"runs": [{"agent": "codex", "status": "running"}]}
        with (
            self._mock_binaries({"codex": "/bin/codex", "cursor-agent": "/bin/cursor-agent"}),
            mock.patch.object(hub, "_get_usage_summary_cached", return_value=usage),
            mock.patch.object(hub, "load_active_runs", return_value=running),
        ):
            hub.set_cooldown("cursor", seconds=60)
            agents = hub.probe_agents("antigravity")["agents"]
            codex = 80 * 0.4 * 0.5 / 1.3
            host = 20 * 0.75 / 1.15
            self.assertEqual(agents["codex"]["weight"], 80)
            self.assertEqual(agents["codex"]["default_weight"], 40)
            self.assertAlmostEqual(agents["codex"]["effective_weight"], codex)
            self.assertAlmostEqual(agents["antigravity"]["effective_weight"], host)
            self.assertEqual(agents["codex"]["effective_share_pct"], round(100 * codex / (codex + host), 1))
            for aid in ("claude", "cursor"):
                self.assertEqual(agents[aid]["effective_weight"], 0.0)
                self.assertEqual(agents[aid]["effective_share_pct"], 0.0)

            hub.set_quota_level("codex", "red")
            hub.update_local_override(lambda override: override.update(disabled_agents=["antigravity"]))
            agents = hub.probe_agents("antigravity")["agents"]
            self.assertTrue(all(info["effective_share_pct"] == 0.0 for info in agents.values()))
            self.assertIsNone(hub.compute_plan("antigravity")["assignments"]["backend"]["assigned_to"])

    def test_weight_storage_scope_and_validation(self) -> None:
        hub.set_agent_weight("codex", 0, "local")
        self.assertEqual(hub.get_agent_weight("codex", hub.load_registry(), hub.load_local_override()), 0)
        hub.set_agent_weight("codex", 75, "repo")
        self.assertNotIn("codex", hub.load_local_override()["agent_weights"])
        self.assertEqual(hub.load_registry()["agents"]["codex"]["weight"], 75)
        for invalid in (True, -1, 101, 2.0, "2"):
            with self.assertRaises(ValueError):
                hub.set_agent_weight("codex", invalid, "local")
        with self.assertRaises(ValueError):
            hub.set_agent_weight("codex", 10, "invalid")
        with self.assertRaises(KeyError):
            hub.set_agent_weight("missing", 10, "local")

    def test_agent_weight_endpoint_returns_updated_state(self) -> None:
        import ui_server

        handler = ui_server.HubUIHandler.__new__(ui_server.HubUIHandler)
        handler.path = "/api/config/agent-weight"
        handler._read_json_body = mock.Mock(return_value={
            "agent_id": "codex", "weight": 65, "save_scope": "local", "host": "antigravity",
        })
        handler._send_json = mock.Mock()
        with mock.patch.object(hub, "read_handoff", return_value=""):
            handler.do_POST()
            status, state = handler._send_json.call_args.args
            self.assertEqual(status, 200)
            self.assertTrue(state["ok"])
            self.assertEqual(state["probe"]["host"], "antigravity")
            self.assertEqual(state["probe"]["agents"]["codex"]["weight"], 65)
            self.assertIn("plan", state)
            self.assertIn("active_runs", state)

            handler._read_json_body.return_value["weight"] = True
            handler.do_POST()
            self.assertEqual(handler._send_json.call_args.args[0], 400)
            handler._read_json_body.return_value.update(agent_id="missing", weight=65)
            handler.do_POST()
            self.assertEqual(handler._send_json.call_args.args[0], 404)

    def test_external_usage_recovers_logs_after_lane_is_cleared(self) -> None:
        import datetime as dt
        import usage_stats

        now = int(time.time())
        self.runs_dir.mkdir()
        logs = {}
        for hours, suffix, duration in (
            (1, "backend_codex_ab12", 12),
            (8, "task_with_underscores_backend_codex_cd34", 5000),
            (25, "backend_codex_ef56", 60),
            (2, "backend_cursor_gh78", -10),
        ):
            started = now - hours * 3600
            stamp = dt.datetime.fromtimestamp(started).strftime("%Y%m%d_%H%M%S")
            path = self.runs_dir / f"{stamp}_{suffix}.log"
            path.touch()
            os.utime(path, (started + duration, started + duration))
            logs[hours] = path
        self.live_log_path.touch()
        (self.runs_dir / "20261399_120000_backend_codex_bad.log").touch()
        active = {"agent": "codex", "started_ts": now - 3600, "duration_seconds": 25, "log_file": str(logs[1])}
        with mock.patch.object(hub, "load_active_runs", return_value={"runs": [active]}):
            self.assertEqual(usage_stats._summarize_external_runs(now)["codex"], {
                "dispatch_5h": 1, "dispatch_24h": 2, "duration_seconds_24h": 3625.0,
                "tokens_5h": 0, "tokens_24h": 0, "tokens_estimated": False,
            })

        self.active_runs_path.write_text('{"runs": []}', encoding="utf-8")
        recovered = usage_stats._summarize_external_runs(now)
        self.assertEqual(recovered["codex"], {
            "dispatch_5h": 1, "dispatch_24h": 2, "duration_seconds_24h": 3612.0,
            "tokens_5h": 0, "tokens_24h": 0, "tokens_estimated": False,
        })
        self.assertEqual(recovered["cursor"]["duration_seconds_24h"], 0.0)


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

    def test_save_json_atomic_retries_on_windows_permission_error(self) -> None:
        target = self.tmp_dir / "atomic_retry.json"
        real_replace = os.replace
        calls = 0

        def flaky_replace(src: Path | str, dst: Path | str) -> None:
            nonlocal calls
            calls += 1
            if calls <= 2:
                err = PermissionError(13, "Access is denied")
                err.winerror = 5
                raise err
            real_replace(src, dst)

        with (
            mock.patch.object(hub.os, "replace", side_effect=flaky_replace),
            mock.patch.object(hub.time, "sleep") as mock_sleep,
        ):
            hub._save_json_atomic(target, {"ok": True, "attempt": 3})

        self.assertEqual(calls, 3)
        self.assertEqual(mock_sleep.call_args_list, [mock.call(0.02), mock.call(0.04)])
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True, "attempt": 3})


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
        self.assertTrue(hub.get_external_first())
        self.assertEqual(self._backend_pool(None)[0], "codex")

    def test_external_first_balances_recent_dispatches_and_includes_host(self) -> None:
        override = hub.load_local_override()
        override["agent_capabilities_overrides"] = {"cursor": ["backend"]}
        override["role_prefer_overrides"] = {"backend": ["codex", "cursor", "self"]}
        hub.save_local_override(override)
        usage = {"external": {"codex": {"dispatch_5h": 8}, "cursor": {"dispatch_5h": 2}}}
        with (
            self._mock_binaries(self.BINS),
            mock.patch.object(hub, "_get_usage_summary_cached", return_value=usage),
        ):
            plan = hub.compute_plan(host="antigravity")
            self.assertTrue(plan["external_first"])
            self.assertEqual(plan["assignments"]["backend"]["assigned_to"], "cursor")
            self.assertIn("动态权重 30.77", plan["assignments"]["backend"]["decision_trace"][0])
            for complexity in ("low", "medium", "high"):
                with self.subTest(complexity=complexity):
                    self.assertEqual(self._backend_pool(complexity), ["cursor", "codex", "antigravity"])

            hub.set_quota_level("codex", "yellow")
            self.assertEqual(self._backend_pool("medium"), ["cursor", "antigravity", "codex"])
            hub.set_cooldown("cursor", seconds=600)
            self.assertEqual(self._backend_pool("high"), ["antigravity", "codex"])
            hub.set_cooldown("codex", seconds=600)
            plan = hub.compute_plan(host="antigravity")
            self.assertEqual(plan["online_cli_workers"], [])
            self.assertEqual(plan["assignments"]["backend"]["assigned_to"], "antigravity")

    def test_extract_prompt_paths_filters_css_and_ratios(self) -> None:
        prompt = (
            "样式类 .topbar .brand-dot .slot-badge.busy .agent-card.is-host "
            "比值 13px/1.45；真实路径 .agent-hub/ui/index.html 与 apps/agent/app.py "
            "以及点文件 .env .gitignore"
        )
        paths = hub._extract_prompt_paths(prompt)
        self.assertEqual(
            paths,
            [".agent-hub/ui/index.html", "apps/agent/app.py", ".env", ".gitignore"],
        )
        self.assertNotIn(".topbar", paths)
        self.assertNotIn(".brand-dot", paths)
        self.assertNotIn(".slot-badge.busy", paths)
        self.assertNotIn(".agent-card.is-host", paths)
        self.assertTrue(all("1.45" not in p and "13px" not in p for p in paths))

    def test_extract_prompt_paths_ignores_forbidden_clauses_and_code_identifiers(self) -> None:
        forbidden = "严禁修改 `.agent-hub/ui/index.html`、`HANDOFF.md`"
        for clause in (f"（{forbidden}）", f"({forbidden})", forbidden):
            with self.subTest(clause=clause):
                prompt = (
                    f"{clause}；涉及 data.locks、item.run_id、alertList.innerHTML、"
                    "event.stopPropagation、hub.load_active_runs、os.environ.get。"
                    "修改 `.agent-hub/bin/hub.py`、`ui_server.py`、`local.override.json`、`.env`。"
                )
                self.assertEqual(
                    hub._extract_prompt_paths(prompt),
                    [".agent-hub/bin/hub.py", "ui_server.py", "local.override.json", ".env"],
                )

    def test_codex_network_stalled_detects_reconnect_errors(self) -> None:
        self.assertFalse(hub._codex_network_stalled([]))
        self.assertFalse(hub._codex_network_stalled(["ok\n", "tokens used\n"]))
        self.assertTrue(
            hub._codex_network_stalled(
                ["stream...\n", "ERROR: Reconnecting... waiting for network\n"]
            )
        )
        self.assertTrue(
            hub._codex_network_stalled(["retry\n", "ERROR: Reconnecting... 5/5\n"])
        )

    def test_config_cli_set_external_first(self) -> None:
        parser = hub.build_parser()
        for enabled in ("false", "true"):
            args = parser.parse_args(["config", "set-external-first", "--enabled", enabled])
            self.assertEqual(args.func(args), 0)
            self.assertIs(hub.get_external_first(), enabled == "true")
        with self._mock_binaries(self.BINS):
            hub.set_external_first(False)
            plan = hub.compute_plan(host="antigravity")
            self.assertFalse(plan["external_first"])
            self.assertEqual(plan["assignments"]["backend"]["assigned_to"], "codex")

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

    def test_all_complexities_use_weight_and_skip_red(self) -> None:
        hub.set_external_first(False)
        hub.set_agent_weight("antigravity", 100, "local")
        for complexity in ("low", "medium", "high"):
            self.assertEqual(self._backend_pool(complexity)[0], "antigravity")
        hub.set_quota_level("antigravity", "yellow")
        self.assertEqual(self._backend_pool("high"), ["antigravity", "codex"])
        hub.set_quota_level("antigravity", "red")
        self.assertEqual(self._backend_pool("high"), ["codex"])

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
            self.assertEqual(info, {"over_threshold": False, "threshold": 0, "tokens_5h": 999999, "remaining_pct": None, "mode": "token_threshold", "triggered_level": "green"})
            self.assertEqual(hub.get_quota_level("antigravity"), "green")

            hub.set_quota_threshold("antigravity", 0)
            info2 = hub.get_auto_degrade_info("antigravity")
            self.assertEqual(info2, {"over_threshold": False, "threshold": 0, "tokens_5h": 999999, "remaining_pct": None, "mode": "token_threshold", "triggered_level": "green"})
            self.assertEqual(hub.get_quota_level("antigravity"), "green")

    def test_below_or_equal_threshold_stays_green(self) -> None:
        hub.set_quota_threshold("antigravity", 100000)
        fake = self._fake_usage_module({"antigravity": {"tokens_5h": 100000, "tokens_24h": 150000}})
        with mock.patch.object(hub, "usage_stats", fake), self._mock_binaries(self.BINS):
            info = hub.get_auto_degrade_info("antigravity")
            self.assertEqual(info, {"over_threshold": False, "threshold": 100000, "tokens_5h": 100000, "remaining_pct": None, "mode": "token_threshold", "triggered_level": "green"})
            self.assertEqual(hub.get_quota_level("antigravity"), "green")
            probe = hub.probe_agents(host="antigravity")
            self.assertEqual(probe["agents"]["antigravity"]["quota_level"], "green")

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

    def test_usage_module_missing_or_exception_fallback(self) -> None:
        hub.set_quota_threshold("antigravity", 1000)
        # 1. 模块缺失（None）
        with mock.patch.object(hub, "usage_stats", None), mock.patch.object(hub, "_USAGE_STATS_IMPORTED", True):
            self.assertEqual(hub.get_auto_degrade_info("antigravity"), {"over_threshold": False, "threshold": 1000, "tokens_5h": 0, "remaining_pct": None, "mode": "token_threshold", "triggered_level": "green"})
            self.assertEqual(hub.get_quota_level("antigravity"), "green")

        # 2. summarize_usage 抛异常
        hub.clear_usage_cache()
        fake_err = self._fake_usage_module(exc=RuntimeError("corrupt transcript"))
        with mock.patch.object(hub, "usage_stats", fake_err), self._mock_binaries(self.BINS):
            self.assertEqual(hub.get_auto_degrade_info("antigravity"), {"over_threshold": False, "threshold": 1000, "tokens_5h": 0, "remaining_pct": None, "mode": "token_threshold", "triggered_level": "green"})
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


class TestR1LockParsingAndRealtimeCooldown(HubSchedulerTestBase):
    """⑧ R1 阻塞项修复：ISO/epoch 冷却解析、损坏 JSON 防护与 run_plan 实时冷却跳过。"""

    def test_parse_cooldown_until_iso_and_invalid_values(self) -> None:
        future_utc = hub.dt.datetime.now(hub.dt.timezone.utc) + hub.dt.timedelta(minutes=15)
        iso_z = future_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        iso_tz = (future_utc + hub.dt.timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%S+08:00")
        iso_naive = (hub.dt.datetime.now() + hub.dt.timedelta(minutes=15)).isoformat(timespec="seconds")

        now_ts = time.time()
        self.assertGreater(hub.parse_cooldown_until(iso_z), now_ts)
        self.assertGreater(hub.parse_cooldown_until(iso_tz), now_ts)
        self.assertGreater(hub.parse_cooldown_until(iso_naive), now_ts)
        self.assertEqual(hub.parse_cooldown_until(1765000000), 1765000000.0)
        self.assertEqual(hub.parse_cooldown_until("1765000000.5"), 1765000000.5)
        self.assertEqual(hub.parse_cooldown_until(0), 0.0)

        # 显式拒绝 bool、NaN、inf、负数与非法字符串
        for bad in (True, False, float("nan"), float("inf"), float("-inf"), -10, -0.5, "nan", "inf", "bad-date", "", None):
            with self.subTest(bad=bad):
                self.assertEqual(hub.parse_cooldown_until(bad), 0.0)

        # get_cooldown_until 统一走 parse_cooldown_until，且 cooldowns 非 dict 时安全返回 0.0
        self.assertEqual(hub.get_cooldown_until("codex", {"cooldowns": ["invalid"]}), 0.0)
        self.assertTrue(hub.is_in_cooldown("codex", override={"cooldowns": {"codex": iso_z}}))
        self.assertFalse(hub.is_in_cooldown("codex", override={"cooldowns": {"codex": True}}))

    def test_corrupt_override_json_refuses_overwrite(self) -> None:
        corrupt_raw = "{broken json!!!"
        self.override_path.write_text(corrupt_raw, encoding="utf-8")

        with self.assertRaises(ValueError):
            hub.update_local_override(lambda ov: ov.__setitem__("default_host", "codex"))
        with self.assertRaises(ValueError):
            hub.set_quota_level("codex", "yellow")
        with self.assertRaises(ValueError):
            hub.set_cooldown("codex", seconds=60)
        with self.assertRaises(ValueError):
            hub.clear_cooldown("codex")
        with self.assertRaises(ValueError):
            hub.set_quota_threshold("antigravity", 1000)

        self.assertEqual(self.override_path.read_text(encoding="utf-8"), corrupt_raw)

        # 正常更新后锁文件存在且无残留 .tmp 临时文件
        self.override_path.unlink()
        updated = hub.update_local_override(lambda ov: ov.__setitem__("default_host", "codex"))
        self.assertEqual(updated["default_host"], "codex")
        self.assertEqual(hub.load_local_override()["default_host"], "codex")
        self.assertTrue((self.tmp_dir / "local.override.json.lock").exists())
        self.assertEqual(list(self.tmp_dir.glob("local.override.json.*.tmp")), [])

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

    def test_run_plan_all_cooled_skips_subprocess_and_fallbacks_to_host(self) -> None:
        plan_spec = {
            "plan_id": "plan_all_cooled",
            "failover": True,
            "tasks": [
                {
                    "id": "w1_429",
                    "title": "Wave 1 触发唯一 CLI 冷却",
                    "capability": "reviewer",
                    "preferred_agent": "codex",
                    "owned_files": ["evals/a.py"],
                },
                {
                    "id": "w2_skip_all",
                    "title": "Wave 2 全部候选冷却直降 host",
                    "capability": "reviewer",
                    "preferred_agent": "codex",
                    "depends_on": ["w1_429"],
                    "owned_files": ["evals/b.py"],
                },
            ],
        }

        dispatched_calls: list[tuple[str, str]] = []

        def fake_execute_dispatch(
            role: str,
            prompt: str,
            host: str | None = None,
            forced_agent: str | None = None,
            **kwargs: object,
        ):
            tid = str(kwargs.get("task_id"))
            dispatched_calls.append((tid, str(forced_agent)))
            hub.set_cooldown("codex", seconds=600)
            return 1, {"ok": False, "mode": "dispatch_cli", "assigned_to": forced_agent, "error": "429"}

        with (
            self._mock_binaries({"codex": "/bin/codex"}),
            mock.patch.object(hub, "execute_dispatch", side_effect=fake_execute_dispatch),
            mock.patch.object(hub, "_git_status_files", return_value=set()),
        ):
            code, res = hub.run_plan(plan_spec, host="antigravity", dry_run=False)

        self.assertEqual(code, 1)
        self.assertFalse(res["ok"])
        # Wave 2 未启动任何 codex 子进程
        self.assertEqual(dispatched_calls, [("w1_429", "codex")])
        w2_task = res["waves"][1]["tasks"][0]
        self.assertEqual(w2_task["status"], "fallback_to_host")
        self.assertEqual(w2_task["final_agent"], "antigravity")
        self.assertEqual(
            w2_task["failover_history"],
            [{"agent": "codex", "returncode": None, "error": "冷却中，跳过"}],
        )


class TestSubagentLifecycleRecording(HubSchedulerTestBase):
    """⑨ Antigravity 内置子 Agent 生命周期落盘、文件锁与今日派单统计。"""

    def test_subagent_start_file_stop_and_count_today_dispatches(self) -> None:
        start_dt = hub.dt.datetime(2026, 12, 6, 10, 15, 30)
        start_ts = start_dt.timestamp()
        end_ts = start_ts + 12.345

        entry = hub.record_subagent_start(
            run_id="conv_sa_001",
            role="backend_worker",
            model="flash",
            owned_files=["apps/agent/a.py", "apps/agent/a.py"],
            prompt_preview="修复库存锁单逻辑并补单测",
            started_ts=start_ts,
        )

        self.assertEqual(entry["run_id"], "conv_sa_001")
        self.assertEqual(entry["task_id"], "backend_worker")
        self.assertEqual(entry["title"], "backend_worker")
        self.assertEqual(entry["agent"], "antigravity_subagent")
        self.assertEqual(entry["model"], "flash")
        self.assertEqual(entry["capability"], "subagent")
        self.assertEqual(entry["execution_mode"], "invoke_subagent")
        self.assertEqual(entry["status"], "running")
        self.assertEqual(entry["owned_files"], ["apps/agent/a.py"])
        self.assertEqual(entry["started_ts"], start_ts)
        self.assertIsNone(entry["duration_seconds"])
        self.assertRegex(entry["log_file"], r"^20261206_101530_subagent_antigravity_[0-9a-f]{6}\.log$")

        # 验证锁文件存在且无残留临时文件
        self.assertTrue((self.runs_dir / "active_runs.json.lock").exists())
        self.assertEqual(list(self.runs_dir.glob("active_runs.json.*.tmp")), [])

        log_path = self.runs_dir / entry["log_file"]
        self.assertTrue(log_path.exists())
        log_text = log_path.read_text(encoding="utf-8")
        self.assertIn("backend_worker", log_text)
        self.assertIn("flash", log_text)
        self.assertIn("apps/agent/a.py", log_text)
        self.assertIn("修复库存锁单逻辑并补单测", log_text)

        live_text = self.live_log_path.read_text(encoding="utf-8")
        self.assertIn("conv_sa_001", live_text)
        self.assertIn("subagent:start", live_text)

        # 验证 record_subagent_file 去重追加 owned_files 并写 [edit] 行
        hub.record_subagent_file("conv_sa_001", "apps/agent/b.py")
        hub.record_subagent_file("conv_sa_001", "apps/agent/b.py")
        hub.record_subagent_file("missing_run_id", "apps/agent/ignored.py")

        mid_runs = hub.load_active_runs(limit=10)["runs"]
        self.assertEqual(len(mid_runs), 1)
        self.assertEqual(mid_runs[0]["owned_files"], ["apps/agent/a.py", "apps/agent/b.py"])
        self.assertIn("[edit] apps/agent/b.py", log_path.read_text(encoding="utf-8"))

        # 验证 record_subagent_stop (done)
        stopped = hub.record_subagent_stop("conv_sa_001", status="done", finished_ts=end_ts)
        self.assertIsNotNone(stopped)
        assert stopped is not None
        self.assertEqual(stopped["status"], "done")
        self.assertEqual(stopped["duration_seconds"], 12.35)
        self.assertEqual(stopped["finished_at"], hub.dt.datetime.fromtimestamp(end_ts).strftime("%Y-%m-%d %H:%M:%S"))
        self.assertNotIn("error", stopped)

        self.assertIn("耗时 12.35s", log_path.read_text(encoding="utf-8"))
        live_after = self.live_log_path.read_text(encoding="utf-8")
        self.assertIn("subagent:stop", live_after)
        self.assertIn("status=done", live_after)

        # 验证 failed 与 error 记录及未知 run_id 返回 None
        self.assertIsNone(hub.record_subagent_stop("nonexistent_run"))
        fail_entry = hub.record_subagent_start(
            run_id="conv_sa_002",
            role="reviewer_worker",
            model="pro",
            started_ts=start_ts + 20.0,
        )
        failed_stop = hub.record_subagent_stop(
            "conv_sa_002",
            status="failed",
            error="unit test failed",
            finished_ts=start_ts + 25.5,
        )
        self.assertIsNotNone(failed_stop)
        assert failed_stop is not None
        self.assertEqual(failed_stop["status"], "failed")
        self.assertEqual(failed_stop["duration_seconds"], 5.5)
        self.assertEqual(failed_stop["error"], "unit test failed")
        self.assertIn("error=unit test failed", (self.runs_dir / fail_entry["log_file"]).read_text(encoding="utf-8"))

        # 验证 count_today_dispatches 将 subagent_antigravity 计入 antigravity
        counts = hub.count_today_dispatches(now=start_dt)
        self.assertEqual(counts["antigravity"], 2)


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

    def test_same_safe_id_preserves_existing_checkout(self) -> None:
        created = hub.create_worktree("run:collision", ["owned.txt"], repo_root=self.repo_dir)
        self.assertTrue(created["ok"], created)
        wt_path = Path(created["worktree_path"])
        (wt_path / "owned.txt").write_text("keep this edit", encoding="utf-8")
        duplicate = hub.create_worktree("run/collision", ["owned.txt"], repo_root=self.repo_dir)
        self.assertFalse(duplicate["ok"], duplicate)
        self.assertEqual((wt_path / "owned.txt").read_text(encoding="utf-8"), "keep this edit")

    def test_merge_without_changes_removes_checkout_and_branch(self) -> None:
        run_id = "run_clean"
        created = hub.create_worktree(run_id, ["owned.txt"], repo_root=self.repo_dir)
        self.assertTrue(created["ok"], created)
        self._register_worktree_run(run_id, created)

        merged = hub.merge_worktree(run_id, repo_root=self.repo_dir)

        self.assertTrue(merged["ok"], merged)
        self.assertEqual(merged["merged_files"], [])
        self.assertEqual(merged["message"], "无改动")
        self.assertFalse(Path(created["worktree_path"]).exists())
        self.assertEqual(self._git(["branch", "--list", created["branch"]]).stdout, "")

    def test_merge_preserves_binary_content_and_unicode_filename(self) -> None:
        run_id = "run_binary"
        filename = "库存 明细.bin"
        content = bytes(range(256))
        created = hub.create_worktree(run_id, [filename], repo_root=self.repo_dir)
        self.assertTrue(created["ok"], created)
        self._register_worktree_run(run_id, created)
        (Path(created["worktree_path"]) / filename).write_bytes(content)

        [listed] = hub.list_worktrees(repo_root=self.repo_dir)
        self.assertEqual(listed["changed_files"], [filename])
        merged = hub.merge_worktree(run_id, repo_root=self.repo_dir)

        self.assertTrue(merged["ok"], merged)
        self.assertEqual(merged["merged_files"], [filename])
        self.assertEqual((self.repo_dir / filename).read_bytes(), content)

    def test_dispatch_uses_worktree_when_shared_files_are_locked(self) -> None:
        registry = json.loads(self.registry_path.read_text(encoding="utf-8"))
        registry["agents"]["codex"]["dispatch_cmd"] = [
            "{bin}", "-c", "from pathlib import Path; Path('owned.txt').write_text('from worker')",
        ]
        self.registry_path.write_text(json.dumps(registry), encoding="utf-8")
        self.assertTrue(hub.acquire_file_lock("shared", "tooling", "cursor", ["owned.txt"])["ok"])

        for options in ({"worktree": True}, {"worktree_on_conflict": True}):
            with self.subTest(options=options), self._mock_binaries({"codex": sys.executable}):
                code, result = hub.execute_dispatch(
                    "tooling", "修改 owned.txt", host="antigravity", forced_agent="codex",
                    timeout=10, owned_files=["owned.txt"], **options,
                )
                self.assertEqual(code, 0, result)
                item = next(item for item in hub.list_worktrees() if item["run_id"] == result["run_id"])
                self.assertEqual(item["worktree_status"], "ready_to_merge")
                self.assertEqual(item["changed_files"], ["owned.txt"])
                self.assertEqual((self.repo_dir / "owned.txt").read_text(encoding="utf-8"), "base-owned\n")

    @unittest.skipUnless(os.name == "nt", "需要 Windows Junction")
    def test_discard_unlinks_windows_dependency_without_touching_source(self) -> None:
        source = self.repo_dir / "apps/web/node_modules"
        source.mkdir(parents=True)
        sentinel = source / "keep.txt"
        sentinel.write_text("dependency", encoding="utf-8")
        created = hub.create_worktree("run_junction", ["owned.txt"], repo_root=self.repo_dir)
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["warnings"], [])
        self._register_worktree_run("run_junction", created)
        wt_path = Path(created["worktree_path"])
        self.assertEqual((wt_path / "apps/web/node_modules/keep.txt").read_text(encoding="utf-8"), "dependency")

        discarded = hub.discard_worktree("run_junction", repo_root=self.repo_dir)

        self.assertTrue(discarded["ok"], discarded)
        self.assertFalse(wt_path.exists())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "dependency")

    def test_dirty_worktree_base_blocked(self) -> None:
        (self.repo_dir / "owned.txt").write_text("dirty-in-main\n", encoding="utf-8")
        res = hub.create_worktree(
            "run_dirty_1",
            ["owned.txt"],
            allow_dirty_base=False,
            repo_root=self.repo_dir,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "DIRTY_WORKTREE_BASE")
        self.assertTrue(any("owned.txt" in f for f in res["dirty_files"]))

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

    def test_discard_and_prune_worktrees(self) -> None:
        run_id = "run_discard_1"
        created = hub.create_worktree(
            run_id,
            ["owned.txt"],
            repo_root=self.repo_dir,
        )
        self.assertTrue(created["ok"], msg=str(created))
        wt_path = Path(created["worktree_path"])
        (wt_path / "owned.txt").write_text("will-discard\n", encoding="utf-8")
        self._register_worktree_run(run_id, created)

        discarded = hub.discard_worktree(run_id, repo_root=self.repo_dir)
        self.assertTrue(discarded["ok"], msg=str(discarded))
        self.assertEqual(discarded["worktree_status"], "discarded")
        self.assertFalse(wt_path.exists())
        self.assertEqual(
            (self.repo_dir / "owned.txt").read_text(encoding="utf-8"),
            "base-owned\n",
        )

        # 制造未被 git 引用的孤儿目录，验证 prune 清理
        orphan = self.worktrees_dir / "orphan_dir"
        orphan.mkdir(parents=True, exist_ok=True)
        (orphan / "junk.txt").write_text("x", encoding="utf-8")
        pruned = hub.prune_worktrees(repo_root=self.repo_dir)
        self.assertTrue(pruned["ok"])
        self.assertFalse(orphan.exists())
        self.assertGreaterEqual(pruned["removed_count"], 1)


class TestCodexWrapUpAndTokenSummary(HubSchedulerTestBase):
    """Codex 严格整行收口防误杀、Token 精确采集/~估算、record_subagent_stop 落盘与 summary CLI。"""

    def test_codex_tokens_used_seen_strict_line_and_tail_only(self) -> None:
        # 1) 源码行号/正则片段/Prompt 文本不得误触发
        false_cases = [
            ['1731: r"tokens used[^\\n]*\\n[^\\n]*\\d"\n1732: re.IGNORECASE\n'],
            ["Prompt: 请检查 tokens used\n1234行代码并修复\n"],
            ["  // tokens used: 99\n42\n"],
            ['print("tokens used")\n100\n'],
        ]
        for chunks in false_cases:
            with self.subTest(chunks=chunks):
                self.assertFalse(hub._codex_tokens_used_seen(chunks))

        # 2) 曾经出现独立行 tokens used，但后面又继续输出了大量新日志（不在尾部），不得锁死触发
        stale_chunks = ["tokens used\n6,401\n", "继续执行下一步检查...\n" + ("x" * 600)]
        self.assertFalse(hub._codex_tokens_used_seen(stale_chunks))

        # 3) 仅尾部出现独立行 tokens used + 数字时触发
        self.assertTrue(hub._codex_tokens_used_seen(["执行完毕\ntokens used\n6,401\n"]))
        self.assertTrue(hub._codex_tokens_used_seen(["done\r\n  tokens used  \r\n 1,024 \r\n"]))

    def test_execute_dispatch_codex_auto_wrap_up_records_label_and_tokens(self) -> None:
        script = (
            "import sys, time\n"
            "sys.stdout.write('working...\\ntokens used\\n6,401\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(1.2)\n"
        )
        with (
            mock.patch.object(hub, "_CODEX_WRAP_UP_IDLE_SECONDS", 0.15),
            mock.patch.object(hub, "load_registry", return_value={
                "agents": {
                    "codex": {
                        "weight": 20,
                        "capabilities": ["reviewer"],
                        "dispatch_cmd": [sys.executable, "-c", script],
                        "stdin_prompt": False,
                    }
                }
            }),
            mock.patch.object(hub, "load_routing", return_value={
                "project": "Test",
                "default_timeout_seconds": 30,
                "roles": {
                    "reviewer": {
                        "title": "质检",
                        "prefer": ["codex"],
                        "scope": ["evals/**"],
                    }
                },
            }),
            mock.patch.object(hub, "_find_binary", return_value=sys.executable),
        ):
            code, res = hub.execute_dispatch(
                role="reviewer",
                prompt="check evals/a.py",
                host="antigravity",
                forced_agent="codex",
                task_id="codex_wrap_1",
                idle_timeout=2.0,
            )

        self.assertEqual(code, 0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["tokens_used"], 6401)
        self.assertEqual(res["token_breakdown"]["source"], "codex_stdout")
        self.assertFalse(res["token_breakdown"]["estimated"])
        log_text = Path(res["log_file"]).read_text(encoding="utf-8")
        self.assertIn("执行完成(自动收口)", log_text)
        self.assertIn("tokens=6,401", log_text)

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

    def test_record_subagent_stop_with_tokens_and_summary_cli(self) -> None:
        start_ts = 1_700_000_000.0
        entry = hub.record_subagent_start(
            run_id="conv_tok_1",
            role="backend_worker",
            model="flash",
            started_ts=start_ts,
        )
        breakdown = {
            "input": 2000,
            "output": 500,
            "cache_read": 300,
            "total": 2500,
            "model": "gemini-2.5-flash",
            "estimated": False,
            "source": "transcript",
        }
        stopped = hub.record_subagent_stop(
            "conv_tok_1",
            status="done",
            finished_ts=start_ts + 8.5,
            tokens_used=2500,
            token_breakdown=breakdown,
        )
        self.assertIsNotNone(stopped)
        assert stopped is not None
        self.assertEqual(stopped["tokens_used"], 2500)
        self.assertEqual(stopped["token_breakdown"], breakdown)

        log_text = (self.runs_dir / entry["log_file"]).read_text(encoding="utf-8")
        self.assertIn("tokens=2,500", log_text)
        live_text = self.live_log_path.read_text(encoding="utf-8")
        self.assertIn("tokens=2,500", live_text)

        # 追加一条估算记录（模拟 cursor CLI）
        hub._upsert_active_run(
            {
                "run_id": "run_cursor_est",
                "task_id": "ui_1",
                "title": "UI改造",
                "agent": "cursor",
                "status": "done",
                "started_at": "2026-12-07 10:00:00",
                "started_ts": start_ts + 20.0,
                "duration_seconds": 10.25,
                "tokens_used": 1200,
                "token_breakdown": {
                    "input": 800,
                    "output": 400,
                    "total": 1200,
                    "estimated": True,
                    "source": "estimated",
                },
            }
        )

        parser = hub.build_parser()
        args_json = parser.parse_args(["summary", "--last", "5", "--json"])
        buf_json = io.StringIO()
        with contextlib.redirect_stdout(buf_json):
            rc = args_json.func(args_json)
        self.assertEqual(rc, 0)
        payload = json.loads(buf_json.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["total_duration_seconds"], 18.75)
        self.assertEqual(payload["total_tokens"], 3700)
        self.assertEqual(payload["exact_tokens"], 2500)
        self.assertEqual(payload["estimated_tokens"], 1200)
        self.assertTrue(payload["has_estimated"])
        self.assertEqual(payload["total_tokens_display"], "~3,700")
        self.assertEqual(payload["runs"][0]["tokens_display"], "~1,200")
        self.assertEqual(payload["runs"][1]["tokens_display"], "2,500")

        args_txt = parser.parse_args(["summary", "--last", "5"])
        buf_txt = io.StringIO()
        with contextlib.redirect_stdout(buf_txt):
            rc_txt = args_txt.func(args_txt)
        self.assertEqual(rc_txt, 0)
        txt_out = buf_txt.getvalue()
        self.assertIn("~1,200", txt_out)
        self.assertIn("2,500", txt_out)
        self.assertIn("总 Token ~3,700", txt_out)


class TestCodexNetworkStallAndCursorStreamJson(HubSchedulerTestBase):
    """Codex 断网严格尾行检测、Windows .ps1 提权包装与 Cursor stream-json 解析。"""

    def test_codex_network_stalled_strict_line_and_tail_only(self) -> None:
        false_cases = [
            ['1745:     "ERROR: Reconnecting... waiting for network",\n'],
            ['  msg = "ERROR: Reconnecting... waiting for network"\n'],
            ['"ERROR: Reconnecting... 5/5 (stream disconnected)"\n'],
            [
                "ERROR: Reconnecting... waiting for network\n",
                "已恢复连接，继续执行后续步骤...\n" + ("x" * 600),
            ],
        ]
        for chunks in false_cases:
            with self.subTest(chunks=chunks):
                self.assertFalse(hub._codex_network_stalled(chunks))

        self.assertTrue(
            hub._codex_network_stalled(
                ["running...\nERROR: Reconnecting... waiting for network\n"]
            )
        )
        self.assertTrue(
            hub._codex_network_stalled(
                ["retrying...\r\nERROR: Reconnecting... 5/5 (stream disconnected)\r\n"]
            )
        )

    def test_resolve_windows_ps1_command(self) -> None:
        bin_dir = self.tmp_dir / "npm_bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        cmd_path = bin_dir / "cursor-agent.CMD"
        ps1_path = bin_dir / "cursor-agent.ps1"
        cmd_path.write_text("@echo off\r\n", encoding="utf-8")
        ps1_path.write_text("Write-Output 'ok'\r\n", encoding="utf-8")

        raw_cmd = [str(cmd_path), "-p", "--trust", "--force", "hello"]
        resolved = hub._resolve_windows_ps1_command(raw_cmd, is_windows=True)
        self.assertEqual(
            resolved,
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ps1_path),
                "-p",
                "--trust",
                "--force",
                "hello",
            ],
        )

        # 非 Windows 环境原样返回
        self.assertEqual(
            hub._resolve_windows_ps1_command(raw_cmd, is_windows=False),
            raw_cmd,
        )

        # 同目录无 .ps1 时原样返回
        only_cmd_dir = self.tmp_dir / "only_cmd_bin"
        only_cmd_dir.mkdir(parents=True, exist_ok=True)
        only_cmd_path = only_cmd_dir / "cursor-agent.CMD"
        only_cmd_path.write_text("@echo off\r\n", encoding="utf-8")
        only_raw_cmd = [str(only_cmd_path), "-p", "hello"]
        self.assertEqual(
            hub._resolve_windows_ps1_command(only_raw_cmd, is_windows=True),
            only_raw_cmd,
        )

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
