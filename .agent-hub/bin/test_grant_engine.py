from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

BIN_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN_DIR))

import grant_engine  # noqa: E402


class FakeClock:
    def __init__(self, initial: float = 1_700_000_000.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class GrantEngineTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo_root = self.root / "repo"
        self.repo_root.mkdir(parents=True, exist_ok=True)
        self.anchor_dir = self.root / "anchor"
        self.anchor_dir.mkdir(parents=True, exist_ok=True)
        self.override_path = self.repo_root / ".agent-hub" / "local.override.json"
        self.clock = FakeClock()
        self.engine = self._make_engine()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_engine(self, *, with_override: bool = True) -> grant_engine.GrantEngine:
        return grant_engine.GrantEngine(
            repo_root=self.repo_root,
            anchor_dir=self.anchor_dir,
            local_override_path=self.override_path if with_override else None,
            now_fn=self.clock,
        )

    def _state_dir(self) -> Path:
        return self.repo_root / ".agent-hub" / "state"

    def _state_file(self) -> Path:
        return self._state_dir() / "state.json"

    def _journal_file(self) -> Path:
        candidates = sorted(self._state_dir().glob("*.jsonl"))
        if candidates:
            return candidates[0]
        return self._state_dir() / "grants.jsonl"

    def _anchor_file(self) -> Path:
        candidates = sorted(self.anchor_dir.glob("*.json"))
        if candidates:
            return candidates[0]
        return self.anchor_dir / "anchor.json"

    def _hmac_key_file(self) -> Path:
        for c in self.anchor_dir.glob("*key*"):
            return c
        return self.anchor_dir / "hmac.key"

    def _write_override(self, allowed: bool) -> None:
        self.override_path.parent.mkdir(parents=True, exist_ok=True)
        self.override_path.write_text(
            json.dumps({"maintenance_unlock_allowed": allowed}),
            encoding="utf-8",
        )

    @staticmethod
    def _confirm_yes(_payload: dict) -> bool:
        return True

    @staticmethod
    def _confirm_no(_payload: dict) -> bool:
        return False

    def _request_and_approve(
        self,
        *,
        scope: str = "write",
        paths: list[str] | None = None,
        commands: list[str] | None = None,
        ttl: int = grant_engine.DEFAULT_GRANT_TTL_SECONDS,
        conversation_id: str | None = "conv-1",
        maintenance_required: bool = False,
        reason: str = "test grant",
    ) -> dict:
        req = self.engine.request_grant(
            scope=scope,
            paths=paths if paths is not None else ["apps/agent/main.py"],
            commands=commands,
            ttl=ttl,
            conversation_id=conversation_id,
            maintenance_required=maintenance_required,
            reason=reason,
            requested_by="agent",
        )
        return self.engine.approve_grant(
            grant_id=req["grant_id"],
            request_hash=req["request_hash"],
            approved_by="human-tty",
            interactive_confirm=self._confirm_yes,
        )

    # 1. 冷启动合法空态 + 四件套异常缺失
    def test_01_cold_start_and_missing_components(self) -> None:
        status = self.engine.get_status()
        self.assertEqual(status["seq"], 0)
        self.assertEqual(status["active_grants"], [])
        self.assertEqual(status["pending_grants"], [])
        self.assertIn("maintenance", status)

        # 生成一次真实状态写入，建立四件套
        self._request_and_approve(paths=["apps/agent/a.py"])
        self.assertTrue(self._state_file().exists())
        self.assertTrue(self._journal_file().exists())
        anchor_file = self._anchor_file()
        self.assertTrue(anchor_file.exists())

        # 1a. state.json 与 grants.jsonl 均被删除但 anchor 仍存在 -> STATE_ROLLBACK_OR_WIPE_DETECTED
        state_bytes = self._state_file().read_bytes()
        journal_bytes = self._journal_file().read_bytes()
        self._state_file().unlink()
        self._journal_file().unlink()
        self._assert_state_error({"STATE_ROLLBACK_OR_WIPE_DETECTED"})

        # 1b. anchor 也删除（仅留 hmac.key）-> STATE_WIPE_SUSPECTED
        anchor_bytes = anchor_file.read_bytes()
        anchor_file.unlink()
        self._assert_state_error({"STATE_WIPE_SUSPECTED"})

        # 恢复 state/jsonl，仅缺 anchor -> STATE_ROLLBACK_OR_WIPE_DETECTED / STATE_INTEGRITY_ERROR
        self._state_file().write_bytes(state_bytes)
        self._journal_file().write_bytes(journal_bytes)
        self._assert_state_error({"STATE_ROLLBACK_OR_WIPE_DETECTED", "STATE_INTEGRITY_ERROR"})
        anchor_file.write_bytes(anchor_bytes)

        # 1b. 删除或篡改 hmac key -> HMAC_KEY_MISSING_OR_MISMATCH
        key_file = self._hmac_key_file()
        if key_file.exists():
            orig_key = key_file.read_bytes()
            key_file.unlink()
            self._assert_state_error({"HMAC_KEY_MISSING_OR_MISMATCH"})

            key_file.write_bytes(b"corrupted-key-material")
            self._assert_state_error({"HMAC_KEY_MISSING_OR_MISMATCH"})
            key_file.write_bytes(orig_key)

    def _assert_state_error(self, expected_codes: set[str]) -> None:
        try:
            status = self.engine.get_status()
        except grant_engine.GrantError as exc:
            self.assertIn(exc.code, expected_codes)
            return
        integrity = status.get("integrity") or {}
        if isinstance(integrity, dict):
            self.assertFalse(integrity.get("ok", True), f"Expected integrity error, got {status}")
            self.assertIn(integrity.get("code"), expected_codes)
        else:
            self.fail(f"Expected GrantError or integrity error, got {status}")

    # 2. 正常生命周期 request -> approve -> check(ALLOW) -> revoke -> check(DENY) + revoke_all
    def test_02_normal_lifecycle_and_revoke_all(self) -> None:
        target = "apps/agent/service.py"
        denied_before = self.engine.check_access(
            action="write_file", paths=[target], scope="write", conversation_id="conv-1"
        )
        self.assertFalse(denied_before["allowed"])

        req = self.engine.request_grant(
            scope="write",
            paths=[target],
            ttl=1800,
            conversation_id="conv-1",
            reason="fix bug",
            requested_by="agent",
        )
        self.assertEqual(req["status"], "pending")
        self.assertEqual(req["scope"], "write")
        self.assertIn(target, req["allowed_paths"])

        approved = self.engine.approve_grant(
            grant_id=req["grant_id"],
            request_hash=req["request_hash"],
            approved_by="human-tty",
            interactive_confirm=self._confirm_yes,
        )
        self.assertEqual(approved["status"], "active")
        self.assertIn("approved_at", approved)
        self.assertIn("expires_at", approved)

        allowed = self.engine.check_access(
            action="write_file", paths=[target], scope="write", conversation_id="conv-1"
        )
        self.assertTrue(allowed["allowed"])
        self.assertEqual(allowed["code"], "ALLOW")

        revoked = self.engine.revoke_grant(
            grant_id=req["grant_id"], reason="done", revoked_by="user"
        )
        self.assertTrue(revoked)
        denied_after = self.engine.check_access(
            action="write_file", paths=[target], scope="write", conversation_id="conv-1"
        )
        self.assertFalse(denied_after["allowed"])

        # revoke_all=True
        g1 = self._request_and_approve(paths=["apps/agent/f1.py"])
        g2 = self._request_and_approve(paths=["apps/agent/f2.py"])
        self.assertEqual(len(self.engine.get_status()["active_grants"]), 2)
        self.engine.revoke_grant(revoke_all=True, reason="clear all", revoked_by="user")
        self.assertEqual(len(self.engine.get_status()["active_grants"]), 0)
        self.assertFalse(
            self.engine.check_access(
                action="write_file", paths=[g1["allowed_paths"][0]], scope="write", conversation_id="conv-1"
            )["allowed"]
        )
        self.assertFalse(
            self.engine.check_access(
                action="write_file", paths=[g2["allowed_paths"][0]], scope="write", conversation_id="conv-1"
            )["allowed"]
        )

    # 3. 请求指纹篡改 REQUEST_HASH_MISMATCH + 重复审批 GRANT_NOT_PENDING
    def test_03_hash_mismatch_and_duplicate_approve(self) -> None:
        req = self.engine.request_grant(
            scope="write",
            paths=["apps/agent/x.py"],
            conversation_id="conv-1",
            requested_by="agent",
        )
        with self.assertRaises(grant_engine.GrantError) as ctx:
            self.engine.approve_grant(
                grant_id=req["grant_id"],
                request_hash="f" * 64,
                approved_by="human-tty",
                interactive_confirm=self._confirm_yes,
            )
        self.assertEqual(ctx.exception.code, "REQUEST_HASH_MISMATCH")

        self.engine.approve_grant(
            grant_id=req["grant_id"],
            request_hash=req["request_hash"],
            approved_by="human-tty",
            interactive_confirm=self._confirm_yes,
        )
        with self.assertRaises(grant_engine.GrantError) as ctx2:
            self.engine.approve_grant(
                grant_id=req["grant_id"],
                request_hash=req["request_hash"],
                approved_by="human-tty",
                interactive_confirm=self._confirm_yes,
            )
        self.assertEqual(ctx2.exception.code, "GRANT_NOT_PENDING")

    # 4. 非交互 INTERACTIVE_APPROVAL_REQUIRED + 自批 SELF_APPROVAL_FORBIDDEN
    def test_04_interactive_required_and_self_approval_forbidden(self) -> None:
        req = self.engine.request_grant(
            scope="write",
            paths=["apps/agent/y.py"],
            conversation_id="conv-1",
            requested_by="agent",
        )
        with self.assertRaises(grant_engine.GrantError) as ctx_self:
            self.engine.approve_grant(
                grant_id=req["grant_id"],
                request_hash=req["request_hash"],
                approved_by="agent",
                interactive_confirm=self._confirm_yes,
            )
        self.assertEqual(ctx_self.exception.code, "SELF_APPROVAL_FORBIDDEN")

        with mock.patch("sys.stdin.isatty", return_value=False):
            with self.assertRaises(grant_engine.GrantError) as ctx_tty:
                self.engine.approve_grant(
                    grant_id=req["grant_id"],
                    request_hash=req["request_hash"],
                    approved_by="human-tty",
                    interactive_confirm=None,
                )
            self.assertEqual(ctx_tty.exception.code, "INTERACTIVE_APPROVAL_REQUIRED")

    # 5. TTL 硬上限（7200 / 1800）+ now_fn 推进过期 GRANT_EXPIRED
    def test_05_ttl_limits_and_expiration(self) -> None:
        with self.assertRaises(grant_engine.GrantError) as ctx_grant_ttl:
            self.engine.request_grant(
                scope="write",
                paths=["apps/agent/z.py"],
                ttl=grant_engine.MAX_GRANT_TTL_SECONDS + 1,
                conversation_id="conv-1",
            )
        self.assertEqual(ctx_grant_ttl.exception.code, "INVALID_TTL")

        self._write_override(True)
        with self.assertRaises(grant_engine.GrantError) as ctx_maint_ttl:
            self.engine.enable_maintenance(
                reason="too long",
                ttl=grant_engine.MAX_MAINTENANCE_TTL_SECONDS + 1,
                approved_by="human-tty",
                interactive_confirm=self._confirm_yes,
            )
        self.assertEqual(ctx_maint_ttl.exception.code, "INVALID_TTL")

        self._request_and_approve(paths=["apps/agent/expire.py"], ttl=60)
        ok = self.engine.check_access(
            action="write_file",
            paths=["apps/agent/expire.py"],
            scope="write",
            conversation_id="conv-1",
        )
        self.assertTrue(ok["allowed"])

        self.clock.advance(61)
        expired = self.engine.check_access(
            action="write_file",
            paths=["apps/agent/expire.py"],
            scope="write",
            conversation_id="conv-1",
        )
        self.assertFalse(expired["allowed"])
        self.assertEqual(expired["code"], "GRANT_EXPIRED")

    # 6. 整套状态回滚 STATE_ROLLBACK_OR_WIPE_DETECTED + state.json/jsonl 篡改截断 STATE_INTEGRITY_ERROR
    def test_06_rollback_and_integrity_tamper(self) -> None:
        self._request_and_approve(paths=["apps/agent/s1.py"])
        snap_state = self._state_file().read_bytes()
        snap_journal = self._journal_file().read_bytes()

        self._request_and_approve(paths=["apps/agent/s2.py"])

        # 仅回滚 state + jsonl 到旧快照（anchor 仍在新 seq）
        snap2_state = self._state_file().read_bytes()
        snap2_journal = self._journal_file().read_bytes()
        self._state_file().write_bytes(snap_state)
        self._journal_file().write_bytes(snap_journal)
        self._assert_state_error({"STATE_ROLLBACK_OR_WIPE_DETECTED"})

        # 恢复最新快照后再测试 state.json 篡改
        self._state_file().write_bytes(snap2_state)
        self._journal_file().write_bytes(snap2_journal)
        orig_state = self._state_file().read_text(encoding="utf-8")
        tampered_state = json.loads(orig_state)
        tampered_state["seq"] = tampered_state["seq"] + 99
        self._state_file().write_text(json.dumps(tampered_state), encoding="utf-8")
        self._assert_state_error({"STATE_INTEGRITY_ERROR"})

    # 7. 两类 1 步崩溃半提交恢复
    def test_07_crash_recovery_one_step_and_fail_closed(self) -> None:
        # Case A: jsonl 多 1 条未提交尾行 -> 只读忽略，写锁截断恢复
        self._request_and_approve(paths=["apps/agent/c1.py"])
        seq_before = self.engine.get_status()["seq"]
        snap_state_a = self._state_file().read_bytes()
        snap_anchor_a = self._anchor_file().read_bytes()
        self.engine.request_grant(
            scope="write", paths=["apps/agent/c_uncommitted.py"], conversation_id="conv-1"
        )
        # 回退 state.json 和 anchor，保留 jsonl 多出的 1 条合法尾行
        self._state_file().write_bytes(snap_state_a)
        self._anchor_file().write_bytes(snap_anchor_a)

        status_ro = self.engine.get_status()
        self.assertEqual(status_ro["seq"], seq_before)

        # 下一次写操作应自动截断尾行并正常前进
        self._request_and_approve(paths=["apps/agent/c2.py"])
        self.assertGreater(self.engine.get_status()["seq"], seq_before)

        # Case B: state + jsonl 领先 anchor 1 步 -> 自动向前补齐 anchor
        anchor_file = self._anchor_file()
        anchor_snap = anchor_file.read_bytes()
        self.engine.request_grant(
            scope="write",
            paths=["apps/agent/c3.py"],
            conversation_id="conv-1",
            requested_by="agent",
        )
        expected_seq = self.engine.get_status()["seq"]
        # 把 anchor 回退 1 步
        anchor_file.write_bytes(anchor_snap)
        recovered = self.engine.get_status()
        self.assertEqual(recovered["seq"], expected_seq)

        # Case B2: 跳跃 2 步 -> fail-closed
        anchor_snap_2 = anchor_file.read_bytes()
        self.engine.request_grant(
            scope="write", paths=["apps/agent/c4.py"], conversation_id="conv-1"
        )
        self.engine.request_grant(
            scope="write", paths=["apps/agent/c5.py"], conversation_id="conv-1"
        )
        anchor_file.write_bytes(anchor_snap_2)
        self._assert_state_error({"STATE_ROLLBACK_OR_WIPE_DETECTED", "STATE_INTEGRITY_ERROR"})

    # 8. 永久禁止路径优先，即使开启维护态并授权也拒绝 PERMANENTLY_FORBIDDEN_PATH
    def test_08_permanently_forbidden_paths(self) -> None:
        self._write_override(True)
        self.engine.enable_maintenance(
            reason="emergency",
            ttl=600,
            approved_by="human-tty",
            interactive_confirm=self._confirm_yes,
        )
        forbidden_targets = [
            ".git/config",
            ".agent-hub/state/state.json",
            ".agent-hub/local.override.json",
            ".env",
            ".env.local",
        ]
        for p in forbidden_targets:
            with self.assertRaises(grant_engine.GrantError) as ctx_req:
                self.engine.request_grant(
                    scope="maintenance",
                    paths=[p],
                    maintenance_required=True,
                    conversation_id="conv-1",
                )
            self.assertEqual(ctx_req.exception.code, "PERMANENTLY_FORBIDDEN_PATH")

            res = self.engine.check_access(
                action="write_file", paths=[p], scope="maintenance", conversation_id="conv-1"
            )
            self.assertFalse(res["allowed"])
            self.assertEqual(res["code"], "PERMANENTLY_FORBIDDEN_PATH")

    # 9. 双条件维护态与治理路径保护
    def test_09_dual_condition_maintenance_and_governance_paths(self) -> None:
        gov_paths = [".agent-hub/bin/hub.py", "AGENTS.md"]

        # 缺开关拒绝
        with self.assertRaises(grant_engine.GrantError) as ctx_no_ov:
            self.engine.enable_maintenance(
                reason="no override",
                ttl=300,
                approved_by="human-tty",
                interactive_confirm=self._confirm_yes,
            )
        self.assertEqual(ctx_no_ov.exception.code, "MAINTENANCE_OVERRIDE_DISABLED")

        # 开启本地开关 + 维护态，但无维护票据 -> 拒绝
        self._write_override(True)
        self.engine.enable_maintenance(
            reason="maint on",
            ttl=600,
            approved_by="human-tty",
            interactive_confirm=self._confirm_yes,
        )
        m_status = self.engine.maintenance_status()
        self.assertTrue(m_status["override_allowed"])
        self.assertTrue(m_status["ticket_active"])
        self.assertTrue(m_status["active"])

        for gp in gov_paths:
            denied = self.engine.check_access(
                action="write_file", paths=[gp], scope="write", conversation_id="conv-1"
            )
            self.assertFalse(denied["allowed"])

        # 申请并审批维护票据 -> 放行治理路径
        self._request_and_approve(
            scope="maintenance",
            paths=gov_paths,
            maintenance_required=True,
            conversation_id="conv-1",
        )
        for gp in gov_paths:
            ok = self.engine.check_access(
                action="write_file",
                paths=[gp],
                scope="maintenance",
                conversation_id="conv-1",
            )
            self.assertTrue(ok["allowed"])
            self.assertEqual(ok["code"], "ALLOW")

        # 关闭维护态 -> 立即恢复拒绝
        self.engine.disable_maintenance(reason="done", disabled_by="user")
        self.assertFalse(self.engine.maintenance_status()["active"])
        for gp in gov_paths:
            denied_after = self.engine.check_access(
                action="write_file",
                paths=[gp],
                scope="maintenance",
                conversation_id="conv-1",
            )
            self.assertFalse(denied_after["allowed"])

    # 10. 全字段越界校验
    def test_10_scope_conversation_prefix_and_command_boundaries(self) -> None:
        self._request_and_approve(
            scope="write",
            paths=["apps/agent"],
            commands=["pytest"],
            conversation_id="conv-A",
        )

        # scope 越界
        r_scope = self.engine.check_access(
            action="write_file",
            paths=["apps/agent/a.py"],
            scope="maintenance",
            conversation_id="conv-A",
        )
        self.assertFalse(r_scope["allowed"])

        # conversation_id 越界
        r_conv = self.engine.check_access(
            action="write_file",
            paths=["apps/agent/a.py"],
            scope="write",
            conversation_id="conv-B",
        )
        self.assertFalse(r_conv["allowed"])

        # 目录前缀边界：apps/agent 不应匹配 apps/agent2/x.py
        r_prefix = self.engine.check_access(
            action="write_file",
            paths=["apps/agent2/x.py"],
            scope="write",
            conversation_id="conv-A",
        )
        self.assertFalse(r_prefix["allowed"])

        # run_command 类别越界
        r_cmd_ok = self.engine.check_access(
            action="run_command",
            command_category="pytest",
            scope="write",
            conversation_id="conv-A",
        )
        self.assertTrue(r_cmd_ok["allowed"])

        r_cmd_bad = self.engine.check_access(
            action="run_command",
            command_category="git_push",
            scope="write",
            conversation_id="conv-A",
        )
        self.assertFalse(r_cmd_bad["allowed"])

    # 11. Windows 路径防绕过
    def test_11_windows_path_bypass_protections(self) -> None:
        self._request_and_approve(paths=["apps/agent/safe.py"], conversation_id="conv-1")

        bypass_paths = [
            "../outside.py",
            "apps/agent/../../outside.py",
            "C:\\Windows\\System32\\cmd.exe",
            "\\\\server\\share\\file.py",
            "apps/agent/a.py:stream",
            "apps/agent/NUL.txt",
            "apps/agent/foo.py.",
            "apps/agent/bar ",
            "AGENTS.MD",
            ".GIT/HEAD",
        ]
        for bp in bypass_paths:
            res = self.engine.check_access(
                action="write_file", paths=[bp], scope="write", conversation_id="conv-1"
            )
            self.assertFalse(res["allowed"], f"Expected deny for bypass path: {bp}")

        # NTFS 硬链接拦截（nlink > 1）
        real_file = self.repo_root / "apps" / "agent" / "safe.py"
        real_file.parent.mkdir(parents=True, exist_ok=True)
        real_file.write_text("print(1)\n", encoding="utf-8")
        hardlink_file = self.repo_root / "apps" / "agent" / "hardlink.py"
        try:
            os.link(real_file, hardlink_file)
            res_hl = self.engine.check_access(
                action="write_file",
                paths=["apps/agent/safe.py"],
                scope="write",
                conversation_id="conv-1",
            )
            self.assertFalse(res_hl["allowed"])
        except OSError:
            pass

        # symlink / reparse point mock 拦截
        with mock.patch("pathlib.Path.is_symlink", return_value=True):
            res_sym = self.engine.check_access(
                action="write_file",
                paths=["apps/agent/safe.py"],
                scope="write",
                conversation_id="conv-1",
            )
            self.assertFalse(res_sym["allowed"])

    # 12. 多线程并发写锁安全
    def test_12_concurrent_write_lock_safety(self) -> None:
        errors: list[Exception] = []
        created_ids: list[str] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            try:
                req = self.engine.request_grant(
                    scope="write",
                    paths=[f"apps/agent/w_{idx}.py"],
                    conversation_id="conv-conc",
                    reason=f"worker-{idx}",
                )
                with lock:
                    created_ids.append(req["grant_id"])
                if idx % 2 == 0:
                    self.engine.revoke_grant(grant_id=req["grant_id"], reason="done")
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(created_ids), 8)
        status = self.engine.get_status()
        self.assertGreaterEqual(status["seq"], 8)

        # 验证 grants.jsonl 行 seq 严格连续
        lines = [
            json.loads(line)
            for line in self._journal_file().read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        seqs = [entry["seq"] for entry in lines]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))

    # 13. reset_state 后状态健康且可继续申请授权 + 空路径/未知动作/维护票据失效拦截
    def test_13_reset_state_and_check_access_edge_guards(self) -> None:
        self._request_and_approve(paths=["apps/agent/before_reset.py"], conversation_id="conv-1")
        self.assertEqual(len(self.engine.get_status()["active_grants"]), 1)

        reset_res = self.engine.reset_state(reason="wave1-test", interactive_confirm=self._confirm_yes)
        self.assertTrue(reset_res.get("reset"))

        status_after = self.engine.get_status()
        self.assertTrue(status_after["integrity"]["ok"])
        self.assertEqual(status_after["active_grants"], [])
        self.assertEqual(status_after["pending_grants"], [])

        after_grant = self._request_and_approve(paths=["apps/agent/after_reset.py"], conversation_id="conv-1")
        self.assertEqual(after_grant["status"], "active")
        self.assertTrue(
            self.engine.check_access(
                action="write", paths=["apps/agent/after_reset.py"], conversation_id="conv-1"
            )["allowed"]
        )

        # 空 paths 写校验 -> INVALID_PATH
        empty_path_res = self.engine.check_access(action="write", paths=[], conversation_id="conv-1")
        self.assertFalse(empty_path_res["allowed"])
        self.assertEqual(empty_path_res["code"], "INVALID_PATH")

        # 未知 action -> INVALID_ACTION
        unknown_act_res = self.engine.check_access(
            action="unknown_act", paths=["a.py"], conversation_id="conv-1"
        )
        self.assertFalse(unknown_act_res["allowed"])
        self.assertEqual(unknown_act_res["code"], "INVALID_ACTION")

        # maintenance_required=True 票据在维护态关闭时，普通路径与命令均返回 MAINTENANCE_REQUIRED
        self._write_override(True)
        self.engine.enable_maintenance(
            reason="maint-ticket-test",
            ttl=600,
            approved_by="human-tty",
            interactive_confirm=self._confirm_yes,
        )
        self._request_and_approve(
            scope="write",
            paths=["apps/a.py"],
            commands=["test"],
            maintenance_required=True,
            conversation_id="conv-maint",
        )
        self.assertTrue(
            self.engine.check_access(action="write", paths=["apps/a.py"], conversation_id="conv-maint")[
                "allowed"
            ]
        )

        self.engine.disable_maintenance(reason="close-maint", disabled_by="user")
        res_write_closed = self.engine.check_access(
            action="write", paths=["apps/a.py"], conversation_id="conv-maint"
        )
        self.assertFalse(res_write_closed["allowed"])
        self.assertEqual(res_write_closed["code"], "MAINTENANCE_REQUIRED")

        res_cmd_closed = self.engine.check_access(
            action="run_command", command_category="test", conversation_id="conv-maint"
        )
        self.assertFalse(res_cmd_closed["allowed"])
        self.assertEqual(res_cmd_closed["code"], "MAINTENANCE_REQUIRED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
