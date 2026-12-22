#!/usr/bin/env python3
"""Antigravity lifecycle hooks for .agent-hub multi-agent orchestration."""

from __future__ import annotations

import argparse
import datetime as dt
import inspect
import json
import math
import os
import re
import sys
import time
import uuid
from itertools import islice
from pathlib import Path
from typing import Any

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import grant_engine  # noqa: E402
import hook_policy  # noqa: E402
import hub  # noqa: E402

CACHE_TTL_SECONDS = 60.0
CACHE_FILE = hub.REPO_ROOT / ".agent-hub" / "runs" / ".hook_plan_cache.json"
AUDIT_LOG_FILE = hub.REPO_ROOT / ".agent-hub" / "runs" / ".hook_audit.log"
SUBAGENT_STATE_FILE = hub.REPO_ROOT / ".agent-hub" / "runs" / ".subagent_state.json"
SUBAGENT_PENDING_TTL_SECONDS = 120.0
SUBAGENT_STALE_SECONDS = 45.0
SUBAGENT_ROLE_TITLES = {
    "backend": "后端开发",
    "backend coder": "后端开发",
    "frontend": "前端开发",
    "frontend coder": "前端开发",
    "reviewer": "变更复核",
    "code reviewer": "变更复核",
    "tester": "单测验证",
    "test fixer": "修复单测",
    "tooling": "工具维护",
    "researcher": "资料调研",
    "subagent": "协同任务",
}
_PROMPT_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])((?:\.agent-hub|\.agents|apps|docs|infra|evals|data)[/\\][^\s\"'`<>()\[\]{}，。；：、,!?;]+)"
)
WRITE_TOOL_NAMES = {
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
    "create_file",
}
RUN_COMMAND_TOOL_NAMES = {"run_command", "run_shell_command", "execute_command", "bash", "shell"}
_HUB_DISPATCH_RE = re.compile(
    r"""^\s*&?\s*["']?(?:python[\d.]*|py)(?:\.exe)?["']?\s+(?:-[\w-]+\s+)*"""
    r"""(?:"[^"]*hub\.py"|'[^']*hub\.py'|[^"'\s]*hub\.py)\s+dispatch(?=\s|$)""",
    re.IGNORECASE,
)
_RULE_VERSION = r"v\d{4}-\d{2}-\d{2}(?:\.\d+)?"
_DESTRUCTIVE_GIT_RE = re.compile(
    r"""
    \bgit[ \t]+
    (?:(?:-[Cc][ \t]+(?:"[^"]*"|'[^']*'|[^\s;&|]+)|--git-dir(?:=(?:"[^"]*"|'[^']*'|[^\s;&|]+)|[ \t]+(?:"[^"]*"|'[^']*'|[^\s;&|]+))|--work-tree(?:=(?:"[^"]*"|'[^']*'|[^\s;&|]+)|[ \t]+(?:"[^"]*"|'[^']*'|[^\s;&|]+))|--no-pager)[ \t]+)*
    (?:
        reset(?:[ \t]+(?:"[^"]*"|'[^']*'|[^\s;&|]+))*?[ \t]+--hard
      | checkout[ \t]+--[ \t]+\.
      | restore[ \t]+(?:--worktree[ \t]+)?\.
      | clean(?:[ \t]+(?:"[^"]*"|'[^']*'|[^\s;&|]+))*?[ \t]+(?:--force|-[a-z]*f[a-z]*)
      | branch(?:[ \t]+(?:"[^"]*"|'[^']*'|[^\s;&|]+))*?[ \t]+(?-i:-D)
      | push(?:[ \t]+(?:"[^"]*"|'[^']*'|[^\s;&|]+))*?[ \t]+
        (?:--force(?:-with-lease(?:=(?:"[^"]*"|'[^']*'|[^\s;&|]*))?)?|-[a-z]*f[a-z]*|["']?\+[^\s;&|'"]+["']?)
    )(?=$|[\s;&|])
    """,
    re.IGNORECASE | re.VERBOSE,
)
_POWERSHELL_HERE_STRING_RE = re.compile(
    r"""@(?P<quote>['"])[ \t]*\r?\n.*?^(?P=quote)@""",
    re.MULTILINE | re.DOTALL,
)
_COMMANDER_WHITELIST_RES = (
    re.compile(
        r"^\s*(?:&\s*)?(?:python[\d.]*|py)(?:\.exe)?['\"]?(?:\s+-[\w-]+)*\s+['\"]?[^\s'\"]*hub\.py(?![\w.])",
        re.IGNORECASE,
    ),
    re.compile(
        r"^\s*(?:&\s*)?node(?:\.exe)?['\"]?\s+['\"]?[^\s'\"]*dev-control[/\\]manager\.cjs(?![\w.])",
        re.IGNORECASE,
    ),
)
_COMMANDER_VIOLATION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "数据库写操作",
        re.compile(
            r"\b(INSERT\s+INTO|UPDATE\s+[A-Za-z_][\w.]*\s+SET|DELETE\s+FROM|"
            r"DROP\s+(?:TABLE|DATABASE)|TRUNCATE\s+TABLE|ALTER\s+TABLE)\b|\.commit\s*\(",
            re.IGNORECASE,
        ),
    ),
)
LOCAL_OVERRIDE_FILE = hub.REPO_ROOT / ".agent-hub" / "local.override.json"
DEFAULT_QUOTA_TOOLS = ("antigravity", "cursor", "codex", "claude")
VALID_QUOTA_LEVELS = {"green", "yellow", "red"}
CONTEXT_WARN_PCT_TIERS = (70, 85, 95)
CONTEXT_WARN_HYSTERESIS_PCT = 5
CONTEXT_WARN_TIERS = (150_000, 220_000, 300_000)
CONTEXT_WARN_TOKENS = CONTEXT_WARN_TIERS[0]
CONTEXT_MAX_COMPACTIONS = 2
CTX_WARN_STATE_FILE = hub.REPO_ROOT / ".agent-hub" / "runs" / ".hook_ctx_warn_state.json"
CONFIG_FILES = (
    hub.REPO_ROOT / ".agent-hub" / "registry.json",
    hub.REPO_ROOT / ".agent-hub" / "routing.json",
    LOCAL_OVERRIDE_FILE,
)


def _config_fingerprint() -> dict[str, int]:
    """Return mtime_ns fingerprint for hub config files."""
    fp: dict[str, int] = {}
    for path in CONFIG_FILES:
        try:
            fp[path.name] = path.stat().st_mtime_ns
        except OSError:
            fp[path.name] = 0
    return fp


