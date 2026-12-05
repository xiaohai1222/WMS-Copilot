#!/usr/bin/env python3
"""Unit tests for Antigravity .agent-hub lifecycle hooks."""

from __future__ import annotations

import json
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
    def test_session_start_injects_routing(self) -> None:
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            res = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
        steps = res.get("injectSteps") or []
        self.assertEqual(len(steps), 1)
        msg = steps[0]["systemMessage"]["systemMessage"]
        self.assertIn("TEST-PC", msg)
        self.assertIn("cursor", msg)
        self.assertIn("codex", msg)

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
            self.assertIn("子 Agent 复杂度→模型分档铁律", msg)
            self.assertIn("low→Model=flash_lite/flash", msg)
            self.assertIn("medium→flash", msg)
            self.assertIn("high→inherit/pro", msg)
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


if __name__ == "__main__":
    unittest.main()
