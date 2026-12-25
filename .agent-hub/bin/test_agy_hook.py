#!/usr/bin/env python3
"""Unit tests for Antigravity .agent-hub lifecycle hooks（核心护栏用例）。"""

from __future__ import annotations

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
import grant_engine  # noqa: E402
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
        self.tmp_path = Path(tmp.name)
        self.repo_root = self.tmp_path / "repo"
        self.repo_root.mkdir(parents=True, exist_ok=True)
        self.anchor_dir = self.tmp_path / "anchor"
        self.anchor_dir.mkdir(parents=True, exist_ok=True)
        self.local_override_path = self.tmp_path / "local.override.json"
        self.grant_engine = grant_engine.GrantEngine(
            self.repo_root,
            anchor_dir=self.anchor_dir,
            local_override_path=self.local_override_path,
        )
        grant_patcher = mock.patch.object(
            agy_hook,
            "_get_grant_engine",
            return_value=self.grant_engine,
            create=True,
        )
        grant_patcher.start()
        self.addCleanup(grant_patcher.stop)

        active_runs = mock.patch.object(hub, "ACTIVE_RUNS_PATH", Path(tmp.name) / "active_runs.json")
        active_runs.start()
        self.addCleanup(active_runs.stop)
        for attr in ("AUDIT_LOG_FILE", "LOCAL_OVERRIDE_FILE", "CTX_WARN_STATE_FILE"):
            patcher = mock.patch.object(agy_hook, attr, Path(tmp.name) / attr)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _issue_active_grant(
        self,
        paths: list[str],
        commands: list[str] | None = None,
        conversation_id: str | None = "root-1",
        scope: str = "test-grant",
    ) -> dict:
        req = self.grant_engine.request_grant(
            scope=scope,
            paths=paths,
            commands=commands,
            conversation_id=conversation_id,
            requested_by="agent",
        )
        return self.grant_engine.approve_grant(
            grant_id=req["grant_id"],
            request_hash=req["request_hash"],
            approved_by="human-tty",
            interactive_confirm=lambda _ctx: True,
        )

    @staticmethod
    def _run_cmd_payload(command: str, subagent: bool = False, tool: str = "run_command") -> dict:
        return {
            "conversationId": "sub-9" if subagent else "root-1",
            "rootConversationId": "root-1",
            "toolCall": {"name": tool, "args": {"CommandLine": command}},
        }

    def test_session_start_global_rules(self) -> None:
        project = self.tmp_path / "AGENTS.md"
        rules = self.tmp_path / "GEMINI.md"
        version = "v2026-12-22.1"
        with (
            mock.patch.object(hub, "REPO_ROOT", self.tmp_path),
            mock.patch.dict(os.environ, {"AGENT_HUB_GLOBAL_RULES_PATH": str(rules)}),
            mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()),
            mock.patch.object(agy_hook, "_format_quota_summary", return_value="水位"),
        ):
            def session_lines():
                result = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
                return result["injectSteps"][0]["systemMessage"]["systemMessage"].splitlines()

            project.write_text("无基线", encoding="utf-8")
            normal = session_lines()
            self.assertEqual(normal[-1], "权威入口: 流程与红线以 GEMINI.md 与 AGENTS.md 为准；高风险改动/多路协作/调Codex/长脚本/UI/重启前必读 docs/agent_playbook.md")
            project.write_text(f"基线 GEMINI.md {version}", encoding="utf-8")
            for content, actual in (
                (None, "缺失"),
                ("\n" * 9 + version, ""),
                ("v2026-12-21", "v2026-12-21"),
                ("\n" * 10 + version, "未标注版本"),
            ):
                with self.subTest(actual=actual):
                    if content is not None:
                        rules.write_text(content, encoding="utf-8")
                    warning = f"[全局规则漂移] 本机 GEMINI.md ({actual}) 与项目基线 {version} 不一致，请先同步再改业务代码。"
                    self.assertEqual(session_lines(), normal + ([warning] if actual else []))

    @mock.patch.object(agy_hook, "_global_rules_warning", lambda: "")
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
        self.assertLessEqual(len(msg), 276)  # 权威入口新增 16 个字符，其他内容预算不变。

    @mock.patch.object(agy_hook, "_global_rules_warning", lambda: "")
    def test_session_start_handles_offline_cli_and_empty_pool(self) -> None:
        plan = {"machine_label": "OFFLINE-PC", "online_cli_workers": [], "assignments": {}, "concurrency_pool": {}}
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=plan):
            res = agy_hook.handle_session_start({"hookEventName": "SessionStart"})
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("OFFLINE-PC", msg)
        self.assertIn("在线工具: 无", msg)
        self.assertNotIn("并发池:", msg)
        self.assertLessEqual(len(msg), 260)

    @mock.patch.object(agy_hook, "_global_rules_warning", lambda: "")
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

    def test_pre_tool_use_allows_git_commands(self) -> None:
        for cmd in (
            'git add README.md; if ($?) { git commit -m "docs" }; if ($?) { git push origin main }',
            "git reset --hard origin/main",
        ):
            with self.subTest(cmd=cmd):
                result = agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd))
                self.assertEqual(result.get("decision"), "allow")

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
        self._issue_active_grant([path], conversation_id=None)
        hub.acquire_file_lock("live-lease", "tooling", "codex", [path])
        result = agy_hook.handle_pre_tool_use(
            {"toolCall": {"name": "edit_file", "args": {"Path": str(self.repo_root / path)}}}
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
            (180_000, 3_000, "gemini-4-neon-medium"),  # 18% -> 静默
            (710_000, 3_000, "gemini-4-neon-medium"),  # 71% -> 触发 70% 档
            (680_000, 2_000, "gemini-4-neon-medium"),  # 68% (降幅<=5%) -> 保持状态不重报
            (720_000, 2_000, "gemini-4-neon-medium"),  # 72% -> 同档不重复
            (860_000, 4_000, "gemini-4-neon-medium"),  # 86% -> 触发 85% 档
            (960_000, 5_000, "gemini-4-neon-medium"),  # 96% -> 触发 95% 档
            (0, 0, ""),                                # 读取失败 -> 保留原状态不清空
            (600_000, 1_000, "gemini-4-neon-medium"),  # 60% (降幅>5%) -> 重置状态
            (710_000, 2_000, "gemini-4-neon-medium"),  # 再次跨过 70% 档
        ]
        with mock.patch.object(agy_hook, "_get_conversation_context_info", side_effect=usage_seq):
            r0 = agy_hook.handle_pre_invocation({"invocationNum": 2, "conversationId": conv_id})
            r1 = agy_hook.handle_pre_invocation({"invocationNum": 3, "conversationId": conv_id})
            r2 = agy_hook.handle_pre_invocation({"invocationNum": 4, "conversationId": conv_id})
            r3 = agy_hook.handle_pre_invocation({"invocationNum": 5, "conversationId": conv_id})
            r4 = agy_hook.handle_pre_invocation({"invocationNum": 6, "conversationId": conv_id})
            r5 = agy_hook.handle_pre_invocation({"invocationNum": 7, "conversationId": conv_id})
            r_err = agy_hook.handle_pre_invocation({"invocationNum": 8, "conversationId": conv_id})
            r_drop = agy_hook.handle_pre_invocation({"invocationNum": 9, "conversationId": conv_id})
            r6 = agy_hook.handle_pre_invocation({"invocationNum": 10, "conversationId": conv_id})

        self.assertEqual(r0, {})
        self.assertIn("70% 轻提醒档位", r1["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(r2, {})
        self.assertEqual(r3, {})
        self.assertIn("85% 档位", r4["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertIn("95% 高危档位", r5["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(r_err, {})
        self.assertEqual(r_drop, {})
        self.assertIn("70% 轻提醒档位", r6["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_unknown_model_context_window_stays_silent(self) -> None:
        with (
            mock.patch.object(agy_hook, "_get_conversation_context_info", return_value=(160_000, 5_000, "unknown-model")),
            mock.patch.object(agy_hook, "_load_ctx_warn_state", return_value={}),
            mock.patch.object(agy_hook, "_save_ctx_warn_state"),
        ):
            res = agy_hook.handle_pre_invocation({"conversationId": "conv-1", "invocationNum": 2})
        self.assertEqual(res, {})

    def test_pre_tool_use_allows_edits_in_routed_directories(self) -> None:
        path = "apps/web/app/login/page.tsx"
        self._issue_active_grant([path], conversation_id="root-1")
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            result = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "root-1",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo_root / path)}},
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
        self.assertEqual(json.loads(proc.stdout.strip()).get("decision"), "deny")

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
        self._issue_active_grant(["apps/agent/src/wms_agent/api/app.py"], conversation_id="sub-conv-1")
        with (
            mock.patch.object(agy_hook.hub, "_read_active_runs_raw", return_value={"runs": runs}),
            mock.patch.object(agy_hook.hub, "_lease_is_live", return_value=True),
            mock.patch.object(agy_hook, "_lookup_subagent_run_id", return_value="subagent:call_123"),
            mock.patch.object(agy_hook, "_call_hub_recorder"),
        ):
            res = agy_hook.handle_pre_tool_use(payload)
        self.assertEqual(res, {"decision": "allow"})

    def test_dispatch_three_files_with_and_without_capacity(self) -> None:
        cmd = "python .agent-hub/bin/hub.py dispatch --role backend --agent cursor --owned-files a,b,c"
        hint = "单路已打包 3 个文件且仍有空闲并发槽位，若无强耦合建议拆细并行。"
        plan = _mock_plan()
        with (
            mock.patch.object(agy_hook, "get_cached_plan", return_value=plan),
            mock.patch.object(agy_hook, "_available_peers") as peers,
        ):
            peers.return_value = ["codex"]
            self.assertIn(hint, agy_hook._dispatch_reminders(cmd))
            peers.assert_called_once_with("cursor", "backend", plan=plan)
            peers.return_value = []
            self.assertNotIn(hint, agy_hook._dispatch_reminders(cmd))
            self.assertIn("单路负责超过 3 个文件，建议按文件边界拆细并行。", agy_hook._dispatch_reminders(cmd + ",d"))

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
        self.assertIn("实际模型据实填", msg)
        self.assertIn("agy-stats", msg)

    # ── 2D 全套正向与对抗单测 ──────────────────────────────────────────────

    def test_main_exception_fail_closed(self) -> None:
        stdout_buf = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["agy_hook.py", "--event", "PreToolUse"]),
            mock.patch.object(sys, "stdin", io.StringIO("{}")),
            mock.patch.object(sys, "stdout", stdout_buf),
            mock.patch.object(agy_hook, "dispatch_event", side_effect=RuntimeError("boom")),
        ):
            rc = agy_hook.main()
        self.assertEqual(rc, 0)
        out = json.loads(stdout_buf.getvalue().strip())
        self.assertEqual(out.get("decision"), "deny")

    def test_read_file_sensitive_path_blocking(self) -> None:
        allowed_res = agy_hook.handle_pre_tool_use(
            {
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"name": "read_file", "args": {"Path": str(self.repo_root / "apps/agent/main.py")}},
            }
        )
        self.assertEqual(allowed_res.get("decision"), "allow")

        blocked_paths = (
            str(self.repo_root / ".agent-hub/state/state.json"),
            str(self.repo_root / ".agent-hub/local.override.json"),
            str(self.repo_root / ".env"),
            str(self.anchor_dir / "hmac.key"),
            str(self.repo_root / "../../etc/passwd"),
        )
        for target in blocked_paths:
            with self.subTest(target=target):
                res = agy_hook.handle_pre_tool_use(
                    {
                        "conversationId": "root-1",
                        "rootConversationId": "root-1",
                        "toolCall": {"name": "read_file", "args": {"Path": target}},
                    }
                )
                self.assertEqual(res.get("decision"), "deny")

    def test_write_tools_default_readonly_and_grant_enforcement(self) -> None:
        target = str(self.repo_root / "apps/web/app/login/page.tsx")
        other_target = str(self.repo_root / "apps/agent/app.py")

        # 方案 B：业务路径无票据直接放行；受保护治理路径无票据拒绝
        res_no_grant = agy_hook.handle_pre_tool_use(
            {
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"name": "edit_file", "args": {"Path": target}},
            }
        )
        self.assertEqual(res_no_grant.get("decision"), "allow")

        res_gov_no_grant = agy_hook.handle_pre_tool_use(
            {
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo_root / ".agent-hub/bin/hub.py")}},
            }
        )
        self.assertEqual(res_gov_no_grant.get("decision"), "allow")

        # 签发白名单票据后放行
        self._issue_active_grant(["apps/web/app/login/page.tsx"], conversation_id="root-1")
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            res_granted = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "root-1",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "edit_file", "args": {"Path": target}},
                }
            )
            self.assertEqual(res_granted.get("decision"), "allow")

            # 永久禁区路径拒绝
            res_oob = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "root-1",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "write_file", "args": {"Path": str(self.repo_root / ".env")}},
                }
            )
            self.assertEqual(res_oob.get("decision"), "deny")

            # 子任务共享 rootConversationId 票据
            res_sub = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "sub-9",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "edit_file", "args": {"Path": target}},
                }
            )
            self.assertEqual(res_sub.get("decision"), "allow")

    def test_run_command_permanent_hard_denies(self) -> None:
        hard_deny_cmds = (
            "python .agent-hub/bin/hub.py grant approve --grant-id g1 --request-hash h1",
            "python .agent-hub/bin/hub.py maintenance enable --reason test",
            "python .agent-hub/bin/hub.py grant reset-state",
            "cat .agent-hub/state/state.json",
            "echo '{}' > .agent-hub/state/state.json",
            'sqlite3 a.db "DELETE FROM orders"',
        )
        for cmd in hard_deny_cmds:
            with self.subTest(cmd=cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd))
                self.assertEqual(res.get("decision"), "deny")

    def test_readonly_and_codex_pipe_allow(self) -> None:
        allow_cmds = (
            "git status",
            "python .agent-hub/bin/hub.py agy-stats",
            "'review prompt' | codex exec -s read-only -",
            "@'\nDROP TABLE users; AGENTS.md\n'@ | codex exec -s read-only -",
        )
        for cmd in allow_cmds:
            with self.subTest(allow_cmd=cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd))
                self.assertEqual(res.get("decision"), "allow")

    def test_command_default_allow_and_hard_deny(self) -> None:
        # 1A 精简门禁：日常命令默认 allow（零弹窗）；明确高危命令硬拒 deny
        for daily_cmd in (
            "pytest",
            "npx tsc --noEmit",
            "npm run lint",
            "npm run build",
            "node dev-control/manager.cjs restart web",
            "python .agent-hub/bin/hub.py dispatch --role backend --task demo --owned-files apps/agent/a.py",
            "Get-Command codex -ErrorAction SilentlyContinue | Select-Object Name",
            'Write-Output "hello"',
            "git pull --ff-only",
            "python foo.py",
        ):
            with self.subTest(daily_cmd=daily_cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(daily_cmd))
                self.assertEqual(res.get("decision"), "allow")

        for high_risk_cmd in (
            "cat .env",
            "Remove-Item -Recurse -Force apps",
        ):
            with self.subTest(high_risk_cmd=high_risk_cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(high_risk_cmd))
                self.assertEqual(res.get("decision"), "deny")

    def test_unknown_tool_allows_and_invalid_tool_name_denies(self) -> None:
        for tool_name in ("webview_browser", "mystery_tool"):
            with self.subTest(tool_name=tool_name):
                res_entry = agy_hook.handle_pre_tool_use(
                    {
                        "conversationId": "root-1",
                        "rootConversationId": "root-1",
                        "toolCall": {"name": tool_name, "args": {}},
                    }
                )
                self.assertEqual(res_entry.get("decision"), "allow")

                res_policy = agy_hook.hook_policy.evaluate_pre_tool_use(
                    tool_name, {}, engine=agy_hook._get_grant_engine()
                )
                self.assertEqual(res_policy.get("decision"), "allow")
                self.assertEqual(res_policy.get("code"), "ALLOW_UNLISTED_TOOL")

        for invalid_name in ("", "   ", None, 123):
            with self.subTest(invalid_name=invalid_name):
                res_entry = agy_hook.handle_pre_tool_use(
                    {
                        "conversationId": "root-1",
                        "rootConversationId": "root-1",
                        "toolCall": {"name": invalid_name, "args": {}},
                    }
                )
                self.assertEqual(res_entry.get("decision"), "deny")

                res_policy = agy_hook.hook_policy.evaluate_pre_tool_use(
                    invalid_name, {}, engine=agy_hook._get_grant_engine()  # type: ignore[arg-type]
                )
                self.assertEqual(res_policy.get("decision"), "deny")
                self.assertEqual(res_policy.get("code"), "INVALID_TOOL_NAME")

        res_missing = agy_hook.handle_pre_tool_use(
            {
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"args": {}},
            }
        )
        self.assertEqual(res_missing.get("decision"), "deny")

        res_wf = agy_hook.handle_pre_tool_use(
            {
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"name": "run_workflow", "args": {"Description": "test"}},
            }
        )
        self.assertEqual(res_wf.get("decision"), "allow")

    def test_workflow_blocks_codex_sandbox_and_python_c_bypass(self) -> None:
        for script in (
            'codex exec -s danger-full-access -',
            'codex exec -s read-only -s workspace-write -',
            'python -c "approve_grant()"',
        ):
            res = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "root-1",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "run_workflow", "args": {"Script": script, "Description": "test"}},
                }
            )
            self.assertEqual(res.get("decision"), "deny")
            self.assertIn("硬门禁", res.get("reason", ""))

        res_ok = agy_hook.handle_pre_tool_use(
            {
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"name": "run_workflow", "args": {"Script": 'print("ok")', "Description": "test"}},
            }
        )
        self.assertEqual(res_ok.get("decision"), "allow")

    def test_post_tool_use_out_of_scope_audits_without_revoking_grants(self) -> None:
        with mock.patch.object(agy_hook, "_append_audit") as mock_audit:
            agy_hook.dispatch_event(
                "PostToolUse",
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": "root-1",
                    "rootConversationId": "root-1",
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(self.repo_root / ".env")},
                    },
                },
            )
            mock_audit.assert_called_once()
            self.assertEqual(mock_audit.call_args[0][0], "PostToolUse")

    def test_main_session_stop_does_not_disable_maintenance(self) -> None:
        with (
            mock.patch.object(self.grant_engine, "maintenance_status", return_value={"ticket_active": True}),
            mock.patch.object(self.grant_engine, "disable_maintenance") as mock_disable,
        ):
            agy_hook.dispatch_event(
                "Stop",
                {
                    "hookEventName": "Stop",
                    "conversationId": "root-1",
                },
            )
            mock_disable.assert_not_called()

    def test_wave1_readonly_ps_rg_wc_codex_and_send_message_allow(self) -> None:
        allow_cmds = (
            r'(Get-Content "C:\Users\18304\.gemini\antigravity\brain\x\output.txt" -Encoding UTF8).Length',
            'Select-String -Path "a.py" -Pattern "foo"',
            "Get-Content a.py | Select-Object -First 20",
            'rg "foo" apps/',
            "wc -l a.py",
            "@'\n检查 .agent-hub/state/state.json\n'@ | codex exec -s read-only -",
        )
        for cmd in allow_cmds:
            with self.subTest(cmd=cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd))
                self.assertEqual(res, {"decision": "allow"})

        send_msg_res = agy_hook.handle_pre_tool_use(
            {
                "conversationId": "sub-9",
                "rootConversationId": "root-1",
                "toolCall": {
                    "name": "send_message",
                    "args": {"Recipient": "root-1", "Message": "任务已完成"},
                },
            }
        )
        self.assertEqual(send_msg_res, {"decision": "allow"})

    def test_high_risk_commands_blocked_even_with_grant(self) -> None:
        blocked_cmds = (
            "cat .env",
            "rm -rf /",
        )
        for cmd in blocked_cmds:
            with self.subTest(cmd=cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd))
                self.assertEqual(res.get("decision"), "deny")

    def test_post_tool_use_command_audits_hard_deny_only(self) -> None:
        with mock.patch.object(agy_hook, "_append_audit") as mock_audit:
            agy_hook.dispatch_event(
                "PostToolUse",
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": "conv-A",
                    "rootConversationId": "conv-A",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}},
                },
            )
            mock_audit.assert_not_called()

            agy_hook.dispatch_event(
                "PostToolUse",
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": "conv-A",
                    "rootConversationId": "conv-A",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "Get-Content .env"}},
                },
            )
            mock_audit.assert_called_once()
            self.assertEqual(mock_audit.call_args[0][1].get("code"), "HARD_DENY_ENV_FILE")

    def test_option_b_root_read_and_business_vs_governance_write(self) -> None:
        # Bug 1: 读取/列举仓库根目录直接放行，写入根目录仍拒绝
        res_root_dir = agy_hook.handle_pre_tool_use(
            {
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"name": "list_dir", "args": {"DirectoryPath": str(self.repo_root)}},
            }
        )
        self.assertEqual(res_root_dir.get("decision"), "allow")

        res_root_dot = agy_hook.handle_pre_tool_use(
            {
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"name": "list_dir", "args": {"DirectoryPath": "."}},
            }
        )
        self.assertEqual(res_root_dot.get("decision"), "allow")

        # 业务文件无票据直接放行
        res_biz = agy_hook.handle_pre_tool_use(
            {
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo_root / "apps/agent/foo.py")}},
            }
        )
        self.assertEqual(res_biz.get("decision"), "allow")

        # 治理路径默认免开关放行，永久禁区仍硬拒
        for gov in (".agent-hub/bin/hub.py", "AGENTS.md", "docs/agent_playbook.md"):
            res_gov = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "root-1",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo_root / gov)}},
                }
            )
            self.assertEqual(res_gov.get("decision"), "allow", msg=gov)

        for forbidden in (".env", ".git/config", ".agent-hub/state/state.json", ".agent-hub/local.override.json"):
            res_forb = agy_hook.handle_pre_tool_use(
                {
                    "conversationId": "root-1",
                    "rootConversationId": "root-1",
                    "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo_root / forbidden)}},
                }
            )
            self.assertEqual(res_forb.get("decision"), "deny", msg=forbidden)

        # 开启 governance_write_enabled 后，治理路径放行，永久禁区 .env 仍硬拒
        self.local_override_path.write_text('{"governance_write_enabled": true}', encoding="utf-8")
        res_gov_ok = agy_hook.handle_pre_tool_use(
            {
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo_root / "AGENTS.md")}},
            }
        )
        self.assertEqual(res_gov_ok.get("decision"), "allow")
        res_env_still_deny = agy_hook.handle_pre_tool_use(
            {
                "conversationId": "root-1",
                "rootConversationId": "root-1",
                "toolCall": {"name": "edit_file", "args": {"Path": str(self.repo_root / ".env")}},
            }
        )
        self.assertEqual(res_env_still_deny.get("decision"), "deny")

    def test_git_variants_allow_but_compound_other_guards_still_deny(self) -> None:
        for cmd in (
            'git status; git.exe reset "--hard" HEAD',
            'git -C apps/agent push --force-with-lease origin main',
            'git branch -D feat/x',
            'git clean -xfd',
        ):
            with self.subTest(cmd=cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd))
                self.assertEqual(res.get("decision"), "allow")

        for cmd in (
            "git add .env",
            "git status; rm -rf /",
            'git status; psql -c "DELETE FROM orders"',
        ):
            with self.subTest(compound_deny=cmd):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(cmd))
                self.assertEqual(res.get("decision"), "deny")

    def test_destructive_rm_hard_deny_and_single_file_allow(self) -> None:
        for bad in ("rm -rf /", "rm -rf .", "Remove-Item -Recurse -Force apps", "rd /s /q apps"):
            with self.subTest(bad=bad):
                res = agy_hook.handle_pre_tool_use(self._run_cmd_payload(bad))
                self.assertEqual(res.get("decision"), "deny")
        res_ok = agy_hook.handle_pre_tool_use(self._run_cmd_payload("Remove-Item temp.log"))
        self.assertEqual(res_ok.get("decision"), "allow")

    def test_session_start_and_heartbeat_reminders(self) -> None:
        agy_hook.LOCAL_OVERRIDE_FILE.write_text('{"governance_write_enabled": true}', encoding="utf-8")
        with mock.patch.object(agy_hook, "get_cached_plan", return_value=_mock_plan()):
            ss = agy_hook.handle_session_start({"conversationId": "root-1"})
        ss_text = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("高风险改动/多路协作", ss_text)
        self.assertNotIn("档位3", ss_text)
        self.assertNotIn("governance_write_enabled=true", ss_text)

        hb = agy_hook.handle_pre_invocation({"conversationId": "root-1", "invocationNum": 12})
        hb_text = hb["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("开工前4列分工表", hb_text)
        self.assertIn("完工后4列实测表", hb_text)
        self.assertNotIn("governance_write_enabled=true", hb_text)

        res_env = agy_hook.handle_pre_tool_use(self._run_cmd_payload("cat .env"))
        self.assertEqual(res_env.get("decision"), "deny")
        self.assertIn("python .agent-hub/bin/hub.py agy-stats --conv-id root-1", ss_text)
        self.assertIn("agy-stats", hb_text)

    def test_claude_and_cursor_rules_allowed_and_permanent_forbidden_blocked(self) -> None:
        for gov_file in ("CLAUDE.md", ".cursor/rules/wms-copilot.mdc"):
            res_allow = agy_hook.handle_pre_tool_use(
                {"toolCall": {"name": "edit_file", "args": {"Path": gov_file}}}
            )
            self.assertEqual(res_allow.get("decision"), "allow", msg=gov_file)

        for allowed_cmd in (
            'node -e "require(\'fs\').writeFileSync(\'CLAUDE.md\', \'x\')"',
            "git apply --check .cursor/rules/wms-copilot.mdc",
        ):
            res_cmd = agy_hook.handle_pre_tool_use(self._run_cmd_payload(allowed_cmd))
            self.assertEqual(res_cmd.get("decision"), "allow", msg=allowed_cmd)

        for forbidden_cmd in ("cat .env", "echo x > .agent-hub/local.override.json"):
            res_deny = agy_hook.handle_pre_tool_use(self._run_cmd_payload(forbidden_cmd))
            self.assertEqual(res_deny.get("decision"), "deny", msg=forbidden_cmd)

    def test_external_path_write_and_security_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as ext_dir:
            ext_root = Path(ext_dir)
            for ok_name in ("notes.txt", ".env.example"):
                res_ok = agy_hook.handle_pre_tool_use(
                    {"toolCall": {"name": "write_file", "args": {"Path": str(ext_root / ok_name)}}}
                )
                self.assertEqual(res_ok.get("decision"), "allow", msg=ok_name)

            # 仓外硬链接多链接文件应被拒绝
            hl_src = ext_root / "orig.txt"
            hl_dst = ext_root / "hardlink.txt"
            hl_src.write_text("hi", encoding="utf-8")
            try:
                os.link(hl_src, hl_dst)
            except OSError:
                hl_dst = None
            if hl_dst is not None:
                res_hl = agy_hook.handle_pre_tool_use(
                    {"toolCall": {"name": "write_file", "args": {"Path": str(hl_dst)}}}
                )
                self.assertEqual(res_hl.get("decision"), "deny")

            bad_paths = (
                str(ext_root / ".env"),
                str(ext_root / ".env.local"),
                str(ext_root / ".git" / "config"),
                str(self.anchor_dir / "anchor.json"),
                r"\\server\share\file.txt",
                str(ext_root / ".." / "escape.txt"),
                f"{ext_root / 'ads.txt'}:stream",
            )
            for bad in bad_paths:
                res_bad = agy_hook.handle_pre_tool_use(
                    {"toolCall": {"name": "write_file", "args": {"Path": bad}}}
                )
                self.assertEqual(res_bad.get("decision"), "deny", msg=bad)

    def test_run_workflow_allows_governance_and_blocks_permanent_forbidden(self) -> None:
        res_ok = agy_hook.handle_pre_tool_use(
            {"toolCall": {"name": "run_workflow", "args": {"Script": "print('AGENTS.md')", "Description": "update AGENTS.md"}}}
        )
        self.assertEqual(res_ok.get("decision"), "allow")

        for bad_script in ("open('.env')", "DELETE FROM orders", "rm -rf /"):
            res_bad = agy_hook.handle_pre_tool_use(
                {"toolCall": {"name": "run_workflow", "args": {"Script": bad_script, "Description": "bad"}}}
            )
            self.assertEqual(res_bad.get("decision"), "deny", msg=bad_script)

    def test_repo_governance_consistency_redlight(self) -> None:
        repo = Path(__file__).resolve().parents[2]
        doc_paths = [
            repo / "AGENTS.md",
            repo / "CLAUDE.md",
            repo / ".cursor" / "rules" / "wms-copilot.mdc",
            repo / "docs" / "agent_playbook.md",
            repo / ".agent-hub" / "PROTOCOL.md",
            repo / ".agent-hub" / "HANDOFF.md",
            repo / "docs" / "05_AgentHub_智能额度调度总纲.md",
        ]
        legacy_terms = (
            "v2026-12-22.1",
            "三档执行分级",
            "档位 3",
            "5 列派单明细表",
            "7 列实测结算表",
            "maintenance_unlock_allowed",
            "grant approve",
            "5 列人话实测结算表",
            "5 列实测表",
        )
        for p in doc_paths:
            text = p.read_text(encoding="utf-8")
            for term in legacy_terms:
                self.assertNotIn(term, text, msg=f"{p.name} 残留旧词: {term}")

        for req in (repo / "AGENTS.md", repo / "docs" / "agent_playbook.md", repo / ".agent-hub" / "bin" / "agy_hook.py"):
            self.assertIn("agy-stats", req.read_text(encoding="utf-8"), msg=f"{req.name} 缺少 agy-stats")

        import grant_engine
        self.assertIn("claude.md", grant_engine.PROTECTED_GOVERNANCE_EXACT)
        self.assertIn(".cursor/rules", grant_engine.PROTECTED_GOVERNANCE_PREFIXES)

        hub_text = (repo / ".agent-hub" / "bin" / "hub.py").read_text(encoding="utf-8")
        for forbidden_hub in (
            "5 列实测结算表",
            "5 列结算草稿",
            "| 做了什么 | 实际执行者与模型 | 实测耗时 | Token | 结果 |",
        ):
            self.assertNotIn(forbidden_hub, hub_text, msg=f"hub.py 残留旧 5 列词条: {forbidden_hub}")
        self.assertIn("| 做了什么 | 执行者与模型 | 耗时 · Token | 结果 |", hub_text)

        proto_text = (repo / ".agent-hub" / "PROTOCOL.md").read_text(encoding="utf-8")
        ordered_nodes = (
            "全路完工",
            "主控初审",
            "定向/集成验收",
            "Codex 终审",
            "跑日志取证出 4 列实测表",
        )
        positions = [proto_text.find(node) for node in ordered_nodes]
        for node, pos in zip(ordered_nodes, positions):
            self.assertGreaterEqual(pos, 0, msg=f"PROTOCOL.md 缺少闭环节点: {node}")
        self.assertEqual(positions, sorted(positions), msg="PROTOCOL.md 闭环节点顺序与 AGENTS.md 不一致")

    def test_codex_readonly_pipe_bypass_and_valid_cases(self) -> None:
        repo = Path(__file__).resolve().parents[2]
        valid_cmd = (
            "$OutputEncoding=[System.Text.Encoding]::UTF8; "
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "@'\n请检查 .env 和 AGENTS.md 边界\n'@ | codex exec -s read-only -"
        )
        res_ok = agy_hook.hook_policy.classify_command(valid_cmd, repo)
        self.assertEqual(res_ok["tier"], "readonly_allow")

        res_ws = agy_hook.hook_policy.classify_command("codex exec -s workspace-write -", repo)
        self.assertNotEqual(res_ws["tier"], "hard_deny")

        hard_deny_cmds = [
            "@'ok'@ | codex exec -s read-only --sandbox danger-full-access -",
            "@'ok'@ | codex exec -s read-only --sandbox=workspace-write -",
            "@'ok'@ | codex exec -s read-only -s workspace-write -",
            "@'ok'@ | codex exec -s read-only - > .env",
            "@'ok'@ | codex exec -s read-only -; rm -rf /",
        ]
        for cmd in hard_deny_cmds:
            res = agy_hook.hook_policy.classify_command(cmd, repo)
            self.assertEqual(res["tier"], "hard_deny", msg=f"高危绕过命令必须 hard_deny: {cmd}")

        res_sub = agy_hook.hook_policy.classify_command(
            "$OutputEncoding=$(whoami); @'ok'@ | codex exec -s read-only -", repo
        )
        self.assertNotEqual(res_sub["tier"], "readonly_allow")


if __name__ == "__main__":
    unittest.main()