def get_cached_plan(host: str = "antigravity", force_refresh: bool = False) -> dict[str, Any]:
    """Load cached compute_plan result when valid, otherwise recompute and cache atomically."""
    fp = _config_fingerprint()
    now = time.time()

    if not force_refresh and CACHE_FILE.exists():
        try:
            cached = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("host") == host
                and cached.get("fingerprint") == fp
                and isinstance(cached.get("cached_at"), (int, float))
                and (now - float(cached["cached_at"])) < CACHE_TTL_SECONDS
                and isinstance(cached.get("plan"), dict)
            ):
                return cached["plan"]
        except Exception:
            pass

    plan = hub.compute_plan(host=host)
    payload = {
        "host": host,
        "cached_at": now,
        "fingerprint": fp,
        "plan": plan,
    }
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hub._save_json_atomic(CACHE_FILE, payload)
    except Exception:
        pass
    return plan


def _format_assignment_summary(plan: dict[str, Any]) -> str:
    """Format compact role routing summary."""
    parts: list[str] = []
    for role_id, info in (plan.get("assignments") or {}).items():
        assigned = info.get("assigned_to", "self")
        mode = "CLI" if info.get("execution_mode") == "dispatch_cli" else "子Agent并发"
        parts.append(f"{role_id}->{assigned}({mode})")
    return ", ".join(parts)


def _read_local_override() -> dict[str, Any]:
    """Read local.override.json safely; return empty dict on missing or invalid file."""
    try:
        if not LOCAL_OVERRIDE_FILE.exists():
            return {}
        data = json.loads(LOCAL_OVERRIDE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _parse_cooldown_until(raw_val: Any) -> float:
    """Parse cooldown timestamp via hub.parse_cooldown_until with local finite/ISO-8601 fallback."""
    if raw_val is None or isinstance(raw_val, bool):
        return 0.0

    parser = getattr(hub, "parse_cooldown_until", None)
    if callable(parser):
        try:
            parsed = parser(raw_val)
        except Exception:
            return 0.0
        if isinstance(parsed, bool):
            return 0.0
        try:
            val = float(parsed)
        except (TypeError, ValueError):
            return 0.0
        return val if math.isfinite(val) and val > 0 else 0.0

    if isinstance(raw_val, (int, float)):
        val = float(raw_val)
        return val if math.isfinite(val) and val > 0 else 0.0

    if not isinstance(raw_val, str):
        return 0.0

    text = raw_val.strip()
    if not text:
        return 0.0

    try:
        val = float(text)
        return val if math.isfinite(val) and val > 0 else 0.0
    except ValueError:
        pass

    try:
        iso_text = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
        parsed_dt = dt.datetime.fromisoformat(iso_text)
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=dt.datetime.now().astimezone().tzinfo)
        ts = parsed_dt.timestamp()
        return ts if math.isfinite(ts) and ts > 0 else 0.0
    except (ValueError, OverflowError, OSError):
        return 0.0


def _format_quota_summary(now: float | None = None, *, compact: bool = False) -> str:
    """Format compact quota level and cooldown summary from local.override.json."""
    current_ts = time.time() if now is None else float(now)
    override = _read_local_override()

    raw_levels = override.get("quota_levels")
    levels = raw_levels if isinstance(raw_levels, dict) else {}

    raw_cooldowns = override.get("cooldowns")
    cooldowns = raw_cooldowns if isinstance(raw_cooldowns, dict) else {}

    tools: list[str] = list(DEFAULT_QUOTA_TOOLS)
    if not compact:
        for mapping in (levels, cooldowns):
            for key in mapping:
                if isinstance(key, str) and key and key not in tools:
                    tools.append(key)

    parts: list[str] = []
    level_labels = {"green": "绿", "yellow": "黄", "red": "红"}
    for tool in tools:
        raw_level = levels.get(tool)
        manual = (
            raw_level.strip().lower()
            if isinstance(raw_level, str) and raw_level.strip().lower() in VALID_QUOTA_LEVELS
            else "green"
        )
        try:
            eff_raw = hub.get_quota_level(tool, override)
            effective = (
                eff_raw.strip().lower()
                if isinstance(eff_raw, str) and eff_raw.strip().lower() in VALID_QUOTA_LEVELS
                else manual
            )
        except Exception:
            effective = manual

        cd_epoch = _parse_cooldown_until(cooldowns.get(tool))
        cooling_down = math.isfinite(cd_epoch) and cd_epoch > current_ts
        if compact:
            cooldown = "冷却" if cooling_down else ""
            parts.append(f"{tool}{level_labels[effective]}{cooldown}")
            continue

        cd_suffix = ""
        if cooling_down:
            rem = max(1, int(cd_epoch - current_ts))
            rem_text = f"{(rem + 59) // 60}m" if rem >= 60 else f"{rem}s"
            cd_suffix = f"(冷却中,剩{rem_text})"

        if manual == "green" and effective == "yellow":
            parts.append(f"{tool}=yellow(自动降档){cd_suffix}")
        else:
            parts.append(f"{tool}={effective}{cd_suffix}")

    if compact:
        return "水位 " + " ".join(parts)
    return f"各工具当前水位: {', '.join(parts)}"


def _resolve_transcript_path(conv_id: str, brain_dir: Path | None = None) -> Path | None:
    """Resolve transcript_full.jsonl (fallback transcript.jsonl) for a conversation ID."""
    if not conv_id or not isinstance(conv_id, str):
        return None
    conv_id_clean = conv_id.strip()
    if not conv_id_clean:
        return None
    if brain_dir is not None:
        base_brain = Path(brain_dir)
    else:
        env_brain = str(os.environ.get("AGY_BRAIN_DIR") or "").strip()
        base_brain = (
            Path(env_brain)
            if env_brain
            else (Path.home() / ".gemini" / "antigravity" / "brain")
        )
    logs_dir = base_brain / conv_id_clean / ".system_generated" / "logs"
    transcript_path = logs_dir / "transcript_full.jsonl"
    if not transcript_path.exists():
        transcript_path = logs_dir / "transcript.jsonl"
    if not transcript_path.exists():
        return None
    return transcript_path


def _parse_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float, str)):
        return 0
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _count_conversation_compactions(conv_id: str, brain_dir: Path | None = None) -> int:
    """Count CHECKPOINT compaction records in conversation transcript."""
    try:
        transcript_path = _resolve_transcript_path(conv_id, brain_dir)
        if transcript_path is None or not transcript_path.exists():
            return 0
        count = 0
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"type": "CHECKPOINT"' in line or '"type":"CHECKPOINT"' in line:
                    count += 1
        return count
    except Exception:
        return 0


