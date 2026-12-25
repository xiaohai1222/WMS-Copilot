#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub 实时任务进度（progress）单元测试

覆盖：CLI upsert/done/fail/clear、路径穿越校验、stale 计算、
active_runs 兜底合并、/api/progress 与 /api/progress/clear。
全部使用 TemporaryDirectory monkeypatch，绝不污染真实 runs/。
"""

from __future__ import annotations

import io
import json
import os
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
import ui_server  # noqa: E402


class ProgressMonitorTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.runs_dir = self.root / "runs"
        self.progress_dir = self.runs_dir / "progress"
        self.active_runs_path = self.runs_dir / "active_runs.json"
        self.agy_brain_dir = self.root / "agy_brain"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.progress_dir.mkdir(parents=True, exist_ok=True)
        self.agy_brain_dir.mkdir(parents=True, exist_ok=True)

        self._patches = [
            mock.patch.object(hub, "RUNS_DIR", self.runs_dir),
            mock.patch.object(hub, "PROGRESS_DIR", self.progress_dir),
            mock.patch.object(hub, "ACTIVE_RUNS_PATH", self.active_runs_path),
            mock.patch.object(hub, "ACTIVE_RUN_PATH", self.runs_dir / "active_run.json"),
            mock.patch.object(hub, "LIVE_LOG_PATH", self.runs_dir / "live.log"),
            mock.patch.object(hub, "PROGRESS_STALE_SECONDS", 90),
            # 默认指向空临时目录，避免单测扫到本机真实 Antigravity 会话
            mock.patch.object(hub, "AGY_BRAIN_DIR", self.agy_brain_dir),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

        self.active_runs_path.write_text(
            json.dumps({"updated_at": "", "plan_id": None, "runs": []}, ensure_ascii=False, indent=2)
            + "\n",
            encoding="utf-8",
        )

    def _handler(self, path: str, body: dict | None = None) -> tuple[mock.Mock, ui_server.HubUIHandler]:
        handler = ui_server.HubUIHandler.__new__(ui_server.HubUIHandler)
        handler.path = path
        handler.headers = {}
        handler._read_json_body = mock.Mock(return_value=body if body is not None else {})
        handler._send_json = mock.Mock()
        return handler._send_json, handler

    def _write_live_conversation(
        self,
        conv_id: str,
        *,
        now: float,
        user_title: str = "修复进度看板扫描",
        task_lines: list[str] | None = None,
        tool_calls: list[dict] | None = None,
        write_task_log: bool = True,
        task_mtime: float | None = None,
        transcript_mtime: float | None = None,
        started_offset: float = 60.0,
    ) -> Path:
        conv_dir = self.agy_brain_dir / conv_id
        tasks_dir = conv_dir / ".system_generated" / "tasks"
        logs_dir = conv_dir / ".system_generated" / "logs"
        tasks_dir.mkdir(parents=True, exist_ok=True)
        logs_dir.mkdir(parents=True, exist_ok=True)

        transcript = logs_dir / "transcript.jsonl"
        head_obj = {
            "step_index": 0,
            "type": "USER_INPUT",
            "content": f"<USER_REQUEST>\n{user_title}\n请继续\n</USER_REQUEST>",
        }
        tail_obj = {
            "step_index": 9,
            "type": "PLANNER_RESPONSE",
            "content": "正在执行",
            "tool_calls": tool_calls
            or [
                {
                    "name": "run_command",
                    "args": {"CommandLine": "python -m unittest"},
                    "toolSummary": "跑单测",
                }
            ],
        }
        transcript.write_text(
            json.dumps(head_obj, ensure_ascii=False)
            + "\n"
            + json.dumps(tail_obj, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        t_mtime = now if transcript_mtime is None else transcript_mtime
        os.utime(transcript, (t_mtime - started_offset, t_mtime))

        if write_task_log:
            task_path = tasks_dir / "task-16.log"
            lines = task_lines or [
                "sandbox: workspace-write",
                "session id: demo",
                "--------",
                "user",
                "请执行扫描",
                "assistant",
                "开始处理 task-16",
                "running python -m unittest",
                "ok",
                "done",
            ]
            task_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tm = now - 5.0 if task_mtime is None else task_mtime
            os.utime(task_path, (tm - started_offset, tm))
        return conv_dir


class UpsertAndClearTests(ProgressMonitorTestBase):
    def test_upsert_sanitize_and_clear(self) -> None:
        self.assertEqual(hub.sanitize_progress_id("demo_1.task-A"), "demo_1.task-A")
        for bad in ("../etc/passwd", "a/b", "a\\b", "", "x" * 81, "中文", "a:b"):
            with self.assertRaises(ValueError):
                hub.sanitize_progress_id(bad)

        first = hub.upsert_progress(
            "task-a",
            title="任务 A",
            executor="cursor",
            percent=10,
            stage="init",
            detail="起步",
            now=1_000.0,
        )
        self.assertEqual(first["started_at"], 1_000.0)
        self.assertEqual(first["updated_at"], 1_000.0)
        self.assertEqual(first["source"], "reported")
        self.assertEqual(first["status"], "running")

        for i in range(12):
            hub.upsert_progress("task-a", log_line=f"line-{i}", now=1_000.0 + i + 1)

        latest = hub.upsert_progress("task-a", percent=55.5, now=2_000.0)
        self.assertEqual(latest["started_at"], 1_000.0)
        self.assertEqual(latest["updated_at"], 2_000.0)
        self.assertEqual(latest["percent"], 55.5)
        self.assertEqual(len(latest["log_tail"]), 10)
        self.assertEqual(latest["log_tail"][0], "line-2")
        self.assertEqual(latest["log_tail"][-1], "line-11")

        path = self.progress_dir / "task-a.json"
        self.assertTrue(path.exists())
        disk = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(disk["started_at"], 1_000.0)

        hub.upsert_progress("done-1", status="done", percent=100.0, eta_seconds=0, now=2_001.0)
        hub.upsert_progress("fail-1", status="failed", now=2_002.0)

        self.assertEqual(hub.clear_progress("missing-id"), 0)
        self.assertEqual(hub.clear_progress("done-1"), 1)
        self.assertFalse((self.progress_dir / "done-1.json").exists())

        removed = hub.clear_progress(None)
        self.assertEqual(removed, 1)
        self.assertFalse((self.progress_dir / "fail-1.json").exists())
        self.assertTrue((self.progress_dir / "task-a.json").exists())


class CliProgressTests(ProgressMonitorTestBase):
    def _run_cli(self, *argv: str) -> tuple[int, str, str]:
        parser = hub.build_parser()
        args = parser.parse_args(["progress", *argv])
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr):
            code = hub.cmd_progress(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cli_upsert_done_fail_clear(self) -> None:
        code, _out, err = self._run_cli("--id", "../evil", "--title", "x")
        self.assertEqual(code, 2)
        self.assertIn("非法", err)

        code, out, err = self._run_cli(
            "--id",
            "cli-demo",
            "--title",
            "CLI 演示",
            "--executor",
            "tooling",
            "--percent",
            "40",
            "--stage",
            "编码",
            "--detail",
            "写测试",
            "--eta",
            "120",
            "--sub-items",
            '[{"name":"hub","status":"running","percent":40}]',
            "--log-line",
            "started",
            "--json",
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["id"], "cli-demo")
        self.assertEqual(payload["percent"], 40.0)
        self.assertEqual(payload["status"], "running")
        self.assertEqual(payload["log_tail"], ["started"])
        self.assertEqual(len(payload["sub_items"]), 1)

        code, out, err = self._run_cli("--id", "cli-demo", "--done", "--json")
        self.assertEqual(code, 0, err)
        done_payload = json.loads(out)
        self.assertEqual(done_payload["status"], "done")
        self.assertEqual(done_payload["percent"], 100.0)
        self.assertEqual(done_payload["eta_seconds"], 0)

        code, out, err = self._run_cli("--id", "cli-fail", "--title", "失败样例", "--fail", "--json")
        self.assertEqual(code, 0, err)
        fail_payload = json.loads(out)
        self.assertEqual(fail_payload["status"], "failed")

        code, out, err = self._run_cli("--clear", "--json")
        self.assertEqual(code, 0, err)
        cleared = json.loads(out)
        self.assertTrue(cleared["ok"])
        self.assertEqual(cleared["removed"], 2)
        self.assertFalse((self.progress_dir / "cli-demo.json").exists())
        self.assertFalse((self.progress_dir / "cli-fail.json").exists())


class ListProgressTests(ProgressMonitorTestBase):
    def test_stale_flag_sorting_and_active_runs_fallback_merge(self) -> None:
        hub.upsert_progress("old-running", title="旧任务", status="running", now=100.0)
        hub.upsert_progress("fresh-running", title="新任务", status="running", percent=20, now=180.0)
        hub.upsert_progress("finished", title="完成", status="done", percent=100.0, now=190.0)

        log_name = "fallback_run.log"
        log_path = self.runs_dir / log_name
        log_path.write_text(
            "\n".join([f"log-line-{i}" for i in range(8)]) + "\n",
            encoding="utf-8",
        )
        os.utime(log_path, (150.0, 150.0))
        self.active_runs_path.write_text(
            json.dumps(
                {
                    "updated_at": "2026-12-08 15:00:00",
                    "plan_id": None,
                    "runs": [
                        {
                            "run_id": "fresh-running",
                            "title": "应被上报覆盖",
                            "agent": "cursor",
                            "status": "running",
                            "started_ts": 170.0,
                            "log_file": log_name,
                        },
                        {
                            "run_id": "fallback-run",
                            "task_id": "tooling",
                            "title": "CLI 兜底任务",
                            "agent": "cursor",
                            "role": "tooling",
                            "status": "running",
                            "started_ts": 150.0,
                            "log_file": log_name,
                        },
                        {
                            "run_id": "finished-run",
                            "title": "已结束不应出现",
                            "agent": "codex",
                            "status": "done",
                            "started_ts": 5.0,
                        },
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        result = hub.list_progress_items(now=200.0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["now"], 200.0)
        self.assertEqual(result["stale_threshold_seconds"], 90)
        self.assertEqual(result["active_count"], 3)

        ids = [item["id"] for item in result["items"]]
        self.assertEqual(ids.count("fresh-running"), 1)
        self.assertIn("fallback-run", ids)
        self.assertNotIn("finished-run", ids)

        by_id = {item["id"]: item for item in result["items"]}
        self.assertTrue(by_id["old-running"]["is_stale"])
        self.assertGreaterEqual(by_id["old-running"]["stale_seconds"], 90)
        self.assertFalse(by_id["fresh-running"]["is_stale"])
        self.assertFalse(by_id["finished"]["is_stale"])

        # running 在前，其余按 updated_at 倒序
        self.assertEqual(result["items"][-1]["id"], "finished")
        running_ids = [item["id"] for item in result["items"] if item["status"] == "running"]
        self.assertEqual(running_ids[0], "fresh-running")

        fallback = by_id["fallback-run"]
        self.assertEqual(fallback["source"], "active_run")
        self.assertIsNone(fallback["percent"])
        self.assertEqual(fallback["executor"], "cursor")
        self.assertEqual(fallback["log_tail"], [f"log-line-{i}" for i in range(3, 8)])


class ProgressApiTests(ProgressMonitorTestBase):
    def test_api_progress_get_and_clear(self) -> None:
        hub.upsert_progress("api-1", title="接口任务", percent=33, now=10.0)
        send_json, handler = self._handler("/api/progress")
        handler.do_GET()
        status, payload = send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["active_count"], 1)
        self.assertEqual(payload["items"][0]["id"], "api-1")
        self.assertEqual(payload["stale_threshold_seconds"], 90)

        hub.upsert_progress("done-x", status="done", percent=100.0, now=12.0)
        hub.upsert_progress("fail-x", status="failed", now=13.0)

        send_json, handler = self._handler("/api/progress/clear", {})
        handler.do_POST()
        status, payload = send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "removed": 2})
        self.assertTrue((self.progress_dir / "api-1.json").exists())

        hub.upsert_progress("done-y", status="done", now=14.0)
        send_json, handler = self._handler("/api/progress/clear", {"mode": "finished"})
        handler.do_POST()
        status, payload = send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload["removed"], 1)

        send_json, handler = self._handler("/api/progress/clear", {"id": "api-1"})
        handler.do_POST()
        status, payload = send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload["removed"], 1)
        self.assertFalse((self.progress_dir / "api-1.json").exists())

        send_json, handler = self._handler("/api/progress/clear", {"id": "../evil"})
        handler.do_POST()
        status, payload = send_json.call_args.args
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])


class AntigravityLiveScanTests(ProgressMonitorTestBase):
    def test_scan_antigravity_live_via_list_and_api(self) -> None:
        # 使用接近真实时间的 mtime，确保 GET /api/progress（内部 time.time()）也能扫到
        now = time.time()
        conv_id = "aabbccddeeff00112233445566778899"
        self._write_live_conversation(conv_id, now=now)
        self._write_live_conversation("stale00112233445566778899aa", now=now - 10_000.0)

        result = hub.list_progress_items(now=now)
        live_items = [item for item in result["items"] if item.get("source") == "antigravity_live"]
        self.assertEqual(len(live_items), 1)
        item = live_items[0]
        self.assertEqual(item["id"], f"agy-live:{conv_id[:12]}")
        self.assertEqual(item["executor"], "antigravity_subagent")
        self.assertEqual(item["status"], "running")
        self.assertIsNone(item["percent"])
        self.assertEqual(item["title"], "修复进度看板扫描")
        self.assertEqual(item["stage"], "正在处理中")
        self.assertNotIn(item["stage"], {"read_file", "run_command", "send_message", "update_steps"})
        self.assertTrue(item["log_tail"])
        self.assertLessEqual(len(item["log_tail"]), 10)
        self.assertIn("running python -m unittest", item["log_tail"])
        self.assertGreaterEqual(result["active_count"], 1)

        send_json, handler = self._handler("/api/progress")
        handler.do_GET()
        status, payload = send_json.call_args.args
        self.assertEqual(status, 200)
        api_live = [item for item in payload["items"] if item.get("source") == "antigravity_live"]
        self.assertEqual(len(api_live), 1)
        self.assertEqual(api_live[0]["id"], f"agy-live:{conv_id[:12]}")
        self.assertTrue(api_live[0]["log_tail"])

    def test_update_steps_and_focus_build_sub_items_percent_eta(self) -> None:
        now = 2_000.0
        conv_id = "steps00112233445566778899aa"
        steps_payload = [
            {"status": "done", "title": "梳理现有进度扫描逻辑"},
            {"status": "done", "title": "清洗人话标题"},
            {"status": "in_progress", "title": "补齐单测覆盖"},
            {"status": "pending", "title": "重启看板服务"},
        ]
        self._write_live_conversation(
            conv_id,
            now=now,
            user_title="升级 Antigravity 实时进度扫描",
            write_task_log=False,
            # Windows 下 utime 改不了创建时间；用较旧 mtime 近似 started_at
            transcript_mtime=now - 40.0,
            started_offset=0.0,
            tool_calls=[
                {
                    "name": "update_steps",
                    "args": {"steps": json.dumps(steps_payload, ensure_ascii=False)},
                },
                {
                    "name": "update_focus",
                    "args": {"focus": '"正在补齐进度扫描单测"'},
                },
                {
                    "name": "run_command",
                    "args": {"CommandLine": "python -m unittest"},
                },
            ],
        )

        scanned = hub._scan_antigravity_live_progress(now)
        self.assertEqual(len(scanned), 1)
        item = scanned[0]
        self.assertEqual(item["status"], "running")
        self.assertEqual(item["percent"], 50.0)
        self.assertEqual(item["stage"], "正在补齐进度扫描单测")
        self.assertEqual(item["title"], "补齐单测覆盖")
        self.assertNotIn("升级 Antigravity", item["title"])
        self.assertEqual(len(item["sub_items"]), 4)
        self.assertEqual(item["sub_items"][0]["status"], "done")
        self.assertEqual(item["sub_items"][0]["percent"], 100.0)
        self.assertEqual(item["sub_items"][2]["status"], "running")
        self.assertIsNone(item["sub_items"][2]["percent"])
        self.assertEqual(item["sub_items"][3]["status"], "pending")
        self.assertEqual(item["sub_items"][3]["percent"], 0)
        # elapsed≈40，已完成 2/4 → eta = int(40/2*2)=40
        self.assertEqual(item["eta_seconds"], 40)
        self.assertAlmostEqual(float(item["started_at"]), now - 40.0, delta=1.5)
        self.assertNotIn(item["stage"], hub._AGY_LOW_LEVEL_TOOL_NAMES)

    def test_bound_subagent_and_idle_exit(self) -> None:
        now = time.time()
        conv_id = "shared-prefix-123456"
        run_id = "subagent:card-progress"
        self._write_live_conversation(
            conv_id, now=now, task_lines=["正在核对实时日志"],
            tool_calls=[{"name": "update_steps", "args": {"steps": [
                {"title": "检查绑定记录", "status": "done"},
                {"title": "验证卡片合并", "status": "running"},
            ]}}],
        )
        (self.runs_dir / ".subagent_state.json").write_text(
            json.dumps({"bindings": {conv_id: run_id}}), encoding="utf-8"
        )
        self.active_runs_path.write_text(json.dumps({"runs": [{
            "run_id": run_id, "status": "running", "started_ts": now - 10,
            "title": "合并重复任务卡片", "detail": "按会话绑定合并实时进度",
        }]}), encoding="utf-8")

        done_id = "doneaa1122334455667788990011"
        self._write_live_conversation(
            done_id, now=now, user_title="已完成的子任务", write_task_log=False, transcript_mtime=now - 5.0,
            tool_calls=[
                {"name": "update_steps", "args": {"steps": json.dumps([
                    {"status": "done", "title": "改代码"},
                    {"status": "skipped", "title": "可选验收"},
                ], ensure_ascii=False)}},
                {"name": "update_focus", "args": {"focus": "收尾完成"}},
            ],
        )
        idle_id = "idlebb1122334455667788990011"
        self._write_live_conversation(
            idle_id, now=now, user_title="已回信闲置的子任务", write_task_log=True,
            task_mtime=now - 6.0, transcript_mtime=now - 6.0,
            tool_calls=[
                {"name": "update_steps", "args": {"steps": json.dumps([
                    {"status": "in_progress", "title": "仍显示未完成"},
                ], ensure_ascii=False)}},
                {"name": "send_message", "args": {"Message": "已完成汇报"}},
            ],
        )
        chat_id = "chatcc1122334455667788990011"
        self._write_live_conversation(
            chat_id, now=now, user_title="普通问答闲聊", write_task_log=False, transcript_mtime=now - 20.0,
            tool_calls=[{"name": "read_file", "args": {"path": "README.md"}}],
        )

        card, = hub.list_progress_items(now=now)["items"]
        self.assertEqual(card["id"], run_id)
        self.assertEqual(card["source"], "antigravity_live")
        self.assertEqual(card["title"], "合并重复任务卡片")
        self.assertEqual(card["detail"], "按会话绑定合并实时进度")
        self.assertEqual(card["percent"], 50)
        self.assertEqual(card["sub_items"][1]["name"], "验证卡片合并")
        self.assertEqual(card["log_tail"], ["正在核对实时日志"])


class DispatchProgressTests(ProgressMonitorTestBase):
    def test_codex_model_reaches_summary_output(self) -> None:
        total, breakdown = hub._extract_cli_token_usage(
            "codex", "OpenAI Codex\r\nMoDeL: gpt-example\r\ntokens used\r\n1,234\r\n"
        )
        self.assertEqual(total, 1234)
        self.assertEqual(breakdown["model"], "gpt-example")
        self.assertFalse(breakdown["estimated"])
        _, estimated = hub._extract_cli_token_usage("codex", "model: gpt-example\n")
        self.assertEqual(estimated["model"], "gpt-example")
        self.assertTrue(estimated["estimated"])
        self.active_runs_path.write_text(json.dumps({"runs": [{
            "run_id": "codex-test", "agent": "codex", "status": "done",
            "tokens_used": total, "token_breakdown": breakdown,
        }]}), encoding="utf-8")
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            hub.cmd_summary(hub.build_parser().parse_args(["summary", "--last", "1"]))
        self.assertIn("| codex | gpt-example |", output.getvalue())

    def test_dispatch_title_and_eta_reach_live_progress(self) -> None:
        title = "校验跨境仓库库存同步及异常订单处理结果"
        parser = hub.build_parser()
        base_args = ["dispatch", "--role", "tooling", "--prompt", "检查派单链路"]
        self.assertIsNone(parser.parse_args(base_args).eta_seconds)
        registry = {"agents": {"cursor": {"dispatch_cmd": ["{bin}"]}}}
        plan = {"assignments": {"tooling": {"assigned_to": "cursor", "scope": []}}}
        agents = {"agents": {"cursor": {"can_dispatch": True, "binary": sys.executable}}}

        for eta in (120, 0, -1, None):
            with self.subTest(eta=eta):
                flags = ["--title", title, "--eta-seconds", str(eta)] if eta is not None else []
                args = parser.parse_args(base_args + flags)
                self.assertEqual(args.title, title if flags else None)
                self.assertEqual(args.eta_seconds, eta)
                expected_title = title if flags else "检查派单链路"
                expected_eta = 120 if eta == 120 else 150

                def inspect_run(*_args, **_kwargs):
                    state = json.loads(self.active_runs_path.read_text(encoding="utf-8"))
                    run = next(run for run in state["runs"] if run["status"] == "running")
                    self.assertEqual(run["title"], expected_title)
                    self.assertEqual(run["eta_seconds"], expected_eta)
                    card, = hub.list_progress_items()["items"]
                    self.assertEqual(card["title"], expected_title)
                    self.assertEqual(card["eta_seconds"], expected_eta)
                    raise OSError("模拟进程启动失败")

                with (
                    mock.patch.object(hub, "load_registry", return_value=registry),
                    mock.patch.object(hub, "load_routing", return_value={}),
                    mock.patch.object(hub, "resolve_host", return_value="codex"),
                    mock.patch.object(hub, "compute_plan", return_value=plan),
                    mock.patch.object(hub, "probe_agents", return_value=agents),
                    mock.patch.object(hub, "_dispatch_diff_files", return_value=set()),
                    mock.patch.object(hub.subprocess, "Popen", side_effect=inspect_run) as spawn,
                    mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
                ):
                    self.assertEqual(args.func(args), 1)
                    spawn.assert_called_once()
                    self.assertIn("模拟进程启动失败", stdout.getvalue())


class ClearActiveRunsZombieTests(ProgressMonitorTestBase):
    def test_progress_reconciles_bound_and_unbound_subagents(self) -> None:
        now = float(int(time.time()))
        bindings = {}
        runs = []
        expected_done = set()
        cases = [
            ("idle", 46, 46, True),
            ("task-live", 46, 45, False),
            ("transcript-live", 45, 46, False),
            ("ended", 0, 0, True),
        ]
        for conv_id, transcript_age, task_age, done in cases:
            run_id = f"subagent:call_{conv_id}"
            bindings[conv_id] = run_id
            runs.append({"run_id": run_id, "status": "running", "started_ts": now - 200})
            conv_dir = self._write_live_conversation(
                conv_id, now=now, transcript_mtime=now - transcript_age, task_mtime=now - task_age
            )
            if conv_id == "ended":
                transcript = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
                with transcript.open("a", encoding="utf-8") as fp:
                    fp.write(json.dumps({"status": "cancelled"}) + "\n")
            if done:
                expected_done.add(run_id)

        for name, age, log_age, done in (
            ("orphan", 121, None, True),
            ("new", 120, None, False),
            ("heartbeat", 200, 120, False),
        ):
            run_id = f"subagent:{name}"
            run = {"run_id": run_id, "status": "running", "started_ts": now - age}
            if log_age is not None:
                log_path = self.runs_dir / f"{name}.log"
                log_path.write_text("心跳", encoding="utf-8")
                os.utime(log_path, (now - log_age, now - log_age))
                run["log_file"] = log_path.name
            runs.append(run)
            if done:
                expected_done.add(run_id)

        (self.runs_dir / ".subagent_state.json").write_text(
            json.dumps({"bindings": bindings}), encoding="utf-8"
        )
        self.active_runs_path.write_text(json.dumps({"plan_id": "plan", "runs": runs}), encoding="utf-8")
        with mock.patch.object(hub, "_scan_antigravity_live_progress", return_value=[]):
            listed = hub.list_progress_items(now=now)
        self.assertEqual(
            {item["id"] for item in listed["items"]},
            {run["run_id"] for run in runs} - expected_done,
        )
        saved = json.loads(self.active_runs_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["plan_id"], "plan")
        self.assertEqual({run["run_id"] for run in saved["runs"] if run["status"] == "done"}, expected_done)
        self.assertEqual({run["run_id"] for run in saved["runs"] if run.get("finished_at")}, expected_done)

    def test_clear_colon_run_id_from_active_runs_and_api(self) -> None:
        zombie_id = "subagent:call_12345"
        self.active_runs_path.write_text(
            json.dumps(
                {
                    "updated_at": "2026-12-08 15:00:00",
                    "plan_id": None,
                    "runs": [
                        {
                            "run_id": zombie_id,
                            "id": zombie_id,
                            "title": "僵尸子 Agent",
                            "agent": "antigravity",
                            "status": "running",
                            "started_ts": 10.0,
                        },
                        {
                            "run_id": "keep-me",
                            "title": "保留",
                            "agent": "cursor",
                            "status": "running",
                            "started_ts": 20.0,
                        },
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        self.assertEqual(hub.clear_progress(zombie_id), 1)
        state = json.loads(self.active_runs_path.read_text(encoding="utf-8"))
        self.assertEqual([run.get("run_id") for run in state.get("runs") or []], ["keep-me"])

        self.active_runs_path.write_text(
            json.dumps({"runs": [{"run_id": zombie_id, "id": zombie_id, "status": "running", "started_ts": 11.0}]}),
            encoding="utf-8",
        )
        send_json, handler = self._handler("/api/progress/clear", {"id": zombie_id})
        handler.do_POST()
        status, payload = send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "removed": 1})
        state = json.loads(self.active_runs_path.read_text(encoding="utf-8"))
        self.assertEqual(state.get("runs"), [])


if __name__ == "__main__":
    unittest.main()
