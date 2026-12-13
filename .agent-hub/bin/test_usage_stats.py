#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
.agent-hub/bin/usage_stats.py 单元测试（纯 Python 标准库 unittest，零外部依赖）
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import usage_stats  # noqa: E402


def _iso_utc(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_lines(path: Path, lines: list[str | dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = []
    for item in lines:
        if isinstance(item, dict):
            content.append(json.dumps(item, ensure_ascii=False))
        else:
            content.append(item)
    path.write_text("\n".join(content) + "\n", encoding="utf-8")


class UsageStatsTests(unittest.TestCase):
    def setUp(self) -> None:
        usage_stats.clear_cache()
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name)
        self.accounts_file = root / "accounts_v1.json"
        self.sessions_dir = root / "sessions"
        self.brain_dir = root / "brain"

        env = mock.patch.dict(os.environ, {
            "AGY_ACCOUNTS_FILE": str(self.accounts_file),
            "CODEX_SESSIONS_DIR": str(self.sessions_dir),
        })
        env.start()
        self.addCleanup(env.stop)
        runs_dir = mock.patch.object(usage_stats.hub, "RUNS_DIR", root / "runs")
        runs_dir.start()
        self.addCleanup(runs_dir.stop)

    def tearDown(self) -> None:
        usage_stats.clear_cache()

    def test_antigravity_transcript_5h_24h_summary(self) -> None:
        now_ts = 1796520000.0  # 固定基准时间（UTC）

        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp)

            # 会话 1：同时存在 transcript_full.jsonl 与 transcript.jsonl（只读 full，不重复统计）
            conv1_logs = brain / "conv-1" / ".system_generated" / "logs"
            full_path = conv1_logs / "transcript_full.jsonl"
            compact_path = conv1_logs / "transcript.jsonl"
            _write_lines(
                full_path,
                [
                    {
                        "created_at": _iso_utc(now_ts - 3600),
                        "model": "gemini-pro",
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "cache_read_tokens": 200,
                    },
                    {
                        "created_at": _iso_utc(now_ts - 10 * 3600),
                        "model": "gemini-pro",
                        "input_tokens": 300,
                        "output_tokens": 100,
                        "cache_read_tokens": 500,
                    },
                    {
                        "created_at": _iso_utc(now_ts - 2 * 3600),
                        "model": "gemini-flash",
                        "input_tokens": 40,
                        "output_tokens": 10,
                        "cache_read_tokens": 25,
                    },
                    {
                        "created_at": _iso_utc(now_ts - 25 * 3600),
                        "model": "gemini-pro",
                        "input_tokens": 9999,
                        "output_tokens": 9999,
                        "cache_read_tokens": 9999,
                    },
                    "{invalid json",
                    "[]",
                    "",
                    {"created_at": _iso_utc(now_ts - 60), "input_tokens": 10, "output_tokens": 10},
                    {"created_at": _iso_utc(now_ts - 60), "model": "gemini-pro", "input_tokens": -1, "output_tokens": 5},
                    {"created_at": "bad-timestamp", "model": "gemini-pro", "input_tokens": 10, "output_tokens": 5},
                ],
            )
            _write_lines(
                compact_path,
                [
                    {
                        "created_at": _iso_utc(now_ts - 600),
                        "model": "should-not-count",
                        "input_tokens": 8888,
                        "output_tokens": 8888,
                    }
                ],
            )
            os.utime(full_path, (now_ts - 60, now_ts - 60))
            os.utime(compact_path, (now_ts - 60, now_ts - 60))

            # 会话 2：仅 transcript.jsonl（回退读取），且缺少 cache_read_tokens
            conv2_compact = brain / "conv-2" / ".system_generated" / "logs" / "transcript.jsonl"
            _write_lines(
                conv2_compact,
                [
                    {
                        "created_at": _iso_utc(now_ts - 1800),
                        "model": "gemini-flash",
                        "input_tokens": 70,
                        "output_tokens": 30,
                    }
                ],
            )
            os.utime(conv2_compact, (now_ts - 100, now_ts - 100))

            # 会话 3：文件 mtime 早于 now - 24h，整文件跳过
            old_full = brain / "conv-3" / ".system_generated" / "logs" / "transcript_full.jsonl"
            _write_lines(
                old_full,
                [{"created_at": _iso_utc(now_ts - 60), "model": "gemini-pro", "input_tokens": 50000, "output_tokens": 50000}],
            )
            old_mtime = now_ts - 25 * 3600
            os.utime(old_full, (old_mtime, old_mtime))

            before_text = full_path.read_text(encoding="utf-8")
            with mock.patch.object(usage_stats.hub, "load_active_runs", return_value={"runs": []}):
                res = usage_stats.summarize_usage(now=now_ts, brain_dir=brain)
                res_missing = usage_stats.summarize_usage(now=now_ts, brain_dir=Path(tmp) / "missing")

            self.assertEqual(full_path.read_text(encoding="utf-8"), before_text)
            self.assertEqual(res["transcripts_scanned"], 2)
            agy = res["antigravity"]
            self.assertEqual(agy["tokens_5h"], 300)
            self.assertEqual(agy["tokens_24h"], 700)
            self.assertEqual(agy["cache_read_5h"], 225)
            self.assertEqual(agy["cache_read_24h"], 725)
            models_map = {m["model"]: m for m in agy["models"]}
            self.assertEqual(models_map["gemini-pro"], {"model": "gemini-pro", "tokens_5h": 150, "tokens_24h": 550})
            self.assertEqual(models_map["gemini-flash"], {"model": "gemini-flash", "tokens_5h": 150, "tokens_24h": 150})

            self.assertEqual(res_missing["transcripts_scanned"], 0)
            self.assertEqual(res_missing["antigravity"]["tokens_24h"], 0)
            self.assertEqual(res_missing["antigravity"]["models"], [])

    def test_codex_and_cursor_external_5h_24h_summary(self) -> None:
        now_ts = 1796520000.0
        fake_runs = {
            "updated_at": "2026-12-06 00:00:00",
            "runs": [
                {"agent": "codex", "started_ts": now_ts - 1800, "duration_seconds": 12.5, "tokens_used": 120},
                {
                    "agent": "codex",
                    "started_ts": now_ts - 8 * 3600,
                    "duration_seconds": 30.0,
                    "tokens_used": 90,
                    "token_breakdown": {"estimated": True},
                },
                {"agent": "codex", "started_ts": now_ts - 26 * 3600, "duration_seconds": 999.0, "tokens_used": 900},
                {
                    "agent": "cursor",
                    "started_at": _iso_utc(now_ts - 3600),
                    "duration": 5.5,
                    "tokens_used": 50,
                    "token_breakdown": {"estimated": False},
                },
                {"agent": "antigravity", "started_ts": now_ts - 100, "duration_seconds": 50.0},
                "not-a-dict",
                {"agent": "", "started_ts": now_ts - 100},
                {"agent": "claude", "started_at": "unparseable-time"},
            ],
        }

        with mock.patch.object(usage_stats.hub, "load_active_runs", return_value=fake_runs) as m_load:
            res = usage_stats.summarize_usage(now=now_ts, brain_dir=self.brain_dir)
            m_load.assert_called_once_with(limit=100000)

        self.assertEqual(
            res["external"],
            {
                "codex": {
                    "dispatch_5h": 1, "dispatch_24h": 2, "duration_seconds_24h": 42.5,
                    "tokens_5h": 120, "tokens_24h": 210, "tokens_estimated": True,
                },
                "cursor": {
                    "dispatch_5h": 1, "dispatch_24h": 1, "duration_seconds_24h": 5.5,
                    "tokens_5h": 50, "tokens_24h": 50, "tokens_estimated": False,
                },
            },
        )

        usage_stats.clear_cache()
        with mock.patch.object(usage_stats.hub, "load_active_runs", side_effect=RuntimeError("boom")):
            self.assertEqual(usage_stats.summarize_usage(now=now_ts, brain_dir=self.brain_dir)["external"], {})

        usage_stats.clear_cache()
        with mock.patch.object(usage_stats.hub, "load_active_runs", return_value={"runs": "invalid"}):
            self.assertEqual(usage_stats.summarize_usage(now=now_ts, brain_dir=self.brain_dir)["external"], {})

    def test_antigravity_and_codex_quota_snapshots(self) -> None:
        now_ts = 1796520000.0
        with mock.patch.object(usage_stats.hub, "load_active_runs", return_value={"runs": []}):
            missing = usage_stats.summarize_usage(now=now_ts, brain_dir=self.brain_dir)
            self.accounts_file.write_text("{invalid json", encoding="utf-8")
            _write_lines(self.sessions_dir / "rollout-corrupt.jsonl", ["{invalid json"])
            usage_stats.clear_cache()
            corrupt = usage_stats.summarize_usage(now=now_ts, brain_dir=self.brain_dir)
        for provider in ("antigravity", "codex"):
            self.assertIs(missing["quotas"][provider]["available"], False)
        self.assertEqual(corrupt["quotas"], missing["quotas"])

        email = "active@example.invalid"
        credential = "fake-credential-for-test"
        self.accounts_file.write_text(json.dumps({
            "activeAccountEmail": email,
            "accounts": {
                "inactive@example.invalid": {"tierName": "Inactive"},
                email: {
                    "email": email,
                    "credential": credential,
                    "tierName": "Pro",
                    "quotaSnapshot": {
                        "fetchedAtMs": 1796520000123,
                        "pools": [
                            {
                                "poolKey": "shared_gemini_main",
                                "buckets": [
                                    {"windowShort": "5h", "remainingFraction": 0.625, "resetAtMs": 1796523600987},
                                    {"windowShort": "7d", "remainingFraction": 0.8, "resetAtMs": 1796606400000},
                                ],
                            },
                            {"poolKey": "shared_3p_pool", "noPermission": True, "buckets": [
                                {"windowShort": "5h", "remainingFraction": 0.5},
                            ]},
                        ],
                    },
                },
            },
        }), encoding="utf-8-sig")

        rollout = self.sessions_dir / "2026" / "12" / "06" / "rollout-fixture.jsonl"
        _write_lines(rollout, [
            {"timestamp": _iso_utc(now_ts - 60), "payload": {"type": "token_count", "rate_limits": {"primary": {"used_percent": 99}}}},
            {
                "timestamp": _iso_utc(now_ts),
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {"used_percent": 12.5, "resets_at": 1796523600},
                        "secondary": {"used_percent": 40, "resets_at": 1796606400},
                        "plan_type": "plus",
                    },
                },
            },
            {"timestamp": _iso_utc(now_ts + 60), "payload": {"type": "message"}},
            "{invalid json",
        ])

        usage_stats.clear_cache()
        with mock.patch.object(usage_stats.hub, "load_active_runs", return_value={"runs": []}):
            result = usage_stats.summarize_usage(now=now_ts, brain_dir=self.brain_dir)

        self.assertEqual(result["quotas"]["antigravity"], {
            "available": True,
            "source": "context_meter",
            "plan_tier": "Pro",
            "updated_at": 1796520000,
            "pools": [{
                "pool_key": "shared_gemini_main",
                "label": "Gemini",
                "remaining_5h": 62.5,
                "remaining_7d": 80.0,
                "resets_at_5h": 1796523600,
                "resets_at_7d": 1796606400,
            }],
        })
        self.assertEqual(result["quotas"]["codex"], {
            "available": True,
            "source": "codex_sessions",
            "plan_tier": "plus",
            "updated_at": 1796520000,
            "remaining_5h": 87.5,
            "remaining_7d": 60.0,
            "resets_at_5h": 1796523600,
            "resets_at_7d": 1796606400,
        })
        serialized = json.dumps(result).lower()
        for private_text in ("email", "credential", email, credential, "inactive@example.invalid"):
            self.assertNotIn(private_text, serialized)

        reset_codex = usage_stats._read_codex_quota_snapshot(
            sessions_dir=self.sessions_dir, now=1796523601.0
        )
        self.assertEqual(reset_codex["remaining_5h"], 100.0)
        self.assertEqual(reset_codex["remaining_7d"], 60.0)

    def test_quota_guard_and_auto_degrade(self) -> None:
        import hub as hub_mod

        email = "active@example.invalid"
        self.accounts_file.write_text(json.dumps({
            "activeAccountEmail": email,
            "accounts": {
                email: {
                    "tierName": "Pro",
                    "quotaSnapshot": {
                        "fetchedAtMs": 1796520000123,
                        "pools": [
                            {"poolKey": "shared_gemini_main", "buckets": [{"windowShort": "5h", "remainingFraction": 0.62, "resetAtMs": 1796523600000}]},
                            {"poolKey": "shared_3p_pool", "buckets": [{"windowShort": "5h", "remainingFraction": 0.18, "resetAtMs": 1796523600000}]},
                        ],
                    },
                },
            },
        }), encoding="utf-8-sig")

        with mock.patch.object(usage_stats.hub, "load_active_runs", return_value={"runs": []}):
            result = usage_stats.summarize_usage(now=1796520000.0, brain_dir=self.brain_dir)

        self.assertEqual(usage_stats.extract_remaining_pct_5h(result["quotas"], agent="antigravity"), 18.0)
        self.assertEqual(usage_stats.build_quota_guard(result["quotas"], agent="antigravity"), {
            "mode": "official_5h_pct",
            "remaining_pct": 18.0,
            "warn_threshold_pct": 25,
            "critical_threshold_pct": 10,
            "triggered_level": "yellow",
        })
        self.assertEqual(usage_stats.triggered_level_from_remaining_pct(62.0), "green")
        self.assertEqual(usage_stats.triggered_level_from_remaining_pct(25.0), "yellow")
        self.assertEqual(usage_stats.triggered_level_from_remaining_pct(10.0), "red")
        self.assertEqual(usage_stats.triggered_level_from_remaining_pct(None), "green")

        with tempfile.TemporaryDirectory() as tmp:
            override_path = Path(tmp) / "local.override.json"
            override_path.write_text(json.dumps({
                "quota_levels": {"antigravity": "green"},
                "quota_thresholds": {"antigravity_5h_tokens": 6000000},
            }, ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(hub_mod, "LOCAL_OVERRIDE_PATH", override_path), mock.patch.object(
                hub_mod, "usage_stats", usage_stats
            ):
                hub_mod.clear_usage_cache()
                usage_stats.clear_cache()
                fake_summary = {
                    "antigravity": {"tokens_5h": 12_000_000, "tokens_24h": 12_000_000},
                    "quotas": {"antigravity": {"available": True, "pools": [{"pool_key": "main", "remaining_5h": 80.0}]}},
                }
                with mock.patch.object(hub_mod, "_get_usage_summary_cached", return_value=fake_summary):
                    info = hub_mod.get_auto_degrade_info("antigravity")
                    self.assertEqual(info["mode"], "official_5h_pct")
                    self.assertEqual(info["triggered_level"], "green")
                    self.assertFalse(info["over_threshold"])
                    self.assertEqual(hub_mod.get_quota_level("antigravity"), "green")

                    fake_summary["quotas"]["antigravity"]["pools"][0]["remaining_5h"] = 8.0
                    self.assertEqual(hub_mod.get_auto_degrade_info("antigravity")["triggered_level"], "red")
                    self.assertEqual(hub_mod.get_quota_level("antigravity"), "red")
                    self.assertTrue(hub_mod.get_quota_level_state("antigravity")["auto_downgraded"])

    def test_memory_cache_60s_and_clear_cache(self) -> None:
        now_ts = 1796520000.0
        mono_values = iter([100.0, 100.0, 120.0, 121.0, 121.0, 185.0, 185.0])

        with mock.patch.object(
            usage_stats.hub,
            "load_active_runs",
            return_value={"runs": [{"agent": "codex", "started_ts": now_ts - 60, "duration_seconds": 2.0}]},
        ) as m_load, mock.patch.object(
            usage_stats.time,
            "monotonic",
            side_effect=lambda: next(mono_values),
        ):
            first = usage_stats.summarize_usage(now=now_ts, brain_dir=self.brain_dir)
            first["external"]["codex"]["dispatch_5h"] = 999

            second = usage_stats.summarize_usage(now=now_ts, brain_dir=self.brain_dir)
            self.assertEqual(m_load.call_count, 1)
            self.assertEqual(second["external"]["codex"]["dispatch_5h"], 1)

            usage_stats.clear_cache()
            third = usage_stats.summarize_usage(now=now_ts, brain_dir=self.brain_dir)
            self.assertEqual(m_load.call_count, 2)
            self.assertEqual(third["external"]["codex"]["dispatch_5h"], 1)

            fourth = usage_stats.summarize_usage(now=now_ts, brain_dir=self.brain_dir)
            self.assertEqual(m_load.call_count, 3)
            self.assertEqual(fourth["external"]["codex"]["dispatch_5h"], 1)


if __name__ == "__main__":
    unittest.main()
