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
        handler._read_json_body = mock.Mock(return_value=body if body is not None else {})
        handler._send_json = mock.Mock()
        return handler._send_json, handler


class SanitizeProgressIdTests(ProgressMonitorTestBase):
    def test_accepts_safe_ids(self) -> None:
        self.assertEqual(hub.sanitize_progress_id("demo_1.task-A"), "demo_1.task-A")

    def test_rejects_path_traversal(self) -> None:
        for bad in ("../etc/passwd", "a/b", "a\\b", "", "x" * 81, "中文", "a:b"):
            with self.assertRaises(ValueError):
                hub.sanitize_progress_id(bad)


class UpsertAndClearTests(ProgressMonitorTestBase):
    def test_upsert_preserves_started_at_and_log_tail_limit(self) -> None:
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

    def test_clear_specific_and_finished_only(self) -> None:
        hub.upsert_progress("keep-running", status="running", now=10.0)
        hub.upsert_progress("done-1", status="done", percent=100.0, eta_seconds=0, now=11.0)
        hub.upsert_progress("fail-1", status="failed", now=12.0)

        self.assertEqual(hub.clear_progress("missing-id"), 0)
        self.assertEqual(hub.clear_progress("done-1"), 1)
        self.assertFalse((self.progress_dir / "done-1.json").exists())

        removed = hub.clear_progress(None)
        self.assertEqual(removed, 1)
        self.assertFalse((self.progress_dir / "fail-1.json").exists())
        self.assertTrue((self.progress_dir / "keep-running.json").exists())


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

    def test_cli_rejects_path_traversal_id(self) -> None:
        code, _out, err = self._run_cli("--id", "../evil", "--title", "x")
        self.assertEqual(code, 2)
        self.assertIn("非法", err)


class DispatchScopeTests(ProgressMonitorTestBase):
    def test_status_paths_include_staged_untracked_and_renamed_files(self) -> None:
        status = b"M  scripts/staged.py\0?? scripts/new file.py\0R  scripts/new.py\0scripts/old.py\0"
        with mock.patch.object(hub.subprocess, "run") as git:
            git.return_value.stdout = status
            self.assertEqual(hub._dispatch_diff_files(), {
                "scripts/staged.py", "scripts/new file.py", "scripts/new.py", "scripts/old.py",
            })

    def test_owned_files_accept_mixed_cli_separators(self) -> None:
        args = hub.build_parser().parse_args([
            "dispatch", "--role", "tooling", "--prompt", "测试",
            "--owned-files", "scripts/a.py,", "scripts/b.py,scripts/c.py",
            "--owned-files", "scripts/with space.py",
        ])
        with mock.patch.object(hub, "execute_dispatch", return_value=(0, {})) as dispatch:
            with mock.patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(args.func(args), 0)
        self.assertEqual(dispatch.call_args.kwargs["owned_files"], [
            "scripts/a.py", "scripts/b.py", "scripts/c.py", "scripts/with space.py",
        ])

    def test_out_of_scope_excludes_other_shared_runs_and_initial_locks(self) -> None:
        self.active_runs_path.write_text(json.dumps({"runs": [
            {"run_id": "self", "status": "running", "owned_files": ["scripts/self.py"]},
            {"run_id": "peer", "status": "running", "owned_files": ["other/peer.py"],
             "lock_scope": ["other/locked.py"]},
            {"run_id": "done", "status": "done", "owned_files": ["other/done.py"]},
            {"run_id": "isolated", "status": "running", "workspace_mode": "worktree",
             "owned_files": ["other/isolated.py"]},
        ]}), encoding="utf-8")
        changed = {
            "scripts/self.py", "other/peer.py", "other/locked.py", "other/initial.py",
            "other/done.py", "other/isolated.py",
        }
        self.assertEqual(hub._dispatch_out_of_scope_files(
            changed, "self", ["scripts/**"], ["scripts/self.py"], ["other/initial.py"],
            isolated=False,
        ), ["other/done.py", "other/isolated.py"])
        self.assertEqual(hub._dispatch_out_of_scope_files(
            changed, "self", ["scripts/**"], ["scripts/self.py"], [], isolated=True,
        ), sorted(changed - {"scripts/self.py"}))