def _infer_model_context_window(model_name: str) -> int | None:
    """Infer model context window size in tokens, or None if unknown."""
    low = str(model_name or "").strip().lower()
    if not low:
        return None
    if any(k in low for k in ("gemini-4", "gemini-3", "gemini-2", "gemini-1.5")):
        return 1_000_000
    if "claude" in low:
        return 200_000
    if low.startswith(("gpt-", "o1", "o3", "o4")) or "codex" in low:
        return 200_000
    return None


def _get_conversation_context_info(conv_id: str, brain_dir: Path | None = None) -> tuple[int, int, str]:
    """Return (total_ctx_tokens, new_input_tokens, model_name) from conversation transcript."""
    try:
        transcript_path = _resolve_transcript_path(conv_id, brain_dir)
        if transcript_path is None:
            return (0, 0, "")

        with transcript_path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            file_size = fh.tell()
            if file_size <= 0:
                return (0, 0, "")
            start = max(0, file_size - 262144)
            fh.seek(start)
            if start > 0:
                fh.readline()
            tail_bytes = fh.read()

        last_model = ""
        for raw_line in reversed(tail_bytes.decode("utf-8", errors="replace").splitlines()):
            line = raw_line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue

            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            if not last_model:
                m_raw = rec.get("model") or msg.get("model")
                if isinstance(m_raw, str) and m_raw.strip():
                    last_model = m_raw.strip()

            usage = rec.get("usage") if isinstance(rec.get("usage"), dict) else (
                msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
            )

            inp = _parse_nonneg_int(
                usage.get("input_tokens")
                or usage.get("prompt_tokens")
                or rec.get("input_tokens")
                or rec.get("prompt_tokens")
                or 0
            )
            cache = _parse_nonneg_int(
                usage.get("cache_read_tokens")
                or rec.get("cache_read_tokens")
                or 0
            )
            if inp > 0 or cache > 0:
                return (inp + cache, inp, last_model)
        return (0, 0, last_model)
    except Exception:
        return (0, 0, "")


def _get_conversation_context_usage(conv_id: str, brain_dir: Path | None = None) -> tuple[int, int]:
    """Return (total_ctx_tokens, new_input_tokens) from conversation transcript."""
    total_ctx, inp, _ = _get_conversation_context_info(conv_id, brain_dir)
    return (total_ctx, inp)


def _get_conversation_context_tokens(conv_id: str, brain_dir: Path | None = None) -> int:
    """Compatibility wrapper returning total_ctx_tokens."""
    total_ctx, _ = _get_conversation_context_usage(conv_id, brain_dir)
    return total_ctx


