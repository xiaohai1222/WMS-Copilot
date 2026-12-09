#!/usr/bin/env python3
"""Unit tests for Antigravity .agent-hub lifecycle hooks."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import agy_hook  # noqa: E402
import hub  # noqa: E402


def _mock_plan(frontend_mode: str = "dispatch_cli", reviewer_mode: str = "dispatch_cli") -> dict:
    return {
        "project": "WMS-Copilot",
        "machine_label": "TEST-PC",
        "default_host": "antigravity",
        "host": "antigravity",
        "online_cli_workers": [
            w
            for w, m in (("cursor", frontend_mode), ("codex", reviewer_mode))
            if m == "dispatch_cli"
        ],
        "assignments": {
            "backend": {
                "title": "后端与 AI 编排",
                "scope": ["apps/agent/**", "apps/mcp-server/**", "data/kb_docs/**", "infra/**"],
                "assigned_to": "antigravity",
                "execution_mode": "host_self",
            },
            "frontend": {
                "title": "前端工作台",
                "scope": ["apps/web/**"],
                "assigned_to": "cursor" if frontend_mode == "dispatch_cli" else "antigravity",
                "execution_mode": frontend_mode,
            },
            "reviewer": {
                "title": "独立质检",
                "scope": ["evals/**", "data/eval_dataset.jsonl", "docs/review_*.md"],
                "assigned_to": "codex" if reviewer_mode == "dispatch_cli" else "antigravity",
                "execution_mode": reviewer_mode,
            },
        },
    }


class TestAgyHook(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        active_runs = mock.patch.object(hub, "ACTIVE_RUNS_PATH", Path(tmp.name) / "active_runs.json")
        active_runs.start()
        self.addCleanup(active_runs.stop)
        for attr in ("AUDIT_LOG_FILE", "LOCAL_OVERRIDE_FILE"):
            patcher = mock.patch.object(agy_hook, attr, Path(tmp.name) / attr)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_dispatch_reminders_are_advisory(self) -> None:
        command = (
            'python .agent-hub/bin/hub.py dispatch --role tooling --agent=cursor '
            '--owned-files="a,b,c" --owned-files "d e"'
        )
        payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
        for level, cooldown, online, expect_mix in (
            ("green", 0, ["codex"], True),
            ("green", 4_000_000_000, ["codex"], False),
            ("yellow", 0, ["codex"], False),
            ("green", 0, [], False),
        ):
            with (
                self.subTest(level=level, cooldown=cooldown, online=online),
                mock.patch.object(agy_hook, "get_cached_plan", return_value={"online_cli_workers": online}),
                mock.patch.object(agy_hook, "_read_local_override", return_value={"cooldowns": {"codex": cooldown}}),
                mock.patch.object(hub, "get_quota_level", return_value=level),
            ):
                result = agy_hook.handle_pre_tool_use(payload)
                self.assertEqual(result["decision"], "allow")
                self.assertIn("拆细并行", result["reason"])
                self.assertEqual("混派" in result["reason"], expect_mix)
        self.assertEqual(agy_hook._dispatch_reminders(command.replace("--agent=cursor", "").replace('"d e"', "c")), [])

    def test_subagent_title_prefers_short_chinese_prompt(self) -> None:
        prompt = (
            "[Agent Hub 自动派单约束]\n你是按单执行的 Worker。\n禁止修改清单外文件。\n"
            "[具体任务]\n1. 请新增卡片预计耗时，并在进度条旁展示剩余时间。"
        )
        with (
            mock.patch.object(agy_hook, "SUBAGENT_STATE_FILE", hub.ACTIVE_RUNS_PATH.with_name("subagents.json")),
            mock.patch.object(hub, "RUNS_DIR", hub.ACTIVE_RUNS_PATH.parent),
            mock.patch.object(hub, "_append_live_log"),
        ):
            roles = ("Reviewer", "测试与变更复核", "变更复核", "修复单测", "后端开发", "前端开发", "子任务执行中", "")
            for index, role in enumerate(roles):
                with self.subTest(role=role):
                    agy_hook._record_invoke_subagent({}, {"id": str(index), "args": {"Role": role, "Prompt": prompt}})
                    run = next(run for run in hub._read_active_runs_raw()["runs"] if run["run_id"] == f"subagent:{index}")
                    self.assertEqual(run["title"], "新增卡片预计耗时")
                    self.assertEqual(run["detail"], "新增卡片预计耗时，并在进度条旁展示剩余时间")
                    self.assertLessEqual(len(run["detail"]), 40)

    def test_pre_invocation_and_session_end_heal_subagent_runs(self) -> None:
        now = 1_800_000_000
        for event in ("PreInvocation", "SessionEnd"):
            with self.subTest(event=event), mock.patch.object(agy_hook.time, "time", return_value=now):
                runs = [
                    {"run_id": run_id, "status": "running", "started_ts": now - age, **fields}
                    for run_id, age, fields in (
                        ("subagent:stale", 46, {}),
                        ("subagent:finished", 5, {"finished_ts": now - 1}),
                        ("subagent:boundary", 45, {}),
                        ("subagent:heartbeat", 80, {"last_activity_ts": now - 5}),
                        ("cli:external", 80, {}),
                    )
                ]
                with hub._active_runs_file_lock():
                    hub._write_active_runs_state(runs, plan_id="plan")
                agy_hook.dispatch_event(event, {})
                state = hub._read_active_runs_raw()
                self.assertEqual(state["plan_id"], "plan")
                self.assertEqual(
                    {run["run_id"] for run in state["runs"] if run["status"] == "done"},
                    {"subagent:stale", "subagent:finished"},
                )

    def test_session_start_injects_routing(self) -> None:
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            res = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
        steps = res.get("injectSteps") or []
        self.assertEqual(len(steps), 1)
        msg = steps[0]["systemMessage"]["systemMessage"]
        self.assertIn("TEST-PC", msg)
        self.assertIn("cursor", msg)
        self.assertIn("codex", msg)

    def test_pre_tool_use_denies_live_external_lease(self) -> None:
        target = str(hub.REPO_ROOT / "scripts" / "leased.py")
        payload = {"toolCall": {"name": "edit_file", "args": {"Path": target}}}
        hub.acquire_file_lock("live-lease", "tooling", "codex", ["scripts/leased.py"])
        with mock.patch.object(agy_hook, "get_cached_plan", return_value={"assignments": {}}):
            result = agy_hook.handle_pre_tool_use(payload)
            self.assertEqual(result["decision"], "deny")
            self.assertIn("live-lease", result["reason"])
            self.assertIn("8200", result["reason"])
            with mock.patch.object(hub, "_is_pid_alive", return_value=False):
                self.assertEqual(agy_hook.handle_pre_tool_use(payload)["decision"], "allow")
            hub.force_release_lock("live-lease")
            self.assertEqual(agy_hook.handle_pre_tool_use(payload)["decision"], "allow")

    def test_pre_tool_use_denies_online_frontend_cli(self) -> None:
        target = str(hub.REPO_ROOT / "apps" / "web" / "app" / "login" / "page.tsx")
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            res = agy_hook.handle_pre_tool_use(
                {"toolCall": {"name": "edit_file", "args": {"Path": target}}}
            )
        self.assertEqual(res.get("decision"), "deny")
        self.assertIn("cursor", res.get("reason", ""))

    def test_pre_tool_use_denies_online_reviewer_cli(self) -> None:
        target = str(hub.REPO_ROOT / "evals" / "test_eval.py")
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            res = agy_hook.handle_pre_tool_use(
                {"toolCall": {"name": "write_file", "args": {"Path": target}}}
            )
        self.assertEqual(res.get("decision"), "deny")
        self.assertIn("codex", res.get("reason", ""))

    def test_pre_tool_use_allows_when_cli_offline_fallback(self) -> None:
        target = str(hub.REPO_ROOT / "apps" / "web" / "app" / "login" / "page.tsx")
        with mock.patch.object(
            agy_hook, "get_cached_plan", return_value=_mock_plan(frontend_mode="host_self")
        ):
            res_commander = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "root-1",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "edit_file", "args": {"Path": target}},
                }
            )
            res_subagent = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "sub-2",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "edit_file", "args": {"Path": target}},
                }
            )
        self.assertEqual(res_commander.get("decision"), "deny")
        self.assertIn("invoke_subagent", res_commander.get("reason", ""))
        self.assertEqual(res_subagent, {"decision": "allow"})

    def test_pre_tool_use_allows_backend_and_outside_repo(self) -> None:
        backend_target = str(hub.REPO_ROOT / "apps" / "agent" / "src" / "wms_agent" / "api" / "app.py")
        docs_target = str(hub.REPO_ROOT / "docs" / "04_V2_AI执行大纲与阶段任务清单.md")
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            res_commander_backend = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "root-1",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "edit_file", "args": {"Path": backend_target}},
                }
            )
            res_subagent_backend = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "sub-2",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "edit_file", "args": {"Path": backend_target}},
                }
            )
            res_docs = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "root-1",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "edit_file", "args": {"Path": docs_target}},
                }
            )
            res_outside = agy_hook.handle_pre_tool_use(
                {"toolCall": {"name": "write_file", "args": {"Path": "C:/temp/scratch.md"}}}
            )
        self.assertEqual(res_commander_backend.get("decision"), "deny")
        self.assertIn("invoke_subagent", res_commander_backend.get("reason", ""))
        self.assertEqual(res_subagent_backend, {"decision": "allow"})
        self.assertEqual(res_docs, {"decision": "allow"})
        self.assertEqual(res_outside, {"decision": "allow"})

    def test_pre_tool_use_follows_dynamic_override_routing(self) -> None:
        backend_target = str(hub.REPO_ROOT / "apps" / "agent" / "src" / "wms_agent" / "api" / "app.py")
        dynamic_plan = _mock_plan()
        dynamic_plan["assignments"]["backend"]["assigned_to"] = "codex"
        dynamic_plan["assignments"]["backend"]["execution_mode"] = "dispatch_cli"
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=dynamic_plan):
            res = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "sub-2",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "edit_file", "args": {"Path": backend_target}},
                }
            )
        self.assertEqual(res.get("decision"), "deny")
        self.assertIn("codex", res.get("reason", ""))

    def test_pre_tool_use_ignores_read_only_tools_on_frontend_scope(self) -> None:
        target = str(hub.REPO_ROOT / "apps" / "web" / "app" / "login" / "page.tsx")
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            res = agy_hook.handle_pre_tool_use(
                {"toolCall": {"name": "read_file", "args": {"Path": target}}}
            )
        self.assertEqual(res, {"decision": "allow"})

    def test_pre_invocation_heartbeat_only_on_long_chat(self) -> None:
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            short_res = agy_hook.handle_pre_invocation({"invocationNum": 1, "initialNumSteps": 2})
            long_init = agy_hook.handle_pre_invocation({"invocationNum": 1, "initialNumSteps": 20})
            periodic = agy_hook.handle_pre_invocation({"invocationNum": 12, "initialNumSteps": 2})
        self.assertEqual(short_res, {})
        self.assertIn("injectSteps", long_init)
        self.assertIn("injectSteps", periodic)

    def test_fail_open_on_invalid_json_stdin(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(BIN_DIR / "agy_hook.py"), "--event", "PreToolUse"],
            input="{bad-json",
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout.strip()), {"decision": "allow"})

    def test_main_preserves_utf8_chinese_roles_in_titles(self) -> None:
        for role in ("运行卡片进度单测", "复核卡片去重改动"):
            payload = {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "id": role,
                    "name": "invoke_subagent",
                    "args": {"TypeName": "research", "Role": role, "Prompt": "检查变更。"},
                },
            }
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            with (
                self.subTest(role=role),
                io.TextIOWrapper(io.BytesIO(raw), encoding="cp936") as stdin,
                mock.patch.object(sys, "stdin", stdin),
                mock.patch.object(sys, "argv", ["agy_hook.py"]),
                mock.patch.object(sys, "stdout", io.StringIO()),
                mock.patch.object(agy_hook, "SUBAGENT_STATE_FILE", hub.ACTIVE_RUNS_PATH.with_name("subagents.json")),
                mock.patch.object(hub, "RUNS_DIR", hub.ACTIVE_RUNS_PATH.parent),
                mock.patch.object(hub, "_append_live_log"),
            ):
                self.assertEqual(agy_hook.main(), 0)
            titles = {run["run_id"]: run["title"] for run in hub._read_active_runs_raw()["runs"]}
            self.assertEqual(titles[f"subagent:{role}"], role)

    def test_session_start_and_pre_invocation_default_quota_when_missing_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            missing_override = Path(tmp_dir) / "local.override.json"
            with (
                mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()),
                mock.patch.object(agy_hook, "LOCAL_OVERRIDE_FILE", missing_override),
            ):
                ss_res = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
                pi_res = agy_hook.handle_pre_invocation({"invocationNum": 12, "initialNumSteps": 2})

        for res in (ss_res, pi_res):
            msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("子 Agent 模型建议", msg)
            self.assertIn("可用 flash_lite", msg)
            self.assertIn("常规开发可用 flash", msg)
            self.assertIn("inherit 或 pro", msg)
            self.assertIn("antigravity=green", msg)
            self.assertIn("cursor=green", msg)
            self.assertIn("codex=green", msg)
            self.assertIn("claude=green", msg)
            self.assertNotIn("冷却中", msg)

    def test_session_start_and_pre_invocation_reflect_yellow_and_cooldown(self) -> None:
        now = 1_700_000_000.0
        override_data = {
            "quota_levels": {
                "antigravity": "green",
                "cursor": "yellow",
                "codex": "yellow",
                "claude": "red",
            },
            "cooldowns": {
                "codex": now + 600,
                "claude": now - 10,
            },
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            override_file = Path(tmp_dir) / "local.override.json"
            override_file.write_text(json.dumps(override_data), encoding="utf-8")
            with (
                mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()),
                mock.patch.object(agy_hook, "LOCAL_OVERRIDE_FILE", override_file),
                mock.patch.object(agy_hook.time, "time", return_value=now),
            ):
                ss_res = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
                pi_res = agy_hook.handle_pre_invocation({"invocationNum": 1, "initialNumSteps": 20})

        for res in (ss_res, pi_res):
            msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("cursor=yellow", msg)
            self.assertIn("codex=yellow(冷却中,剩10m)", msg)
            self.assertIn("claude=red", msg)
            self.assertNotIn("claude=red(冷却中", msg)

    def test_invalid_override_json_does_not_break_hooks_or_gating(self) -> None:
        target = str(hub.REPO_ROOT / "apps" / "web" / "app" / "login" / "page.tsx")
        with tempfile.TemporaryDirectory() as tmp_dir:
            bad_override = Path(tmp_dir) / "local.override.json"
            bad_override.write_text("{corrupt-json", encoding="utf-8")
            with (
                mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()),
                mock.patch.object(agy_hook, "LOCAL_OVERRIDE_FILE", bad_override),
            ):
                ss_res = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
                pi_res = agy_hook.handle_pre_invocation({"invocationNum": 12, "initialNumSteps": 2})
                gate_res = agy_hook.handle_pre_tool_use(
                    {"toolCall": {"name": "edit_file", "args": {"Path": target}}}
                )

        self.assertIn("antigravity=green", ss_res["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertIn("codex=green", pi_res["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(gate_res.get("decision"), "deny")

    def test_session_start_and_pre_invocation_iso_cooldown_and_reject_bool(self) -> None:
        now = 1_700_000_000.0
        future_iso = dt.datetime.fromtimestamp(now + 600, tz=dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        past_iso = dt.datetime.fromtimestamp(now - 60, tz=dt.timezone.utc).isoformat()
        override_data = {
            "quota_levels": {
                "antigravity": "green",
                "cursor": "yellow",
                "codex": "yellow",
                "claude": "red",
            },
            "cooldowns": {
                "codex": future_iso,
                "claude": True,
                "cursor": past_iso,
                "antigravity": "inf",
            },
        }
        with tempfile.TemporaryDirectory() as tmp_dir:
            override_file = Path(tmp_dir) / "local.override.json"
            override_file.write_text(json.dumps(override_data), encoding="utf-8")
            with (
                mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()),
                mock.patch.object(agy_hook, "LOCAL_OVERRIDE_FILE", override_file),
                mock.patch.object(agy_hook.time, "time", return_value=now),
            ):
                ss_res = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
                pi_res = agy_hook.handle_pre_invocation({"invocationNum": 12, "initialNumSteps": 2})

            for res in (ss_res, pi_res):
                msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("codex=yellow(冷却中,剩10m)", msg)
                self.assertIn("claude=red", msg)
                self.assertNotIn("claude=red(冷却中", msg)
                self.assertNotIn("cursor=yellow(冷却中", msg)
                self.assertNotIn("antigravity=green(冷却中", msg)

            with (
                mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()),
                mock.patch.object(agy_hook, "LOCAL_OVERRIDE_FILE", override_file),
                mock.patch.object(agy_hook.time, "time", return_value=0.5),
            ):
                ss_early = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
                pi_early = agy_hook.handle_pre_invocation({"invocationNum": 1, "initialNumSteps": 20})
            for res in (ss_early, pi_early):
                msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertNotIn("claude=red(冷却中", msg)

    def test_parse_cooldown_prefers_hub_and_rejects_invalid_values(self) -> None:
        self.assertEqual(agy_hook._parse_cooldown_until(True), 0.0)
        self.assertEqual(agy_hook._parse_cooldown_until(False), 0.0)
        self.assertEqual(agy_hook._parse_cooldown_until(float("inf")), 0.0)
        self.assertEqual(agy_hook._parse_cooldown_until(float("nan")), 0.0)
        self.assertEqual(agy_hook._parse_cooldown_until("nan"), 0.0)

        with mock.patch.object(
            hub, "parse_cooldown_until", create=True, return_value=1_700_000_900.0
        ) as mocked_parser:
            val = agy_hook._parse_cooldown_until("2099-01-01T00:00:00Z")
        self.assertEqual(val, 1_700_000_900.0)
        mocked_parser.assert_called_once_with("2099-01-01T00:00:00Z")

    def test_subagent_full_lifecycle(self) -> None:
        backend_target = str(hub.REPO_ROOT / "apps" / "agent" / "src" / "wms_agent" / "api" / "app.py")
        with tempfile.TemporaryDirectory() as tmp_dir:
            state_file = Path(tmp_dir) / ".subagent_state.json"
            with (
                mock.patch.object(agy_hook, "SUBAGENT_STATE_FILE", state_file),
                mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()),
                mock.patch.object(hub, "record_subagent_start", create=True) as mock_start,
                mock.patch.object(hub, "record_subagent_file", create=True) as mock_file,
                mock.patch.object(hub, "record_subagent_stop", create=True) as mock_stop,
            ):
                agy_hook.LOCAL_OVERRIDE_FILE.write_text('{"external_first": false}', encoding="utf-8")
                # 1. Parent PreToolUse(invoke_subagent)
                spawn_res = agy_hook.dispatch_event(
                    "PreToolUse",
                    {
                        "conversationId": "root-1",
                        "rootConversationId": "root-1",
                        "toolCall": {
                            "id": "tc-101",
                            "name": "invoke_subagent",
                            "args": {
                                "Role": "Backend Coder",
                                "Model": "flash",
                                "Prompt": "请修复进度卡片重复显示。\n负责文件：apps/agent/src/wms_agent/api/app.py、.agent-hub/bin/hub.py 与 apps/agent/src/wms_agent/api/app.py。",
                            },
                        },
                    },
                )
                self.assertEqual(spawn_res, {"decision": "allow"})
                mock_start.assert_called_once_with(
                    run_id="subagent:tc-101",
                    role="修复进度卡片重复显示",
                    model="flash",
                    owned_files=[
                        "apps/agent/src/wms_agent/api/app.py",
                        ".agent-hub/bin/hub.py",
                    ],
                    prompt_preview="修复进度卡片重复显示",
                )
                state_after_spawn = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(len(state_after_spawn["pending"]), 1)
                self.assertEqual(state_after_spawn["pending"][0]["run_id"], "subagent:tc-101")

                # 2. Subagent SessionStart binds pending record to conversationId
                ss_res = agy_hook.dispatch_event(
                    "SessionStart",
                    {
                        "hookEventName": "SessionStart",
                        "conversationId": "sub-conv-1",
                        "rootConversationId": "root-1",
                        "modelName": "flash",
                    },
                )
                self.assertIn("injectSteps", ss_res)
                self.assertEqual(mock_start.call_count, 1)
                state_after_ss = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(state_after_ss["pending"], [])
                self.assertEqual(state_after_ss["bindings"], {"sub-conv-1": "subagent:tc-101"})

                # 3. Subagent PreToolUse writes allowed file -> records touched file
                write_res = agy_hook.dispatch_event(
                    "PreToolUse",
                    {
                        "conversationId": "sub-conv-1",
                        "rootConversationId": "root-1",
                        "toolCall": {"name": "edit_file", "args": {"Path": backend_target}},
                    },
                )
                self.assertEqual(write_res, {"decision": "allow"})
                mock_file.assert_called_once_with(
                    "subagent:tc-101",
                    "apps/agent/src/wms_agent/api/app.py",
                )

                # 4. Subagent Stop finalizes run and removes binding
                stop_res = agy_hook.dispatch_event(
                    "Stop",
                    {
                        "hookEventName": "Stop",
                        "conversationId": "sub-conv-1",
                        "rootConversationId": "root-1",
                        "terminationReason": "STOP",
                    },
                )
                self.assertEqual(stop_res, {})
                mock_stop.assert_called_once_with(run_id="subagent:tc-101", status="done")
                state_after_stop = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(state_after_stop["bindings"], {})

    def test_subagent_session_start_fallback_and_stop_failed(self) -> None:
        now = 1_700_000_500.0
        with tempfile.TemporaryDirectory() as tmp_dir:
            state_file = Path(tmp_dir) / ".subagent_state.json"
            state_file.write_text(
                json.dumps(
                    {
                        "pending": [
                            {
                                "run_id": "subagent:expired",
                                "role": "Old",
                                "model": "flash",
                                "started_ts": now - 200.0,
                            }
                        ],
                        "bindings": {},
                    }
                ),
                encoding="utf-8",
            )
            with (
                mock.patch.object(agy_hook, "SUBAGENT_STATE_FILE", state_file),
                mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()),
                mock.patch.object(agy_hook.time, "time", return_value=now),
                mock.patch.object(hub, "record_subagent_start", create=True) as mock_start,
                mock.patch.object(hub, "record_subagent_stop", create=True) as mock_stop,
            ):
                agy_hook.dispatch_event(
                    "SessionStart",
                    {
                        "conversationId": "sub-fallback-1",
                        "rootConversationId": "root-1",
                        "modelName": "flash_lite",
                    },
                )
                mock_start.assert_called_once_with(
                    run_id="subagent:sub-fallback-1",
                    role="协同任务",
                    model="flash_lite",
                    owned_files=[],
                )

                # Root Stop must be ignored
                agy_hook.dispatch_event(
                    "Stop",
                    {
                        "conversationId": "root-1",
                        "rootConversationId": "root-1",
                        "terminationReason": "ERROR",
                    },
                )
                self.assertEqual(mock_stop.call_count, 0)

                # Subagent Stop with ERROR marks failed
                agy_hook.dispatch_event(
                    "Stop",
                    {
                        "conversationId": "sub-fallback-1",
                        "rootConversationId": "root-1",
                        "terminationReason": "ERROR",
                        "error": "boom",
                    },
                )
                mock_stop.assert_called_once_with(
                    run_id="subagent:sub-fallback-1",
                    status="failed",
                    error="boom",
                )

    def test_subagent_prompt_path_dedup_limit_and_corrupt_state_safe(self) -> None:
        prompt = " ".join(f"apps/agent/file_{i}.py" for i in range(12)) + " apps/agent/file_0.py"
        paths = agy_hook._extract_owned_files_from_prompt(prompt, limit=8)
        self.assertEqual(len(paths), 8)
        self.assertEqual(paths[0], "apps/agent/file_0.py")
        self.assertEqual(paths[-1], "apps/agent/file_7.py")

        target = str(hub.REPO_ROOT / "apps" / "agent" / "src" / "wms_agent" / "api" / "app.py")
        with tempfile.TemporaryDirectory() as tmp_dir:
            corrupt_state = Path(tmp_dir) / ".subagent_state.json"
            corrupt_state.write_text("{corrupt-json", encoding="utf-8")
            with (
                mock.patch.object(agy_hook, "SUBAGENT_STATE_FILE", corrupt_state),
                mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()),
            ):
                res = agy_hook.handle_pre_tool_use(
                    {
                        "conversationId": "sub-x",
                        "rootConversationId": "root-1",
                        "toolCall": {"name": "edit_file", "args": {"Path": target}},
                    }
                )
            self.assertEqual(res, {"decision": "allow"})

    def test_format_quota_summary_auto_degrade_label(self) -> None:
        override_data = {
            "quota_levels": {
                "antigravity": "green",
                "codex": "yellow",
            }
        }

        def fake_get_quota_level(tool: str, _override: dict | None = None) -> str:
            if tool == "antigravity":
                return "yellow"
            if tool == "codex":
                return "yellow"
            return "green"

        with tempfile.TemporaryDirectory() as tmp_dir:
            override_file = Path(tmp_dir) / "local.override.json"
            override_file.write_text(json.dumps(override_data), encoding="utf-8")
            with (
                mock.patch.object(agy_hook, "LOCAL_OVERRIDE_FILE", override_file),
                mock.patch.object(hub, "get_quota_level", side_effect=fake_get_quota_level),
            ):
                summary = agy_hook._format_quota_summary(now=1_700_000_000.0)

        self.assertIn("antigravity=yellow(自动降档)", summary)
        self.assertIn("codex=yellow", summary)
        self.assertNotIn("codex=yellow(自动降档)", summary)

    def test_pre_invocation_context_80k_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            brain_root = Path(tmp_dir)
            state_file = brain_root / "runs" / ".hook_ctx_warn_state.json"

            # 1. Transcript with 95K (<150K): no warning
            logs_95k = brain_root / "conv-95k" / ".system_generated" / "logs"
            logs_95k.mkdir(parents=True, exist_ok=True)
            (logs_95k / "transcript_full.jsonl").write_text(
                json.dumps({"input_tokens": 80_000, "cache_read_tokens": 15_000}) + "\n",
                encoding="utf-8",
            )

            # 2. Transcript with 130K (<150K): no warning
            logs_130k = brain_root / "conv-130k" / ".system_generated" / "logs"
            logs_130k.mkdir(parents=True, exist_ok=True)
            (logs_130k / "transcript_full.jsonl").write_text(
                json.dumps({"input_tokens": 100_000, "cache_read_tokens": 30_000}) + "\n",
                encoding="utf-8",
            )

            # 3. Transcript with 165K (>=150K): triggers tier 150K
            logs_165k = brain_root / "conv-165k" / ".system_generated" / "logs"
            logs_165k.mkdir(parents=True, exist_ok=True)
            transcript_165k = logs_165k / "transcript_full.jsonl"
            transcript_165k.write_text(
                json.dumps({"input_tokens": 120_000, "cache_read_tokens": 45_000}) + "\n",
                encoding="utf-8",
            )

            with (
                mock.patch.dict(os.environ, {"AGY_BRAIN_DIR": str(brain_root)}),
                mock.patch.object(agy_hook, "CTX_WARN_STATE_FILE", state_file),
                mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()),
            ):
                # 1) 95K (<150K) not triggering
                res_95k = agy_hook.handle_pre_invocation(
                    {
                        "conversationId": "conv-95k",
                        "rootConversationId": "conv-95k",
                    }
                )
                self.assertEqual(res_95k, {})

                # 2) 130K (<150K) does not trigger
                res_130k = agy_hook.handle_pre_invocation(
                    {
                        "conversationId": "conv-130k",
                        "rootConversationId": "conv-130k",
                    }
                )
                self.assertEqual(res_130k, {})

                # 3) 165K triggers 150K tier warning once
                res_165k_1 = agy_hook.handle_pre_invocation(
                    {
                        "conversationId": "conv-165k",
                        "rootConversationId": "conv-165k",
                    }
                )
                warning_step = None
                for step in res_165k_1.get("injectSteps", []):
                    msg = step.get("systemMessage", {}).get("systemMessage", "")
                    if "[.agent-hub 上下文膨胀预警]" in msg:
                        warning_step = msg
                        break
                self.assertIsNotNone(warning_step)
                self.assertIn("165K", warning_step)
                self.assertIn("120K", warning_step)
                self.assertIn("150K 档位", warning_step)

                # Same tier (165K) silence
                res_165k_2 = agy_hook.handle_pre_invocation(
                    {
                        "conversationId": "conv-165k",
                        "rootConversationId": "conv-165k",
                    }
                )
                self.assertEqual(res_165k_2, {})

                # 4) Cross over 220K (mock 235K) triggers 220K tier warning once, then silence
                with mock.patch.object(
                    agy_hook, "_get_conversation_context_usage", return_value=(235_000, 190_000)
                ):
                    res_235k_1 = agy_hook.handle_pre_invocation(
                        {
                            "conversationId": "conv-165k",
                            "rootConversationId": "conv-165k",
                        }
                    )
                    msg2 = res_235k_1["injectSteps"][0]["systemMessage"]["systemMessage"]
                    self.assertIn("235K", msg2)
                    self.assertIn("190K", msg2)
                    self.assertIn("220K 档位", msg2)

                    res_235k_2 = agy_hook.handle_pre_invocation(
                        {
                            "conversationId": "conv-165k",
                            "rootConversationId": "conv-165k",
                        }
                    )
                    self.assertNotIn("injectSteps", res_235k_2)

                # 5) Compacted back to 30K (<150K) resets state, then rewriting 165K triggers again
                transcript_165k.write_text(
                    json.dumps({"input_tokens": 20_000, "cache_read_tokens": 10_000}) + "\n",
                    encoding="utf-8",
                )
                res_30k = agy_hook.handle_pre_invocation(
                    {
                        "conversationId": "conv-165k",
                        "rootConversationId": "conv-165k",
                    }
                )
                self.assertNotIn("injectSteps", res_30k)
                self.assertNotIn("conv-165k", json.loads(state_file.read_text(encoding="utf-8")))

                transcript_165k.write_text(
                    json.dumps({"input_tokens": 120_000, "cache_read_tokens": 45_000}) + "\n",
                    encoding="utf-8",
                )
                res_again = agy_hook.handle_pre_invocation(
                    {
                        "conversationId": "conv-165k",
                        "rootConversationId": "conv-165k",
                    }
                )
                again_msg = res_again["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("[.agent-hub 上下文膨胀预警]", again_msg)
                self.assertIn("165K", again_msg)
                self.assertIn("120K", again_msg)
                self.assertIn("150K 档位", again_msg)

                # 6) Subagent does not trigger
                sub_logs = brain_root / "conv-sub" / ".system_generated" / "logs"
                sub_logs.mkdir(parents=True, exist_ok=True)
                (sub_logs / "transcript_full.jsonl").write_text(
                    json.dumps({"input_tokens": 200_000, "cache_read_tokens": 50_000}) + "\n",
                    encoding="utf-8",
                )
                res_sub = agy_hook.handle_pre_invocation(
                    {
                        "conversationId": "conv-sub",
                        "rootConversationId": "root-parent",
                    }
                )
                self.assertNotIn("injectSteps", res_sub)

    def test_subagent_gate_uses_quota_and_disabled_state(self) -> None:
        with mock.patch.object(agy_hook, "_record_invoke_subagent") as record:
            for level, disabled in (("green", False), ("yellow", False), ("red", False), ("green", True)):
                agy_hook.LOCAL_OVERRIDE_FILE.write_text(json.dumps({
                    "external_first": True,
                    "quota_levels": {"antigravity": level},
                    "disabled_agents": ["antigravity"] if disabled else [],
                }), encoding="utf-8")
                for type_name in ("coder", "research", "browser"):
                    with self.subTest(level=level, disabled=disabled, type_name=type_name):
                        payload = {"toolCall": {"name": "invoke_subagent", "args": {
                            "TypeName": type_name, "Role": "Backend Coder", "Model": "pro",
                        }}}
                        result = agy_hook.handle_pre_tool_use(payload)
                        expected = "deny" if type_name == "coder" and (level == "red" or disabled) else "allow"
                        self.assertEqual(result["decision"], expected)
                        if expected == "deny":
                            self.assertIn("antigravity", result["reason"])
            self.assertEqual(record.call_count, 10)

    def test_external_first_status_in_injected_messages(self) -> None:
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            for enabled in (True, False):
                agy_hook.LOCAL_OVERRIDE_FILE.write_text(
                    json.dumps({"external_first": enabled}), encoding="utf-8"
                )
                expected = f"省主控模式: external_first={'ON' if enabled else 'OFF'}"
                session = agy_hook.handle_session_start({})
                heartbeat = agy_hook.handle_pre_invocation({"invocationNum": 12})
                for result in (session, heartbeat):
                    message = result["injectSteps"][0]["systemMessage"]["systemMessage"]
                    self.assertIn(expected, message)
                    if enabled:
                        self.assertIn("外部 CLI 高权重优先，总控子 Agent 按小权重协同分担", message)

    def test_session_start_and_pre_invocation_inject_concurrency_pool_rule(self) -> None:
        plan = _mock_plan()
        plan["concurrency_pool"] = {"antigravity": 2, "cursor": 2, "codex": 1}
        for enabled in (True, False):
            agy_hook.LOCAL_OVERRIDE_FILE.write_text(
                json.dumps({"external_first": enabled}), encoding="utf-8"
            )
            with mock.patch.object(agy_hook, "get_cached_plan", return_value=plan):
                session = agy_hook.handle_session_start({})
                heartbeat = agy_hook.handle_pre_invocation({"invocationNum": 12})
            for result in (session, heartbeat):
                with self.subTest(external_first=enabled, result=result):
                    message = result["injectSteps"][0]["systemMessage"]["systemMessage"]
                    self.assertIn("本机可用并发池共 5 槽位（cursor×2, codex×1, antigravity×2）", message)
                    self.assertIn("3-5 路同回合并发发车", message)
                    self.assertIn("并发 dispatch 必传 --owned-files", message)
                    priority = "省主控模式优先填满外部 CLI 前 3 槽，第 4-5 路自动分给反重力子 Agent"
                    self.assertEqual(priority in message, enabled)

    def test_session_start_and_pre_invocation_accept_legacy_plan(self) -> None:
        plan = _mock_plan()
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=plan):
            session = agy_hook.handle_session_start({})
            heartbeat = agy_hook.handle_pre_invocation({"invocationNum": 12})
        for result in (session, heartbeat):
            message = result["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertNotIn("本机可用并发池", message)

    def test_session_start_and_pre_invocation_inject_backfill_and_review_rules(self) -> None:
        legacy_plan = _mock_plan()
        plan_with_pool = {**legacy_plan, "concurrency_pool": {"antigravity": 2, "cursor": 2, "codex": 1}}
        for plan in (legacy_plan, plan_with_pool):
            with mock.patch.object(agy_hook, "get_cached_plan", return_value=plan):
                results = {
                    "SessionStart": agy_hook.handle_session_start({}),
                    "PreInvocation": agy_hook.handle_pre_invocation({"invocationNum": 12}),
                }
            for event, result in results.items():
                with self.subTest(event=event, has_pool="concurrency_pool" in plan):
                    message = result["injectSteps"][0]["systemMessage"]["systemMessage"]
                    self.assertIn("空闲槽位补位：发车前维护待办补位池", message)
                    self.assertIn("前置已完且与在跑路 --owned-files 无冲突", message)
                    self.assertIn("立即补派给空闲槽位，严禁半路抢占在跑路文件", message)
                    self.assertIn("先收工的路立即触发局部复核或校验，与慢路并行", message)
                    self.assertIn(
                        "`python .agent-hub/bin/run_tests.py`，传具体测试文件名可局部跑，默认并发跑全量",
                        message,
                    )
                    self.assertIn("收口轻量二次审核：全部开发收齐并跑完基础测试后", message)
                    self.assertIn("按复杂度派只读子 Agent 复核 git diff", message)
                    self.assertIn("仅发现 P0/P1 阻断项才定向派修", message)

    def test_format_concurrency_pool_rule_for_small_or_empty_pool(self) -> None:
        self.assertEqual(agy_hook._format_concurrency_pool_rule({"concurrency_pool": {}}, True), "")
        plan = {"concurrency_pool": {"antigravity": 1, "codex": 1}}
        self.assertEqual(
            agy_hook._format_concurrency_pool_rule(plan, True),
            "本机可用并发池共 2 槽位（codex×1, antigravity×1）：多模块任务按文件边界并发派发并显式传 --owned-files。",
        )

    def test_summarize_conversation_tokens_and_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            brain_root = Path(tmp_dir)
            # 1) Missing conversation -> (None, None)
            self.assertEqual(
                agy_hook._summarize_conversation_tokens("missing-conv", brain_dir=brain_root),
                (None, None),
            )

            # 2) transcript_full.jsonl accumulates multiple records + skips bad lines
            logs_full = brain_root / "conv-full" / ".system_generated" / "logs"
            logs_full.mkdir(parents=True, exist_ok=True)
            (logs_full / "transcript_full.jsonl").write_text(
                "\n".join(
                    [
                        "{bad-json-line",
                        json.dumps({
                            "model": "gemini-2.5-flash",
                            "input_tokens": 1000,
                            "output_tokens": 200,
                            "cache_read_tokens": 500,
                        }),
                        json.dumps({
                            "message": {
                                "model": "gemini-2.5-pro",
                                "usage": {
                                    "input_tokens": 400,
                                    "output_tokens": 150,
                                    "cache_read_tokens": 100,
                                },
                            }
                        }),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            total, bd = agy_hook._summarize_conversation_tokens("conv-full", brain_dir=brain_root)
            self.assertEqual(total, 1750)
            self.assertEqual(
                bd,
                {
                    "input": 1400,
                    "output": 350,
                    "cache_read": 600,
                    "total": 1750,
                    "model": "gemini-2.5-pro",
                    "estimated": False,
                    "source": "transcript",
                },
            )

            # 3) Fallback to transcript.jsonl when transcript_full.jsonl absent
            logs_fb = brain_root / "conv-fb" / ".system_generated" / "logs"
            logs_fb.mkdir(parents=True, exist_ok=True)
            (logs_fb / "transcript.jsonl").write_text(
                json.dumps({"model": "flash_lite", "input_tokens": 50, "output_tokens": 25}) + "\n",
                encoding="utf-8",
            )
            total_fb, bd_fb = agy_hook._summarize_conversation_tokens("conv-fb", brain_dir=brain_root)
            self.assertEqual(total_fb, 75)
            self.assertEqual(bd_fb["model"], "flash_lite")

    def test_handle_stop_passes_transcript_tokens_to_record_subagent_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            state_file = tmp_path / ".subagent_state.json"
            state_file.write_text(
                json.dumps({"pending": [], "bindings": {"sub-tok-1": "subagent:tok-1"}}),
                encoding="utf-8",
            )
            brain_root = tmp_path / "brain"
            logs_dir = brain_root / "sub-tok-1" / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            (logs_dir / "transcript_full.jsonl").write_text(
                json.dumps({
                    "model": "gemini-2.5-flash",
                    "input_tokens": 1200,
                    "output_tokens": 300,
                    "cache_read_tokens": 800,
                })
                + "\n",
                encoding="utf-8",
            )
            with (
                mock.patch.dict(os.environ, {"AGY_BRAIN_DIR": str(brain_root)}),
                mock.patch.object(agy_hook, "SUBAGENT_STATE_FILE", state_file),
                mock.patch.object(hub, "record_subagent_stop", create=True) as mock_stop,
            ):
                res = agy_hook.dispatch_event(
                    "Stop",
                    {
                        "hookEventName": "Stop",
                        "conversationId": "sub-tok-1",
                        "rootConversationId": "root-1",
                        "terminationReason": "STOP",
                    },
                )
            self.assertEqual(res, {})
            mock_stop.assert_called_once_with(
                run_id="subagent:tok-1",
                status="done",
                tokens_used=1500,
                token_breakdown={
                    "input": 1200,
                    "output": 300,
                    "cache_read": 800,
                    "total": 1500,
                    "model": "gemini-2.5-flash",
                    "estimated": False,
                    "source": "transcript",
                },
            )

    @staticmethod
    def _run_cmd_payload(command: str, subagent: bool = False, tool: str = "run_command") -> dict:
        return {
            "conversationId": "sub-9" if subagent else "root-1",
            "rootConversationId": "root-1",
            "toolCall": {"name": tool, "args": {"CommandLine": command}},
        }

    def test_run_command_denies_db_write_for_commander(self) -> None:
        for cmd in (
            "mysql -e \"UPDATE users SET name='x' WHERE id=1\"",
            "psql -c \"INSERT INTO t VALUES (1)\"",
            "sqlite3 a.db \"DELETE FROM orders\"",
        ):
            with self.subTest(cmd=cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd))
                self.assertEqual(res["decision"], "deny")
                self.assertIn("数据库写操作", res["reason"])

    def test_run_command_denies_test_build_install_for_commander(self) -> None:
        for cmd in (
            "python -m unittest discover -s .agent-hub/bin",
            "pytest apps/agent",
            "pnpm build",
        ):
            with self.subTest(cmd=cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd))
                self.assertEqual(res["decision"], "deny")
                self.assertIn("测试/构建/安装命令", res["reason"])

    def test_run_command_denies_shell_file_write_for_commander(self) -> None:
        for cmd in (
            "Set-Content -Path a.txt -Value hi",
            "python -c \"from pathlib import Path; Path('a').write_text('x')\"",
        ):
            with self.subTest(cmd=cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd))
                self.assertEqual(res["decision"], "deny")
                self.assertIn("Shell 写文件绕过", res["reason"])

    def test_run_command_allows_hub_and_manager_and_readonly_git(self) -> None:
        for cmd in (
            'python .agent-hub/bin/hub.py dispatch --role tooling --prompt "run unittest and UPDATE"',
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            'python .agent-hub/bin/hub.py dispatch --role tooling --prompt "pytest; UPDATE t SET a=1"',
            "python .agent-hub/bin/hub.py summary --last 3",
            "node dev-control/manager.cjs restart hub",
            "git status --short",
            "Remove-Item Env:FOO",
            "Get-Content a.txt | Select-String foo",
        ):
            with self.subTest(cmd=cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd))
                self.assertEqual(res, {"decision": "allow"})

    def test_run_command_denies_destructive_chain_after_whitelist(self) -> None:
        res = agy_hook.handle_pre_tool_use(
            self._run_cmd_payload("python .agent-hub/bin/hub.py status; pytest apps/agent")
        )
        self.assertEqual(res["decision"], "deny")

    def test_dispatch_allows_powershell_here_string_prompt(self) -> None:
        for quote, newline in (("'", "\n"), ('"', "\r\n")):
            with self.subTest(quote=quote):
                prompt = newline.join((
                    f"@{quote}",
                    "Run pytest; UPDATE orders SET status = 'done'",
                    'Use "Set-Content" in the Worker instructions',
                    f"{quote}@",
                ))
                dispatch = '& "python.exe" ".agent-hub/bin/hub.py" dispatch --prompt'
                for cmd in (f"$p = {prompt}; {dispatch} $p", f"{dispatch} {prompt}"):
                    self.assertEqual(
                        agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd)),
                        {"decision": "allow"},
                    )
                    result = agy_hook.handle_pre_tool_use(
                        self._run_cmd_payload(f"{cmd}; pytest apps/agent")
                    )
                    self.assertEqual(result["decision"], "deny")

    def test_run_command_allows_subagent(self) -> None:
        for cmd in (
            "python -m unittest discover -s .agent-hub/bin",
            "mysql -e \"UPDATE users SET name='x'\"",
        ):
            with self.subTest(cmd=cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd, subagent=True))
                self.assertEqual(res, {"decision": "allow"})

    def test_reporting_tables_rule_injected(self) -> None:
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            ss = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
            pi = agy_hook.handle_pre_invocation({"invocationNum": 12, "initialNumSteps": 2})
        for res in (ss, pi):
            msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("派单明细表", msg)
            self.assertIn("收官结算表", msg)


if __name__ == "__main__":
    unittest.main()