class ListProgressTests(ProgressMonitorTestBase):
    def test_stale_flag_and_sorting(self) -> None:
        hub.upsert_progress("old-running", title="旧任务", status="running", now=100.0)
        hub.upsert_progress("fresh-running", title="新任务", status="running", now=180.0)
        hub.upsert_progress("finished", title="完成", status="done", percent=100.0, now=190.0)

        result = hub.list_progress_items(now=200.0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["now"], 200.0)
        self.assertEqual(result["stale_threshold_seconds"], 90)
        self.assertEqual(result["active_count"], 2)

        by_id = {item["id"]: item for item in result["items"]}
        self.assertTrue(by_id["old-running"]["is_stale"])
        self.assertGreaterEqual(by_id["old-running"]["stale_seconds"], 90)
        self.assertFalse(by_id["fresh-running"]["is_stale"])
        self.assertFalse(by_id["finished"]["is_stale"])

        # running 在前，其余按 updated_at 倒序
        statuses = [item["status"] for item in result["items"]]
        self.assertEqual(statuses.count("running"), 2)
        self.assertEqual(statuses[-1], "done")
        running_ids = [item["id"] for item in result["items"] if item["status"] == "running"]
        self.assertEqual(running_ids[0], "fresh-running")

    def test_active_runs_fallback_merge_and_log_tail(self) -> None:
        hub.upsert_progress("reported-1", title="已上报", percent=20, now=50.0)

        log_name = "fallback_run.log"
        log_path = self.runs_dir / log_name
        log_path.write_text(
            "\n".join([f"log-line-{i}" for i in range(8)]) + "\n",
            encoding="utf-8",
        )
        self.active_runs_path.write_text(
            json.dumps(
                {
                    "updated_at": "2026-12-08 15:00:00",
                    "plan_id": None,
                    "runs": [
                        {
                            "run_id": "reported-1",
                            "title": "应被上报覆盖",
                            "agent": "cursor",
                            "status": "running",
                            "started_ts": 40.0,
                            "log_file": log_name,
                        },
                        {
                            "run_id": "fallback-run",
                            "task_id": "tooling",
                            "title": "CLI 兜底任务",
                            "agent": "cursor",
                            "role": "tooling",
                            "status": "running",
                            "started_ts": 10.0,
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

        result = hub.list_progress_items(now=100.0)
        ids = [item["id"] for item in result["items"]]
        self.assertIn("reported-1", ids)
        self.assertIn("fallback-run", ids)
        self.assertNotIn("finished-run", ids)
        # reported-1 只保留主动上报，不重复兜底
        self.assertEqual(ids.count("reported-1"), 1)

        fallback = next(item for item in result["items"] if item["id"] == "fallback-run")
        self.assertEqual(fallback["source"], "active_run")
        self.assertIsNone(fallback["percent"])
        self.assertEqual(fallback["executor"], "cursor")
        self.assertEqual(fallback["log_tail"], [f"log-line-{i}" for i in range(3, 8)])
        self.assertEqual(result["active_count"], 2)


class ProgressApiTests(ProgressMonitorTestBase):
    def test_get_api_progress(self) -> None:
        hub.upsert_progress("api-1", title="接口任务", percent=33, now=10.0)
        send_json, handler = self._handler("/api/progress")
        handler.do_GET()
        status, payload = send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["active_count"], 1)
        self.assertEqual(payload["items"][0]["id"], "api-1")
        self.assertEqual(payload["stale_threshold_seconds"], 90)

    def test_post_api_progress_clear_modes(self) -> None:
        hub.upsert_progress("run-x", status="running", now=1.0)
        hub.upsert_progress("done-x", status="done", percent=100.0, now=2.0)
        hub.upsert_progress("fail-x", status="failed", now=3.0)

        send_json, handler = self._handler("/api/progress/clear", {})
        handler.do_POST()
        status, payload = send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "removed": 2})
        self.assertTrue((self.progress_dir / "run-x.json").exists())

        hub.upsert_progress("done-y", status="done", now=4.0)
        send_json, handler = self._handler("/api/progress/clear", {"mode": "finished"})
        handler.do_POST()
        status, payload = send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload["removed"], 1)

        send_json, handler = self._handler("/api/progress/clear", {"id": "run-x"})
        handler.do_POST()
        status, payload = send_json.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload["removed"], 1)
        self.assertFalse((self.progress_dir / "run-x.json").exists())

        send_json, handler = self._handler("/api/progress/clear", {"id": "../evil"})
        handler.do_POST()
        status, payload = send_json.call_args.args
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])


