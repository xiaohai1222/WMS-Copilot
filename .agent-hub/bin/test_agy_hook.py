#!/usr/bin/env python3
"""Unit tests for Antigravity .agent-hub lifecycle hooks（核心护栏用例）。"""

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
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        active_runs = mock.patch.object(hub, "ACTIVE_RUNS_PATH", Path(tmp.name) / "active_runs.json")
        active_runs.start()
        self.addCleanup(active_runs.stop)
        for attr in ("AUDIT_LOG_FILE", "LOCAL_OVERRIDE_FILE", "CTX_WARN_STATE_FILE"):
            patcher = mock.patch.object(agy_hook, attr, Path(tmp.name) / attr)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _run_cmd_payload(command: str, subagent: bool = False, tool: str = "run_command") -> dict:
        return {
            "conversationId": "sub-9" if subagent else "root-1",
            "rootConversationId": "root-1",
            "toolCall": {"name": tool, "args": {"CommandLine": command}},
        }

    def test_session_start_injects_routing(self) -> None:
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            res = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
        steps = res.get("injectSteps") or []
        self.assertEqual(len(steps), 1)
        msg = steps[0]["systemMessage"]["systemMessage"]
        for expected in ("TEST-PC", "cursor", "codex", "AGENTS.md", "GEMINI.md", "agent_playbook.md", "水位"):
            self.assertIn(expected, msg)
        for forbidden in ("派单明细表", "收官结算表", "6–14 字", "待办补位池"):
            self.assertNotIn(forbidden, msg)
        self.assertLessEqual(len(msg), 260)

    def test_session_start_handles_offline_cli_and_empty_pool(self) -> None:
        plan = {"machine_label": "OFFLINE-PC", "online_cli_workers": [], "assignments": {}, "concurrency_pool": {}}
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=plan):
            res = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("OFFLINE-PC", msg)
        self.assertIn("在线工具: 无", msg)
        self.assertNotIn("并发池:", msg)
        self.assertLessEqual(len(msg), 260)

    def test_session_start_full_pool_stays_compact(self) -> None:
        plan = {
            "machine_label": "WIN-FULL-PC",
            "online_cli_workers": ["codex", "cursor"],
            "assignments": {
                "backend": {"assigned_to": "cursor", "execution_mode": "dispatch_cli"},
                "frontend": {"assigned_to": "cursor", "execution_mode": "dispatch_cli"},
                "reviewer": {"assigned_to": "cursor", "execution_mode": "dispatch_cli"},
                "tooling": {"assigned_to": "cursor", "execution_mode": "dispatch_cli"},
            },
            "concurrency_pool": {"antigravity": 2, "codex": 1, "cursor": 2},
        }
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=plan):
            res = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertLessEqual(len(msg.splitlines()), 5)
        self.assertLessEqual(len(msg), 400)

    def test_pre_tool_use_warns_on_destructive_git(self) -> None:
        result = agy_hook.handle_pre_tool_use(self._run_cmd_payload("git reset --hard origin/main"))
        self.assertEqual(result.get("decision"), "allow")
        reason = result.get("reason", "")
        self.assertIn("未提交文件清单", reason)
        self.assertIn("git stash -u", reason)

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

    def test_pre_tool_use_denies_edit_with_live_external_lease(self) -> None:
        path = "scripts/leased.py"
        hub.acquire_file_lock("live-lease", "tooling", "codex", [path])
        result = agy_hook.handle_pre_tool_use(
            {"toolCall": {"name": "edit_file", "args": {"Path": str(hub.REPO_ROOT / path)}}}
        )
        self.assertEqual(result.get("decision"), "deny")
        self.assertIn("文件租约", result.get("reason", ""))
        self.assertIn("live-lease", result.get("reason", ""))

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

    def test_run_command_denies_database_write_after_whitelisted_command(self) -> None:
        res = agy_hook.handle_pre_tool_use(
            self._run_cmd_payload('python .agent-hub/bin/hub.py status; sqlite3 a.db "DELETE FROM orders"')
        )
        self.assertEqual(res["decision"], "deny")

    def test_pre_invocation_context_warn_tiers_and_reset(self) -> None:
        conv_id = "ctx-warn-conv"
        usage_seq = [
            (155_000, 3_000),  # 触发 150K 档
            (160_000, 2_000),  # 同档不重复
            (225_000, 4_000),  # 触发 220K 档
            (305_000, 5_000),  # 触发 300K 档
            (50_000, 1_000),   # 压缩回落，清除状态
            (152_000, 2_000),  # 再次跨过 150K 档
        ]
        with mock.patch.object(agy_hook, "_get_conversation_context_usage", side_effect=usage_seq):
            r1 = agy_hook.handle_pre_invocation({"invocationNum": 3, "conversationId": conv_id})
            r2 = agy_hook.handle_pre_invocation({"invocationNum": 4, "conversationId": conv_id})
            r3 = agy_hook.handle_pre_invocation({"invocationNum": 5, "conversationId": conv_id})
            r4 = agy_hook.handle_pre_invocation({"invocationNum": 6, "conversationId": conv_id})
            r5 = agy_hook.handle_pre_invocation({"invocationNum": 7, "conversationId": conv_id})
            r6 = agy_hook.handle_pre_invocation({"invocationNum": 8, "conversationId": conv_id})

        self.assertIn("150K 档位", r1["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(r2, {})
        self.assertIn("220K 档位", r3["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertIn("300K 档位", r4["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(r5, {})
        self.assertIn("150K 档位", r6["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_compaction_count_triggers_new_session_warning(self) -> None:
        with (
            mock.patch.object(agy_hook, "_get_conversation_context_usage", return_value=(160_000, 5_000)),
            mock.patch.object(agy_hook, "_count_conversation_compactions", return_value=2),
            mock.patch.object(agy_hook, "_load_ctx_warn_state", return_value={}),
            mock.patch.object(agy_hook, "_save_ctx_warn_state"),
        ):
            res = agy_hook.handle_pre_invocation({"conversationId": "conv-1", "invocationNum": 2})
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("已压缩 2 次", msg)
        self.assertIn("开新会话", msg)

    def test_pre_tool_use_allows_edits_in_routed_directories(self) -> None:
        path = "apps/web/app/login/page.tsx"
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            result = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "root-1",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "edit_file", "args": {"Path": str(hub.REPO_ROOT / path)}},
                }
            )
        self.assertEqual(result, {"decision": "allow"})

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

    def test_subagent_lease_does_not_self_block(self) -> None:
        import time

        now = time.time()
        runs = [
            {
                "run_id": "subagent:call_123",
                "agent": "antigravity_subagent",
                "status": "running",
                "started_ts": now,
                "owned_files": ["apps/agent/src/wms_agent/api/app.py"],
            }
        ]
        payload = {
            "hookEventName": "PreToolUse",
            "conversationId": "sub-conv-1",
            "agentId": "subagent-1",
            "toolCall": {
                "name": "edit_file",
                "args": {"Path": "apps/agent/src/wms_agent/api/app.py"},
            },
        }
        with (
            mock.patch.object(agy_hook.hub, "_read_active_runs_raw", return_value={"runs": runs}),
            mock.patch.object(agy_hook.hub, "_lease_is_live", return_value=True),
            mock.patch.object(agy_hook, "_lookup_subagent_run_id", return_value="subagent:call_123"),
            mock.patch.object(agy_hook, "_call_hub_recorder"),
        ):
            res = agy_hook.handle_pre_tool_use(payload)
        self.assertEqual(res, {"decision": "allow"})

    def test_dispatch_reminders_warns_missing_or_empty_owned_files(self) -> None:
        plan = {"online_cli_workers": [], "concurrency_pool": {}}
        missing_or_empty_cmds = (
            "python .agent-hub/bin/hub.py dispatch --role backend --agent cursor",
            "python .agent-hub/bin/hub.py dispatch --role backend --agent cursor --owned-files=",
            'python .agent-hub/bin/hub.py dispatch --role backend --agent cursor --owned-files ""',
            "python .agent-hub/bin/hub.py dispatch --role backend --owned-files --agent codex",
        )
        valid_cmd = "python .agent-hub/bin/hub.py dispatch --role backend --agent cursor --owned-files apps/a.py,apps/b.py"
        with (
            mock.patch.object(agy_hook, "get_cached_plan", return_value=plan),
            mock.patch.object(agy_hook, "_read_local_override", return_value={}),
        ):
            for cmd in missing_or_empty_cmds:
                with self.subTest(cmd=cmd):
                    reminders = agy_hook._dispatch_reminders(cmd)
                    self.assertTrue(
                        any("缺少 --owned-files" in r for r in reminders),
                        f"expected missing --owned-files reminder, got: {reminders}",
                    )
            reminders = agy_hook._dispatch_reminders(valid_cmd)
            self.assertFalse(
                any("缺少 --owned-files" in r for r in reminders),
                f"unexpected missing --owned-files reminder: {reminders}",
            )

    def test_dispatch_reminders_symmetric_mix_and_capacity_check(self) -> None:
        import time

        plan = {
            "online_cli_workers": ["codex", "cursor"],
            "concurrency_pool": {"codex": 1, "cursor": 2},
        }
        cursor_cmd = "python .agent-hub/bin/hub.py dispatch --role backend --agent cursor --owned-files a.py"
        codex_cmd = "python .agent-hub/bin/hub.py dispatch --role reviewer --agent codex --owned-files a.py"
        frontend_cmd = "python .agent-hub/bin/hub.py dispatch --role frontend --agent cursor --owned-files a.py"
        now = time.time()

        fake_registry = {
            "codex": {"capabilities": ["backend", "reviewer"]},
            "cursor": {"capabilities": ["backend", "frontend", "reviewer"]},
        }

        with (
            mock.patch.object(agy_hook, "get_cached_plan", return_value=plan),
            mock.patch.object(agy_hook, "_load_registry_agents", return_value=fake_registry),
            mock.patch.object(agy_hook.hub, "get_quota_level", return_value="green"),
            mock.patch.object(agy_hook.hub, "_read_active_runs_raw", return_value={"runs": []}),
        ):
            with mock.patch.object(agy_hook, "_read_local_override", return_value={}):
                cursor_reminders = agy_hook._dispatch_reminders(cursor_cmd)
                self.assertTrue(
                    any("codex" in r.lower() and "混派" in r for r in cursor_reminders),
                    f"expected codex mix reminder, got: {cursor_reminders}",
                )

                codex_reminders = agy_hook._dispatch_reminders(codex_cmd)
                self.assertTrue(
                    any("cursor" in r.lower() and "混派" in r for r in codex_reminders),
                    f"expected cursor mix reminder, got: {codex_reminders}",
                )

                role_mismatch_reminders = agy_hook._dispatch_reminders(frontend_cmd)
                self.assertFalse(
                    any("codex" in r.lower() and "混派" in r for r in role_mismatch_reminders),
                    f"unexpected codex reminder for frontend role, got: {role_mismatch_reminders}",
                )

        no_cap_plan = {"online_cli_workers": ["codex", "cursor"], "concurrency_pool": {"cursor": 2}}
        with (
            mock.patch.object(agy_hook, "get_cached_plan", return_value=no_cap_plan),
            mock.patch.object(agy_hook, "_load_registry_agents", return_value=fake_registry),
            mock.patch.object(agy_hook.hub, "get_quota_level", return_value="green"),
            mock.patch.object(agy_hook.hub, "_read_active_runs_raw", return_value={"runs": []}),
            mock.patch.object(agy_hook, "_read_local_override", return_value={}),
        ):
            self.assertFalse(any("codex" in r.lower() and "混派" in r for r in agy_hook._dispatch_reminders(cursor_cmd)))

        with (
            mock.patch.object(agy_hook, "get_cached_plan", return_value=plan),
            mock.patch.object(agy_hook, "_load_registry_agents", return_value=fake_registry),
            mock.patch.object(agy_hook.hub, "get_quota_level", return_value="green"),
            mock.patch.object(agy_hook.hub, "_read_active_runs_raw", return_value={"runs": []}),
        ):
            with mock.patch.object(agy_hook, "_read_local_override", return_value={}):

                active_codex_runs = {
                    "runs": [
                        {
                            "run_id": "codex-live-1",
                            "agent": "codex",
                            "status": "running",
                            "started_ts": now,
                            "owned_files": ["apps/other.py"],
                        }
                    ]
                }
                with (
                    mock.patch.object(agy_hook.hub, "_read_active_runs_raw", return_value=active_codex_runs),
                    mock.patch.object(agy_hook.hub, "_lease_is_live", return_value=True),
                ):
                    full_reminders = agy_hook._dispatch_reminders(cursor_cmd)
                self.assertFalse(
                    any("混派" in r for r in full_reminders),
                    f"unexpected mix reminder when codex pool is full: {full_reminders}",
                )

            with mock.patch.object(agy_hook, "_read_local_override", return_value={"disabled_agents": ["codex"]}):
                disabled_reminders = agy_hook._dispatch_reminders(cursor_cmd)
            self.assertFalse(
                any("混派" in r for r in disabled_reminders),
                f"unexpected mix reminder when codex is disabled: {disabled_reminders}",
            )

            with mock.patch.object(
                agy_hook, "_read_local_override", return_value={"cooldowns": {"codex": now + 600}}
            ):
                cooldown_reminders = agy_hook._dispatch_reminders(cursor_cmd)
            self.assertFalse(
                any("混派" in r for r in cooldown_reminders),
                f"unexpected mix reminder when codex is cooling down: {cooldown_reminders}",
            )

    def test_dispatch_reminders_normalization_and_missing_flags(self) -> None:
        fake_registry = {
            "codex": {"capabilities": ["backend", "reviewer"]},
            "cursor": {"capabilities": ["backend", "frontend", "reviewer"]},
        }
        plan_with_assignments = {
            "online_cli_workers": ["codex", "cursor"],
            "concurrency_pool": {"codex": 1, "cursor": 2},
            "assignments": {"backend": {"assigned_to": "codex"}},
        }
        plan_no_assignments = {
            "online_cli_workers": ["codex", "cursor"],
            "concurrency_pool": {"codex": 1, "cursor": 2},
        }
        no_agent_cmd = "python .agent-hub/bin/hub.py dispatch --role backend --owned-files a.py"
        upper_agent_cmd = "python .agent-hub/bin/hub.py dispatch --role backend --agent CODEX --owned-files a.py"
        no_role_cmd = "python .agent-hub/bin/hub.py dispatch --agent cursor --owned-files a.py"

        with (
            mock.patch.object(agy_hook, "_load_registry_agents", return_value=fake_registry),
            mock.patch.object(agy_hook.hub, "get_quota_level", return_value="green"),
            mock.patch.object(agy_hook.hub, "_read_active_runs_raw", return_value={"runs": []}),
            mock.patch.object(agy_hook, "_read_local_override", return_value={}),
        ):
            with mock.patch.object(agy_hook, "get_cached_plan", return_value=plan_with_assignments):
                r_no_agent = agy_hook._dispatch_reminders(no_agent_cmd)
                self.assertEqual(len(r_no_agent), 1)
                self.assertTrue(r_no_agent[0].startswith("cursor "))
                self.assertIn("codex", r_no_agent[0])

                r_upper = agy_hook._dispatch_reminders(upper_agent_cmd)
                self.assertEqual(len(r_upper), 1)
                self.assertTrue(r_upper[0].startswith("cursor "))
                self.assertIn("codex", r_upper[0])

                self.assertEqual(agy_hook._dispatch_reminders(no_role_cmd), [])

            with mock.patch.object(agy_hook, "get_cached_plan", return_value=plan_no_assignments):
                self.assertEqual(agy_hook._dispatch_reminders(no_agent_cmd), [])

    def test_dispatch_reminders_additional_boundaries(self) -> None:
        import time

        fake_registry = {
            "codex": {"capabilities": ["backend", "reviewer"]},
            "cursor": {"capabilities": ["backend", "frontend", "reviewer"]},
        }
        plan = {
            "online_cli_workers": ["codex", "cursor"],
            "concurrency_pool": {"codex": 1, "cursor": 2},
        }
        cursor_cmd = "python .agent-hub/bin/hub.py dispatch --role backend --agent cursor --owned-files a.py"
        frontend_cmd = "python .agent-hub/bin/hub.py dispatch --role frontend --agent cursor --owned-files a.py"
        now = time.time()

        with (
            mock.patch.object(agy_hook, "get_cached_plan", return_value=plan),
            mock.patch.object(agy_hook, "_load_registry_agents", return_value=fake_registry),
            mock.patch.object(agy_hook, "_read_local_override", return_value={}),
            mock.patch.object(agy_hook.hub, "get_quota_level", return_value="green"),
        ):
            expired_runs = {
                "runs": [
                    {
                        "run_id": "codex-expired-1",
                        "agent": "codex",
                        "status": "running",
                        "started_ts": now - 7200,
                        "owned_files": ["apps/other.py"],
                    }
                ]
            }
            with (
                mock.patch.object(agy_hook.hub, "_read_active_runs_raw", return_value=expired_runs),
                mock.patch.object(agy_hook.hub, "_lease_is_live", return_value=False),
            ):
                expired_reminders = agy_hook._dispatch_reminders(cursor_cmd)
                self.assertTrue(
                    any("codex" in r.lower() and "混派" in r for r in expired_reminders),
                    f"expected codex mix reminder when lease is expired, got: {expired_reminders}",
                )

        with (
            mock.patch.object(agy_hook, "get_cached_plan", return_value=plan),
            mock.patch.object(agy_hook, "_load_registry_agents", return_value=fake_registry),
            mock.patch.object(agy_hook, "_read_local_override", return_value={}),
            mock.patch.object(agy_hook.hub, "_read_active_runs_raw", return_value={"runs": []}),
            mock.patch.object(agy_hook.hub, "get_quota_level", return_value="yellow"),
        ):
            self.assertEqual(agy_hook._dispatch_reminders(cursor_cmd), [])

        with (
            mock.patch.object(agy_hook, "get_cached_plan", return_value=plan),
            mock.patch.object(agy_hook, "_load_registry_agents", return_value=fake_registry),
            mock.patch.object(
                agy_hook,
                "_read_local_override",
                return_value={"agent_capabilities_overrides": {"codex": ["frontend"]}},
            ),
            mock.patch.object(agy_hook.hub, "_read_active_runs_raw", return_value={"runs": []}),
            mock.patch.object(agy_hook.hub, "get_quota_level", return_value="green"),
        ):
            override_reminders = agy_hook._dispatch_reminders(frontend_cmd)
            self.assertTrue(
                any("codex" in r.lower() and "混派" in r for r in override_reminders),
                f"expected codex mix reminder via capability override, got: {override_reminders}",
            )

        with (
            mock.patch.object(agy_hook, "get_cached_plan", return_value=plan),
            mock.patch.object(agy_hook, "_load_registry_agents", return_value=None),
            mock.patch.object(agy_hook, "_read_local_override", return_value={}),
            mock.patch.object(agy_hook.hub, "_read_active_runs_raw", return_value={"runs": []}),
            mock.patch.object(agy_hook.hub, "get_quota_level", return_value="green"),
        ):
            self.assertEqual(agy_hook._dispatch_reminders(cursor_cmd), [])

    def test_pre_invocation_heartbeat_contains_model_and_timing_anchor(self) -> None:
        with mock.patch.object(agy_hook, "_get_conversation_context_usage", return_value=(0, 0)):
            res = agy_hook.handle_pre_invocation({"invocationNum": 12, "conversationId": "root-hb"})
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("实际模型据实填，结算耗时实测，未知注明原因", msg)


if __name__ == "__main__":
    unittest.main()