def _load_ctx_warn_state() -> dict[str, int]:
    """Read per-conversation warned context tier map safely without failing the hook."""
    try:
        if not CTX_WARN_STATE_FILE.exists():
            return {}
        data = json.loads(CTX_WARN_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return {
            str(k): int(v)
            for k, v in data.items()
            if isinstance(k, str)
            and k
            and isinstance(v, int)
            and not isinstance(v, bool)
            and v >= 0
        }
    except Exception:
        return {}


def _save_ctx_warn_state(state: dict[str, int]) -> None:
    """Persist per-conversation warned context tier map atomically."""
    try:
        CTX_WARN_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hub._save_json_atomic(CTX_WARN_STATE_FILE, state)
    except Exception:
        pass


def _summarize_conversation_tokens(
    conv_id: str, brain_dir: Path | None = None
) -> tuple[int | None, dict[str, Any] | None]:
    """Stream-read conversation transcript and accumulate total input/output/cache tokens."""
    try:
        transcript_path = _resolve_transcript_path(conv_id, brain_dir)
        if transcript_path is None:
            return (None, None)

        in_tok = 0
        out_tok = 0
        cache_tok = 0
        last_model = ""
        found_usage = False

        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue

                msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
                usage = rec.get("usage") if isinstance(rec.get("usage"), dict) else (
                    msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                )

                model_raw = rec.get("model") or msg.get("model")
                if isinstance(model_raw, str) and model_raw.strip():
                    last_model = model_raw.strip()

                line_in = _parse_nonneg_int(
                    usage.get("input_tokens")
                    if usage.get("input_tokens") is not None
                    else (
                        usage.get("prompt_tokens")
                        if usage.get("prompt_tokens") is not None
                        else (
                            rec.get("input_tokens")
                            if rec.get("input_tokens") is not None
                            else rec.get("prompt_tokens")
                        )
                    )
                )
                line_out = _parse_nonneg_int(
                    usage.get("output_tokens")
                    if usage.get("output_tokens") is not None
                    else (
                        usage.get("completion_tokens")
                        if usage.get("completion_tokens") is not None
                        else (
                            rec.get("output_tokens")
                            if rec.get("output_tokens") is not None
                            else rec.get("completion_tokens")
                        )
                    )
                )
                line_cache = _parse_nonneg_int(
                    usage.get("cache_read_tokens")
                    if usage.get("cache_read_tokens") is not None
                    else rec.get("cache_read_tokens")
                )

                if line_in > 0 or line_out > 0 or line_cache > 0:
                    found_usage = True
                    in_tok += line_in
                    out_tok += line_out
                    cache_tok += line_cache

        if not found_usage:
            return (None, None)

        total = in_tok + out_tok
        return total, {
            "input": in_tok,
            "output": out_tok,
            "cache_read": cache_tok,
            "total": total,
            "model": last_model,
            "estimated": False,
            "source": "transcript",
        }
    except Exception:
        return (None, None)


def _format_external_first(enabled: bool) -> str:
    return f"省主控模式: external_first={'ON' if enabled else 'OFF'}"


def _format_concurrency_pool_rule(plan: dict[str, Any], external_first: bool) -> str:
    pool = plan.get("concurrency_pool")
    if not isinstance(pool, dict) or not pool:
        return ""

    external_pool = {aid: slots for aid, slots in pool.items() if aid != "antigravity"}
    ext_slots = sum(external_pool.values())
    host_slots = pool.get("antigravity", 0)
    total_slots = ext_slots + host_slots
    if total_slots <= 0:
        return ""

    details = [f"{aid}×{slots}" for aid, slots in external_pool.items()]
    if host_slots:
        details.append(f"antigravity×{host_slots}")
    summary = f"本机可用并发池共 {total_slots} 槽位（{', '.join(details)}）"
    if total_slots < 3:
        return f"{summary}：多模块任务按文件边界并发派发并显式传 --owned-files。"

    rule = (
        f"{summary}：大任务/多模块 Wave 按模块边界与实际体量动态拆片并发"
        f"（不生凑路数、不制造单路长尾）。并发 dispatch 必传 --owned-files。"
    )
    if external_first and ext_slots > 0 and host_slots:
        rule += (
            f"外部 CLI（共 {ext_slots} 槽）与反重力子 Agent（flash/flash_lite，共 {host_slots} 槽）"
            "按实时水位与任务性质灵活混排（通常外部 CLI 担大头、反重力协同分担 1-2 路，某方抖动随时切换）。"
        )
    return rule


def _global_rules_warning() -> str:
    try:
        project = (hub.REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    baseline = re.search(rf"GEMINI\.md\s+({_RULE_VERSION})", project)
    if not baseline:
        return ""
    expected = baseline.group(1)
    override = os.getenv("AGENT_HUB_GLOBAL_RULES_PATH", "").strip()
    path = Path(override) if override else Path.home() / ".gemini" / "GEMINI.md"
    try:
        with path.open(encoding="utf-8", errors="replace") as rules:
            match = re.search(_RULE_VERSION, "".join(islice(rules, 10)))
        actual = match.group() if match else "未标注版本"
    except FileNotFoundError:
        actual = "缺失"
    except OSError:
        actual = "无法读取"
    if actual == expected:
        return ""
    return f"[全局规则漂移] 本机 GEMINI.md ({actual}) 与项目基线 {expected} 不一致，请先同步再改业务代码。"


def handle_session_start(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle SessionStart: refresh routing plan and inject compact orchestration context."""
    if _is_subagent(payload):
        _bind_subagent_on_session_start(payload)

    plan = get_cached_plan(host="antigravity", force_refresh=True)
    machine = plan.get("machine_label", "unknown")
    online_cli = plan.get("online_cli_workers") or []
    cli_text = ", ".join(online_cli) if online_cli else "无"
    external_first = bool(_read_local_override().get("external_first", True))

    lines = [
        f"[.agent-hub 状态 | 机器: {machine} | 在线工具: {cli_text} | 省主控: {'ON' if external_first else 'OFF'}]",
        f"角色路由: {_format_assignment_summary(plan) or '无'}",
        _format_quota_summary(compact=True),
    ]
    pool = plan.get("concurrency_pool")
    if isinstance(pool, dict) and pool:
        details = [f"{aid}×{slots}" for aid, slots in pool.items() if slots]
        total_slots = sum(int(s) for s in pool.values() if isinstance(s, (int, float)) and s > 0)
        if total_slots > 0:
            lines.append(f"并发池: 共 {total_slots} 槽位（{', '.join(details)}），并发派单必传 --owned-files")
    lines.append("权威入口: 流程与红线以 GEMINI.md 与 AGENTS.md 为准；进入档位3/调Codex/长脚本/UI/重启前必读 docs/agent_playbook.md")
    if warning := _global_rules_warning():
        lines.append(warning)
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "\n".join(lines),
                }
            }
        ]
    }


def _to_repo_relative_posix(raw_path: str) -> str | None:
    """Convert raw file path to repo-relative POSIX path, or None if outside REPO_ROOT."""
    if not raw_path or not isinstance(raw_path, str):
        return None
    try:
        repo_root = hub.REPO_ROOT.resolve()
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = (repo_root / candidate).resolve()
        else:
            candidate = candidate.resolve()

        repo_str = os.path.normcase(str(repo_root))
        cand_str = os.path.normcase(str(candidate))
        if cand_str == repo_str:
            return "."
        prefix = repo_str.rstrip("\\/") + os.sep
        if not cand_str.startswith(prefix):
            return None
        rel = os.path.relpath(str(candidate), str(repo_root))
        return Path(rel).as_posix()
    except Exception:
        return None


def _append_audit(event: str, detail: dict[str, Any]) -> None:
    """Append compact JSON audit line without ever failing the hook."""
    try:
        AUDIT_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": round(time.time(), 3), "event": event, **detail}
        with AUDIT_LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _is_subagent(payload: dict[str, Any]) -> bool:
    """Return True when the current hook invocation belongs to a child subagent."""
    conv_id = str(payload.get("conversationId") or "").strip()
    root_id = str(payload.get("rootConversationId") or "").strip()
    if conv_id and root_id:
        return conv_id != root_id
    return False


def _load_subagent_state() -> dict[str, Any]:
    """Read subagent pending/bindings state safely without ever failing the hook."""
    default: dict[str, Any] = {"pending": [], "bindings": {}}
    try:
        if not SUBAGENT_STATE_FILE.exists():
            return default
        data = json.loads(SUBAGENT_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default
        pending = data.get("pending")
        bindings = data.get("bindings")
        return {
            "pending": [p for p in pending if isinstance(p, dict)] if isinstance(pending, list) else [],
            "bindings": {
                str(k): str(v)
                for k, v in bindings.items()
                if isinstance(k, str) and k and isinstance(v, str) and v
            }
            if isinstance(bindings, dict)
            else {},
        }
    except Exception:
        return default


def _save_subagent_state(state: dict[str, Any]) -> None:
    """Persist subagent state atomically and silently ignore any I/O errors."""
    try:
        SUBAGENT_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hub._save_json_atomic(SUBAGENT_STATE_FILE, state)
    except Exception:
        pass


def _call_hub_recorder(func_name: str, *args: Any, **kwargs: Any) -> Any:
    """Safely invoke optional subagent tracking helpers on hub without failing hooks."""
    try:
        fn = getattr(hub, func_name, None)
        if not callable(fn):
            return None
        if kwargs:
            try:
                sig = inspect.signature(fn)
                has_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
                if not has_var_kw:
                    kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
            except (TypeError, ValueError):
                pass
        return fn(*args, **kwargs)
    except Exception:
        return None


def _extract_owned_files_from_prompt(prompt: str, limit: int = 8) -> list[str]:
    """Extract deduplicated repo-relative paths from a subagent prompt."""
    if not prompt or not isinstance(prompt, str):
        return []
    found: list[str] = []
    seen: set[str] = set()
    for raw in _PROMPT_PATH_RE.findall(prompt):
        cleaned = raw.replace("\\", "/").rstrip(".,:;")
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        found.append(cleaned)
        if len(found) >= limit:
            break
    return found


def _bind_subagent_on_session_start(payload: dict[str, Any]) -> None:
    """Bind earliest unexpired pending subagent run to conversationId, or create fallback record."""
    conv_id = str(payload.get("conversationId") or "").strip()
    if not conv_id:
        return

    state = _load_subagent_state()
    bindings: dict[str, str] = state["bindings"]
    if bindings.get(conv_id):
        return

    now = time.time()
    fresh_pending: list[dict[str, Any]] = []
    for item in state["pending"]:
        run_id = str(item.get("run_id") or "").strip()
        try:
            started_ts = float(item.get("started_ts") or 0.0)
        except (TypeError, ValueError):
            started_ts = 0.0
        if run_id and started_ts > 0 and (now - started_ts) <= SUBAGENT_PENDING_TTL_SECONDS:
            fresh_pending.append({**item, "run_id": run_id, "started_ts": started_ts})

    fresh_pending.sort(key=lambda item: float(item["started_ts"]))
    if fresh_pending:
        matched = fresh_pending.pop(0)
        bindings[conv_id] = matched["run_id"]
        _save_subagent_state({"pending": fresh_pending, "bindings": bindings})
        return

    fallback_run_id = f"subagent:{conv_id}"
    model_name = str(payload.get("modelName") or payload.get("model") or "inherit").strip() or "inherit"
    bindings[conv_id] = fallback_run_id
    _save_subagent_state({"pending": [], "bindings": bindings})
    _call_hub_recorder(
        "record_subagent_start",
        run_id=fallback_run_id,
        role=SUBAGENT_ROLE_TITLES["subagent"],
        model=model_name,
        owned_files=[],
    )


def _lookup_subagent_run_id(conv_id: str) -> str:
    """Look up bound subagent run_id for a conversationId."""
    if not conv_id:
        return ""
    state = _load_subagent_state()
    return str(state["bindings"].get(conv_id) or "").strip()


def _extract_subagent_title(role: str, prompt: str) -> tuple[str, str]:
    title, detail = hub._summarize_subagent_task(prompt)
    if hub._is_specific_subagent_title(role):
        return role, detail
    return title or SUBAGENT_ROLE_TITLES["subagent"], detail


def _record_invoke_subagent(payload: dict[str, Any], tool_call: dict[str, Any]) -> None:
    """Record subagent spawn from PreToolUse(invoke_subagent) and queue pending binding."""
    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        args = {}
    role = str(args.get("Role") or args.get("role") or "subagent").strip() or "subagent"
    model = str(args.get("Model") or args.get("model") or "inherit").strip() or "inherit"
    prompt = str(args.get("Prompt") or args.get("prompt") or "")
    title, detail = _extract_subagent_title(role, prompt)
    owned_files = _extract_owned_files_from_prompt(prompt, limit=8)

    tool_call_id = str(
        tool_call.get("id")
        or tool_call.get("toolCallId")
        or payload.get("toolCallId")
        or ""
    ).strip()
    run_id = f"subagent:{tool_call_id or uuid.uuid4().hex[:12]}"
    started_ts = time.time()

    _call_hub_recorder(
        "record_subagent_start",
        run_id=run_id,
        role=title,
        model=model,
        owned_files=owned_files,
        prompt_preview=detail,
    )

    state = _load_subagent_state()
    fresh_pending = [
        item
        for item in state["pending"]
        if (started_ts - float(item.get("started_ts") or 0.0)) <= SUBAGENT_PENDING_TTL_SECONDS
    ]
    fresh_pending.append(
        {
            "run_id": run_id,
            "role": role,
            "model": model,
            "started_ts": started_ts,
        }
    )
    _save_subagent_state({"pending": fresh_pending, "bindings": state["bindings"]})
    _append_audit(
        "PreToolUse",
        {
            "tool": "invoke_subagent",
            "run_id": run_id,
            "role": role,
            "model": model,
            "decision": "allow",
        },
    )


def _split_unquoted_segments(command_line: str) -> list[str]:
    """Split a command line on unquoted `;`, newlines, `&&` and `||`, keeping quoted text intact."""
    command_line = _POWERSHELL_HERE_STRING_RE.sub("''", command_line)
    segments: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    n = len(command_line)
    while i < n:
        ch = command_line[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in (";", "\n", "\r"):
            segments.append("".join(buf))
            buf = []
            i += 1
            continue
        if command_line[i : i + 2] in ("&&", "||"):
            segments.append("".join(buf))
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1
    segments.append("".join(buf))
    return [s for s in segments if s.strip()]


def _classify_commander_command_violation(command_line: str) -> str | None:
    """Return Chinese violation category for a commander-session shell command, or None if allowed."""
    if not command_line or not isinstance(command_line, str):
        return None
    segments = _split_unquoted_segments(command_line)
    for segment in segments:
        if _HUB_DISPATCH_RE.match(segment) or any(
            rule.match(segment) for rule in _COMMANDER_WHITELIST_RES
        ):
            continue
        for category, pattern in _COMMANDER_VIOLATION_RULES:
            if pattern.search(segment):
                return category
    return None


def _load_registry_agents() -> dict[str, Any] | None:
    """Load agent definitions from registry.json, returning None on read/parse failure."""
    try:
        path = hub.REPO_ROOT / ".agent-hub" / "registry.json"
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return None
        agents = data.get("agents") or {}
        return agents if isinstance(agents, dict) else {}
    except (OSError, ValueError, AttributeError):
        return None


def _resolve_dispatch_agent(agent: str, role: str, plan: dict[str, Any]) -> str:
    """Normalize explicit agent or resolve assigned agent for role from cached plan."""
    norm_agent = str(agent or "").strip().lower()
    if norm_agent:
        return norm_agent
    norm_role = str(role or "").strip().lower()
    if not norm_role or not isinstance(plan, dict):
        return ""
    assignments = plan.get("assignments")
    if not isinstance(assignments, dict):
        return ""
    entry = assignments.get(norm_role)
    if entry is None:
        for key, val in assignments.items():
            if str(key or "").strip().lower() == norm_role:
                entry = val
                break
    if isinstance(entry, dict):
        return str(entry.get("assigned_to") or "").strip().lower()
    return ""


def _available_peers(agent: str, role: str, plan: dict[str, Any] | None = None) -> list[str]:
    norm_role = str(role or "").strip().lower()
    if not norm_role:
        return []
    try:
        override = _read_local_override()
        if plan is None:
            plan = get_cached_plan()
        norm_agent = _resolve_dispatch_agent(agent, norm_role, plan)
        if not norm_agent:
            return []
        online_workers = plan.get("online_cli_workers") or []
        pool = plan.get("concurrency_pool") if isinstance(plan.get("concurrency_pool"), dict) else {}
        cooldowns = override.get("cooldowns") or {}
        now = time.time()
        running_counts: dict[str, int] = {}
        for run in hub._read_active_runs_raw().get("runs") or []:
            worker = str(run.get("agent") or "").strip().lower()
            if (worker and worker != "antigravity" and run.get("status") == "running"
                    and hub._lease_is_live(run, now)):
                running_counts[worker] = running_counts.get(worker, 0) + 1
        if not isinstance(online_workers, (list, tuple, set)):
            return []
    except Exception:
        return []

    registry = _load_registry_agents()
    if registry is None:
        return []

    disabled_set = {str(x).strip().lower() for x in (override.get("disabled_agents") or []) if x}
    peers = []
    for other in online_workers:
        try:
            other_norm = str(other or "").strip().lower()
            if not other_norm or other_norm in (norm_agent, "antigravity") or other_norm in disabled_set:
                continue
            if hub.get_quota_level(other_norm, override) != "green" or _parse_cooldown_until(cooldowns.get(other_norm)) > now:
                continue
            raw_limit = pool.get(other_norm)
            if raw_limit is None:
                continue
            limit = int(raw_limit)
            if limit <= 0 or running_counts.get(other_norm, 0) >= limit:
                continue
            capabilities = (override.get("agent_capabilities_overrides") or {}).get(other_norm)
            if capabilities is None:
                capabilities = (registry.get(other_norm) or {}).get("capabilities")
            if not isinstance(capabilities, (list, tuple, set)):
                continue
            if norm_role not in {str(c).strip().lower() for c in capabilities}:
                continue
            peers.append(other_norm)
        except Exception:
            continue
    return peers


def _dispatch_reminders(command: str) -> list[str]:
    reminders: list[str] = []
    for segment in _split_unquoted_segments(command):
        match = _HUB_DISPATCH_RE.match(segment)
        if not match:
            continue
        # Keep quoted paths and option values together without interpreting Windows backslashes.
        tokens = re.findall(r"""(?:[^\s"']|"[^"]*"|'[^']*')+""", segment[match.end():])
        files: set[str] = set()
        agent = role = ""
        for index, token in enumerate(tokens):
            flag, equals, value = token.partition("=")
            if flag not in {"--owned-files", "--agent", "--role"}:
                continue
            if not equals:
                value = tokens[index + 1] if index + 1 < len(tokens) else ""
                if value.startswith("--"):
                    continue
            value = re.sub(r"""(["'])(.*?)\1""", r"\2", value).strip()
            if flag == "--owned-files":
                files.update(path.strip().replace("\\", "/") for path in value.split(",") if path.strip())
            elif flag == "--agent":
                agent = value
            else:
                role = value
        if not files:
            reminders.append("并发派单缺少 --owned-files，请补齐独占文件清单以防撞车。")
        if len(files) > 3:
            reminders.append("单路负责超过 3 个文件，建议按文件边界拆细并行。")
        try:
            plan = get_cached_plan()
        except Exception:
            plan = {}
        effective_agent = _resolve_dispatch_agent(agent, role, plan)
        peers = _available_peers(effective_agent, role, plan=plan)
        if len(files) == 3 and peers:
            reminders.append("单路已打包 3 个文件且仍有空闲并发槽位，若无强耦合建议拆细并行。")
        for other in peers:
            reminders.append(f'{other} 在线且有可用槽位，独立任务可与 {effective_agent or "当前执行体"} 混派，避免槽位空置。')
    return list(dict.fromkeys(reminders))


def _get_grant_engine() -> grant_engine.GrantEngine:
    """Return GrantEngine bound to current repository root."""
    return grant_engine.GrantEngine(hub.REPO_ROOT)


def handle_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle PreToolUse: enforce default-readonly grant lock, path/command policy, and leases."""
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "").strip().lower()
    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        args = {}

    is_subagent = _is_subagent(payload)
    root_conv_id = str(payload.get("rootConversationId") or payload.get("conversationId") or "").strip() or None
    engine = _get_grant_engine()
    policy_res = hook_policy.evaluate_pre_tool_use(
        tool_name,
        args,
        engine=engine,
        conversation_id=root_conv_id,
        is_subagent=is_subagent,
    )
    decision = str(policy_res.get("decision") or "deny")

    if decision in {"deny", "force_ask"}:
        _append_audit(
            "PreToolUse",
            {
                "tool": tool_name or "unknown",
                "code": policy_res.get("code", ""),
                "is_subagent": is_subagent,
                "decision": decision,
            },
        )
        return {"decision": decision, "reason": str(policy_res.get("reason") or "[.agent-hub 硬门禁] 操作被拦截。")}

    if tool_name in RUN_COMMAND_TOOL_NAMES:
        cmd = str(args.get("CommandLine") or args.get("command") or args.get("cmd") or "")
        reminders = _dispatch_reminders(cmd)
        if not is_subagent and _DESTRUCTIVE_GIT_RE.search(cmd):
            reminders.append(
                "破坏性 Git 操作提醒：执行前请确认已向用户列出全部受影响的未提交文件清单，并优先做可恢复备份（如 git stash -u）。"
            )
        if reminders:
            return {"decision": "allow", "reason": " ".join(reminders)}
        return {"decision": "allow"}

    if decision == "delegate_subagent" or tool_name == "invoke_subagent":
        role = str(args.get("Role") or args.get("role") or "subagent").strip() or "subagent"
        type_name = str(args.get("TypeName") or args.get("typeName") or "").strip().lower()
        if type_name in ("research", "browser"):
            _record_invoke_subagent(payload, tool_call)
            return {"decision": "allow"}

        override = _read_local_override()
        try:
            raw_agy_level = hub.get_quota_level("antigravity", override)
            agy_level = (
                raw_agy_level.strip().lower()
                if isinstance(raw_agy_level, str)
                and raw_agy_level.strip().lower() in VALID_QUOTA_LEVELS
                else "green"
            )
        except Exception:
            agy_level = "green"

        disabled = "antigravity" in (override.get("disabled_agents") or [])
        if agy_level == "red" or disabled:
            state = "已禁用" if disabled else "水位为 red"
            _append_audit("PreToolUse", {
                "tool": tool_name, "role": role, "quota_level": agy_level,
                "disabled": disabled, "decision": "deny",
            })
            return {
                "decision": "deny",
                "reason": f"[.agent-hub 子 Agent 门禁] 当前 antigravity {state}，请将编码任务派给可用外部 CLI。",
            }

        _record_invoke_subagent(payload, tool_call)
        return {"decision": "allow"}

    if tool_name not in WRITE_TOOL_NAMES:
        return {"decision": "allow"}

    rel_path = str(policy_res.get("rel_path") or "")
    if not rel_path:
        raw_path = hook_policy.extract_write_path(args)
        rel_path = _to_repo_relative_posix(str(raw_path)) or ""

    conv_id = str(payload.get("conversationId") or "").strip()
    self_run_id = _lookup_subagent_run_id(conv_id) if is_subagent and conv_id else ""

    if rel_path:
        now = time.time()
        with hub._active_runs_file_lock():
            runs = hub._read_active_runs_raw()["runs"]
        for run in runs:
            run_id = str(run.get("run_id") or "")
            if run_id == self_run_id or run_id.startswith("subagent:"):
                continue
            if (
                run.get("status") == "running"
                and run.get("agent") and run["agent"] != "antigravity"
                and hub._lease_is_live(run, now)
                and hub._files_overlap([rel_path], hub._run_lock_scope(run))
            ):
                _append_audit("PreToolUse", {
                    "tool": tool_name, "path": rel_path, "run_id": run_id, "decision": "deny",
                })
                return {
                    "decision": "deny",
                    "reason": f"[.agent-hub 文件租约] `{rel_path}` 被任务 {run_id} 占用，请查看 8200 看板。",
                }

    if is_subagent and self_run_id and rel_path:
        _call_hub_recorder("record_subagent_file", self_run_id, rel_path)

    _append_audit(
        "PreToolUse",
        {
            "tool": tool_name or "unknown",
            "path": rel_path,
            "is_subagent": is_subagent,
            "decision": "allow",
        },
    )
    return {"decision": "allow"}


def _revoke_conversation_grants(
    engine: grant_engine.GrantEngine,
    root_conv_id: str | None,
    reason: str,
) -> tuple[list[str], str, str]:
    """Revoke active grants scoped strictly to root_conv_id; skip if conversation_id missing."""
    if not root_conv_id:
        return ([], "", "missing_conversation_id")
    revoked_ids: list[str] = []
    try:
        st = engine.get_status()
        for g in st.get("active_grants") or []:
            if g.get("conversation_id") == root_conv_id:
                r = engine.revoke_grant(
                    grant_id=g["grant_id"],
                    reason=reason,
                    revoked_by="hook-post-tool-use",
                )
                revoked_ids.extend(r.get("revoked_ids") or [])
        return (revoked_ids, "", "")
    except Exception as exc:
        return (revoked_ids, str(exc), "")


def handle_post_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle PostToolUse: defense-in-depth revocation scoped to current conversation."""
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "").strip().lower()
    if tool_name not in WRITE_TOOL_NAMES and tool_name not in RUN_COMMAND_TOOL_NAMES:
        return {}

    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        return {}
    root_conv_id = str(payload.get("rootConversationId") or payload.get("conversationId") or "").strip() or None
    engine = _get_grant_engine()

    if tool_name in WRITE_TOOL_NAMES:
        raw_path = hook_policy.extract_write_path(args)
        if not raw_path:
            return {}
        res = hook_policy.check_write_path_and_grant(engine, raw_path, conversation_id=root_conv_id)
        if res.get("decision") != "allow":
            revoked_ids, revoke_error, skipped = _revoke_conversation_grants(
                engine, root_conv_id, f"PostToolUse 检测到越界写入自动吊销: {res.get('code')}"
            )
            _append_audit(
                "PostToolUse",
                {
                    "tool": tool_name,
                    "path": raw_path,
                    "code": res.get("code"),
                    "conversation_id": root_conv_id,
                    "revoked_ids": revoked_ids,
                    "revoke_error": revoke_error,
                    "revoke_skipped": skipped,
                },
            )
        return {}

    # 命令事后审计（Bug 2 修复）：仅命中 hard_deny 时按当前会话吊销票据，不再误伤正常或分类命令。
    cmd = str(args.get("CommandLine") or args.get("command") or args.get("cmd") or "").strip()
    if not cmd:
        return {}
    classified = hook_policy.classify_command(cmd, engine.repo_root, anchor_dir=engine.anchor_dir)
    tier = classified.get("tier")
    if tier == "hard_deny":
        violated_code = str(classified.get("code") or "HARD_DENY")
        revoked_ids, revoke_error, skipped = _revoke_conversation_grants(
            engine, root_conv_id, f"PostToolUse 检测到越界命令自动吊销: {violated_code}"
        )
        _append_audit(
            "PostToolUse",
            {
                "tool": tool_name,
                "code": violated_code,
                "tier": tier,
                "conversation_id": root_conv_id,
                "revoked_ids": revoked_ids,
                "revoke_error": revoke_error,
                "revoke_skipped": skipped,
            },
        )
    return {}


def _heal_subagent_runs(heartbeat_run_id: str = "") -> None:
    """Close abandoned subagent records without touching external CLI leases."""
    if not hub.ACTIVE_RUNS_PATH.exists():
        return
    now = time.time()
    with hub._active_runs_file_lock():
        state = hub._read_active_runs_raw()
        changed = False
        for run in state["runs"]:
            run_id = str(run.get("run_id") or "")
            if not run_id.startswith("subagent:") or run.get("status") not in {"running", "waiting_lock"}:
                continue
            started = _parse_cooldown_until(run.get("started_ts"))
            last_activity = max(started, _parse_cooldown_until(run.get("last_activity_ts")))
            log_file = run.get("log_file")
            if log_file:
                try:
                    last_activity = max(last_activity, (hub.RUNS_DIR / Path(log_file).name).stat().st_mtime)
                except OSError:
                    pass
            finished_at = run.get("finished_at")
            finished_ts = _parse_cooldown_until(run.get("finished_ts"))
            if not (finished_at or finished_ts) and run_id == heartbeat_run_id:
                run["last_activity_ts"] = now
            elif finished_at or finished_ts or (last_activity and now - last_activity > SUBAGENT_STALE_SECONDS):
                end = finished_ts or _parse_cooldown_until(finished_at) or now
                run["status"] = "done"
                run["finished_at"] = finished_at or dt.datetime.fromtimestamp(end).strftime("%Y-%m-%d %H:%M:%S")
                if run.get("duration_seconds") is None and started:
                    run["duration_seconds"] = round(max(0.0, end - started), 2)
            else:
                continue
            changed = True
        if changed:
            hub._write_active_runs_state(state["runs"], plan_id=state.get("plan_id"))


def handle_pre_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle PreInvocation: refresh subagent activity and inject a two-line reminder."""
    try:
        invocation_num = int(payload.get("invocationNum") or 0)
    except (TypeError, ValueError):
        invocation_num = 0
    try:
        initial_steps = int(payload.get("initialNumSteps") or 0)
    except (TypeError, ValueError):
        initial_steps = 0

    should_nudge = (invocation_num == 1 and initial_steps >= 12) or (
        invocation_num > 0 and invocation_num % 12 == 0
    )
    is_sub = _is_subagent(payload)
    conv_id = str(payload.get("conversationId") or "").strip()
    _heal_subagent_runs(_lookup_subagent_run_id(conv_id) if is_sub else "")
    should_warn_ctx = False
    ctx_tokens = 0
    new_input = 0
    model_name = ""
    usage_pct = 0.0
    current_tier = 0
    # 按当前模型上下文窗口百分比（70%/85%/95% + 5% 迟滞防抖）触发轻量膨胀预警。
    if not is_sub and conv_id:
        ctx_tokens, new_input, model_name = _get_conversation_context_info(conv_id)
        window = _infer_model_context_window(model_name)
        if ctx_tokens > 0 and window and window > 0:
            usage_pct = (ctx_tokens * 100.0) / window
            current_tier = max((t for t in CONTEXT_WARN_PCT_TIERS if usage_pct >= t), default=0)
            warn_state = _load_ctx_warn_state()
            last_tier = warn_state.get(conv_id, 0)
            if last_tier > 100:
                # 兼容迁移旧版绝对 Token 档位记录
                last_tier = 0
                warn_state.pop(conv_id, None)
                _save_ctx_warn_state(warn_state)
            if last_tier > 0 and usage_pct <= (last_tier - CONTEXT_WARN_HYSTERESIS_PCT):
                warn_state[conv_id] = current_tier
                _save_ctx_warn_state(warn_state)
                should_warn_ctx = False
            elif current_tier > last_tier:
                should_warn_ctx = True
                warn_state[conv_id] = current_tier
                _save_ctx_warn_state(warn_state)
            else:
                should_warn_ctx = False

    if not should_nudge and not should_warn_ctx:
        return {}

    lines: list[str] = []
    if should_nudge:
        lines.append(_format_quota_summary(compact=True))
        lines.append(
            "红线锚点：未获授权主控与子任务一律禁写，已批范围内执行，越界或返工重确认；方案与交付双审按主规则执行；实际模型据实填，结算耗时实测，未知注明原因；按需重启并真机实测，严禁虚报；给用户只讲中文人话。"
        )
    if should_warn_ctx:
        pct_text = f"{usage_pct:.1f}%"
        if current_tier >= 95:
            lines.append(
                f"[.agent-hub 上下文膨胀预警] 当前会话上下文占用已达 {pct_text}（{ctx_tokens // 1000}K，触发 {current_tier}% 高危档位），强烈建议回复「交接」或开新会话。"
            )
        elif current_tier >= 85:
            lines.append(
                f"[.agent-hub 上下文膨胀预警] 当前会话上下文占用已达 {pct_text}（{ctx_tokens // 1000}K，触发 {current_tier}% 档位），建议择机执行 /compact 压缩上下文。"
            )
        else:
            lines.append(
                f"[.agent-hub 上下文膨胀预警] 当前会话上下文占用已达 {pct_text}（{ctx_tokens // 1000}K，触发 {current_tier}% 轻提醒档位），可继续正常开发，必要时再 /compact。"
            )
    return {"injectSteps": [{"systemMessage": {"systemMessage": "\n".join(lines)}}]}


def handle_stop(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle Stop: finalize subagent; main session Stop no longer auto-disables maintenance."""
    # 主会话 Stop 每轮结束都会触发，因此不再自动关闭维护态，统一交由 TTL 到期或手动 disable 控制。
    if not _is_subagent(payload):
        return {}

    conv_id = str(payload.get("conversationId") or "").strip()
    if not conv_id:
        return {}

    state = _load_subagent_state()
    bindings: dict[str, str] = state["bindings"]
    run_id = str(bindings.pop(conv_id, "") or "").strip()
    if not run_id:
        return {}

    _save_subagent_state({"pending": state["pending"], "bindings": bindings})

    err = payload.get("error")
    term_reason = str(payload.get("terminationReason") or "").strip().upper()
    status = "failed" if (bool(err) or term_reason == "ERROR") else "done"
    stop_kwargs: dict[str, Any] = {"run_id": run_id, "status": status}
    if err:
        stop_kwargs["error"] = str(err)
    tokens_used, token_breakdown = _summarize_conversation_tokens(conv_id)
    if tokens_used is not None:
        stop_kwargs["tokens_used"] = tokens_used
    if token_breakdown is not None:
        stop_kwargs["token_breakdown"] = token_breakdown
    _call_hub_recorder("record_subagent_stop", **stop_kwargs)
    return {}


def dispatch_event(event_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Route hook event to handler."""
    if event_name == "SessionStart":
        return handle_session_start(payload)
    if event_name == "PreToolUse":
        return handle_pre_tool_use(payload)
    if event_name == "PostToolUse":
        return handle_post_tool_use(payload)
    if event_name == "PreInvocation":
        return handle_pre_invocation(payload)
    if event_name in {"Stop", "SessionEnd"}:
        result = handle_stop(payload)
        _heal_subagent_runs()
        return result
    return {}


def main() -> int:
    parser = argparse.ArgumentParser(description="Antigravity .agent-hub lifecycle hook")
    parser.add_argument("--event", default="", help="Fallback hook event name")
    args, _ = parser.parse_known_args()

    event_name = args.event
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        raw_stdin = sys.stdin.read() if sys.stdin else ""
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        event_name = str(payload.get("hookEventName") or args.event or "")
        result = dispatch_event(event_name, payload)
    except Exception as exc:
        result = (
            {"decision": "deny", "reason": f"[.agent-hub 硬门禁] 钩子内部异常，已按默认拒绝拦截: {exc}"}
            if event_name == "PreToolUse"
            else {}
        )

    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