class AntigravityLiveScanTests(ProgressMonitorTestBase):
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

    def test_scan_antigravity_live_via_list_and_api(self) -> None:
        # 使用接近真实时间的 mtime，确保 GET /api/progress（内部 time.time()）也能扫到
        now = time.time()
        conv_id = "aabbccddeeff00112233445566778899"
        self._write_live_conversation(conv_id, now=now)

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

    def test_stale_conversation_not_scanned(self) -> None:
        now = time.time()
        conv_id = "stale00112233445566778899aa"
        self._write_live_conversation(conv_id, now=now - 10_000.0)
        scanned = hub._scan_antigravity_live_progress(now)
        self.assertEqual(scanned, [])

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
        # 标题优先取进行中步骤，统一「任务：」前缀，且不抓旧用户提问整句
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
        self.assertGreater(now - float(item["started_at"]), 5)
        # 本轮 started_at 取 transcript mtime（非会话创建时间）
        self.assertAlmostEqual(float(item["started_at"]), now - 40.0, delta=1.5)
        self.assertNotIn(item["stage"], hub._AGY_LOW_LEVEL_TOOL_NAMES)

    def test_finished_or_idle_send_message_not_marked_running(self) -> None:
        now = 3_000.0

        done_id = "doneaa1122334455667788990011"
        self._write_live_conversation(
            done_id,
            now=now,
            user_title="已完成的子任务",
            write_task_log=False,
            transcript_mtime=now - 5.0,
            tool_calls=[
                {
                    "name": "update_steps",
                    "args": {
                        "steps": json.dumps(
                            [
                                {"status": "done", "title": "改代码"},
                                {"status": "skipped", "title": "可选验收"},
                            ],
                            ensure_ascii=False,
                        )
                    },
                },
                {"name": "update_focus", "args": {"focus": "收尾完成"}},
            ],
        )

        idle_id = "idlebb1122334455667788990011"
        self._write_live_conversation(
            idle_id,
            now=now,
            user_title="已回信闲置的子任务",
            write_task_log=True,
            task_mtime=now - 6.0,
            transcript_mtime=now - 6.0,
            tool_calls=[
                {
                    "name": "update_steps",
                    "args": {
                        "steps": json.dumps(
                            [{"status": "in_progress", "title": "仍显示未完成"}],
                            ensure_ascii=False,
                        )
                    },
                },
                {
                    "name": "send_message",
                    "args": {"Message": "已完成汇报"},
                },
            ],
        )

        chat_id = "chatcc1122334455667788990011"
        self._write_live_conversation(
            chat_id,
            now=now,
            user_title="普通问答闲聊",
            write_task_log=False,
            transcript_mtime=now - 20.0,
            tool_calls=[
                {
                    "name": "read_file",
                    "args": {"path": "README.md"},
                }
            ],
        )

        scanned = hub._scan_antigravity_live_progress(now)
        ids = {item["id"] for item in scanned}
        self.assertNotIn(f"agy-live:{done_id[:12]}", ids)
        self.assertNotIn(f"agy-live:{idle_id[:12]}", ids)
        self.assertNotIn(f"agy-live:{chat_id[:12]}", ids)
        self.assertEqual(scanned, [])

    def test_plain_user_message_clears_previous_turn_progress(self) -> None:
        now = 3_500.0
        conv_dir = self._write_live_conversation(
            "oldturn00112233445566778899",
            now=now,
            user_title="旧轮次库存对账",
            write_task_log=False,
            tool_calls=[
                {"name": "update_steps", "args": {"steps": [{"status": "in_progress", "title": "库存对账"}]}},
                {"name": "update_focus", "args": {"focus": "检查库存"}},
            ],
        )
        transcript = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        head = transcript.read_text(encoding="utf-8")
        tail = json.dumps({"role": "user", "content": "现在几点了？"}, ensure_ascii=False)
        transcript.write_text(head + tail + "\n", encoding="utf-8")
        os.utime(transcript, (now, now))

        self.assertEqual(hub._scan_antigravity_live_progress(now), [])
        self.assertEqual(hub._extract_latest_agy_user_title(head, tail), "现在几点了？")
        signals = hub._parse_agy_transcript_live_signals(head, tail)
        self.assertIsNone(signals["steps"])
        self.assertEqual(signals["focus"], "")
        self.assertEqual(signals["last_tool"], "")
        self.assertFalse(signals["turn_completed"])

    def test_final_reply_hides_running_steps_without_recent_task_log(self) -> None:
        now = 3_600.0
        conv_dir = self._write_live_conversation(
            "finalturn001122334455667788",
            now=now,
            task_mtime=now - 16,
            tool_calls=[
                {"name": "update_steps", "args": {"steps": [{"status": "in_progress", "title": "检查库存"}]}},
            ],
        )
        transcript = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        final_reply = {"type": "PLANNER_RESPONSE", "content": "库存已核对。", "tool_calls": []}
        with transcript.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(final_reply, ensure_ascii=False) + "\n")
        os.utime(transcript, (now, now))

        self.assertEqual(hub._scan_antigravity_live_progress(now), [])
        task_log = conv_dir / ".system_generated" / "tasks" / "task-16.log"
        os.utime(task_log, (now - 5, now - 5))
        self.assertEqual(len(hub._scan_antigravity_live_progress(now)), 1)

    def test_prefers_latest_user_title_not_conversation_head(self) -> None:
        now = 4_000.0
        conv_id = "latest00112233445566778899aa"
        conv_dir = self._write_live_conversation(
            conv_id,
            now=now,
            user_title="旧话题：昨天的库存对账",
            write_task_log=True,
            task_mtime=now - 3.0,
            transcript_mtime=now - 2.0,
            tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo ok"}}],
        )
        transcript = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
        # 追加本轮最新用户提问到尾部
        latest = {
            "step_index": 20,
            "type": "USER_INPUT",
            "content": "<USER_REQUEST>\n本轮修复水位自动降档\n请继续\n</USER_REQUEST>",
        }
        with transcript.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(latest, ensure_ascii=False) + "\n")
            fp.write(
                json.dumps(
                    {
                        "step_index": 21,
                        "type": "PLANNER_RESPONSE",
                        "content": "继续",
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo ok"}}],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        os.utime(transcript, (now - 2.0, now - 2.0))

        scanned = hub._scan_antigravity_live_progress(now)
        self.assertEqual(len(scanned), 1)
        title = scanned[0]["title"]
        self.assertFalse(title.startswith("任务："))
        self.assertIn("水位自动降档", title)
        self.assertNotIn("昨天的库存对账", title)
        self.assertLessEqual(len(title), 16)

    def test_manual_stop_and_45s_idle_exit_running(self) -> None:
        now = 5_000.0

        stop_id = "stopaa1122334455667788990011"
        stop_dir = self._write_live_conversation(
            stop_id,
            now=now,
            user_title="正在改代码",
            write_task_log=True,
            task_mtime=now - 5.0,
            transcript_mtime=now - 1.0,
            tool_calls=[{"name": "run_command", "args": {"CommandLine": "echo work"}}],
        )
        transcript = stop_dir / ".system_generated" / "logs" / "transcript.jsonl"
        with transcript.open("a", encoding="utf-8") as fp:
            fp.write(
                json.dumps(
                    {
                        "step_index": 99,
                        "type": "USER_CANCELLED",
                        "status": "cancelled",
                        "content": "用户手动停止",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        os.utime(transcript, (now - 1.0, now - 1.0))

        stale_id = "stalebb1122334455667788990011"
        self._write_live_conversation(
            stale_id,
            now=now,
            user_title="无写入应退出进行中",
            write_task_log=True,
            task_mtime=now - 60.0,
            transcript_mtime=now - 60.0,
            tool_calls=[
                {
                    "name": "update_steps",
                    "args": {
                        "steps": json.dumps(
                            [{"status": "in_progress", "title": "看起来还在跑"}],
                            ensure_ascii=False,
                        )
                    },
                }
            ],
        )

        scanned = hub._scan_antigravity_live_progress(now)
        ids = {item["id"] for item in scanned}
        self.assertNotIn(f"agy-live:{stop_id[:12]}", ids)
        self.assertNotIn(f"agy-live:{stale_id[:12]}", ids)

    def test_bound_subagent_uses_run_title_and_live_progress(self) -> None:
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

        card, = hub.list_progress_items(now=now)["items"]
        self.assertEqual(card["id"], run_id)
        self.assertEqual(card["source"], "antigravity_live")
        self.assertEqual(card["title"], "合并重复任务卡片")
        self.assertEqual(card["detail"], "按会话绑定合并实时进度")
        self.assertEqual(card["percent"], 50)
        self.assertEqual(card["sub_items"][1]["name"], "验证卡片合并")
        self.assertEqual(card["log_tail"], ["正在核对实时日志"])

    def test_unbound_subagent_uses_task_log_summary(self) -> None:
        now = time.time()
        self._write_live_conversation(
            "unbound", now=now, user_title="子任务执行中",
            task_lines=["sandbox: workspace-write", "任务摘要：合并重复任务卡片。", "正在执行"],
        )
        card, = hub.list_progress_items(now=now)["items"]
        self.assertEqual(card["title"], "合并重复任务卡片")
        self.assertEqual(card["detail"], "合并重复任务卡片")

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

    def test_eta_uses_latest_fifteen_successes_for_each_agent(self) -> None:
        runs = [
            {"agent": "codex", "status": "done", "started_ts": index,
             "duration_seconds": index * 10 if index > 5 else 1000}
            for index in range(1, 21)
        ]
        runs.extend([
            {"agent": "codex", "status": "failed", "started_ts": 21, "duration_seconds": 1000},
            {"agent": "cursor", "status": "done", "started_ts": 22, "duration_seconds": 1000},
        ])
        self.active_runs_path.write_text(json.dumps({"runs": runs}), encoding="utf-8")
        for supplied, expected in ((None, 140), (83, 140), (84, 84), (200, 200)):
            with self.subTest(supplied=supplied):
                self.assertEqual(hub._estimate_agent_eta_seconds("codex", supplied), expected)
        for agent, expected in (("cursor", 150), ("claude", 150), ("antigravity_subagent", 45)):
            self.assertEqual(hub._estimate_agent_eta_seconds(agent, None), expected)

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


class CleanHumanTitleTests(ProgressMonitorTestBase):
    def test_live_title_fallback_is_human_readable(self) -> None:
        self.assertEqual(hub._resolve_agy_live_title(
            sub_items=[], focus_text="", head_text="", tail_text="", conv_id="3b3955e9",
        ), "协同任务")

    def test_progress_titles_localize_roles_and_prefer_chinese_waiting_intent(self) -> None:
        for english, chinese in {
            "Test Fixer": "修复单测",
            "Code Fixer": "修复代码",
            "Diff Auditor": "变更复核",
            "Unit Test Runner": "运行单测",
            "Codebase Researcher": "代码调研",
        }.items():
            with self.subTest(role=english):
                self.assertEqual(hub._format_progress_task_title(f"任务: 任务：{english}"), chinese)
        self.assertEqual(hub._format_progress_task_title("任务：" + "验" * 20), "验" * 16)
        self.assertEqual(
            hub._format_progress_task_title("Waiting for backend: 校验库存结果"), "校验库存结果"
        )
        self.assertEqual(
            hub._resolve_agy_live_title(
                sub_items=[{"status": "running", "name": "Waiting for Test Fixer"}],
                focus_text="",
                head_text=json.dumps(
                    {"type": "USER_INPUT", "content": "<USER_REQUEST>\n修复库存校验\n</USER_REQUEST>"},
                    ensure_ascii=False,
                ),
                tail_text="",
                conv_id="test",
            ),
            "修复库存校验",
        )
        item = hub._active_run_to_progress_item(
            {"run_id": "demo", "title": "Waiting for Test Fixer", "task_id": "修复库存校验",
             "stage": "Diff Auditor"},
            100.0,
        )
        self.assertEqual(item["title"], "修复库存校验")
        self.assertEqual(item["stage"], "变更复核")

    def test_clean_human_title_strips_prompt_and_regex(self) -> None:
        raw = (
            "你是 [tooling] 工程师，请严格只在你负责的文件范围内改动："
            "任务目标：升级进度扫描 `s*(.+?)\\s*` 与 \\\\d+ 过滤"
        )
        cleaned = hub._clean_human_title(raw)
        self.assertTrue(cleaned)
        self.assertLessEqual(len(cleaned), 36)
        self.assertNotIn("你是", cleaned)
        self.assertNotIn("任务目标", cleaned)
        self.assertNotIn("请严格只在你负责的文件范围内改动", cleaned)
        self.assertNotIn("s*(", cleaned)
        self.assertNotIn("\\\\d+", cleaned)

        self.assertEqual(hub._clean_human_title("read_file"), "")
        self.assertEqual(hub._humanize_progress_stage("send_message"), "正在处理中")

    def test_active_runs_fallback_title_and_stage_are_humanized(self) -> None:
        self.active_runs_path.write_text(
            json.dumps(
                {
                    "updated_at": "2026-12-08 15:00:00",
                    "plan_id": None,
                    "runs": [
                        {
                            "run_id": "fallback-human",
                            "title": "你是 [frontend] 工程师，请严格只在你负责的文件范围内改动：修复侧栏折叠",
                            "agent": "cursor",
                            "role": "read_file",
                            "status": "running",
                            "started_ts": 10.0,
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        result = hub.list_progress_items(now=100.0)
        item = next(x for x in result["items"] if x["id"] == "fallback-human")
        self.assertNotIn("你是", item["title"])
        self.assertNotIn("请严格", item["title"])
        self.assertIn("修复侧栏折叠", item["title"])
        self.assertEqual(item["stage"], "正在处理中")
        self.assertNotEqual(item["stage"], "read_file")


class ClearActiveRunsZombieTests(ProgressMonitorTestBase):
    def test_clear_progress_removes_colon_run_id_from_active_runs(self) -> None:
        zombie_id = "subagent:call_12345"
        self.active_runs_path.write_text(
            json.dumps(
                {
                    "updated_at": "2026-12-08 15:00:00",
                    "plan_id": None,
                    "runs": [
                        {
                            "run_id": zombie_id,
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

        removed = hub.clear_progress(zombie_id)
        self.assertEqual(removed, 1)
        state = json.loads(self.active_runs_path.read_text(encoding="utf-8"))
        run_ids = [run.get("run_id") for run in state.get("runs") or []]
        self.assertNotIn(zombie_id, run_ids)
        self.assertIn("keep-me", run_ids)

    def test_post_api_progress_clear_colon_id(self) -> None:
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
                            "title": "API 清理僵尸",
                            "agent": "antigravity",
                            "status": "running",
                            "started_ts": 11.0,
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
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
